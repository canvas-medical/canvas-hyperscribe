from __future__ import annotations

import json
from http import HTTPStatus
from unittest.mock import MagicMock, patch

from canvas_sdk.clients.llms.structures import LlmResponse, LlmTokens

from hyperscribe.scribe.backend.models import ClinicalNote, NoteSection
from hyperscribe.scribe.recommendations.imaging import ImagingRecommender

_PLAN = [NoteSection(key="plan", title="Plan", text="Order a 3 view KUB X-ray at Valley Imaging.")]
_CENTER = {"name": "Valley Imaging", "description": "", "data": {"first_name": "Valley Imaging", "last_name": ""}}
_CODE = {"value": "74020", "display": "XRAY, abdomen (KUB); 3 views (CPT: 74020)"}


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
    assert codes.call_args_list[0].args[0] == "kub xray 3"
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
    # the study, each search term, then each word alone, in catalog spelling
    assert [c.args[0] for c in codes.call_args_list] == [
        "soft tissue ultrasound forearm",
        "soft tissue us",
        "ultrasound",
        "soft",
        "tissue",
        "forearm",
        "us",
    ]


@patch("hyperscribe.scribe.recommendations.imaging.search_imaging_centers")
@patch(
    "hyperscribe.scribe.recommendations.imaging.search_imaging_codes",
    side_effect=lambda q: [_CODE] if q == "kub" else [],
)
def test_falls_back_to_single_words_and_skips_facility_lookup_when_none_named(
    codes: MagicMock, centers: MagicMock
) -> None:
    p = ImagingRecommender().recommend(ClinicalNote(title="t", sections=_PLAN), _client([_order()]))[0]

    assert p.data["image_code"] == "74020"
    assert p.data["service_provider"] is None
    assert p.data["comment"] is None
    centers.assert_not_called()


_KNEE_2 = {"value": "73560", "display": "XRAY, knee; 1 or 2 views (CPT: 73560)"}
_KNEE_3 = {"value": "73562", "display": "XRAY, knee; 3 views (CPT: 73562)"}
_KNEE_MRI = {
    "value": "73721",
    "display": "MRI, any joint of lower extremity (eg ankle, knee, hip); w/o contrast (CPT: 73721)",
}


def _catalog(query: str) -> list[dict[str, str]]:
    """Matches like the catalog: every word of the query must be in the entry."""
    entries = [_KNEE_3, _KNEE_MRI, _KNEE_2]
    return [e for e in entries if all(w in e["display"].lower() for w in query.split())]


@patch("hyperscribe.scribe.recommendations.imaging.search_imaging_centers", return_value=[])
@patch("hyperscribe.scribe.recommendations.imaging.search_imaging_codes", side_effect=_catalog)
def test_picks_the_entry_closest_to_the_study(codes: MagicMock, centers: MagicMock) -> None:
    """'X-ray' is spelled XRAY in the catalog, and '2 views' should beat '3 views' and the MRI."""
    order = _order(study="Right knee X-ray, 2 views", keywords="knee x-ray, knee radiograph")
    p = ImagingRecommender().recommend(ClinicalNote(title="t", sections=_PLAN), _client([order]))[0]

    assert p.data["image_code"] == "73560"
    assert p.display == _KNEE_2["display"]


@patch("hyperscribe.scribe.recommendations.imaging.search_imaging_centers", return_value=[])
@patch("hyperscribe.scribe.recommendations.imaging.search_imaging_codes", return_value=[_KNEE_MRI])
def test_one_shared_word_is_not_a_match(codes: MagicMock, centers: MagicMock) -> None:
    """Sharing only 'knee' with an MRI entry must not code an X-ray as an MRI."""
    order = _order(study="Right knee X-ray, 2 views", keywords="knee")
    p = ImagingRecommender().recommend(ClinicalNote(title="t", sections=_PLAN), _client([order]))[0]

    assert p.data["image_code"] is None
    assert p.display == "Right knee X-ray, 2 views"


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
