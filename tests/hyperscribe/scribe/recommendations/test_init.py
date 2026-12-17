from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from hyperscribe.scribe.backend.models import ClinicalNote, CommandProposal, NoteSection
from hyperscribe.scribe.recommendations import (
    imaging_recommendations_enabled,
    prescription_dispense_enabled,
    questionnaire_fill_enabled,
    lab_aoe_enabled,
    lab_recommendations_enabled,
    make_llm_client,
    prescription_dispense_enabled,
    recommend_commands,
)
from hyperscribe.scribe.recommendations.schemas import AllergyRecommendationList


def _make_note() -> ClinicalNote:
    return ClinicalNote(
        title="Test Note",
        sections=[
            NoteSection(key="current_medications", title="Current Medications", text="- Lisinopril 10mg daily"),
            NoteSection(key="allergies", title="Allergies", text="Penicillin (rash)"),
        ],
    )


@patch("hyperscribe.scribe.recommendations.LlmAnthropic")
def test_recommend_commands_calls_all_recommenders(mock_llm_cls: MagicMock) -> None:
    mock_client = MagicMock()
    mock_llm_cls.return_value = mock_client

    med_proposal = CommandProposal(
        command_type="medication_statement",
        display="Lisinopril 10mg",
        data={"medication_text": "Lisinopril 10mg"},
        section_key="_recommended",
    )
    allergy_proposal = CommandProposal(
        command_type="allergy",
        display="Penicillin",
        data={"allergy_text": "Penicillin"},
        section_key="_recommended",
    )

    rx_proposal = CommandProposal(
        command_type="prescribe",
        display="Sumatriptan 50mg",
        data={"fdb_code": "99999", "medication_text": "Sumatriptan 50mg"},
        section_key="_recommended",
    )

    with (
        patch(
            "hyperscribe.scribe.recommendations.MedicationRecommender.recommend",
            return_value=[med_proposal],
        ) as mock_med,
        patch(
            "hyperscribe.scribe.recommendations.AllergyRecommender.recommend",
            return_value=[allergy_proposal],
        ) as mock_allergy,
        patch(
            "hyperscribe.scribe.recommendations.PrescriptionRecommender.recommend",
            return_value=[rx_proposal],
        ) as mock_rx,
        patch("hyperscribe.scribe.recommendations.ReferRecommender.recommend", return_value=[]),
        patch("hyperscribe.scribe.recommendations.LabRecommender.recommend", return_value=[]),
        patch("hyperscribe.scribe.recommendations.TaskRecommender.recommend", return_value=[]),
    ):
        note = _make_note()
        proposals = recommend_commands(note, "test-api-key")

    assert len(proposals) == 3
    assert proposals[0].command_type == "medication_statement"
    assert proposals[1].command_type == "allergy"
    assert proposals[2].command_type == "prescribe"
    mock_med.assert_called_once_with(note, mock_client, transcript=None)
    mock_allergy.assert_called_once_with(note, mock_client, transcript=None)
    mock_rx.assert_called_once_with(note, mock_client, transcript=None)


@patch("hyperscribe.scribe.recommendations.LlmAnthropic")
def test_recommend_commands_creates_client_with_settings(mock_llm_cls: MagicMock) -> None:
    mock_llm_cls.return_value = MagicMock()

    with (
        patch("hyperscribe.scribe.recommendations.MedicationRecommender.recommend", return_value=[]),
        patch("hyperscribe.scribe.recommendations.AllergyRecommender.recommend", return_value=[]),
        patch("hyperscribe.scribe.recommendations.PrescriptionRecommender.recommend", return_value=[]),
        patch("hyperscribe.scribe.recommendations.ReferRecommender.recommend", return_value=[]),
        patch("hyperscribe.scribe.recommendations.LabRecommender.recommend", return_value=[]),
        patch("hyperscribe.scribe.recommendations.TaskRecommender.recommend", return_value=[]),
    ):
        recommend_commands(_make_note(), "my-api-key")

    # Each recommender gets its own client instance; labs are off by default, so five
    assert mock_llm_cls.call_count == 5
    for call in mock_llm_cls.call_args_list:
        settings = call.args[0]
        assert settings.api_key == "my-api-key"
        assert settings.structured_outputs is True
        assert settings.to_dict() == {
            "model": "claude-sonnet-5-5",
            "max_tokens": 8192,
            "output_config": {"effort": "low"},
        }


