from __future__ import annotations

import json
import re
from http import HTTPStatus

from logger import log

from canvas_sdk.clients.llms.libraries import LlmAnthropic

from hyperscribe.scribe.backend.models import ClinicalNote, CommandProposal, NoteSection, Transcript
from hyperscribe.scribe.contacts import search_imaging_centers, search_imaging_codes
from hyperscribe.scribe.recommendations.base import BaseRecommender
from hyperscribe.scribe.recommendations.schemas import (
    ImagingCodeChoice,
    ImagingRecommendation,
    ImagingRecommendationList,
)

_RELEVANT_KEYS = {"assessment_and_plan", "plan", "history_of_present_illness"}

_SYSTEM_PROMPT = (
    "You are a clinical data extraction assistant. From the clinical note sections below, "
    "extract the imaging studies the provider intends to order (X-ray, ultrasound, CT, MRI, "
    "mammogram, DEXA, nuclear medicine and similar). One entry per study.\n\n"
    "Do NOT extract:\n"
    "- Imaging results being reviewed (those are not new orders)\n"
    "- Lab tests or procedures\n"
    "- Studies the provider explicitly declined or deferred\n\n"
    "For each study give the study as described (views, body part, side), catalog search "
    "terms, the facility if one was named, whether it is urgent, and the problem it addresses."
)


def _build_user_prompt(sections: list[NoteSection]) -> str:
    return "\n\n".join(f"## {s.title}\n{s.text}" for s in sections)


# Words that say nothing about which study it is, left out of the searches.
_STOPWORDS = {
    "a",
    "an",
    "and",
    "of",
    "or",
    "the",
    "with",
    "w",
    "o",
    "without",
    "views",
    "view",
    "right",
    "left",
    "bilateral",
    "side",
    "study",
    "imaging",
    "exam",
}
_MAX_SEARCHES = 10


def _tokens(text: str) -> list[str]:
    """Lowercase words with catalog spellings: the catalog writes X-ray as XRAY."""
    text = text.lower()
    text = re.sub(r"\bx[\s-]?rays?\b", "xray", text)
    text = re.sub(r"\bradiographs?\b", "xray", text)
    return re.findall(r"[a-z0-9]+", text)


def _significant(text: str) -> list[str]:
    return [t for t in _tokens(text) if t not in _STOPWORDS]


def _queries(order: ImagingRecommendation) -> list[str]:
    """The study, each search term, then each significant word alone, without repeats.

    The catalog matches its own words, so a whole phrase like "Right knee X-ray, 2 views"
    can find nothing while "knee" or "xray" alone finds the study.
    """
    phrases = [order.study, *order.keywords.split(",")]
    queries: list[str] = []
    for phrase in phrases:
        words = _significant(phrase)
        if words:
            queries.append(" ".join(words))
    for phrase in phrases:
        queries.extend(w for w in _significant(phrase) if not w.isdigit())
    unique: list[str] = []
    for query in queries:
        if query not in unique:
            unique.append(query)
    return unique[:_MAX_SEARCHES]


_MAX_CANDIDATES = 30
# The catalog's placeholder for a study it doesn't list. Providers already pick it by
# hand for such studies, with the study written in the order details.
_UNSPECIFIED_QUERY = "unspecified imaging study"

_PICK_SYSTEM_PROMPT = (
    "You match an imaging order to a catalog. Given the study the provider ordered and "
    "a numbered list of catalog entries, answer with the number of the entry that orders "
    "the same study: same modality, same body part or region, and views or contrast that "
    "fit what was ordered. Catalog wording differs from clinical wording (KUB is an "
    "abdomen X-ray; a kidney or KUB ultrasound is retroperitoneal; an arm or leg is an "
    "extremity). Answer 0 if no entry is the same study. Never pick a different study "
    "that only mentions the body part."
)


def _candidates(order: ImagingRecommendation) -> list[dict[str, str]]:
    """Catalog entries found by any of the searches, without repeats, in search order."""
    found: list[dict[str, str]] = []
    seen: set[str] = set()
    for query in _queries(order):
        for result in search_imaging_codes(query):
            if result["value"] in seen:
                continue
            seen.add(result["value"])
            found.append(result)
    return found[:_MAX_CANDIDATES]


