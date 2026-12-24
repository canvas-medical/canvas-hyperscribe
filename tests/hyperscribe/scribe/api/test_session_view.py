import json
import re
from http import HTTPStatus
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from django.db.models import QuerySet

from canvas_sdk.effects.simple_api import JSONResponse
from canvas_sdk.handlers.simple_api import SimpleAPI, StaffSessionAuthMixin

from hyperscribe.scribe.clients.nabla.client import NablaClient
from hyperscribe.scribe.api.session_view import (
    APPROVED_NOTE_CODE,
    APPROVED_NOTE_ERROR,
    NO_TRANSCRIPT_ERROR,
    SUMMARY_STEPS,
    ScribeSessionView,
    _PROGRESS_CACHE_KEY_PREFIX,
    _match_conditions_to_sections,
    _note_provider_id,
)
from hyperscribe.scribe.backend import ScribeError
from hyperscribe.scribe.backend.models import (
    ClinicalNote,
    CodingEntry,
    CommandProposal,
    Condition,
    NormalizedData,
    NoteSection,
    Observation,
)

# Disable automatic route resolution
ScribeSessionView._ROUTES = {}


@pytest.fixture(autouse=True)
def _bypass_authorize_edit(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Default to authorized for the existing endpoint tests so they don't need
    to mock the Note/Helper.editable_note interaction the auth check performs.
    Tests that exercise the auth helper directly use a separate test file.

    Also patches ``_authorize_read`` (used by ``/note-commands`` per KOALA-5689)
    so the existing route-body tests don't need to provide matching staff
    headers either.
    """
    if request.node.get_closest_marker("no_authorize_bypass"):
        return
    from hyperscribe.scribe.api import session_view

    monkeypatch.setattr(session_view, "_authorize_edit", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(session_view, "_authorize_save_summary", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(session_view, "_authorize_read", lambda *_args, **_kwargs: None)


def _helper_instance(
    staff_id: str = "staff-key-abc",
    *,
    extra_secrets: dict[str, str] | None = None,
) -> ScribeSessionView:
    event = SimpleNamespace(context={"method": "GET"})
    secrets: dict[str, str] = {"ScribeBackend": '{"vendor": "nabla", "client_id": "id", "client_secret": "secret"}'}
    secrets.update(extra_secrets or {})
    environment: dict[str, str] = {}
    view = ScribeSessionView(event, secrets, environment)
    view._path_pattern = re.compile(r".*")
    view.request = SimpleNamespace(
        headers={"canvas-logged-in-user-id": staff_id},
        query_params={},
        body=b"",
    )
    return view


def test_class() -> None:
    assert issubclass(ScribeSessionView, StaffSessionAuthMixin)
    assert issubclass(ScribeSessionView, SimpleAPI)


def test_constants() -> None:
    assert ScribeSessionView.PREFIX == "/scribe-session"


# --- /config ---


@patch("hyperscribe.scribe.api.session_view.get_backend_from_secrets")
def test_get_config_success(get_backend: MagicMock) -> None:
    mock_backend = MagicMock()
    mock_backend.get_transcription_config.return_value = {
        "vendor": "nabla",
        "ws_url": "wss://example.com/ws",
        "access_token": "tok",
        "sample_rate": 16000,
    }
    get_backend.return_value = mock_backend

    view = _helper_instance(staff_id="staff-key-abc")
    result = view.get_config()

    expected = [
        JSONResponse(
            {"vendor": "nabla", "ws_url": "wss://example.com/ws", "access_token": "tok", "sample_rate": 16000},
            status_code=HTTPStatus.OK,
        )
    ]
    assert result == expected
    mock_backend.get_transcription_config.assert_called_once_with(user_external_id="staff-key-abc")


@patch("hyperscribe.scribe.api.session_view.get_backend_from_secrets")
def test_get_config_unknown_vendor(get_backend: MagicMock) -> None:
    get_backend.side_effect = ScribeError("Unknown scribe vendor: 'bad'")

    view = _helper_instance()
    result = view.get_config()

    expected = [JSONResponse({"error": "Unknown scribe vendor: 'bad'"}, status_code=HTTPStatus.BAD_REQUEST)]
    assert result == expected


@patch("hyperscribe.scribe.api.session_view.get_backend_from_secrets")
def test_get_config_auth_error(get_backend: MagicMock) -> None:
    mock_backend = MagicMock()
    mock_backend.get_transcription_config.side_effect = ScribeError("Auth failed")
    get_backend.return_value = mock_backend

    view = _helper_instance()
    result = view.get_config()

    expected = [JSONResponse({"error": "Auth failed"}, status_code=HTTPStatus.INTERNAL_SERVER_ERROR)]
    assert result == expected


# --- /dictation-config ---


@patch("hyperscribe.scribe.api.session_view.get_backend_from_secrets")
def test_get_dictation_config_success(get_backend: MagicMock) -> None:
    mock_backend = MagicMock()
    mock_backend.get_dictation_config.return_value = {
        "vendor": "nabla",
        "ws_url": "wss://example.com/dictate-ws",
        "access_token": "tok",
        "dictation_locale": "ENGLISH_US",
        "punctuation_mode": "EXPLICIT",
    }
    get_backend.return_value = mock_backend

    view = _helper_instance(staff_id="staff-key-abc")
    result = view.get_dictation_config()

    expected = [
        JSONResponse(
            {
                "vendor": "nabla",
                "ws_url": "wss://example.com/dictate-ws",
                "access_token": "tok",
                "dictation_locale": "ENGLISH_US",
                "punctuation_mode": "EXPLICIT",
            },
            status_code=HTTPStatus.OK,
        )
    ]
    assert result == expected
    mock_backend.get_dictation_config.assert_called_once_with(user_external_id="staff-key-abc")


@patch("hyperscribe.scribe.api.session_view.get_backend_from_secrets")
def test_get_dictation_config_unknown_vendor(get_backend: MagicMock) -> None:
    get_backend.side_effect = ScribeError("Unknown scribe vendor: 'bad'")

    view = _helper_instance()
    result = view.get_dictation_config()

    expected = [JSONResponse({"error": "Unknown scribe vendor: 'bad'"}, status_code=HTTPStatus.BAD_REQUEST)]
    assert result == expected


@patch("hyperscribe.scribe.api.session_view.get_backend_from_secrets")
def test_get_dictation_config_unsupported(get_backend: MagicMock) -> None:
    """A backend that does not support dictation surfaces the ScribeError as a 500."""
    mock_backend = MagicMock()
    mock_backend.get_dictation_config.side_effect = ScribeError("This scribe backend does not support dictation")
    get_backend.return_value = mock_backend

    view = _helper_instance()
    result = view.get_dictation_config()

    expected = [
        JSONResponse(
            {"error": "This scribe backend does not support dictation"},
            status_code=HTTPStatus.INTERNAL_SERVER_ERROR,
        )
    ]
    assert result == expected


# --- /transcript ---


def _mock_cache() -> MagicMock:
    """Create a dict-backed mock cache for progress (still cached)."""
    store: dict[str, str] = {}
    cache = MagicMock()
    cache.set = lambda key, value, **kw: store.__setitem__(key, value)
    cache.get = lambda key, default=None: store.get(key, default)
    cache.delete = lambda key: store.pop(key, None)
    cache._store = store
    return cache


def test_note_provider_id_blank_note_uuid() -> None:
    # No note id -> no lookup, no provider.
    assert _note_provider_id(None) is None
    assert _note_provider_id("") is None


@patch("hyperscribe.scribe.api.session_view.Note")
def test_note_provider_id_found(mock_note: MagicMock) -> None:
    mock_note.objects.values_list.return_value.get.return_value = 42
    assert _note_provider_id("note-uuid") == "42"
    mock_note.objects.values_list.assert_called_once_with("provider__id", flat=True)
    mock_note.objects.values_list.return_value.get.assert_called_once_with(id="note-uuid")


@patch("hyperscribe.scribe.api.session_view.Note")
def test_note_provider_id_null_provider(mock_note: MagicMock) -> None:
    # Note exists but has no provider -> None, not the string "None".
    mock_note.objects.values_list.return_value.get.return_value = None
    assert _note_provider_id("note-uuid") is None


@patch("hyperscribe.scribe.api.session_view.Note")
def test_note_provider_id_note_missing(mock_note: MagicMock) -> None:
    # Missing note is the normal not-found path: return None silently (no log).
    mock_note.DoesNotExist = type("DoesNotExist", (Exception,), {})
    mock_note.objects.values_list.return_value.get.side_effect = mock_note.DoesNotExist()
    with patch("hyperscribe.scribe.api.session_view.log") as mock_log:
        assert _note_provider_id("note-uuid") is None
    mock_log.exception.assert_not_called()


@patch("hyperscribe.scribe.api.session_view.Note")
def test_note_provider_id_query_error_logs_to_sentry(mock_note: MagicMock) -> None:
    # Unexpected query failure -> degrade to None but surface to Sentry via log.exception.
    mock_note.DoesNotExist = type("DoesNotExist", (Exception,), {})
    mock_note.objects.values_list.return_value.get.side_effect = RuntimeError("db down")
    with patch("hyperscribe.scribe.api.session_view.log") as mock_log:
        assert _note_provider_id("note-uuid") is None
    mock_log.exception.assert_called_once()


@patch("hyperscribe.scribe.api.session_view.ScribeTranscript")
@patch("hyperscribe.scribe.api.session_view.Note")
def test_get_transcript_success(mock_note: MagicMock, mock_transcript: MagicMock) -> None:
    mock_note.objects.values_list.return_value.get.return_value = 55
    items = [{"text": "Hello", "speaker": "patient", "start_offset_ms": 0, "end_offset_ms": 1000}]
    mock_transcript.objects.filter.return_value.values.return_value.first.return_value = {
        "items": items,
        "finalized": True,
    }

    view = _helper_instance()
    view.request = SimpleNamespace(query_params={"note_id": "55"})
    result = view.get_transcript()

    assert result[0].status_code == HTTPStatus.OK
    assert json.loads(result[0].content) == {"items": items, "finalized": True, "started": True}


@patch("hyperscribe.scribe.api.session_view.ScribeTranscript")
@patch("hyperscribe.scribe.api.session_view.Note")
def test_get_transcript_empty(mock_note: MagicMock, mock_transcript: MagicMock) -> None:
    mock_note.objects.values_list.return_value.get.return_value = 999
    mock_transcript.objects.filter.return_value.values.return_value.first.return_value = None

    view = _helper_instance()
    view.request = SimpleNamespace(query_params={"note_id": "999"})
    result = view.get_transcript()

    assert result[0].status_code == HTTPStatus.OK
    assert json.loads(result[0].content) == {"items": [], "finalized": False, "started": False}


def test_get_transcript_missing_note_id() -> None:
    view = _helper_instance()
    view.request = SimpleNamespace(query_params={})
    result = view.get_transcript()

    assert result[0].status_code == HTTPStatus.BAD_REQUEST


# --- /save-transcript ---


@patch("hyperscribe.scribe.api.session_view.ScribeTranscript")
@patch("hyperscribe.scribe.api.session_view.Note")
def test_save_transcript_success(mock_note: MagicMock, mock_transcript: MagicMock) -> None:
    mock_note.objects.values_list.return_value.get.return_value = 42

    view = _helper_instance()
    items = [{"text": "Hello", "speaker": "patient", "start_offset_ms": 0, "end_offset_ms": 1000}]
    view.request = SimpleNamespace(
        headers={"canvas-logged-in-user-id": "staff-key-abc"},
        body=json.dumps({"note_id": "42", "transcript": {"items": items}}),
    )
    result = view.post_save_transcript()

    assert result[0].status_code == HTTPStatus.OK
    assert json.loads(result[0].content) == {"status": "ok"}
    mock_transcript.objects.update_or_create.assert_called_once_with(
        note_id=42, defaults={"items": items, "finalized": False, "provider_id": "staff-key-abc"}
    )


def test_save_transcript_missing_note_id() -> None:
    view = _helper_instance()
    view.request = SimpleNamespace(body=json.dumps({"transcript": {"items": []}}))
    result = view.post_save_transcript()

    assert result[0].status_code == HTTPStatus.BAD_REQUEST
    assert "note_id" in json.loads(result[0].content)["error"]


def test_save_transcript_invalid_json() -> None:
    view = _helper_instance()
    view.request = SimpleNamespace(body="not-json")
    result = view.post_save_transcript()

    assert result[0].status_code == HTTPStatus.BAD_REQUEST
    assert "Invalid JSON" in json.loads(result[0].content)["error"]


# --- /summary ---


@patch("hyperscribe.scribe.api.session_view.ScribeSummary")
@patch("hyperscribe.scribe.api.session_view.Note")
def test_get_summary_success(mock_note: MagicMock, mock_summary: MagicMock) -> None:
    mock_note.objects.values_list.return_value.get.return_value = 55
    mock_summary.objects.filter.return_value.values.return_value.first.return_value = {
        "note_data": {"title": "SOAP", "sections": [{"key": "cc", "title": "CC", "text": "Pain"}]},
        "commands": [{"command_type": "rfv", "data": {"comment": "Pain"}}],
        "approved": True,
        "was_finalized": False,
        "recommendations": [],
        "unmatched_conditions": [],
        "diagnosis_suggestions": {},
        "selected_template_name": "",
        "mode": "ai",
    }

    view = _helper_instance()
    view.request = SimpleNamespace(query_params={"note_id": "55"})
    result = view.get_summary()

    assert result[0].status_code == HTTPStatus.OK
    data = json.loads(result[0].content)
    assert data["note"]["title"] == "SOAP"
    assert data["commands"] == [{"command_type": "rfv", "data": {"comment": "Pain"}}]
    assert data["approved"] is True


@patch("hyperscribe.scribe.api.session_view.ScribeSummary")
@patch("hyperscribe.scribe.api.session_view.Note")
def test_get_summary_empty(mock_note: MagicMock, mock_summary: MagicMock) -> None:
    mock_note.objects.values_list.return_value.get.return_value = 999
    mock_summary.objects.filter.return_value.values.return_value.first.return_value = None

    view = _helper_instance()
    view.request = SimpleNamespace(query_params={"note_id": "999"})
    result = view.get_summary()

    assert result[0].status_code == HTTPStatus.OK
    assert json.loads(result[0].content) == {"note": None, "commands": [], "approved": False, "was_finalized": False}


def test_get_summary_missing_note_id() -> None:
    view = _helper_instance()
    view.request = SimpleNamespace(query_params={})
    result = view.get_summary()

    assert result[0].status_code == HTTPStatus.BAD_REQUEST


# --- _load_summary mode self-heal ---


def _heal_summary_row(note_data: Any = None, commands: Any = None, mode: str | None = None) -> dict[str, Any]:
    return {
        "note_data": note_data or {},
        "commands": commands or [],
        "approved": False,
        "was_finalized": False,
        "recommendations": [],
        "unmatched_conditions": [],
        "diagnosis_suggestions": {},
        "selected_template_name": "",
        "mode": mode if mode is not None else "",
    }


@patch("hyperscribe.scribe.api.session_view.ScribeTranscript")
@patch("hyperscribe.scribe.api.session_view.ScribeAuditLog")
@patch("hyperscribe.scribe.api.session_view.ScribeSummary")
@patch("hyperscribe.scribe.api.session_view.Note")
def test_get_summary_heals_blank_mode_from_start_ai(
    mock_note: MagicMock, mock_summary: MagicMock, mock_audit: MagicMock, mock_transcript: MagicMock
) -> None:
    mock_note.objects.values_list.return_value.get.return_value = 42
    mock_summary.objects.filter.return_value.values.return_value.first.return_value = _heal_summary_row(
        note_data={"sections": [{"key": "hpi", "text": "Pain"}]}
    )
    mock_audit.objects.filter.return_value.values_list.return_value.first.return_value = [
        {"type": "START_AI", "ts": "2026-05-12T16:30:25Z"},
    ]

    view = _helper_instance()
    view.request = SimpleNamespace(query_params={"note_id": "42"})
    result = view.get_summary()

    assert result[0].status_code == HTTPStatus.OK
    assert json.loads(result[0].content)["mode"] == "ai"
    mock_summary.objects.filter.assert_any_call(note_id=42, mode="")
    mock_summary.objects.filter.return_value.update.assert_called_once_with(mode="ai")
    mock_transcript.objects.filter.assert_not_called()


@patch("hyperscribe.scribe.api.session_view.ScribeTranscript")
@patch("hyperscribe.scribe.api.session_view.ScribeAuditLog")
@patch("hyperscribe.scribe.api.session_view.ScribeSummary")
@patch("hyperscribe.scribe.api.session_view.Note")
def test_get_summary_heals_blank_mode_from_start_manual(
    mock_note: MagicMock, mock_summary: MagicMock, mock_audit: MagicMock, mock_transcript: MagicMock
) -> None:
    mock_note.objects.values_list.return_value.get.return_value = 42
    mock_summary.objects.filter.return_value.values.return_value.first.return_value = _heal_summary_row(
        commands=[{"command_type": "hpi"}]
    )
    mock_audit.objects.filter.return_value.values_list.return_value.first.return_value = [
        {"type": "START_MANUAL", "ts": "2026-05-12T16:30:25Z"},
    ]

    view = _helper_instance()
    view.request = SimpleNamespace(query_params={"note_id": "42"})
    result = view.get_summary()

    assert result[0].status_code == HTTPStatus.OK
    assert json.loads(result[0].content)["mode"] == "manual"
    mock_summary.objects.filter.assert_any_call(note_id=42, mode="")
    mock_summary.objects.filter.return_value.update.assert_called_once_with(mode="manual")


@patch("hyperscribe.scribe.api.session_view.ScribeTranscript")
@patch("hyperscribe.scribe.api.session_view.ScribeAuditLog")
@patch("hyperscribe.scribe.api.session_view.ScribeSummary")
@patch("hyperscribe.scribe.api.session_view.Note")
def test_get_summary_last_start_wins_when_user_toggled(
    mock_note: MagicMock, mock_summary: MagicMock, mock_audit: MagicMock, mock_transcript: MagicMock
) -> None:
    mock_note.objects.values_list.return_value.get.return_value = 42
    mock_summary.objects.filter.return_value.values.return_value.first.return_value = _heal_summary_row(
        commands=[{"command_type": "hpi"}]
    )
    mock_audit.objects.filter.return_value.values_list.return_value.first.return_value = [
        {"type": "START_AI", "ts": "2026-05-12T16:30:25Z"},
        {"type": "START_MANUAL", "ts": "2026-05-12T16:31:00Z"},
    ]

    view = _helper_instance()
    view.request = SimpleNamespace(query_params={"note_id": "42"})
    result = view.get_summary()

    assert result[0].status_code == HTTPStatus.OK
    assert json.loads(result[0].content)["mode"] == "manual"
    mock_summary.objects.filter.assert_any_call(note_id=42, mode="")
    mock_summary.objects.filter.return_value.update.assert_called_once_with(mode="manual")


@patch("hyperscribe.scribe.api.session_view.ScribeTranscript")
@patch("hyperscribe.scribe.api.session_view.ScribeAuditLog")
@patch("hyperscribe.scribe.api.session_view.ScribeSummary")
@patch("hyperscribe.scribe.api.session_view.Note")
def test_get_summary_heals_to_ai_from_transcript_items(
    mock_note: MagicMock, mock_summary: MagicMock, mock_audit: MagicMock, mock_transcript: MagicMock
) -> None:
    mock_note.objects.values_list.return_value.get.return_value = 42
    mock_summary.objects.filter.return_value.values.return_value.first.return_value = _heal_summary_row(
        note_data={"sections": [{"key": "hpi", "text": "Pain"}]}
    )
    mock_audit.objects.filter.return_value.values_list.return_value.first.return_value = []
    mock_transcript.objects.filter.return_value.values_list.return_value.first.return_value = [
        {"text": "I have a headache", "speaker": "patient"},
    ]

    view = _helper_instance()
    view.request = SimpleNamespace(query_params={"note_id": "42"})
    result = view.get_summary()

    assert result[0].status_code == HTTPStatus.OK
    assert json.loads(result[0].content)["mode"] == "ai"
    mock_summary.objects.filter.assert_any_call(note_id=42, mode="")
    mock_summary.objects.filter.return_value.update.assert_called_once_with(mode="ai")


@patch("hyperscribe.scribe.api.session_view.ScribeTranscript")
@patch("hyperscribe.scribe.api.session_view.ScribeAuditLog")
@patch("hyperscribe.scribe.api.session_view.ScribeSummary")
@patch("hyperscribe.scribe.api.session_view.Note")
def test_get_summary_does_not_heal_to_manual_when_content_without_recording(
    mock_note: MagicMock, mock_summary: MagicMock, mock_audit: MagicMock, mock_transcript: MagicMock
) -> None:
    """KOALA-5512: committed commands without a Start event / transcript must NOT
    infer 'manual'. The enter-orders-then-dictate workflow leaves a note with
    content but no recording; healing to 'manual' persisted permanently and hid
    Start AI Scribe, blocking AI dictation with no way back."""
    mock_note.objects.values_list.return_value.get.return_value = 42
    mock_summary.objects.filter.return_value.values.return_value.first.return_value = _heal_summary_row(
        commands=[{"command_type": "hpi"}]
    )
    mock_audit.objects.filter.return_value.values_list.return_value.first.return_value = []
    mock_transcript.objects.filter.return_value.values_list.return_value.first.return_value = None

    view = _helper_instance()
    view.request = SimpleNamespace(query_params={"note_id": "42"})
    result = view.get_summary()

    assert result[0].status_code == HTTPStatus.OK
    assert json.loads(result[0].content)["mode"] is None
    mock_summary.objects.filter.return_value.update.assert_not_called()


@patch("hyperscribe.scribe.api.session_view.ScribeTranscript")
@patch("hyperscribe.scribe.api.session_view.ScribeAuditLog")
@patch("hyperscribe.scribe.api.session_view.ScribeSummary")
@patch("hyperscribe.scribe.api.session_view.Note")
def test_get_summary_does_not_heal_truly_empty_row(
    mock_note: MagicMock, mock_summary: MagicMock, mock_audit: MagicMock, mock_transcript: MagicMock
) -> None:
    mock_note.objects.values_list.return_value.get.return_value = 42
    mock_summary.objects.filter.return_value.values.return_value.first.return_value = _heal_summary_row()
    mock_audit.objects.filter.return_value.values_list.return_value.first.return_value = []
    mock_transcript.objects.filter.return_value.values_list.return_value.first.return_value = None

    view = _helper_instance()
    view.request = SimpleNamespace(query_params={"note_id": "42"})
    result = view.get_summary()

    assert result[0].status_code == HTTPStatus.OK
    assert json.loads(result[0].content)["mode"] is None
    mock_summary.objects.filter.return_value.update.assert_not_called()


@patch("hyperscribe.scribe.api.session_view.ScribeTranscript")
@patch("hyperscribe.scribe.api.session_view.ScribeAuditLog")
@patch("hyperscribe.scribe.api.session_view.ScribeSummary")
@patch("hyperscribe.scribe.api.session_view.Note")
def test_get_summary_does_not_heal_template_only_session(
    mock_note: MagicMock, mock_summary: MagicMock, mock_audit: MagicMock, mock_transcript: MagicMock
) -> None:
    """A note where the user picked a template but never clicked Start AI /
    Start Manual must NOT be healed to 'manual'. Template-inserted commands
    aren't user-authored content, and healing to 'manual' would hide the
    Start buttons and disable the template dropdown — locking the user out."""
    mock_note.objects.values_list.return_value.get.return_value = 42
    mock_summary.objects.filter.return_value.values.return_value.first.return_value = _heal_summary_row(
        commands=[
            {"command_type": "ros", "_template_inserted": True},
            {"command_type": "physical_exam", "_template_inserted": True},
        ],
    )
    mock_audit.objects.filter.return_value.values_list.return_value.first.return_value = [
        {"type": "SELECT_TEMPLATE", "details": {"name": "Subsequent Visit"}},
    ]
    mock_transcript.objects.filter.return_value.values_list.return_value.first.return_value = None

    view = _helper_instance()
    view.request = SimpleNamespace(query_params={"note_id": "42"})
    result = view.get_summary()

    assert result[0].status_code == HTTPStatus.OK
    assert json.loads(result[0].content)["mode"] is None
    mock_summary.objects.filter.return_value.update.assert_not_called()


@patch("hyperscribe.scribe.api.session_view.ScribeTranscript")
@patch("hyperscribe.scribe.api.session_view.ScribeAuditLog")
@patch("hyperscribe.scribe.api.session_view.ScribeSummary")
@patch("hyperscribe.scribe.api.session_view.Note")
def test_get_summary_does_not_heal_when_start_ai_failed(
    mock_note: MagicMock, mock_summary: MagicMock, mock_audit: MagicMock, mock_transcript: MagicMock
) -> None:
    """When recording.startRecording() fails (mic permission denied, device
    error, transcription backend unreachable), summary.js logs
    [START_AI, START_AI_FAILED] and resets mode to null. The heal must treat
    START_*_FAILED as cancelling its preceding START_* — otherwise it would
    write mode='ai' to a session that never actually recorded, hiding the
    Start AI / Start Manual buttons and locking the user out."""
    mock_note.objects.values_list.return_value.get.return_value = 42
    mock_summary.objects.filter.return_value.values.return_value.first.return_value = _heal_summary_row()
    mock_audit.objects.filter.return_value.values_list.return_value.first.return_value = [
        {"type": "SELECT_TEMPLATE"},
        {"type": "START_AI"},
        {"type": "START_AI_FAILED"},
    ]
    mock_transcript.objects.filter.return_value.values_list.return_value.first.return_value = None

    view = _helper_instance()
    view.request = SimpleNamespace(query_params={"note_id": "42"})
    result = view.get_summary()

    assert result[0].status_code == HTTPStatus.OK
    assert json.loads(result[0].content)["mode"] is None
    mock_summary.objects.filter.return_value.update.assert_not_called()


@patch("hyperscribe.scribe.api.session_view.ScribeTranscript")
@patch("hyperscribe.scribe.api.session_view.ScribeAuditLog")
@patch("hyperscribe.scribe.api.session_view.ScribeSummary")
@patch("hyperscribe.scribe.api.session_view.Note")
def test_get_summary_heals_to_ai_when_user_retries_after_failed_start(
    mock_note: MagicMock, mock_summary: MagicMock, mock_audit: MagicMock, mock_transcript: MagicMock
) -> None:
    """A failed START_AI cancels itself, but a subsequent successful START_AI
    (user grants mic permission and retries) still heals to 'ai'."""
    mock_note.objects.values_list.return_value.get.return_value = 42
    mock_summary.objects.filter.return_value.values.return_value.first.return_value = _heal_summary_row(
        note_data={"sections": [{"key": "hpi", "text": "Pain"}]},
    )
    mock_audit.objects.filter.return_value.values_list.return_value.first.return_value = [
        {"type": "START_AI"},
        {"type": "START_AI_FAILED"},
        {"type": "START_AI"},
    ]
    mock_transcript.objects.filter.return_value.values_list.return_value.first.return_value = None

    view = _helper_instance()
    view.request = SimpleNamespace(query_params={"note_id": "42"})
    result = view.get_summary()

    assert result[0].status_code == HTTPStatus.OK
    assert json.loads(result[0].content)["mode"] == "ai"
    mock_summary.objects.filter.return_value.update.assert_called_once_with(mode="ai")


@patch("hyperscribe.scribe.api.session_view.ScribeTranscript")
@patch("hyperscribe.scribe.api.session_view.ScribeAuditLog")
@patch("hyperscribe.scribe.api.session_view.ScribeSummary")
@patch("hyperscribe.scribe.api.session_view.Note")
def test_get_summary_no_ops_response_when_cas_loses_to_concurrent_save(
    mock_note: MagicMock, mock_summary: MagicMock, mock_audit: MagicMock, mock_transcript: MagicMock
) -> None:
    """If a concurrent /save-summary commits a real mode between this
    request's stale read and the heal write, the CAS UPDATE matches 0 rows.
    The response must not claim the inferred mode — it would contradict
    what's now persisted in the DB."""
    mock_note.objects.values_list.return_value.get.return_value = 42
    mock_summary.objects.filter.return_value.values.return_value.first.return_value = _heal_summary_row(
        note_data={"sections": [{"key": "hpi", "text": "Pain"}]},
    )
    mock_audit.objects.filter.return_value.values_list.return_value.first.return_value = [
        {"type": "START_AI"},
    ]
    mock_summary.objects.filter.return_value.update.return_value = 0

    view = _helper_instance()
    view.request = SimpleNamespace(query_params={"note_id": "42"})
    result = view.get_summary()

    assert result[0].status_code == HTTPStatus.OK
    assert json.loads(result[0].content)["mode"] is None
    mock_summary.objects.filter.return_value.update.assert_called_once_with(mode="ai")


@patch("hyperscribe.scribe.api.session_view.ScribeTranscript")
@patch("hyperscribe.scribe.api.session_view.ScribeAuditLog")
@patch("hyperscribe.scribe.api.session_view.ScribeSummary")
@patch("hyperscribe.scribe.api.session_view.Note")
def test_get_summary_surfaces_was_finalized(
    mock_note: MagicMock, mock_summary: MagicMock, mock_audit: MagicMock, mock_transcript: MagicMock
) -> None:
    """/summary GET response includes the was_finalized latch so the
    frontend can render the amendment pill on reload."""
    mock_note.objects.values_list.return_value.get.return_value = 42
    summary_row = _heal_summary_row(note_data={"sections": []}, mode="ai")
    summary_row["was_finalized"] = True
    mock_summary.objects.filter.return_value.values.return_value.first.return_value = summary_row
    mock_audit.objects.filter.return_value.values_list.return_value.first.return_value = []

    view = _helper_instance()
    view.request = SimpleNamespace(query_params={"note_id": "42"})
    result = view.get_summary()

    assert result[0].status_code == HTTPStatus.OK
    body = json.loads(result[0].content)
    assert body["was_finalized"] is True


# --- /save-summary ---


@patch("hyperscribe.scribe.api.session_view.ScribeSummary")
@patch("hyperscribe.scribe.api.session_view.Note")
def test_save_summary_success(mock_note: MagicMock, mock_summary: MagicMock) -> None:
    mock_note.objects.values_list.return_value.get.return_value = 42

    view = _helper_instance()
    note = {"title": "SOAP", "sections": []}
    commands = [{"command_type": "hpi", "data": {"narrative": "Pain"}}]
    view.request = SimpleNamespace(
        body=json.dumps({"note_id": "42", "note": note, "commands": commands, "approved": True})
    )
    result = view.post_save_summary()

    assert result[0].status_code == HTTPStatus.OK
    assert json.loads(result[0].content) == {"status": "ok"}
    mock_summary.objects.update_or_create.assert_called_once()
    call_kwargs = mock_summary.objects.update_or_create.call_args
    assert call_kwargs.kwargs["note_id"] == 42
    assert call_kwargs.kwargs["defaults"]["note_data"] == note
    assert call_kwargs.kwargs["defaults"]["commands"] == commands
    assert call_kwargs.kwargs["defaults"]["approved"] is True


def test_save_summary_missing_note_id() -> None:
    view = _helper_instance()
    view.request = SimpleNamespace(body=json.dumps({"note": {}, "commands": []}))
    result = view.post_save_summary()

    assert result[0].status_code == HTTPStatus.BAD_REQUEST
    assert "note_id" in json.loads(result[0].content)["error"]


def test_save_summary_invalid_json() -> None:
    view = _helper_instance()
    view.request = SimpleNamespace(body="not-json")
    result = view.post_save_summary()

    assert result[0].status_code == HTTPStatus.BAD_REQUEST
    assert "Invalid JSON" in json.loads(result[0].content)["error"]


@patch("hyperscribe.scribe.api.session_view.ScribeSummary")
@patch("hyperscribe.scribe.api.session_view.Note")
def test_save_summary_defaults(mock_note: MagicMock, mock_summary: MagicMock) -> None:
    """When approved is not provided, it defaults to False."""
    mock_note.objects.values_list.return_value.get.return_value = 10

    view = _helper_instance()
    view.request = SimpleNamespace(body=json.dumps({"note_id": "10", "note": {}, "commands": []}))
    result = view.post_save_summary()

    assert result[0].status_code == HTTPStatus.OK
    call_kwargs = mock_summary.objects.update_or_create.call_args
    assert call_kwargs.kwargs["defaults"]["approved"] is False


@patch("hyperscribe.scribe.api.session_view.ScribeSummary")
@patch("hyperscribe.scribe.api.session_view.Note")
def test_save_summary_omits_mode_and_template_when_absent(mock_note: MagicMock, mock_summary: MagicMock) -> None:
    """Autosave paths that don't send mode / selected_template_name must not
    overwrite those columns — update_or_create only touches keys present in
    defaults, so omitting them preserves the existing DB values."""
    mock_note.objects.values_list.return_value.get.return_value = 42

    view = _helper_instance()
    view.request = SimpleNamespace(body=json.dumps({"note_id": "42", "note": {}, "commands": [], "approved": False}))
    result = view.post_save_summary()

    assert result[0].status_code == HTTPStatus.OK
    defaults = mock_summary.objects.update_or_create.call_args.kwargs["defaults"]
    assert "mode" not in defaults
    assert "selected_template_name" not in defaults


@patch("hyperscribe.scribe.api.session_view.ScribeSummary")
@patch("hyperscribe.scribe.api.session_view.Note")
def test_save_summary_clears_template_when_explicitly_null(mock_note: MagicMock, mock_summary: MagicMock) -> None:
    """Deselecting the visit template sends `selected_template_name: null`,
    which must clear the DB column (write '') rather than be silently dropped."""
    mock_note.objects.values_list.return_value.get.return_value = 42

    view = _helper_instance()
    view.request = SimpleNamespace(
        body=json.dumps(
            {
                "note_id": "42",
                "note": {},
                "commands": [],
                "approved": False,
                "selected_template_name": None,
            }
        )
    )
    result = view.post_save_summary()

    assert result[0].status_code == HTTPStatus.OK
    defaults = mock_summary.objects.update_or_create.call_args.kwargs["defaults"]
    assert defaults["selected_template_name"] == ""


@patch("hyperscribe.scribe.api.session_view.ScribeSummary")
@patch("hyperscribe.scribe.api.session_view.Note")
def test_save_summary_clears_mode_when_explicitly_null(mock_note: MagicMock, mock_summary: MagicMock) -> None:
    """Symmetric to template deselect: explicit `mode: null` clears the column."""
    mock_note.objects.values_list.return_value.get.return_value = 42

    view = _helper_instance()
    view.request = SimpleNamespace(
        body=json.dumps({"note_id": "42", "note": {}, "commands": [], "approved": False, "mode": None})
    )
    result = view.post_save_summary()

    assert result[0].status_code == HTTPStatus.OK
    defaults = mock_summary.objects.update_or_create.call_args.kwargs["defaults"]
    assert defaults["mode"] == ""


@patch("hyperscribe.scribe.api.session_view.Note")
@patch("hyperscribe.scribe.api.session_view.ScribeSummary")
def test_save_summary_latches_was_finalized_on_approve(mock_summary: MagicMock, mock_note: MagicMock) -> None:
    """First save with approved=True sets was_finalized=True via the defaults
    passed to update_or_create. Subsequent saves with approved=False keep
    was_finalized=True implicitly because the field is omitted from defaults."""
    mock_note.objects.values_list.return_value.get.return_value = 42

    view = _helper_instance()
    view.request = SimpleNamespace(
        body=json.dumps(
            {
                "note_id": "42",
                "note": {},
                "commands": [],
                "approved": True,
            }
        )
    )
    view.post_save_summary()

    mock_summary.objects.update_or_create.assert_called_once()
    _, kwargs = mock_summary.objects.update_or_create.call_args
    assert kwargs["note_id"] == 42
    assert kwargs["defaults"]["approved"] is True
    assert kwargs["defaults"]["was_finalized"] is True


@patch("hyperscribe.scribe.api.session_view.Note")
@patch("hyperscribe.scribe.api.session_view.ScribeSummary")
def test_save_summary_does_not_set_was_finalized_when_unapproved(mock_summary: MagicMock, mock_note: MagicMock) -> None:
    """Save with approved=False must NOT include was_finalized in defaults,
    so the existing column value (potentially True from a prior approval)
    is preserved by update_or_create."""
    mock_note.objects.values_list.return_value.get.return_value = 42

    view = _helper_instance()
    view.request = SimpleNamespace(
        body=json.dumps(
            {
                "note_id": "42",
                "note": {},
                "commands": [],
                "approved": False,
            }
        )
    )
    view.post_save_summary()

    mock_summary.objects.update_or_create.assert_called_once()
    _, kwargs = mock_summary.objects.update_or_create.call_args
    assert "was_finalized" not in kwargs["defaults"]


# --- /configure-command-buttons ---


def _configure_buttons_locations(result: Any) -> list[dict[str, str]]:
    """Pull the locations list off the ConfigureCommandButtons effect in a result."""
    from hyperscribe.scribe.api.session_view import ConfigureCommandButtons

    effect = result[1]
    payload = json.loads(effect.payload)
    assert effect.type == ConfigureCommandButtons.Meta.effect_type
    return payload["data"]["locations"]


@patch("hyperscribe.scribe.api.session_view.Note")
def test_configure_command_buttons_hidden(mock_note: MagicMock) -> None:
    """hidden=True hides every command-button location for the note's patient."""
    from hyperscribe.scribe.api.session_view import ConfigureCommandButtons

    mock_note.objects.values_list.return_value.get.return_value = "patient-uuid-1"

    view = _helper_instance(extra_secrets={"ScribeHideChartButtons": "true"})
    view.request = SimpleNamespace(
        headers={"canvas-logged-in-user-id": "staff-1"},
        body=json.dumps({"note_id": "note-uuid-1", "hidden": True}),
    )
    result = view.post_configure_command_buttons()

    assert result[0].status_code == HTTPStatus.OK
    assert json.loads(result[0].content) == {"status": "ok"}
    mock_note.objects.values_list.assert_called_once_with("patient__id", flat=True)
    mock_note.objects.values_list.return_value.get.assert_called_once_with(id="note-uuid-1")

    locations = _configure_buttons_locations(result)
    # One config per Location, all hidden, no duplicates.
    assert len(locations) == len(list(ConfigureCommandButtons.Location))
    assert {loc["location"] for loc in locations} == {loc.value for loc in ConfigureCommandButtons.Location}
    assert all(loc["visibility"] == ConfigureCommandButtons.Visibility.HIDDEN for loc in locations)


@patch("hyperscribe.scribe.api.session_view.Note")
def test_configure_command_buttons_disabled_by_default(mock_note: MagicMock) -> None:
    """Without ScribeHideChartButtons the endpoint emits nothing in either direction.

    Both a hide and a restore are accepted and do nothing, so the off state leaves
    chart-button visibility exactly as the plugin found it.
    """
    for hidden in (True, False):
        mock_note.reset_mock()
        mock_note.objects.values_list.return_value.get.return_value = "patient-uuid-1"

        view = _helper_instance()
        view.request = SimpleNamespace(
            headers={"canvas-logged-in-user-id": "staff-1"},
            body=json.dumps({"note_id": "note-uuid-1", "hidden": hidden}),
        )
        result = view.post_configure_command_buttons()

        # Same 200 the frontend already expects, with no effect attached.
        assert len(result) == 1, f"unexpected effect for hidden={hidden}"
        assert result[0].status_code == HTTPStatus.OK
        assert json.loads(result[0].content) == {"status": "ok"}
        # The gate sits after the lookups, so auth and 404 behavior are unchanged.
        mock_note.objects.values_list.return_value.get.assert_called_once_with(id="note-uuid-1")


@patch("hyperscribe.scribe.api.session_view.Note")
def test_configure_command_buttons_ignores_non_true_secret(mock_note: MagicMock) -> None:
    """Only a strict "true" enables hiding, so "false" really disables it."""
    mock_note.objects.values_list.return_value.get.return_value = "patient-uuid-1"

    view = _helper_instance(extra_secrets={"ScribeHideChartButtons": "false"})
    view.request = SimpleNamespace(
        headers={"canvas-logged-in-user-id": "staff-1"},
        body=json.dumps({"note_id": "note-uuid-1", "hidden": True}),
    )
    result = view.post_configure_command_buttons()

    assert len(result) == 1
    assert result[0].status_code == HTTPStatus.OK


@patch("hyperscribe.scribe.api.session_view.Note")
def test_configure_command_buttons_restore(mock_note: MagicMock) -> None:
    """hidden=False (and the default) restores every location to visible."""
    from hyperscribe.scribe.api.session_view import ConfigureCommandButtons

    mock_note.objects.values_list.return_value.get.return_value = "patient-uuid-2"

    view = _helper_instance(extra_secrets={"ScribeHideChartButtons": "true"})
    view.request = SimpleNamespace(
        headers={"canvas-logged-in-user-id": "staff-1"},
        body=json.dumps({"note_id": "note-uuid-2", "hidden": False}),
    )
    result = view.post_configure_command_buttons()

    assert result[0].status_code == HTTPStatus.OK
    locations = _configure_buttons_locations(result)
    assert all(loc["visibility"] == ConfigureCommandButtons.Visibility.VISIBLE for loc in locations)


@patch("hyperscribe.scribe.api.session_view.Note")
def test_configure_command_buttons_defaults_to_visible(mock_note: MagicMock) -> None:
    """Omitting `hidden` is treated as a restore (visible)."""
    from hyperscribe.scribe.api.session_view import ConfigureCommandButtons

    mock_note.objects.values_list.return_value.get.return_value = "patient-uuid-3"

    view = _helper_instance(extra_secrets={"ScribeHideChartButtons": "true"})
    view.request = SimpleNamespace(
        headers={"canvas-logged-in-user-id": "staff-1"},
        body=json.dumps({"note_id": "note-uuid-3"}),
    )
    result = view.post_configure_command_buttons()

    locations = _configure_buttons_locations(result)
    assert all(loc["visibility"] == ConfigureCommandButtons.Visibility.VISIBLE for loc in locations)


def test_configure_command_buttons_missing_note_id() -> None:
    view = _helper_instance()
    view.request = SimpleNamespace(headers={}, body=json.dumps({"hidden": True}))
    result = view.post_configure_command_buttons()

    assert len(result) == 1
    assert result[0].status_code == HTTPStatus.BAD_REQUEST
    assert "note_id" in json.loads(result[0].content)["error"]


def test_configure_command_buttons_invalid_json() -> None:
    view = _helper_instance()
    view.request = SimpleNamespace(headers={}, body="not-json")
    result = view.post_configure_command_buttons()

    assert len(result) == 1
    assert result[0].status_code == HTTPStatus.BAD_REQUEST
    assert "Invalid JSON" in json.loads(result[0].content)["error"]


@patch("hyperscribe.scribe.api.session_view.Note")
def test_configure_command_buttons_note_not_found(mock_note: MagicMock) -> None:
    from canvas_sdk.v1.data.note import Note as RealNote

    mock_note.objects.values_list.return_value.get.side_effect = RealNote.DoesNotExist
    mock_note.DoesNotExist = RealNote.DoesNotExist

    view = _helper_instance()
    view.request = SimpleNamespace(
        headers={"canvas-logged-in-user-id": "staff-1"},
        body=json.dumps({"note_id": "missing", "hidden": True}),
    )
    result = view.post_configure_command_buttons()

    assert len(result) == 1
    assert result[0].status_code == HTTPStatus.NOT_FOUND


@pytest.mark.no_authorize_bypass
@patch("hyperscribe.scribe.api.session_view.Note")
def test_configure_command_buttons_uses_authorize_read(mock_note: MagicMock) -> None:
    """A denial from _authorize_read short-circuits before applying any effect,
    and the endpoint uses read-level (not edit-level) auth so non-author staff
    viewing the chart can still toggle their own button visibility."""
    from hyperscribe.scribe.api import session_view

    denial = JSONResponse({"error": "denied"}, status_code=HTTPStatus.FORBIDDEN)
    with (
        patch.object(session_view, "_authorize_read", return_value=denial) as read_auth,
        patch.object(session_view, "_authorize_edit") as edit_auth,
    ):
        view = _helper_instance()
        view.request = SimpleNamespace(
            headers={"canvas-logged-in-user-id": "staff-1"},
            body=json.dumps({"note_id": "note-uuid", "hidden": True}),
        )
        result = view.post_configure_command_buttons()

    assert result == [denial]
    read_auth.assert_called_once()
    edit_auth.assert_not_called()
    mock_note.objects.values_list.assert_not_called()


# --- /generate-note ---


@patch("hyperscribe.scribe.api.session_view.get_backend_from_secrets")
def test_generate_note_success(get_backend: MagicMock) -> None:
    mock_backend = MagicMock()
    mock_backend.generate_note.return_value = ClinicalNote(
        title="SOAP Note",
        sections=[NoteSection(key="subjective", title="Subjective", text="Headache.")],
    )
    get_backend.return_value = mock_backend

    view = _helper_instance()
    view.request = SimpleNamespace(
        body=json.dumps(
            {
                "transcript": {
                    "items": [
                        {"text": "I have a headache", "speaker": "patient", "start_offset_ms": 0, "end_offset_ms": 2000}
                    ]
                }
            }
        )
    )
    result = view.post_generate_note()

    expected = [
        JSONResponse(
            {
                "title": "SOAP Note",
                "sections": [{"key": "subjective", "title": "Subjective", "text": "Headache."}],
            },
            status_code=HTTPStatus.OK,
        )
    ]
    assert result == expected
    mock_backend.generate_note.assert_called_once()


@patch("hyperscribe.scribe.api.session_view.ScribeTranscript")
@patch("hyperscribe.scribe.api.session_view.Note")
@patch("hyperscribe.scribe.api.session_view.get_backend_from_secrets")
def test_generate_note_from_cache(get_backend: MagicMock, mock_note: MagicMock, mock_transcript: MagicMock) -> None:
    mock_note.objects.values_list.return_value.get.return_value = 99
    cached_items = [{"text": "I feel dizzy", "speaker": "patient", "start_offset_ms": 0, "end_offset_ms": 1500}]
    mock_transcript.objects.filter.return_value.values.return_value.first.return_value = {
        "items": cached_items,
        "finalized": True,
    }

    mock_backend = MagicMock()
    mock_backend.generate_note.return_value = ClinicalNote(
        title="SOAP Note",
        sections=[NoteSection(key="subjective", title="Subjective", text="Dizzy.")],
    )
    get_backend.return_value = mock_backend

    view = _helper_instance()
    view.request = SimpleNamespace(body=json.dumps({"note_id": "99"}))
    result = view.post_generate_note()

    assert result[0].status_code == HTTPStatus.OK
    mock_backend.generate_note.assert_called_once()
    transcript_arg = mock_backend.generate_note.call_args.args[0]
    assert len(transcript_arg.items) == 1
    assert transcript_arg.items[0].text == "I feel dizzy"


@patch("hyperscribe.scribe.api.session_view.ScribeTranscript")
@patch("hyperscribe.scribe.api.session_view.Note")
@patch("hyperscribe.scribe.api.session_view.get_backend_from_secrets")
def test_generate_note_no_transcript_no_cache(
    get_backend: MagicMock, mock_note: MagicMock, mock_transcript: MagicMock
) -> None:
    mock_note.objects.values_list.return_value.get.return_value = 999
    mock_transcript.objects.filter.return_value.values.return_value.first.return_value = None
    get_backend.return_value = MagicMock()

    view = _helper_instance()
    view.request = SimpleNamespace(body=json.dumps({"note_id": "999"}))
    result = view.post_generate_note()

    assert result[0].status_code == HTTPStatus.BAD_REQUEST
    assert json.loads(result[0].content)["error"] == NO_TRANSCRIPT_ERROR


@patch("hyperscribe.scribe.api.session_view.ScribeTranscript")
@patch("hyperscribe.scribe.api.session_view.Note")
@patch("hyperscribe.scribe.api.session_view.get_backend_from_secrets")
def test_generate_note_rejects_non_finalized_transcript(
    get_backend: MagicMock, mock_note: MagicMock, mock_transcript: MagicMock
) -> None:
    mock_note.objects.values_list.return_value.get.return_value = 42
    mock_transcript.objects.filter.return_value.values.return_value.first.return_value = {
        "items": [{"text": "hi", "speaker": "patient"}],
        "finalized": False,
    }
    get_backend.return_value = MagicMock()

    view = _helper_instance()
    view.request = SimpleNamespace(body=json.dumps({"note_id": "42"}))
    result = view.post_generate_note()

    assert result[0].status_code == HTTPStatus.BAD_REQUEST
    assert "still in progress" in json.loads(result[0].content)["error"]


@patch("hyperscribe.scribe.api.session_view.get_backend_from_secrets")
def test_generate_note_with_patient_context(get_backend: MagicMock) -> None:
    mock_backend = MagicMock()
    mock_backend.generate_note.return_value = ClinicalNote(title="Note", sections=[])
    get_backend.return_value = mock_backend

    view = _helper_instance()
    item = {"text": "hi", "speaker": "patient", "start_offset_ms": 0, "end_offset_ms": 500}
    view.request = SimpleNamespace(
        body=json.dumps(
            {
                "transcript": {"items": [item]},
                "patient_context": {
                    "name": "Jane Doe",
                    "birth_date": "1990-01-01",
                    "gender": "female",
                    "encounter_diagnoses": [{"system": "ICD-10", "code": "R51", "display": "Headache"}],
                },
            }
        )
    )
    result = view.post_generate_note()

    assert result[0].status_code == HTTPStatus.OK
    call_kwargs = mock_backend.generate_note.call_args
    patient_ctx = call_kwargs.kwargs["patient_context"]
    assert patient_ctx.name == "Jane Doe"
    assert patient_ctx.encounter_diagnoses[0].code == "R51"


@patch("hyperscribe.scribe.api.session_view.get_backend_from_secrets")
def test_generate_note_invalid_json(get_backend: MagicMock) -> None:
    get_backend.return_value = MagicMock()

    view = _helper_instance()
    view.request = SimpleNamespace(body="not-json")
    result = view.post_generate_note()

    assert result[0].status_code == HTTPStatus.BAD_REQUEST
    assert "Invalid JSON" in json.loads(result[0].content)["error"]


@patch("hyperscribe.scribe.api.session_view.get_backend_from_secrets")
def test_generate_note_backend_error(get_backend: MagicMock) -> None:
    mock_backend = MagicMock()
    mock_backend.generate_note.side_effect = ScribeError("Note generation failed")
    get_backend.return_value = mock_backend

    view = _helper_instance()
    item = {"text": "hi", "speaker": "patient", "start_offset_ms": 0, "end_offset_ms": 500}
    view.request = SimpleNamespace(body=json.dumps({"transcript": {"items": [item]}}))
    result = view.post_generate_note()

    expected = [JSONResponse({"error": "Note generation failed"}, status_code=HTTPStatus.INTERNAL_SERVER_ERROR)]
    assert result == expected


# --- /generate-normalized-data ---


@patch("hyperscribe.scribe.api.session_view.get_backend_from_secrets")
def test_generate_normalized_data_success(get_backend: MagicMock) -> None:
    mock_backend = MagicMock()
    mock_backend.generate_normalized_data.return_value = NormalizedData(
        conditions=[
            Condition(
                display="Headache",
                clinical_status="active",
                coding=[CodingEntry(system="ICD-10", code="R51", display="Headache")],
            )
        ],
        observations=[
            Observation(
                display="BP",
                value="120/80",
                unit="mmHg",
                coding=[CodingEntry(system="LOINC", code="85354-9", display="Blood pressure")],
            )
        ],
    )
    get_backend.return_value = mock_backend

    view = _helper_instance()
    view.request = SimpleNamespace(
        body=json.dumps(
            {
                "note": {
                    "title": "SOAP Note",
                    "sections": [{"key": "subjective", "title": "Subjective", "text": "Headache."}],
                }
            }
        )
    )
    result = view.post_generate_normalized_data()

    assert result[0].status_code == HTTPStatus.OK
    response_data = json.loads(result[0].content)
    assert len(response_data["conditions"]) == 1
    assert response_data["conditions"][0]["display"] == "Headache"
    assert response_data["conditions"][0]["coding"][0]["code"] == "R51"
    assert len(response_data["observations"]) == 1
    assert response_data["observations"][0]["value"] == "120/80"
    # section_conditions: "subjective" mentions "Headache"
    assert "section_conditions" in response_data
    assert "subjective" in response_data["section_conditions"]
    assert response_data["section_conditions"]["subjective"][0]["display"] == "Headache"


@patch("hyperscribe.scribe.api.session_view.get_backend_from_secrets")
def test_generate_normalized_data_invalid_json(get_backend: MagicMock) -> None:
    get_backend.return_value = MagicMock()

    view = _helper_instance()
    view.request = SimpleNamespace(body="bad-json")
    result = view.post_generate_normalized_data()

    assert result[0].status_code == HTTPStatus.BAD_REQUEST
    assert "Invalid JSON" in json.loads(result[0].content)["error"]


@patch("hyperscribe.scribe.api.session_view.get_backend_from_secrets")
def test_generate_normalized_data_backend_error(get_backend: MagicMock) -> None:
    mock_backend = MagicMock()
    mock_backend.generate_normalized_data.side_effect = ScribeError("Normalization failed")
    get_backend.return_value = mock_backend

    view = _helper_instance()
    view.request = SimpleNamespace(body=json.dumps({"note": {"title": "Note", "sections": []}}))
    result = view.post_generate_normalized_data()

    expected = [JSONResponse({"error": "Normalization failed"}, status_code=HTTPStatus.INTERNAL_SERVER_ERROR)]
    assert result == expected


# --- _match_conditions_to_sections ---


def test_match_conditions_assessment_plan_gets_all() -> None:
    """Assessment/plan sections receive all conditions regardless of text."""
    note = ClinicalNote(
        title="Note",
        sections=[
            NoteSection(key="assessment_and_plan", title="A&P", text="Manage conditions."),
            NoteSection(key="plan", title="Plan", text="Follow up."),
        ],
    )
    headache_coding = [CodingEntry(system="ICD-10", code="R51", display="Headache")]
    htn_coding = [CodingEntry(system="ICD-10", code="I10", display="Essential hypertension")]
    conditions = [
        Condition(display="Headache", clinical_status="active", coding=headache_coding),
        Condition(display="Hypertension", clinical_status="active", coding=htn_coding),
    ]
    result = _match_conditions_to_sections(note, conditions)
    assert len(result["assessment_and_plan"]) == 2
    assert len(result["plan"]) == 2


def test_match_conditions_text_match() -> None:
    """Non-plan sections only get conditions whose display matches the text."""
    note = ClinicalNote(
        title="Note",
        sections=[
            NoteSection(key="history_of_present_illness", title="HPI", text="Patient reports a headache for 3 days."),
        ],
    )
    headache_coding = [CodingEntry(system="ICD-10", code="R51", display="Headache")]
    htn_coding = [CodingEntry(system="ICD-10", code="I10", display="Essential hypertension")]
    conditions = [
        Condition(display="Headache", clinical_status="active", coding=headache_coding),
        Condition(display="Hypertension", clinical_status="active", coding=htn_coding),
    ]
    result = _match_conditions_to_sections(note, conditions)
    assert len(result["history_of_present_illness"]) == 1
    assert result["history_of_present_illness"][0]["display"] == "Headache"
    assert result["history_of_present_illness"][0]["coding"][0]["code"] == "R51"


def test_match_conditions_case_insensitive() -> None:
    """Matching is case-insensitive."""
    note = ClinicalNote(
        title="Note",
        sections=[NoteSection(key="subjective", title="Subjective", text="SEVERE HEADACHE reported.")],
    )
    conditions = [
        Condition(display="headache", clinical_status="active", coding=[]),
    ]
    result = _match_conditions_to_sections(note, conditions)
    assert "subjective" in result
    assert result["subjective"][0]["display"] == "headache"


def test_match_conditions_empty_section_text() -> None:
    """Sections with empty text produce no entries (unless assessment/plan)."""
    note = ClinicalNote(
        title="Note",
        sections=[NoteSection(key="review_of_systems", title="ROS", text="")],
    )
    conditions = [
        Condition(display="Headache", clinical_status="active", coding=[]),
    ]
    result = _match_conditions_to_sections(note, conditions)
    assert "review_of_systems" not in result


def test_match_conditions_no_conditions() -> None:
    """When there are no conditions, all sections produce empty result."""
    note = ClinicalNote(
        title="Note",
        sections=[
            NoteSection(key="assessment_and_plan", title="A&P", text="Plan here."),
            NoteSection(key="subjective", title="Subjective", text="Pain."),
        ],
    )
    result = _match_conditions_to_sections(note, [])
    assert result == {}


# --- _load_active_patient_conditions ---


def _stub_condition_queryset(mock_condition: MagicMock, conditions: list[Any]) -> None:
    """Wire a mocked ConditionModel so its active/for_patient/prefetch/order_by
    chain returns the given list of condition rows. Keeps the test bodies
    focused on the assertion rather than mock plumbing."""
    chain = mock_condition.objects.active.return_value.for_patient.return_value
    chain.prefetch_related.return_value.order_by.return_value = conditions


@patch("hyperscribe.scribe.api.session_view.ConditionModel")
def test_load_active_patient_conditions_returns_icd10_coding(mock_condition: MagicMock) -> None:
    """The helper picks the ICD-10 coding when both ICD-10 and SNOMED are
    present on an active condition. The frontend belt matches on ICD-10, so
    the hint must carry the same system."""
    from hyperscribe.scribe.api.session_view import _load_active_patient_conditions

    cond = MagicMock()
    cond.id = "active-uuid-1"
    cond.clinical_status = "active"
    icd_coding = MagicMock(system="ICD-10", code="E1165", display="Type 2 DM w/ hyperglycemia")
    snomed_coding = MagicMock(system="http://snomed.info/sct", code="44054006", display="DM type 2")
    cond.codings.all.return_value = [snomed_coding, icd_coding]
    _stub_condition_queryset(mock_condition, [cond])

    result = _load_active_patient_conditions("patient-key-1")

    assert len(result) == 1
    assert result[0].condition_id == "active-uuid-1"
    assert result[0].code == "E1165"
    assert result[0].display == "Type 2 DM w/ hyperglycemia"


@patch("hyperscribe.scribe.api.session_view.ConditionModel")
def test_load_active_patient_conditions_skips_conditions_with_no_codings(mock_condition: MagicMock) -> None:
    """An active condition with no codings at all is skipped -- it has nothing
    we can use as a hint. This mirrors the existing get_patient_conditions
    endpoint's behavior."""
    from hyperscribe.scribe.api.session_view import _load_active_patient_conditions

    cond_no_codings = MagicMock()
    cond_no_codings.id = "active-uuid-1"
    cond_no_codings.clinical_status = "active"
    cond_no_codings.codings.all.return_value = []
    _stub_condition_queryset(mock_condition, [cond_no_codings])

    result = _load_active_patient_conditions("patient-key-1")

    assert result == []


@patch("hyperscribe.scribe.api.session_view.ConditionModel")
def test_load_active_patient_conditions_falls_back_to_first_coding_when_no_icd10(
    mock_condition: MagicMock,
) -> None:
    """When only SNOMED is present (no ICD-10), we still return the entry but
    with the SNOMED code. The downstream matcher will filter it out (its rule
    requires same 3-char ICD-10 root) -- but we don't drop it here, to mirror
    the existing get_patient_conditions endpoint exactly."""
    from hyperscribe.scribe.api.session_view import _load_active_patient_conditions

    cond = MagicMock()
    cond.id = "active-uuid-1"
    cond.clinical_status = "active"
    snomed_coding = MagicMock(system="http://snomed.info/sct", code="44054006", display="DM type 2")
    cond.codings.all.return_value = [snomed_coding]
    _stub_condition_queryset(mock_condition, [cond])

    result = _load_active_patient_conditions("patient-key-1")

    assert len(result) == 1
    assert result[0].code == "44054006"
    assert result[0].display == "DM type 2"


@patch("hyperscribe.scribe.api.session_view.ConditionModel")
def test_load_active_patient_conditions_empty_patient_id(mock_condition: MagicMock) -> None:
    """An empty patient_id returns empty without touching the ORM. This is
    the post_generate_summary defensive path -- some callers (e.g. ad-hoc
    flows) may not have a patient_id in the request body."""
    from hyperscribe.scribe.api.session_view import _load_active_patient_conditions

    result = _load_active_patient_conditions("")

    assert result == []
    mock_condition.objects.active.assert_not_called()


@patch("hyperscribe.scribe.api.session_view.ConditionModel")
def test_load_active_patient_conditions_carries_system(mock_condition: MagicMock) -> None:
    """The ``system`` field on the chosen coding rides along on the result.

    ``get_patient_conditions`` (the public endpoint the frontend's belt
    fetches against) shapes the response with a ``system`` key, so the
    helper must thread it through. Without this guard a refactor dropping
    ``system`` from the dataclass would silently strip the field from the
    endpoint's JSON shape."""
    from hyperscribe.scribe.api.session_view import _load_active_patient_conditions

    cond = MagicMock()
    cond.id = "active-uuid-1"
    cond.clinical_status = "active"
    icd_coding = MagicMock(system="ICD-10", code="E1165", display="Type 2 DM")
    cond.codings.all.return_value = [icd_coding]
    _stub_condition_queryset(mock_condition, [cond])

    result = _load_active_patient_conditions("patient-key-1")

    assert result[0].system == "ICD-10"


# --- /patient-conditions ---


@patch("hyperscribe.scribe.api.session_view.retired_icd10_codes", return_value=frozenset())
@patch("hyperscribe.scribe.api.session_view._load_active_patient_conditions")
def test_get_patient_conditions_uses_shared_loader(mock_load: MagicMock, _retired: MagicMock) -> None:
    """The ``/patient-conditions`` endpoint and ``post_generate_summary`` must
    fetch the patient's active problem list through the same helper, so a
    schema change can't be visible to one and invisible to the other.

    This test pins the wiring: it stubs ``_load_active_patient_conditions``
    and asserts the endpoint's JSON shape matches the previous response
    (``condition_id``, ``code``, ``formatted_code``, ``display``, ``system``).
    A regression that bypassed the helper would have to also bypass this
    assertion to ship."""
    from hyperscribe.scribe.commands.problem_list_match import ActivePatientCondition

    mock_load.return_value = [
        ActivePatientCondition(
            condition_id="active-1",
            code="E1165",
            display="Type 2 DM w/ hyperglycemia",
            system="ICD-10",
        )
    ]

    view = _helper_instance()
    view.request = SimpleNamespace(query_params={"patient_id": "patient-key-1"}, headers={}, body=b"")
    result = view.get_patient_conditions()

    assert result[0].status_code == HTTPStatus.OK
    data = json.loads(result[0].content)
    assert data["conditions"] == [
        {
            "condition_id": "active-1",
            "code": "E1165",
            "formatted_code": "E11.65",
            "display": "Type 2 DM w/ hyperglycemia",
            "system": "ICD-10",
            "retired": False,
        }
    ]
    mock_load.assert_called_once_with("patient-key-1")


@patch("hyperscribe.scribe.api.session_view.retired_icd10_codes", return_value=frozenset({"G20"}))
@patch("hyperscribe.scribe.api.session_view._load_active_patient_conditions")
def test_get_patient_conditions_marks_retired_codes(mock_load: MagicMock, _retired: MagicMock) -> None:
    """A condition with a retired code is still listed, so it can be resolved or linked to an
    order, but it is marked because it can't be assessed."""
    from hyperscribe.scribe.commands.problem_list_match import ActivePatientCondition

    mock_load.return_value = [
        ActivePatientCondition(condition_id="c1", code="G20", display="Parkinson's disease", system="ICD-10"),
        ActivePatientCondition(condition_id="c2", code="E1165", display="Type 2 DM", system="ICD-10"),
    ]
    view = _helper_instance()
    view.request = SimpleNamespace(query_params={"patient_id": "patient-key-1"}, headers={}, body=b"")
    data = json.loads(view.get_patient_conditions()[0].content)
    assert [(c["condition_id"], c["retired"]) for c in data["conditions"]] == [("c1", True), ("c2", False)]


@patch("hyperscribe.scribe.api.session_view.retired_icd10_codes", return_value=frozenset({"G20"}))
@patch("hyperscribe.scribe.api.session_view.science_http")
def test_get_search_diagnoses_leaves_out_retired_codes(mock_http: MagicMock, _retired: MagicMock) -> None:
    mock_http.get_json.return_value.json.return_value = {
        "results": [
            {"icd10_code": "G20", "icd10_text": "Parkinson's disease", "score": 2},
            {"icd10_code": "G20A1", "icd10_text": "Parkinson's disease without dyskinesia", "score": 1},
        ]
    }
    view = _helper_instance()
    view.request = SimpleNamespace(query_params={"query": "parkinson"}, headers={}, body=b"")
    data = json.loads(view.get_search_diagnoses()[0].content)
    assert [r["code"] for r in data["results"]] == ["G20A1"]


def test_get_patient_conditions_missing_patient_id() -> None:
    """Without ``patient_id`` the endpoint returns 400 -- preserved from the
    pre-refactor implementation."""
    view = _helper_instance()
    view.request = SimpleNamespace(query_params={}, headers={}, body=b"")
    result = view.get_patient_conditions()

    assert result[0].status_code == HTTPStatus.BAD_REQUEST
    assert "patient_id is required" in json.loads(result[0].content)["error"]


# --- /patient-medications ---


def _stub_sig_queryset(mock_model: MagicMock, rows: list[dict[str, Any]], *, active: bool = False) -> None:
    """Wire a mocked Prescription / MedicationStatement so its filter chain returns
    the given ``.values()`` rows. ``active=True`` inserts the ``.active()`` hop the
    Prescription queryset has and the MedicationStatement queryset does not."""
    chain = mock_model.objects.filter.return_value
    if active:
        chain = chain.active.return_value
    chain.order_by.return_value.values.return_value = rows


@patch("hyperscribe.scribe.api.session_view.MedicationStatement")
@patch("hyperscribe.scribe.api.session_view.Prescription")
def test_latest_sigs_prefers_the_prescription_over_the_statement(
    mock_prescription: MagicMock,
    mock_statement: MagicMock,
) -> None:
    """A prescription outranks a medication statement for the same medication,
    mirroring home-app's ``Medication.latest_sig``. A patient who was prescribed a
    drug and also self-reported it must show the prescribed directions."""
    from hyperscribe.scribe.api.session_view import _latest_sigs_by_medication

    _stub_sig_queryset(
        mock_prescription,
        [{"medication_id": 11, "sig_original_input": "Take 1 tablet by mouth daily"}],
        active=True,
    )
    _stub_sig_queryset(mock_statement, [{"medication_id": 11, "sig_original_input": "Patient reports 1 tab qhs"}])

    assert _latest_sigs_by_medication([11]) == {11: "Take 1 tablet by mouth daily"}


@patch("hyperscribe.scribe.api.session_view.MedicationStatement")
@patch("hyperscribe.scribe.api.session_view.Prescription")
def test_latest_sigs_falls_back_to_the_statement(
    mock_prescription: MagicMock,
    mock_statement: MagicMock,
) -> None:
    """A medication recorded rather than prescribed still gets directions. This is
    the common case on a stop-medication list, which is why the statement source is
    worth the second query."""
    from hyperscribe.scribe.api.session_view import _latest_sigs_by_medication

    _stub_sig_queryset(mock_prescription, [], active=True)
    _stub_sig_queryset(mock_statement, [{"medication_id": 12, "sig_original_input": "Patient reports 1 tab qhs"}])

    assert _latest_sigs_by_medication([12]) == {12: "Patient reports 1 tab qhs"}


@patch("hyperscribe.scribe.api.session_view.MedicationStatement")
@patch("hyperscribe.scribe.api.session_view.Prescription")
def test_latest_sigs_newest_row_wins_within_a_source(
    mock_prescription: MagicMock,
    mock_statement: MagicMock,
) -> None:
    """Rows arrive oldest-first, so the last one for a medication overwrites the
    earlier ones. This is what makes one bulk query per source equivalent to a
    per-medication 'latest' lookup."""
    from hyperscribe.scribe.api.session_view import _latest_sigs_by_medication

    _stub_sig_queryset(
        mock_prescription,
        [
            {"medication_id": 13, "sig_original_input": "Old directions"},
            {"medication_id": 13, "sig_original_input": "Current directions"},
        ],
        active=True,
    )
    _stub_sig_queryset(mock_statement, [])

    assert _latest_sigs_by_medication([13]) == {13: "Current directions"}


@patch("hyperscribe.scribe.api.session_view.MedicationStatement")
@patch("hyperscribe.scribe.api.session_view.Prescription")
def test_latest_sigs_returns_empty_string_when_no_source_has_one(
    mock_prescription: MagicMock,
    mock_statement: MagicMock,
) -> None:
    """Every requested medication gets a key, so callers can use ``[]`` lookups
    without a default. A medication with no directions on file renders as its name
    alone rather than with a dangling separator."""
    from hyperscribe.scribe.api.session_view import _latest_sigs_by_medication

    _stub_sig_queryset(mock_prescription, [{"medication_id": 14, "sig_original_input": ""}], active=True)
    _stub_sig_queryset(mock_statement, [])

    assert _latest_sigs_by_medication([14, 15]) == {14: "", 15: ""}


@patch("hyperscribe.scribe.api.session_view.MedicationStatement")
@patch("hyperscribe.scribe.api.session_view.Prescription")
def test_latest_sigs_skips_the_orm_for_an_empty_list(
    mock_prescription: MagicMock,
    mock_statement: MagicMock,
) -> None:
    """A patient with no active medications costs zero queries."""
    from hyperscribe.scribe.api.session_view import _latest_sigs_by_medication

    assert _latest_sigs_by_medication([]) == {}
    mock_prescription.objects.filter.assert_not_called()
    mock_statement.objects.filter.assert_not_called()


@patch("hyperscribe.scribe.api.session_view._latest_sigs_by_medication")
@patch("hyperscribe.scribe.api.session_view.Medication")
def test_get_patient_medications_carries_the_sig(
    mock_medication: MagicMock,
    mock_sigs: MagicMock,
) -> None:
    """The endpoint adds ``sig`` alongside the pre-existing ``id`` and ``name``, and
    asks for every medication's directions in one call rather than per row (the
    N+1 the refill endpoint still has). ``sig`` is what lets the stop-medication
    picker tell apart two entries of the same drug."""
    first = MagicMock(dbid=11)
    first.id = "med-uuid-1"
    first.codings.all.return_value = [MagicMock(dbid=1, display="Lisinopril 10 mg tablet")]
    second = MagicMock(dbid=12)
    second.id = "med-uuid-2"
    second.codings.all.return_value = [MagicMock(dbid=2, display="Lisinopril 10 mg tablet")]
    mock_medication.objects.filter.return_value.prefetch_related.return_value = [first, second]
    mock_sigs.return_value = {11: "Take 1 tablet by mouth daily", 12: "Take 2 tablets by mouth at bedtime"}

    view = _helper_instance()
    view.request = SimpleNamespace(query_params={"patient_id": "patient-key-1"}, headers={}, body=b"")
    result = view.get_patient_medications()

    assert result[0].status_code == HTTPStatus.OK
    assert json.loads(result[0].content)["medications"] == [
        {"id": "med-uuid-1", "name": "Lisinopril 10 mg tablet", "sig": "Take 1 tablet by mouth daily"},
        {"id": "med-uuid-2", "name": "Lisinopril 10 mg tablet", "sig": "Take 2 tablets by mouth at bedtime"},
    ]
    mock_sigs.assert_called_once_with([11, 12])


@patch("hyperscribe.scribe.api.session_view._latest_sigs_by_medication")
@patch("hyperscribe.scribe.api.session_view.Medication")
def test_get_patient_medications_skips_medications_without_a_coding(
    mock_medication: MagicMock,
    mock_sigs: MagicMock,
) -> None:
    """A medication with no coding has no name to show and is dropped, unchanged
    from before. Its dbid is still passed to the sig lookup, which is harmless and
    keeps the list a single pass over the queryset."""
    coded = MagicMock(dbid=11)
    coded.id = "med-uuid-1"
    coded.codings.all.return_value = [MagicMock(dbid=1, display="Lisinopril 10 mg tablet")]
    uncoded = MagicMock(dbid=12)
    uncoded.id = "med-uuid-2"
    uncoded.codings.all.return_value = []
    mock_medication.objects.filter.return_value.prefetch_related.return_value = [coded, uncoded]
    mock_sigs.return_value = {11: "Take 1 tablet by mouth daily", 12: ""}

    view = _helper_instance()
    view.request = SimpleNamespace(query_params={"patient_id": "patient-key-1"}, headers={}, body=b"")
    result = view.get_patient_medications()

    assert json.loads(result[0].content)["medications"] == [
        {"id": "med-uuid-1", "name": "Lisinopril 10 mg tablet", "sig": "Take 1 tablet by mouth daily"},
    ]


@patch("hyperscribe.scribe.api.session_view._latest_sigs_by_medication")
@patch("hyperscribe.scribe.api.session_view.Medication")
def test_get_patient_medications_picks_the_lowest_dbid_coding(
    mock_medication: MagicMock,
    mock_sigs: MagicMock,
) -> None:
    """With more than one coding the lowest dbid wins, regardless of the order the
    prefetch returned them in.

    This pins the swap away from ``.codings.first()``, which was quietly defeating
    the ``prefetch_related`` and costing a query per medication. ``first()`` sorted
    an unordered related queryset by pk, so reading the prefetched rows instead has
    to keep that tie-break or a medication with several codings could start showing
    a different name."""
    med = MagicMock(dbid=11)
    med.id = "med-uuid-1"
    med.codings.all.return_value = [
        MagicMock(dbid=7, display="Second coding"),
        MagicMock(dbid=3, display="First coding"),
    ]
    mock_medication.objects.filter.return_value.prefetch_related.return_value = [med]
    mock_sigs.return_value = {11: ""}

    view = _helper_instance()
    view.request = SimpleNamespace(query_params={"patient_id": "patient-key-1"}, headers={}, body=b"")
    result = view.get_patient_medications()

    assert json.loads(result[0].content)["medications"][0]["name"] == "First coding"
    med.codings.first.assert_not_called()


@patch("hyperscribe.scribe.api.session_view.AllergyIntolerance")
def test_get_patient_allergies_picks_the_lowest_dbid_coding(mock_allergy: MagicMock) -> None:
    """Same prefetch-preserving pick on the allergy endpoint, which had the identical
    ``.codings.first()`` problem and no test coverage at all before this."""
    allergy = MagicMock(dbid=21)
    allergy.id = "allergy-uuid-1"
    allergy.codings.all.return_value = [
        MagicMock(dbid=9, display="Second coding"),
        MagicMock(dbid=4, display="Penicillin G"),
    ]
    mock_allergy.objects.filter.return_value.prefetch_related.return_value = [allergy]

    view = _helper_instance()
    view.request = SimpleNamespace(query_params={"patient_id": "patient-key-1"}, headers={}, body=b"")
    result = view.get_patient_allergies()

    assert json.loads(result[0].content)["allergies"] == [{"id": "allergy-uuid-1", "name": "Penicillin G"}]
    allergy.codings.first.assert_not_called()


@patch("hyperscribe.scribe.api.session_view.AllergyIntolerance")
def test_get_patient_allergies_skips_allergies_without_a_coding(mock_allergy: MagicMock) -> None:
    """An allergy with no coding has no name to show and is dropped, unchanged."""
    allergy = MagicMock(dbid=21)
    allergy.id = "allergy-uuid-1"
    allergy.codings.all.return_value = []
    mock_allergy.objects.filter.return_value.prefetch_related.return_value = [allergy]

    view = _helper_instance()
    view.request = SimpleNamespace(query_params={"patient_id": "patient-key-1"}, headers={}, body=b"")
    result = view.get_patient_allergies()

    assert json.loads(result[0].content)["allergies"] == []


@patch("hyperscribe.scribe.api.session_view.Medication")
def test_get_patient_medications_missing_patient_id(mock_medication: MagicMock) -> None:
    """Without ``patient_id`` the endpoint returns 400 without touching the ORM."""
    view = _helper_instance()
    view.request = SimpleNamespace(query_params={}, headers={}, body=b"")
    result = view.get_patient_medications()

    assert result[0].status_code == HTTPStatus.BAD_REQUEST
    assert "patient_id is required" in json.loads(result[0].content)["error"]
    mock_medication.objects.filter.assert_not_called()


# --- /patient-medications-for-refill ---


def _refill_medication(dbid: int, uuid: str, display: str) -> MagicMock:
    """A medication row carrying the FDB coding the refill endpoint requires."""
    med = MagicMock(dbid=dbid, national_drug_code="ndc-1", potency_unit_code="C48542")
    med.id = uuid
    med.codings.all.return_value = [MagicMock(system="http://www.fdbhealth.com/", code="12345", display=display)]
    return med


@patch("hyperscribe.scribe.api.session_view._latest_sigs_by_medication")
@patch("hyperscribe.scribe.api.session_view.Prescription")
@patch("hyperscribe.scribe.api.session_view.Medication")
def test_refill_medications_fall_back_to_the_statement_sig(
    mock_medication: MagicMock,
    mock_prescription: MagicMock,
    mock_sigs: MagicMock,
) -> None:
    """A medication recorded through the Medication Statement command has no
    Prescription row, so the prescription lookup returns None and every field it
    supplies is empty. The sig still has to arrive, because it is the only thing
    telling two entries of the same drug apart in the refill and adjust picker."""
    mock_medication.objects.filter.return_value.prefetch_related.return_value = [
        _refill_medication(11, "med-uuid-1", "Lisinopril 10 mg tablet")
    ]
    mock_prescription.objects.filter.return_value.order_by.return_value.first.return_value = None
    mock_sigs.return_value = {11: "Patient reports 1 tab qhs"}

    view = _helper_instance()
    view.request = SimpleNamespace(query_params={"patient_id": "patient-key-1"}, headers={}, body=b"")
    result = view.get_patient_medications_for_refill()

    medication = json.loads(result[0].content)["medications"][0]
    assert medication["sig"] == "Patient reports 1 tab qhs"
    # The rest of the prescription-sourced fields stay empty: there is no prescription
    # to take a quantity or a day supply from, and inventing one would be worse.
    assert medication["quantity_to_dispense"] is None
    assert medication["days_supply"] is None
    assert medication["refills"] is None


@patch("hyperscribe.scribe.api.session_view._latest_sigs_by_medication")
@patch("hyperscribe.scribe.api.session_view.Prescription")
@patch("hyperscribe.scribe.api.session_view.Medication")
def test_refill_medications_keep_the_prescription_sig_when_there_is_one(
    mock_medication: MagicMock,
    mock_prescription: MagicMock,
    mock_sigs: MagicMock,
) -> None:
    """The fallback never overrides a prescription. The sig shown in the option has
    to be the one the form pre-fills, and the pre-fill takes its quantity, day
    supply and refills from this same prescription row."""
    mock_medication.objects.filter.return_value.prefetch_related.return_value = [
        _refill_medication(11, "med-uuid-1", "Lisinopril 10 mg tablet")
    ]
    rx = MagicMock(
        sig_original_input="Take 1 tablet by mouth daily",
        dispense_quantity=30.0,
        duration_in_days=30,
        count_of_refills_allowed=3,
        generic_substitutions_allowed=True,
        note_to_pharmacist="",
    )
    mock_prescription.objects.filter.return_value.order_by.return_value.first.return_value = rx
    mock_sigs.return_value = {11: "Patient reports 1 tab qhs"}

    view = _helper_instance()
    view.request = SimpleNamespace(query_params={"patient_id": "patient-key-1"}, headers={}, body=b"")
    result = view.get_patient_medications_for_refill()

    medication = json.loads(result[0].content)["medications"][0]
    assert medication["sig"] == "Take 1 tablet by mouth daily"
    assert medication["quantity_to_dispense"] == 30.0


@patch("hyperscribe.scribe.api.session_view._latest_sigs_by_medication")
@patch("hyperscribe.scribe.api.session_view.Prescription")
@patch("hyperscribe.scribe.api.session_view.Medication")
def test_refill_medications_fall_back_when_the_prescription_sig_is_blank(
    mock_medication: MagicMock,
    mock_prescription: MagicMock,
    mock_sigs: MagicMock,
) -> None:
    """A prescription row with an empty sig is no better than no prescription for
    telling entries apart, so the fallback applies there too."""
    mock_medication.objects.filter.return_value.prefetch_related.return_value = [
        _refill_medication(11, "med-uuid-1", "Lisinopril 10 mg tablet")
    ]
    rx = MagicMock(
        sig_original_input="",
        dispense_quantity=30.0,
        duration_in_days=30,
        count_of_refills_allowed=3,
        generic_substitutions_allowed=True,
        note_to_pharmacist="",
    )
    mock_prescription.objects.filter.return_value.order_by.return_value.first.return_value = rx
    mock_sigs.return_value = {11: "Patient reports 1 tab qhs"}

    view = _helper_instance()
    view.request = SimpleNamespace(query_params={"patient_id": "patient-key-1"}, headers={}, body=b"")
    result = view.get_patient_medications_for_refill()

    assert json.loads(result[0].content)["medications"][0]["sig"] == "Patient reports 1 tab qhs"


@patch("hyperscribe.scribe.api.session_view._latest_sigs_by_medication")
@patch("hyperscribe.scribe.api.session_view.Prescription")
@patch("hyperscribe.scribe.api.session_view.Medication")
def test_refill_medications_report_no_sig_when_no_source_has_one(
    mock_medication: MagicMock,
    mock_prescription: MagicMock,
    mock_sigs: MagicMock,
) -> None:
    """With neither a prescription nor a statement the sig is empty, and the option
    renders as the drug name alone rather than with a dangling separator."""
    mock_medication.objects.filter.return_value.prefetch_related.return_value = [
        _refill_medication(11, "med-uuid-1", "Atorvastatin 20 mg tablet")
    ]
    mock_prescription.objects.filter.return_value.order_by.return_value.first.return_value = None
    mock_sigs.return_value = {11: ""}

    view = _helper_instance()
    view.request = SimpleNamespace(query_params={"patient_id": "patient-key-1"}, headers={}, body=b"")
    result = view.get_patient_medications_for_refill()

    assert json.loads(result[0].content)["medications"][0]["sig"] == ""


@patch("hyperscribe.scribe.api.session_view._latest_sigs_by_medication")
@patch("hyperscribe.scribe.api.session_view.Medication")
def test_refill_medications_skip_medications_without_an_fdb_coding(
    mock_medication: MagicMock,
    mock_sigs: MagicMock,
) -> None:
    """Unchanged behavior: a refill needs an FDB code, so a medication without one is
    dropped. Pinned here because the sig lookup now runs before this filter."""
    uncoded = MagicMock(dbid=12)
    uncoded.id = "med-uuid-2"
    uncoded.codings.all.return_value = [MagicMock(system="http://www.nlm.nih.gov/research/umls/rxnorm", code="1")]
    mock_medication.objects.filter.return_value.prefetch_related.return_value = [uncoded]
    mock_sigs.return_value = {12: "Patient reports 1 tab qhs"}

    view = _helper_instance()
    view.request = SimpleNamespace(query_params={"patient_id": "patient-key-1"}, headers={}, body=b"")
    result = view.get_patient_medications_for_refill()

    assert json.loads(result[0].content)["medications"] == []


def test_refill_medications_missing_patient_id() -> None:
    """Without ``patient_id`` the endpoint returns 400."""
    view = _helper_instance()
    view.request = SimpleNamespace(query_params={}, headers={}, body=b"")
    result = view.get_patient_medications_for_refill()

    assert result[0].status_code == HTTPStatus.BAD_REQUEST
    assert "patient_id is required" in json.loads(result[0].content)["error"]


# --- /extract-commands ---


def test_extract_commands_success() -> None:
    view = _helper_instance()
    view.request = SimpleNamespace(
        body=json.dumps(
            {
                "note": {
                    "title": "Note",
                    "sections": [
                        {"key": "chief_complaint", "title": "Chief Complaint", "text": "Back pain for 3 weeks."},
                        {"key": "history_of_present_illness", "title": "HPI", "text": "Radiates to left leg."},
                        {"key": "vitals", "title": "Vitals", "text": "BP 120/80, HR 72"},
                        {"key": "plan", "title": "Plan", "text": "Start naproxen. Order MRI."},
                    ],
                }
            }
        )
    )
    result = view.post_extract_commands()

    assert result[0].status_code == HTTPStatus.OK
    data = json.loads(result[0].content)
    commands = data["commands"]
    types = [c["command_type"] for c in commands]
    assert types == ["rfv", "hpi", "vitals", "plan"]
    assert commands[0]["data"]["comment"] == "Back pain for 3 weeks."
    assert commands[0]["section_key"] == "chief_complaint"
    assert commands[1]["data"]["narrative"] == "Radiates to left leg."
    assert commands[1]["section_key"] == "history_of_present_illness"
    assert commands[2]["data"]["blood_pressure_systole"] == 120
    assert commands[2]["data"]["pulse"] == 72
    assert commands[2]["section_key"] == "vitals"
    assert commands[3]["data"]["narrative"] == "Start naproxen. Order MRI."
    assert commands[3]["section_key"] == "plan"
    assert all(c["selected"] is True for c in commands)
    assert all(c["already_documented"] is False for c in commands)


def test_extract_commands_empty_note() -> None:
    view = _helper_instance()
    view.request = SimpleNamespace(body=json.dumps({"note": {"title": "Empty", "sections": []}}))
    result = view.post_extract_commands()

    assert result[0].status_code == HTTPStatus.OK
    data = json.loads(result[0].content)
    assert data["commands"] == []


def test_extract_commands_invalid_json() -> None:
    view = _helper_instance()
    view.request = SimpleNamespace(body="not-json")
    result = view.post_extract_commands()

    assert result[0].status_code == HTTPStatus.BAD_REQUEST
    assert "Invalid JSON" in json.loads(result[0].content)["error"]


# --- /insert-commands ---


def test_summary_js_cache_flip_to_approved_true_is_unconditional_on_success() -> None:
    """KOALA-5485 cache-flip regression: in ``handleInsert``'s
    ``/insert-commands`` success branch, the ``saveSummaryToCache(...true...)``
    call must fire UNCONDITIONALLY - NOT gated on ``data.attempted.length > 0``.

    Edge case: in amend-mode where the user saves with zero edits in any
    editable section (or empty-note approval), ``data.attempted`` is empty.
    If the cache write is gated on ``data.attempted.length > 0``,
    ``setApproved(true)`` updates React state in memory but the cache holds
    ``approved=false`` - on page reload the UI reverts to pre-approval.

    Pinning approach (structural-static, since this repo has no JS test
    framework): two assertions, both required:
      1. The marker comment ``CACHE_FLIP_UNCONDITIONAL_ON_APPROVE_SUCCESS`` is
         present (intent / trace marker for future maintainers).
      2. Inside ``handleInsert``'s success branch, a ``saveSummaryToCache(...true...)``
         call appears AFTER the closing brace of the
         ``if (data.attempted && data.attempted.length > 0) {...}`` block - i.e.,
         a sibling, not a child. If the call is moved back inside the gate, this
         assertion fails.

    Behavioral caveat: this is a structural pin, not a runtime behavioral pin.
    It does NOT execute the React code. A regression that deletes the comment
    while keeping the call gets caught by (1); a regression that moves the call
    back inside the gate while keeping the comment gets caught by (2). A
    behavioral pin would require a JS test infra, which is out of scope.
    """
    from pathlib import Path

    summary_js = Path(__file__).resolve().parents[4] / "hyperscribe" / "scribe" / "static" / "summary.js"
    src = summary_js.read_text()

    # (1) Marker comment - intent / trace breadcrumb.
    assert "CACHE_FLIP_UNCONDITIONAL_ON_APPROVE_SUCCESS" in src, (
        "summary.js handleInsert success branch is missing the "
        "CACHE_FLIP_UNCONDITIONAL_ON_APPROVE_SUCCESS marker. Without the "
        "unconditional write, amend-mode Save with zero edits leaves the cache "
        "at approved=false, so a page reload reverts the UI. Add a "
        "saveSummaryToCache(..., true, ...) on the success branch, OUTSIDE the "
        "`if (data.attempted && data.attempted.length > 0)` gate. Mark it with "
        "the CACHE_FLIP_UNCONDITIONAL_ON_APPROVE_SUCCESS comment."
    )

    # (2) Structural: the `if (data.attempted && data.attempted.length > 0) {...}`
    # block must be CLOSED before an unconditional saveSummaryToCache(..., true, ...)
    # call. If the call moves back inside the gate, the close brace of the gate
    # comes AFTER the call.
    gate_marker = "if (data.attempted && data.attempted.length > 0) {"
    gate_idx = src.find(gate_marker)
    assert gate_idx != -1, (
        "Expected to find the `if (data.attempted && data.attempted.length > 0) {` "
        "guard inside handleInsert. If this gate has been removed entirely, "
        "that's also a valid fix - update the test."
    )

    # Walk forward from after the gate's opening brace, counting braces, to find
    # its matching close.
    open_brace_pos = gate_idx + len(gate_marker) - 1  # position of the `{`
    depth = 0
    close_pos = -1
    for i in range(open_brace_pos, len(src)):
        if src[i] == "{":
            depth += 1
        elif src[i] == "}":
            depth -= 1
            if depth == 0:
                close_pos = i
                break
    assert close_pos != -1, "Could not find matching close brace for the data.attempted gate"

    # Match `saveSummaryToCache(noteData, <any>, true,` with `true` as the third arg.
    # This is the post-insert success cache flip. The amend-branch cache write is
    # earlier in the file (before the gate), so it doesn't show up in `after_gate`.
    after_gate = src[close_pos + 1 :]
    unconditional_pattern = re.compile(r"saveSummaryToCache\s*\(\s*noteData\s*,[^,]+,\s*true\s*,")
    assert unconditional_pattern.search(after_gate), (
        "The unconditional `saveSummaryToCache(noteData, ..., true, ...)` call "
        "must appear OUTSIDE (after the closing brace of) the "
        "`if (data.attempted && data.attempted.length > 0) {...}` block in "
        "handleInsert's success branch. Currently it appears to be missing or "
        "still nested inside the gate - which leaves amend-mode-zero-edits at "
        "cache.approved=false."
    )


def test_summary_js_restores_command_buttons_before_close_modal() -> None:
    """KOALA-5808: the approve path must restore the chart-section command
    buttons BEFORE it posts CLOSE_MODAL, because the CLOSE_MODAL tab change
    never reaches this iframe.

    Why the NOTE_TAB_CHANGE handler doesn't cover it: CLOSE_MODAL does switch
    the note back to its body tab (NoteTabsContext.onCloseApplication ->
    setActiveIndex(applications.length)), which fires a NOTE_TAB_CHANGE with
    tab='note'. But home-app clears the app's frameData in the same commit
    (NoteApplicationIframe.onCloseMessage), and the iframe ref cleanup nulls
    the MessageChannel port (useMessageChannelBroker) during the mutation
    phase - before the passive effect that broadcasts the tab change. The
    broadcast is a silent no-op, so without an explicit restore here the
    buttons stay hidden after "Confirm & Add to note", recoverable only by a
    Scribe/Note tab round-trip or a page reload.

    Structural-static pin, matching the other summary.js pins in this module
    (no JS test framework for this file). Two assertions:
      1. The RESTORE_BUTTONS_BEFORE_CLOSE_MODAL marker is present.
      2. A POST to /configure-command-buttons carrying ``hidden: false``
         appears BEFORE the ``CLOSE_MODAL`` postMessage. Ordering is the whole
         point - after the close, this component is unmounted.

    Caveat: structural, not behavioral. It does not execute the React code and
    cannot prove the fetch is awaited or that the response is honoured.
    """
    from pathlib import Path

    summary_js = Path(__file__).resolve().parents[4] / "hyperscribe" / "scribe" / "static" / "summary.js"
    src = summary_js.read_text()

    # (1) Marker comment - intent / trace breadcrumb.
    assert "RESTORE_BUTTONS_BEFORE_CLOSE_MODAL" in src, (
        "summary.js is missing the RESTORE_BUTTONS_BEFORE_CLOSE_MODAL marker. "
        "Without an explicit restore before CLOSE_MODAL, the chart-section "
        "command buttons stay hidden after the provider approves the summary - "
        "the CLOSE_MODAL tab change cannot reach this iframe because its "
        "MessageChannel port is already closed. Re-add the "
        "POST /configure-command-buttons {hidden: false} ahead of the "
        "CLOSE_MODAL postMessage and mark it with this comment."
    )

    # (2) Structural: the restore POST must precede the CLOSE_MODAL postMessage.
    close_modal_idx = src.find("type: 'CLOSE_MODAL'")
    assert close_modal_idx != -1, (
        "Expected a `type: 'CLOSE_MODAL'` postMessage in summary.js. If the "
        "approve flow no longer closes the modal, this pin needs updating."
    )

    restore_pattern = re.compile(r"configure-command-buttons(?:.|\n){0,400}?hidden:\s*false")
    restore_match = restore_pattern.search(src[:close_modal_idx])
    assert restore_match, (
        "No `POST /configure-command-buttons` with `hidden: false` found BEFORE "
        "the CLOSE_MODAL postMessage in summary.js. Ordering matters: once "
        "CLOSE_MODAL lands, home-app unmounts this iframe and closes its port, "
        "so a restore issued after it is dropped and the buttons stay hidden."
    )


def test_summary_js_stamps_accepted_recommendations_after_insert_commands() -> None:
    """KOALA-5634 ADDITIONAL COMMANDS duplicate regression (recommendations leg).

    Bug: accepted recommendations (medication_statement, allergy, refer, task,
    prescribe-via-rec) get POSTed to ``/insert-commands`` alongside scribe-side
    commands, land successfully on the chart, but the post-success stamping
    loop in ``handleInsert`` only iterates ``workingCommands`` - never
    ``recommendations``. The recs stay with no ``command_uuid`` /
    ``already_documented`` locally. The next ``syncNoteCommands`` (fires on
    note-tab change, on mount, and after the cache load) fetches the same
    uuids back from ``/note-commands``, can't match them against any local
    state, and appends them under ``ADDITIONAL COMMANDS`` as
    ``section_key=from_the_note`` cards - duplicating every accepted rec the
    user just approved.

    Two structural pins, both required:
      1. Marker comment ``KOALA_5634_STAMP_RECOMMENDATIONS_ON_APPROVE`` is
         present in ``summary.js`` (intent breadcrumb for future maintainers).
      2. Inside ``handleInsert``'s success branch, a ``setRecommendations(``
         call appears AFTER the existing ``setCommands(updatedCommands)`` call
         and BEFORE the unconditional ``saveSummaryToCache(...true...)`` post-
         success cache write. This pins the stamping order: stamp first, then
         persist the stamped state.

    Behavioral caveat: structural pin only - it does NOT execute React code.
    A regression that deletes the marker but keeps the stamping is caught by
    (1). A regression that removes ``setRecommendations`` from the success
    branch is caught by (2). A behavioral pin would require JS test infra
    (out of scope for this repo).
    """
    from pathlib import Path

    summary_js = Path(__file__).resolve().parents[4] / "hyperscribe" / "scribe" / "static" / "summary.js"
    src = summary_js.read_text()

    # (1) Marker comment - intent / trace breadcrumb.
    assert "KOALA_5634_STAMP_RECOMMENDATIONS_ON_APPROVE" in src, (
        "summary.js handleInsert success branch is missing the "
        "KOALA_5634_STAMP_RECOMMENDATIONS_ON_APPROVE marker. Without re-stamping "
        "accepted recommendations with command_uuid + already_documented after "
        "/insert-commands success, the next syncNoteCommands appends every "
        "accepted rec as a from_the_note duplicate under ADDITIONAL COMMANDS. "
        "Restore the setRecommendations(...) call alongside the existing "
        "setCommands(...) stamp pass and tag it with the marker."
    )

    # (2) Structural: setCommands(updatedCommands) must be followed by a recs
    # stamp call (commitRecommendations(...) post round-2 extraction, or
    # setRecommendations(...) pre-extraction — accept either so this pin
    # survives the helper extraction without losing teeth on the ordering
    # invariant). That stamp must come BEFORE the unconditional success cache
    # write so the cached payload reflects the stamped state.
    set_commands_idx = src.find("setCommands(updatedCommands)")
    assert set_commands_idx != -1, (
        "Expected to find the `setCommands(updatedCommands)` stamp call inside "
        "handleInsert's /insert-commands success branch. If the stamp variable "
        "has been renamed, update this pin."
    )

    after_set_commands = src[set_commands_idx:]
    recs_stamp_pattern = re.compile(r"(commitRecommendations|setRecommendations)\(")
    recs_stamp_match = recs_stamp_pattern.search(after_set_commands)
    assert recs_stamp_match is not None, (
        "Missing recs stamp call (commitRecommendations(...) or "
        "setRecommendations(...)) after setCommands(updatedCommands) in "
        "handleInsert's success branch. Accepted recommendations need to be "
        "stamped with their server-assigned command_uuid alongside the "
        "workingCommands stamp pass - otherwise syncNoteCommands re-appends "
        "them as ADDITIONAL COMMANDS duplicates (KOALA-5634)."
    )

    set_recs_idx = set_commands_idx + recs_stamp_match.start()

    # The unconditional cache write (pinned by the KOALA-5485 test above) is the
    # post-success persistence point. The recs stamp must run BEFORE it so the
    # cached recommendations array carries the new uuids; otherwise a reload
    # restores the un-stamped state and the next sync duplicates the recs.
    unconditional_cache_pattern = re.compile(r"saveSummaryToCache\s*\(\s*noteData\s*,[^,]+,\s*true\s*,")
    cache_match = unconditional_cache_pattern.search(src, set_commands_idx)
    assert cache_match is not None, (
        "Could not locate the unconditional saveSummaryToCache(..., true, ...) "
        "post-success cache write after setCommands(updatedCommands). The "
        "KOALA-5485 pin should also be failing - check that test for context."
    )
    assert set_recs_idx < cache_match.start(), (
        "The recs stamp (commitRecommendations(...) / setRecommendations(...)) "
        "must run BEFORE the unconditional saveSummaryToCache(..., true, ...) "
        "call so the cached recommendations array carries the server-assigned "
        "command_uuids. Currently the stamp happens after the cache write - on "
        "reload the un-stamped recs come back and the next syncNoteCommands "
        "duplicates them under ADDITIONAL COMMANDS (KOALA-5634)."
    )


def test_summary_js_sync_note_commands_skips_recommendation_uuids() -> None:
    """KOALA-5634 ADDITIONAL COMMANDS duplicate regression (sync leg).

    Bug context: stamping recommendations with ``command_uuid`` (the fix above)
    is necessary but not sufficient. ``syncNoteCommands`` only consults the
    ``commands`` array when deciding whether a fetched uuid is already
    represented locally - stamped recommendations live in the ``recommendations``
    array, so the sync still appends them as ``from_the_note`` cards.

    Two structural pins, both required:
      1. Marker comment ``KOALA_5634_SYNC_CONSULTS_RECOMMENDATIONS`` is present
         in ``summary.js`` inside the syncNoteCommands callback.
      2. The fallback branch that appends unmatched uuids (where the old code
         pushed a ``from_the_note`` card) now contains a guard that consults a
         recommendation-uuid set. Pinned by looking for the literal
         ``recommendationUuids.has(`` test followed by a ``continue`` inside
         the ``syncNoteCommands`` callback body.

    Why a separate test from the stamping pin: the bug has two distinct fix
    sites and either alone is insufficient. Splitting the test keeps each
    site's regression surface tight.
    """
    from pathlib import Path

    summary_js = Path(__file__).resolve().parents[4] / "hyperscribe" / "scribe" / "static" / "summary.js"
    src = summary_js.read_text()

    # (1) Marker comment.
    assert "KOALA_5634_SYNC_CONSULTS_RECOMMENDATIONS" in src, (
        "summary.js syncNoteCommands is missing the "
        "KOALA_5634_SYNC_CONSULTS_RECOMMENDATIONS marker. Without consulting "
        "the recommendation uuids, fetched uuids that belong to stamped "
        "recommendations get appended as duplicate ADDITIONAL COMMANDS cards "
        "(KOALA-5634)."
    )

    # (2) Structural: locate the syncNoteCommands declaration and ensure the
    # body contains a `recommendationUuids.has(...)` guard. We slice from the
    # callback start to a generous bound after it to avoid matching unrelated
    # text far away in the file.
    sync_decl = "const syncNoteCommands = useCallback(async () => {"
    sync_idx = src.find(sync_decl)
    assert sync_idx != -1, (
        "Expected to find `const syncNoteCommands = useCallback(async () => {` "
        "in summary.js. If the callback signature changed, update this pin."
    )

    # Walk forward counting braces to find the end of the callback body.
    open_brace_pos = sync_idx + len(sync_decl) - 1  # position of the `{`
    depth = 0
    close_pos = -1
    for i in range(open_brace_pos, len(src)):
        if src[i] == "{":
            depth += 1
        elif src[i] == "}":
            depth -= 1
            if depth == 0:
                close_pos = i
                break
    assert close_pos != -1, "Could not find matching close brace for syncNoteCommands callback body."

    body = src[sync_idx:close_pos]
    assert "recommendationUuids.has(" in body, (
        "syncNoteCommands body must consult `recommendationUuids.has(...)` when "
        "deciding whether to append a fetched command as a from_the_note card. "
        "Without this guard, stamped recommendations get duplicated under "
        "ADDITIONAL COMMANDS on every sync (KOALA-5634)."
    )


def test_sync_note_commands_overlays_from_the_note_on_match() -> None:
    """KOALA-5689 from_the_note overlay regression (post-add update propagation).

    Bug context: when a user adds an ad-hoc command on the Note tab it syncs
    into Scribe's ADDITIONAL COMMANDS via the append branch of
    ``syncNoteCommands`` (no local uuid match → fetched cmd appended verbatim).
    When the user then *updates* that same command on the Note tab, the next
    sync finds a uuid match and the original merge logic preserved the LOCAL
    entry while discarding the fetched payload — keeping stale ``details`` on
    screen. For from_the_note cards the chart is the source of truth: the
    fetched payload must overlay the local entry so post-add updates
    propagate.

    The preserve-local behavior is still correct for Scribe-side commands
    (they carry their SOAP ``section_key`` locally; overlaying the fetched
    payload would force ``section_key`` to ``from_the_note`` and yank the
    card out of its original SOAP group). The fix branches on the local
    cmd's origin (``section_key === FROM_THE_NOTE_SECTION || _from_note``).

    Pinning approach (structural-static, since this repo has no JS test
    harness): assert the marker comment is present AND the matched branch's
    overlay actually reads from the fetched binding. A marker-only test
    could pass while a refactor silently regresses the overlay back to
    ``{ ...cmd, ... }`` — so we also assert ``fetchedByUuid.get(`` appears
    and that there is a ``{ ...fetchedCmd, ... }`` spread inside the
    callback body.

    Three structural pins (all required):
      1. Marker comment ``KOALA_5689_FROM_NOTE_OVERLAY`` is present in
         ``summary.js`` inside the syncNoteCommands callback.
      2. Inside that callback body, ``fetchedByUuid.get(`` is called. The
         baseline (and prior commits on this PR branch) only call
         ``fetchedByUuid.has(...)`` here — introducing ``.get(...)`` is
         the structural signal that the matched branch is reading from
         the fetched payload at all.
      3. Inside that callback body, there is a ``{ ...fetchedCmd``-style
         spread of the fetched binding (the variable assigned from
         ``fetchedByUuid.get(...)``) into ``merged.push({ ..., already_documented: true })``.
         This is the discriminator that proves the overlay uses the
         fetched payload (not the stale local one) for from_the_note cards.

    Behavioral caveat: structural pin only — it does NOT execute React code.
    Manual UAT (add a command on the Note tab, update it, check the Scribe
    tab reflects the update) is the runtime verification.
    """
    from pathlib import Path

    summary_js = Path(__file__).resolve().parents[4] / "hyperscribe" / "scribe" / "static" / "summary.js"
    src = summary_js.read_text()

    # (1) Marker comment.
    assert "KOALA_5689_FROM_NOTE_OVERLAY" in src, (
        "summary.js syncNoteCommands is missing the KOALA_5689_FROM_NOTE_OVERLAY "
        "marker. Without overlaying the fetched payload for from_the_note cards, "
        "post-add updates the user makes on the Note tab don't propagate into "
        "ADDITIONAL COMMANDS on the Scribe tab (KOALA-5689)."
    )

    # Scope all remaining structural assertions to the syncNoteCommands body so
    # they don't accidentally match unrelated code elsewhere in the file.
    sync_decl = "const syncNoteCommands = useCallback(async () => {"
    sync_idx = src.find(sync_decl)
    assert sync_idx != -1, (
        "Expected to find `const syncNoteCommands = useCallback(async () => {` "
        "in summary.js. If the callback signature changed, update this pin."
    )

    # Walk forward counting braces to find the end of the callback body.
    open_brace_pos = sync_idx + len(sync_decl) - 1  # position of the `{`
    depth = 0
    close_pos = -1
    for i in range(open_brace_pos, len(src)):
        if src[i] == "{":
            depth += 1
        elif src[i] == "}":
            depth -= 1
            if depth == 0:
                close_pos = i
                break
    assert close_pos != -1, "Could not find matching close brace for syncNoteCommands callback body."

    body = src[sync_idx:close_pos]

    # (2) The matched-uuid branch must read from the fetched payload.
    # Baseline only calls fetchedByUuid.has() in this region; a .get() call
    # is the structural signal that the branch consults the fetched cmd.
    assert "fetchedByUuid.get(" in body, (
        "syncNoteCommands body must call `fetchedByUuid.get(...)` to retrieve "
        "the fetched cmd for the matched-uuid branch. Without it the matched "
        "branch can only see the local cmd's stale data, so post-add updates "
        "to ad-hoc commands never propagate (KOALA-5689)."
    )

    # (3) The matched branch must spread the fetched binding (not `cmd`) into
    # the merged entry for from_the_note cards. We look for a
    # `{ ...<binding>, ... }` spread followed by `already_documented: true`
    # where the binding name starts with `fetched` (e.g. fetchedCmd). This is
    # the discriminator that catches a silent regression back to
    # `merged.push({ ...cmd, already_documented: true })`.
    overlay_pattern = re.compile(
        r"merged\.push\(\s*\{\s*\.\.\.fetched\w*\s*,[^}]*already_documented:\s*true",
        re.DOTALL,
    )
    assert overlay_pattern.search(body) is not None, (
        "Expected a `merged.push({ ...fetched<Cmd>, ..., already_documented: true })` "
        "inside the syncNoteCommands callback. The matched-uuid branch for "
        "from_the_note cards must overlay the fetched payload — spreading the "
        "local `cmd` here is the original bug: it pins the merged entry to "
        "stale local data and post-add Note-tab updates never reach the "
        "Scribe tab (KOALA-5689)."
    )


def test_summary_js_diagnose_to_assess_upstream_flip() -> None:
    """KOALA-5634 ADDITIONAL COMMANDS duplicate regression (assess leg).

    A ``diagnose`` command whose ICD-10 code matches an existing patient
    condition is transformed into an ``assess`` at insert time. Round 1
    addressed this with an alias step in the post-stamp ``uuidMap``
    (``diagnose:<display>`` → server uuid). The alias relied solely on the
    80-char-truncated display and could collide with an unrelated ``assess``
    row that happened to share the same truncation. Round 2 (per the Council's
    strategist) replaces the alias with an upstream flip: the local
    ``workingCommands`` row is converted to ``assess`` BEFORE the
    ``insertable`` filter, so the canonical ``${command_type}:${display}``
    stamping key matches without any aliasing.

    Three structural pins (all required):
      1. Marker comment ``KOALA_5634_DIAGNOSE_TO_ASSESS_UPSTREAM_FLIP`` is
         present in ``summary.js``.
      2. A ``workingCommands = workingCommands.map(`` assignment carrying a
         diagnose→assess transform appears BEFORE the ``insertable`` filter
         (``const insertable = workingCommands.filter(``).
      3. The post-stamp ``uuidMap.set(`diagnose:`` alias step has been
         removed — its presence indicates a regression to the round-1 alias
         approach (which carries the collision risk the upstream flip avoids).

    Why pin #3 (negative assertion): if the alias re-appears alongside the
    upstream flip, the alias takes precedence in the stamping path, which
    silently re-introduces the collision surface the round-2 fix removed.
    """
    from pathlib import Path

    summary_js = Path(__file__).resolve().parents[4] / "hyperscribe" / "scribe" / "static" / "summary.js"
    src = summary_js.read_text()

    # (1) Marker comment.
    assert "KOALA_5634_DIAGNOSE_TO_ASSESS_UPSTREAM_FLIP" in src, (
        "summary.js handleInsert is missing the "
        "KOALA_5634_DIAGNOSE_TO_ASSESS_UPSTREAM_FLIP marker. Round 2 replaces "
        "the round-1 post-stamp alias with an upstream flip of the local "
        "workingCommands row; the marker is the intent breadcrumb for that "
        "transition (KOALA-5634)."
    )

    # (2) The upstream flip must happen on workingCommands and must precede
    # the insertable filter. We locate the marker and a nearby workingCommands
    # reassignment that maps diagnose → assess, then assert that whole block
    # sits before `const insertable = workingCommands.filter(`.
    flip_marker_idx = src.find("KOALA_5634_DIAGNOSE_TO_ASSESS_UPSTREAM_FLIP")
    insertable_decl = "const insertable = workingCommands.filter("
    insertable_idx = src.find(insertable_decl)
    assert insertable_idx != -1, (
        "Expected to find `const insertable = workingCommands.filter(` in "
        "summary.js handleInsert. If the variable name changed, update this pin."
    )
    assert flip_marker_idx < insertable_idx, (
        "The KOALA_5634_DIAGNOSE_TO_ASSESS_UPSTREAM_FLIP block must appear "
        "BEFORE the `const insertable = workingCommands.filter(` declaration. "
        "Running the flip after `insertable` means the stamping key on "
        "workingCommands still says `diagnose`, the canonical stamp key "
        "misses, and the row duplicates on the next syncNoteCommands "
        "(KOALA-5634)."
    )
    flip_window = src[flip_marker_idx:insertable_idx]
    flip_assignment_pattern = re.compile(
        r"workingCommands\s*=\s*workingCommands\.map\(",
    )
    assert flip_assignment_pattern.search(flip_window) is not None, (
        "Expected `workingCommands = workingCommands.map(...)` inside the "
        "KOALA_5634_DIAGNOSE_TO_ASSESS_UPSTREAM_FLIP block. The flip must "
        "actually mutate workingCommands so the local row's command_type "
        "becomes `assess` before the stamping loop runs (KOALA-5634)."
    )
    assess_flip_pattern = re.compile(
        r"command_type:\s*['\"]assess['\"]",
    )
    assert assess_flip_pattern.search(flip_window) is not None, (
        "The upstream-flip block must reassign the matched row's "
        "`command_type` to 'assess'. Without that reassignment the "
        "workingCommands row stays as `diagnose` and the canonical stamp "
        "key still misses (KOALA-5634)."
    )

    # (3) Negative assertion: the round-1 alias step must NOT be present.
    # `uuidMap.set(`diagnose:` was the load-bearing alias call; its absence
    # is the regression-shield against re-introducing the collision-prone
    # alias alongside the upstream flip.
    assert "uuidMap.set(`diagnose:" not in src, (
        "Found a `uuidMap.set(`diagnose:` call in summary.js. Round 2 "
        "removed the post-stamp alias in favor of the upstream "
        "KOALA_5634_DIAGNOSE_TO_ASSESS_UPSTREAM_FLIP. If the alias has been "
        "reintroduced, the round-1 collision surface is back: the alias keys "
        "solely on the 80-char-truncated display + command_type and can "
        "stamp an unrelated assess row's uuid onto a diagnose row that "
        "shares the truncated display."
    )


def test_summary_js_dismissed_condition_is_not_a_validation_failure() -> None:
    """KOALA-6555: dismissing a duplicate condition card made the note permanently
    unsignable.

    ``fd595251`` gave condition cards a ✕ that marks ``data.rejected`` instead of
    deleting the row, and added a matching gate to the ``insertable`` filter so a
    dismissed card never reaches the chart. Correct so far. But that created a THIRD
    kind of intentional drop, and the two consumers that interpret ``dropped`` were
    not taught about it:

      * the ``COMMANDS_FILTERED`` audit reason, and
      * ``droppedForValidation``, which halts Approve.

    So a dismissed assess classified as a silent validation failure. Approve hard-
    blocked with the generic "This command has invalid values", naming a card the
    provider could not see (``hideRejected`` defaults to true) — and because
    ``NoteLockGuard`` gates the ``LKD`` transition on ``ScribeSummary.approved``, the
    note could never be signed. 11 notes across 5 providers on brigade.

    The durable fix is that both consumers now read one shared pure classifier,
    ``dropReason`` in ``command-drop.js``, so a new drop reason cannot be added to one
    site without the other. The behavioral cases live in
    ``tests/static/command-drop.test.mjs`` (real unit tests — ``command-drop.js`` has
    zero imports and is node-importable, which ``summary.js`` is not).

    This is the structural half, matching the other summary.js pins in this module.
    Three assertions:
      1. ``summary.js`` imports the shared classifier.
      2. ``droppedForValidation`` delegates to it rather than hand-rolling the
         predicate — the hand-rolled copy IS the bug.
      3. The ``COMMANDS_FILTERED`` reason delegates to it too, so the audit signal
         and the halt decision cannot disagree again. (The old inline ternary
         reporting ``'validation'`` for a dismissed card is what made this P0 hard
         to triage in the first place.)

    Caveat: structural, not behavioral. It does not execute the React code.
    """
    from pathlib import Path

    summary_js = Path(__file__).resolve().parents[4] / "hyperscribe" / "scribe" / "static" / "summary.js"
    src = summary_js.read_text()

    # (1) The shared classifier must be imported.
    assert "command-drop.js" in src, (
        "summary.js no longer imports command-drop.js. The drop classification must "
        "stay in one shared module: KOALA-6555 happened because the 'is this drop "
        "intentional?' rule was hand-written in two places that drifted apart when "
        "the condition-card ✕ started marking data.rejected."
    )

    # (2) droppedForValidation must delegate, not re-implement.
    dfv_pattern = re.compile(r"droppedForValidation\s*=\s*dropped\.filter\(\s*c\s*=>\s*!isIntentionalDrop\(c\)\s*\)")
    assert dfv_pattern.search(src) is not None, (
        "`droppedForValidation` is not delegating to `isIntentionalDrop` from "
        "command-drop.js. Re-implementing the predicate inline is exactly what "
        "caused KOALA-6555: the inline version tested only `c.display && "
        "c.selected !== false`, so a dismissed condition card (display set, "
        "`selected` true-or-absent, `data.rejected` true) counted as a silent "
        "validation failure and permanently blocked Approve."
    )

    # (3) The audit reason must come from the same classifier.
    assert "reason: dropReason(c)" in src, (
        "The COMMANDS_FILTERED audit no longer reports `dropReason(c)`. Keep the "
        "audit reason and the Approve-halt decision on the same classifier — a "
        "dismissed condition logged as reason 'validation' is the misleading signal "
        "that made KOALA-6555 hard to triage (106 bogus assess/validation events "
        "across 11 notes)."
    )
    assert "'deselected' : 'validation'" not in src, (
        "Found the pre-KOALA-6555 inline drop-reason ternary in summary.js. It "
        "predates the `dismissed` reason and mislabels every dismissed condition "
        "card as a validation failure; use `dropReason(c)` from command-drop.js."
    )


def test_summary_js_commit_recommendations_helper_centralizes_prime() -> None:
    """KOALA-5634 single-helper invariant for ref-prime ordering.

    Round 1 (and the first cut of round 2) had two-statement
    ``recommendationsRef.current = X; setRecommendations(X)`` blocks at three
    approval-flow sites: cache-load, /insert-commands success re-stamp, and
    handleAddNow's rec stamp. Council consensus was to extract a
    ``commitRecommendations`` helper so the prime-then-set ordering lives in
    exactly one place (and a clear comment can explain WHY the prime is
    necessary). This test pins the extraction.

    Pins:
      1. Marker comment ``KOALA_5634_RECOMMENDATIONS_REF`` is present.
      2. The helper definition is co-located with the
         ``recommendationsRef.current =`` assignment (i.e. the assignment
         appears within ~400 chars of a marker, capturing the helper body).
      3. The three approval-flow sites — cache-load (the ``loadOrGenerate``
         body), ``handleInsert``'s /insert-commands success branch, and
         ``handleAddNow`` — each call ``commitRecommendations(``.
      4. Negative: none of those three sites contain an inline
         ``recommendationsRef.current =`` assignment outside the helper. (The
         useEffect mirror near line 600 is the only other legitimate
         assignment and lives outside these handler bodies.)

    Why a separate test from the three existing pins: those pin the
    recommendation-uuid plumbing (stamping, sync filter, diagnose-flip). This
    test pins the *coordination discipline* that keeps the prime-then-set
    ordering uniform — so a future contributor can't quietly drop the prime
    at a new call site without tripping a pin.
    """
    from pathlib import Path

    summary_js = Path(__file__).resolve().parents[4] / "hyperscribe" / "scribe" / "static" / "summary.js"
    src = summary_js.read_text()

    # (1) Marker comment is present (multiple occurrences are fine — we just
    # need at least one).
    assert "KOALA_5634_RECOMMENDATIONS_REF" in src, (
        "summary.js is missing the KOALA_5634_RECOMMENDATIONS_REF marker. "
        "This marker tags the helper that centralizes the recommendationsRef "
        "imperative prime; without it future readers have no breadcrumb for "
        "the race-coupling between setRecommendations and a synchronous "
        "syncNoteCommands trigger (KOALA-5634)."
    )

    # (2) Helper definition co-located with the assignment: a marker followed
    # within ~400 chars by `recommendationsRef.current =`. This captures the
    # helper body, where the assignment is the load-bearing statement.
    helper_pattern = re.compile(
        r"KOALA_5634_RECOMMENDATIONS_REF[\s\S]{0,400}recommendationsRef\.current\s*=",
    )
    assert helper_pattern.search(src) is not None, (
        "Expected a `recommendationsRef.current = ...` assignment within ~400 "
        "chars of a KOALA_5634_RECOMMENDATIONS_REF marker. The helper "
        "definition should be co-located with the marker so the WHY (the "
        "race that requires the imperative prime) lives next to the code "
        "that does the priming."
    )

    # Helper to slice a JS function/callback body from `decl` to its matching
    # close brace. Mirrors the brace-walk used in the syncNoteCommands pin
    # below so we only assert against the relevant handler body.
    def _slice_callback_body(haystack: str, decl: str) -> str:
        start = haystack.find(decl)
        assert start != -1, f"Expected to find `{decl}` in summary.js."
        # Find the first `{` after the declaration anchor.
        brace_open = haystack.find("{", start)
        assert brace_open != -1, f"No opening brace found after `{decl}`."
        depth = 0
        for i in range(brace_open, len(haystack)):
            ch = haystack[i]
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return haystack[start : i + 1]
        raise AssertionError(f"Could not find matching close brace for `{decl}`.")

    handle_insert_body = _slice_callback_body(src, "const handleInsert = useCallback(")
    handle_add_now_body = _slice_callback_body(src, "const handleAddNow = useCallback(")
    # loadOrGenerate is the cache-load async function inside the main load useEffect.
    load_or_generate_body = _slice_callback_body(src, "async function loadOrGenerate()")

    # (3) Each of the three sites calls commitRecommendations(.
    assert "commitRecommendations(" in load_or_generate_body, (
        "Cache-load (`loadOrGenerate`) must use commitRecommendations(...) to "
        "restore the cached recommendations array. Without the helper the "
        "imperative prime is missing and the cached, stamped recommendations' "
        "uuids will not be in recommendationsRef.current when "
        "syncNoteCommands fires in the `finally` block (KOALA-5634)."
    )
    assert "commitRecommendations(" in handle_insert_body, (
        "handleInsert's /insert-commands success branch must use "
        "commitRecommendations(updatedRecommendations) to stamp accepted "
        "recommendations. Without the helper the ref-prime is missing and "
        "the post-success syncNoteCommands re-appends the stamped recs as "
        "ADDITIONAL COMMANDS duplicates (KOALA-5634)."
    )
    assert "commitRecommendations(" in handle_add_now_body, (
        "handleAddNow's success branch (the isRecommendation stamping path) "
        "must use commitRecommendations(...) so the just-stamped command_uuid "
        "is in recommendationsRef.current before the next syncNoteCommands "
        "trigger (typically NOTE_TAB_CHANGE on the freshly-added command). "
        "Without the helper, the added rec re-appears under ADDITIONAL "
        "COMMANDS as a from_the_note duplicate (KOALA-5634)."
    )

    # (4) Negative: no inline `recommendationsRef.current =` in these handler
    # bodies. The only legitimate assignment lives in the helper itself and
    # in the useEffect mirror (both outside these slices).
    inline_assignment = "recommendationsRef.current ="
    for site_name, body in (
        ("loadOrGenerate", load_or_generate_body),
        ("handleInsert", handle_insert_body),
        ("handleAddNow", handle_add_now_body),
    ):
        assert inline_assignment not in body, (
            f"Found an inline `recommendationsRef.current = ...` assignment "
            f"inside `{site_name}`. Round 2 centralized the prime in "
            "commitRecommendations(); replace the inline assignment with a "
            "commitRecommendations(...) call so the prime-then-set ordering "
            "and its WHY-comment live in exactly one place (KOALA-5634)."
        )


def _sync_note_commands_body(src: str) -> str:
    """Return the source of the ``syncNoteCommands`` useCallback body.

    Walks braces from the callback declaration to its matching close so the
    structural pins below scope their assertions to the merge logic only.
    """
    sync_decl = "const syncNoteCommands = useCallback(async () => {"
    sync_idx = src.find(sync_decl)
    assert sync_idx != -1, (
        "Expected `const syncNoteCommands = useCallback(async () => {` in "
        "summary.js. If the callback signature changed, update this helper."
    )
    open_brace_pos = sync_idx + len(sync_decl) - 1
    depth = 0
    for i in range(open_brace_pos, len(src)):
        if src[i] == "{":
            depth += 1
        elif src[i] == "}":
            depth -= 1
            if depth == 0:
                return src[sync_idx:i]
    raise AssertionError("Could not find matching close brace for syncNoteCommands callback body.")


def test_summary_js_section_key_remap_removed() -> None:
    """KOALA-5687 (fix correction): the frontend ``SCHEMA_KEY_TO_SECTION_KEY``
    remap was removed.

    Background: ``/note-commands`` returns thin cards — ``command_type`` is
    home-app's raw camelCase ``schema_key`` and there is NO structured ``data``.
    The SOAP-group renderers key off snake_case ``command_type`` and read
    ``command.data.*``. Re-bucketing a thin ``from_the_note`` card into a SOAP
    section therefore produced cards the renderer either silently dropped
    (camelCase mismatch — e.g. medications) or crashed on (unguarded
    ``data.rejected`` read — blank tab). The remap was the wrong layer; the fix
    is to keep the rich local command across the amend uuid change instead.

    Pins that the map is gone and the ``from_the_note`` fallback append is
    intact (thin chart cards still land in ADDITIONAL COMMANDS, unchanged).
    """
    from pathlib import Path

    summary_js = Path(__file__).resolve().parents[4] / "hyperscribe" / "scribe" / "static" / "summary.js"
    src = summary_js.read_text()

    assert "SCHEMA_KEY_TO_SECTION_KEY" not in src, (
        "The SCHEMA_KEY_TO_SECTION_KEY remap must stay removed. It re-bucketed "
        "thin `from_the_note` cards (camelCase command_type, no `data`) into "
        "SOAP groups, which the snake_case + data-driven renderers drop or "
        "crash on (KOALA-5687). Keep amended commands rich-local instead."
    )

    body = _sync_note_commands_body(src)
    assert "merged.push(cmd);" in body, (
        "syncNoteCommands must retain the literal `merged.push(cmd);` append so "
        "genuinely ad-hoc note-body commands still land in ADDITIONAL COMMANDS "
        "under their `from_the_note` section_key."
    )


def test_summary_js_sync_guards_against_amend_race() -> None:
    """KOALA-5687: ``syncNoteCommands`` must not corrupt state while an amend
    edit is in flight.

    The amend VOID_RECREATE window (EnterInError old uuid → originate new uuid →
    local re-stamp) is when a racing sync would see the old uuid missing from
    the fetch, drop the rich local card, and re-append the chart row as a
    ``from_the_note`` bucket. Two guards close the window:
      1. An in-flight flag (``amendEditInFlightRef``) — a bare early-return at
         the top AND a re-check after the fetch resolves (the fetch may land
         mid-window).
      2. A generation counter (``amendGenRef``) captured before the fetch and
         compared after it — catches a sync whose fetch resolves just after the
         amend completed (flag already cleared).
    """
    from pathlib import Path

    summary_js = Path(__file__).resolve().parents[4] / "hyperscribe" / "scribe" / "static" / "summary.js"
    src = summary_js.read_text()
    body = _sync_note_commands_body(src)

    # (1) In-flight guard must be consulted at least twice: once before the
    # fetch (don't even start) and once after the await (the fetch landed
    # mid-window). Pre-fix code referenced this ref zero times.
    inflight_checks = body.count("amendEditInFlightRef.current")
    assert inflight_checks >= 2, (
        "syncNoteCommands must check `amendEditInFlightRef.current` both before "
        "the /note-commands fetch and after it resolves, so a sync landing in "
        "the EIE→re-stamp window bails instead of reshuffling amended commands "
        f"into ADDITIONAL COMMANDS (KOALA-5687). Found {inflight_checks} check(s)."
    )

    # (2) Generation counter: captured before the fetch and re-compared after,
    # so a sync whose fetch resolves right after the amend settles bails too.
    assert "amendGenRef.current" in body, (
        "syncNoteCommands must capture `amendGenRef.current` before the fetch "
        "and compare it after, to bail when an amend completed mid-fetch "
        "(KOALA-5687)."
    )
    assert "!== genAtFetchStart" in body or "genAtFetchStart !==" in body, (
        "syncNoteCommands must compare the captured amend generation against "
        "`amendGenRef.current` after the fetch resolves (KOALA-5687)."
    )


def test_summary_js_sync_bridges_amend_uuids() -> None:
    """KOALA-5687: when a local command's uuid is gone from the chart but amend
    re-originated it under a new uuid that IS on the chart, the merge keeps the
    rich local card under the new uuid instead of dropping it.

    This is what actually returns amended 1st-party commands to their SOAP
    section: the local row carries the snake_case command_type, structured
    ``data``, and original ``section_key`` — none of which the thin
    ``/note-commands`` payload can reconstruct.
    """
    from pathlib import Path

    summary_js = Path(__file__).resolve().parents[4] / "hyperscribe" / "scribe" / "static" / "summary.js"
    src = summary_js.read_text()
    body = _sync_note_commands_body(src)

    assert "amendUuidRemapRef.current" in body, (
        "syncNoteCommands must consult `amendUuidRemapRef.current` (old→new uuid "
        "bridge) before dropping a local command whose uuid vanished from the "
        "chart (KOALA-5687)."
    )
    # The bridge keeps the LOCAL card (spread of `cmd`) re-stamped with the
    # bridged uuid — not the thin fetched card.
    assert "command_uuid: bridgedUuid" in body, (
        "The bridge branch must keep the rich local command under the "
        "re-originated uuid (`{ ...cmd, command_uuid: bridgedUuid, ... }`), "
        "preserving its SOAP section_key + structured data (KOALA-5687)."
    )


def test_summary_js_handleinsert_brackets_amend_with_guard() -> None:
    """KOALA-5687: handleInsert must raise the in-flight guard before
    /edit-existing-commands and lower it — plus record the uuid remap and bump
    the generation — after the re-stamp, on every exit path.
    """
    from pathlib import Path

    summary_js = Path(__file__).resolve().parents[4] / "hyperscribe" / "scribe" / "static" / "summary.js"
    src = summary_js.read_text()

    assert "amendEditInFlightRef.current = true" in src, (
        "handleInsert must set `amendEditInFlightRef.current = true` before the "
        "/edit-existing-commands POST so a racing sync bails (KOALA-5687)."
    )
    # Cleared on success AND both failure exits (error-return + catch) — three
    # `= false` sites bracket the window.
    clears = src.count("amendEditInFlightRef.current = false")
    assert clears >= 3, (
        "handleInsert must clear `amendEditInFlightRef.current` on every exit of "
        "the amend-edit block (success, validation-error return, network catch). "
        f"Found {clears} clear site(s) (KOALA-5687)."
    )
    assert "amendGenRef.current += 1" in src, (
        "handleInsert must bump `amendGenRef.current` after the amend re-stamp "
        "so a sync that raced the edit bails on the generation check "
        "(KOALA-5687)."
    )
    assert "amendUuidRemapRef.current.set(" in src, (
        "handleInsert must record this session's old→new uuid mappings into "
        "`amendUuidRemapRef` after the re-stamp so the sync bridge can keep "
        "rich local cards (KOALA-5687)."
    )


def test_summary_js_make_changes_preserves_on_note_recommendations() -> None:
    """KOALA-5687: starting an amend must NOT blanket-clear recommendations.

    Accepted recommendations (medication_statement, allergy, refer, task,
    prescribe) live in the `recommendations` array with command_uuid +
    already_documented and carry NO section_key — syncNoteCommands keeps them
    out of the from_the_note bucket only via `recommendationUuids` (built from
    recommendationsRef). A blanket `setRecommendations([])` in the amend
    transition emptied that guard, so the next sync re-appended these still-on
    -chart commands as ADDITIONAL COMMANDS. The transition must instead keep the
    on-note recommendations (filter by the same `onNote` predicate it uses for
    commands) and prime the ref so the guard survives the amend.

    The transition lives in `applyMakeChanges` (KOALA-6315); `handleMakeChanges`
    (the button) and the NOTE_STATE_CHANGED handler both delegate to it.
    """
    from pathlib import Path

    summary_js = Path(__file__).resolve().parents[4] / "hyperscribe" / "scribe" / "static" / "summary.js"
    src = summary_js.read_text()

    decl = "const applyMakeChanges = useCallback("
    start = src.find(decl)
    assert start != -1, "Expected `const applyMakeChanges = useCallback(` in summary.js."
    open_brace_pos = src.find("{", start)
    depth = 0
    end = -1
    for i in range(open_brace_pos, len(src)):
        if src[i] == "{":
            depth += 1
        elif src[i] == "}":
            depth -= 1
            if depth == 0:
                end = i
                break
    assert end != -1, "Could not find applyMakeChanges body."
    body = src[start:end]

    assert "setRecommendations([])" not in body, (
        "applyMakeChanges must NOT blanket-clear recommendations — that drops "
        "accepted/inserted recs from the array, emptying the recommendationUuids "
        "guard so the next sync reshuffles them into ADDITIONAL COMMANDS "
        "(KOALA-5687)."
    )
    assert "recommendations.filter(onNote)" in body, (
        "applyMakeChanges must keep on-note recommendations via "
        "`recommendations.filter(onNote)` (same predicate as commands), so "
        "accepted recs stay in their SOAP section through the amend (KOALA-5687)."
    )
    assert "commitRecommendations(keptRecommendations)" in body, (
        "applyMakeChanges must commit the kept recommendations via "
        "`commitRecommendations(...)` so recommendationsRef is primed "
        "synchronously for the next syncNoteCommands (KOALA_5634_RECOMMENDATIONS_REF)."
    )


def test_soap_group_js_wasinserted_rec_branch_keys_off_command_uuid() -> None:
    """KOALA-5687: an accepted recommendation that was inserted (command_uuid +
    already_documented) must still render in its SOAP section in the readOnly
    view — mirroring the command branch's KOALA-5485 semantics.

    The stale rec branch `accepted && !already_documented && display` hid every
    inserted rec (medication_statement, allergy, refer, task, prescribe) once
    approved; the bug only surfaced after the reshuffle into ADDITIONAL COMMANDS
    was fixed (that had been the only thing rendering them). Pin that the rec
    branch now distinguishes on `command_uuid` and no longer uses the old test.
    """
    from pathlib import Path

    soap_js = Path(__file__).resolve().parents[4] / "hyperscribe" / "scribe" / "static" / "soap-group.js"
    src = soap_js.read_text()

    decl = "function wasInserted(cmd, isRec = false) {"
    start = src.find(decl)
    assert start != -1, "Expected `function wasInserted(cmd, isRec = false) {` in soap-group.js."
    open_brace_pos = start + len(decl) - 1
    depth = 0
    end = -1
    for i in range(open_brace_pos, len(src)):
        if src[i] == "{":
            depth += 1
        elif src[i] == "}":
            depth -= 1
            if depth == 0:
                end = i
                break
    assert end != -1, "Could not find wasInserted body."
    body = src[start:end]

    # The rec branch must gate on command_uuid (on-note signal), not the stale
    # "hide anything already_documented" test.
    assert "cmd.already_documented && !cmd.command_uuid" in body, (
        "wasInserted's recommendation branch must hide a rec only when it is "
        "already_documented WITHOUT a command_uuid (external/legacy context), so "
        "accepted recs inserted this session keep rendering post-approve "
        "(KOALA-5687)."
    )
    assert "cmd.accepted && !cmd.already_documented && cmd.display" not in body, (
        "The stale rec test `accepted && !already_documented && display` must be "
        "gone — it hid every inserted recommendation in the approved view "
        "(KOALA-5687)."
    )


@patch("hyperscribe.scribe.api.session_view.audit_event")
@patch("hyperscribe.scribe.api.session_view.build_effects")
def test_insert_commands_audit_payload_excludes_display_phi(mock_build: MagicMock, mock_audit: MagicMock) -> None:
    """HIPAA regression: the INSERT_COMMANDS audit payload must NOT carry the
    ``display`` field. ``display`` is free-text clinical narrative for HPI / ROS /
    PE / lab_results / current_medications; persisting it into
    ``ScribeAuditLog.events`` is PHI in a log, even with 80-char truncation.
    The audit retains structural identifiers (type, section_key) and aggregate
    counts - enough signal for incident triage without leaking content. Mirrors
    the AMEND_EXISTING_COMMANDS PHI hardening (KOALA-5485).
    """
    mock_effect = MagicMock()
    attempted = [
        {"command_uuid": "u1", "command_type": "hpi", "display": "Back pain"},
    ]
    mock_build.return_value = ([mock_effect], [], attempted, [])

    view = _helper_instance()
    commands = [
        {
            "command_type": "hpi",
            "section_key": "history_of_present_illness",
            "data": {"narrative": "Patient reports severe headache for 3 days, PHI here"},
            "display": "Patient reports severe headache for 3 days (clinical narrative)",
        },
    ]
    view.request = SimpleNamespace(body=json.dumps({"note_uuid": "note-uuid-123", "commands": commands}))
    view.post_insert_commands()

    audit_calls = [c for c in mock_audit.call_args_list if c.args[1] == "INSERT_COMMANDS"]
    assert len(audit_calls) == 1
    payload = audit_calls[0].args[2]
    assert payload["commands"], "expected at least one command entry to assert against"
    for entry in payload["commands"]:
        assert "display" not in entry, (
            f"INSERT_COMMANDS audit payload must not carry 'display' (PHI risk); got: {sorted(entry.keys())}"
        )


@patch("hyperscribe.scribe.api.session_view.Note")
@patch("hyperscribe.scribe.api.session_view.audit_event")
@patch("hyperscribe.scribe.api.session_view.Command")
def test_verify_commands_audit_payload_excludes_display_phi(
    mock_command: MagicMock, mock_audit: MagicMock, mock_note: MagicMock
) -> None:
    """HIPAA regression: the COMMANDS_VERIFIED audit payload must NOT carry the
    ``display`` field in either the ``verified`` or ``failed`` lists. Same
    rationale as INSERT_COMMANDS / AMEND_EXISTING_COMMANDS: ``display`` is
    free-text clinical narrative for many command types; persisting it (even
    truncated) is PHI in a log. The audit retains structural identifiers
    (type, command_uuid) and aggregate totals.
    """
    # Simulate: 1 verified (anchor present), 1 failed (no anchor).
    mock_command.objects.filter.return_value.values.return_value = [
        {"id": "uuid-verified", "anchor_object_type": "X", "anchor_object_dbid": 42},
        {"id": "uuid-failed", "anchor_object_type": "X", "anchor_object_dbid": None},
    ]

    mock_note.objects.only.return_value.filter.return_value.first.return_value.body = [
        {"type": "command_node", "attrs": {"id": u}} for u in ("uuid-verified", "uuid-failed", "u1", "u2")
    ]
    view = _helper_instance()
    attempted = [
        {
            "command_uuid": "uuid-verified",
            "command_type": "hpi",
            "display": "Patient reports severe headache with photophobia (PHI)",
        },
        {
            "command_uuid": "uuid-failed",
            "command_type": "ros",
            "display": "Denies fever, chills; positive cough and shortness of breath (PHI)",
        },
    ]
    view.request = SimpleNamespace(body=json.dumps({"note_uuid": "note-uuid-123", "attempted": attempted}))
    view.post_verify_commands()

    audit_calls = [c for c in mock_audit.call_args_list if c.args[1] == "COMMANDS_VERIFIED"]
    assert len(audit_calls) == 1
    payload = audit_calls[0].args[2]
    for entry in payload.get("verified", []):
        assert "display" not in entry, (
            f"COMMANDS_VERIFIED 'verified' entries must not carry 'display' (PHI risk); got: {sorted(entry.keys())}"
        )
    for entry in payload.get("failed", []):
        assert "display" not in entry, (
            f"COMMANDS_VERIFIED 'failed' entries must not carry 'display' (PHI risk); got: {sorted(entry.keys())}"
        )


@patch("hyperscribe.scribe.api.session_view.build_effects")
def test_insert_commands_success(mock_build: MagicMock) -> None:
    mock_effect_1 = MagicMock()
    mock_effect_2 = MagicMock()
    attempted = [
        {"command_uuid": "u1", "command_type": "hpi", "display": "Back pain"},
        {"command_uuid": "u2", "command_type": "plan", "display": "Start naproxen"},
    ]
    mock_build.return_value = ([mock_effect_1, mock_effect_2], [], attempted, [])

    view = _helper_instance()
    commands = [
        {"command_type": "hpi", "data": {"narrative": "Back pain"}},
        {"command_type": "plan", "data": {"narrative": "Start naproxen"}},
    ]
    view.request = SimpleNamespace(body=json.dumps({"note_uuid": "note-uuid-123", "commands": commands}))
    result = view.post_insert_commands()

    assert result[0].status_code == HTTPStatus.OK
    data = json.loads(result[0].content)
    assert data["inserted"] == 2
    assert data["metadata_pending"] == []
    assert len(data["attempted"]) == 2
    assert len(result) == 3  # JSONResponse + 2 effects
    assert result[1] is mock_effect_1
    assert result[2] is mock_effect_2
    mock_build.assert_called_once_with(commands, "note-uuid-123", {"AlertFacilityCommands": set()})


@patch("hyperscribe.scribe.api.session_view.build_effects")
@patch("hyperscribe.scribe.api.session_view.prefill_assess_backgrounds")
def test_insert_commands_calls_prefill_assess_backgrounds_before_build(
    mock_prefill: MagicMock, mock_build: MagicMock
) -> None:
    """The endpoint must invoke ``prefill_assess_backgrounds`` before
    ``build_effects`` so the assess proposal's ``background`` is populated
    by the time the SDK command is constructed.

    This pins the new symmetric placement (parallel to ``annotate_duplicates``)
    — without it, a refactor could delete the callsite and every other
    insert_commands test would still pass (the helper short-circuits on bad
    UUIDs and never raises).
    """
    mock_build.return_value = ([], [], [], [])

    view = _helper_instance()
    commands = [
        {"command_type": "assess", "data": {"condition_id": "cond-1", "narrative": "Stable"}},
    ]
    view.request = SimpleNamespace(
        body=json.dumps({"note_uuid": "5899e7bf-5ecb-4399-aceb-0e233bd4a8f0", "commands": commands})
    )
    view.post_insert_commands()

    # The view re-parses the JSON, so the list it passes is NOT the same object
    # as the ``commands`` we constructed here — assert on shape, not identity.
    prefill_call_commands = mock_prefill.call_args.args[0]
    assert prefill_call_commands == commands
    assert mock_prefill.call_args.args[1] == "5899e7bf-5ecb-4399-aceb-0e233bd4a8f0"
    # Order: prefill must run BEFORE build_effects, and BOTH must see the SAME
    # in-memory list so the mutation lands. Compare identity between the two
    # call arg lists (the view's own ``commands`` local).
    build_call_commands = mock_build.call_args.args[0]
    assert prefill_call_commands is build_call_commands, (
        "prefill_assess_backgrounds and build_effects must share the same commands "
        "list so the in-place mutation by prefill is visible to build"
    )


@patch("hyperscribe.scribe.api.session_view.build_effects")
def test_insert_commands_with_metadata_pending(mock_build: MagicMock) -> None:
    mock_effect = MagicMock()
    pending = [
        {
            "command_uuid": "uuid-1",
            "command_type": "medication_statement",
            "note_uuid": "note-uuid",
            "metadata": {"alert_facility": "true"},
        },
    ]
    mock_build.return_value = (
        [mock_effect],
        pending,
        [{"command_uuid": "uuid-1", "command_type": "medication_statement", "display": "Test"}],
        [],
    )

    view = _helper_instance()
    commands = [{"command_type": "medication_statement", "data": {"medication_text": "Test", "alert_facility": True}}]
    view.request = SimpleNamespace(body=json.dumps({"note_uuid": "note-uuid-123", "commands": commands}))
    result = view.post_insert_commands()

    assert result[0].status_code == HTTPStatus.OK
    data = json.loads(result[0].content)
    assert data["inserted"] == 1
    assert len(data["metadata_pending"]) == 1
    assert data["metadata_pending"][0]["command_uuid"] == "uuid-1"


@patch("hyperscribe.scribe.api.session_view.build_effects")
def test_insert_commands_empty(mock_build: MagicMock) -> None:
    mock_build.return_value = ([], [], [], [])

    view = _helper_instance()
    view.request = SimpleNamespace(body=json.dumps({"note_uuid": "note-uuid-123", "commands": []}))
    result = view.post_insert_commands()

    assert result[0].status_code == HTTPStatus.OK
    data = json.loads(result[0].content)
    assert data["inserted"] == 0
    assert data["metadata_pending"] == []
    assert len(result) == 1


def test_insert_commands_missing_note_uuid() -> None:
    view = _helper_instance()
    view.request = SimpleNamespace(body=json.dumps({"commands": []}))
    result = view.post_insert_commands()

    assert result[0].status_code == HTTPStatus.BAD_REQUEST
    assert "note_uuid" in json.loads(result[0].content)["error"]


def test_insert_commands_invalid_json() -> None:
    view = _helper_instance()
    view.request = SimpleNamespace(body="not-json")
    result = view.post_insert_commands()

    assert result[0].status_code == HTTPStatus.BAD_REQUEST
    assert "Invalid JSON" in json.loads(result[0].content)["error"]


@patch("hyperscribe.scribe.api.session_view.audit_event")
def test_insert_commands_build_validation_error_returns_400(mock_audit: MagicMock) -> None:
    """Regression for KOALA-5476: pydantic ValidationError during build() returns 400 with
    a structured ``validation_errors`` payload rather than crashing the whole batch with a 500.

    Per UAT feedback on PR #273, the response surfaces a friendly command-name label
    in ``display`` and a plain-English error sentence in ``errors`` (no raw input
    dictionary, no Pydantic-internal wording)."""
    view = _helper_instance()
    commands = [
        {"command_type": "vitals", "data": {"pulse": 8}, "display": "HR 8"},
    ]
    view.request = SimpleNamespace(body=json.dumps({"note_uuid": "note-uuid-123", "commands": commands}))
    result = view.post_insert_commands()

    assert len(result) == 1
    assert result[0].status_code == HTTPStatus.BAD_REQUEST
    body = json.loads(result[0].content)
    assert body["error"] == "Validation failed"
    assert len(body["validation_errors"]) == 1
    err = body["validation_errors"][0]
    assert err["command_type"] == "vitals"
    assert err["display"] == "Vitals"
    assert err["errors"] == ["pulse must be greater than or equal to 30 (currently 8)"]
    mock_audit.assert_called_once()
    assert mock_audit.call_args.args[1] == "VALIDATION_FAILED"


# --- /edit-existing-commands (KOALA-5485) ---


class _StubUUID:
    """Stand-in for the ``uuid.UUID`` objects returned by
    ``Command.objects.values_list("id", ...)`` against Postgres.

    The Postgres backend yields ``uuid.UUID`` instances for ``UUIDField``
    columns, NOT strings. ``hash(UUID(s)) != hash(s)``, so a dict keyed by
    the raw return values misses every string-keyed lookup - that's the
    bug that turned every legitimate amendment into a ``command_not_found``
    409 in UAT (KOALA-5485 iter-4 fix).

    This stub mirrors the salient behavior of ``uuid.UUID`` for the test:
    string-ish but with a non-string hash, so a faulty implementation that
    forgets to coerce will fail loudly. We can't use ``uuid.UUID`` directly
    here because the test fixtures use human-readable identifiers like
    ``"old-hpi-uuid"`` that aren't valid UUIDs - swapping every fixture to
    a real UUID would balloon the diff without improving the regression
    signal this stub already gives.
    """

    __slots__ = ("_s",)

    def __init__(self, s: str) -> None:
        self._s = s

    def __str__(self) -> str:
        return self._s

    def __repr__(self) -> str:
        return f"_StubUUID({self._s!r})"

    def __hash__(self) -> int:
        # Critically, the hash MUST differ from ``hash(self._s)`` - that's the
        # production type-mismatch we're modeling.
        return hash(("uuid", self._s))

    def __eq__(self, other: object) -> bool:
        if isinstance(other, _StubUUID):
            return self._s == other._s
        return NotImplemented


@patch("hyperscribe.scribe.api.session_view.audit_event")
@patch("hyperscribe.scribe.api.session_view.build_amend_edit_effects")
@patch("hyperscribe.scribe.api.session_view.Command")
def test_edit_existing_commands_rfv_direct_edit(
    mock_command: MagicMock, mock_build: MagicMock, mock_audit: MagicMock
) -> None:
    """Direct EDIT for chief_complaint surfaces the same uuid for old/new."""
    mock_effect = MagicMock()
    attempted = [
        {
            "section_key": "chief_complaint",
            "command_type": "rfv",
            "old_command_uuid": "rfv-uuid",
            "new_command_uuid": "rfv-uuid",
            "mode": "direct_edit",
            "display": "Headache",
        },
    ]
    mock_build.return_value = ([mock_effect], attempted)
    # State check: the RFV row is currently 'staged' (the only valid state for direct EDIT).
    # ``_StubUUID`` mirrors Postgres' return type for ``UUIDField`` columns:
    # the production query returns ``uuid.UUID`` instances, not strings, and the
    # session view must coerce them to ``str`` for the string-keyed lookup.
    mock_command.objects.filter.return_value.values_list.return_value = [
        (_StubUUID("rfv-uuid"), "staged"),
    ]

    view = _helper_instance()
    commands = [
        {
            "command_type": "rfv",
            "command_uuid": "rfv-uuid",
            "section_key": "chief_complaint",
            "data": {"comment": "Headache"},
            "display": "Headache",
        },
    ]
    view.request = SimpleNamespace(body=json.dumps({"note_uuid": "note-uuid-123", "commands": commands}))
    result = view.post_edit_existing_commands()

    assert result[0].status_code == HTTPStatus.OK
    data = json.loads(result[0].content)
    assert data["attempted"] == attempted
    # KOALA-5485: 'rejected' is no longer surfaced in the response. Silent
    # drops are logged at WARN inside build_amend_edit_effects instead.
    assert "rejected" not in data
    assert len(result) == 2  # JSONResponse + 1 effect
    assert result[1] is mock_effect
    mock_build.assert_called_once_with(commands, "note-uuid-123", {"AlertFacilityCommands": set()})
    mock_audit.assert_called_once()
    audit_call = mock_audit.call_args
    assert audit_call.args[0] == "note-uuid-123"
    assert audit_call.args[1] == "AMEND_EXISTING_COMMANDS"
    assert audit_call.args[2]["edit_count"] == 1
    assert audit_call.args[2]["effect_count"] == 1
    assert audit_call.args[2]["entries"][0]["mode"] == "direct_edit"


@patch("hyperscribe.scribe.api.session_view.audit_event")
@patch("hyperscribe.scribe.api.session_view.build_amend_edit_effects")
@patch("hyperscribe.scribe.api.session_view.Command")
def test_edit_existing_commands_hpi_void_recreate(
    mock_command: MagicMock, mock_build: MagicMock, mock_audit: MagicMock
) -> None:
    """Void+recreate for HPI surfaces a different uuid for new vs old."""
    eie_effect = MagicMock()
    originate_effect = MagicMock()
    commit_effect = MagicMock()
    attempted = [
        {
            "section_key": "history_of_present_illness",
            "command_type": "hpi",
            "old_command_uuid": "old-hpi-uuid",
            "new_command_uuid": "new-hpi-uuid",
            "mode": "void_recreate",
            "display": "Two weeks of headaches",
        },
    ]
    mock_build.return_value = ([eie_effect, originate_effect, commit_effect], attempted)
    # State check: HPI row is currently 'committed' - valid for void+recreate.
    # See ``_StubUUID`` docstring: Postgres ``uuid`` columns return ``UUID``
    # objects, not strings.
    mock_command.objects.filter.return_value.values_list.return_value = [
        (_StubUUID("old-hpi-uuid"), "committed"),
    ]

    view = _helper_instance()
    commands = [
        {
            "command_type": "hpi",
            "command_uuid": "old-hpi-uuid",
            "section_key": "history_of_present_illness",
            "data": {"narrative": "Two weeks of headaches"},
            "display": "Two weeks of headaches",
        },
    ]
    view.request = SimpleNamespace(body=json.dumps({"note_uuid": "note-uuid-123", "commands": commands}))
    result = view.post_edit_existing_commands()

    assert result[0].status_code == HTTPStatus.OK
    data = json.loads(result[0].content)
    assert data["attempted"] == attempted
    assert len(result) == 4  # JSONResponse + 3 effects
    audit_call = mock_audit.call_args
    assert audit_call.args[1] == "AMEND_EXISTING_COMMANDS"
    assert audit_call.args[2]["entries"][0]["mode"] == "void_recreate"
    assert audit_call.args[2]["entries"][0]["old_command_uuid"] == "old-hpi-uuid"
    assert audit_call.args[2]["entries"][0]["new_command_uuid"] == "new-hpi-uuid"


@patch("hyperscribe.scribe.api.session_view.validate_proposals", return_value=[])
@patch("hyperscribe.scribe.api.session_view.audit_event")
@patch("hyperscribe.scribe.api.session_view.build_amend_edit_effects")
def test_edit_existing_commands_silently_drops_disallowed_section(
    mock_build: MagicMock, mock_audit: MagicMock, mock_validate: MagicMock
) -> None:
    """Sections not in EDITABLE_AMEND_SECTIONS are silently dropped (logged at WARN
    inside build_amend_edit_effects). The response carries only the attempted
    list - no parallel `rejected` field. Rationale: defense-in-depth, not UX -
    the frontend should never send a non-editable section in the first place;
    surfacing them as a structured response field encourages relying on it.
    """
    mock_build.return_value = ([], [])

    view = _helper_instance()
    # validate_proposals runs before the section_key filter, so the payload
    # must pass shape validation for this test to actually exercise the
    # silent-drop path. Use a fully valid prescribe payload — the section
    # filter (not the validator) is what we're verifying drops it.
    commands = [
        {
            "command_type": "prescribe",
            "command_uuid": "rx-uuid",
            "section_key": "_recommended",  # not in EDITABLE_AMEND_SECTIONS
            "data": {
                "fdb_code": "285665",
                "sig": "Take 1 tablet by mouth daily",
                "quantity_to_dispense": 30,
                "type_to_dispense": "C48480",
                "refills": 2,
                "substitutions": "allowed",
                "days_supply": 30,
                "note_to_pharmacist": "",
            },
            "display": "Lisinopril",
        },
    ]
    view.request = SimpleNamespace(body=json.dumps({"note_uuid": "note-uuid-123", "commands": commands}))
    result = view.post_edit_existing_commands()

    assert result[0].status_code == HTTPStatus.OK
    data = json.loads(result[0].content)
    assert data["attempted"] == []
    # No `rejected` parallel field anymore.
    assert "rejected" not in data
    # Audit still gets the (empty) entries list under the renamed type.
    audit_call = mock_audit.call_args
    assert audit_call.args[1] == "AMEND_EXISTING_COMMANDS"
    assert audit_call.args[2]["edit_count"] == 0
    assert audit_call.args[2]["entries"] == []


@patch("hyperscribe.scribe.api.session_view.audit_event")
@patch("hyperscribe.scribe.api.session_view.build_amend_edit_effects")
def test_edit_existing_commands_silently_drops_missing_command_uuid(
    mock_build: MagicMock, mock_audit: MagicMock
) -> None:
    """An editable section without a command_uuid is silently dropped, not silently
    turned into a fresh insert. The frontend should never submit this shape; if it
    does, the drop is logged at WARN inside build_amend_edit_effects.
    """
    mock_build.return_value = ([], [])

    view = _helper_instance()
    commands = [
        {
            "command_type": "rfv",
            "section_key": "chief_complaint",
            "data": {"comment": "Headache"},
            "display": "Headache",
        },
    ]
    view.request = SimpleNamespace(body=json.dumps({"note_uuid": "note-uuid-123", "commands": commands}))
    result = view.post_edit_existing_commands()

    assert result[0].status_code == HTTPStatus.OK
    data = json.loads(result[0].content)
    assert data["attempted"] == []
    assert "rejected" not in data


@patch("hyperscribe.scribe.api.session_view.audit_event")
@patch("hyperscribe.scribe.api.session_view.build_amend_edit_effects")
def test_edit_existing_commands_validation_error(mock_build: MagicMock, mock_audit: MagicMock) -> None:
    """Per-field validation runs against amendment edits too - over-long narratives bounce."""
    view = _helper_instance()
    commands = [
        {
            "command_type": "hpi",
            "command_uuid": "old-hpi-uuid",
            "section_key": "history_of_present_illness",
            "data": {"narrative": "x" * 999999},  # this won't trip current rules but we use a real rule below
        },
        # Use a known rule that DOES trip: prescribe sig over 1000 chars.
        {
            "command_type": "prescribe",
            "command_uuid": "old-rx-uuid",
            "section_key": "chief_complaint",  # ignored when validation fails first
            "data": {"sig": "x" * 1001},
            "display": "Rx",
        },
    ]
    view.request = SimpleNamespace(body=json.dumps({"note_uuid": "note-uuid-123", "commands": commands}))
    result = view.post_edit_existing_commands()

    assert result[0].status_code == HTTPStatus.BAD_REQUEST
    payload = json.loads(result[0].content)
    assert "validation_errors" in payload
    mock_build.assert_not_called()
    # Validation failure still gets audited.
    audit_event_types = [c.args[1] for c in mock_audit.call_args_list]
    assert "VALIDATION_FAILED" in audit_event_types


def test_edit_existing_commands_missing_note_uuid() -> None:
    view = _helper_instance()
    view.request = SimpleNamespace(body=json.dumps({"commands": []}))
    result = view.post_edit_existing_commands()

    assert result[0].status_code == HTTPStatus.BAD_REQUEST
    assert "note_uuid" in json.loads(result[0].content)["error"]


def test_edit_existing_commands_invalid_json() -> None:
    view = _helper_instance()
    view.request = SimpleNamespace(body="not-json")
    result = view.post_edit_existing_commands()

    assert result[0].status_code == HTTPStatus.BAD_REQUEST
    assert "Invalid JSON" in json.loads(result[0].content)["error"]


@patch("hyperscribe.scribe.api.session_view.Command")
@patch("hyperscribe.scribe.api.session_view.ScribeSummary")
@patch("hyperscribe.scribe.api.session_view.audit_event")
@patch("hyperscribe.scribe.api.session_view.build_amend_edit_effects")
def test_edit_existing_commands_does_not_touch_scribe_summary(
    mock_build: MagicMock,
    mock_audit: MagicMock,
    mock_summary: MagicMock,
    mock_command: MagicMock,
) -> None:
    """KOALA-5485: amendment edits must NOT write to ScribeSummary.

    The ``was_finalized`` latch is set by ``/save-summary`` on first approval
    and is intentionally one-way: any number of amendment edit roundtrips
    must leave it True. Pinning this at the endpoint level keeps a future
    refactor from accidentally introducing a write that clears the latch
    (which would re-show the "Accept and sign" wording and break the
    distinction between fresh approval and amendment).
    """
    mock_effect = MagicMock()
    mock_build.return_value = (
        [mock_effect],
        [
            {
                "section_key": "chief_complaint",
                "command_type": "rfv",
                "old_command_uuid": "rfv-uuid",
                "new_command_uuid": "rfv-uuid",
                "mode": "direct_edit",
                "display": "Headache",
            },
        ],
    )
    mock_command.objects.filter.return_value.values_list.return_value = [
        (_StubUUID("rfv-uuid"), "staged"),
    ]

    view = _helper_instance()
    view.request = SimpleNamespace(
        body=json.dumps(
            {
                "note_uuid": "note-uuid-123",
                "commands": [
                    {
                        "command_type": "rfv",
                        "command_uuid": "rfv-uuid",
                        "section_key": "chief_complaint",
                        "data": {"comment": "Headache"},
                        "display": "Headache",
                    },
                ],
            }
        )
    )
    view.post_edit_existing_commands()

    mock_summary.objects.update_or_create.assert_not_called()
    mock_summary.objects.create.assert_not_called()
    mock_summary.objects.filter.assert_not_called()
    mock_summary.objects.get.assert_not_called()


@patch("hyperscribe.scribe.api.session_view.audit_event")
@patch("hyperscribe.scribe.api.session_view.build_amend_edit_effects")
@patch("hyperscribe.scribe.api.session_view.Command")
def test_edit_existing_commands_rejects_stale_amend_on_already_voided_row(
    mock_command: MagicMock, mock_build: MagicMock, mock_audit: MagicMock
) -> None:
    """Cross-tab concurrency: Tab A amends HPI X -> Y (X is now entered_in_error).
    Tab B (stale, still showing X) submits its own amend against X. The backend
    must reject Tab B's amend with HTTP 409 so the frontend can prompt reload,
    not happily emit EIE(X) on an already-voided row.
    """
    # Tab B's request: amend HPI against uuid X.
    # State in DB: X is now 'entered_in_error' (Tab A already voided it).
    mock_command.objects.filter.return_value.values_list.return_value = [
        (_StubUUID("old-hpi-uuid"), "entered_in_error"),
    ]

    view = _helper_instance()
    commands = [
        {
            "command_type": "hpi",
            "command_uuid": "old-hpi-uuid",
            "section_key": "history_of_present_illness",
            "data": {"narrative": "Tab B's stale edit"},
            "display": "Tab B's stale edit",
        },
    ]
    view.request = SimpleNamespace(body=json.dumps({"note_uuid": "note-uuid-123", "commands": commands}))
    result = view.post_edit_existing_commands()

    assert result[0].status_code == HTTPStatus.CONFLICT
    body = json.loads(result[0].content)
    assert "error" in body
    assert "conflicts" in body
    assert len(body["conflicts"]) == 1
    conflict = body["conflicts"][0]
    assert conflict["command_uuid"] == "old-hpi-uuid"
    assert conflict["current_state"] == "entered_in_error"
    assert conflict["reason"] == "state_mismatch_already_voided"

    # Build must NOT have been called - no effects emitted on conflict.
    mock_build.assert_not_called()
    # Conflict audit fired with the renamed audit type.
    audit_types = [c.args[1] for c in mock_audit.call_args_list]
    assert "AMEND_CONFLICT" in audit_types


@patch("hyperscribe.scribe.api.session_view.audit_event")
@patch("hyperscribe.scribe.api.session_view.build_amend_edit_effects")
@patch("hyperscribe.scribe.api.session_view.Command")
def test_edit_existing_commands_rejects_direct_edit_on_non_staged_rfv(
    mock_command: MagicMock, mock_build: MagicMock, mock_audit: MagicMock
) -> None:
    """RFV (chief_complaint) direct-EDIT requires the row to be 'staged'. If
    a future home-app change starts committing RFV, the direct EDIT would be
    rejected with "Command must be staged in order to be edited." The
    state-check catches this in the plugin first.
    """
    mock_command.objects.filter.return_value.values_list.return_value = [
        (_StubUUID("rfv-uuid"), "committed"),
    ]

    view = _helper_instance()
    commands = [
        {
            "command_type": "rfv",
            "command_uuid": "rfv-uuid",
            "section_key": "chief_complaint",
            "data": {"comment": "Tab B's stale CC edit"},
            "display": "Tab B's stale CC edit",
        },
    ]
    view.request = SimpleNamespace(body=json.dumps({"note_uuid": "note-uuid-123", "commands": commands}))
    result = view.post_edit_existing_commands()

    assert result[0].status_code == HTTPStatus.CONFLICT
    body = json.loads(result[0].content)
    assert body["conflicts"][0]["reason"] == "state_mismatch_expected_staged"
    assert body["conflicts"][0]["current_state"] == "committed"
    mock_build.assert_not_called()


@patch("hyperscribe.scribe.api.session_view.audit_event")
@patch("hyperscribe.scribe.api.session_view.build_amend_edit_effects")
@patch("hyperscribe.scribe.api.session_view.Command")
def test_edit_existing_commands_rejects_when_command_uuid_missing_from_db(
    mock_command: MagicMock, mock_build: MagicMock, mock_audit: MagicMock
) -> None:
    """If a proposal's command_uuid doesn't resolve to any Command row, treat
    it as a conflict (e.g., stale frontend cache, deleted note). Surface it
    rather than silently no-op or emit EIE on a non-existent row.
    """
    # Filter returns nothing for the requested uuid.
    mock_command.objects.filter.return_value.values_list.return_value = []

    view = _helper_instance()
    commands = [
        {
            "command_type": "hpi",
            "command_uuid": "ghost-uuid",
            "section_key": "history_of_present_illness",
            "data": {"narrative": "edit"},
            "display": "edit",
        },
    ]
    view.request = SimpleNamespace(body=json.dumps({"note_uuid": "note-uuid-123", "commands": commands}))
    result = view.post_edit_existing_commands()

    assert result[0].status_code == HTTPStatus.CONFLICT
    body = json.loads(result[0].content)
    assert body["conflicts"][0]["reason"] == "command_not_found"
    assert body["conflicts"][0]["current_state"] == "missing"


@patch("hyperscribe.scribe.api.session_view.audit_event")
@patch("hyperscribe.scribe.api.session_view.build_amend_edit_effects")
@patch("hyperscribe.scribe.api.session_view.Command")
def test_edit_existing_commands_state_lookup_handles_uuid_type_from_postgres(
    mock_command: MagicMock, mock_build: MagicMock, mock_audit: MagicMock
) -> None:
    """KOALA-5485 regression: ``Command.id`` is a UUIDField backed by
    Postgres ``uuid``, so ``.values_list("id", ...)`` yields ``uuid.UUID``
    instances, not strings. ``hash(UUID(s)) != hash(s)``, so a dict keyed
    by the raw return values misses every string-keyed lookup - turning
    every legitimate amendment into a spurious ``command_not_found`` 409.

    This test pins the type-coercion path: the state-lookup dict MUST be
    keyed by ``str``, and the ``cmd_uuid`` (a string from JSON) MUST
    resolve. The other amendment tests use ``_StubUUID`` to enforce this
    invariant on the type-mismatch axis without relying on a real Postgres
    cursor. This test isolates the contract.
    """
    mock_effect = MagicMock()
    attempted = [
        {
            "section_key": "chief_complaint",
            "command_type": "rfv",
            "old_command_uuid": "rfv-uuid",
            "new_command_uuid": "rfv-uuid",
            "mode": "direct_edit",
            "display": "Headache",
        },
    ]
    mock_build.return_value = ([mock_effect], attempted)
    # Simulate the production query's actual return type: ``UUID``-like
    # objects whose hash differs from ``hash(str(uid))``. If the session
    # view ever stops coercing with ``str(...)`` and reverts to ``dict(...)``
    # of the raw tuples, this test bombs with HTTPStatus.CONFLICT +
    # ``command_not_found`` - the exact UAT failure mode.
    mock_command.objects.filter.return_value.values_list.return_value = [
        (_StubUUID("rfv-uuid"), "staged"),
    ]

    view = _helper_instance()
    commands = [
        {
            "command_type": "rfv",
            "command_uuid": "rfv-uuid",
            "section_key": "chief_complaint",
            "data": {"comment": "Headache"},
            "display": "Headache",
        },
    ]
    view.request = SimpleNamespace(body=json.dumps({"note_uuid": "note-uuid-123", "commands": commands}))
    result = view.post_edit_existing_commands()

    # The happy path must succeed - a regression here means the type
    # coercion is gone and every UAT amendment will 409 again.
    assert result[0].status_code == HTTPStatus.OK, (
        f"State-check must coerce UUID -> str so lookups by string command_uuid succeed; "
        f"got {result[0].status_code} with body {json.loads(result[0].content)!r}"
    )
    body = json.loads(result[0].content)
    assert "conflicts" not in body
    mock_build.assert_called_once_with(commands, "note-uuid-123", {"AlertFacilityCommands": set()})


@patch("hyperscribe.scribe.api.session_view.audit_event")
@patch("hyperscribe.scribe.api.session_view.build_amend_edit_effects")
@patch("hyperscribe.scribe.api.session_view.Command")
def test_edit_existing_commands_audit_payload_excludes_display_phi(
    mock_command: MagicMock, mock_build: MagicMock, mock_audit: MagicMock
) -> None:
    """HIPAA regression: the AMEND_EXISTING_COMMANDS audit payload must NOT
    carry the ``display`` field. For HPI / ROS / PE / lab_results / current
    medications, ``display`` is free-text clinical narrative; persisting it
    into ``ScribeAuditLog.events`` is PHI in a log. Even 80-character truncation
    still leaks clinical content. The audit keeps only structural identifiers
    (section_key, command_type, uuids, mode).
    """
    mock_effect = MagicMock()
    attempted = [
        {
            "section_key": "history_of_present_illness",
            "command_type": "hpi",
            "old_command_uuid": "old-hpi-uuid",
            "new_command_uuid": "new-hpi-uuid",
            "mode": "void_recreate",
            "display": "Patient presents with 2 weeks of frontal headaches, worse with bright light",
        },
    ]
    mock_build.return_value = ([mock_effect], attempted)
    mock_command.objects.filter.return_value.values_list.return_value = [(_StubUUID("old-hpi-uuid"), "committed")]

    view = _helper_instance()
    commands = [
        {
            "command_type": "hpi",
            "command_uuid": "old-hpi-uuid",
            "section_key": "history_of_present_illness",
            "data": {"narrative": "Patient presents with 2 weeks of frontal headaches"},
            "display": "Patient presents with 2 weeks of frontal headaches, worse with bright light",
        },
    ]
    view.request = SimpleNamespace(body=json.dumps({"note_uuid": "note-uuid-123", "commands": commands}))
    view.post_edit_existing_commands()

    audit_calls = [c for c in mock_audit.call_args_list if c.args[1] == "AMEND_EXISTING_COMMANDS"]
    assert len(audit_calls) == 1
    payload = audit_calls[0].args[2]
    assert payload["entries"], "expected at least one entry to assert against"
    for entry in payload["entries"]:
        assert "display" not in entry, (
            f"AMEND_EXISTING_COMMANDS audit payload must not carry 'display' (PHI risk); got: {sorted(entry.keys())}"
        )
        assert set(entry.keys()) == {
            "section_key",
            "command_type",
            "old_command_uuid",
            "new_command_uuid",
            "mode",
        }


@patch("hyperscribe.scribe.api.session_view.audit_event")
@patch("hyperscribe.scribe.api.session_view.build_amend_edit_effects")
@patch("hyperscribe.scribe.api.session_view.Command")
def test_edit_existing_commands_reads_state_before_emitting_effects(
    mock_command: MagicMock,
    mock_build: MagicMock,
    mock_audit: MagicMock,
) -> None:
    """The eligibility check must read Command.state via the plugin's view
    before deciding whether to emit effects. This pins the check-then-emit
    pattern - the common stale-tab case (Tab B submits after Tab A's EIE has
    landed) is caught here.

    There is NO atomic/row-lock guarantee at the plugin level: the sandbox
    bans ``from django.db import transaction`` (only ``from django.db
    .transaction import atomic`` is whitelisted), ``select_for_update()`` on
    the Command view fails at the SQL layer (FOR UPDATE on an outer-joined
    view), and the EnterInError effect is processed by home-app in its own
    transaction anyway. See the endpoint docstring for the residual race
    window and its visible artifact (duplicate Originate on near-simultaneous
    submits against a still-committed row).
    """
    mock_effect = MagicMock()
    attempted = [
        {
            "section_key": "history_of_present_illness",
            "command_type": "hpi",
            "old_command_uuid": "old-hpi-uuid",
            "new_command_uuid": "new-hpi-uuid",
            "mode": "void_recreate",
            "display": "narrative",
        },
    ]
    mock_build.return_value = ([mock_effect], attempted)

    mock_command.objects.filter.return_value.values_list.return_value = [(_StubUUID("old-hpi-uuid"), "committed")]

    view = _helper_instance()
    commands = [
        {
            "command_type": "hpi",
            "command_uuid": "old-hpi-uuid",
            "section_key": "history_of_present_illness",
            "data": {"narrative": "edit"},
            "display": "narrative",
        },
    ]
    view.request = SimpleNamespace(body=json.dumps({"note_uuid": "note-uuid-123", "commands": commands}))
    view.post_edit_existing_commands()

    # The Command query went through .filter() (the SDK-sandbox-compatible path).
    mock_command.objects.filter.assert_called_once()
    # And NOT through the no-longer-supported select_for_update() path.
    mock_command.objects.select_for_update.assert_not_called()
    # Happy path: build_amend_edit_effects was invoked (no conflict surfaced).
    mock_build.assert_called_once_with(commands, "note-uuid-123", {"AlertFacilityCommands": set()})


@patch("hyperscribe.scribe.api.session_view.audit_event")
@patch("hyperscribe.scribe.api.session_view.build_amend_edit_effects")
@patch("hyperscribe.scribe.api.session_view.Command")
def test_amend_conflict_audit_payload_excludes_display_phi(
    mock_command: MagicMock, mock_build: MagicMock, mock_audit: MagicMock
) -> None:
    """HIPAA regression: the AMEND_CONFLICT audit payload must also not carry
    free-text clinical narrative. Conflicts are emitted on cross-tab races
    against committed/voided rows - same PHI surface area as the success path.
    The structured conflict shape (section_key, command_type, uuid, state,
    reason) is already PHI-free; this test pins that.
    """
    mock_command.objects.filter.return_value.values_list.return_value = [
        (_StubUUID("old-hpi-uuid"), "entered_in_error"),
    ]

    view = _helper_instance()
    commands = [
        {
            "command_type": "hpi",
            "command_uuid": "old-hpi-uuid",
            "section_key": "history_of_present_illness",
            "data": {"narrative": "Tab B stale narrative with PHI"},
            "display": "Patient reports severe abdominal pain radiating to right shoulder",
        },
    ]
    view.request = SimpleNamespace(body=json.dumps({"note_uuid": "note-uuid-123", "commands": commands}))
    view.post_edit_existing_commands()

    audit_calls = [c for c in mock_audit.call_args_list if c.args[1] == "AMEND_CONFLICT"]
    assert len(audit_calls) == 1
    payload = audit_calls[0].args[2]
    for conflict in payload["conflicts"]:
        assert "display" not in conflict, (
            f"AMEND_CONFLICT conflict entry must not carry 'display' (PHI risk); got: {sorted(conflict.keys())}"
        )
    # build_amend_edit_effects was not called - no effects emitted on conflict.
    mock_build.assert_not_called()


@patch("hyperscribe.scribe.api.session_view.audit_event")
@patch("hyperscribe.scribe.api.session_view.build_amend_edit_effects")
@patch("hyperscribe.scribe.api.session_view.Command")
def test_amend_audit_payload_does_not_propagate_new_attempted_keys(
    mock_command: MagicMock, mock_build: MagicMock, mock_audit: MagicMock
) -> None:
    """HIPAA defense-in-depth: the AMEND_EXISTING_COMMANDS audit payload is built
    from a fixed key whitelist. If a future change adds a new key to the
    ``attempted`` records (e.g., the ``display`` field that was historically
    surfaced there), it must NOT silently propagate into the audit log.

    This test pins the whitelist mechanism: even when ``attempted`` carries a
    phantom ``_future_phi`` key (simulating a future record-shape regression),
    the audit entry only contains the structural identifiers.
    """
    mock_effect = MagicMock()
    attempted = [
        {
            "section_key": "history_of_present_illness",
            "command_type": "hpi",
            "old_command_uuid": "old-hpi-uuid",
            "new_command_uuid": "new-hpi-uuid",
            "mode": "void_recreate",
            "display": "free-text clinical narrative that must not leak",
            # Phantom key simulating a future record-shape regression.
            "_future_phi": "Patient reports severe abdominal pain (PHI)",
        },
    ]
    mock_build.return_value = ([mock_effect], attempted)
    mock_command.objects.filter.return_value.values_list.return_value = [(_StubUUID("old-hpi-uuid"), "committed")]

    view = _helper_instance()
    commands = [
        {
            "command_type": "hpi",
            "command_uuid": "old-hpi-uuid",
            "section_key": "history_of_present_illness",
            "data": {"narrative": "edit"},
            "display": "narrative",
        },
    ]
    view.request = SimpleNamespace(body=json.dumps({"note_uuid": "note-uuid-123", "commands": commands}))
    view.post_edit_existing_commands()

    audit_calls = [c for c in mock_audit.call_args_list if c.args[1] == "AMEND_EXISTING_COMMANDS"]
    assert len(audit_calls) == 1
    payload = audit_calls[0].args[2]
    assert payload["entries"], "expected at least one entry to assert against"
    expected_keys = {"section_key", "command_type", "old_command_uuid", "new_command_uuid", "mode"}
    for entry in payload["entries"]:
        actual_keys = set(entry.keys())
        assert actual_keys == expected_keys, (
            f"AMEND_EXISTING_COMMANDS audit entries must be built from the fixed whitelist "
            f"{sorted(expected_keys)}; got: {sorted(actual_keys)}. The dict comprehension "
            f"over a whitelist constant prevents new attempted-record keys from silently "
            f"leaking PHI into the audit log."
        )
        assert "_future_phi" not in entry
        assert "display" not in entry


@patch("hyperscribe.scribe.api.session_view.audit_event")
@patch("hyperscribe.scribe.api.session_view.build_amend_edit_effects")
@patch("hyperscribe.scribe.api.session_view.Command")
def test_edit_existing_commands_audit_fires_after_state_check(
    mock_command: MagicMock,
    mock_build: MagicMock,
    mock_audit: MagicMock,
) -> None:
    """Ordering invariant: ``audit_event(AMEND_EXISTING_COMMANDS, ...)`` must
    fire AFTER the Command state read and ``build_amend_edit_effects`` call.

    Why this matters: ``audit_event()`` catches broad ``Exception`` via
    ``log.exception(...)`` so an audit-write failure cannot suppress the
    response or short-circuit effect emission. We pin the ordering so a
    future refactor can't accidentally hoist the audit above the state read
    (which would let an audit-side DB failure swallow the actual amendment).
    """
    mock_effect = MagicMock()
    attempted = [
        {
            "section_key": "history_of_present_illness",
            "command_type": "hpi",
            "old_command_uuid": "old-hpi-uuid",
            "new_command_uuid": "new-hpi-uuid",
            "mode": "void_recreate",
        },
    ]
    mock_build.return_value = ([mock_effect], attempted)
    mock_command.objects.filter.return_value.values_list.return_value = [(_StubUUID("old-hpi-uuid"), "committed")]

    # Record the order in which key collaborators are touched.
    call_log: list[str] = []

    def record_filter(*_args: Any, **_kwargs: Any) -> MagicMock:
        call_log.append("state_read")
        # Re-stage the chained mock so the production code keeps working.
        chained = MagicMock()
        chained.values_list.return_value = [(_StubUUID("old-hpi-uuid"), "committed")]
        return chained

    mock_command.objects.filter.side_effect = record_filter

    def record_build(*_args: Any, **_kwargs: Any) -> tuple[list[Any], list[dict[str, Any]]]:
        call_log.append("build_effects")
        return ([mock_effect], attempted)

    mock_build.side_effect = record_build

    def record_audit(*args: Any, **_kwargs: Any) -> None:
        if len(args) >= 2 and args[1] in ("AMEND_EXISTING_COMMANDS", "AMEND_CONFLICT"):
            call_log.append(f"audit:{args[1]}")

    mock_audit.side_effect = record_audit

    view = _helper_instance()
    commands = [
        {
            "command_type": "hpi",
            "command_uuid": "old-hpi-uuid",
            "section_key": "history_of_present_illness",
            "data": {"narrative": "edit"},
            "display": "narrative",
        },
    ]
    view.request = SimpleNamespace(body=json.dumps({"note_uuid": "note-uuid-123", "commands": commands}))
    view.post_edit_existing_commands()

    # State read came first, build_effects came second, audit came last.
    assert call_log == ["state_read", "build_effects", "audit:AMEND_EXISTING_COMMANDS"], (
        f"audit_event(AMEND_EXISTING_COMMANDS) must fire after the state read + effect emission step. Got: {call_log}"
    )


@patch("hyperscribe.scribe.api.session_view.audit_event")
@patch("hyperscribe.scribe.api.session_view.build_amend_edit_effects")
@patch("hyperscribe.scribe.api.session_view.Command")
def test_amend_conflict_audit_fires_after_state_check(
    mock_command: MagicMock,
    mock_build: MagicMock,
    mock_audit: MagicMock,
) -> None:
    """Same ordering invariant for the AMEND_CONFLICT branch: the conflict
    audit must fire AFTER the state read decides the row is incompatible.
    ``build_amend_edit_effects`` must NOT have been called (conflicts short-
    circuit effect emission).
    """
    call_log: list[str] = []

    def record_filter(*_args: Any, **_kwargs: Any) -> MagicMock:
        call_log.append("state_read")
        chained = MagicMock()
        chained.values_list.return_value = [(_StubUUID("old-hpi-uuid"), "entered_in_error")]
        return chained

    mock_command.objects.filter.side_effect = record_filter

    def record_audit(*args: Any, **_kwargs: Any) -> None:
        if len(args) >= 2 and args[1] in ("AMEND_EXISTING_COMMANDS", "AMEND_CONFLICT"):
            call_log.append(f"audit:{args[1]}")

    mock_audit.side_effect = record_audit

    view = _helper_instance()
    commands = [
        {
            "command_type": "hpi",
            "command_uuid": "old-hpi-uuid",
            "section_key": "history_of_present_illness",
            "data": {"narrative": "edit"},
            "display": "Patient reports severe abdominal pain (PHI)",
        },
    ]
    view.request = SimpleNamespace(body=json.dumps({"note_uuid": "note-uuid-123", "commands": commands}))
    result = view.post_edit_existing_commands()

    assert result[0].status_code == HTTPStatus.CONFLICT
    # State read first, then audit. build_amend_edit_effects was not called.
    assert call_log == ["state_read", "audit:AMEND_CONFLICT"], (
        f"audit_event(AMEND_CONFLICT) must fire after the state read and conflicts must "
        f"short-circuit effect emission. Got: {call_log}"
    )
    mock_build.assert_not_called()


# --- /insert-metadata ---


@patch("hyperscribe.scribe.api.session_view.build_metadata_effects")
def test_insert_metadata_success(mock_meta: MagicMock) -> None:
    mock_effect = MagicMock()
    mock_meta.return_value = [mock_effect]

    view = _helper_instance()
    pending = [
        {
            "command_uuid": "uuid-1",
            "command_type": "medication_statement",
            "note_uuid": "note-uuid",
            "metadata": {"alert_facility": "true"},
        },
    ]
    view.request = SimpleNamespace(body=json.dumps({"note_uuid": "note-uuid", "pending": pending}))
    result = view.post_insert_metadata()

    assert result[0].status_code == HTTPStatus.OK
    data = json.loads(result[0].content)
    assert data["ok"] is True
    assert data["metadata_count"] == 1
    assert len(result) == 2
    mock_meta.assert_called_once_with(pending)


def test_insert_metadata_empty_pending() -> None:
    view = _helper_instance()
    view.request = SimpleNamespace(body=json.dumps({"note_uuid": "note-uuid", "pending": []}))
    result = view.post_insert_metadata()

    assert result[0].status_code == HTTPStatus.OK
    data = json.loads(result[0].content)
    assert data["ok"] is True


def test_insert_metadata_invalid_json() -> None:
    view = _helper_instance()
    view.request = SimpleNamespace(body="not-json")
    result = view.post_insert_metadata()

    assert result[0].status_code == HTTPStatus.BAD_REQUEST
    assert "Invalid JSON" in json.loads(result[0].content)["error"]


# --- /note-commands ---


@patch("canvas_sdk.v1.data.command.Command")
def test_note_commands_returns_full_shape(mock_command: MagicMock) -> None:
    """Every synced Command lands in `from_the_note` with the locked-card
    shape the frontend renders: label + raw data + details list."""
    mock_command.objects.filter.return_value.exclude.return_value.values.return_value = [
        {"id": "uuid-1", "schema_key": "hpi", "data": {"narrative": "Pain"}},
    ]
    view = _helper_instance()
    view.request = SimpleNamespace(query_params={"note_id": "note-uuid"}, headers={})
    result = view.get_note_commands()

    assert result[0].status_code == HTTPStatus.OK
    assert json.loads(result[0].content)["commands"] == [
        {
            "command_uuid": "uuid-1",
            "command_type": "hpi",
            "section_key": "from_the_note",
            "label": "HPI",
            "data": {"narrative": "Pain"},
            "details": [{"label": "Narrative", "value": "Pain"}],
            "already_documented": True,
            "_from_note": True,
        }
    ]


@patch("canvas_sdk.v1.data.command.CommandMetadata")
@patch("canvas_sdk.v1.data.command.Command")
def test_note_commands_appends_alert_facility_from_metadata(mock_command: MagicMock, mock_metadata: MagicMock) -> None:
    """Flag on: the Alert Facility flag (stored as command metadata, not in
    Command.data) is read back and appended as a detail so it stays visible on
    the flat ADDITIONAL COMMANDS card after commit."""
    mock_command.objects.filter.return_value.exclude.return_value.values.return_value = [
        {"id": "uuid-rx", "schema_key": "prescribe", "data": {"sig": "1 tab daily"}},
    ]
    mock_metadata.objects.filter.return_value.values.return_value = [
        {"command__id": "uuid-rx", "value": "No"},
    ]
    view = _helper_instance()
    view.secrets["AlertFacilityCommands"] = "prescribe,adjust_prescription,refill,medication_statement,stop_medication"
    view.request = SimpleNamespace(query_params={"note_id": "note-uuid"}, headers={})
    result = view.get_note_commands()

    details = json.loads(result[0].content)["commands"][0]["details"]
    assert {"label": "Alert Facility", "value": "No"} in details


@patch("canvas_sdk.v1.data.command.CommandMetadata")
@patch("canvas_sdk.v1.data.command.Command")
def test_note_commands_respects_command_allowlist(mock_command: MagicMock, mock_metadata: MagicMock) -> None:
    """Only command types in AlertFacilityCommands show the flag — even a disallowed
    command that has recorded metadata is left without an Alert Facility line."""
    mock_command.objects.filter.return_value.exclude.return_value.values.return_value = [
        {"id": "uuid-rx", "schema_key": "prescribe", "data": {}},
        {"id": "uuid-ref", "schema_key": "refill", "data": {}},
    ]
    mock_metadata.objects.filter.return_value.values.return_value = [
        {"command__id": "uuid-rx", "value": "Yes"},
        {"command__id": "uuid-ref", "value": "No"},
    ]
    view = _helper_instance()
    view.secrets["AlertFacilityCommands"] = "prescribe"  # refill NOT allowed
    view.request = SimpleNamespace(query_params={"note_id": "note-uuid"}, headers={})
    result = view.get_note_commands()

    details_by_id = {c["command_uuid"]: c["details"] for c in json.loads(result[0].content)["commands"]}
    assert {"label": "Alert Facility", "value": "Yes"} in details_by_id["uuid-rx"]
    assert all(d["label"] != "Alert Facility" for d in details_by_id["uuid-ref"])


@patch("canvas_sdk.v1.data.command.CommandMetadata")
@patch("canvas_sdk.v1.data.command.Command")
def test_note_commands_omits_alert_facility_without_metadata(mock_command: MagicMock, mock_metadata: MagicMock) -> None:
    """No stored metadata means a pre-feature (or non-Scribe) command — post-feature
    commands always carry an explicit alert_facility metadata row. Such historical
    cards show NO Alert Facility line, so history is left unaltered."""
    mock_command.objects.filter.return_value.exclude.return_value.values.return_value = [
        {"id": "uuid-rx", "schema_key": "prescribe", "data": {}},
        {"id": "uuid-adj", "schema_key": "adjustPrescription", "data": {}},
        {"id": "uuid-ref", "schema_key": "refill", "data": {}},
        {"id": "uuid-med", "schema_key": "medicationStatement", "data": {}},
        {"id": "uuid-stop", "schema_key": "stopMedication", "data": {}},
    ]
    mock_metadata.objects.filter.return_value.values.return_value = []
    view = _helper_instance()
    view.secrets["AlertFacilityCommands"] = "prescribe,adjust_prescription,refill,medication_statement,stop_medication"
    view.request = SimpleNamespace(query_params={"note_id": "note-uuid"}, headers={})
    result = view.get_note_commands()

    details_by_id = {c["command_uuid"]: c["details"] for c in json.loads(result[0].content)["commands"]}
    for cmd_id in ("uuid-rx", "uuid-adj", "uuid-ref", "uuid-med", "uuid-stop"):
        assert all(d["label"] != "Alert Facility" for d in details_by_id[cmd_id]), cmd_id


@patch("canvas_sdk.v1.data.command.CommandMetadata")
@patch("canvas_sdk.v1.data.command.Command")
def test_note_commands_no_alert_facility_when_flag_off(mock_command: MagicMock, mock_metadata: MagicMock) -> None:
    """Flag off: no Alert Facility detail is appended and metadata is not queried."""
    mock_command.objects.filter.return_value.exclude.return_value.values.return_value = [
        {"id": "uuid-rx", "schema_key": "prescribe", "data": {"sig": "1 tab daily"}},
    ]
    view = _helper_instance()
    view.request = SimpleNamespace(query_params={"note_id": "note-uuid"}, headers={})
    result = view.get_note_commands()

    details = json.loads(result[0].content)["commands"][0]["details"]
    assert all(d["label"] != "Alert Facility" for d in details)
    mock_metadata.objects.filter.assert_not_called()


@patch("canvas_sdk.v1.data.command.CommandMetadata")
@patch("canvas_sdk.v1.data.command.Command")
def test_note_commands_no_alert_facility_for_unrelated_schema_key(
    mock_command: MagicMock, mock_metadata: MagicMock
) -> None:
    """Flag on but a non-medication command: no Alert Facility detail."""
    mock_command.objects.filter.return_value.exclude.return_value.values.return_value = [
        {"id": "uuid-hpi", "schema_key": "hpi", "data": {"narrative": "Pain"}},
    ]
    mock_metadata.objects.filter.return_value.values.return_value = []
    view = _helper_instance()
    view.secrets["AlertFacilityCommands"] = "prescribe,adjust_prescription,refill,medication_statement,stop_medication"
    view.request = SimpleNamespace(query_params={"note_id": "note-uuid"}, headers={})
    result = view.get_note_commands()

    details = json.loads(result[0].content)["commands"][0]["details"]
    assert all(d["label"] != "Alert Facility" for d in details)


# ---- _inject_alert_facility_defaults: stamp per-type defaults on fresh cards ----


_ALL_ALERT_COMMANDS = {"prescribe", "adjust_prescription", "refill", "medication_statement", "stop_medication"}


def test_inject_alert_facility_defaults_empty_allowset_is_noop() -> None:
    from hyperscribe.scribe.api.session_view import _inject_alert_facility_defaults

    proposals = [{"command_type": "prescribe", "data": {}}]
    _inject_alert_facility_defaults(proposals, set())
    assert proposals[0]["data"] == {}


def test_inject_alert_facility_defaults_sets_per_type_default() -> None:
    from hyperscribe.scribe.api.session_view import _inject_alert_facility_defaults

    proposals = [
        {"command_type": "prescribe", "data": {}},
        {"command_type": "adjust_prescription", "data": {}},
        {"command_type": "refill", "data": {}},
        {"command_type": "medication_statement", "data": {}},
        {"command_type": "stop_medication", "data": {}},
    ]
    _inject_alert_facility_defaults(proposals, _ALL_ALERT_COMMANDS)
    assert proposals[0]["data"]["alert_facility"] is True
    assert proposals[1]["data"]["alert_facility"] is True
    assert proposals[2]["data"]["alert_facility"] is False
    assert proposals[3]["data"]["alert_facility"] is False
    assert proposals[4]["data"]["alert_facility"] is False


def test_inject_alert_facility_defaults_skips_command_not_in_allowset() -> None:
    from hyperscribe.scribe.api.session_view import _inject_alert_facility_defaults

    proposals = [
        {"command_type": "prescribe", "data": {}},
        {"command_type": "refill", "data": {}},
    ]
    _inject_alert_facility_defaults(proposals, {"prescribe"})
    assert proposals[0]["data"]["alert_facility"] is True  # in the allow-set
    assert "alert_facility" not in proposals[1]["data"]  # refill not allowed → untouched


def test_inject_alert_facility_defaults_preserves_explicit_value() -> None:
    from hyperscribe.scribe.api.session_view import _inject_alert_facility_defaults

    # setdefault semantics: an already-chosen value always wins over the type default.
    proposals = [
        {"command_type": "prescribe", "data": {"alert_facility": False}},
        {"command_type": "refill", "data": {"alert_facility": True}},
    ]
    _inject_alert_facility_defaults(proposals, _ALL_ALERT_COMMANDS)
    assert proposals[0]["data"]["alert_facility"] is False
    assert proposals[1]["data"]["alert_facility"] is True


def test_inject_alert_facility_defaults_ignores_unrelated_and_malformed() -> None:
    from hyperscribe.scribe.api.session_view import _inject_alert_facility_defaults

    proposals = [
        {"command_type": "diagnose", "data": {}},  # not an alert-facility type
        {"command_type": "prescribe", "data": None},  # malformed data
        {"command_type": "prescribe"},  # no data key
    ]
    _inject_alert_facility_defaults(proposals, _ALL_ALERT_COMMANDS)
    assert "alert_facility" not in proposals[0]["data"]
    assert proposals[1]["data"] is None
    assert "data" not in proposals[2]


# ---- _reconcile_committed_alert_facility: committed record is truth for locked cards ----


@patch("canvas_sdk.v1.data.command.CommandMetadata")
@patch("canvas_sdk.v1.data.command.Command")
def test_reconcile_committed_alert_facility_sets_strips_and_preserves(
    mock_command: MagicMock, mock_metadata: MagicMock
) -> None:
    from hyperscribe.scribe.api.session_view import _reconcile_committed_alert_facility

    commands = [
        {"command_type": "prescribe", "command_uuid": "u-yes", "data": {"alert_facility": False}},
        {"command_type": "refill", "command_uuid": "u-no", "data": {"alert_facility": True}},
        {"command_type": "medication_statement", "command_uuid": "u-strip", "data": {"alert_facility": True}},
        {"command_type": "prescribe", "command_uuid": "u-draft", "data": {"alert_facility": True}},
        {"command_type": "prescribe", "command_uuid": "u-add", "data": {}},
    ]
    # u-draft is NOT in the committed set (an in-progress draft).
    mock_command.objects.filter.return_value.exclude.return_value.values_list.return_value = [
        "u-yes",
        "u-no",
        "u-strip",
        "u-add",
    ]
    mock_metadata.objects.filter.return_value.values.return_value = [
        {"command__id": "u-yes", "value": "Yes"},
        {"command__id": "u-no", "value": "No"},
        {"command__id": "u-add", "value": "Yes"},
    ]
    _reconcile_committed_alert_facility(commands, "note-uuid", _ALL_ALERT_COMMANDS)

    assert commands[0]["data"]["alert_facility"] is True  # committed + "Yes" → True (committed wins over stale cache)
    assert commands[1]["data"]["alert_facility"] is False  # committed + "No" → False
    assert "alert_facility" not in commands[2]["data"]  # committed + no metadata → stripped (pre-feature)
    assert commands[3]["data"]["alert_facility"] is True  # uncommitted draft → untouched
    assert commands[4]["data"]["alert_facility"] is True  # committed + "Yes" → key added even though cache lacked it


@patch("canvas_sdk.v1.data.command.Command")
def test_reconcile_committed_alert_facility_empty_allowset_is_noop(mock_command: MagicMock) -> None:
    from hyperscribe.scribe.api.session_view import _reconcile_committed_alert_facility

    commands = [{"command_type": "prescribe", "command_uuid": "u1", "data": {"alert_facility": True}}]
    _reconcile_committed_alert_facility(commands, "note-uuid", set())
    assert commands[0]["data"]["alert_facility"] is True
    mock_command.objects.filter.assert_not_called()


@patch("canvas_sdk.v1.data.command.Command")
def test_reconcile_committed_alert_facility_skips_disallowed_type(mock_command: MagicMock) -> None:
    from hyperscribe.scribe.api.session_view import _reconcile_committed_alert_facility

    commands = [{"command_type": "prescribe", "command_uuid": "u1", "data": {"alert_facility": True}}]
    _reconcile_committed_alert_facility(commands, "note-uuid", {"refill"})  # prescribe not allowed
    assert commands[0]["data"]["alert_facility"] is True  # untouched; no query issued
    mock_command.objects.filter.assert_not_called()


@patch("canvas_sdk.v1.data.command.CommandMetadata")
@patch("canvas_sdk.v1.data.command.Command")
@patch("hyperscribe.scribe.api.session_view.ScribeSummary")
@patch("hyperscribe.scribe.api.session_view.Note")
def test_load_summary_strips_alert_facility_when_not_in_committed_record(
    mock_note: MagicMock, mock_summary: MagicMock, mock_command: MagicMock, mock_metadata: MagicMock
) -> None:
    """A locked/committed command whose cache carries a fabricated alert_facility but has no
    committed metadata row is served with the flag stripped."""
    from hyperscribe.scribe.api.session_view import _load_summary

    mock_note.objects.values_list.return_value.get.return_value = 7
    mock_summary.objects.filter.return_value.values.return_value.first.return_value = {
        "note_data": None,
        "commands": [{"command_type": "prescribe", "command_uuid": "u1", "data": {"alert_facility": True}}],
        "approved": True,
        "was_finalized": True,
        "recommendations": [],
        "unmatched_conditions": [],
        "diagnosis_suggestions": {},
        "selected_template_name": "",
        "mode": "ai",
    }
    mock_command.objects.filter.return_value.exclude.return_value.values_list.return_value = ["u1"]  # committed
    mock_metadata.objects.filter.return_value.values.return_value = []  # but no metadata row

    data = _load_summary("note-uuid", {"prescribe"})

    assert data is not None
    assert "alert_facility" not in data["commands"][0]["data"]


@patch("canvas_sdk.v1.data.command.CommandMetadata")
@patch("canvas_sdk.v1.data.command.Command")
@patch("hyperscribe.scribe.api.session_view.ScribeSummary")
@patch("hyperscribe.scribe.api.session_view.Note")
def test_load_summary_reconciles_recommendations_like_commands(
    mock_note: MagicMock, mock_summary: MagicMock, mock_command: MagicMock, mock_metadata: MagicMock
) -> None:
    """_inject stamps a per-type default onto recommendations as well as commands,
    so _load_summary must reconcile BOTH against the committed record — not just
    commands. A committed recommendation with a fabricated flag but no metadata row
    is stripped; one with a metadata row shows the true value; an unaccepted
    recommendation (no committed command) keeps its in-flight default untouched."""
    from hyperscribe.scribe.api.session_view import _load_summary

    mock_note.objects.values_list.return_value.get.return_value = 7
    mock_summary.objects.filter.return_value.values.return_value.first.return_value = {
        "note_data": None,
        "commands": [],
        "approved": True,
        "was_finalized": True,
        "recommendations": [
            {"command_type": "prescribe", "command_uuid": "r-strip", "data": {"alert_facility": True}},
            {"command_type": "medication_statement", "command_uuid": "r-yes", "data": {"alert_facility": False}},
            {"command_type": "prescribe", "command_uuid": "r-draft", "data": {"alert_facility": True}},
        ],
        "unmatched_conditions": [],
        "diagnosis_suggestions": {},
        "selected_template_name": "",
        "mode": "ai",
    }
    # r-strip and r-yes are committed; r-draft is an unaccepted recommendation (no committed command).
    mock_command.objects.filter.return_value.exclude.return_value.values_list.return_value = ["r-strip", "r-yes"]
    mock_metadata.objects.filter.return_value.values.return_value = [{"command__id": "r-yes", "value": "Yes"}]

    data = _load_summary("note-uuid", {"prescribe", "medication_statement"})

    assert data is not None
    recs = data["recommendations"]
    assert "alert_facility" not in recs[0]["data"]  # committed + no metadata → stripped (was fabricated)
    assert recs[1]["data"]["alert_facility"] is True  # committed + "Yes" → true committed value
    assert recs[2]["data"]["alert_facility"] is True  # unaccepted rec (uncommitted) → keeps in-flight default


# ---- Alert Facility per-command-type default (frontend source pins) ----
#
# Structural pins, not runtime behavioral pins — they do NOT execute the React
# code. They guard the per-command-type default (toggle AND view-mode display):
# medication statement + stop medication + refill default OFF; prescribe +
# adjust prescription default ON. A JS test harness (to assert runtime
# behavior) is out of scope.


def _static_source(filename: str) -> str:
    from pathlib import Path

    path = Path(__file__).resolve().parents[4] / "hyperscribe" / "scribe" / "static" / filename
    return path.read_text()


def test_order_row_alert_facility_toggle_default_and_explicit_display() -> None:
    """OrderRow: toggle seed uses the per-type default (prescribe/adjust ON, refill OFF)
    via the alertFacilityOn resolver; the view-mode display shows a value ONLY when one is
    explicitly stored (no fabricated default); handleSave never fabricates a value."""
    src = _static_source("order-row.js")
    # Per-type default map + resolver, used for the toggle seed / per-tab snapshot machinery.
    assert "const ALERT_FACILITY_DEFAULT_ON = { prescribe: true, adjust_prescription: true, refill: false };" in src
    assert "const alertFacilityOn = " in src, "order-row.js must define the alertFacilityOn resolver."
    assert "alertFacilityOn(command.command_type || 'prescribe', command.data.alert_facility)" in src, (
        "The toggle seed must resolve the per-type default via alertFacilityOn."
    )
    assert "alertFacility: !!ALERT_FACILITY_DEFAULT_ON[tabKey]" in src
    assert "restoreRxSnapshot(initRxState(tab.key))" in src
    assert "setAlertFacility(snap.alertFacility)" in src
    # Display must NOT fabricate a default — it gates on an explicit boolean and shows the raw value.
    # (The seed uses `alertFacilityOn(command.command_type || 'prescribe', ...)`; the old display
    # calls were `alertFacilityOn(command.command_type, ...)` — that comma form must be gone.)
    assert "alertFacilityOn(command.command_type," not in src, (
        "The view-mode display must not resolve a fabricated per-type default via alertFacilityOn — "
        "it should show a value only when one is explicitly stored."
    )
    assert "d.alert_facility === true || d.alert_facility === false" in src
    assert "command.data.alert_facility === true || command.data.alert_facility === false" in src
    # Per-command gating: toggle + display + save all gate on the allow-set membership.
    assert "alertFacilityCommands.has(activeTab)" in src, "OrderRow toggle must gate on the active tab's membership."
    assert "alertFacilityCommands.has(command.command_type)" in src, "OrderRow display must gate on command membership."
    # handleSave persists the flag only when enabled AND (new or touched).
    assert "alertFacilityTouched" in src, "order-row.js must track whether the toggle was touched."
    assert "if (alertFacilityCommands.has(activeTab) && (isNew || alertFacilityTouched)) {" in src, (
        "handleSave must only materialize alert_facility for an enabled command that is new or touched."
    )


def test_medication_row_alert_facility_off_default_and_explicit_display() -> None:
    """Medication statement: toggle seeds OFF; display shows a value only when explicitly stored;
    handleSave does not fabricate a value; no ON-default (`!== false`) remains."""
    src = _static_source("medication-row.js")
    assert "useState(command.data.alert_facility === true)" in src, (
        "medication-row.js must seed the toggle from `alert_facility === true` (default OFF)."
    )
    assert "alert_facility !== false" not in src, (
        "medication-row.js still contains a `!== false` Alert Facility default (defaults ON)."
    )
    # Display gates on an explicit boolean AND command membership; no fabricated default.
    assert "command.data.alert_facility === true || command.data.alert_facility === false" in src
    assert "alertFacilityCommands.has(command.command_type)" in src, "MedicationRow must gate on command membership."
    assert "alertFacilityTouched" in src, "medication-row.js must track whether the toggle was touched."
    assert (
        "if (alertFacilityCommands.has(command.command_type) && (!command.display || alertFacilityTouched)) {" in src
    ), "handleSave must only materialize alert_facility for an enabled command that is new or touched."


def test_stop_medication_alert_facility_no_seed_and_explicit_display() -> None:
    """Stop medication (controlled RemovalRow): toggle reads `=== true` (OFF default), the
    read-only line shows a value only when explicitly stored, and there is NO mount seed
    fabricating a value."""
    src = _static_source("soap-group.js")
    assert "data.alert_facility === true ? ' on'" in src, (
        "The stop_medication toggle must render ON only when `alert_facility === true` (default OFF)."
    )
    # The old mount seed that fabricated a value must be gone.
    assert "alert_facility: false" not in src, (
        "The stop_medication mount seed (writing `alert_facility: false`) must be removed so a "
        "value-less card is never fabricated."
    )
    # Read-only line gates on an explicit boolean.
    assert "data.alert_facility === true || data.alert_facility === false" in src


@patch("canvas_sdk.v1.data.command.Command")
def test_note_commands_includes_data_for_diagnose(mock_command: MagicMock) -> None:
    """KOALA-5759: every synced command must carry its raw ``data`` payload.

    A Diagnose committed on the Commands tab stores its code under
    ``data.diagnose.extra.coding[].code`` with no top-level ``icd10_code``. The
    Scribe tab reads ``c.data.icd10_code`` for every ``diagnose`` command at
    render time, so a synced card with no ``data`` key at all leaves ``c.data``
    undefined and the deref blanks the whole tab. Pin that ``/note-commands``
    returns the full ``data`` object.
    """
    committed_diagnose = {
        "diagnose": {
            "text": "Essential hypertension",
            "extra": {"coding": [{"code": "I10", "system": "ICD-10", "display": "Essential hypertension"}]},
            "annotations": ["I10"],
        },
        "today_assessment": "BP elevated",
    }
    mock_command.objects.filter.return_value.exclude.return_value.values.return_value = [
        {"id": "u-dx", "schema_key": "diagnose", "data": committed_diagnose},
    ]
    view = _helper_instance()
    view.request = SimpleNamespace(query_params={"note_id": "note-uuid"}, headers={})
    result = view.get_note_commands()

    command = json.loads(result[0].content)["commands"][0]
    assert command["command_type"] == "diagnose"
    assert command["data"] == committed_diagnose
    assert "icd10_code" not in command["data"]


@patch("canvas_sdk.v1.data.command.Command")
def test_note_commands_routes_every_schema_key_to_from_the_note(mock_command: MagicMock) -> None:
    """Mapped or unmapped — every command goes to the ADDITIONAL COMMANDS
    section. No more per-type routing into existing SOAP groups."""
    mock_command.objects.filter.return_value.exclude.return_value.values.return_value = [
        {"id": "u-plan", "schema_key": "plan", "data": {"narrative": "Follow up"}},
        {"id": "u-med", "schema_key": "medicationStatement", "data": {}},
        {"id": "u-unknown", "schema_key": "prescriptionChangeResponse", "data": {}},
    ]
    view = _helper_instance()
    view.request = SimpleNamespace(query_params={"note_id": "note-uuid"}, headers={})
    result = view.get_note_commands()

    sections = {c["command_uuid"]: c["section_key"] for c in json.loads(result[0].content)["commands"]}
    assert sections == {
        "u-plan": "from_the_note",
        "u-med": "from_the_note",
        "u-unknown": "from_the_note",
    }


@patch("canvas_sdk.v1.data.command.Command")
def test_note_commands_empty_when_no_commands(mock_command: MagicMock) -> None:
    """No Command rows for the note → empty list."""
    mock_command.objects.filter.return_value.exclude.return_value.values.return_value = []
    view = _helper_instance()
    view.request = SimpleNamespace(query_params={"note_id": "note-uuid"}, headers={})
    result = view.get_note_commands()

    assert result[0].status_code == HTTPStatus.OK
    assert json.loads(result[0].content) == {"commands": []}


def test_note_commands_requires_note_id() -> None:
    """Missing note_id query param short-circuits with 400 before the auth check."""
    view = _helper_instance()
    view.request = SimpleNamespace(query_params={}, headers={})
    result = view.get_note_commands()

    assert result[0].status_code == HTTPStatus.BAD_REQUEST
    assert "note_id" in json.loads(result[0].content)["error"]


@patch("canvas_sdk.v1.data.command.Command")
def test_note_commands_label_uses_acronym_overrides(mock_command: MagicMock) -> None:
    """Schema keys for known acronyms get a canonical label ('hpi' → 'HPI'),
    not the title-cased humanization that would render as 'Hpi'."""
    mock_command.objects.filter.return_value.exclude.return_value.values.return_value = [
        {"id": "u-hpi", "schema_key": "hpi", "data": {}},
        {"id": "u-rfv", "schema_key": "reasonForVisit", "data": {}},
        {"id": "u-med", "schema_key": "medicationStatement", "data": {}},
        {"id": "u-fh", "schema_key": "familyHistory", "data": {}},
        {"id": "u-pcr", "schema_key": "prescriptionChangeResponse", "data": {}},
    ]
    view = _helper_instance()
    view.request = SimpleNamespace(query_params={"note_id": "note-uuid"}, headers={})
    result = view.get_note_commands()

    labels = {c["command_uuid"]: c["label"] for c in json.loads(result[0].content)["commands"]}
    assert labels == {
        "u-hpi": "HPI",
        "u-rfv": "Reason for Visit",
        "u-med": "Medication Statement",
        "u-fh": "Family History",
        "u-pcr": "Prescription Change Response",
    }


@patch("canvas_sdk.v1.data.command.Command")
def test_note_commands_details_flatten_data(mock_command: MagicMock) -> None:
    """Every meaningful value in Command.data shows up as a {label, value}
    detail row. Coded canvas-core dicts use their `text` field; booleans and
    empty strings collapse out; nested coding[0].display falls through; lists
    of items get joined."""
    mock_command.objects.filter.return_value.exclude.return_value.values.return_value = [
        {
            "id": "u-med",
            "schema_key": "medicationStatement",
            "data": {
                "medication": {
                    "value": "9999",
                    "text": "Aspirin 81 MG Tablet",
                    "extra": {"coding": [{"display": "Aspirin 81 MG Tablet", "system": "fdb"}]},
                },
                "sig": "Take 1 daily",
                "alert_facility": False,
            },
        },
        {
            "id": "u-resolve",
            "schema_key": "resolveCondition",
            "data": {
                "condition": {"value": 2, "text": "Streptococcal pharyngitis"},
                "rationale": "",
                "show_in_condition_list": False,
            },
        },
        {
            "id": "u-allergy",
            "schema_key": "allergy",
            "data": {"allergy": {"extra": {"coding": [{"display": "Peanut", "system": "snomed"}]}}},
        },
        {"id": "u-empty", "schema_key": "vitals", "data": {}},
    ]
    view = _helper_instance()
    view.request = SimpleNamespace(query_params={"note_id": "note-uuid"}, headers={})
    result = view.get_note_commands()

    by_uuid = {c["command_uuid"]: c for c in json.loads(result[0].content)["commands"]}
    assert by_uuid["u-med"]["details"] == [
        {"label": "Medication", "value": "Aspirin 81 MG Tablet"},
        {"label": "Sig", "value": "Take 1 daily"},
    ]
    assert by_uuid["u-resolve"]["details"] == [
        {"label": "Condition", "value": "Streptococcal pharyngitis"},
    ]
    assert by_uuid["u-allergy"]["details"] == [
        {"label": "Allergy", "value": "Peanut"},
    ]
    assert by_uuid["u-empty"]["details"] == []


@patch("canvas_sdk.v1.data.command.Command")
def test_note_commands_excludes_entered_in_error_rows(mock_command: MagicMock) -> None:
    """Amendment VOID_RECREATE leaves the original Command row in
    ``state=entered_in_error``. /note-commands must not surface it — otherwise
    the EIE'd row appears in ADDITIONAL COMMANDS alongside the replacement
    Originate."""
    view = _helper_instance()
    view.request = SimpleNamespace(query_params={"note_id": "note-uuid"}, headers={})
    view.get_note_commands()

    mock_command.objects.filter.assert_called_once_with(note__id="note-uuid")
    mock_command.objects.filter.return_value.exclude.assert_called_once_with(state="entered_in_error")


def test_get_note_commands_uses_authorize_read_not_edit() -> None:
    """KOALA-5689 structural pin: ``/note-commands`` MUST gate on
    ``_authorize_read`` (no editable_note check), NOT ``_authorize_edit``.

    Why this matters as a structural pin: a behavioral test alone won't catch
    a refactor that "re-unifies" the two helpers or that drops the
    KOALA-5689 marker comment. The bug fix is small (one call-site swap +
    one new helper) so it's especially easy to "clean up" later — and silently
    reintroduce the post-sign 403 storm that this fix addressed.

    Three pins, all required:
      1. The ``KOALA_5689_NOTE_COMMANDS_READ_AUTH`` marker comment exists in
         ``session_view.py`` (intent breadcrumb).
      2. The ``get_note_commands`` method body contains a call to
         ``_authorize_read(note_uuid, self.request)``.
      3. The ``get_note_commands`` method body does NOT call ``_authorize_edit``.

    Behavioral caveat: structural pin only — it does NOT exercise the
    Django ORM or the auth helper itself. The unit tests in
    ``test_session_view_auth.py`` cover the helper, and the DB integration
    test below covers the post-sign behavior end-to-end.
    """
    from pathlib import Path

    session_view_py = Path(__file__).resolve().parents[4] / "hyperscribe" / "scribe" / "api" / "session_view.py"
    src = session_view_py.read_text()

    # (1) Marker comment.
    assert "KOALA_5689_NOTE_COMMANDS_READ_AUTH" in src, (
        "session_view.py is missing the KOALA_5689_NOTE_COMMANDS_READ_AUTH "
        "marker. Without it, the rationale for /note-commands using "
        "_authorize_read instead of _authorize_edit becomes invisible to "
        "future maintainers, who are likely to 're-unify' the helpers and "
        "silently regress the post-sign ADDITIONAL COMMANDS sync (KOALA-5689)."
    )

    # (2) + (3) — slice to the `get_note_commands` method body and assert
    # both calls inside that slice.
    method_idx = src.find("def get_note_commands(self)")
    assert method_idx != -1, (
        "Could not locate `def get_note_commands(self)` in session_view.py. If the method was renamed, update this pin."
    )
    # Slice to a generous bound after the method declaration so we don't
    # accidentally pick up calls from sibling endpoints.
    next_method_idx = src.find("\n    @api.", method_idx + 1)
    method_body = src[method_idx : next_method_idx if next_method_idx != -1 else len(src)]

    assert "_authorize_read(note_uuid, self.request)" in method_body, (
        "/note-commands must call `_authorize_read(note_uuid, self.request)` "
        "(NOT `_authorize_edit`). Read-only display sync needs to keep working "
        "after the note is signed so the Scribe tab can reflect ad-hoc "
        "commands added on the Commands tab without forcing an amend "
        "(KOALA-5689)."
    )
    # Match the actual call (`_authorize_edit(`), not bare mentions in
    # comments/docstrings — the KOALA_5689 marker comment legitimately
    # references `_authorize_edit` by name to explain the divergence.
    assert "_authorize_edit(" not in method_body, (
        "/note-commands must NOT call `_authorize_edit(...)`. The "
        "editable_note() gate inside _authorize_edit returns False post-sign "
        "→ 403 → client silent no-op → stale ADDITIONAL COMMANDS until the "
        "user clicks Amend. Use _authorize_read instead (KOALA-5689)."
    )


@pytest.mark.no_authorize_bypass
@pytest.mark.django_db
def test_get_note_commands_returns_commands_after_sign() -> None:
    """KOALA-5689 integration test (real DB + factories).

    The bug: post-sign, /note-commands returned 403 because
    ``_authorize_edit`` rejected non-editable notes. The Scribe tab's
    ADDITIONAL COMMANDS section therefore went stale until the user clicked
    Amend (which re-unlocks the note).

    The fix: /note-commands now gates on ``_authorize_read``, which drops
    the editable_note() check. This test sets the note's state to SIGNED
    and confirms the endpoint returns the command list (200), not a 403.

    Why integration-test this when unit tests cover the helper:
      - The unit tests mock ``Note``/``Helper.editable_note``, so a refactor
        that breaks the integration of the helper into the route (e.g. the
        call-site swap getting reverted) wouldn't be caught.
      - The real ORM path exercises the FK traversal (``note__id``,
        ``provider__id``) — the plugin SDK ID convention is subtle enough
        that mocking-only tests have missed regressions here before.

    Uses ``@pytest.mark.no_authorize_bypass`` so the autouse fixture doesn't
    short-circuit the helper we're trying to validate.
    """
    from canvas_sdk.test_utils import factories
    from canvas_sdk.v1.data.command import Command
    from canvas_sdk.v1.data.note import NoteStateChangeEvent, NoteStates

    patient = factories.PatientFactory.create()
    staff = factories.StaffFactory.create()
    note = factories.NoteFactory.create(patient=patient, provider=staff)

    # Drive the note to SIGNED — this is exactly the state that previously
    # caused /note-commands to return 403 (Helper.editable_note(dbid) → False).
    NoteStateChangeEvent.objects.create(note=note, state=NoteStates.SIGNED)

    # Add a Command on the signed note. The "added via Commands tab post-sign"
    # scenario in the bug report is structurally identical: a Command row
    # exists for a non-editable note.
    Command.objects.create(
        patient=patient,
        note=note,
        state="active",
        schema_key="hpi",
        data={"narrative": "Test command added post-sign"},
        origination_source="",
        anchor_object_type="",
        anchor_object_dbid=0,
    )

    # Build the view with the matching staff header so the provider check
    # in _authorize_read passes.
    view = _helper_instance(staff_id=str(staff.id))
    view.request = SimpleNamespace(
        query_params={"note_id": str(note.id)},
        headers={"canvas-logged-in-user-id": str(staff.id)},
    )

    result = view.get_note_commands()

    assert result[0].status_code == HTTPStatus.OK, (
        f"Expected 200 after switching to _authorize_read; got "
        f"{result[0].status_code}. If this is 403, the call-site at "
        f"/note-commands has likely been reverted to _authorize_edit "
        f"(KOALA-5689). Body: {result[0].content!r}"
    )
    payload = json.loads(result[0].content)
    assert len(payload["commands"]) == 1
    assert payload["commands"][0]["command_type"] == "hpi"
    assert payload["commands"][0]["section_key"] == "from_the_note"
    assert payload["commands"][0]["already_documented"] is True


# --- sign-note ---


@patch("hyperscribe.scribe.api.session_view.NoteEffect")
@patch("hyperscribe.scribe.api.session_view.audit_event")
def test_sign_note_success(mock_audit: MagicMock, mock_note_cls: MagicMock) -> None:
    mock_note = MagicMock()
    mock_note.lock.return_value = "lock_effect"
    mock_note.sign.return_value = "sign_effect"
    mock_note_cls.return_value = mock_note

    view = _helper_instance()
    note_uuid = "5899e7bf-5ecb-4399-aceb-0e233bd4a8f0"
    view.request = SimpleNamespace(body=json.dumps({"note_uuid": note_uuid}))
    result = view.post_sign_note()

    assert result[0].status_code == HTTPStatus.OK
    assert json.loads(result[0].content)["ok"] is True
    assert result[1] == "lock_effect"
    assert result[2] == "sign_effect"
    assert len(result) == 3
    mock_note_cls.assert_called_once_with(instance_id=note_uuid)
    mock_note.lock.assert_called_once()
    mock_note.sign.assert_called_once()
    mock_audit.assert_called_once_with(note_uuid, "SIGN_NOTE", {})


def test_sign_note_missing_note_uuid() -> None:
    view = _helper_instance()
    view.request = SimpleNamespace(body=json.dumps({}))
    result = view.post_sign_note()

    assert result[0].status_code == HTTPStatus.BAD_REQUEST
    assert "note_uuid" in json.loads(result[0].content)["error"]


def test_sign_note_invalid_json() -> None:
    view = _helper_instance()
    view.request = SimpleNamespace(body="not-json")
    result = view.post_sign_note()

    assert result[0].status_code == HTTPStatus.BAD_REQUEST
    assert "Invalid JSON" in json.loads(result[0].content)["error"]


# --- annotate_duplicates delegation ---


@patch("hyperscribe.scribe.api.session_view.annotate_duplicates")
def test_extract_commands_with_note_uuid_triggers_annotation(mock_annotate: MagicMock) -> None:
    view = _helper_instance()
    view.request = SimpleNamespace(
        body=json.dumps(
            {
                "note": {
                    "title": "Note",
                    "sections": [{"key": "chief_complaint", "title": "CC", "text": "Pain."}],
                },
                "note_uuid": "note-uuid-123",
            }
        )
    )
    view.post_extract_commands()
    mock_annotate.assert_called_once()
    assert mock_annotate.call_args.args[1] == "note-uuid-123"


@patch("hyperscribe.scribe.api.session_view.annotate_duplicates")
def test_extract_commands_without_note_uuid_calls_annotate_with_empty(mock_annotate: MagicMock) -> None:
    view = _helper_instance()
    view.request = SimpleNamespace(
        body=json.dumps(
            {
                "note": {
                    "title": "Note",
                    "sections": [{"key": "chief_complaint", "title": "CC", "text": "Pain."}],
                },
            }
        )
    )
    view.post_extract_commands()
    mock_annotate.assert_called_once()
    assert mock_annotate.call_args.args[1] == ""


# --- prefill_assess_backgrounds delegation (carry-forward in UI proposal paths) ---


@patch("hyperscribe.scribe.api.session_view.annotate_duplicates")
@patch("hyperscribe.scribe.api.session_view.prefill_assess_backgrounds_for_proposals")
def test_extract_commands_calls_prefill_assess_backgrounds(mock_prefill: MagicMock, _mock_annotate: MagicMock) -> None:
    """The ``/extract-commands`` endpoint must invoke
    ``prefill_assess_backgrounds_for_proposals`` so the UI sees prior signed-note
    backgrounds pre-filled on the assess proposal BEFORE the provider opens the
    edit view. This is the primary site that fixes KOALA-5598 — without it, the
    textarea is empty at proposal time and any edit the provider makes wins over
    the carry-forward applied later at Approve time.

    ``annotate_duplicates`` is patched only to prevent its real DB query from
    firing in the unit test environment (it doesn't need to participate in the
    assertion).
    """
    view = _helper_instance()
    view.request = SimpleNamespace(
        body=json.dumps(
            {
                "note": {
                    "title": "Note",
                    "sections": [{"key": "chief_complaint", "title": "CC", "text": "Pain."}],
                },
                "note_uuid": "5899e7bf-5ecb-4399-aceb-0e233bd4a8f0",
            }
        )
    )
    view.post_extract_commands()
    mock_prefill.assert_called_once()
    assert mock_prefill.call_args.args[1] == "5899e7bf-5ecb-4399-aceb-0e233bd4a8f0"


@patch("hyperscribe.scribe.contacts.resolve_zip_codes", return_value=[])
@patch("hyperscribe.scribe.api.session_view.annotate_duplicates")
@patch("hyperscribe.scribe.api.session_view.prefill_assess_backgrounds_for_proposals")
@patch("hyperscribe.scribe.api.session_view.recommend_commands")
def test_recommend_commands_calls_prefill_assess_backgrounds(
    mock_recommend: MagicMock,
    mock_prefill: MagicMock,
    _mock_annotate: MagicMock,
    _mock_zip: MagicMock,
) -> None:
    """The ``/recommend-commands`` endpoint must invoke
    ``prefill_assess_backgrounds_for_proposals`` on recommended proposals so
    background carry-forward applies symmetrically to AI-recommended assess
    commands, not just extracted ones.
    """
    mock_recommend.return_value = [
        CommandProposal(
            command_type="assess",
            display="Hypertension",
            data={"condition_id": "cond-1", "narrative": ""},
            section_key="_recommended",
        ),
    ]

    view = _helper_instance()
    view.secrets["AnthropicAPIKey"] = "test-key"
    view.request = SimpleNamespace(
        body=json.dumps(
            {
                "note": {"title": "Note", "sections": []},
                "note_uuid": "5899e7bf-5ecb-4399-aceb-0e233bd4a8f1",
            }
        )
    )
    view.post_recommend_commands()
    mock_prefill.assert_called_once()
    assert mock_prefill.call_args.args[1] == "5899e7bf-5ecb-4399-aceb-0e233bd4a8f1"


# --- KOALA-5635: structural pins on diagnose-row.js (Background textarea) ---


def _read_diagnose_row_js() -> str:
    """Read the diagnose-row.js source for structural-pin tests.

    These tests don't execute JS — they pin invariants by regex against the
    source. The same pattern is used for summary.js elsewhere in this file
    (see ``test_summary_js_cache_flip_to_approved_true_is_unconditional_on_success``).
    """
    from pathlib import Path

    js = Path(__file__).resolve().parents[4] / "hyperscribe" / "scribe" / "static" / "diagnose-row.js"
    return js.read_text()


def test_diagnose_row_always_renders_background_section() -> None:
    """KOALA-5635 (ROUND 3): the Background textarea / read-only block in
    DiagnoseRow must render UNCONDITIONALLY, independent of
    ``data.condition_id``. Round-2's ``hasConditionId`` gate was rejected
    in Kevin's UAT — the field must be available on ALL condition cards in
    ALL situations (new diagnosis, matched assess, AI rec, user-initiated,
    prior-background-empty-or-not, AND after an ICD change). The
    ``DiagnoseCommand`` in the canvas-plugins SDK accepts a ``background``
    field, so there is no silent-drop risk on unmatched ICDs.

    Pin assertions:
      1. Marker ``KOALA_5635_BACKGROUND_ALWAYS_RENDER`` is present.
      2. Marker ``KOALA_5635_BACKGROUND_TEXTAREA`` is still present (local
         state pattern survives — only the render gate is dropped).
      3. The ``hasConditionId`` constant must NOT exist in the file
         (round-2 artifact; would re-introduce the gate if it survived).
    """
    src = _read_diagnose_row_js()

    assert "KOALA_5635_BACKGROUND_ALWAYS_RENDER" in src, (
        "diagnose-row.js is missing the KOALA_5635_BACKGROUND_ALWAYS_RENDER "
        "marker. Kevin's UAT on PR #288 explicitly required the Background "
        "field to render on every diagnose-row card regardless of whether "
        "an active condition was matched. Drop the ``hasConditionId`` gate "
        "and add this marker to flag the new behavior."
    )
    assert "KOALA_5635_BACKGROUND_TEXTAREA" in src, (
        "diagnose-row.js must still contain the KOALA_5635_BACKGROUND_TEXTAREA "
        "marker — the local-state / prop-sync pattern that mirrors "
        "AssessNarrative is unrelated to the render gate that was dropped."
    )
    assert "hasConditionId" not in src, (
        "diagnose-row.js must not reference ``hasConditionId``. The "
        "round-2 gate is dropped per Kevin's UAT — keeping the constant "
        "would invite a future refactor to re-wire it as a render gate."
    )


def test_diagnose_row_renders_background_even_without_condition_id() -> None:
    """KOALA-5635 (ROUND 3, inverted): the Background textarea rendering
    must NOT be wrapped in a ``hasConditionId && ...`` conditional in
    either the read-only or the edit-mode branch. Round-2 required at
    least two such guards; round-3 inverts: zero occurrences.

    Pin: zero occurrences of ``hasConditionId &&`` rendering guards.
    """
    src = _read_diagnose_row_js()
    occurrences = len(re.findall(r"hasConditionId\s*&&", src))
    assert occurrences == 0, (
        "diagnose-row.js must NOT gate Background rendering on "
        "``hasConditionId``. "
        f"Found {occurrences} occurrences of ``hasConditionId &&``; expected "
        "zero per Kevin's UAT — the field must render on every card."
    )


def test_diagnose_row_handle_select_clears_background_and_condition_id() -> None:
    """KOALA-5635 (Q2, ROUND 2): ``handleSelect`` must EXPLICITLY clear
    both ``condition_id`` and ``background`` when the provider changes
    the ICD code on a diagnose row. The earlier "spread preserves" shape
    caused clinical-data-integrity cross-attachment:

        - backend stamps condition_id=<diabetes> + diabetes background;
        - user changes ICD to I10 (hypertension, also an active condition);
        - handleInsert re-resolves to hypertension's condition_id but the
          OLD diabetes background was copied via ``...data,``;
        - diabetes context text gets written against the hypertension
          Assessment row in the chart.

    This pin REJECTS that shape: it requires the explicit clear lines AND
    the KOALA_5635_CLEAR_ON_ICD_CHANGE marker inside the handleSelect body.

    Pin assertions inside ``handleSelect``:
      1. Marker ``KOALA_5635_CLEAR_ON_ICD_CHANGE`` is present.
      2. ``condition_id:`` is assigned to an empty string (or null/undefined).
      3. ``background:`` is assigned to an empty string (or null/undefined).
    """
    src = _read_diagnose_row_js()
    handle_select_marker = "const handleSelect = (result) => {"
    start = src.find(handle_select_marker)
    assert start != -1, "Could not find ``handleSelect`` definition in diagnose-row.js. If renamed, update this test."
    # Walk to the matching closing brace of the arrow function body.
    open_brace = src.find("{", start)
    depth = 0
    end = -1
    for i in range(open_brace, len(src)):
        if src[i] == "{":
            depth += 1
        elif src[i] == "}":
            depth -= 1
            if depth == 0:
                end = i
                break
    assert end != -1, "handleSelect body braces unbalanced"
    body = src[open_brace:end]
    assert "KOALA_5635_CLEAR_ON_ICD_CHANGE" in body, (
        "``handleSelect`` must contain the KOALA_5635_CLEAR_ON_ICD_CHANGE "
        "marker. Round-1 ``...data,`` spread-preserve was rejected by "
        "Council on clinical-data-integrity grounds: carrying condition_id "
        "across an ICD change causes cross-attachment of background text "
        "to the wrong condition in the chart."
    )
    # ``condition_id`` is explicitly cleared. Accept '', null, or undefined.
    clear_condition_id = re.compile(
        r"condition_id\s*:\s*(?:''|\"\"|``|null|undefined)",
    )
    assert clear_condition_id.search(body), (
        "``handleSelect`` must EXPLICITLY clear ``condition_id`` (e.g. "
        "``condition_id: ''``). Round-1 relied on spread + no override, "
        "which leaves the OLD condition_id intact — cross-attachment risk."
    )
    # ``background`` is explicitly cleared. Accept '', null, or undefined.
    clear_background = re.compile(
        r"background\s*:\s*(?:''|\"\"|``|null|undefined)",
    )
    assert clear_background.search(body), (
        "``handleSelect`` must EXPLICITLY clear ``background`` (e.g. "
        "``background: ''``). The user loses any typed background on an "
        "ICD change — this is the user's explicit call per the round-2 "
        "spec correction; silent drop is worse than overwriting with the "
        "wrong condition's text."
    )


def test_diagnose_row_handle_clear_code_preserves_code_to_protect_charge_links() -> None:
    """``handleClearCode`` (the "Click to change diagnosis" gesture) must NOT
    clear ``icd10_code`` / ``accepted``. Clearing them drops the diagnosis out
    of ``chargeMatrixDiagnoses`` mid-edit, and the pointer-prune effect in
    summary.js then permanently strips this diagnosis's links from every
    charge before the replacement is picked (silent CMS-1500 box 24E loss).
    Instead it just enters edit mode; ``handleSelect`` overwrites the code
    atomically and still clears ``condition_id`` / ``background`` (the
    KOALA_5635 cross-attachment guard — pinned by the handleSelect test above),
    so the diagnosis never leaves the matrix and charge links survive.

    Pin assertions inside ``handleClearCode``:
      1. It enters edit mode (``setEditingCode(true)``).
      2. It does NOT assign ``icd10_code`` to null/'' (no clear).
      3. It does NOT assign ``accepted: false`` (no de-accept).
    """
    src = _read_diagnose_row_js()
    handle_clear_marker = "const handleClearCode = () => {"
    start = src.find(handle_clear_marker)
    assert start != -1, (
        "Could not find ``handleClearCode`` definition in diagnose-row.js. If renamed, update this test."
    )
    open_brace = src.find("{", start)
    depth = 0
    end = -1
    for i in range(open_brace, len(src)):
        if src[i] == "{":
            depth += 1
        elif src[i] == "}":
            depth -= 1
            if depth == 0:
                end = i
                break
    assert end != -1, "handleClearCode body braces unbalanced"
    body = src[open_brace:end]
    assert "setEditingCode(true)" in body, (
        "``handleClearCode`` must enter edit mode via ``setEditingCode(true)`` "
        "so the diagnosis-search input appears for the in-place ICD change."
    )
    clears_code = re.compile(r"icd10_code\s*:\s*(?:''|\"\"|``|null|undefined)")
    assert not clears_code.search(body), (
        "``handleClearCode`` must NOT clear ``icd10_code`` — doing so drops the "
        "diagnosis out of chargeMatrixDiagnoses mid-edit and the pointer-prune "
        "effect in summary.js silently wipes every charge link to it. Let "
        "``handleSelect`` overwrite the code atomically instead."
    )
    de_accepts = re.compile(r"accepted\s*:\s*false")
    assert not de_accepts.search(body), (
        "``handleClearCode`` must NOT set ``accepted: false`` — that also drops "
        "the diagnosis from the matrix before the replacement is chosen."
    )


def test_diagnose_row_background_help_text_is_concise() -> None:
    """Condition-card UI polish (supersedes KOALA-5635 round-3 wording):
    the Background field shows a single concise help line
    ``Carries forward to future notes`` under the textarea in EDIT mode.
    The earlier verbose hint (``Optional. You write this. Carries forward
    to every note.``) was dropped per Kevin's UI polish, and no help text
    is shown in the collapsed read view (it stays clean).

    Pins:
      1. The concise help string is present.
      2. The old verbose hint string is gone.
    """
    src = _read_diagnose_row_js()
    assert "Carries forward to future notes" in src, (
        "diagnose-row.js must contain the concise Background help line "
        "'Carries forward to future notes', shown under the Background box "
        "in edit mode."
    )
    assert "Optional. You write this. Carries forward to every note." not in src, (
        "The old verbose Background hint was removed in the condition-card UI "
        "polish; the concise 'Carries forward to future notes' line replaces "
        "it, and the collapsed read view shows no help text."
    )


def test_diagnose_row_background_counter_is_edit_only() -> None:
    """Condition-card UI polish (supersedes KOALA-5635 round-3 wording):
    the Background character counter renders ONLY in edit mode, with the
    numerator wrapped in ``.cc-num`` (bold-red over limit, gray denominator).
    The collapsed read view shows NO counter — an over-limit background is
    surfaced as a ``Background too long`` warning pill in the actions column
    (soap-group.js) instead.

    Pins:
      1. Edit-mode counter exists as ``<span class="cc-num">${background.length}
         </span> / 2048``.
      2. The collapsed read view does NOT render a Background counter anchored
         on ``(data.background || '').length`` (the old always-visible shape).
    """
    src = _read_diagnose_row_js()
    # Edit-mode counter: numerator in .cc-num, denominator " / 2048".
    edit_counter_pattern = re.compile(r'cc-num">\$\{background\.length\}</span>\s*/\s*2048')
    assert edit_counter_pattern.search(src), (
        "diagnose-row.js must render the edit-mode Background counter as "
        '``<span class="cc-num">${background.length}</span> / 2048`` so the '
        "numerator can be highlighted near/over the limit while the "
        "denominator stays neutral."
    )
    # The collapsed read view must NOT render a Background char counter
    # anchored on ``data.background.length`` — the counter is edit-only now
    # and the over-limit signal lives in the actions column (warning pill).
    read_counter_pattern = re.compile(r"char-counter\$\{\(data\.background \|\| ''\)\.length\s*>")
    assert not read_counter_pattern.search(src), (
        "The collapsed read view must NOT render a Background char counter. "
        "Per the condition-card UI polish the counter shows only in edit mode; "
        "an over-limit background is surfaced as a 'Background too long' "
        "warning pill in soap-group.js."
    )


def test_diagnose_row_handle_save_persists_background_unconditionally() -> None:
    """KOALA-5635 (ROUND 3): ``handleSaveAssessment`` must persist
    ``background`` on EVERY save, not only when ``condition_id`` is
    stamped. Round-2 gated the assignment on ``hasConditionId``; with the
    render gate dropped, the save gate must also go — otherwise the user
    types into a visible field whose contents are silently dropped on
    save (the very UX trap Kevin's UAT was pushing back on).

    Pin: inside ``handleSaveAssessment``, the body must NOT contain
    ``if (hasConditionId)`` and must assign ``background`` directly in
    the new-data object spread.
    """
    src = _read_diagnose_row_js()
    handle_save_marker = "const handleSaveAssessment = () => {"
    start = src.find(handle_save_marker)
    assert start != -1, (
        "Could not find ``handleSaveAssessment`` definition in diagnose-row.js. If renamed, update this test."
    )
    open_brace = src.find("{", start)
    depth = 0
    end = -1
    for i in range(open_brace, len(src)):
        if src[i] == "{":
            depth += 1
        elif src[i] == "}":
            depth -= 1
            if depth == 0:
                end = i
                break
    assert end != -1, "handleSaveAssessment body braces unbalanced"
    body = src[open_brace:end]
    assert "hasConditionId" not in body, (
        "``handleSaveAssessment`` must not reference ``hasConditionId``. "
        "Round-2 gated the background save on the condition_id; round-3 "
        "drops this gate so background persists for every diagnose-row "
        "save (including unmatched ICDs — DiagnoseCommand accepts the "
        "background field on the SDK side)."
    )
    save_pattern = re.compile(r"background\s*:\s*background\b")
    assert save_pattern.search(body), (
        "``handleSaveAssessment`` must assign ``background: background`` "
        "(or equivalent shape) directly in the new-data object. Without "
        "this, the user's typed background is silently dropped on save."
    )


# --- /search-medications ---


@patch("hyperscribe.scribe.api.session_view.CanvasScience.medication_details")
def test_search_medications_success(mock_details: MagicMock) -> None:
    from hyperscribe.structures.medication_detail import MedicationDetail

    mock_details.return_value = [
        MedicationDetail(fdb_code="12345", description="Lisinopril 10mg Tablet", quantities=[]),
        MedicationDetail(fdb_code="67890", description="Lisinopril 20mg Tablet", quantities=[]),
    ]
    view = _helper_instance()
    view.request = SimpleNamespace(query_params={"query": "Lisinopril"})
    result = view.get_search_medications()

    assert result[0].status_code == HTTPStatus.OK
    data = json.loads(result[0].content)
    assert len(data["results"]) == 2
    assert data["results"][0]["fdb_code"] == "12345"
    assert data["results"][0]["description"] == "Lisinopril 10mg Tablet"
    assert data["results"][0]["quantities"] == []
    mock_details.assert_called_once_with(["Lisinopril"])


@patch("hyperscribe.scribe.api.session_view.CanvasScience.medication_details")
def test_search_medications_no_results(mock_details: MagicMock) -> None:
    mock_details.return_value = []
    view = _helper_instance()
    view.request = SimpleNamespace(query_params={"query": "xyznonexistent"})
    result = view.get_search_medications()

    assert result[0].status_code == HTTPStatus.OK
    data = json.loads(result[0].content)
    assert data["results"] == []


def test_search_medications_empty_query() -> None:
    view = _helper_instance()
    view.request = SimpleNamespace(query_params={"query": ""})
    result = view.get_search_medications()

    assert result[0].status_code == HTTPStatus.OK
    data = json.loads(result[0].content)
    assert data["results"] == []


def test_search_medications_missing_query() -> None:
    view = _helper_instance()
    view.request = SimpleNamespace(query_params={})
    result = view.get_search_medications()

    assert result[0].status_code == HTTPStatus.OK
    data = json.loads(result[0].content)
    assert data["results"] == []


# --- /search-allergies ---


@patch("hyperscribe.scribe.api.session_view.CanvasScience.search_allergy")
def test_search_allergies_success(mock_search: MagicMock) -> None:
    from hyperscribe.structures.allergy_detail import AllergyDetail

    mock_search.return_value = [
        AllergyDetail(
            concept_id_value=100,
            concept_id_description="Penicillin",
            concept_type="Allergen Group",
            concept_id_type=1,
        ),
        AllergyDetail(
            concept_id_value=200,
            concept_id_description="Amoxicillin",
            concept_type="Medication",
            concept_id_type=2,
        ),
    ]
    view = _helper_instance()
    view.request = SimpleNamespace(query_params={"query": "penicillin"})
    result = view.get_search_allergies()

    assert result[0].status_code == HTTPStatus.OK
    data = json.loads(result[0].content)
    assert len(data["results"]) == 2
    assert data["results"][0]["concept_id"] == 100
    assert data["results"][0]["description"] == "Penicillin"
    assert data["results"][0]["concept_id_type"] == 1
    assert data["results"][1]["concept_id"] == 200
    mock_search.assert_called_once()


@patch("hyperscribe.scribe.api.session_view.CanvasScience.search_allergy")
def test_search_allergies_no_results(mock_search: MagicMock) -> None:
    mock_search.return_value = []
    view = _helper_instance()
    view.request = SimpleNamespace(query_params={"query": "xyznonexistent"})
    result = view.get_search_allergies()

    assert result[0].status_code == HTTPStatus.OK
    data = json.loads(result[0].content)
    assert data["results"] == []


def test_search_allergies_empty_query() -> None:
    view = _helper_instance()
    view.request = SimpleNamespace(query_params={"query": ""})
    result = view.get_search_allergies()

    assert result[0].status_code == HTTPStatus.OK
    data = json.loads(result[0].content)
    assert data["results"] == []


def test_search_allergies_missing_query() -> None:
    view = _helper_instance()
    view.request = SimpleNamespace(query_params={})
    result = view.get_search_allergies()

    assert result[0].status_code == HTTPStatus.OK
    data = json.loads(result[0].content)
    assert data["results"] == []


# --- /assignees ---


@patch("hyperscribe.scribe.api.session_view.Team")
@patch("hyperscribe.scribe.api.session_view.Staff")
def test_get_assignees_success(mock_staff_cls: MagicMock, mock_team_cls: MagicMock) -> None:
    staff_qs = MagicMock(spec=QuerySet)
    staff_qs.order_by.return_value = MagicMock(spec=QuerySet)
    staff_qs.order_by.return_value.values.return_value = [
        {"dbid": 1, "first_name": "Jane", "last_name": "Doe"},
        {"dbid": 2, "first_name": "John", "last_name": "Smith"},
    ]
    mock_staff_cls.objects.filter.return_value = staff_qs

    team_qs = MagicMock(spec=QuerySet)
    team_qs.order_by.return_value = MagicMock(spec=QuerySet)
    team_qs.order_by.return_value.values.return_value = [
        {"dbid": 10, "name": "Nursing"},
    ]
    mock_team_cls.objects.all.return_value = team_qs

    view = _helper_instance()
    result = view.get_assignees()

    assert result[0].status_code == HTTPStatus.OK
    data = json.loads(result[0].content)
    assignees = data["assignees"]
    assert len(assignees) == 3
    assert assignees[0] == {"type": "staff", "id": 1, "label": "Jane Doe"}
    assert assignees[1] == {"type": "staff", "id": 2, "label": "John Smith"}
    assert assignees[2] == {"type": "team", "id": 10, "label": "Nursing"}


@patch("hyperscribe.scribe.api.session_view.Team")
@patch("hyperscribe.scribe.api.session_view.Staff")
def test_get_assignees_empty(mock_staff_cls: MagicMock, mock_team_cls: MagicMock) -> None:
    staff_qs = MagicMock(spec=QuerySet)
    staff_qs.order_by.return_value = MagicMock(spec=QuerySet)
    staff_qs.order_by.return_value.values.return_value = []
    mock_staff_cls.objects.filter.return_value = staff_qs

    team_qs = MagicMock(spec=QuerySet)
    team_qs.order_by.return_value = MagicMock(spec=QuerySet)
    team_qs.order_by.return_value.values.return_value = []
    mock_team_cls.objects.all.return_value = team_qs

    view = _helper_instance()
    result = view.get_assignees()

    assert result[0].status_code == HTTPStatus.OK
    data = json.loads(result[0].content)
    assert data["assignees"] == []


# --- /ordering-providers ---


@patch("hyperscribe.scribe.api.session_view.Staff")
def test_get_ordering_providers_returns_all_results(mock_staff_cls: MagicMock) -> None:
    """Regression: the endpoint must return every eligible provider, not a fixed slice.

    Previously the response was capped at the alphabetically-first 50 providers,
    which silently dropped real prescribers (e.g. anyone with a last name past
    "Cu...") on customers with larger staff rosters.
    """
    staff_objects = [SimpleNamespace(id=f"key-{i}", credentialed_name=f"Provider {i:03d} MD") for i in range(75)]
    ordered_qs = MagicMock(spec=QuerySet)
    ordered_qs.__iter__.return_value = iter(staff_objects)
    distinct_qs = MagicMock(spec=QuerySet)
    distinct_qs.order_by.return_value = ordered_qs
    initial_qs = MagicMock(spec=QuerySet)
    initial_qs.distinct.return_value = distinct_qs
    mock_staff_cls.objects.filter.return_value = initial_qs

    view = _helper_instance()
    result = view.get_ordering_providers()

    assert result[0].status_code == HTTPStatus.OK
    data = json.loads(result[0].content)
    providers = data["providers"]
    assert len(providers) == 75
    assert providers[0] == {"id": "key-0", "label": "Provider 000 MD"}
    assert providers[-1] == {"id": "key-74", "label": "Provider 074 MD"}


@patch("hyperscribe.scribe.api.session_view.Staff")
def test_get_ordering_providers_with_search_query(mock_staff_cls: MagicMock) -> None:
    staff_objects = [SimpleNamespace(id="key-001", credentialed_name="Provider 001 MD")]
    filtered_qs = MagicMock(spec=QuerySet)
    filtered_qs.__iter__.return_value = iter(staff_objects)
    ordered_qs = MagicMock(spec=QuerySet)
    ordered_qs.filter.return_value = filtered_qs
    distinct_qs = MagicMock(spec=QuerySet)
    distinct_qs.order_by.return_value = ordered_qs
    initial_qs = MagicMock(spec=QuerySet)
    initial_qs.distinct.return_value = distinct_qs
    mock_staff_cls.objects.filter.return_value = initial_qs

    view = _helper_instance()
    view.request.query_params = {"query": "Provider"}
    result = view.get_ordering_providers()

    assert result[0].status_code == HTTPStatus.OK
    data = json.loads(result[0].content)
    assert data["providers"] == [{"id": "key-001", "label": "Provider 001 MD"}]
    # The endpoint should have applied the search filter on top of the ordered queryset.
    assert ordered_qs.filter.called


# --- /recommend-commands ---


@patch("hyperscribe.scribe.api.session_view.resolve_zip_codes", return_value=[])
@patch("hyperscribe.scribe.api.session_view.recommend_commands")
def test_recommend_commands_success(mock_recommend: MagicMock, _mock_zip: MagicMock) -> None:
    mock_recommend.return_value = [
        CommandProposal(
            command_type="medication_statement",
            display="Lisinopril 10mg",
            data={"medication_text": "Lisinopril 10mg", "fdb_code": None, "sig": "Take daily"},
            section_key="_recommended",
        ),
        CommandProposal(
            command_type="allergy",
            display="Penicillin",
            data={
                "allergy_text": "Penicillin",
                "concept_id": 100,
                "concept_id_type": 1,
                "reaction": "rash",
                "severity": "moderate",
            },
            section_key="_recommended",
        ),
    ]

    view = _helper_instance()
    view.secrets["AnthropicAPIKey"] = "test-key"
    view.request = SimpleNamespace(
        body=json.dumps(
            {
                "note": {
                    "title": "Note",
                    "sections": [
                        {"key": "current_medications", "title": "Current Medications", "text": "Lisinopril 10mg daily"},
                        {"key": "allergies", "title": "Allergies", "text": "Penicillin (rash)"},
                    ],
                },
            }
        )
    )
    result = view.post_recommend_commands()

    assert result[0].status_code == HTTPStatus.OK
    data = json.loads(result[0].content)
    assert len(data["commands"]) == 2
    assert data["commands"][0]["command_type"] == "medication_statement"
    assert data["commands"][0]["section_key"] == "_recommended"
    assert data["commands"][1]["command_type"] == "allergy"
    mock_recommend.assert_called_once()


def test_recommend_commands_missing_api_key() -> None:
    view = _helper_instance()
    view.request = SimpleNamespace(body=json.dumps({"note": {"title": "Note", "sections": []}}))
    result = view.post_recommend_commands()

    assert result[0].status_code == HTTPStatus.BAD_REQUEST
    data = json.loads(result[0].content)
    assert "AnthropicAPIKey" in data["error"]


def test_recommend_commands_invalid_json() -> None:
    view = _helper_instance()
    view.secrets["AnthropicAPIKey"] = "test-key"
    view.request = SimpleNamespace(body="not-json")
    result = view.post_recommend_commands()

    assert result[0].status_code == HTTPStatus.BAD_REQUEST
    assert "Invalid JSON" in json.loads(result[0].content)["error"]


@patch("hyperscribe.scribe.api.session_view.resolve_zip_codes", return_value=[])
@patch("hyperscribe.scribe.api.session_view.recommend_commands")
def test_recommend_commands_backend_error(mock_recommend: MagicMock, _mock_zip: MagicMock) -> None:
    mock_recommend.side_effect = Exception("LLM failure")

    view = _helper_instance()
    view.secrets["AnthropicAPIKey"] = "test-key"
    view.request = SimpleNamespace(body=json.dumps({"note": {"title": "Note", "sections": []}}))
    result = view.post_recommend_commands()

    assert result[0].status_code == HTTPStatus.INTERNAL_SERVER_ERROR
    data = json.loads(result[0].content)
    assert "failed" in data["error"].lower()


@patch("hyperscribe.scribe.api.session_view.resolve_zip_codes", return_value=[])
@patch("hyperscribe.scribe.api.session_view.annotate_duplicates")
@patch("hyperscribe.scribe.api.session_view.recommend_commands")
def test_recommend_commands_with_note_uuid_triggers_annotation(
    mock_recommend: MagicMock,
    mock_annotate: MagicMock,
    _mock_zip: MagicMock,
) -> None:
    mock_recommend.return_value = [
        CommandProposal(
            command_type="medication_statement",
            display="Lisinopril 10mg",
            data={"medication_text": "Lisinopril 10mg"},
            section_key="_recommended",
        ),
    ]

    view = _helper_instance()
    view.secrets["AnthropicAPIKey"] = "test-key"
    view.request = SimpleNamespace(
        body=json.dumps(
            {
                "note": {"title": "Note", "sections": []},
                "note_uuid": "note-uuid-456",
            }
        )
    )
    view.post_recommend_commands()
    mock_annotate.assert_called_once()
    assert mock_annotate.call_args.args[1] == "note-uuid-456"


@patch("hyperscribe.scribe.api.session_view.resolve_zip_codes", return_value=[])
@patch("hyperscribe.scribe.api.session_view.annotate_duplicates")
@patch("hyperscribe.scribe.api.session_view.recommend_commands")
def test_recommend_commands_without_note_uuid_calls_annotate_with_empty(
    mock_recommend: MagicMock,
    mock_annotate: MagicMock,
    _mock_zip: MagicMock,
) -> None:
    mock_recommend.return_value = []

    view = _helper_instance()
    view.secrets["AnthropicAPIKey"] = "test-key"
    view.request = SimpleNamespace(body=json.dumps({"note": {"title": "Note", "sections": []}}))
    view.post_recommend_commands()
    mock_annotate.assert_called_once()
    assert mock_annotate.call_args.args[1] == ""


# --- /summary-progress ---


@patch("hyperscribe.scribe.api.session_view.get_cache")
def test_get_summary_progress_found(mock_get_cache: MagicMock) -> None:
    cache = _mock_cache()
    mock_get_cache.return_value = cache
    cache._store[f"{_PROGRESS_CACHE_KEY_PREFIX}42"] = json.dumps(
        {"step": 2, "total": 5, "label": "Extracting commands"}
    )

    view = _helper_instance()
    view.request = SimpleNamespace(query_params={"note_id": "42"})
    result = view.get_summary_progress()

    assert result[0].status_code == HTTPStatus.OK
    data = json.loads(result[0].content)
    assert data["step"] == 2
    assert data["total"] == 5
    assert data["label"] == "Extracting commands"


@patch("hyperscribe.scribe.api.session_view.get_cache")
def test_get_summary_progress_not_found(mock_get_cache: MagicMock) -> None:
    mock_get_cache.return_value = _mock_cache()

    view = _helper_instance()
    view.request = SimpleNamespace(query_params={"note_id": "999"})
    result = view.get_summary_progress()

    assert result[0].status_code == HTTPStatus.OK
    data = json.loads(result[0].content)
    assert data["step"] == -1


# --- /generate-summary ---


@patch("hyperscribe.scribe.api.session_view.resolve_zip_codes", return_value=[])
@patch("hyperscribe.scribe.api.session_view.annotate_duplicates")
@patch("hyperscribe.scribe.api.session_view.suggest_diagnoses")
@patch("hyperscribe.scribe.api.session_view.recommend_commands")
@patch("hyperscribe.scribe.api.session_view.ScribeSummary")
@patch("hyperscribe.scribe.api.session_view.ScribeTranscript")
@patch("hyperscribe.scribe.api.session_view.Note")
@patch("hyperscribe.scribe.api.session_view.get_cache")
@patch("hyperscribe.scribe.api.session_view.get_backend_from_secrets")
def test_generate_summary_success(
    get_backend: MagicMock,
    mock_get_cache: MagicMock,
    mock_note: MagicMock,
    mock_transcript: MagicMock,
    mock_summary: MagicMock,
    mock_recommend: MagicMock,
    mock_suggest: MagicMock,
    _mock_annotate: MagicMock,
    _mock_zip: MagicMock,
) -> None:
    cache = _mock_cache()
    mock_get_cache.return_value = cache
    mock_note.objects.values_list.return_value.get.return_value = 55
    # Seed finalized transcript.
    mock_transcript.objects.filter.return_value.values.return_value.first.return_value = {
        "items": [{"text": "I have a headache", "speaker": "patient", "start_offset_ms": 0, "end_offset_ms": 2000}],
        "finalized": True,
    }

    mock_backend = MagicMock()
    mock_backend.generate_note.return_value = ClinicalNote(
        title="SOAP Note",
        sections=[
            NoteSection(key="chief_complaint", title="CC", text="Headache."),
            NoteSection(
                key="assessment_and_plan",
                title="A&P",
                text="Migraine\n- Start sumatriptan",
            ),
        ],
    )
    mock_backend.generate_normalized_data.return_value = NormalizedData(
        conditions=[
            Condition(
                display="Migraine",
                clinical_status="active",
                coding=[CodingEntry(system="ICD-10", code="G43", display="Migraine")],
            )
        ],
        observations=[],
    )
    mock_backend._last_raw_note_response = None
    get_backend.return_value = mock_backend
    mock_recommend.return_value = [
        CommandProposal(
            command_type="medication_statement",
            display="Sumatriptan",
            data={"medication_text": "Sumatriptan"},
            section_key="_recommended",
        ),
    ]
    mock_suggest.return_value = {}

    view = _helper_instance()
    view.secrets["AnthropicAPIKey"] = "test-key"
    view.request = SimpleNamespace(body=json.dumps({"note_id": "55", "note_uuid": "55"}))
    # No more-specific options available -> the (3-char/unspecified) Nabla code is
    # applied as-is rather than surfaced for a pick (decision: no one-option picker).
    with patch("hyperscribe.scribe.api.session_view.CanvasScience.search_conditions", return_value=[]):
        result = view.post_generate_summary()

    assert result[0].status_code == HTTPStatus.OK
    data = json.loads(result[0].content)
    assert data["note"]["title"] == "SOAP Note"
    assert len(data["commands"]) >= 1
    # Plan should have been split into diagnose commands.
    diagnose_cmds = [c for c in data["commands"] if c["command_type"] == "diagnose"]
    assert len(diagnose_cmds) == 1
    # Never auto-applied: uncoded, with the code surfaced as a picker suggestion.
    assert diagnose_cmds[0]["data"]["icd10_code"] is None
    assert any(s["formatted_code"] == "G43" for s in diagnose_cmds[0]["data"]["candidate_suggestions"])
    assert len(data["recommendations"]) == 1
    assert data["recommendations"][0]["command_type"] == "medication_statement"
    # Summary should be saved to database.
    mock_summary.objects.update_or_create.assert_called_once()


@patch("hyperscribe.scribe.api.session_view.resolve_zip_codes", return_value=[])
@patch("hyperscribe.scribe.api.session_view.annotate_duplicates")
@patch("hyperscribe.scribe.api.session_view.suggest_diagnoses")
@patch("hyperscribe.scribe.api.session_view.recommend_commands")
@patch("hyperscribe.scribe.api.session_view.ScribeSummary")
@patch("hyperscribe.scribe.api.session_view.ScribeTranscript")
@patch("hyperscribe.scribe.api.session_view.Note")
@patch("hyperscribe.scribe.api.session_view._load_active_patient_conditions")
@patch("hyperscribe.scribe.api.session_view.get_cache")
@patch("hyperscribe.scribe.api.session_view.get_backend_from_secrets")
def test_generate_summary_prefers_patient_specific_icd10_over_nabla_parent(
    get_backend: MagicMock,
    mock_get_cache: MagicMock,
    mock_load_active: MagicMock,
    mock_note: MagicMock,
    mock_transcript: MagicMock,
    mock_summary: MagicMock,
    mock_recommend: MagicMock,
    mock_suggest: MagicMock,
    _mock_annotate: MagicMock,
    _mock_zip: MagicMock,
) -> None:
    """KOALA-5603: when Nabla emits an unspecified-parent ICD-10 (E11.9) but
    the patient has a more specific active condition (E11.65) on the problem
    list, the diagnose command surfaced in the summary must carry the
    patient's specific code -- so the frontend's diagnose -> assess belt
    can convert it to an assess linked to the existing condition_id.

    This pins the load-bearing wiring: post_generate_summary must call
    _load_active_patient_conditions and feed the result through the
    problem-list-match helper between generate_normalized_data and
    _match_conditions_to_sections."""
    from hyperscribe.scribe.commands.problem_list_match import ActivePatientCondition

    cache = _mock_cache()
    mock_get_cache.return_value = cache
    mock_note.objects.values_list.return_value.get.return_value = 55
    mock_transcript.objects.filter.return_value.values.return_value.first.return_value = {
        "items": [{"text": "discuss diabetes", "speaker": "patient", "start_offset_ms": 0, "end_offset_ms": 2000}],
        "finalized": True,
    }

    mock_backend = MagicMock()
    mock_backend.generate_note.return_value = ClinicalNote(
        title="SOAP Note",
        sections=[
            NoteSection(
                key="assessment_and_plan",
                title="A&P",
                text="Type 2 diabetes\n- Continue metformin",
            ),
        ],
    )
    # Nabla emits the unspecified parent code.
    mock_backend.generate_normalized_data.return_value = NormalizedData(
        conditions=[
            Condition(
                display="Type 2 diabetes mellitus without complications",
                clinical_status="active",
                coding=[CodingEntry(system="ICD-10", code="E11.9", display="Type 2 DM unspecified")],
            )
        ],
        observations=[],
    )
    mock_backend._last_raw_note_response = None
    get_backend.return_value = mock_backend

    # Patient has E11.65 (the more specific code) on the active problem list.
    mock_load_active.return_value = [
        ActivePatientCondition(
            condition_id="active-condition-uuid",
            code="E1165",
            display="Type 2 diabetes mellitus with hyperglycemia",
        )
    ]

    mock_recommend.return_value = []
    mock_suggest.return_value = {}

    view = _helper_instance()
    view.secrets["AnthropicAPIKey"] = "test-key"
    view.request = SimpleNamespace(body=json.dumps({"note_id": "55", "note_uuid": "55", "patient_id": "patient-key-1"}))
    result = view.post_generate_summary()

    assert result[0].status_code == HTTPStatus.OK
    data = json.loads(result[0].content)
    diagnose_cmds = [c for c in data["commands"] if c["command_type"] == "diagnose"]
    assert len(diagnose_cmds) == 1, "Expected exactly one diagnose command from the A&P split."
    # The Nabla-emitted E11.9 is rewritten to the patient-specific E11.65 so it leads the
    # picker; never auto-applied — the card is uncoded and the provider picks E11.65 (which
    # then flips to assess against the active condition at insert).
    assert diagnose_cmds[0]["data"]["icd10_code"] is None
    _formatted = [s["formatted_code"] for s in diagnose_cmds[0]["data"]["candidate_suggestions"]]
    assert _formatted[0] == "E11.65", (
        f"Expected the patient-specific E11.65 to lead the picker, got {_formatted!r}. "
        "The Nabla E11.9 parent code should have been rewritten before the A&P split."
    )

    # _load_active_patient_conditions must be called with the patient_id from the request,
    # not the note_id or any other identifier.
    mock_load_active.assert_called_once_with("patient-key-1")


@patch("hyperscribe.scribe.contacts.resolve_zip_codes", return_value=[])
@patch("hyperscribe.scribe.api.session_view.annotate_duplicates")
@patch("hyperscribe.scribe.api.session_view.suggest_diagnoses")
@patch("hyperscribe.scribe.api.session_view.recommend_commands")
@patch("hyperscribe.scribe.api.session_view.ScribeSummary")
@patch("hyperscribe.scribe.api.session_view.ScribeTranscript")
@patch("hyperscribe.scribe.api.session_view.Note")
@patch("hyperscribe.scribe.api.session_view._load_active_patient_conditions")
@patch("hyperscribe.scribe.api.session_view.get_cache")
@patch("hyperscribe.scribe.api.session_view.get_backend_from_secrets")
def test_generate_summary_empty_active_problem_list_leaves_nabla_code_intact(
    get_backend: MagicMock,
    mock_get_cache: MagicMock,
    mock_load_active: MagicMock,
    mock_note: MagicMock,
    mock_transcript: MagicMock,
    mock_summary: MagicMock,
    mock_recommend: MagicMock,
    mock_suggest: MagicMock,
    _mock_annotate: MagicMock,
    _mock_zip: MagicMock,
) -> None:
    """Regression guard: a patient with an empty active problem list still
    gets Nabla's best-guess code. This is the "new patient, no history" path
    and must not regress -- previously Nabla's code went through untouched."""
    cache = _mock_cache()
    mock_get_cache.return_value = cache
    mock_note.objects.values_list.return_value.get.return_value = 55
    mock_transcript.objects.filter.return_value.values.return_value.first.return_value = {
        "items": [{"text": "headache", "speaker": "patient", "start_offset_ms": 0, "end_offset_ms": 1000}],
        "finalized": True,
    }

    mock_backend = MagicMock()
    mock_backend.generate_note.return_value = ClinicalNote(
        title="Note",
        sections=[NoteSection(key="assessment_and_plan", title="A&P", text="Headache\n- Rest")],
    )
    mock_backend.generate_normalized_data.return_value = NormalizedData(
        conditions=[
            Condition(
                display="Headache",
                clinical_status="active",
                coding=[CodingEntry(system="ICD-10", code="R51", display="Headache")],
            )
        ],
        observations=[],
    )
    mock_backend._last_raw_note_response = None
    get_backend.return_value = mock_backend
    mock_load_active.return_value = []
    mock_recommend.return_value = []
    mock_suggest.return_value = {}

    view = _helper_instance()
    view.secrets["AnthropicAPIKey"] = "test-key"
    view.request = SimpleNamespace(body=json.dumps({"note_id": "55", "note_uuid": "55", "patient_id": "patient-key-1"}))
    # Mock the science search empty so the unspecified/3-char Nabla code is applied
    # as-is (no more-specific options to surface) — isolates the active-problem-list path.
    with patch("hyperscribe.scribe.api.session_view.CanvasScience.search_conditions", return_value=[]):
        result = view.post_generate_summary()

    assert result[0].status_code == HTTPStatus.OK
    data = json.loads(result[0].content)
    diagnose_cmds = [c for c in data["commands"] if c["command_type"] == "diagnose"]
    assert len(diagnose_cmds) == 1
    # Never auto-applied: uncoded, with the Nabla code intact as a picker suggestion.
    assert diagnose_cmds[0]["data"]["icd10_code"] is None
    assert any(s["formatted_code"] == "R51" for s in diagnose_cmds[0]["data"]["candidate_suggestions"])


@patch("hyperscribe.scribe.contacts.resolve_zip_codes", return_value=[])
@patch("hyperscribe.scribe.api.session_view.annotate_duplicates")
@patch("hyperscribe.scribe.api.session_view.suggest_diagnoses")
@patch("hyperscribe.scribe.api.session_view.recommend_commands")
@patch("hyperscribe.scribe.api.session_view.ScribeSummary")
@patch("hyperscribe.scribe.api.session_view.ScribeTranscript")
@patch("hyperscribe.scribe.api.session_view.Note")
@patch("hyperscribe.scribe.api.session_view.get_cache")
@patch("hyperscribe.scribe.api.session_view.get_backend_from_secrets")
def test_generate_summary_preserves_mode_and_template(
    get_backend: MagicMock,
    mock_get_cache: MagicMock,
    mock_note: MagicMock,
    mock_transcript: MagicMock,
    mock_summary: MagicMock,
    mock_recommend: MagicMock,
    mock_suggest: MagicMock,
    _mock_annotate: MagicMock,
    _mock_zip: MagicMock,
) -> None:
    """generate-summary must persist mode and selected_template_name so the
    approve button remains visible even if the frontend callback never fires."""
    cache = _mock_cache()
    mock_get_cache.return_value = cache
    mock_note.objects.values_list.return_value.get.return_value = 55
    mock_transcript.objects.filter.return_value.values.return_value.first.return_value = {
        "items": [{"text": "I have a headache", "speaker": "patient", "start_offset_ms": 0, "end_offset_ms": 2000}],
        "finalized": True,
    }

    mock_backend = MagicMock()
    mock_backend.generate_note.return_value = ClinicalNote(
        title="SOAP Note",
        sections=[NoteSection(key="chief_complaint", title="CC", text="Headache.")],
    )
    mock_backend.generate_normalized_data.return_value = NormalizedData(conditions=[], observations=[])
    mock_backend._last_raw_note_response = None
    get_backend.return_value = mock_backend
    mock_recommend.return_value = []
    mock_suggest.return_value = {}

    view = _helper_instance()
    view.secrets["AnthropicAPIKey"] = "test-key"
    view.request = SimpleNamespace(
        body=json.dumps(
            {
                "note_id": "55",
                "note_uuid": "55",
                "mode": "ai",
                "selected_template_name": "Subsequent Visit",
            }
        )
    )
    result = view.post_generate_summary()

    assert result[0].status_code == HTTPStatus.OK
    # Verify _save_summary was called with mode and selected_template_name.
    save_call = mock_summary.objects.update_or_create.call_args
    defaults = save_call.kwargs.get("defaults") or save_call[1].get("defaults", {})
    assert defaults["mode"] == "ai"
    assert defaults["selected_template_name"] == "Subsequent Visit"


@patch("hyperscribe.scribe.api.session_view.resolve_zip_codes", return_value=[])
@patch("hyperscribe.scribe.api.session_view.annotate_duplicates")
@patch("hyperscribe.scribe.api.session_view.suggest_diagnoses")
@patch("hyperscribe.scribe.api.session_view.recommend_commands")
@patch("hyperscribe.scribe.api.session_view.ScribeSummary")
@patch("hyperscribe.scribe.api.session_view.ScribeTranscript")
@patch("hyperscribe.scribe.api.session_view.Note")
@patch("hyperscribe.scribe.api.session_view.get_cache")
@patch("hyperscribe.scribe.api.session_view.get_backend_from_secrets")
def test_generate_summary_preserves_mode_from_db_when_not_in_request(
    get_backend: MagicMock,
    mock_get_cache: MagicMock,
    mock_note: MagicMock,
    mock_transcript: MagicMock,
    mock_summary: MagicMock,
    mock_recommend: MagicMock,
    mock_suggest: MagicMock,
    _mock_annotate: MagicMock,
    _mock_zip: MagicMock,
) -> None:
    """When the frontend doesn't send mode/selected_template_name (which is
    the normal case), generate-summary must NOT put either key into the
    _save_summary payload — _save_summary's `if key in payload` guard then
    leaves the DB column alone, preserving whatever the session already set.
    This is the symmetric counterpart of the GET-path CAS protection: the
    write path must not fabricate values for fields it doesn't own."""
    cache = _mock_cache()
    mock_get_cache.return_value = cache
    mock_note.objects.values_list.return_value.get.return_value = 55
    mock_transcript.objects.filter.return_value.values.return_value.first.return_value = {
        "items": [{"text": "I have a headache", "speaker": "patient", "start_offset_ms": 0, "end_offset_ms": 2000}],
        "finalized": True,
    }
    # Simulate an existing summary with mode and template already set.
    mock_summary.objects.filter.return_value.values.return_value.first.return_value = {
        "note_data": {},
        "commands": [],
        "approved": False,
        "recommendations": [],
        "unmatched_conditions": [],
        "diagnosis_suggestions": {},
        "selected_template_name": "Subsequent Visit",
        "mode": "ai",
    }

    mock_backend = MagicMock()
    mock_backend.generate_note.return_value = ClinicalNote(
        title="SOAP Note",
        sections=[NoteSection(key="chief_complaint", title="CC", text="Headache.")],
    )
    mock_backend.generate_normalized_data.return_value = NormalizedData(conditions=[], observations=[])
    mock_backend._last_raw_note_response = None
    get_backend.return_value = mock_backend
    mock_recommend.return_value = []
    mock_suggest.return_value = {}

    view = _helper_instance()
    view.secrets["AnthropicAPIKey"] = "test-key"
    # Frontend request does NOT include mode or selected_template_name.
    view.request = SimpleNamespace(
        body=json.dumps(
            {
                "note_id": "55",
                "note_uuid": "55",
            }
        )
    )
    result = view.post_generate_summary()

    assert result[0].status_code == HTTPStatus.OK
    save_call = mock_summary.objects.update_or_create.call_args
    defaults = save_call.kwargs.get("defaults") or save_call[1].get("defaults", {})
    assert "mode" not in defaults, (
        "generate-summary must not write mode when the frontend omits it — "
        "_save_summary's guard preserves the DB column"
    )
    assert "selected_template_name" not in defaults, (
        "generate-summary must not write selected_template_name when the "
        "frontend omits it — _save_summary's guard preserves the DB column"
    )


@patch("hyperscribe.scribe.api.session_view.resolve_zip_codes", return_value=[])
@patch("hyperscribe.scribe.api.session_view.annotate_duplicates")
@patch("hyperscribe.scribe.api.session_view.suggest_diagnoses")
@patch("hyperscribe.scribe.api.session_view.recommend_commands")
@patch("hyperscribe.scribe.api.session_view.ScribeAuditLog")
@patch("hyperscribe.scribe.api.session_view.ScribeSummary")
@patch("hyperscribe.scribe.api.session_view.ScribeTranscript")
@patch("hyperscribe.scribe.api.session_view.Note")
@patch("hyperscribe.scribe.api.session_view.get_cache")
@patch("hyperscribe.scribe.api.session_view.get_backend_from_secrets")
def test_generate_summary_does_not_clobber_concurrent_save_on_cas_miss(
    get_backend: MagicMock,
    mock_get_cache: MagicMock,
    mock_note: MagicMock,
    mock_transcript: MagicMock,
    mock_summary: MagicMock,
    mock_audit: MagicMock,
    mock_recommend: MagicMock,
    mock_suggest: MagicMock,
    _mock_annotate: MagicMock,
    _mock_zip: MagicMock,
) -> None:
    """If a concurrent /save-summary commits a real mode during the heal's
    inference window inside post_generate_summary's _load_summary call,
    _load_summary returns mode=None on CAS miss. generate-summary must not
    forward that None into _save_summary's payload (the prior `str(... or '')`
    pre-load fallback would have laundered it to '', wiping the concurrent
    writer's mode back to '')."""
    cache = _mock_cache()
    mock_get_cache.return_value = cache
    mock_note.objects.values_list.return_value.get.return_value = 55
    mock_transcript.objects.filter.return_value.values.return_value.first.return_value = {
        "items": [{"text": "I have a headache", "speaker": "patient", "start_offset_ms": 0, "end_offset_ms": 2000}],
        "finalized": True,
    }
    # Legacy wiped row: mode='' triggers heal in _load_summary.
    mock_summary.objects.filter.return_value.values.return_value.first.return_value = {
        "note_data": {"sections": [{"key": "hpi", "text": "Pain"}]},
        "commands": [],
        "approved": False,
        "recommendations": [],
        "unmatched_conditions": [],
        "diagnosis_suggestions": {},
        "selected_template_name": "",
        "mode": "",
    }
    # Audit log has START_AI → heal would set mode='ai', but the CAS misses.
    mock_audit.objects.filter.return_value.values_list.return_value.first.return_value = [
        {"type": "START_AI"},
    ]
    # Simulate concurrent /save-summary committing a real mode during the heal:
    # the CAS update matches 0 rows.
    mock_summary.objects.filter.return_value.update.return_value = 0

    mock_backend = MagicMock()
    mock_backend.generate_note.return_value = ClinicalNote(
        title="SOAP Note",
        sections=[NoteSection(key="chief_complaint", title="CC", text="Headache.")],
    )
    mock_backend.generate_normalized_data.return_value = NormalizedData(conditions=[], observations=[])
    mock_backend._last_raw_note_response = None
    get_backend.return_value = mock_backend
    mock_recommend.return_value = []
    mock_suggest.return_value = {}

    view = _helper_instance()
    view.secrets["AnthropicAPIKey"] = "test-key"
    # Frontend doesn't include mode in the generate-summary request body.
    view.request = SimpleNamespace(body=json.dumps({"note_id": "55", "note_uuid": "55"}))
    result = view.post_generate_summary()

    assert result[0].status_code == HTTPStatus.OK
    defaults = mock_summary.objects.update_or_create.call_args.kwargs["defaults"]
    assert "mode" not in defaults, (
        "On CAS miss, generate-summary must leave the mode column alone — "
        "the concurrent writer's value is now authoritative"
    )


@patch("hyperscribe.scribe.api.session_view.get_backend_from_secrets")
def test_generate_summary_missing_note_id(get_backend: MagicMock) -> None:
    get_backend.return_value = MagicMock()

    view = _helper_instance()
    view.request = SimpleNamespace(body=json.dumps({}))
    result = view.post_generate_summary()

    assert result[0].status_code == HTTPStatus.BAD_REQUEST
    assert "note_id" in json.loads(result[0].content)["error"]


@patch("hyperscribe.scribe.api.session_view.ScribeSummary")
@patch("hyperscribe.scribe.api.session_view.ScribeTranscript")
@patch("hyperscribe.scribe.api.session_view.Note")
@patch("hyperscribe.scribe.api.session_view.get_cache")
@patch("hyperscribe.scribe.api.session_view.get_backend_from_secrets")
def test_generate_summary_no_transcript(
    get_backend: MagicMock,
    mock_get_cache: MagicMock,
    mock_note: MagicMock,
    mock_transcript: MagicMock,
    _mock_summary: MagicMock,
) -> None:
    mock_get_cache.return_value = _mock_cache()
    mock_note.objects.values_list.return_value.get.return_value = 99
    mock_transcript.objects.filter.return_value.values.return_value.first.return_value = None
    get_backend.return_value = MagicMock()

    view = _helper_instance()
    view.request = SimpleNamespace(body=json.dumps({"note_id": "99"}))
    result = view.post_generate_summary()

    assert result[0].status_code == HTTPStatus.BAD_REQUEST
    assert json.loads(result[0].content) == {"error": NO_TRANSCRIPT_ERROR, "retry": False}


@patch("hyperscribe.scribe.api.session_view.ScribeSummary")
@patch("hyperscribe.scribe.api.session_view.ScribeTranscript")
@patch("hyperscribe.scribe.api.session_view.Note")
@patch("hyperscribe.scribe.api.session_view.get_cache")
@patch("hyperscribe.scribe.api.session_view.get_backend_from_secrets")
def test_generate_summary_refuses_approved_note_without_clear_approval(
    get_backend: MagicMock,
    mock_get_cache: MagicMock,
    mock_note: MagicMock,
    mock_transcript: MagicMock,
    mock_summary: MagicMock,
) -> None:
    """A screen that loaded before Approve can't clear the approval by generating."""
    cache = _mock_cache()
    mock_get_cache.return_value = cache
    mock_note.objects.values_list.return_value.get.return_value = 99
    mock_summary.objects.filter.return_value.values_list.return_value.first.return_value = True
    backend = MagicMock()
    get_backend.return_value = backend

    view = _helper_instance()
    view.request = SimpleNamespace(body=json.dumps({"note_id": "99"}))
    result = view.post_generate_summary()

    assert result[0].status_code == HTTPStatus.CONFLICT
    assert json.loads(result[0].content) == {
        "error": APPROVED_NOTE_ERROR,
        "code": APPROVED_NOTE_CODE,
        "retry": False,
    }
    mock_summary.objects.filter.assert_called_once_with(note_id=99)
    mock_summary.objects.filter.return_value.values_list.assert_called_once_with("approved", flat=True)
    # Refused before any work: no progress, no transcript read, no generation, no save.
    assert cache._store == {}
    mock_transcript.objects.filter.assert_not_called()
    backend.generate_note.assert_not_called()
    mock_summary.objects.update_or_create.assert_not_called()


@pytest.mark.parametrize(
    ("stored_approved", "body_extra"),
    [
        pytest.param(True, {"clear_approval": True}, id="approved_and_cleared_on_purpose"),
        pytest.param(False, {}, id="not_approved"),
        pytest.param(None, {}, id="no_summary_yet"),
    ],
)
@patch("hyperscribe.scribe.api.session_view.ScribeSummary")
@patch("hyperscribe.scribe.api.session_view.ScribeTranscript")
@patch("hyperscribe.scribe.api.session_view.Note")
@patch("hyperscribe.scribe.api.session_view.get_cache")
@patch("hyperscribe.scribe.api.session_view.get_backend_from_secrets")
def test_generate_summary_goes_ahead_past_the_approval_check(
    get_backend: MagicMock,
    mock_get_cache: MagicMock,
    mock_note: MagicMock,
    mock_transcript: MagicMock,
    mock_summary: MagicMock,
    stored_approved: bool | None,
    body_extra: dict[str, Any],
) -> None:
    """Past the check, the request reaches the transcript step (empty here, so it stops there)."""
    mock_get_cache.return_value = _mock_cache()
    mock_note.objects.values_list.return_value.get.return_value = 99
    mock_summary.objects.filter.return_value.values_list.return_value.first.return_value = stored_approved
    mock_transcript.objects.filter.return_value.values.return_value.first.return_value = None
    get_backend.return_value = MagicMock()

    view = _helper_instance()
    view.request = SimpleNamespace(body=json.dumps({"note_id": "99", **body_extra}))
    result = view.post_generate_summary()

    assert result[0].status_code == HTTPStatus.BAD_REQUEST
    assert json.loads(result[0].content) == {"error": NO_TRANSCRIPT_ERROR, "retry": False}


def test_generate_summary_invalid_json() -> None:
    view = _helper_instance()
    view.request = SimpleNamespace(body="not-json")
    result = view.post_generate_summary()

    assert result[0].status_code == HTTPStatus.BAD_REQUEST
    assert "Invalid JSON" in json.loads(result[0].content)["error"]


@patch("hyperscribe.scribe.api.session_view.ScribeSummary")
@patch("hyperscribe.scribe.api.session_view.ScribeTranscript")
@patch("hyperscribe.scribe.api.session_view.Note")
@patch("hyperscribe.scribe.api.session_view.get_cache")
@patch("hyperscribe.scribe.api.session_view.get_backend_from_secrets")
def test_generate_summary_backend_error(
    get_backend: MagicMock,
    mock_get_cache: MagicMock,
    mock_note: MagicMock,
    mock_transcript: MagicMock,
    _mock_summary: MagicMock,
) -> None:
    cache = _mock_cache()
    mock_get_cache.return_value = cache
    mock_note.objects.values_list.return_value.get.return_value = 42
    mock_transcript.objects.filter.return_value.values.return_value.first.return_value = {
        "items": [{"text": "hi", "speaker": "patient"}],
        "finalized": True,
    }

    mock_backend = MagicMock()
    mock_backend.generate_note.side_effect = ScribeError("Note generation failed")
    get_backend.return_value = mock_backend

    view = _helper_instance()
    view.request = SimpleNamespace(body=json.dumps({"note_id": "42"}))
    result = view.post_generate_summary()

    assert result[0].status_code == HTTPStatus.INTERNAL_SERVER_ERROR
    assert "Note generation failed" in json.loads(result[0].content)["error"]
    assert json.loads(result[0].content)["retry"] is True


@patch("hyperscribe.scribe.api.session_view.ScribeSummary")
@patch("hyperscribe.scribe.api.session_view.ScribeTranscript")
@patch("hyperscribe.scribe.api.session_view.Note")
@patch("hyperscribe.scribe.api.session_view.get_cache")
@patch("hyperscribe.scribe.api.session_view.get_backend_from_secrets")
def test_generate_summary_too_short_is_not_retryable(
    get_backend: MagicMock,
    mock_get_cache: MagicMock,
    mock_note: MagicMock,
    mock_transcript: MagicMock,
    _mock_summary: MagicMock,
) -> None:
    mock_get_cache.return_value = _mock_cache()
    mock_note.objects.values_list.return_value.get.return_value = 42
    mock_transcript.objects.filter.return_value.values.return_value.first.return_value = {
        "items": [{"text": "hi", "speaker": "patient"}],
        "finalized": True,
    }
    too_short = NablaClient._FRIENDLY_ERRORS["NOTE_GENERATION_TRANSCRIPT_TOO_SHORT"]
    get_backend.return_value.generate_note.side_effect = ScribeError(too_short)

    view = _helper_instance()
    view.request = SimpleNamespace(body=json.dumps({"note_id": "42"}))
    result = view.post_generate_summary()

    assert json.loads(result[0].content) == {"error": too_short, "retry": False}


@patch("hyperscribe.scribe.api.session_view.resolve_zip_codes", return_value=[])
@patch("hyperscribe.scribe.api.session_view.annotate_duplicates")
@patch("hyperscribe.scribe.api.session_view.recommend_commands")
@patch("hyperscribe.scribe.api.session_view.ScribeSummary")
@patch("hyperscribe.scribe.api.session_view.ScribeTranscript")
@patch("hyperscribe.scribe.api.session_view.Note")
@patch("hyperscribe.scribe.api.session_view.get_cache")
@patch("hyperscribe.scribe.api.session_view.get_backend_from_secrets")
def test_generate_summary_non_critical_failures(
    get_backend: MagicMock,
    mock_get_cache: MagicMock,
    mock_note: MagicMock,
    mock_transcript: MagicMock,
    _mock_summary: MagicMock,
    mock_recommend: MagicMock,
    _mock_annotate: MagicMock,
    _mock_zip: MagicMock,
) -> None:
    """When non-critical steps fail, the response still includes what succeeded."""
    cache = _mock_cache()
    mock_get_cache.return_value = cache
    mock_note.objects.values_list.return_value.get.return_value = 77
    mock_transcript.objects.filter.return_value.values.return_value.first.return_value = {
        "items": [{"text": "hi", "speaker": "patient"}],
        "finalized": True,
    }

    mock_backend = MagicMock()
    mock_backend.generate_note.return_value = ClinicalNote(
        title="Note", sections=[NoteSection(key="chief_complaint", title="CC", text="Pain.")]
    )
    mock_backend.generate_normalized_data.side_effect = Exception("Normalized data failed")
    get_backend.return_value = mock_backend
    mock_recommend.side_effect = Exception("Recommend failed")

    view = _helper_instance()
    view.secrets["AnthropicAPIKey"] = "test-key"
    view.request = SimpleNamespace(body=json.dumps({"note_id": "77", "note_uuid": "77"}))
    result = view.post_generate_summary()

    assert result[0].status_code == HTTPStatus.OK
    data = json.loads(result[0].content)
    assert data["note"]["title"] == "Note"
    assert len(data["commands"]) >= 1
    assert data["recommendations"] == []
    assert data["diagnosis_suggestions"] == {}


@patch("hyperscribe.scribe.api.session_view.ScribeSummary")
@patch("hyperscribe.scribe.api.session_view.ScribeTranscript")
@patch("hyperscribe.scribe.api.session_view.Note")
@patch("hyperscribe.scribe.api.session_view.get_cache")
@patch("hyperscribe.scribe.api.session_view.get_backend_from_secrets")
def test_generate_summary_writes_progress(
    get_backend: MagicMock,
    mock_get_cache: MagicMock,
    mock_note: MagicMock,
    mock_transcript: MagicMock,
    _mock_summary: MagicMock,
) -> None:
    """Progress cache is updated during the pipeline."""
    cache = _mock_cache()
    mock_get_cache.return_value = cache
    mock_note.objects.values_list.return_value.get.return_value = 88
    mock_transcript.objects.filter.return_value.values.return_value.first.return_value = {
        "items": [{"text": "test", "speaker": "patient"}],
        "finalized": True,
    }

    mock_backend = MagicMock()
    mock_backend.generate_note.return_value = ClinicalNote(title="Note", sections=[])
    mock_backend.generate_normalized_data.return_value = NormalizedData(conditions=[], observations=[])
    get_backend.return_value = mock_backend

    view = _helper_instance()
    view.request = SimpleNamespace(body=json.dumps({"note_id": "88"}))
    view.post_generate_summary()

    # After completion, progress cache should have the last step written.
    progress_key = f"{_PROGRESS_CACHE_KEY_PREFIX}88"
    assert progress_key in cache._store
    progress = json.loads(cache._store[progress_key])
    assert progress["step"] == len(SUMMARY_STEPS) - 1
    assert progress["total"] == len(SUMMARY_STEPS)


# --- /generate-summary telemetry (VITALS_SOURCE, NORMALIZED_DATA_FAILED) ---


@patch("hyperscribe.scribe.contacts.resolve_zip_codes", return_value=[])
@patch("hyperscribe.scribe.api.session_view.annotate_duplicates")
@patch("hyperscribe.scribe.api.session_view.suggest_diagnoses")
@patch("hyperscribe.scribe.api.session_view.recommend_commands")
@patch("hyperscribe.scribe.api.session_view.audit_event")
@patch("hyperscribe.scribe.api.session_view.ScribeSummary")
@patch("hyperscribe.scribe.api.session_view.ScribeTranscript")
@patch("hyperscribe.scribe.api.session_view.Note")
@patch("hyperscribe.scribe.api.session_view.get_cache")
@patch("hyperscribe.scribe.api.session_view.get_backend_from_secrets")
def test_generate_summary_emits_vitals_source_observations(
    get_backend: MagicMock,
    mock_get_cache: MagicMock,
    mock_note: MagicMock,
    mock_transcript: MagicMock,
    _mock_summary: MagicMock,
    mock_audit: MagicMock,
    mock_recommend: MagicMock,
    mock_suggest: MagicMock,
    _mock_annotate: MagicMock,
    _mock_zip: MagicMock,
) -> None:
    """When Nabla supplies observations and no vitals section text, telemetry records ``observations``."""
    cache = _mock_cache()
    mock_get_cache.return_value = cache
    mock_note.objects.values_list.return_value.get.return_value = 91
    mock_transcript.objects.filter.return_value.values.return_value.first.return_value = {
        "items": [{"text": "hi", "speaker": "patient"}],
        "finalized": True,
    }

    mock_backend = MagicMock()
    mock_backend.generate_note.return_value = ClinicalNote(
        title="Note",
        sections=[NoteSection(key="vitals", title="Vitals", text="")],
    )
    mock_backend.generate_normalized_data.return_value = NormalizedData(
        conditions=[],
        observations=[
            Observation(
                display="Heart rate",
                value="74",
                unit="bpm",
                coding=[CodingEntry(system="LOINC", code="8867-4", display="Heart rate")],
            )
        ],
    )
    get_backend.return_value = mock_backend
    mock_recommend.return_value = []
    mock_suggest.return_value = {}

    view = _helper_instance()
    view.secrets["AnthropicAPIKey"] = "test-key"
    view.request = SimpleNamespace(body=json.dumps({"note_id": "91", "note_uuid": "91"}))
    view.post_generate_summary()

    audit_calls = [(c.args[1], c.args[2] if len(c.args) > 2 else {}) for c in mock_audit.call_args_list]
    vitals_source_calls = [payload for event_type, payload in audit_calls if event_type == "VITALS_SOURCE"]
    assert len(vitals_source_calls) == 1, f"expected one VITALS_SOURCE audit event, got {audit_calls}"
    assert vitals_source_calls[0] == {"source": "observations"}


@patch("hyperscribe.scribe.contacts.resolve_zip_codes", return_value=[])
@patch("hyperscribe.scribe.api.session_view.annotate_duplicates")
@patch("hyperscribe.scribe.api.session_view.suggest_diagnoses")
@patch("hyperscribe.scribe.api.session_view.recommend_commands")
@patch("hyperscribe.scribe.api.session_view.audit_event")
@patch("hyperscribe.scribe.api.session_view.ScribeSummary")
@patch("hyperscribe.scribe.api.session_view.ScribeTranscript")
@patch("hyperscribe.scribe.api.session_view.Note")
@patch("hyperscribe.scribe.api.session_view.get_cache")
@patch("hyperscribe.scribe.api.session_view.get_backend_from_secrets")
def test_generate_summary_emits_normalized_data_failed_on_exception(
    get_backend: MagicMock,
    mock_get_cache: MagicMock,
    mock_note: MagicMock,
    mock_transcript: MagicMock,
    _mock_summary: MagicMock,
    mock_audit: MagicMock,
    mock_recommend: MagicMock,
    mock_suggest: MagicMock,
    _mock_annotate: MagicMock,
    _mock_zip: MagicMock,
) -> None:
    """When generate_normalized_data raises, a NORMALIZED_DATA_FAILED audit event fires."""
    cache = _mock_cache()
    mock_get_cache.return_value = cache
    mock_note.objects.values_list.return_value.get.return_value = 92
    mock_transcript.objects.filter.return_value.values.return_value.first.return_value = {
        "items": [{"text": "hi", "speaker": "patient"}],
        "finalized": True,
    }

    mock_backend = MagicMock()
    mock_backend.generate_note.return_value = ClinicalNote(title="Note", sections=[])
    mock_backend.generate_normalized_data.side_effect = Exception("Nabla outage")
    get_backend.return_value = mock_backend
    mock_recommend.return_value = []
    mock_suggest.return_value = {}

    view = _helper_instance()
    view.secrets["AnthropicAPIKey"] = "test-key"
    view.request = SimpleNamespace(body=json.dumps({"note_id": "92", "note_uuid": "92"}))
    view.post_generate_summary()

    audit_event_types = [c.args[1] for c in mock_audit.call_args_list]
    assert "NORMALIZED_DATA_FAILED" in audit_event_types
    failed_calls = [
        c.args[2] if len(c.args) > 2 else {} for c in mock_audit.call_args_list if c.args[1] == "NORMALIZED_DATA_FAILED"
    ]
    assert failed_calls == [{"step": "normalized"}]


# --- /generate-summary VITALS_FIELD_REFUSED telemetry (Fix 4) ----------------------
# Field-refusal audit fires when ``_validate_field`` or the unit converters drop a
# value, OR when the atomic BP-pair sweep cascades. Schema: refused_fields (list of
# field names) + reasons (parallel list of reason categories). NO field VALUES — PHI.
# Silent on the happy path: no refusals → no VITALS_FIELD_REFUSED event.


@patch("hyperscribe.scribe.contacts.resolve_zip_codes", return_value=[])
@patch("hyperscribe.scribe.api.session_view.annotate_duplicates")
@patch("hyperscribe.scribe.api.session_view.suggest_diagnoses")
@patch("hyperscribe.scribe.api.session_view.recommend_commands")
@patch("hyperscribe.scribe.api.session_view.audit_event")
@patch("hyperscribe.scribe.api.session_view.ScribeSummary")
@patch("hyperscribe.scribe.api.session_view.ScribeTranscript")
@patch("hyperscribe.scribe.api.session_view.Note")
@patch("hyperscribe.scribe.api.session_view.get_cache")
@patch("hyperscribe.scribe.api.session_view.get_backend_from_secrets")
def test_generate_summary_emits_vitals_field_refused_for_out_of_range_pulse(
    get_backend: MagicMock,
    mock_get_cache: MagicMock,
    mock_note: MagicMock,
    mock_transcript: MagicMock,
    _mock_summary: MagicMock,
    mock_audit: MagicMock,
    mock_recommend: MagicMock,
    mock_suggest: MagicMock,
    _mock_annotate: MagicMock,
    _mock_zip: MagicMock,
) -> None:
    """Out-of-range pulse (25 < SDK floor 30) emits VITALS_FIELD_REFUSED with refused_fields=['pulse']."""
    cache = _mock_cache()
    mock_get_cache.return_value = cache
    mock_note.objects.values_list.return_value.get.return_value = 93
    mock_transcript.objects.filter.return_value.values.return_value.first.return_value = {
        "items": [{"text": "hi", "speaker": "patient"}],
        "finalized": True,
    }

    mock_backend = MagicMock()
    # Vitals section has HR=25 (out of range) and a valid BP. Pulse refused, BP survives.
    mock_backend.generate_note.return_value = ClinicalNote(
        title="Note",
        sections=[NoteSection(key="vitals", title="Vitals", text="HR 25, BP 120/80")],
    )
    mock_backend.generate_normalized_data.return_value = NormalizedData(conditions=[], observations=[])
    get_backend.return_value = mock_backend
    mock_recommend.return_value = []
    mock_suggest.return_value = {}

    view = _helper_instance()
    view.secrets["AnthropicAPIKey"] = "test-key"
    view.request = SimpleNamespace(body=json.dumps({"note_id": "93", "note_uuid": "93"}))
    view.post_generate_summary()

    audit_calls = [(c.args[1], c.args[2] if len(c.args) > 2 else {}) for c in mock_audit.call_args_list]
    refused_calls = [payload for event_type, payload in audit_calls if event_type == "VITALS_FIELD_REFUSED"]
    assert len(refused_calls) == 1, f"expected one VITALS_FIELD_REFUSED audit event, got {audit_calls}"
    assert refused_calls[0] == {"refused_fields": ["pulse"], "reasons": ["out_of_range"]}


@patch("hyperscribe.scribe.contacts.resolve_zip_codes", return_value=[])
@patch("hyperscribe.scribe.api.session_view.annotate_duplicates")
@patch("hyperscribe.scribe.api.session_view.suggest_diagnoses")
@patch("hyperscribe.scribe.api.session_view.recommend_commands")
@patch("hyperscribe.scribe.api.session_view.audit_event")
@patch("hyperscribe.scribe.api.session_view.ScribeSummary")
@patch("hyperscribe.scribe.api.session_view.ScribeTranscript")
@patch("hyperscribe.scribe.api.session_view.Note")
@patch("hyperscribe.scribe.api.session_view.get_cache")
@patch("hyperscribe.scribe.api.session_view.get_backend_from_secrets")
def test_generate_summary_happy_path_emits_no_vitals_field_refused(
    get_backend: MagicMock,
    mock_get_cache: MagicMock,
    mock_note: MagicMock,
    mock_transcript: MagicMock,
    _mock_summary: MagicMock,
    mock_audit: MagicMock,
    mock_recommend: MagicMock,
    mock_suggest: MagicMock,
    _mock_annotate: MagicMock,
    _mock_zip: MagicMock,
) -> None:
    """Happy path (no refusals): VITALS_FIELD_REFUSED MUST NOT fire.

    Pins the silent-on-happy-path contract: we don't want a `refused_fields: []`
    event polluting the audit log on every successful note. Only fires when there
    is actually something to record.
    """
    cache = _mock_cache()
    mock_get_cache.return_value = cache
    mock_note.objects.values_list.return_value.get.return_value = 94
    mock_transcript.objects.filter.return_value.values.return_value.first.return_value = {
        "items": [{"text": "hi", "speaker": "patient"}],
        "finalized": True,
    }

    mock_backend = MagicMock()
    mock_backend.generate_note.return_value = ClinicalNote(
        title="Note",
        sections=[NoteSection(key="vitals", title="Vitals", text="BP 120/80, HR 72, SpO2 98%")],
    )
    mock_backend.generate_normalized_data.return_value = NormalizedData(conditions=[], observations=[])
    get_backend.return_value = mock_backend
    mock_recommend.return_value = []
    mock_suggest.return_value = {}

    view = _helper_instance()
    view.secrets["AnthropicAPIKey"] = "test-key"
    view.request = SimpleNamespace(body=json.dumps({"note_id": "94", "note_uuid": "94"}))
    view.post_generate_summary()

    audit_event_types = [c.args[1] for c in mock_audit.call_args_list]
    assert "VITALS_FIELD_REFUSED" not in audit_event_types, (
        f"happy path should NOT emit VITALS_FIELD_REFUSED, but did. Events: {audit_event_types}"
    )
    # And VITALS_SOURCE still fires.
    assert "VITALS_SOURCE" in audit_event_types


# --- /carry-forward-background ---
#
# Focused read endpoint the frontend hits when a new ``assess`` command is
# created client-side (handleAddCondition: manual "+ Add Condition"). The
# already-existing /insert-commands belt covers the convert-at-approve path,
# but the user needs to SEE the carry-forward in the edit drawer BEFORE
# approving, so this endpoint exists to populate the background text in the UI.


@patch("hyperscribe.scribe.api.session_view.carry_forward_assess_background")
@patch("hyperscribe.scribe.api.session_view.Note")
def test_carry_forward_background_success(mock_note: MagicMock, mock_helper: MagicMock) -> None:
    """Happy path: a prior signed assessment exists for the (patient, condition).

    The endpoint reuses ``carry_forward_assess_background`` (the same helper
    /insert-commands runs server-side), so we mock the helper and assert the
    endpoint propagates the mutation it makes to the throwaway dict.
    """
    mock_note.objects.select_related.return_value.get.return_value = MagicMock()

    # Snapshot the dict at call time — ``mock.call_args`` holds a reference, so
    # by the time we inspect it the side_effect's mutation would have already
    # landed. Capture the pre-mutation state inside the side_effect itself.
    captured_initial_state: dict[str, Any] = {}

    def _set_background(data: dict[str, Any], _note: Any) -> None:
        captured_initial_state.update(data)
        data["background"] = "This is zee background"

    mock_helper.side_effect = _set_background

    view = _helper_instance()
    view.request = SimpleNamespace(
        body=json.dumps({"note_uuid": "5899e7bf-5ecb-4399-aceb-0e233bd4a8f0", "condition_id": "cond-1"})
    )
    result = view.post_carry_forward_background()

    assert result[0].status_code == HTTPStatus.OK
    assert json.loads(result[0].content) == {"background": "This is zee background"}

    # The throwaway dict the endpoint passes to the helper must carry the
    # condition_id (the helper short-circuits on missing condition_id), and
    # must NOT pre-set ``background`` (the helper short-circuits on a
    # populated background — that would defeat the lookup).
    assert captured_initial_state["condition_id"] == "cond-1"
    assert "background" not in captured_initial_state or not captured_initial_state.get("background")


@patch("hyperscribe.scribe.api.session_view.carry_forward_assess_background")
@patch("hyperscribe.scribe.api.session_view.Note")
def test_carry_forward_background_no_prior(mock_note: MagicMock, mock_helper: MagicMock) -> None:
    """No prior signed assessment: helper leaves the throwaway dict untouched.

    The endpoint returns 200 with ``{"background": null}`` so the frontend can
    distinguish "no carry-forward to apply" from a network/server error.
    """
    mock_note.objects.select_related.return_value.get.return_value = MagicMock()
    # Helper short-circuits and does not set ``background`` — simulate by no-op.
    mock_helper.side_effect = lambda _data, _note: None

    view = _helper_instance()
    view.request = SimpleNamespace(
        body=json.dumps({"note_uuid": "5899e7bf-5ecb-4399-aceb-0e233bd4a8f0", "condition_id": "cond-1"})
    )
    result = view.post_carry_forward_background()

    assert result[0].status_code == HTTPStatus.OK
    assert json.loads(result[0].content) == {"background": None}


def test_carry_forward_background_missing_note_uuid() -> None:
    """Missing or empty note_uuid in the body returns 400. The auth helper
    enforces the same check — but we surface the error before auth too, so a
    malformed payload doesn't hit the DB."""
    view = _helper_instance()
    view.request = SimpleNamespace(body=json.dumps({"condition_id": "cond-1"}))
    result = view.post_carry_forward_background()

    assert result[0].status_code == HTTPStatus.BAD_REQUEST
    assert "note_uuid" in json.loads(result[0].content)["error"]


# --- /delete-existing-commands (KOALA-5485 charge-delete regression) ---


@patch("hyperscribe.scribe.api.session_view.audit_event")
@patch("hyperscribe.scribe.api.session_view.build_amend_delete_effects")
@patch("hyperscribe.scribe.api.session_view.Command")
def test_delete_existing_commands_perform_eie_only(
    mock_command: MagicMock, mock_build: MagicMock, mock_audit: MagicMock
) -> None:
    """Charge delete during amend mode emits ENTER_IN_ERROR(old) only - no
    Originate, no Commit. The returned ``attempted`` carries ``command_uuid``
    (no new uuid to mint) and ``mode="amend_delete"`` so the frontend can
    filter it out of the working commands array before /insert-commands.
    """
    eie_effect = MagicMock()
    attempted = [
        {
            "section_key": "_charges_ad_hoc",
            "command_type": "perform",
            "command_uuid": "perform-uuid",
            "mode": "amend_delete",
        },
    ]
    mock_build.return_value = ([eie_effect], attempted)
    # State check: row is currently 'committed' - valid for delete (EIE only).
    mock_command.objects.filter.return_value.values_list.return_value = [
        (_StubUUID("perform-uuid"), "committed"),
    ]

    view = _helper_instance()
    commands = [
        {
            "command_type": "perform",
            "command_uuid": "perform-uuid",
            "section_key": "_charges_ad_hoc",
            "data": {"cpt_code": "99213", "description": "Office visit"},
            "display": "99213 - Office visit",
        },
    ]
    view.request = SimpleNamespace(body=json.dumps({"note_uuid": "note-uuid-abc", "commands": commands}))
    result = view.post_delete_existing_commands()

    assert result[0].status_code == HTTPStatus.OK
    data = json.loads(result[0].content)
    assert data["attempted"] == attempted
    assert len(result) == 2  # JSONResponse + 1 EIE effect
    assert result[1] is eie_effect
    mock_build.assert_called_once_with(commands, "note-uuid-abc")
    mock_audit.assert_called_once()
    audit_call = mock_audit.call_args
    assert audit_call.args[0] == "note-uuid-abc"
    assert audit_call.args[1] == "AMEND_EXISTING_COMMANDS"
    payload = audit_call.args[2]
    assert payload["delete_count"] == 1
    assert payload["effect_count"] == 1
    assert payload["deleted"][0]["mode"] == "amend_delete"
    assert payload["deleted"][0]["command_uuid"] == "perform-uuid"
    # PHI guard: the audit payload must NOT carry ``display`` even when
    # build_amend_delete_effects omits it - belt-and-suspenders via the
    # ``_AMEND_AUDIT_ENTRY_KEYS`` whitelist.
    assert "display" not in payload["deleted"][0]


@patch("hyperscribe.scribe.api.session_view.audit_event")
@patch("hyperscribe.scribe.api.session_view.build_amend_delete_effects")
@patch("hyperscribe.scribe.api.session_view.Command")
def test_delete_existing_commands_audit_payload_excludes_display_phi(
    mock_command: MagicMock, mock_build: MagicMock, mock_audit: MagicMock
) -> None:
    """Defense-in-depth: even if a future build_amend_delete_effects regression
    starts including ``display`` in the attempted records, the audit payload
    must NOT propagate it. The whitelist comprehension over
    ``_AMEND_AUDIT_ENTRY_KEYS`` filters out PHI before audit_event is called.

    Mirrors the AMEND_EXISTING_COMMANDS PHI hardening rationale.
    """
    # Build a malicious-future-shape attempted record carrying free-text
    # clinical narrative as ``display``. This is the regression we're guarding.
    leak_attempted = [
        {
            "section_key": "_charges_ad_hoc",
            "command_type": "perform",
            "command_uuid": "perform-uuid",
            "mode": "amend_delete",
            "display": "PHI-style narrative that must not appear in audit",
        },
    ]
    mock_build.return_value = ([MagicMock()], leak_attempted)
    mock_command.objects.filter.return_value.values_list.return_value = [
        (_StubUUID("perform-uuid"), "committed"),
    ]

    view = _helper_instance()
    view.request = SimpleNamespace(
        body=json.dumps(
            {
                "note_uuid": "note-uuid-abc",
                "commands": [
                    {
                        "command_type": "perform",
                        "command_uuid": "perform-uuid",
                        "section_key": "_charges_ad_hoc",
                        "data": {"cpt_code": "99213"},
                        "display": "x",
                    }
                ],
            }
        )
    )
    view.post_delete_existing_commands()

    audit_call = mock_audit.call_args
    payload = audit_call.args[2]
    # The whitelist comprehension must have stripped ``display``.
    assert "display" not in payload["deleted"][0]
    # And the rest of the structural keys must survive.
    assert payload["deleted"][0]["section_key"] == "_charges_ad_hoc"
    assert payload["deleted"][0]["command_type"] == "perform"
    assert payload["deleted"][0]["mode"] == "amend_delete"


@patch("hyperscribe.scribe.api.session_view.audit_event")
@patch("hyperscribe.scribe.api.session_view.build_amend_delete_effects")
@patch("hyperscribe.scribe.api.session_view.Command")
def test_delete_existing_commands_rejects_stale_amend_on_already_voided_row(
    mock_command: MagicMock, mock_build: MagicMock, mock_audit: MagicMock
) -> None:
    """Cross-tab concurrency: Tab A deletes perform X (X is now
    entered_in_error). Tab B (stale, still showing X checked) submits its
    own delete against X. Backend must reject Tab B with HTTP 409 so the
    frontend can prompt reload, NOT silently no-op.
    """
    mock_command.objects.filter.return_value.values_list.return_value = [
        (_StubUUID("perform-uuid"), "entered_in_error"),
    ]

    view = _helper_instance()
    view.request = SimpleNamespace(
        body=json.dumps(
            {
                "note_uuid": "note-uuid-abc",
                "commands": [
                    {
                        "command_type": "perform",
                        "command_uuid": "perform-uuid",
                        "section_key": "_charges_ad_hoc",
                        "data": {"cpt_code": "99213"},
                        "display": "x",
                    }
                ],
            }
        )
    )
    result = view.post_delete_existing_commands()

    assert result[0].status_code == HTTPStatus.CONFLICT
    payload = json.loads(result[0].content)
    assert "conflicts" in payload
    assert payload["conflicts"][0]["reason"] == "state_mismatch_already_voided"
    # No effects emitted.
    assert len(result) == 1
    # build_amend_delete_effects was NOT called - we bailed before emission.
    mock_build.assert_not_called()
    # Audit fires AMEND_CONFLICT with the operation marker.
    audit_call = mock_audit.call_args
    assert audit_call.args[1] == "AMEND_CONFLICT"
    assert audit_call.args[2]["operation"] == "delete"


@patch("hyperscribe.scribe.api.session_view.audit_event")
@patch("hyperscribe.scribe.api.session_view.build_amend_delete_effects")
@patch("hyperscribe.scribe.api.session_view.Command")
def test_delete_existing_commands_rejects_when_command_uuid_missing_from_db(
    mock_command: MagicMock, mock_build: MagicMock, mock_audit: MagicMock
) -> None:
    """If the underlying Command row doesn't exist (uuid never landed,
    originate was reverted, or stale frontend), surface a 409 rather than
    silently no-op. The user reloads to pick up the latest state.
    """
    # State lookup returns no rows.
    mock_command.objects.filter.return_value.values_list.return_value = []

    view = _helper_instance()
    view.request = SimpleNamespace(
        body=json.dumps(
            {
                "note_uuid": "note-uuid-abc",
                "commands": [
                    {
                        "command_type": "perform",
                        "command_uuid": "ghost-uuid",
                        "section_key": "_charges_ad_hoc",
                        "data": {"cpt_code": "99213"},
                        "display": "x",
                    }
                ],
            }
        )
    )
    result = view.post_delete_existing_commands()

    assert result[0].status_code == HTTPStatus.CONFLICT
    payload = json.loads(result[0].content)
    assert payload["conflicts"][0]["reason"] == "command_not_found"
    mock_build.assert_not_called()


@patch("hyperscribe.scribe.api.session_view.audit_event")
@patch("hyperscribe.scribe.api.session_view.build_amend_delete_effects")
def test_delete_existing_commands_silently_drops_disallowed_section(
    mock_build: MagicMock, mock_audit: MagicMock
) -> None:
    """Sections not in EDITABLE_AMEND_SECTIONS are silently dropped (logged at
    WARN inside build_amend_delete_effects). No state lookup, no conflict.
    """
    mock_build.return_value = ([], [])

    view = _helper_instance()
    commands = [
        {
            "command_type": "perform",
            "command_uuid": "perform-uuid",
            "section_key": "_recommended",  # not in EDITABLE_AMEND_SECTIONS
            "data": {"cpt_code": "99213"},
            "display": "x",
        },
    ]
    view.request = SimpleNamespace(body=json.dumps({"note_uuid": "note-uuid-abc", "commands": commands}))
    result = view.post_delete_existing_commands()

    assert result[0].status_code == HTTPStatus.OK
    payload = json.loads(result[0].content)
    assert payload["attempted"] == []
    audit_call = mock_audit.call_args
    assert audit_call.args[1] == "AMEND_EXISTING_COMMANDS"
    assert audit_call.args[2]["delete_count"] == 0
    assert audit_call.args[2]["deleted"] == []


@patch("hyperscribe.scribe.api.session_view.audit_event")
def test_delete_existing_commands_silently_drops_missing_command_uuid(
    mock_audit: MagicMock,
) -> None:
    """An editable section without a command_uuid is silently dropped, not
    treated as a fresh insert. WARN logged inside build_amend_delete_effects.
    """
    view = _helper_instance()
    commands = [
        {
            "command_type": "perform",
            "section_key": "_charges_ad_hoc",
            "data": {"cpt_code": "99213"},
            "display": "x",
        },
    ]
    view.request = SimpleNamespace(body=json.dumps({"note_uuid": "note-uuid-abc", "commands": commands}))
    result = view.post_delete_existing_commands()

    assert result[0].status_code == HTTPStatus.OK
    payload = json.loads(result[0].content)
    assert payload["attempted"] == []


def test_delete_existing_commands_missing_note_uuid() -> None:
    view = _helper_instance()
    view.request = SimpleNamespace(body=json.dumps({"commands": []}))
    result = view.post_delete_existing_commands()

    assert result[0].status_code == HTTPStatus.BAD_REQUEST
    assert "note_uuid" in json.loads(result[0].content)["error"]


def test_carry_forward_background_missing_condition_id() -> None:
    """Missing or empty condition_id returns 400. Without a condition_id the
    helper has nothing to scope by; surface the error explicitly rather than
    silently returning null (which would mask a frontend bug)."""
    view = _helper_instance()
    view.request = SimpleNamespace(body=json.dumps({"note_uuid": "5899e7bf-5ecb-4399-aceb-0e233bd4a8f0"}))
    result = view.post_carry_forward_background()

    assert result[0].status_code == HTTPStatus.BAD_REQUEST
    assert "condition_id" in json.loads(result[0].content)["error"]


def test_carry_forward_background_invalid_json() -> None:
    """Non-JSON body returns 400 — same shape as every other POST endpoint."""
    view = _helper_instance()
    view.request = SimpleNamespace(body="not-json")
    result = view.post_carry_forward_background()

    assert result[0].status_code == HTTPStatus.BAD_REQUEST
    assert "Invalid JSON" in json.loads(result[0].content)["error"]


@patch("hyperscribe.scribe.api.session_view.Note")
def test_carry_forward_background_note_not_found(mock_note: MagicMock) -> None:
    """If the auth helper passes but the select_related lookup raises (e.g.
    malformed UUID that reached the SQL layer, or a race where the note was
    deleted between auth and lookup), return 404 rather than 500.

    Note: in normal flow, ``_authorize_edit`` short-circuits with 404 first.
    This test specifically pins the defensive try/except inside the endpoint.
    """
    from canvas_sdk.v1.data.note import Note as RealNote

    mock_note.objects.select_related.return_value.get.side_effect = RealNote.DoesNotExist
    mock_note.DoesNotExist = RealNote.DoesNotExist

    view = _helper_instance()
    view.request = SimpleNamespace(
        body=json.dumps({"note_uuid": "5899e7bf-5ecb-4399-aceb-0e233bd4a8f0", "condition_id": "cond-1"})
    )
    result = view.post_carry_forward_background()

    assert result[0].status_code == HTTPStatus.NOT_FOUND


@pytest.mark.no_authorize_bypass
@patch("hyperscribe.scribe.api.session_view.Helper.editable_note", return_value=True)
@patch("hyperscribe.scribe.api.session_view.Note")
def test_carry_forward_background_unauthorized(mock_note: MagicMock, _editable: MagicMock) -> None:
    """The real auth helper (no bypass): a request from a staff who is NOT the
    note's provider returns 403. Pins that the new endpoint is gated identically
    to every other mutating endpoint (defense in depth — the endpoint is
    technically read-only, but it leaks ``has a prior assessment``-shaped
    metadata about another provider's patient if left open)."""
    mock_note.objects.values.return_value.get.return_value = {"dbid": 42, "provider__id": "other-staff"}

    view = _helper_instance(staff_id="staff-key-abc")
    view.request = SimpleNamespace(
        headers={"canvas-logged-in-user-id": "staff-key-abc"},
        body=json.dumps({"note_uuid": "5899e7bf-5ecb-4399-aceb-0e233bd4a8f0", "condition_id": "cond-1"}),
    )
    result = view.post_carry_forward_background()

    assert result[0].status_code == HTTPStatus.FORBIDDEN


def test_delete_existing_commands_invalid_json() -> None:
    view = _helper_instance()
    view.request = SimpleNamespace(body="not-json")
    result = view.post_delete_existing_commands()

    assert result[0].status_code == HTTPStatus.BAD_REQUEST
    assert "Invalid JSON" in json.loads(result[0].content)["error"]


@patch("hyperscribe.scribe.contacts.science_http")
def test_search_imaging_exception_log_does_not_leak_query_or_url(
    mock_science_http: MagicMock, caplog: pytest.LogCaptureFixture
) -> None:
    """A failed /search-imaging upstream call must not log the typed query
    or the full request URL. The provider's query string can carry patient
    identifiers (HIPAA); only the exception class name is allowed in the log."""
    secret_query = "MaryJaneDoeSecretPatientName"
    mock_science_http.get_json.side_effect = RuntimeError(
        f"HTTPError 500 for url /parse-templates/imaging-reports/?query={secret_query}&limit=25"
    )
    view = _helper_instance()
    view.request = SimpleNamespace(query_params={"query": secret_query})

    with caplog.at_level("ERROR"):
        result = view.get_search_imaging()

    assert result[0].status_code == HTTPStatus.OK
    assert json.loads(result[0].content) == {"results": []}
    for record in caplog.records:
        assert secret_query not in record.getMessage()
        assert "/parse-templates/imaging-reports/" not in record.getMessage()
        assert "query=" not in record.getMessage()
    assert any("RuntimeError" in record.getMessage() for record in caplog.records)


@patch("hyperscribe.scribe.contacts.science_http")
def test_search_imaging_url_encodes_query(mock_science_http: MagicMock) -> None:
    """Special characters in the typed imaging query must be URL-encoded so
    the upstream science request stays well-formed (no & / = injection)."""
    mock_science_http.get_json.return_value.json.return_value = {"results": []}
    view = _helper_instance()
    view.request = SimpleNamespace(query_params={"query": "MRI & CT"})

    view.get_search_imaging()

    called_url = mock_science_http.get_json.call_args[0][0]
    assert "query=MRI+%26+CT" in called_url or "query=MRI%20%26%20CT" in called_url


# --- NABLA_TEMPLATE_PATH + PSYCH_TEMPLATE_NEAR_MISS audit telemetry ----------
# Brigade observability: emit on every generate_note call so we can track
# how often the psychiatry path fires vs. operator templates that LOOK like
# psychiatry but don't exact-match the gating set (and would silently route
# to the generic Nabla template).


@patch("hyperscribe.scribe.contacts.resolve_zip_codes", return_value=[])
@patch("hyperscribe.scribe.api.session_view.annotate_duplicates")
@patch("hyperscribe.scribe.api.session_view.suggest_diagnoses")
@patch("hyperscribe.scribe.api.session_view.recommend_commands")
@patch("hyperscribe.scribe.api.session_view.audit_event")
@patch("hyperscribe.scribe.api.session_view.ScribeSummary")
@patch("hyperscribe.scribe.api.session_view.ScribeTranscript")
@patch("hyperscribe.scribe.api.session_view.Note")
@patch("hyperscribe.scribe.api.session_view.get_cache")
@patch("hyperscribe.scribe.api.session_view.get_backend_from_secrets")
def test_nabla_template_path_audit_emitted_on_every_generate(
    get_backend: MagicMock,
    mock_get_cache: MagicMock,
    mock_note: MagicMock,
    mock_transcript: MagicMock,
    _mock_summary: MagicMock,
    mock_audit: MagicMock,
    mock_recommend: MagicMock,
    mock_suggest: MagicMock,
    _mock_annotate: MagicMock,
    _mock_zip: MagicMock,
) -> None:
    """Every post_generate_summary call emits exactly one NABLA_TEMPLATE_PATH audit event."""
    cache = _mock_cache()
    mock_get_cache.return_value = cache
    mock_note.objects.values_list.return_value.get.return_value = 100
    mock_transcript.objects.filter.return_value.values.return_value.first.return_value = {
        "items": [{"text": "hi", "speaker": "patient"}],
        "finalized": True,
    }
    mock_backend = MagicMock()
    mock_backend.generate_note.return_value = ClinicalNote(title="Note", sections=[])
    mock_backend.generate_normalized_data.return_value = NormalizedData(conditions=[], observations=[])
    get_backend.return_value = mock_backend
    mock_recommend.return_value = []
    mock_suggest.return_value = {}

    view = _helper_instance()
    view.secrets["AnthropicAPIKey"] = "test-key"
    view.request = SimpleNamespace(
        body=json.dumps({"note_id": "100", "note_uuid": "100", "selected_template_name": "Psychiatry"}),
    )
    view.post_generate_summary()

    audit_calls = [(c.args[1], c.args[2] if len(c.args) > 2 else {}) for c in mock_audit.call_args_list]
    path_calls = [payload for event_type, payload in audit_calls if event_type == "NABLA_TEMPLATE_PATH"]
    assert len(path_calls) == 1, f"expected exactly one NABLA_TEMPLATE_PATH, got: {audit_calls}"
    assert path_calls[0] == {"is_psychiatry": True, "template": "Psychiatry"}


@patch("hyperscribe.scribe.contacts.resolve_zip_codes", return_value=[])
@patch("hyperscribe.scribe.api.session_view.annotate_duplicates")
@patch("hyperscribe.scribe.api.session_view.suggest_diagnoses")
@patch("hyperscribe.scribe.api.session_view.recommend_commands")
@patch("hyperscribe.scribe.api.session_view.audit_event")
@patch("hyperscribe.scribe.api.session_view.ScribeSummary")
@patch("hyperscribe.scribe.api.session_view.ScribeTranscript")
@patch("hyperscribe.scribe.api.session_view.Note")
@patch("hyperscribe.scribe.api.session_view.get_cache")
@patch("hyperscribe.scribe.api.session_view.get_backend_from_secrets")
def test_nabla_template_path_audit_records_generic_branch(
    get_backend: MagicMock,
    mock_get_cache: MagicMock,
    mock_note: MagicMock,
    mock_transcript: MagicMock,
    _mock_summary: MagicMock,
    mock_audit: MagicMock,
    mock_recommend: MagicMock,
    mock_suggest: MagicMock,
    _mock_annotate: MagicMock,
    _mock_zip: MagicMock,
) -> None:
    """A non-psych template name records is_psychiatry=False on NABLA_TEMPLATE_PATH."""
    cache = _mock_cache()
    mock_get_cache.return_value = cache
    mock_note.objects.values_list.return_value.get.return_value = 101
    mock_transcript.objects.filter.return_value.values.return_value.first.return_value = {
        "items": [{"text": "hi", "speaker": "patient"}],
        "finalized": True,
    }
    mock_backend = MagicMock()
    mock_backend.generate_note.return_value = ClinicalNote(title="Note", sections=[])
    mock_backend.generate_normalized_data.return_value = NormalizedData(conditions=[], observations=[])
    get_backend.return_value = mock_backend
    mock_recommend.return_value = []
    mock_suggest.return_value = {}

    view = _helper_instance()
    view.secrets["AnthropicAPIKey"] = "test-key"
    view.request = SimpleNamespace(
        body=json.dumps({"note_id": "101", "note_uuid": "101", "selected_template_name": "Subsequent Visit"}),
    )
    view.post_generate_summary()

    audit_calls = [(c.args[1], c.args[2] if len(c.args) > 2 else {}) for c in mock_audit.call_args_list]
    path_calls = [payload for event_type, payload in audit_calls if event_type == "NABLA_TEMPLATE_PATH"]
    assert path_calls == [{"is_psychiatry": False, "template": "Subsequent Visit"}]


@patch("hyperscribe.scribe.contacts.resolve_zip_codes", return_value=[])
@patch("hyperscribe.scribe.api.session_view.annotate_duplicates")
@patch("hyperscribe.scribe.api.session_view.suggest_diagnoses")
@patch("hyperscribe.scribe.api.session_view.recommend_commands")
@patch("hyperscribe.scribe.api.session_view.audit_event")
@patch("hyperscribe.scribe.api.session_view.ScribeSummary")
@patch("hyperscribe.scribe.api.session_view.ScribeTranscript")
@patch("hyperscribe.scribe.api.session_view.Note")
@patch("hyperscribe.scribe.api.session_view.get_cache")
@patch("hyperscribe.scribe.api.session_view.get_backend_from_secrets")
def test_near_miss_audit_fires_on_psych_lookalike_templates(
    get_backend: MagicMock,
    mock_get_cache: MagicMock,
    mock_note: MagicMock,
    mock_transcript: MagicMock,
    _mock_summary: MagicMock,
    mock_audit: MagicMock,
    mock_recommend: MagicMock,
    mock_suggest: MagicMock,
    _mock_annotate: MagicMock,
    _mock_zip: MagicMock,
) -> None:
    """A psych-lookalike template name ("Psychiatry Follow-up") triggers the NEAR_MISS audit event."""
    cache = _mock_cache()
    mock_get_cache.return_value = cache
    mock_note.objects.values_list.return_value.get.return_value = 102
    mock_transcript.objects.filter.return_value.values.return_value.first.return_value = {
        "items": [{"text": "hi", "speaker": "patient"}],
        "finalized": True,
    }
    mock_backend = MagicMock()
    mock_backend.generate_note.return_value = ClinicalNote(title="Note", sections=[])
    mock_backend.generate_normalized_data.return_value = NormalizedData(conditions=[], observations=[])
    get_backend.return_value = mock_backend
    mock_recommend.return_value = []
    mock_suggest.return_value = {}

    view = _helper_instance()
    view.secrets["AnthropicAPIKey"] = "test-key"
    view.request = SimpleNamespace(
        body=json.dumps({"note_id": "102", "note_uuid": "102", "selected_template_name": "Psychiatry Follow-up"}),
    )
    view.post_generate_summary()

    audit_calls = [(c.args[1], c.args[2] if len(c.args) > 2 else {}) for c in mock_audit.call_args_list]
    near_miss_calls = [payload for event_type, payload in audit_calls if event_type == "PSYCH_TEMPLATE_NEAR_MISS"]
    assert near_miss_calls == [{"visit_template_name": "Psychiatry Follow-up"}]
    # NABLA_TEMPLATE_PATH still records is_psychiatry=False because the exact gate failed.
    path_calls = [payload for event_type, payload in audit_calls if event_type == "NABLA_TEMPLATE_PATH"]
    assert path_calls == [{"is_psychiatry": False, "template": "Psychiatry Follow-up"}]


@patch("hyperscribe.scribe.contacts.resolve_zip_codes", return_value=[])
@patch("hyperscribe.scribe.api.session_view.annotate_duplicates")
@patch("hyperscribe.scribe.api.session_view.suggest_diagnoses")
@patch("hyperscribe.scribe.api.session_view.recommend_commands")
@patch("hyperscribe.scribe.api.session_view.audit_event")
@patch("hyperscribe.scribe.api.session_view.ScribeSummary")
@patch("hyperscribe.scribe.api.session_view.ScribeTranscript")
@patch("hyperscribe.scribe.api.session_view.Note")
@patch("hyperscribe.scribe.api.session_view.get_cache")
@patch("hyperscribe.scribe.api.session_view.get_backend_from_secrets")
def test_near_miss_audit_silent_on_clean_match(
    get_backend: MagicMock,
    mock_get_cache: MagicMock,
    mock_note: MagicMock,
    mock_transcript: MagicMock,
    _mock_summary: MagicMock,
    mock_audit: MagicMock,
    mock_recommend: MagicMock,
    mock_suggest: MagicMock,
    _mock_annotate: MagicMock,
    _mock_zip: MagicMock,
) -> None:
    """Exact-match 'Psychiatry' does NOT trigger NEAR_MISS — the gate itself fires instead."""
    cache = _mock_cache()
    mock_get_cache.return_value = cache
    mock_note.objects.values_list.return_value.get.return_value = 103
    mock_transcript.objects.filter.return_value.values.return_value.first.return_value = {
        "items": [{"text": "hi", "speaker": "patient"}],
        "finalized": True,
    }
    mock_backend = MagicMock()
    mock_backend.generate_note.return_value = ClinicalNote(title="Note", sections=[])
    mock_backend.generate_normalized_data.return_value = NormalizedData(conditions=[], observations=[])
    get_backend.return_value = mock_backend
    mock_recommend.return_value = []
    mock_suggest.return_value = {}

    view = _helper_instance()
    view.secrets["AnthropicAPIKey"] = "test-key"
    view.request = SimpleNamespace(
        body=json.dumps({"note_id": "103", "note_uuid": "103", "selected_template_name": "Psychiatry"}),
    )
    view.post_generate_summary()

    audit_event_types = [c.args[1] for c in mock_audit.call_args_list]
    assert "PSYCH_TEMPLATE_NEAR_MISS" not in audit_event_types


@patch("hyperscribe.scribe.contacts.resolve_zip_codes", return_value=[])
@patch("hyperscribe.scribe.api.session_view.annotate_duplicates")
@patch("hyperscribe.scribe.api.session_view.suggest_diagnoses")
@patch("hyperscribe.scribe.api.session_view.recommend_commands")
@patch("hyperscribe.scribe.api.session_view.audit_event")
@patch("hyperscribe.scribe.api.session_view.ScribeSummary")
@patch("hyperscribe.scribe.api.session_view.ScribeTranscript")
@patch("hyperscribe.scribe.api.session_view.Note")
@patch("hyperscribe.scribe.api.session_view.get_cache")
@patch("hyperscribe.scribe.api.session_view.get_backend_from_secrets")
def test_near_miss_audit_silent_on_non_psych(
    get_backend: MagicMock,
    mock_get_cache: MagicMock,
    mock_note: MagicMock,
    mock_transcript: MagicMock,
    _mock_summary: MagicMock,
    mock_audit: MagicMock,
    mock_recommend: MagicMock,
    mock_suggest: MagicMock,
    _mock_annotate: MagicMock,
    _mock_zip: MagicMock,
) -> None:
    """A non-psych template name (no 'psych' substring) does NOT trigger NEAR_MISS."""
    cache = _mock_cache()
    mock_get_cache.return_value = cache
    mock_note.objects.values_list.return_value.get.return_value = 104
    mock_transcript.objects.filter.return_value.values.return_value.first.return_value = {
        "items": [{"text": "hi", "speaker": "patient"}],
        "finalized": True,
    }
    mock_backend = MagicMock()
    mock_backend.generate_note.return_value = ClinicalNote(title="Note", sections=[])
    mock_backend.generate_normalized_data.return_value = NormalizedData(conditions=[], observations=[])
    get_backend.return_value = mock_backend
    mock_recommend.return_value = []
    mock_suggest.return_value = {}

    view = _helper_instance()
    view.secrets["AnthropicAPIKey"] = "test-key"
    view.request = SimpleNamespace(
        body=json.dumps({"note_id": "104", "note_uuid": "104", "selected_template_name": "Subsequent Visit"}),
    )
    view.post_generate_summary()

    audit_event_types = [c.args[1] for c in mock_audit.call_args_list]
    assert "PSYCH_TEMPLATE_NEAR_MISS" not in audit_event_types


@patch("hyperscribe.scribe.api.session_view.audit_event")
@patch("hyperscribe.scribe.api.session_view.ScribeTranscript")
@patch("hyperscribe.scribe.api.session_view.Note")
@patch("hyperscribe.scribe.api.session_view.get_backend_from_secrets")
def test_post_generate_note_emits_nabla_template_path(
    get_backend: MagicMock,
    mock_note: MagicMock,
    mock_transcript: MagicMock,
    mock_audit: MagicMock,
) -> None:
    """The raw /generate-note endpoint also emits NABLA_TEMPLATE_PATH on every call.

    Symmetric with post_generate_summary so Brigade observability covers
    both code paths that hit Nabla. Without this, removing or inlining the
    audit call in post_generate_note would silently lose telemetry on the
    raw endpoint path.
    """
    mock_note.objects.values_list.return_value.get.return_value = 105
    mock_transcript.objects.filter.return_value.values.return_value.first.return_value = {
        "items": [{"text": "hi", "speaker": "patient"}],
        "finalized": True,
    }
    mock_backend = MagicMock()
    mock_backend.generate_note.return_value = ClinicalNote(title="Note", sections=[])
    get_backend.return_value = mock_backend

    view = _helper_instance()
    view.request = SimpleNamespace(
        body=json.dumps({"note_id": "105", "note_uuid": "105", "selected_template_name": "Psychiatry"}),
    )
    view.post_generate_note()

    audit_calls = [(c.args[1], c.args[2] if len(c.args) > 2 else {}) for c in mock_audit.call_args_list]
    path_calls = [payload for event_type, payload in audit_calls if event_type == "NABLA_TEMPLATE_PATH"]
    assert path_calls == [{"is_psychiatry": True, "template": "Psychiatry"}]


@patch("hyperscribe.scribe.api.session_view.audit_event")
@patch("hyperscribe.scribe.api.session_view.ScribeTranscript")
@patch("hyperscribe.scribe.api.session_view.Note")
@patch("hyperscribe.scribe.api.session_view.get_backend_from_secrets")
def test_post_generate_note_near_miss_audit(
    get_backend: MagicMock,
    mock_note: MagicMock,
    mock_transcript: MagicMock,
    mock_audit: MagicMock,
) -> None:
    """The raw /generate-note endpoint also fires PSYCH_TEMPLATE_NEAR_MISS for lookalike templates."""
    mock_note.objects.values_list.return_value.get.return_value = 106
    mock_transcript.objects.filter.return_value.values.return_value.first.return_value = {
        "items": [{"text": "hi", "speaker": "patient"}],
        "finalized": True,
    }
    mock_backend = MagicMock()
    mock_backend.generate_note.return_value = ClinicalNote(title="Note", sections=[])
    get_backend.return_value = mock_backend

    view = _helper_instance()
    view.request = SimpleNamespace(
        body=json.dumps({"note_id": "106", "note_uuid": "106", "selected_template_name": "psychiatry consult"}),
    )
    view.post_generate_note()

    audit_calls = [(c.args[1], c.args[2] if len(c.args) > 2 else {}) for c in mock_audit.call_args_list]
    near_miss_calls = [payload for event_type, payload in audit_calls if event_type == "PSYCH_TEMPLATE_NEAR_MISS"]
    assert near_miss_calls == [{"visit_template_name": "psychiatry consult"}]


# --- KOALA-4800: verification banner count correctness ---


@patch("hyperscribe.scribe.api.session_view.Note")
@patch("hyperscribe.scribe.api.session_view.audit_event")
@patch("hyperscribe.scribe.api.session_view.Command")
def test_verify_commands_dedups_duplicate_command_uuids(
    mock_command: MagicMock, mock_audit: MagicMock, mock_note: MagicMock
) -> None:
    """KOALA-4800: the banner count is ``len(verified) + len(failed)``. The
    pre-fix frontend concatenated ``addNowAttemptedRef.current + data.attempted``
    (+ amend entries), which could list the same logical command twice — often
    with the command_type in different casing ('medicalHistory' vs
    'medical_history') because the re-stamp missed. Passing a uuid more than once
    must NOT inflate the total: each distinct command_uuid is counted at most
    once.
    """
    mock_command.objects.filter.return_value.values.return_value = [
        {"id": "u1", "anchor_object_type": "X", "anchor_object_dbid": 42},
    ]

    mock_note.objects.only.return_value.filter.return_value.first.return_value.body = [
        {"type": "command_node", "attrs": {"id": u}} for u in ("uuid-verified", "uuid-failed", "u1", "u2")
    ]
    view = _helper_instance()
    attempted = [
        {"command_uuid": "u1", "command_type": "medicalHistory", "display": "PMH: asthma"},
        {"command_uuid": "u1", "command_type": "medical_history", "display": "PMH: asthma"},
    ]
    view.request = SimpleNamespace(body=json.dumps({"note_uuid": "note-1", "attempted": attempted}))
    result = view.post_verify_commands()

    assert result[0].status_code == HTTPStatus.OK
    data = json.loads(result[0].content)
    assert len(data["verified"]) == 1, "duplicate command_uuid must be counted once"
    assert len(data["failed"]) == 0
    assert len(data["verified"]) + len(data["failed"]) == 1


@patch("hyperscribe.scribe.api.session_view.Note")
@patch("hyperscribe.scribe.api.session_view.audit_event")
@patch("hyperscribe.scribe.api.session_view.Command")
def test_verify_commands_drops_entries_without_command_uuid(
    mock_command: MagicMock, mock_audit: MagicMock, mock_note: MagicMock
) -> None:
    """KOALA-4800: attempted entries with an empty or missing ``command_uuid``
    must be dropped, not counted. A missing key would previously raise KeyError
    when building the ``uuids`` list; an empty string would resolve to a phantom
    ``not_found``. Only the entry with a real uuid is counted.
    """
    mock_command.objects.filter.return_value.values.return_value = [
        {"id": "u1", "anchor_object_type": "X", "anchor_object_dbid": 42},
    ]

    mock_note.objects.only.return_value.filter.return_value.first.return_value.body = [
        {"type": "command_node", "attrs": {"id": u}} for u in ("uuid-verified", "uuid-failed", "u1", "u2")
    ]
    view = _helper_instance()
    attempted = [
        {"command_uuid": "u1", "command_type": "hpi", "display": "Back pain"},
        {"command_uuid": "", "command_type": "plan", "display": "empty uuid"},
        {"command_type": "ros", "display": "missing uuid key"},
    ]
    view.request = SimpleNamespace(body=json.dumps({"note_uuid": "note-1", "attempted": attempted}))
    result = view.post_verify_commands()

    assert result[0].status_code == HTTPStatus.OK
    data = json.loads(result[0].content)
    assert len(data["verified"]) == 1
    assert len(data["failed"]) == 0
    assert len(data["verified"]) + len(data["failed"]) == 1


def _verify(attempted: list[dict[str, Any]], rows: list[dict[str, Any]], body: Any) -> dict[str, Any]:
    with (
        patch("hyperscribe.scribe.api.session_view.audit_event"),
        patch("hyperscribe.scribe.api.session_view.Command") as mock_command,
        patch("hyperscribe.scribe.api.session_view.Note") as mock_note,
    ):
        mock_command.objects.filter.return_value.values.return_value = rows
        mock_note.objects.only.return_value.filter.return_value.first.return_value.body = body
        view = _helper_instance()
        view.request = SimpleNamespace(body=json.dumps({"note_uuid": "note-1", "attempted": attempted}))
        return dict(json.loads(view.post_verify_commands()[0].content))


def test_verify_commands_flags_a_command_missing_from_the_note_body() -> None:
    """A later note save can overwrite the body with a stale copy: the command row and
    its anchor still exist, but the note opens blank. That must not report verified."""
    attempted = [
        {"command_uuid": "u-kept", "command_type": "hpi"},
        {"command_uuid": "u-wiped", "command_type": "refer"},
    ]
    rows = [
        {"id": "u-kept", "anchor_object_type": "X", "anchor_object_dbid": 1, "state": "committed"},
        {"id": "u-wiped", "anchor_object_type": "X", "anchor_object_dbid": 2, "state": "committed"},
    ]
    data = _verify(attempted, rows, [{"type": "command_node", "attrs": {"id": "u-kept"}}])

    assert [v["command_uuid"] for v in data["verified"]] == ["u-kept"]
    assert data["failed"] == [{"command_uuid": "u-wiped", "command_type": "refer", "reason": "not_in_body"}]


def test_verify_commands_does_not_expect_a_removed_command_in_the_body() -> None:
    attempted = [{"command_uuid": "u-removed", "command_type": "hpi"}]
    rows = [{"id": "u-removed", "anchor_object_type": "X", "anchor_object_dbid": 1, "state": "entered_in_error"}]
    data = _verify(attempted, rows, [])

    assert [v["command_uuid"] for v in data["verified"]] == ["u-removed"]
    assert data["failed"] == []


def test_summary_js_canonicalizes_command_type_in_restamp_uuidmap() -> None:
    """KOALA-4800: the re-stamp ``uuidMap`` that reconciles attempted commands to
    local rows must key command_type through ``canonicalCommandType()`` on BOTH
    the build and the lookup side. Backend parser attrs are camelCase for the
    history families ('medicalHistory' / 'surgicalHistory' / 'familyHistory')
    while local proposals are snake_case ('medical_history'); a raw-string key
    never matched, leaving those commands unstamped with stale uuids that the
    verification banner then counted as phantom ``not_found``. Structural pin
    (this repo has no JS test framework).
    """
    from pathlib import Path

    summary_js = Path(__file__).resolve().parents[4] / "hyperscribe" / "scribe" / "static" / "summary.js"
    src = summary_js.read_text()

    assert "function canonicalCommandType(" in src, (
        "summary.js is missing the canonicalCommandType() normalizer. Without it "
        "the uuidMap re-stamp keys command_type raw, so camelCase parser attrs "
        "('medicalHistory') never match snake_case local rows ('medical_history')."
    )
    assert "uuidMap.set(`${canonicalCommandType(a.command_type)}:" in src, (
        "The uuidMap BUILD side must canonicalize command_type "
        "(uuidMap.set(`${canonicalCommandType(a.command_type)}:...))."
    )
    assert "`${canonicalCommandType(cmd.command_type)}:" in src, (
        "The uuidMap LOOKUP side for commands must canonicalize command_type."
    )
    assert "`${canonicalCommandType(rec.command_type)}:" in src, (
        "The uuidMap LOOKUP side for recommendations must canonicalize command_type."
    )
    assert "uuidMap.set(`${a.command_type}:" not in src, (
        "Found the raw-string uuidMap key (regression). The re-stamp must key "
        "command_type through canonicalCommandType on both sides."
    )


def test_summary_js_verify_attempted_rebuilt_from_restamped_local_commands() -> None:
    """KOALA-4800: the post-approve /verify-commands request must be built from
    the re-stamped local command set (``updatedCommands`` /
    ``updatedRecommendations``) — the same source of truth the
    auto-verify-on-load effect uses — and deduped by command_uuid, NOT from the
    concat of ``addNowAttemptedRef.current + data.attempted + amendVerifyEntries``
    which could carry a stale/duplicate uuid and inflate the banner count.
    Structural pin.
    """
    from pathlib import Path

    summary_js = Path(__file__).resolve().parents[4] / "hyperscribe" / "scribe" / "static" / "summary.js"
    src = summary_js.read_text()

    assert "KOALA_4800_VERIFY_FROM_RESTAMPED_LOCAL" in src, (
        "summary.js is missing the KOALA_4800_VERIFY_FROM_RESTAMPED_LOCAL marker "
        "on the post-approve verify attempted-set construction."
    )
    assert "...updatedCommands.filter(c => c.command_uuid && !isFromNoteCommand(c))" in src, (
        "The verify attempted set must be rebuilt from re-stamped local commands (excluding from_the_note commands)."
    )
    assert "...updatedRecommendations.filter(c => c.command_uuid)" in src, (
        "The verify attempted set must include re-stamped local recommendations."
    )
    assert "seenVerifyUuids" in src, (
        "The rebuilt verify attempted set must dedup by command_uuid (seenVerifyUuids guard)."
    )
    assert "[...addNowAttemptedRef.current, ...(data.attempted || []), ...amendVerifyEntries]" not in src, (
        "Found the old concat-based allAttempted (regression). Rebuild from the "
        "re-stamped local command set instead so phantom uuids can't inflate the "
        "verification count."
    )


def test_summary_js_verification_banner_success_count_uses_verified() -> None:
    """KOALA-4800 (D2): the VerificationSummary success headline must report
    ``result.verified.length`` — the trustworthy count of commands confirmed on
    the note — rather than ``verified + failed``, so a stray/phantom
    ``not_found`` can never inflate the displayed 'N command(s) inserted' number.
    Structural pin.
    """
    from pathlib import Path

    summary_js = Path(__file__).resolve().parents[4] / "hyperscribe" / "scribe" / "static" / "summary.js"
    src = summary_js.read_text()

    assert "`All ${result.verified.length} command(s) inserted successfully`" in src, (
        "The success headline must use result.verified.length (the confirmed count), not verified+failed."
    )
    assert "`All ${total} command(s) inserted successfully`" not in src, (
        "Found the old verified+failed success count (regression). Use "
        "result.verified.length so phantom failures can't inflate the count."
    )


def test_summary_js_verify_entry_display_falls_back_to_condition_name() -> None:
    """KOALA-4800 (banner label): an assess with an empty ``display`` — a
    diagnose flipped to assess, or an empty-narrative assess — must still show
    its condition in the verification banner instead of a bare "assess". Both
    verify attempted-set builders (the post-approve rebuild AND the
    auto-verify-on-load effect) must run each command through
    ``verifyEntryDisplay()``, which falls back to icd10_display / condition text.
    Structural pin.
    """
    from pathlib import Path

    summary_js = Path(__file__).resolve().parents[4] / "hyperscribe" / "scribe" / "static" / "summary.js"
    src = summary_js.read_text()

    assert "function verifyEntryDisplay(" in src, (
        "summary.js is missing the verifyEntryDisplay() helper — the verification "
        "banner would show a bare 'assess' for empty-display commands."
    )
    assert src.count("display: verifyEntryDisplay(c).slice(0, 80)") >= 2, (
        "Both verify attempted builders (post-approve rebuild and "
        "auto-verify-on-load) must derive the label via verifyEntryDisplay()."
    )
    assert "c.data?.icd10_display" in src, "verifyEntryDisplay must fall back to icd10_display for flipped assess rows."
    assert "c.data?.condition?.text" in src, (
        "verifyEntryDisplay must fall back to the condition text for synced assess rows."
    )


def test_summary_js_verify_count_excludes_from_note_commands() -> None:
    """KOALA-4800: commands added directly on the note (they sync into the Scribe
    as ADDITIONAL COMMANDS / from_the_note cards) were NOT inserted by the Scribe
    and must be excluded from the "N command(s) inserted" verification count —
    otherwise adding a command on the note inflates the count by one. Both verify
    attempted builders (post-approve rebuild and auto-verify-on-load) must filter
    out from_the_note commands via isFromNoteCommand(). Structural pin.
    """
    from pathlib import Path

    summary_js = Path(__file__).resolve().parents[4] / "hyperscribe" / "scribe" / "static" / "summary.js"
    src = summary_js.read_text()

    assert "function isFromNoteCommand(" in src, (
        "summary.js is missing the isFromNoteCommand() helper — note-added "
        "(from_the_note) commands would inflate the verification count."
    )
    assert src.count("c.command_uuid && !isFromNoteCommand(c)") >= 2, (
        "Both verify attempted builders (post-approve rebuild and "
        "auto-verify-on-load) must exclude from_the_note commands from the count."
    )
    assert "c.section_key === FROM_THE_NOTE_SECTION" in src, (
        "isFromNoteCommand must recognize the from_the_note section key."
    )


# --- /generate-summary MEDS_PRN_TRANSCRIPT telemetry (KOALA-6644) -------------------
#
# The PRN drop was completely invisible: no error, no log line, no audit row. These pin
# the counter that makes it observable, and keep it silent on the happy path.


def _prn_summary_view(mock_note: MagicMock, mock_transcript: MagicMock, mock_get_cache: MagicMock, text: str) -> Any:
    """Wire /generate-summary with a one-item transcript containing ``text``."""
    mock_get_cache.return_value = _mock_cache()
    mock_note.objects.values_list.return_value.get.return_value = 91
    mock_transcript.objects.filter.return_value.values.return_value.first.return_value = {
        "items": [{"text": text, "speaker": "doctor", "start_offset_ms": 0, "end_offset_ms": 5000}],
        "finalized": True,
    }
    view = _helper_instance()
    view.secrets["AnthropicAPIKey"] = "test-key"
    view.request = SimpleNamespace(body=json.dumps({"note_id": "91", "note_uuid": "91"}))
    return view


def _plain_backend() -> MagicMock:
    """A backend returning a note with no vitals and no normalized data."""
    backend = MagicMock()
    backend.generate_note.return_value = ClinicalNote(
        title="Note", sections=[NoteSection(key="plan", title="Plan", text="continue")]
    )
    backend.generate_normalized_data.return_value = NormalizedData(conditions=[], observations=[])
    return backend


def _prn_audit_payloads(mock_audit: MagicMock) -> list[dict[str, Any]]:
    """Extract MEDS_PRN_TRANSCRIPT payloads from the audit_event mock."""
    calls = [(c.args[1], c.args[2] if len(c.args) > 2 else {}) for c in mock_audit.call_args_list]
    return [payload for event_type, payload in calls if event_type == "MEDS_PRN_TRANSCRIPT"]


@patch("hyperscribe.scribe.api.session_view._note_provider_id", return_value="")
@patch("hyperscribe.scribe.api.session_view.prefill_assess_backgrounds_for_proposals")
@patch("hyperscribe.scribe.api.session_view.resolve_zip_codes", return_value=[])
@patch("hyperscribe.scribe.api.session_view.annotate_duplicates")
@patch("hyperscribe.scribe.api.session_view.suggest_diagnoses")
@patch("hyperscribe.scribe.api.session_view.recommend_commands")
@patch("hyperscribe.scribe.api.session_view.audit_event")
@patch("hyperscribe.scribe.api.session_view.ScribeSummary")
@patch("hyperscribe.scribe.api.session_view.ScribeTranscript")
@patch("hyperscribe.scribe.api.session_view.Note")
@patch("hyperscribe.scribe.api.session_view.get_cache")
@patch("hyperscribe.scribe.api.session_view.get_backend_from_secrets")
def test_generate_summary_records_recovered_prn_count(
    get_backend: MagicMock,
    mock_get_cache: MagicMock,
    mock_note: MagicMock,
    mock_transcript: MagicMock,
    _mock_summary: MagicMock,
    mock_audit: MagicMock,
    mock_recommend: MagicMock,
    mock_suggest: MagicMock,
    _mock_annotate: MagicMock,
    _mock_zip: MagicMock,
    _mock_prefill: MagicMock,
    _mock_provider: MagicMock,
) -> None:
    """An as-needed mention plus a transcript-recovered proposal is counted."""
    get_backend.return_value = _plain_backend()
    mock_suggest.return_value = {}
    mock_recommend.return_value = [
        CommandProposal(
            command_type="medication_statement",
            display="Lorazepam 0.5 mg",
            data={"medication_text": "Lorazepam 0.5 mg", "sig": "as needed"},
            from_transcript=True,
        ),
        CommandProposal(
            command_type="medication_statement",
            display="Lisinopril 10 mg",
            data={"medication_text": "Lisinopril 10 mg", "sig": "daily"},
        ),
    ]

    view = _prn_summary_view(
        mock_note, mock_transcript, mock_get_cache, "lorazepam 0.5 mg every four hours as needed for anxiety"
    )
    view.post_generate_summary()

    payloads = _prn_audit_payloads(mock_audit)
    assert len(payloads) == 1, f"expected one MEDS_PRN_TRANSCRIPT event, got {mock_audit.call_args_list}"
    assert payloads[0] == {"prn_mentions": 1, "recovered_from_transcript": 1}


@patch("hyperscribe.scribe.api.session_view._note_provider_id", return_value="")
@patch("hyperscribe.scribe.api.session_view.prefill_assess_backgrounds_for_proposals")
@patch("hyperscribe.scribe.api.session_view.resolve_zip_codes", return_value=[])
@patch("hyperscribe.scribe.api.session_view.annotate_duplicates")
@patch("hyperscribe.scribe.api.session_view.suggest_diagnoses")
@patch("hyperscribe.scribe.api.session_view.recommend_commands")
@patch("hyperscribe.scribe.api.session_view.audit_event")
@patch("hyperscribe.scribe.api.session_view.ScribeSummary")
@patch("hyperscribe.scribe.api.session_view.ScribeTranscript")
@patch("hyperscribe.scribe.api.session_view.Note")
@patch("hyperscribe.scribe.api.session_view.get_cache")
@patch("hyperscribe.scribe.api.session_view.get_backend_from_secrets")
def test_generate_summary_records_prn_mention_with_no_recovery(
    get_backend: MagicMock,
    mock_get_cache: MagicMock,
    mock_note: MagicMock,
    mock_transcript: MagicMock,
    _mock_summary: MagicMock,
    mock_audit: MagicMock,
    mock_recommend: MagicMock,
    mock_suggest: MagicMock,
    _mock_annotate: MagicMock,
    _mock_zip: MagicMock,
    _mock_prefill: MagicMock,
    _mock_provider: MagicMock,
) -> None:
    """Mentions with zero recoveries still emit — this is the remaining-silent-drop signal.

    It is the case a later remediation sweep needs to select on, so it must be recorded
    rather than inferred from absence.
    """
    get_backend.return_value = _plain_backend()
    mock_suggest.return_value = {}
    mock_recommend.return_value = []

    view = _prn_summary_view(mock_note, mock_transcript, mock_get_cache, "take ibuprofen as needed for pain")
    view.post_generate_summary()

    payloads = _prn_audit_payloads(mock_audit)
    assert len(payloads) == 1
    assert payloads[0] == {"prn_mentions": 1, "recovered_from_transcript": 0}


@patch("hyperscribe.scribe.api.session_view._note_provider_id", return_value="")
@patch("hyperscribe.scribe.api.session_view.prefill_assess_backgrounds_for_proposals")
@patch("hyperscribe.scribe.api.session_view.resolve_zip_codes", return_value=[])
@patch("hyperscribe.scribe.api.session_view.annotate_duplicates")
@patch("hyperscribe.scribe.api.session_view.suggest_diagnoses")
@patch("hyperscribe.scribe.api.session_view.recommend_commands")
@patch("hyperscribe.scribe.api.session_view.audit_event")
@patch("hyperscribe.scribe.api.session_view.ScribeSummary")
@patch("hyperscribe.scribe.api.session_view.ScribeTranscript")
@patch("hyperscribe.scribe.api.session_view.Note")
@patch("hyperscribe.scribe.api.session_view.get_cache")
@patch("hyperscribe.scribe.api.session_view.get_backend_from_secrets")
def test_generate_summary_silent_when_no_prn_language(
    get_backend: MagicMock,
    mock_get_cache: MagicMock,
    mock_note: MagicMock,
    mock_transcript: MagicMock,
    _mock_summary: MagicMock,
    mock_audit: MagicMock,
    mock_recommend: MagicMock,
    mock_suggest: MagicMock,
    _mock_annotate: MagicMock,
    _mock_zip: MagicMock,
    _mock_prefill: MagicMock,
    _mock_provider: MagicMock,
) -> None:
    """No as-needed phrasing means no event, keeping the audit log signal-dense."""
    get_backend.return_value = _plain_backend()
    mock_suggest.return_value = {}
    mock_recommend.return_value = []

    view = _prn_summary_view(mock_note, mock_transcript, mock_get_cache, "blood pressure is stable today")
    view.post_generate_summary()

    assert _prn_audit_payloads(mock_audit) == []


def _brace_body(src: str, decl: str) -> str:
    """Return `decl` plus its balanced `{...}` body, for pinning code inside one function."""
    start = src.find(decl)
    assert start != -1, f"Expected `{decl}` in the source."
    depth = 0
    for i in range(start + len(decl) - 1, len(src)):
        if src[i] == "{":
            depth += 1
        elif src[i] == "}":
            depth -= 1
            if depth == 0:
                return src[start : i + 1]
    raise AssertionError(f"Could not find the closing brace for `{decl}`.")


def test_auto_verify_latch_is_set_on_delivery_not_on_attempt() -> None:
    """KOALA-5631: the load-time auto-verify latch must only be set once a response arrives.

    Setting ``autoVerifiedRef.current = true`` before the fetch strands verification for
    the rest of the session, because neither failure path ever retries:

      * the ``catch`` logs and returns with the latch still set, so a timeout, a 500, or
        a non-JSON body permanently suppresses load-time verification;
      * a run cancelled by a ``commands`` / ``recommendations`` dep change discards its
        response at the ``if (cancelled) return;`` above, and the re-run bails on the latch.

    Either way a note with genuinely failed command insertions shows no banner at all.
    Latching on delivery keeps the run-once guarantee for the case it was added for (a
    clean verify is silent, so ``verificationResult`` stays null and cannot guard) while
    leaving a transient failure retryable, which is what the pre-latch code did.

    Brace-extract the ``verify`` body rather than matching the whole file: there is a
    second ``if (cancelled) return;`` in ``summary.js`` outside this effect.
    """
    body = _brace_body(_static_source("summary.js"), "async function verify() {")

    assert "autoVerifiedRef.current = true" in body, (
        "The load-time auto-verify must latch somewhere inside `verify()`. Without a "
        "latch it re-POSTs /verify-commands on every syncNoteCommands cycle, because a "
        "clean verify no longer sets `verificationResult`."
    )
    cancel_guard = body.find("if (cancelled) return;")
    assert cancel_guard != -1, "Expected the `if (cancelled) return;` guard inside `verify()`."
    assert cancel_guard < body.find("autoVerifiedRef.current = true"), (
        "`autoVerifiedRef.current = true` must come AFTER `if (cancelled) return;` so the "
        "latch is set on DELIVERY, not on attempt. Moving it before the fetch (or above "
        "this guard) means a transient error or a mid-flight dep change silently kills "
        "load-time verification for the session and real insertion failures never surface."
    )


def test_soap_group_raw_section_text_guards_work_as_a_pair() -> None:
    """KOALA-5631: both duplicate-suppression guards have to stay.

    ``showHistoryText`` gates on ``!coveredKeys.has(key)`` so a key whose content is
    already rendered inside a review card does not also print a raw, uneditable copy
    below it. That guard only reaches ``current_medications`` and ``allergies``. The
    other covered keys are dropped earlier by the section-level early return, because
    ``social_history`` and ``past_obstetric_history`` are in the server's
    ``_HISTORY_REVIEW_KEYS`` but absent from ``HISTORY_SECTION_KEYS``, and
    ``immunizations`` is absent from ``DEDICATED_SECTION_KEYS``.

    Deleting the early return on the theory that ``showHistoryText`` now covers those
    keys resurrects the duplicate for all three, so pin both.
    """
    src = _static_source("soap-group.js")

    assert "const showHistoryText = s.text && !coveredKeys.has(key)" in src, (
        "The raw-section-text fallback must skip ANY key a review command covers, not "
        "just the three in HISTORY_SECTION_KEYS. Narrowing it back reprints a stale "
        "uneditable copy of current_medications and allergies below their card."
    )
    assert "if (coveredKeys.has(key) && !hasRecsForKey" in src, (
        "The section-level early return for covered keys must stay. It is what drops "
        "social_history, past_obstetric_history, and immunizations, none of which reach "
        "the showHistoryText guard above. It is load-bearing, not redundant with it."
    )


# --- lab AOE secret gate ---


@patch("hyperscribe.scribe.api.session_view.resolve_zip_codes", return_value=[])
@patch("hyperscribe.scribe.api.session_view.recommend_commands", return_value=[])
def test_recommend_commands_lab_aoe_off_when_secret_unset(
    mock_recommend: MagicMock,
    _mock_zip: MagicMock,
) -> None:
    view = _helper_instance()
    view.secrets["AnthropicAPIKey"] = "test-key"
    view.request = SimpleNamespace(body=json.dumps({"note": {"title": "Note", "sections": []}}))

    view.post_recommend_commands()

    assert mock_recommend.call_args.kwargs["aoe_enabled"] is False


@patch("hyperscribe.scribe.api.session_view.resolve_zip_codes", return_value=[])
@patch("hyperscribe.scribe.api.session_view.recommend_commands", return_value=[])
def test_recommend_commands_lab_aoe_on_when_secret_set(
    mock_recommend: MagicMock,
    _mock_zip: MagicMock,
) -> None:
    view = _helper_instance()
    view.secrets["AnthropicAPIKey"] = "test-key"
    view.secrets["ScribeLabAoeEnabled"] = "true"
    view.request = SimpleNamespace(body=json.dumps({"note": {"title": "Note", "sections": []}}))

    view.post_recommend_commands()

    assert mock_recommend.call_args.kwargs["aoe_enabled"] is True


# --- lab recommendations secret gate ---


@patch("hyperscribe.scribe.api.session_view.resolve_zip_codes", return_value=[])
@patch("hyperscribe.scribe.api.session_view.recommend_commands", return_value=[])
def test_recommend_commands_labs_off_when_secret_unset(
    mock_recommend: MagicMock,
    _mock_zip: MagicMock,
) -> None:
    view = _helper_instance()
    view.secrets["AnthropicAPIKey"] = "test-key"
    view.request = SimpleNamespace(body=json.dumps({"note": {"title": "Note", "sections": []}}))

    view.post_recommend_commands()

    assert mock_recommend.call_args.kwargs["labs_enabled"] is False


@patch("hyperscribe.scribe.api.session_view.resolve_zip_codes", return_value=[])
@patch("hyperscribe.scribe.api.session_view.recommend_commands", return_value=[])
def test_recommend_commands_labs_on_when_secret_set(
    mock_recommend: MagicMock,
    _mock_zip: MagicMock,
) -> None:
    view = _helper_instance()
    view.secrets["AnthropicAPIKey"] = "test-key"
    view.secrets["ScribeLabRecommendationsEnabled"] = "yes"
    view.request = SimpleNamespace(body=json.dumps({"note": {"title": "Note", "sections": []}}))

    view.post_recommend_commands()

    assert mock_recommend.call_args.kwargs["labs_enabled"] is True


def test_summary_js_offers_record_again_and_manual_when_generate_fails() -> None:
    """A failed Generate must leave the provider a way out: record again (reset the
    finished recording and start a new one) or switch to manual.

    Structural-static pin, like the other summary.js pins in this module.
    """
    from pathlib import Path

    static = Path(__file__).resolve().parents[4] / "hyperscribe" / "scribe" / "static"
    summary_src = (static / "summary.js").read_text()
    hook_src = (static / "recording-hook.js").read_text()

    start = summary_src.index('<div class="summary-generate-banner">')
    banner = summary_src[start : summary_src.index("</div>", start)]
    assert "${error && html`" in banner
    assert 'data-action="record-again" onClick=${handleRecordAgain}' in banner
    assert 'data-action="switch-to-manual"' in banner
    assert "setError(null); handleStartManual();" in banner

    handler = summary_src[summary_src.index("const handleRecordAgain") : summary_src.index("const handleStartManual")]
    assert handler.index("recording.resetRecording()") < handler.index("recording.startRecording()")

    reset = hook_src[hook_src.index("const resetRecording") : hook_src.index("const startRecording")]
    assert "setFinalized(false)" in reset
    assert "entriesRef.current = []" in reset
    assert "saveTranscriptToCache()" in reset
    assert "resetRecording," in hook_src[hook_src.rindex("return {") :]


def test_summary_js_offers_resume_recording_when_recording_is_too_short() -> None:
    """When retrying Generate can't help (empty or too-short recording), the provider can
    resume the same recording: the transcript so far is kept and marked unfinished again.

    Structural-static pin, like the other summary.js pins in this module.
    """
    from pathlib import Path

    static = Path(__file__).resolve().parents[4] / "hyperscribe" / "scribe" / "static"
    summary_src = (static / "summary.js").read_text()
    hook_src = (static / "recording-hook.js").read_text()

    start = summary_src.index('<div class="summary-generate-banner">')
    banner = summary_src[start : summary_src.index('data-action="record-again"', start)]
    assert "${error && !generateRetryable && html`" in banner
    assert 'data-action="resume-recording" onClick=${handleResumeRecording}' in banner

    handler = summary_src[
        summary_src.index("const handleResumeRecording") : summary_src.index("const handleStartManual")
    ]
    assert "recording.continueRecording()" in handler
    assert "resetRecording" not in handler

    cont = hook_src[hook_src.index("const continueRecording") : hook_src.index("const finishRecording")]
    assert "setFinalized(false)" in cont
    assert "entriesRef.current = []" not in cont
    assert cont.index("saveTranscriptToCache()") < cont.index("resumeRecording()")
    assert "continueRecording," in hook_src[hook_src.rindex("return {") :]
