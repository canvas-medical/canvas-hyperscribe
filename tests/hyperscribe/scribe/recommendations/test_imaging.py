from __future__ import annotations

import json
from http import HTTPStatus
from unittest.mock import MagicMock, patch

from canvas_sdk.clients.llms.structures import LlmResponse, LlmTokens

from hyperscribe.scribe.backend.models import ClinicalNote, NoteSection
from hyperscribe.scribe.recommendations.imaging import ImagingRecommender

_PLAN = [NoteSection(key="plan", title="Plan", text="Order a 3 view KUB X-ray at Valley Imaging.")]
_CENTER = {"name": "Valley Imaging", "description": "", "data": {"first_name": "Valley Imaging", "last_name": ""}}
_CODE = {"value": "74020", "display": "XR Abdomen 3 views (CPT: 74020)"}


def _client(orders: list[dict], code: HTTPStatus = HTTPStatus.OK) -> MagicMock:
    client = MagicMock()
    client.request.return_value = LlmResponse(
        code=code, response=json.dumps({"orders": orders}), tokens=LlmTokens(prompt=1, generated=1)
    )
    return client


def _order(**overrides: object) -> dict:
    return {"study": "KUB X-ray, 3 views", "keywords": "KUB, abdomen x-ray", "facility": None} | overrides


@patch("hyperscribe.scribe.recommendations.imaging.search_imaging_centers", return_value=[_CENTER])
@patch("hyperscribe.scribe.recommendations.imaging.search_imaging_codes", return_value=[_CODE])
def test_queues_coded_order_with_named_facility(codes: MagicMock, centers: MagicMock) -> None:
    client = _client([_order(facility="Valley Imaging", urgent=True, indication="Flank pain")])

    proposals = ImagingRecommender(zip_codes=["12345"]).recommend(ClinicalNote(title="t", sections=_PLAN), client)

    assert len(proposals) == 1
    p = proposals[0]
    assert p.command_type == "imaging_order"
    assert p.section_key == "_recommended"
    assert p.display == _CODE["display"]
    assert p.data["image_code"] == "74020"
    assert p.data["additional_details"] == "KUB X-ray, 3 views"
    assert p.data["service_provider"] == _CENTER["data"]
    assert p.data["service_provider_name"] == "Valley Imaging"
    assert p.data["comment"] is None
    assert p.data["priority"] == "Urgent"
    assert p.data["indication"] == "Flank pain"
    codes.assert_called_once_with("KUB X-ray, 3 views")
    centers.assert_called_once_with("Valley Imaging", ["12345"])


@patch("hyperscribe.scribe.recommendations.imaging.search_imaging_centers", return_value=[])
@patch("hyperscribe.scribe.recommendations.imaging.search_imaging_codes", return_value=[])
def test_study_missing_from_catalog_is_still_queued(codes: MagicMock, centers: MagicMock) -> None:
    """Nothing queued would look like Scribe ignored the order; the provider picks the code."""
    client = _client(
        [
            _order(
                study="Soft tissue ultrasound, left forearm",
                keywords="soft tissue US, ultrasound",
                facility="Lakeside Radiology",
            )
        ]
    )

    p = ImagingRecommender().recommend(ClinicalNote(title="t", sections=_PLAN), client)[0]

    assert p.display == "Soft tissue ultrasound, left forearm"
    assert p.data["image_code"] is None
    assert p.data["additional_details"] == "Soft tissue ultrasound, left forearm"
    assert p.data["service_provider"] is None
    assert p.data["comment"] == "Requested facility: Lakeside Radiology"
    assert p.data["priority"] == "Routine"
    # the study, then each search term
    assert [c.args[0] for c in codes.call_args_list] == [
        "Soft tissue ultrasound, left forearm",
        "soft tissue US",
        "ultrasound",
    ]


@patch("hyperscribe.scribe.recommendations.imaging.search_imaging_centers")
@patch("hyperscribe.scribe.recommendations.imaging.search_imaging_codes", side_effect=[[], [_CODE]])
def test_falls_back_to_search_terms_and_skips_facility_lookup_when_none_named(
    codes: MagicMock, centers: MagicMock
) -> None:
    p = ImagingRecommender().recommend(ClinicalNote(title="t", sections=_PLAN), _client([_order()]))[0]

    assert p.data["image_code"] == "74020"
    assert p.data["service_provider"] is None
    assert p.data["comment"] is None
    centers.assert_not_called()


def test_no_relevant_sections_skips_llm() -> None:
    client = MagicMock()
    note = ClinicalNote(title="t", sections=[NoteSection(key="subjective", title="S", text="KUB X-ray")])
    assert ImagingRecommender().recommend(note, client) == []
    client.request.assert_not_called()


def test_llm_error_returns_nothing() -> None:
    client = _client([_order()], code=HTTPStatus.INTERNAL_SERVER_ERROR)
    assert ImagingRecommender().recommend(ClinicalNote(title="t", sections=_PLAN), client) == []


@patch("hyperscribe.scribe.recommendations.imaging.search_imaging_codes")
def test_blank_study_is_skipped(codes: MagicMock) -> None:
    client = _client([_order(study="  ")])
    assert ImagingRecommender().recommend(ClinicalNote(title="t", sections=_PLAN), client) == []
    codes.assert_not_called()