def _pick(
    order: ImagingRecommendation, candidates: list[dict[str, str]], client: LlmAnthropic
) -> dict[str, str] | None:
    """Have the model choose the candidate that is the same study; None when it finds none."""
    if not candidates:
        return None
    listing = "\n".join(f"{i}. {c['display']}" for i, c in enumerate(candidates, start=1))
    client.reset_prompts()
    client.set_system_prompt([_PICK_SYSTEM_PROMPT])
    client.set_user_prompt([f"Ordered study: {order.study}\n\nCatalog entries:\n{listing}"])
    client.set_schema(ImagingCodeChoice)
    try:
        response = client.request()
        if response.code != HTTPStatus.OK:
            log.info(f"LLM returned {response.code} for imaging code choice")
            return None
        choice: int = ImagingCodeChoice.model_validate(json.loads(response.response)).choice
    except Exception:
        # Do not log the response: it is derived from the note and may contain PHI.
        log.exception("Imaging code choice failed")
        return None
    if 1 <= choice <= len(candidates):
        return candidates[choice - 1]
    return None


def _unspecified() -> dict[str, str] | None:
    for result in search_imaging_codes(_UNSPECIFIED_QUERY):
        if result["display"].lower().startswith(_UNSPECIFIED_QUERY):
            return result
    return None


def _resolve_code(order: ImagingRecommendation, client: LlmAnthropic) -> tuple[dict[str, str] | None, bool]:
    """The catalog entry for the study, and whether it is the unspecified fallback.

    Searches gather candidates and the model picks the one that is the same study.
    Word overlap alone is not enough: "kub" only finds studies done "with or w/o KUB",
    such as a barium enema. With no match, the study is coded as the catalog's
    unspecified imaging study, as providers do by hand; None if that is missing too.
    """
    chosen = _pick(order, _candidates(order), client)
    if chosen:
        return chosen, False
    return _unspecified(), True


def _find_center(facility: str, zip_codes: list[str] | None) -> tuple[dict | None, bool]:
    """The directory entry for a named facility, and whether the full name matched.

    Dictation garbles names ("Infusion Center TBT Radiology facility" for "Infusion
    Center TBD Radiology"), so with no hit on the full name this drops words from the
    end and searches again, down to the first two words. A single word is too loose
    to pick a facility by.
    """
    words = facility.split()
    shortest = min(2, len(words))
    for count in range(len(words), shortest - 1, -1):
        found = search_imaging_centers(" ".join(words[:count]), zip_codes)
        if found:
            return found[0], count == len(words)
    return None, False


class ImagingRecommender(BaseRecommender):
    def __init__(self, zip_codes: list[str] | None = None) -> None:
        # Narrows the search for a facility the provider named to the patient's area.
        self.zip_codes = zip_codes

    def recommend(
        self, note: ClinicalNote, client: LlmAnthropic, transcript: Transcript | None = None
    ) -> list[CommandProposal]:
        sections = [s for s in note.sections if s.key.lower() in _RELEVANT_KEYS and s.text.strip()]
        if not sections:
            return []

        client.reset_prompts()
        client.set_system_prompt([_SYSTEM_PROMPT])
        client.set_user_prompt([_build_user_prompt(sections)])
        client.set_schema(ImagingRecommendationList)

        try:
            response = client.request()
        except Exception:
            log.exception("LLM request failed for imaging order extraction")
            return []

        if response.code != HTTPStatus.OK:
            # Do not log response.response: it is derived from the note and may contain PHI.
            log.info(
                f"LLM returned {response.code} for imaging order extraction "
                f"(response length: {len(response.response or '')})"
            )
            return []

        try:
            parsed = ImagingRecommendationList.model_validate(json.loads(response.response))
        except Exception:
            # Do not log response.response: it is derived from the note and may contain PHI.
            log.exception(f"Failed to parse imaging order response (response length: {len(response.response or '')})")
            return []

        proposals: list[CommandProposal] = []
        for order in parsed.orders:
            study = order.study.strip()
            if not study:
                continue
            # A study missing from the catalog is still queued, as the unspecified imaging
            # study with the study in the order details, so the provider sees it instead
            # of finding nothing. The card then shows the study, not the placeholder.
            code, unspecified = _resolve_code(order, client)
            facility = (order.facility or "").strip()
            center, exact = _find_center(facility, self.zip_codes) if facility else (None, False)
            proposals.append(
                CommandProposal(
                    command_type="imaging_order",
                    display=code["display"] if code and not unspecified else study,
                    data={
                        "image_code": code["value"] if code else None,
                        "image_display": code["display"] if code else None,
                        "additional_details": study,
                        # The facility as said is kept for the provider when it isn't in the
                        # directory, or only part of the name matched, so they can check it.
                        "comment": f"Requested facility: {facility}" if facility and not exact else None,
                        "priority": "Urgent" if order.urgent else "Routine",
                        "service_provider": center["data"] if center else None,
                        "service_provider_name": center["name"] if center else None,
                        "indication": (order.indication or "").strip() or None,
                        "diagnosis_codes": [],
                        "diagnosis_displays": [],
                    },
                    section_key="_recommended",
                )
            )
        return proposals