def test_make_llm_client_schema_request_uses_structured_outputs() -> None:
    """Claude Sonnet 5.5 rejects sampling parameters and a forced tool_choice with a 400."""
    client = make_llm_client("my-api-key")
    client.set_system_prompt(["system"])
    client.set_user_prompt(["user"])
    client.set_schema(AllergyRecommendationList)

    body = client.to_dict()

    assert body["model"] == "claude-sonnet-5-5"
    assert "temperature" not in body
    assert "tool_choice" not in body
    assert "tools" not in body
    assert body["output_config"]["effort"] == "low"
    assert body["output_config"]["format"]["type"] == "json_schema"


@patch("hyperscribe.scribe.recommendations.LlmAnthropic")
def test_recommend_commands_handles_recommender_exception(mock_llm_cls: MagicMock) -> None:
    mock_llm_cls.return_value = MagicMock()

    allergy_proposal = CommandProposal(
        command_type="allergy",
        display="Penicillin",
        data={"allergy_text": "Penicillin"},
        section_key="_recommended",
    )

    with (
        patch(
            "hyperscribe.scribe.recommendations.MedicationRecommender.recommend",
            side_effect=Exception("Unexpected error"),
        ),
        patch(
            "hyperscribe.scribe.recommendations.AllergyRecommender.recommend",
            return_value=[allergy_proposal],
        ),
        patch(
            "hyperscribe.scribe.recommendations.PrescriptionRecommender.recommend",
            return_value=[],
        ),
        patch("hyperscribe.scribe.recommendations.ReferRecommender.recommend", return_value=[]),
        patch("hyperscribe.scribe.recommendations.LabRecommender.recommend", return_value=[]),
        patch("hyperscribe.scribe.recommendations.TaskRecommender.recommend", return_value=[]),
    ):
        proposals = recommend_commands(_make_note(), "test-api-key")

    # Medication recommender failed but allergy recommender still returns results
    assert len(proposals) == 1
    assert proposals[0].command_type == "allergy"


@pytest.mark.parametrize(
    "allowlist, provider_id, expected",
    [
        (None, "abc", True),  # unset -> all users (fail-open)
        ("", "abc", True),  # blank -> all
        ("   ", "abc", True),  # whitespace-only -> all
        ("abc", "abc", True),  # listed
        ("abc, def", "def", True),  # listed (comma + space tokenized)
        ("abc,def", "xyz", False),  # not listed
        ("abc", None, False),  # non-blank list but no provider -> off
        ("abc", "ABC", False),  # exact match (case-sensitive), consistent with other staffer secrets
    ],
)
def test_prescription_dispense_enabled(allowlist: str | None, provider_id: str | None, expected: bool) -> None:
    assert prescription_dispense_enabled(allowlist, provider_id) is expected


@patch("hyperscribe.scribe.recommendations.LlmAnthropic")
@patch("hyperscribe.scribe.recommendations.PrescriptionRecommender")
def test_recommend_commands_threads_dispense_flag(mock_rx_cls: MagicMock, mock_llm_cls: MagicMock) -> None:
    mock_llm_cls.return_value = MagicMock()
    mock_rx_cls.return_value.recommend.return_value = []
    with (
        patch("hyperscribe.scribe.recommendations.MedicationRecommender.recommend", return_value=[]),
        patch("hyperscribe.scribe.recommendations.AllergyRecommender.recommend", return_value=[]),
        patch("hyperscribe.scribe.recommendations.ReferRecommender.recommend", return_value=[]),
        patch("hyperscribe.scribe.recommendations.LabRecommender.recommend", return_value=[]),
        patch("hyperscribe.scribe.recommendations.TaskRecommender.recommend", return_value=[]),
    ):
        recommend_commands(_make_note(), "k", dispense_engine_enabled=False)
    mock_rx_cls.assert_called_once_with(dispense_engine_enabled=False)


