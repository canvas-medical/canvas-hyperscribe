from __future__ import annotations

import json
from http import HTTPStatus
from unittest.mock import MagicMock, patch

from canvas_sdk.clients.llms.structures import LlmResponse, LlmTokens

from hyperscribe.scribe.backend.models import ClinicalNote, NoteSection, Transcript, TranscriptItem
from hyperscribe.scribe.recommendations.imaging import ImagingRecommender, _queries
from hyperscribe.scribe.recommendations.schemas import ImagingRecommendation

_PLAN = [NoteSection(key="plan", title="Plan", text="Order a 3 view KUB X-ray at Valley Imaging.")]
_NOTE = ClinicalNote(title="t", sections=_PLAN)
_CENTER = {"name": "Valley Imaging", "description": "", "data": {"first_name": "Valley Imaging", "last_name": ""}}
_KUB_3 = {"value": "74021", "display": "XRAY, abdomen; 3 or more views (CPT: 74021)"}
_ENEMA = {"value": "74270", "display": "XRAY, colon; contrast (eg, barium) enema, with or w/o KUB (CPT: 74270)"}
_UNSPECIFIED = {"value": "TBD", "display": "Unspecified imaging study (CPT: TBD)"}


def _response(body: dict, code: HTTPStatus = HTTPStatus.OK) -> LlmResponse:
    return LlmResponse(code=code, response=json.dumps(body), tokens=LlmTokens(prompt=1, generated=1))


def _client(orders: list[dict], *choices: int, code: HTTPStatus = HTTPStatus.OK) -> MagicMock:
    """First request extracts the orders; each later one picks a catalog entry."""
    client = MagicMock()
    client.request.side_effect = [_response({"orders": orders}, code)] + [_response({"choice": c}) for c in choices]
    return client


def _order(**overrides: object) -> dict:
    return {"study": "KUB X-ray, 3 views", "keywords": "xray abdomen, abdomen", "facility": None} | overrides


def _catalog(query: str) -> list[dict[str, str]]:
    """Matches like the catalog: every word of the query must be in the entry."""
    entries = [_ENEMA, _KUB_3, _UNSPECIFIED]
    return [e for e in entries if all(w in e["display"].lower() for w in query.split())]


@patch("hyperscribe.scribe.recommendations.imaging.search_imaging_centers", return_value=[_CENTER])
@patch("hyperscribe.scribe.recommendations.imaging.search_imaging_codes", side_effect=_catalog)
def test_queues_the_entry_the_model_picks_with_named_facility(codes: MagicMock, centers: MagicMock) -> None:
    client = _client([_order(facility="Valley Imaging", urgent=True, indication="Flank pain")], 1, 1)

    proposals = ImagingRecommender(zip_codes=["12345"]).recommend(_NOTE, client)

    assert len(proposals) == 1
    p = proposals[0]
    assert p.command_type == "imaging_order"
    assert p.section_key == "_recommended"
    assert p.display == _KUB_3["display"]
    assert p.data["image_code"] == "74021"
    assert p.data["additional_details"] == "KUB X-ray, 3 views"
    assert p.data["service_provider"] == _CENTER["data"]
    assert p.data["service_provider_name"] == "Valley Imaging"
    assert p.data["comment"] is None
    assert p.data["priority"] == "Urgent"
    assert p.data["indication"] == "Flank pain"
    centers.assert_called_once_with("Valley Imaging", ["12345"])
    # the pick sees every candidate, numbered, and the study as ordered
    pick_prompt = client.set_user_prompt.call_args_list[-2].args[0][0]
    assert "Ordered study: KUB X-ray, 3 views" in pick_prompt
    assert f"1. {_KUB_3['display']}" in pick_prompt
    assert f"2. {_ENEMA['display']}" in pick_prompt


@patch("hyperscribe.scribe.recommendations.imaging.search_imaging_centers", return_value=[])
@patch("hyperscribe.scribe.recommendations.imaging.search_imaging_codes", side_effect=_catalog)
def test_no_same_study_falls_back_to_unspecified(codes: MagicMock, centers: MagicMock) -> None:
    """Sharing words with a barium enema doesn't make it the KUB that was ordered."""
    client = _client([_order(facility="Lakeside Radiology")], 0)

    p = ImagingRecommender().recommend(_NOTE, client)[0]

    assert p.data["image_code"] == "TBD"
    assert p.data["image_display"] == _UNSPECIFIED["display"]
    assert p.display == "KUB X-ray, 3 views"
    assert p.data["additional_details"] == "KUB X-ray, 3 views"
    assert p.data["service_provider"] is None
    assert p.data["comment"] == "Requested facility: Lakeside Radiology"
    assert p.data["priority"] == "Routine"


@patch("hyperscribe.scribe.recommendations.imaging.search_imaging_centers")
@patch("hyperscribe.scribe.recommendations.imaging.search_imaging_codes", return_value=[])
def test_nothing_found_and_no_unspecified_entry_stays_uncoded(codes: MagicMock, centers: MagicMock) -> None:
    client = _client([_order()])

    p = ImagingRecommender().recommend(_NOTE, client)[0]

    assert p.data["image_code"] is None
    assert p.display == "KUB X-ray, 3 views"
    centers.assert_not_called()
    # no candidates: no pick request
    assert client.request.call_count == 1


@patch("hyperscribe.scribe.recommendations.imaging.search_imaging_centers", return_value=[])
@patch("hyperscribe.scribe.recommendations.imaging.search_imaging_codes", side_effect=_catalog)
def test_out_of_range_or_failed_pick_falls_back_to_unspecified(codes: MagicMock, centers: MagicMock) -> None:
    client = _client([_order(), _order(study="KUB X-ray, 2 views")], 9)
    client.request.side_effect = list(client.request.side_effect) + [_response({}, HTTPStatus.INTERNAL_SERVER_ERROR)]

    proposals = ImagingRecommender().recommend(_NOTE, client)

    assert [p.data["image_code"] for p in proposals] == ["TBD", "TBD"]


