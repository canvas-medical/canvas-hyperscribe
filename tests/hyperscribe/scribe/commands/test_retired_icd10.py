from datetime import date
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from hyperscribe.scribe.backend.models import CodingEntry, Condition
from hyperscribe.scribe.commands import retired_icd10
from hyperscribe.scribe.commands.retired_icd10 import (
    is_retired,
    retired_icd10_codes,
    search_without_retired,
    without_retired,
    without_retired_codings,
)

MODULE = "hyperscribe.scribe.commands.retired_icd10"


def _response(payload: object, status: int = 200) -> MagicMock:
    response = MagicMock(status_code=status)
    response.json.return_value = payload
    return response


def _no_cache() -> MagicMock:
    cache = MagicMock()
    cache.get.return_value = None
    return cache


def _page(results: list[dict], next_link: str | None = None, count: int = 0) -> dict:
    return {"count": count, "next": next_link, "previous": None, "results": results}


@patch(f"{MODULE}.get_cache")
@patch(f"{MODULE}.ontologies_http")
def test_codes_retired_before_today_follow_every_page(mock_http: MagicMock, mock_cache: MagicMock) -> None:
    mock_cache.return_value = cache = _no_cache()
    mock_http.get_json.side_effect = [
        _response(
            _page(
                [{"icd10_code": "G20", "end_effective_date": "2023-09-30"}],
                "https://ontologies.canvasmedical.com/icd/retired/?page=2",
                count=2,
            )
        ),
        _response(_page([{"icd10_code": "F0391", "end_effective_date": "2022-09-30"}], count=2)),
    ]

    retired = retired_icd10_codes(today=date(2026, 12, 11))

    assert retired == frozenset({"G20", "F0391"})
    assert [c.args[0] for c in mock_http.get_json.call_args_list] == ["/icd/retired/", "/icd/retired/?page=2"]
    cache.set.assert_called_once()
    assert cache.set.call_args.kwargs["timeout_seconds"] == retired_icd10.CACHE_SECONDS


@patch(f"{MODULE}.get_cache")
@patch(f"{MODULE}.ontologies_http")
def test_a_code_still_valid_today_is_not_retired(mock_http: MagicMock, mock_cache: MagicMock) -> None:
    mock_cache.return_value = _no_cache()
    mock_http.get_json.return_value = _response(_page([{"icd10_code": "A00", "end_effective_date": "2026-12-11"}]))

    assert retired_icd10_codes(today=date(2026, 12, 11)) == frozenset()
    assert retired_icd10_codes(today=date(2026, 12, 12)) == frozenset({"A00"})


@patch(f"{MODULE}.get_cache")
@patch(f"{MODULE}.ontologies_http")
def test_entries_without_a_code_are_skipped(mock_http: MagicMock, mock_cache: MagicMock) -> None:
    mock_cache.return_value = _no_cache()
    mock_http.get_json.return_value = _response(
        _page([{"icd10_code": "", "end_effective_date": "2020-09-30"}, {"icd10_code": "Z9999"}, "G20"])
    )

    assert retired_icd10_codes(today=date(2026, 12, 11)) == frozenset({"Z9999"})


@patch(f"{MODULE}.get_cache")
@patch(f"{MODULE}.ontologies_http")
def test_the_cached_list_is_used(mock_http: MagicMock, mock_cache: MagicMock) -> None:
    mock_cache.return_value.get.return_value = [["G20", "2023-09-30"]]

    assert retired_icd10_codes(today=date(2026, 12, 11)) == frozenset({"G20"})
    mock_http.get_json.assert_not_called()


@patch(f"{MODULE}.get_cache")
@patch(f"{MODULE}.ontologies_http")
def test_a_list_that_cannot_be_cached_is_still_used(mock_http: MagicMock, mock_cache: MagicMock) -> None:
    mock_cache.return_value = cache = _no_cache()
    cache.set.side_effect = RuntimeError("too large")
    mock_http.get_json.return_value = _response(_page([{"icd10_code": "G20", "end_effective_date": "2023-09-30"}]))

    assert retired_icd10_codes(today=date(2026, 12, 11)) == frozenset({"G20"})


@patch(f"{MODULE}.get_cache")
@patch(f"{MODULE}.ontologies_http")
def test_an_unreadable_list_retires_nothing(mock_http: MagicMock, mock_cache: MagicMock) -> None:
    mock_cache.return_value = cache = _no_cache()
    mock_http.get_json.return_value = _response({}, status=503)
    assert retired_icd10_codes() == frozenset()
    cache.set.assert_not_called()

    # A page that fails partway leaves out the whole list, not just that page.
    mock_http.get_json.side_effect = [
        _response(_page([{"icd10_code": "G20", "end_effective_date": "2023-09-30"}], "/icd/retired/?page=2")),
        _response({}, status=503),
    ]
    assert retired_icd10_codes() == frozenset()
    cache.set.assert_not_called()

    mock_http.get_json.side_effect = RuntimeError("down")
    assert retired_icd10_codes() == frozenset()


def test_filters() -> None:
    retired = frozenset({"G20", "F0391"})
    assert is_retired("g20", retired)
    assert is_retired("F03.91", retired)
    assert not is_retired("G20.A1", retired)
    assert not is_retired("", retired)
    assert not is_retired(None, retired)

    rows = [{"code": "G20"}, {"code": "G20.A1"}]
    assert without_retired(rows, retired, lambda r: r["code"]) == [{"code": "G20.A1"}]

    conditions = [
        Condition(
            display="Parkinson's disease",
            clinical_status="active",
            coding=[CodingEntry(system="ICD-10", code="G20", display="")],
        ),
        Condition(
            display="Dementia",
            clinical_status="active",
            coding=[
                CodingEntry(system="ICD-10", code="F03.91", display=""),
                CodingEntry(system="ICD-10", code="F03.911", display=""),
            ],
        ),
    ]
    result = without_retired_codings(conditions, retired)
    assert [c.display for c in result] == ["Parkinson's disease", "Dementia"]
    assert [[e.code for e in c.coding] for c in result] == [[], ["F03.911"]]

    search = MagicMock(return_value=[SimpleNamespace(code="G20"), SimpleNamespace(code="G20.A1")])
    assert [h.code for h in search_without_retired(search, retired)(["parkinson"])] == ["G20.A1"]
    search.assert_called_once_with(["parkinson"])