@patch("hyperscribe.scribe.recommendations.LlmAnthropic")
def test_recommend_commands_empty_note(mock_llm_cls: MagicMock) -> None:
    mock_llm_cls.return_value = MagicMock()

    with (
        patch("hyperscribe.scribe.recommendations.MedicationRecommender.recommend", return_value=[]),
        patch("hyperscribe.scribe.recommendations.AllergyRecommender.recommend", return_value=[]),
        patch("hyperscribe.scribe.recommendations.PrescriptionRecommender.recommend", return_value=[]),
        patch("hyperscribe.scribe.recommendations.ReferRecommender.recommend", return_value=[]),
        patch("hyperscribe.scribe.recommendations.LabRecommender.recommend", return_value=[]),
        patch("hyperscribe.scribe.recommendations.TaskRecommender.recommend", return_value=[]),
    ):
        note = ClinicalNote(title="Empty", sections=[])
        proposals = recommend_commands(note, "test-api-key")

    assert proposals == []


def test_questionnaire_fill_enabled_matches_the_dispense_gate() -> None:
    """Same tokenize-and-match rule as the other scribe staffer secrets, including the
    deliberate fail-open on a blank allowlist."""
    assert questionnaire_fill_enabled("", "staff-1") is True
    assert questionnaire_fill_enabled(None, "staff-1") is True
    assert questionnaire_fill_enabled("staff1, staff2", "staff1") is True
    assert questionnaire_fill_enabled("staff1, staff2", "staff3") is False
    assert questionnaire_fill_enabled("staff1", None) is False


@pytest.mark.parametrize(
    "raw,expected",
    [
        (None, False),
        ("", False),
        ("   ", False),
        ("false", False),
        ("no", False),
        ("0", False),
        ("off", False),
        ("maybe", False),
        ("yes", True),
        ("Y", True),
        ("1", True),
        ("true", True),
        ("TRUE", True),
        (" on ", True),
    ],
)
def test_lab_aoe_enabled(raw: str | None, expected: bool) -> None:
    """Fail-closed, and accept both boolean-secret conventions used in this repo."""
    assert lab_aoe_enabled(raw) is expected


@patch("hyperscribe.scribe.recommendations.LlmAnthropic")
@patch("hyperscribe.scribe.recommendations.LabRecommender")
def test_recommend_commands_aoe_off_by_default(mock_lab_cls: MagicMock, mock_llm_cls: MagicMock) -> None:
    mock_llm_cls.return_value = MagicMock()
    mock_lab_cls.return_value.recommend.return_value = []
    with (
        patch("hyperscribe.scribe.recommendations.MedicationRecommender.recommend", return_value=[]),
        patch("hyperscribe.scribe.recommendations.AllergyRecommender.recommend", return_value=[]),
        patch("hyperscribe.scribe.recommendations.PrescriptionRecommender.recommend", return_value=[]),
        patch("hyperscribe.scribe.recommendations.ReferRecommender.recommend", return_value=[]),
        patch("hyperscribe.scribe.recommendations.TaskRecommender.recommend", return_value=[]),
    ):
        recommend_commands(_make_note(), "k", labs_enabled=True)
    mock_lab_cls.assert_called_once_with(aoe_enabled=False)


@pytest.mark.parametrize("enabled", [False, True])
@patch("hyperscribe.scribe.recommendations.LlmAnthropic")
@patch("hyperscribe.scribe.recommendations.ImagingRecommender")
def test_recommend_commands_imaging_gated(mock_imaging_cls: MagicMock, mock_llm_cls: MagicMock, enabled: bool) -> None:
    mock_imaging_cls.return_value.recommend.return_value = []
    with (
        patch("hyperscribe.scribe.recommendations.MedicationRecommender.recommend", return_value=[]),
        patch("hyperscribe.scribe.recommendations.AllergyRecommender.recommend", return_value=[]),
        patch("hyperscribe.scribe.recommendations.PrescriptionRecommender.recommend", return_value=[]),
        patch("hyperscribe.scribe.recommendations.ReferRecommender.recommend", return_value=[]),
        patch("hyperscribe.scribe.recommendations.TaskRecommender.recommend", return_value=[]),
    ):
        recommend_commands(_make_note(), "k", zip_codes=["12345"], imaging_enabled=enabled)
    if enabled:
        mock_imaging_cls.assert_called_once_with(zip_codes=["12345"])
    else:
        mock_imaging_cls.assert_not_called()