def test_queries_use_catalog_spelling_then_single_words() -> None:
    order = ImagingRecommendation(study="Right knee X-ray, 2 views", keywords="knee radiograph, knee")
    assert _queries(order) == ["knee xray 2", "knee xray", "knee", "xray"]


def test_no_relevant_sections_skips_llm() -> None:
    client = MagicMock()
    note = ClinicalNote(title="t", sections=[NoteSection(key="subjective", title="S", text="KUB X-ray")])
    assert ImagingRecommender().recommend(note, client) == []
    client.request.assert_not_called()


def test_llm_error_returns_nothing() -> None:
    client = _client([_order()], code=HTTPStatus.INTERNAL_SERVER_ERROR)
    assert ImagingRecommender().recommend(_NOTE, client) == []


@patch("hyperscribe.scribe.recommendations.imaging.search_imaging_codes")
def test_blank_study_is_skipped(codes: MagicMock) -> None:
    client = _client([_order(study="  ")])
    assert ImagingRecommender().recommend(_NOTE, client) == []
    codes.assert_not_called()


_INFUSION = {"name": "Infusion Center TBD Radiology", "description": "", "data": {"first_name": "Infusion Center"}}
_WOMENS = {
    "name": "Central California Women's Facility TBD Radiology",
    "description": "",
    "data": {"first_name": "Central California Women's Facility"},
}


def _directory(query: str, _zips: object) -> list[dict]:
    """Matches like the directory: every word of the query must be in the entry."""
    asked = set(query.lower().split())
    return [c for c in (_WOMENS, _INFUSION) if asked <= set(c["name"].lower().replace("'", " ").split())]


@patch("hyperscribe.scribe.recommendations.imaging.search_imaging_centers", side_effect=_directory)
@patch("hyperscribe.scribe.recommendations.imaging.search_imaging_codes", return_value=[])
def test_garbled_facility_is_found_by_its_distinctive_words_and_picked(codes: MagicMock, centers: MagicMock) -> None:
    """Words out of order and an extra word find nothing on the full name; 'infusion' alone does."""
    client = _client([_order(facility="TBD radiology facility infusion center")], 1)

    p = ImagingRecommender(zip_codes=["12345"]).recommend(_NOTE, client)[0]

    assert [c.args[0] for c in centers.call_args_list] == ["TBD radiology facility infusion center", "infusion"]
    assert "1. Infusion Center TBD Radiology" in client.set_user_prompt.call_args_list[-1].args[0][0]
    assert p.data["service_provider_name"] == "Infusion Center TBD Radiology"
    assert p.data["comment"] == "Requested facility: TBD radiology facility infusion center"


@patch("hyperscribe.scribe.recommendations.imaging.search_imaging_centers", side_effect=_directory)
@patch("hyperscribe.scribe.recommendations.imaging.search_imaging_codes", return_value=[])
def test_no_center_picked_leaves_it_blank_with_the_name_as_said(codes: MagicMock, centers: MagicMock) -> None:
    client = _client([_order(facility="Women's infusion radiology")], 0)

    p = ImagingRecommender().recommend(_NOTE, client)[0]

    assert p.data["service_provider"] is None
    assert p.data["comment"] == "Requested facility: Women's infusion radiology"


@patch("hyperscribe.scribe.recommendations.imaging.search_imaging_centers", return_value=[])
@patch("hyperscribe.scribe.recommendations.imaging.search_imaging_codes", return_value=[])
def test_only_generic_words_skip_the_model(codes: MagicMock, centers: MagicMock) -> None:
    client = _client([_order(facility="TBD radiology")])

    p = ImagingRecommender().recommend(_NOTE, client)[0]

    assert [c.args[0] for c in centers.call_args_list] == ["TBD radiology"]
    assert client.request.call_count == 1
    assert p.data["comment"] == "Requested facility: TBD radiology"


def _item(text: str, start_s: int) -> TranscriptItem:
    return TranscriptItem(
        text=text, speaker="provider", start_offset_ms=start_s * 1000, end_offset_ms=start_s * 1000 + 5000
    )


def test_imaging_talk_in_the_transcript_goes_to_the_extraction() -> None:
    """The note can drop the facility; the excerpt where the X-ray was ordered still has it."""
    transcript = Transcript(
        items=[
            _item("How have you been sleeping?", 0),
            _item("Let's get an x-ray of the right knee at the infusion center TBD radiology facility.", 600),
        ]
    )
    client = _client([])

    ImagingRecommender().recommend(_NOTE, client, transcript=transcript)

    prompt = client.set_user_prompt.call_args.args[0][0]
    assert "## Plan" in prompt
    assert "Transcript excerpts where imaging was discussed" in prompt
    assert "infusion center TBD radiology facility" in prompt
    assert "sleeping" not in prompt


def test_transcript_without_imaging_talk_adds_nothing() -> None:
    client = _client([])

    ImagingRecommender().recommend(_NOTE, client, transcript=Transcript(items=[_item("Sleeping fine.", 0)]))

    assert "Transcript excerpts" not in client.set_user_prompt.call_args.args[0][0]


def test_imaging_only_in_the_transcript_still_runs() -> None:
    note = ClinicalNote(title="t", sections=[NoteSection(key="subjective", title="Subjective", text="Knee pain.")])
    client = _client([])

    ImagingRecommender().recommend(note, client, transcript=Transcript(items=[_item("Get an MRI of the knee.", 0)]))

    assert client.request.call_count == 1
