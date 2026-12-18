"""ICD-10 codes that are no longer valid, so Scribe never suggests or drafts one.

Canvas refuses to record an Assess on a condition whose ICD-10 code has been retired,
and a Diagnose with a retired code puts that code on the chart and the claim. The list
comes from the ontologies service, the same source Canvas fills its own retired-code
table from, so it is complete on every instance (some instances' own table is empty).

The list is cached for a few hours. Any failure returns an empty set: Scribe then
behaves as before rather than failing a note.
"""

from __future__ import annotations

from datetime import date
from typing import Any, Callable, Iterable
from urllib.parse import urlparse

from canvas_sdk.caching.plugins import get_cache
from canvas_sdk.utils.http import ontologies_http
from logger import log

from hyperscribe.scribe.backend.models import Condition
from hyperscribe.scribe.commands.problem_list_match import icd10_normalize

RETIRED_PATH = "/icd/retired/"
CACHE_KEY = "retired_icd10_codes"
CACHE_SECONDS = 6 * 60 * 60
MAX_PAGES = 100


def _parse(entry: Any) -> tuple[str, str] | None:
    """``(normalized code, last valid day or "")`` for one entry, or None when it has no code.

    Each entry is ``{"icd10_code": "E784", "end_effective_date": "2018-09-30"}``.
    """
    if not isinstance(entry, dict):
        return None
    code = str(entry.get("icd10_code") or "").strip()
    if not code:
        return None
    return icd10_normalize(code), str(entry.get("end_effective_date") or "")[:10]


def _next_path(payload: dict[str, Any]) -> str:
    """The next page as a path on the ontologies service, or "" when there is none."""
    link = payload.get("next")
    if not link:
        return ""
    parts = urlparse(str(link))
    return f"{parts.path}?{parts.query}" if parts.query else parts.path


def _fetch() -> list[list[str]] | None:
    """Every retired code with its last valid day, following each page.

    None when a page can't be read, so a partial list is never used or cached.
    """
    rows: list[list[str]] = []
    path = RETIRED_PATH
    for _ in range(MAX_PAGES):
        response = ontologies_http.get_json(path)
        payload = response.json()
        if response.status_code != 200 or not isinstance(payload, dict):
            log.info(f"retired ICD-10 list: ontologies returned {response.status_code} for {path}")
            return None
        rows.extend([code, until] for code, until in filter(None, map(_parse, payload.get("results") or [])))
        path = _next_path(payload)
        if not path:
            log.info(f"retired ICD-10 list: {len(rows)} codes of {payload.get('count')}")
            return rows
    log.info(f"retired ICD-10 list: stopped after {MAX_PAGES} pages")
    return None


def _load_rows() -> list[list[str]]:
    cache = get_cache()
    cached: list[list[str]] | None = cache.get(CACHE_KEY)
    if cached is not None:
        return cached
    rows = _fetch()
    if not rows:
        return []
    try:
        cache.set(CACHE_KEY, rows, timeout_seconds=CACHE_SECONDS)
    except Exception:
        # The list is still used for this request; it's only fetched again next time.
        log.exception("retired ICD-10 list could not be cached")
    return rows


def retired_icd10_codes(today: date | None = None) -> frozenset[str]:
    """Normalized codes no longer valid today. Empty when the list can't be read."""
    try:
        rows = _load_rows()
    except Exception:
        log.exception("retired ICD-10 list could not be loaded")
        return frozenset()
    cutoff = (today or date.today()).isoformat()
    # A code is retired once its last valid day has passed; one with no date is retired outright.
    return frozenset(code for code, until in rows if not until or until < cutoff)


def is_retired(code: str | None, retired: frozenset[str]) -> bool:
    return bool(code) and icd10_normalize(str(code)) in retired


def without_retired(items: Iterable[Any], retired: frozenset[str], code: Callable[[Any], str | None]) -> list[Any]:
    """The items whose code isn't retired."""
    return [item for item in items if not is_retired(code(item), retired)]


def without_retired_codings(conditions: list[Condition], retired: frozenset[str]) -> list[Condition]:
    """Nabla's conditions with retired codings removed. A condition left with no coding is
    kept, so its A&P block still falls back to a search for a current code."""
    for condition in conditions:
        condition.coding = without_retired(condition.coding, retired, lambda c: c.code)
    return conditions


def search_without_retired(
    search: Callable[[list[str]], list[Any]], retired: frozenset[str]
) -> Callable[[list[str]], list[Any]]:
    """A code search that leaves out retired codes."""

    def filtered(expressions: list[str]) -> list[Any]:
        return without_retired(search(expressions) or [], retired, lambda hit: getattr(hit, "code", ""))

    return filtered
