from __future__ import annotations

import json
from http import HTTPStatus

from logger import log

from canvas_sdk.clients.llms.libraries import LlmAnthropic

from hyperscribe.scribe.backend.models import ClinicalNote, CommandProposal, NoteSection, Transcript
from hyperscribe.scribe.contacts import search_imaging_centers, search_imaging_codes
from hyperscribe.scribe.recommendations.base import BaseRecommender
from hyperscribe.scribe.recommendations.schemas import ImagingRecommendation, ImagingRecommendationList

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


def _resolve_code(order: ImagingRecommendation) -> dict[str, str] | None:
    """First catalog hit for the study, then for each search term; None when nothing matches."""
    for raw in [order.study, *order.keywords.split(",")]:
        term = raw.strip()
        if term:
            results = search_imaging_codes(term)
            if results:
                return results[0]
    return None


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
            # A study missing from the catalog is still queued, with no code and the
            # study in the order details, so the provider sees it and picks a code
            # (e.g. the unspecified imaging order) instead of finding nothing.
            code = _resolve_code(order)
            facility = (order.facility or "").strip()
            found = search_imaging_centers(facility, self.zip_codes) if facility else []
            center = found[0] if found else None
            proposals.append(
                CommandProposal(
                    command_type="imaging_order",
                    display=code["display"] if code else study,
                    data={
                        "image_code": code["value"] if code else None,
                        "image_display": code["display"] if code else None,
                        "additional_details": study,
                        # A named facility that isn't in the directory is kept for the provider.
                        "comment": f"Requested facility: {facility}" if facility and not center else None,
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
