from unittest.mock import MagicMock, patch

from canvas_sdk.events import EventType
from canvas_sdk.handlers.base import BaseHandler

from hyperscribe.scribe.handlers.note_state import NoteStateHandler

MODULE = "hyperscribe.scribe.handlers.note_state"


def _compute(state: str, *, has_scribe: bool = True) -> list:
    event = MagicMock()
    event.target.id = "state-event-id"
    with (
        patch(f"{MODULE}.NoteStateChangeEvent") as mock_event,
        patch(f"{MODULE}.ScribeTranscript") as mock_transcript,
        patch(f"{MODULE}.ScribeSummary") as mock_summary,
        patch(f"{MODULE}.Broadcast") as mock_broadcast,
    ):
        state_event = mock_event.objects.select_related.return_value.get.return_value
        state_event.state = state
        state_event.note.dbid = 42
        state_event.note.id = "note-uuid"
        mock_transcript.objects.filter.return_value.exists.return_value = has_scribe
        mock_summary.objects.filter.return_value.exists.return_value = False
        mock_broadcast.return_value.apply.return_value = "effect"
        result = NoteStateHandler(event, {}).compute()
        messages = [c.kwargs["message"] for c in mock_broadcast.call_args_list]
    return [result, messages]


def test_class() -> None:
    assert issubclass(NoteStateHandler, BaseHandler)
    assert NoteStateHandler.RESPONDS_TO == [EventType.Name(EventType.NOTE_STATE_CHANGE_EVENT_CREATED)]


def test_unlocking_a_signed_note_is_an_amend() -> None:
    result, messages = _compute("ULK")
    assert result == ["effect"]
    assert messages == [
        {"type": "NOTE_STATE_CHANGED", "note_id": "note-uuid", "state": "ULK", "editable": True, "amend": True}
    ]


def test_pushing_charges_is_editable_but_not_an_amend() -> None:
    # Sign pushes charges first; when the lock is then blocked, the approval must stay.
    _, messages = _compute("PSH")
    assert messages[0]["editable"] is True
    assert messages[0]["amend"] is False


def test_locking_is_neither_editable_nor_an_amend() -> None:
    _, messages = _compute("LKD")
    assert messages[0]["editable"] is False
    assert messages[0]["amend"] is False


def test_notes_without_scribe_are_ignored() -> None:
    result, messages = _compute("ULK", has_scribe=False)
    assert result == []
    assert messages == []