@pytest.mark.parametrize("raw,expected", [(None, False), ("", False), ("no", False), ("yes", True), ("true", True)])
def test_imaging_recommendations_enabled(raw: str | None, expected: bool) -> None:
    assert imaging_recommendations_enabled(raw) is expected


@patch("hyperscribe.scribe.recommendations.LlmAnthropic")
@patch("hyperscribe.scribe.recommendations.LabRecommender")
def test_recommend_commands_threads_aoe_flag(mock_lab_cls: MagicMock, mock_llm_cls: MagicMock) -> None:
    mock_llm_cls.return_value = MagicMock()
    mock_lab_cls.return_value.recommend.return_value = []
    with (
        patch("hyperscribe.scribe.recommendations.MedicationRecommender.recommend", return_value=[]),
        patch("hyperscribe.scribe.recommendations.AllergyRecommender.recommend", return_value=[]),
        patch("hyperscribe.scribe.recommendations.PrescriptionRecommender.recommend", return_value=[]),
        patch("hyperscribe.scribe.recommendations.ReferRecommender.recommend", return_value=[]),
        patch("hyperscribe.scribe.recommendations.TaskRecommender.recommend", return_value=[]),
    ):
        recommend_commands(_make_note(), "k", aoe_enabled=True, labs_enabled=True)
    mock_lab_cls.assert_called_once_with(aoe_enabled=True)


@pytest.mark.parametrize(
    "raw,expected",
    [
        (None, False),
        ("", False),
        ("   ", False),
        ("false", False),
        ("no", False),
        ("0", False),
        ("off", False),
        ("maybe", False),
        ("yes", True),
        ("Y", True),
        ("1", True),
        ("true", True),
        ("TRUE", True),
        (" on ", True),
    ],
)
def test_lab_recommendations_enabled(raw: str | None, expected: bool) -> None:
    """Fail-closed: an instance only gets lab recommendations once someone turns them on."""
    assert lab_recommendations_enabled(raw) is expected


@patch("hyperscribe.scribe.recommendations.LlmAnthropic")
@patch("hyperscribe.scribe.recommendations.LabRecommender")
def test_recommend_commands_skips_labs_by_default(mock_lab_cls: MagicMock, mock_llm_cls: MagicMock) -> None:
    mock_llm_cls.return_value = MagicMock()
    with (
        patch("hyperscribe.scribe.recommendations.MedicationRecommender.recommend", return_value=[]),
        patch("hyperscribe.scribe.recommendations.AllergyRecommender.recommend", return_value=[]),
        patch("hyperscribe.scribe.recommendations.PrescriptionRecommender.recommend", return_value=[]),
        patch("hyperscribe.scribe.recommendations.ReferRecommender.recommend", return_value=[]),
        patch("hyperscribe.scribe.recommendations.TaskRecommender.recommend", return_value=[]),
    ):
        recommend_commands(_make_note(), "k", aoe_enabled=True)
    mock_lab_cls.assert_not_called()


@patch("hyperscribe.scribe.recommendations.LlmAnthropic")
def test_recommend_commands_returns_lab_proposals_when_enabled(mock_llm_cls: MagicMock) -> None:
    mock_llm_cls.return_value = MagicMock()
    lab_proposal = CommandProposal(
        command_type="lab_order",
        display="CBC",
        data={"lab_partner": "p1", "tests_order_codes": ["001"]},
        section_key="_recommended",
    )
    with (
        patch("hyperscribe.scribe.recommendations.MedicationRecommender.recommend", return_value=[]),
        patch("hyperscribe.scribe.recommendations.AllergyRecommender.recommend", return_value=[]),
        patch("hyperscribe.scribe.recommendations.PrescriptionRecommender.recommend", return_value=[]),
        patch("hyperscribe.scribe.recommendations.ReferRecommender.recommend", return_value=[]),
        patch("hyperscribe.scribe.recommendations.LabRecommender.recommend", return_value=[lab_proposal]),
        patch("hyperscribe.scribe.recommendations.TaskRecommender.recommend", return_value=[]),
    ):
        on = recommend_commands(_make_note(), "k", labs_enabled=True)
        off = recommend_commands(_make_note(), "k")
    assert [p.command_type for p in on] == ["lab_order"]
    assert off == []
