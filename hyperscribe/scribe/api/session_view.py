from __future__ import annotations

import json
import re
import time
import uuid
from datetime import datetime, timezone
from http import HTTPStatus
from typing import Any, Callable, Union

from canvas_sdk.v1.data.medication import Status
from logger import log

from canvas_sdk.caching.plugins import get_cache
from canvas_sdk.effects import Effect
from canvas_sdk.effects.configure_command_buttons import ConfigureCommandButtons
from canvas_sdk.effects.note.note import Note as NoteEffect
from canvas_sdk.effects.simple_api import Broadcast, JSONResponse, Response
from canvas_sdk.handlers.simple_api import SimpleAPI, StaffSessionAuthMixin, api

from django.db.models import Q

from canvas_sdk.commands.commands.allergy import AllergenType
from canvas_sdk.v1.data import AllergyIntolerance, ChargeDescriptionMaster, Medication, Note
from canvas_sdk.v1.data.command import Command
from canvas_sdk.v1.data.medication_statement import MedicationStatement
from canvas_sdk.v1.data.prescription import Prescription
from canvas_sdk.v1.data.condition import Condition as ConditionModel
from canvas_sdk.v1.data.lab import LabPartner, LabPartnerTest
from canvas_sdk.v1.data.questionnaire import Questionnaire as QuestionnaireModel
from canvas_sdk.v1.data.staff import Staff, StaffRole
from canvas_sdk.v1.data.task import TaskLabel
from canvas_sdk.v1.data.team import Team

from hyperscribe.models.scribe import ScribeAuditLog, ScribeSummary, ScribeTranscript

from canvas_sdk.utils.http import pharmacy_http, science_http
from canvas_sdk.v1.data.patient import Patient

from hyperscribe.libraries.canvas_science import CanvasScience
from hyperscribe.libraries.constants import Constants
from hyperscribe.libraries.helper import Helper
from hyperscribe.scribe.command_buttons import command_button_hiding_enabled, configure_command_buttons_effect

import hyperscribe.scribe.clients.nabla  # noqa: F401 — register backends
from hyperscribe.scribe.clients.nabla.backend import NablaBackend
from hyperscribe.scribe.clients.nabla.client import NablaClient
from hyperscribe.scribe.backend import (
    ClinicalNote,
    CodingEntry,
    CommandProposal,
    Condition,
    NoteSection,
    Observation,
    PatientContext,
    ScribeError,
    Transcript,
    TranscriptItem,
    get_backend_from_secrets,
)
from hyperscribe.scribe.commands._alert_facility import (
    COMMAND_TYPE_BY_SCHEMA_KEY,
    DEFAULT_ON_BY_COMMAND_TYPE,
    parse_alert_facility_commands,
)
from hyperscribe.scribe.commands.ap_split import split_plan_into_diagnoses
from hyperscribe.scribe.commands.diagnosis_candidates import (
    PatientConditionSnapshot,
    chart_pool_options,
)
from hyperscribe.scribe.commands.retired_icd10 import (
    is_retired,
    retired_icd10_codes,
    search_without_retired,
    without_retired,
    without_retired_codings,
)
from hyperscribe.scribe.commands.builder import (
    DIRECT_EDIT_SECTIONS,
    EDITABLE_AMEND_SECTIONS,
    NON_EDITABLE_AMEND_COMMAND_TYPES,
    annotate_duplicates,
    build_amend_delete_effects,
    build_amend_edit_effects,
    build_effects,
    build_metadata_effects,
    prefill_assess_backgrounds,
    prefill_assess_backgrounds_for_proposals,
    prefill_diagnose_backgrounds,
    validate_proposals,
)
from hyperscribe.scribe.charges.enrichment import build_charge_enrichment_effects
from hyperscribe.scribe.charges.validation import validate_charge_enrichment
from hyperscribe.scribe.commands.carry_forward import carry_forward_assess_background
from hyperscribe.scribe.commands.extractor import (
    extract_commands,
    extract_vitals_with_telemetry,
    parse_ros_subsections,
)
from hyperscribe.scribe.commands.problem_list_match import (
    ActivePatientCondition,
    prefer_patient_specific_codes,
)
from hyperscribe.scribe.recommendations import (
    imaging_recommendations_enabled,
    lab_aoe_enabled,
    lab_recommendations_enabled,
    make_llm_client,
    prescription_dispense_enabled,
    questionnaire_fill_enabled,
    recommend_commands,
)
from hyperscribe.scribe.recommendations._llm_client import (
    DEFAULT_EFFORT as DEFAULT_FILL_EFFORT,
    DEFAULT_MODEL as DEFAULT_FILL_MODEL,
)
from hyperscribe.scribe.recommendations._referral_diagnosis import link_referral_diagnoses
from hyperscribe.scribe.recommendations._transcript_windows import PRN_PATTERN, find_keyword_matches
from hyperscribe.scribe.recommendations.diagnosis_llm_resolver import (
    BlockContext as DiagnosisBlockContext,
    resolve_uncoded_blocks,
)
from hyperscribe.scribe.recommendations.diagnosis_suggestion import suggest_diagnoses
from hyperscribe.scribe.recommendations.reconciliation import parse_exam_merge_kinds, reconcile_sections
from hyperscribe.scribe.recommendations.interactions import (
    check_recommendation_interactions,
    check_single_medication_interactions,
)
from hyperscribe.scribe.recommendations.questionnaire_fill import (
    STATUS_ABSTAINED,
    STATUS_FILLED,
    STATUS_PARTIAL,
    fill_questionnaires,
    resolve_questionnaire_definition,
)
from hyperscribe.scribe.contacts import (
    resolve_zip_codes,
    search_imaging_centers,
    search_imaging_codes,
    search_refer_providers,
)


def _ensure_str(value: Any) -> str:
    """Convert None to empty string while preserving 0 / False as their stringified form. Used when
    serializing questionnaire scoring metadata where integer 0 carries clinical meaning ("Not at all")
    and must not be conflated with absent data via the falsy-coerce `or ""` idiom."""
    return "" if value is None else str(value)


def _format_icd10_code(raw: str) -> str:
    code = raw.strip().replace(".", "").upper()
    if len(code) > 3:
        return code[:3] + "." + code[3:]
    return code


def _authorize_edit(note_uuid: str, request: Any) -> JSONResponse | None:
    """Return a JSONResponse to short-circuit when the staff cannot edit the note's Scribe tab.

    Authorized when the note exists, is in an editable state, and the logged-in
    staff (from `canvas-logged-in-user-id` request header) matches the note's
    provider. Returns None on success.

    Uses `.values()` to fetch only the two scalars we need — this runs on every
    mutating endpoint, so we want it cheap.
    """
    if not note_uuid:
        return JSONResponse({"error": "note_uuid is required"}, status_code=HTTPStatus.BAD_REQUEST)
    try:
        note = Note.objects.values("dbid", "provider__id").get(id=note_uuid)
    except Note.DoesNotExist:
        return JSONResponse({"error": "Note not found"}, status_code=HTTPStatus.NOT_FOUND)
    if not Helper.editable_note(note["dbid"]):
        return JSONResponse({"error": "Note is not editable"}, status_code=HTTPStatus.FORBIDDEN)
    headers = getattr(request, "headers", {}) or {}
    staff_id = headers.get("canvas-logged-in-user-id") or ""
    provider_id = note.get("provider__id")
    if not staff_id or not provider_id or str(provider_id) != str(staff_id):
        return JSONResponse(
            {"error": "Only the note author can modify the Scribe tab"},
            status_code=HTTPStatus.FORBIDDEN,
        )
    return None


def _authorize_save_summary(note_uuid: str, request: Any) -> JSONResponse | None:
    """Authorize a Scribe-summary save: note exists and is editable.

    Unlike ``_authorize_edit`` it does NOT gate on staff-is-provider — scribes
    document on the assigned provider's behalf and chart access is enforced
    upstream (same model as ``_authorize_read``, KOALA-5689). The provider gate
    silently dropped non-provider saves while the audit log kept recording, so
    work looked entered but was never stored (KOALA-5895). Privileged actions
    (sign, etc.) keep using ``_authorize_edit``.
    """
    del request  # chart access enforced upstream; see _authorize_read
    if not note_uuid:
        return JSONResponse({"error": "note_uuid is required"}, status_code=HTTPStatus.BAD_REQUEST)
    try:
        note = Note.objects.values("dbid").get(id=note_uuid)
    except Note.DoesNotExist:
        return JSONResponse({"error": "Note not found"}, status_code=HTTPStatus.NOT_FOUND)
    if not Helper.editable_note(note["dbid"]):
        return JSONResponse({"error": "Note is not editable"}, status_code=HTTPStatus.FORBIDDEN)
    return None


def _authorize_read(note_uuid: str, request: Any) -> JSONResponse | None:
    """Return a JSONResponse to short-circuit a read of the note's Scribe tab.

    Read-only display sync for endpoints like ``/note-commands``. We deliberately
    do NOT check staff-is-provider here: any staff member who can load the
    patient's chart (covering MAs, supervisors, providers, etc.) legitimately
    needs to see the same ADDITIONAL COMMANDS view. Access scoping is delegated
    to the home-app's outer chart-access permissions — the Scribe tab is just
    a render of state the surrounding chart already exposes.

    A staff-is-provider check here would reintroduce the same silent-no-op
    pattern KOALA-5689 was filed to fix, just on a different population: any
    covering staff (or scribe staff, supervisor, etc.) opening the chart would
    get a 403, the client treats that as "no commands", and ADDITIONAL COMMANDS
    silently goes stale.

    Returns:
      * 400 if ``note_uuid`` is missing.
      * 404 if the note doesn't exist (cheap diagnostic — distinguishes a typo'd
        id from a permission issue; the chart-access permission is upstream of
        this endpoint anyway).
      * ``None`` otherwise.

    ``request`` is accepted for signature symmetry with :func:`_authorize_edit`
    and forward compatibility; it is currently unread.
    """
    del request  # signature symmetry only; see docstring
    if not note_uuid:
        return JSONResponse({"error": "note_uuid is required"}, status_code=HTTPStatus.BAD_REQUEST)
    try:
        Note.objects.values("dbid").get(id=note_uuid)
    except Note.DoesNotExist:
        return JSONResponse({"error": "Note not found"}, status_code=HTTPStatus.NOT_FOUND)
    return None


def audit_event(note_uuid: str, event_type: str, details: dict[str, Any] | None = None) -> None:
    """Append an audit event to the ScribeAuditLog from the backend."""
    try:
        note_dbid = Note.objects.values_list("dbid", flat=True).get(id=note_uuid)
        obj, created = ScribeAuditLog.objects.get_or_create(note_id=note_dbid, defaults={"events": []})
        event = {"ts": datetime.now(timezone.utc).isoformat(), "type": event_type, "details": details or {}}
        obj.events = list(obj.events) + [event]
        obj.save()
    except Exception:
        log.exception(f"Failed to write audit event: {event_type}")


def _emit_template_audit(note_uuid: str, visit_template_name: str) -> None:
    """Emit NABLA_TEMPLATE_PATH + (conditionally) PSYCH_TEMPLATE_NEAR_MISS audit events.

    NABLA_TEMPLATE_PATH fires on every generate_note call so Brigade can track
    which template path each session took. NEAR_MISS only fires when the
    operator-set name *looks* like psychiatry but doesn't exact-match the
    gating set — this surfaces customer admins who added e.g. "Psychiatry
    Follow-up" so the gating set can grow if needed. Both payloads carry
    only operator-set names, no PHI.
    """
    if not note_uuid:
        return
    is_psychiatry = NablaBackend.is_psychiatry_template(visit_template_name)
    audit_event(
        note_uuid,
        "NABLA_TEMPLATE_PATH",
        {"is_psychiatry": is_psychiatry, "template": visit_template_name},
    )
    if NablaBackend.is_psychiatry_template_near_miss(visit_template_name):
        audit_event(
            note_uuid,
            "PSYCH_TEMPLATE_NEAR_MISS",
            {"visit_template_name": visit_template_name},
        )


_PROGRESS_CACHE_KEY_PREFIX = "scribe_progress:"

_PLAN_SECTION_KEYS = frozenset({"assessment_and_plan", "plan"})

# HIPAA defense-in-depth: explicit key whitelist for the AMEND_EXISTING_COMMANDS
# audit entries. The audit payload is built by ``{k: a[k] for k in whitelist if k in a}``
# rather than by destructuring ``attempted`` records by name in an inline dict
# literal. Mechanism: if a future change adds a new key to ``attempted`` records
# (e.g., ``display``, which was historically present and carries free-text
# clinical narrative for HPI / ROS / PE / lab_results / current_medications),
# it CANNOT silently propagate into the audit log - only the whitelisted
# structural identifiers can. Pinned by
# ``test_amend_audit_payload_does_not_propagate_new_attempted_keys``.
_AMEND_AUDIT_ENTRY_KEYS = (
    "section_key",
    "command_type",
    "old_command_uuid",
    "new_command_uuid",
    "command_uuid",  # KOALA-5485 delete: uses command_uuid (no new uuid minted).
    "mode",
)

# All commands synced from the note body land in this single section in the
# Scribe tab, regardless of schema_key. Each renders with the same locked,
# read-only card — no per-type routing into the existing SOAP groups.
FROM_THE_NOTE_SECTION = "from_the_note"


def _inject_alert_facility_defaults(proposals: list[dict[str, Any]], allowed_commands: set[str]) -> None:
    """Materialize the per-type Alert Facility default onto freshly generated
    command/recommendation proposals so a new card displays its default without
    being opened. Applies only to command types in ``allowed_commands``.
    ``setdefault`` means an explicit, already-chosen value always wins. Only ever
    called on the current generation's proposals — never on historical commands."""
    if not allowed_commands:
        return
    for proposal in proposals:
        command_type = proposal.get("command_type")
        if not isinstance(command_type, str) or command_type not in allowed_commands:
            continue
        default_on = DEFAULT_ON_BY_COMMAND_TYPE.get(command_type)
        data = proposal.get("data")
        if default_on is not None and isinstance(data, dict):
            data.setdefault("alert_facility", default_on)


_CAMEL_BOUNDARY_RE = re.compile(r"([a-z0-9])([A-Z])")

# Canonical labels for schema_keys whose humanized form would look wrong
# (acronyms title-cased to 'Hpi', or Canvas keys that read better with
# preposition lowercasing). Everything not in this map falls through to
# _humanize_schema_key.
_LABEL_OVERRIDES: dict[str, str] = {
    "hpi": "HPI",
    "rfv": "RFV",
    "ros": "ROS",
    "reasonForVisit": "Reason for Visit",
    "historyOfPresentIllness": "History of Present Illness",
    "reviewOfSystems": "Review of Systems",
}


def _humanize_schema_key(schema_key: str) -> str:
    """Turn 'medicationStatement' / 'medication_statement' into 'Medication Statement'.

    Python's str.title alone produces 'Medicationstatement' for camelCase
    input because it treats the entire token as one word — we have to split
    on the camelCase boundary first.
    """
    override = _LABEL_OVERRIDES.get(schema_key)
    if override:
        return override
    spaced = _CAMEL_BOUNDARY_RE.sub(r"\1 \2", schema_key).replace("_", " ")
    return spaced.strip().title() or "Command"


def _extract_coded_display(value: Any) -> str:
    """Pull a display string out of canvas-core's coded-value shape.

    Most non-narrative commands (medication_statement, allergy, diagnose,
    prescribe, perform, etc.) store their primary value as a dict shaped like
    ``{value, text, extra: {coding: [{code, display, system}]}}`` — that's
    what `CommandAdapter.get_command_object_field_values` produces (see
    home-app's `builtin_content/core_types/adapters/*.py`). Pull the
    user-facing `text` first, then fall back to the first coding's display.
    """
    if not isinstance(value, dict):
        return ""
    text = (value.get("text") or "").strip() if isinstance(value.get("text"), str) else ""
    if text:
        return text
    extra = value.get("extra")
    if isinstance(extra, dict):
        coding = extra.get("coding")
        if isinstance(coding, list) and coding and isinstance(coding[0], dict):
            display = coding[0].get("display")
            if isinstance(display, str) and display.strip():
                return display.strip()
    return ""


def _humanize_field_name(name: str) -> str:
    """'blood_pressure_systole' / 'fdbCode' → 'Blood Pressure Systole' / 'Fdb Code'."""
    spaced = _CAMEL_BOUNDARY_RE.sub(r"\1 \2", name).replace("_", " ")
    return spaced.strip().title()


def _stringify_field(value: Any) -> str:
    """Best-effort conversion of a JSON value to a single-line renderable string.

    Booleans collapse to empty (they're almost always internal toggles like
    ``disabled`` or ``show_in_condition_list`` — not useful to surface).
    Dicts use the coded-value `text` when present, then a generic flatten of
    their entries. Lists join their stringified items with ' · '.
    """
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        coded = _extract_coded_display(value)
        if coded:
            return coded
        parts: list[str] = []
        for k, v in value.items():
            if isinstance(k, str) and k.startswith("_"):
                continue
            inner = _stringify_field(v)
            if inner:
                parts.append(f"{_humanize_field_name(str(k))}: {inner}")
        return ", ".join(parts)
    if isinstance(value, list):
        parts = [_stringify_field(v) for v in value]
        return " · ".join(p for p in parts if p)
    return ""


def _details_for_command(data: dict[str, Any]) -> list[dict[str, str]]:
    """Flatten Command.data into a list of ``{label, value}`` rows for the
    ADDITIONAL COMMANDS card. Empty values and internal keys are skipped so
    every row carries real information."""
    details: list[dict[str, str]] = []
    for key, value in data.items():
        if isinstance(key, str) and key.startswith("_"):
            continue
        text = _stringify_field(value)
        if text:
            details.append({"label": _humanize_field_name(str(key)), "value": text})
    return details


SUMMARY_STEPS = [
    "Generating note",
    "Structuring the note",
    "Extracting commands",
    "Generating recommendations",
    "Suggesting diagnoses",
]


def _save_progress(note_id: str, step: int, total: int, label: str) -> None:
    key = f"{_PROGRESS_CACHE_KEY_PREFIX}{note_id}"
    try:
        cache = get_cache()
        cache.set(key, json.dumps({"step": step, "total": total, "label": label}))
    except Exception:
        log.exception(f"progress cache save FAILED: key={key}")


def _serialize_condition(condition: Condition) -> dict[str, Any]:
    result: dict[str, Any] = {
        "display": condition.display,
        "clinical_status": condition.clinical_status,
        "coding": [{"system": e.system, "code": e.code, "display": e.display} for e in condition.coding],
    }
    if condition.corresponding_note_problem is not None:
        result["corresponding_note_problem"] = condition.corresponding_note_problem
    return result


def _load_active_patient_conditions(patient_id: str) -> list[ActivePatientCondition]:
    """Return the patient's active problem-list entries, narrowed to the
    fields :func:`prefer_patient_specific_codes` needs.

    Used by :func:`post_generate_summary` (to hint Nabla codes toward the
    patient-specific code already on file) AND by :meth:`get_patient_conditions`
    (the endpoint the frontend's diagnose -> assess belt fetches against).
    Both call sites go through this helper so a problem-list selection
    change can never be visible to one and invisible to the other; without
    that constraint the rewrite hint and the frontend belt would drift and
    a patient's specific code would silently stop landing in their chart.

    PHI note: the returned ``ActivePatientCondition`` carries clinical data;
    callers must not log codes or display strings beyond aggregate counts.
    """
    if not patient_id:
        return []
    conditions = (
        ConditionModel.objects.active().for_patient(patient_id).prefetch_related("codings").order_by("-onset_date")
    )
    results: list[ActivePatientCondition] = []
    for c in conditions:
        codings = list(c.codings.all())
        if not codings:
            continue
        icd10 = next(
            (coding for coding in codings if "icd" in (coding.system or "").lower()),
            None,
        )
        chosen = icd10 or codings[0]
        results.append(
            ActivePatientCondition(
                condition_id=str(c.id),
                code=chosen.code,
                display=chosen.display or c.clinical_status,
                system=chosen.system or "",
            )
        )
    return results


def _latest_sigs_by_medication(medication_dbids: list[int]) -> dict[int, str]:
    """Map each medication dbid to its most recent directions (its "sig").

    Feeds the medication pickers, where a patient can intentionally carry the same
    drug more than once with different directions. Without the sig those options are
    indistinguishable and the wrong one gets stopped or refilled.

    The statement source is what covers a medication recorded through the Medication
    Statement command rather than prescribed: it has no ``Prescription`` row at all,
    so a prescription-only lookup returns nothing for it.

    A prescription wins over a medication statement, mirroring home-app's
    ``Medication.latest_sig``. ``ChangeMedication`` is the third source there but
    is not exposed as a data model by the SDK version this plugin pins, so a sig
    changed only through that command falls back to the prescription's.

    Both querysets are ordered oldest-first and collapsed into a dict, so the
    newest row per medication wins the overwrite and one bulk query per source
    replaces a per-medication lookup.

    PHI note: the returned sigs are clinical data; callers must not log them
    beyond aggregate counts.
    """
    if not medication_dbids:
        return {}
    prescriptions = {
        row["medication_id"]: row["sig_original_input"]
        for row in Prescription.objects.filter(medication_id__in=medication_dbids)
        .active()
        .order_by("dbid")
        .values("medication_id", "sig_original_input")
    }
    # MedicationStatement has no `.active()` / `.committed()` queryset method, so the
    # audit conditions `committed()` would apply are spelled out here. A retracted
    # statement must not supply the text a prescriber reads when choosing what to stop.
    statements = {
        row["medication_id"]: row["sig_original_input"]
        for row in MedicationStatement.objects.filter(
            medication_id__in=medication_dbids,
            committer__isnull=False,
            entered_in_error__isnull=True,
            deleted=False,
        )
        .order_by("dbid")
        .values("medication_id", "sig_original_input")
    }
    return {dbid: (prescriptions.get(dbid) or statements.get(dbid) or "") for dbid in medication_dbids}


def _load_patient_condition_history(patient_id: str) -> list[PatientConditionSnapshot]:
    """Return the patient's committed conditions — active AND inactive (resolved,
    remission, relapse, investigative) — narrowed to what the ICD-10 ranker needs.

    Distinct from :func:`_load_active_patient_conditions` (which is ``.active()``
    only and feeds the legacy rewrite/belt): the ranker uses prior conditions as a
    selection signal and to show provenance ("Resolved 2021"), so this drops the
    ``.active()`` filter and carries ``clinical_status`` / ``onset_date`` /
    ``resolution_date``.

    Best-effort: any ORM error returns ``[]`` so ``/generate-summary`` never dies
    on a condition lookup (mirrors the contract documented in
    ``ap_split._build_active_condition_icd10_index``). PHI: log only counts —
    never codes, displays, or patient identifiers.
    """
    if not patient_id:
        return []
    try:
        conditions = (
            ConditionModel.objects.committed()
            .for_patient(patient_id)
            .prefetch_related("codings")
            .order_by("-onset_date")
        )
        results: list[PatientConditionSnapshot] = []
        for condition in conditions:
            codings = list(condition.codings.all())
            if not codings:
                continue
            icd10 = next((coding for coding in codings if "icd" in (coding.system or "").lower()), None)
            chosen = icd10 or codings[0]
            results.append(
                PatientConditionSnapshot(
                    condition_id=str(condition.id),
                    code=chosen.code or "",
                    display=chosen.display or "",
                    system=chosen.system or "",
                    clinical_status=condition.clinical_status or "",
                    onset_date=condition.onset_date.isoformat() if condition.onset_date else "",
                    resolution_date=condition.resolution_date.isoformat() if condition.resolution_date else "",
                )
            )
        return results
    except Exception:
        log.exception("patient condition history lookup failed for note generation")
        return []


def _match_conditions_to_sections(
    note: ClinicalNote,
    conditions: list[Condition],
) -> dict[str, list[dict[str, Any]]]:
    """Map each note section to its relevant conditions.

    Assessment/plan sections get all conditions. Other sections get conditions
    whose display text appears as a case-insensitive substring in the section text.
    """
    result: dict[str, list[dict[str, Any]]] = {}
    for section in note.sections:
        key = section.key.lower()
        if key in _PLAN_SECTION_KEYS:
            matched = conditions
        else:
            section_lower = section.text.lower()
            matched = [c for c in conditions if c.display.lower() in section_lower]
        if matched:
            result[key] = [_serialize_condition(c) for c in matched]
    return result


def _save_transcript(
    note_id: str,
    items: list[dict[str, Any]],
    *,
    finalized: bool = False,
    provider_id: str = "",
) -> None:
    note_dbid = Note.objects.values_list("dbid", flat=True).get(id=note_id)
    defaults: dict[str, Any] = {"items": items, "finalized": finalized}
    if provider_id:
        defaults["provider_id"] = provider_id
    ScribeTranscript.objects.update_or_create(
        note_id=note_dbid,
        defaults=defaults,
    )


def _load_transcript(note_id: str) -> dict[str, Any]:
    note_dbid = Note.objects.values_list("dbid", flat=True).get(id=note_id)
    row = ScribeTranscript.objects.filter(note_id=note_dbid).values("items", "finalized").first()
    if row:
        return {"items": row["items"], "finalized": row["finalized"], "started": True}
    return {"items": [], "finalized": False, "started": False}


def _save_summary(note_id: str, payload: dict[str, Any]) -> None:
    note_dbid = Note.objects.values_list("dbid", flat=True).get(id=note_id)
    defaults: dict[str, Any] = {
        "note_data": payload.get("note") or {},
        "commands": payload.get("commands") or [],
        "approved": payload.get("approved", False),
        "recommendations": payload.get("recommendations") or [],
        "unmatched_conditions": payload.get("unmatched_conditions") or [],
        "diagnosis_suggestions": payload.get("diagnosis_suggestions") or {},
    }
    # One-way latch: was_finalized goes True the first time approved=True
    # is written and is never reset to False. Achieved by only putting it
    # in defaults when approved is True; update_or_create leaves the column
    # alone when the key isn't in defaults.
    if payload.get("approved"):
        defaults["was_finalized"] = True
    if "selected_template_name" in payload:
        defaults["selected_template_name"] = payload["selected_template_name"] or ""
    if "mode" in payload:
        defaults["mode"] = payload["mode"] or ""
    if "raw_response" in payload:
        defaults["raw_response"] = payload["raw_response"]
    if "raw_normalized_response" in payload:
        defaults["raw_normalized_response"] = payload["raw_normalized_response"]
    ScribeSummary.objects.update_or_create(note_id=note_dbid, defaults=defaults)


def _summary_is_approved(note_id: str) -> bool:
    """True when the stored Scribe summary for the note is approved."""
    note_dbid = Note.objects.values_list("dbid", flat=True).get(id=note_id)
    approved = ScribeSummary.objects.filter(note_id=note_dbid).values_list("approved", flat=True).first()
    return approved is True


def _infer_mode_for_heal(note_dbid: int) -> str:
    """Pick the user's mode from explicit session artifacts. '' means no signal — don't heal.

    Only an explicit Start (audit event) or an existing transcript resolves a
    mode. Committed commands are NOT a signal: KOALA-5512 — the common
    enter-orders/vitals-then-dictate workflow leaves a note with user content
    but no recording, and inferring 'manual' there persisted permanently and
    hid Start AI Scribe, blocking AI dictation with no way back.
    """
    events = (ScribeAuditLog.objects.filter(note_id=note_dbid).values_list("events", flat=True).first()) or []
    last_start = ""
    for event in events:
        event_type = event.get("type") if isinstance(event, dict) else None
        if event_type == "START_AI":
            last_start = "ai"
        elif event_type == "START_MANUAL":
            last_start = "manual"
        elif event_type in ("START_AI_FAILED", "START_MANUAL_FAILED"):
            last_start = ""
    if last_start:
        return last_start
    if ScribeTranscript.objects.filter(note_id=note_dbid).values_list("items", flat=True).first():
        return "ai"
    return ""


def _reconcile_committed_alert_facility(
    commands: list[dict[str, Any]], note_id: str, allowed_commands: set[str]
) -> None:
    """Make the Alert Facility value shown for COMMITTED commands match the committed record.

    The Scribe cache can hold a fabricated/default ``alert_facility`` that was never written to
    the chart (e.g. stamped by a post-launch re-generation, or carried forward on an edit-save).
    For a committed command the committed ``CommandMetadata`` is the source of truth: show its
    value when present, and show nothing when absent (a pre-feature command). Uncommitted (draft)
    commands are left alone so their working value keeps showing. Mutates ``commands`` in place —
    display-only; the persisted cache row is not rewritten.
    """
    if not allowed_commands:
        return
    applicable_uuids = [
        str(c["command_uuid"])
        for c in commands
        if isinstance(c, dict) and c.get("command_type") in allowed_commands and c.get("command_uuid")
    ]
    if not applicable_uuids:
        return

    from canvas_sdk.v1.data.command import Command, CommandMetadata

    committed_uuids = {
        str(cid)
        for cid in Command.objects.filter(note__id=note_id, id__in=applicable_uuids)
        .exclude(state="entered_in_error")
        .values_list("id", flat=True)
    }
    if not committed_uuids:
        return
    value_by_uuid = {
        str(meta["command__id"]): meta["value"]
        for meta in CommandMetadata.objects.filter(command__id__in=committed_uuids, key="alert_facility").values(
            "command__id", "value"
        )
    }
    for command in commands:
        if not isinstance(command, dict) or command.get("command_type") not in allowed_commands:
            continue
        uuid = str(command.get("command_uuid") or "")
        if uuid not in committed_uuids:
            continue  # uncommitted draft — keep its working value
        data = command.get("data")
        if not isinstance(data, dict):
            continue
        if uuid in value_by_uuid:
            data["alert_facility"] = value_by_uuid[uuid] == "Yes"
        else:
            data.pop("alert_facility", None)


def _load_summary(note_id: str, alert_facility_commands: set[str]) -> dict[str, Any] | None:
    note_dbid = Note.objects.values_list("dbid", flat=True).get(id=note_id)
    row = (
        ScribeSummary.objects.filter(note_id=note_dbid)
        .values(
            "note_data",
            "commands",
            "approved",
            "was_finalized",
            "recommendations",
            "unmatched_conditions",
            "diagnosis_suggestions",
            "selected_template_name",
            "mode",
        )
        .first()
    )
    if not row:
        return None
    mode = row["mode"] or ""
    if not mode:
        inferred = _infer_mode_for_heal(note_dbid)
        if inferred:
            updated = ScribeSummary.objects.filter(note_id=note_dbid, mode="").update(mode=inferred)
            if updated:
                mode = inferred
    commands = row["commands"] or []
    recommendations = row["recommendations"] or []
    # Reconcile BOTH surfaces against the committed record. _inject stamps a
    # per-type default onto commands and recommendations alike, so both can
    # carry a fabricated value that must be re-derived once a card is committed.
    # (An unaccepted recommendation has no committed command_uuid and is left
    # untouched, so it keeps its in-flight default.)
    _reconcile_committed_alert_facility(commands, note_id, alert_facility_commands)
    _reconcile_committed_alert_facility(recommendations, note_id, alert_facility_commands)
    return {
        "note": row["note_data"] or None,
        "commands": commands,
        "approved": row["approved"],
        "was_finalized": row["was_finalized"],
        "recommendations": recommendations,
        "unmatched_conditions": row["unmatched_conditions"] or [],
        "diagnosis_suggestions": row["diagnosis_suggestions"] or {},
        "selected_template_name": row["selected_template_name"] or None,
        "mode": mode or None,
    }


# Carry-forward maps the frontend section kind to the ScribeSummary proposal
# command_type. NOTE: these are the plugin's own command_types, NOT the official
# Canvas command schema_keys ("exam" / "ros") — we deliberately read ScribeSummary
# (Scribe-created commands only) so the official commands can never be surfaced.
_EXAM_KIND_TO_COMMAND_TYPE = {
    "physical_exam": "physical_exam",
    "ros": "ros",
    "mental_status_exam": "mental_status_exam",
}


def _last_exam_sections(note_uuid: str, staff_id: str, kind: str) -> list[dict[str, str]]:
    """Return the {key,title,text} sections of the most recent prior Physical Exam /
    Review of Systems the provider documented in Scribe.

    Scope: the patient's prior notes where the logged-in staff is the note provider
    (the "last note I was the provider on"), most recent ``datetime_of_service``
    first, excluding the current note. The first such note whose ``ScribeSummary``
    holds a non-empty PE/ROS command wins.

    Best-effort, mirroring ``carry_forward.py``: any failure returns ``[]`` so the
    caller degrades to "no prior exam found" rather than raising. ``note.id`` is the
    only identifier logged — never patient/clinical content.
    """
    command_type = _EXAM_KIND_TO_COMMAND_TYPE.get(kind)
    if not command_type or not staff_id:
        return []
    try:
        patient_id = Note.objects.values_list("patient__id", flat=True).get(id=note_uuid)
    except Note.DoesNotExist:
        return []
    if not patient_id:
        return []
    try:
        # Cap the scan: the carry-forward target is almost always one of the most
        # recent encounters; an unbounded scan over a long chart is wasteful.
        prior_dbids = list(
            Note.objects.filter(patient__id=patient_id, provider__id=staff_id)
            .exclude(id=note_uuid)
            .order_by("-datetime_of_service")
            .values_list("dbid", flat=True)[:50]
        )
    except Exception:
        log.exception("last-exam: prior-note query failed for note %s", note_uuid)
        return []
    if not prior_dbids:
        return []
    try:
        summaries = {
            row["note_id"]: row["commands"]
            for row in ScribeSummary.objects.filter(note_id__in=prior_dbids).values("note_id", "commands")
        }
        for dbid in prior_dbids:  # most-recent first
            commands = summaries.get(dbid)
            if not isinstance(commands, list):
                continue
            for cmd in commands:
                if not isinstance(cmd, dict) or cmd.get("command_type") != command_type:
                    continue
                raw_data = cmd.get("data")
                data = raw_data if isinstance(raw_data, dict) else {}
                raw_sections = data.get("sections")
                if not isinstance(raw_sections, list):
                    continue
                sections = [
                    {"key": s.get("key", ""), "title": s.get("title", ""), "text": s.get("text", "")}
                    for s in raw_sections
                    if isinstance(s, dict) and (s.get("title") or s.get("text"))
                ]
                if sections:
                    return sections
    except Exception:
        log.exception("last-exam: summary query/parse failed for note %s", note_uuid)
    return []


# The three section kinds the provider can merge a visit template into. Each row is
# (field on the resolved template dict holding the scaffold, section_key to stamp when
# the merge has to create the command, label for the LLM prompt and the log line).
# NOTE: the eval harness mirrors this in evaluations/exam_merge/case.py, but against the
# raw secret fields (ros_template / pe_template / mse_template) rather than the parsed
# ones _load_templates produces.
_EXAM_MERGE_SPECS: dict[str, tuple[str, str, str]] = {
    "ros": ("ros_sections", "_ros", "Review of Systems"),
    "physical_exam": ("pe_sections", "physical_exam", "Physical Exam"),
    "mental_status_exam": ("mse_sections", "mental_status_exam", "Mental Status Exam"),
}


def _clean_template_sections(raw: Any) -> list[dict[str, str]]:
    """Coerce a template scaffold into {key,title,text} dicts.

    Anything that is not a list of dicts collapses to an empty list and the caller
    skips the merge. The scaffold now comes from the VisitTemplates secret rather than
    the request body, but the coercion stays because a malformed secret is just as
    capable of putting a non-string in front of ``normalize_title``.
    """
    if not isinstance(raw, list):
        return []
    return [
        {"key": str(s.get("key", "")), "title": str(s.get("title", "")), "text": str(s.get("text", ""))}
        for s in raw
        if isinstance(s, dict)
    ]


def _saved_template_name(note_uuid: str) -> str:
    """The visit template name on the saved summary row, or "" if unavailable."""
    try:
        note_dbid = Note.objects.values_list("dbid", flat=True).get(id=note_uuid)
        row = ScribeSummary.objects.filter(note_id=note_dbid).values("selected_template_name").first()
    except Exception:
        log.exception("merge-exam-template: could not read the saved template name")
        return ""
    return str((row or {}).get("selected_template_name") or "")


def _resolve_merge_template(secrets: dict[str, str], note_uuid: str, requested_name: Any) -> dict[str, Any] | None:
    """Find the note's visit template among the operator-configured ones.

    The scaffold is never taken from the request body. The client may pass a name,
    because the debounced autosave can lag a click by half a second, but that name is
    only ever used to look up a template from the VisitTemplates secret. A hostile body
    can therefore pick a different configured template but cannot inject exam text.
    """
    name = str(requested_name or "").strip() or _saved_template_name(note_uuid)
    if not name:
        return None
    for template in _load_templates(secrets):
        if str(template.get("name", "")).strip() == name:
            return template
    return None


def _merge_note_sections(note_uuid: str) -> list[dict[str, str]]:
    """The note's other sections, for the merge's do-not-contradict rule.

    At generation these came straight off the live note object. On demand they come from
    the saved summary row instead, which is the same data plus any edits the provider has
    made since. It is prompt context only, so drift is not fatal.
    """
    try:
        note_dbid = Note.objects.values_list("dbid", flat=True).get(id=note_uuid)
        row = ScribeSummary.objects.filter(note_id=note_dbid).values("note_data").first()
    except Exception:
        log.exception("merge-exam-template: could not read the note sections")
        return []
    sections = ((row or {}).get("note_data") or {}).get("sections")
    if not isinstance(sections, list):
        return []
    return [{"key": str(s.get("key", "")), "text": str(s.get("text", ""))} for s in sections if isinstance(s, dict)]


def _merge_exam_kind(
    kind: str,
    template_sections: list[dict[str, str]],
    encounter_sections: list[dict[str, Any]],
    *,
    note_uuid: str,
    api_key: str,
    note_sections: list[dict[str, str]] | None = None,
) -> dict[str, Any] | None:
    """Merge one section kind's template scaffold into the card's current sections.

    Returns the ``data`` payload to put on the command, or ``None`` when the merge did
    not happen (the LLM failed twice, or its output failed validation). ``None`` means
    leave the card exactly as it is: there is no deterministic fallback, because the one
    we had emitted a fabricated normal exam.

    Three reference keys ride along so the card's undo works without another call.
    ``encounter_sections`` is the pre-merge content, ``reconciled_sections`` is what this
    produced, and ``template_removed`` tracks which of the two the card is showing. Once
    both exist, undo and redo are local swaps and cost nothing.
    """
    _field, _section_key, label = _EXAM_MERGE_SPECS[kind]
    sections, merged = reconcile_sections(
        template_sections,
        encounter_sections,
        api_key,
        label,
        note_sections=note_sections or [],
    )

    if not merged:
        reason = "no_api_key" if not api_key else "llm_failed"
        if note_uuid:
            audit_event(note_uuid, "TEMPLATE_MERGE_SKIPPED", {"kind": kind, "reason": reason})
        return None

    if note_uuid:
        audit_event(
            note_uuid,
            "TEMPLATE_RECONCILED",
            {
                "kind": kind,
                "template_section_count": len(template_sections),
                # Named for the generation-time original. It now counts the card's
                # pre-merge rows, which are Nabla's output only until the provider edits.
                "encounter_section_count": len(encounter_sections),
                "updated_count": sum(1 for s in sections if s.get("updated")),
                # Clause-level, because a row marked updated=true can still carry
                # unearned template wording. Row counts undercounted this ~7x.
                "template_clause_count": sum(
                    1 for s in sections for c in (s.get("clauses") or []) if c.get("provenance") == "template"
                ),
            },
        )

    return {
        "sections": sections,
        # Independent copies so a later edit to ``sections`` cannot alias into the
        # reference the undo restores from.
        "encounter_sections": [dict(s) for s in encounter_sections],
        "reconciled_sections": [dict(s) for s in sections],
        "template_removed": False,
    }


def _load_assignees() -> list[dict[str, Any]]:
    """Load active staff members and teams for task assignment."""
    assignees: list[dict[str, Any]] = []
    for s in (
        Staff.objects.filter(active=True).order_by("last_name", "first_name").values("dbid", "first_name", "last_name")
    ):
        label = f"{s['first_name']} {s['last_name']}".strip()
        assignees.append({"type": "staff", "id": s["dbid"], "label": label})
    for t in Team.objects.all().order_by("name").values("dbid", "name"):
        assignees.append({"type": "team", "id": t["dbid"], "label": t["name"]})
    return assignees


def _load_templates(secrets: dict[str, str]) -> list[dict[str, Any]]:
    """Load and resolve visit templates from secrets config.

    Every stage degrades on its own. A template naming a questionnaire that does not
    exist on this instance, a malformed entry, or an unavailable reference table costs
    only the thing that failed — never the Scribe tab, which is what happens if this
    raises (see ``_load_initial_data``).
    """
    raw = secrets.get(Constants.SECRET_VISIT_TEMPLATES, "{}")
    try:
        config = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        log.warning("visit-templates: malformed JSON in %s secret", Constants.SECRET_VISIT_TEMPLATES)
        return []

    # An operator can legally write valid JSON of the wrong shape; treat that as "no
    # templates" rather than letting an AttributeError escape.
    if not isinstance(config, dict):
        log.warning("visit-templates: %s must be a JSON object", Constants.SECRET_VISIT_TEMPLATES)
        return []
    raw_templates = config.get("templates") or []
    if not isinstance(raw_templates, list):
        log.warning("visit-templates: 'templates' must be a list")
        return []
    templates_config: list[dict[str, Any]] = [t for t in raw_templates if isinstance(t, dict)]
    if len(templates_config) != len(raw_templates):
        log.warning(
            "visit-templates: skipped %d entr(ies) that were not objects", len(raw_templates) - len(templates_config)
        )
    if not templates_config:
        return []

    all_cpt_codes: set[str] = set()
    for tmpl in templates_config:
        for code in tmpl.get("charges") or []:
            code = str(code).strip()
            if code:
                all_cpt_codes.add(code)

    cdm_by_code: dict[str, Any] = {}
    if all_cpt_codes:
        try:
            for record in ChargeDescriptionMaster.objects.filter(cpt_code__in=all_cpt_codes):
                cdm_by_code[record.cpt_code] = record
        except Exception:
            log.exception("visit-templates: charge lookup failed; templates will carry no charges")

    all_q_names: list[str] = []
    for tmpl in templates_config:
        all_q_names.extend(str(n) for n in (tmpl.get("questionnaires") or []))

    q_by_name: dict[str, Any] = {}
    if all_q_names:
        try:
            q_filter = Q()
            for qn in set(all_q_names):
                q_filter |= Q(name__iexact=qn)
            for q_obj in QuestionnaireModel.objects.filter(q_filter, status="AC"):
                q_by_name[q_obj.name.lower()] = q_obj
        except Exception:
            log.exception("visit-templates: questionnaire lookup failed; templates will carry none")
        missing = sorted({n for n in all_q_names if n.lower() not in q_by_name})
        if missing:
            # One aggregated line rather than one per template per name: the same handful
            # of names repeat across templates and drowned the log.
            log.warning(
                "visit-templates: %d questionnaire(s) named in %s are not active on this "
                "instance and will be skipped: %s",
                len(missing),
                Constants.SECRET_VISIT_TEMPLATES,
                ", ".join(repr(n) for n in missing),
            )

    result_templates: list[dict[str, Any]] = []
    missing_codes: set[str] = set()
    for tmpl in templates_config:
        template_name = str(tmpl.get("name") or "")
        try:
            resolved: list[dict[str, Any]] = []
            for q_name in tmpl.get("questionnaires") or []:
                q_obj = q_by_name.get(str(q_name).lower())
                if not q_obj:
                    # Already reported once, aggregated, above.
                    continue
                try:
                    resolved.append(resolve_questionnaire_definition(q_obj))
                except Exception:
                    log.exception("visit-templates: failed to resolve %r", q_name)
            ros_sections: list[dict[str, str]] | None = None
            if raw_ros := tmpl.get("ros_template"):
                ros_sections = parse_ros_subsections(raw_ros)
            pe_sections: list[dict[str, str]] | None = None
            if raw_pe := tmpl.get("pe_template"):
                pe_sections = parse_ros_subsections(raw_pe)
            mse_sections: list[dict[str, str]] | None = None
            if raw_mse := tmpl.get("mse_template"):
                mse_sections = parse_ros_subsections(raw_mse)
            resolved_charges: list[dict[str, str]] = []
            for code in tmpl.get("charges") or []:
                code = str(code).strip()
                record = cdm_by_code.get(code)
                if not record:
                    missing_codes.add(code)
                    continue
                resolved_charges.append({"cpt_code": record.cpt_code, "description": record.short_name or record.name})
            result_templates.append(
                {
                    "name": template_name,
                    "questionnaires": resolved,
                    "ros_sections": ros_sections,
                    "pe_sections": pe_sections,
                    "mse_sections": mse_sections,
                    "is_psychiatry": NablaBackend.is_psychiatry_template(template_name),
                    "charges": resolved_charges,
                }
            )
        except Exception:
            # One bad template must not cost the operator every other template, nor the
            # Scribe tab.
            log.exception("visit-templates: skipping template %r after an unexpected error", template_name)

    if missing_codes:
        log.warning(
            "visit-templates: %d charge code(s) not in the Charge Description Master and will be skipped: %s",
            len(missing_codes),
            ", ".join(repr(c) for c in sorted(missing_codes)),
        )

    return result_templates


def _degrade(label: str, load: Callable[[], Any], fallback: Any) -> Any:
    """Run one initial-data loader, falling back rather than taking the tab down.

    ``_load_initial_data`` feeds the Scribe UI's first render and is called unguarded by
    ``ScribeView``. Without this, an operator-set secret of the wrong shape, or a
    reference table being briefly unavailable, means a provider opens the note to
    nothing at all. Losing the template dropdown is recoverable; losing the tab is not.
    """
    try:
        return load()
    except Exception:
        log.exception("scribe initial data: %s failed to load, continuing without it", label)
        return fallback


def _load_initial_data(note_id: str, secrets: dict[str, str]) -> dict[str, Any]:
    """Compile all data needed for the Scribe UI initial render.

    Each contributor degrades independently, so one failing costs only its own section.
    """
    return {
        "transcript": _degrade(
            "transcript", lambda: _load_transcript(note_id), {"items": [], "finalized": False, "started": False}
        ),
        "summary": _degrade(
            "summary",
            lambda: _load_summary(note_id, parse_alert_facility_commands(secrets.get("AlertFacilityCommands"))),
            None,
        ),
        "assignees": _degrade("assignees", _load_assignees, []),
        "templates": _degrade("templates", lambda: _load_templates(secrets), []),
        "exam_merge_kinds": _degrade(
            "exam_merge_kinds",
            lambda: sorted(parse_exam_merge_kinds(secrets.get(Constants.SECRET_SCRIBE_EXAM_TEMPLATE_MERGE))),
            [],
        ),
        # Same gate post_fill_questionnaires enforces, sent up front so the card can
        # hide "Fill from transcript" instead of offering a button that always fails.
        "questionnaire_fill_enabled": _degrade(
            "questionnaire_fill_enabled",
            lambda: questionnaire_fill_enabled(
                secrets.get(Constants.SECRET_SCRIBE_QUESTIONNAIRE_FILL_STAFFERS, ""), _note_provider_id(note_id)
            ),
            True,
        ),
    }


def _parse_transcript(data: dict[str, Any]) -> Transcript:
    items: list[TranscriptItem] = []
    for item in data.get("items", []):
        items.append(
            TranscriptItem(
                text=str(item.get("text", "")),
                speaker=str(item.get("speaker", "")),
                start_offset_ms=int(item.get("start_offset_ms", 0)),
                end_offset_ms=int(item.get("end_offset_ms", 0)),
                item_id=str(item.get("item_id", "")),
                is_final=bool(item.get("is_final", True)),
            )
        )
    return Transcript(items=items)


def _parse_patient_context(data: dict[str, Any]) -> PatientContext | None:
    ctx = data.get("patient_context")
    if ctx is None:
        return None
    diagnoses = [
        CodingEntry(
            system=str(d.get("system", "")),
            code=str(d.get("code", "")),
            display=str(d.get("display", "")),
        )
        for d in ctx.get("encounter_diagnoses", [])
    ]
    return PatientContext(
        name=str(ctx.get("name", "")),
        birth_date=str(ctx.get("birth_date", "")),
        gender=str(ctx.get("gender", "")),
        encounter_diagnoses=diagnoses,
    )


def _parse_note(data: dict[str, Any]) -> ClinicalNote:
    sections = [
        NoteSection(
            key=str(s.get("key", "")),
            title=str(s.get("title", "")),
            text=str(s.get("text", "")),
        )
        for s in data.get("sections", [])
    ]
    return ClinicalNote(title=str(data.get("title", "")), sections=sections)


def _note_provider_id(note_uuid: str | None) -> str | None:
    """The note's provider (prescriber) staff id, or None. Used to gate the
    prescription dispense-field engine against the allowlist secret."""
    if not note_uuid:
        return None
    try:
        provider_id = Note.objects.values_list("provider__id", flat=True).get(id=note_uuid)
    except Note.DoesNotExist:
        return None
    except Exception:
        # Unexpected query failure (DB/ORM): degrade gracefully to the gated-off
        # path, but surface it to Sentry so we can tell *why* the engine is off.
        log.exception("dispense-gate: provider lookup failed for note %s", note_uuid)
        return None
    return str(provider_id) if provider_id is not None else None


NO_TRANSCRIPT_ERROR = (
    "No conversation was captured in this recording. You can resume recording, start again, or switch to manual."
)

APPROVED_NOTE_CODE = "approved_note"
APPROVED_NOTE_ERROR = "This note is already approved. Generating again clears the approval."


class ScribeSessionView(StaffSessionAuthMixin, SimpleAPI):
    """Scribe session management API."""

    PREFIX = "/scribe-session"

    @api.get("/debug-cache")
    def get_debug_cache(self) -> list[Union[Response, Effect]]:
        note_id = self.request.query_params.get("note_id", "")
        if not note_id:
            return [JSONResponse({"error": "note_id is required"}, status_code=HTTPStatus.BAD_REQUEST)]
        try:
            note_dbid = Note.objects.values_list("dbid", flat=True).get(id=note_id)
        except Note.DoesNotExist:
            return [JSONResponse({"error": "Note not found"}, status_code=HTTPStatus.NOT_FOUND)]
        transcript_row = (
            ScribeTranscript.objects.filter(note_id=note_dbid)
            .values(
                "items",
                "finalized",
                "provider_id",
                "updated_at",
            )
            .first()
        )
        summary_row = (
            ScribeSummary.objects.filter(note_id=note_dbid)
            .values(
                "note_data",
                "commands",
                "recommendations",
                "unmatched_conditions",
                "diagnosis_suggestions",
                "approved",
                "selected_template_name",
                "mode",
                "raw_response",
                "raw_normalized_response",
                "updated_at",
            )
            .first()
        )
        audit_row = (
            ScribeAuditLog.objects.filter(note_id=note_dbid)
            .values(
                "events",
                "updated_at",
            )
            .first()
        )
        # Serialize datetimes to ISO strings.
        for row in (transcript_row, summary_row, audit_row):
            if row and "updated_at" in row and row["updated_at"]:
                row["updated_at"] = row["updated_at"].isoformat()
        return [
            JSONResponse(
                {
                    "note_dbid": note_dbid,
                    "transcript": transcript_row,
                    "summary": summary_row,
                    "audit_log": audit_row,
                },
                status_code=HTTPStatus.OK,
            )
        ]

    @api.delete("/debug-cache")
    def delete_debug_cache(self) -> list[Union[Response, Effect]]:
        note_id = self.request.query_params.get("note_id", "")
        if not note_id:
            return [JSONResponse({"error": "note_id is required"}, status_code=HTTPStatus.BAD_REQUEST)]
        key_type = self.request.query_params.get("type", "all")
        try:
            note_dbid = Note.objects.values_list("dbid", flat=True).get(id=note_id)
            if key_type in ("all", "transcript"):
                ScribeTranscript.objects.filter(note_id=note_dbid).delete()
            if key_type in ("all", "summary"):
                ScribeSummary.objects.filter(note_id=note_dbid).delete()
            if key_type in ("all", "audit_log"):
                ScribeAuditLog.objects.filter(note_id=note_dbid).delete()
        except Note.DoesNotExist:
            pass
        except Exception:
            log.exception(f"debug cache delete FAILED: note_id={note_id}")
            return [JSONResponse({"error": "Cache delete failed"}, status_code=HTTPStatus.INTERNAL_SERVER_ERROR)]
        return [JSONResponse({"status": "ok", "deleted": key_type}, status_code=HTTPStatus.OK)]

    @api.put("/debug-cache")
    def put_debug_cache(self) -> list[Union[Response, Effect]]:
        """Update a model record's fields for debugging/testing."""
        try:
            body: dict[str, Any] = json.loads(self.request.body)
        except (json.JSONDecodeError, ValueError):
            return [JSONResponse({"error": "Invalid JSON"}, status_code=HTTPStatus.BAD_REQUEST)]
        note_id = body.get("note_id", "")
        model_type = body.get("type", "")
        fields = body.get("fields", {})
        if not note_id or not model_type or not fields:
            return [
                JSONResponse({"error": "note_id, type, and fields are required"}, status_code=HTTPStatus.BAD_REQUEST)
            ]
        model_map: dict[str, type[ScribeTranscript] | type[ScribeSummary] | type[ScribeAuditLog]] = {
            "transcript": ScribeTranscript,
            "summary": ScribeSummary,
            "audit_log": ScribeAuditLog,
        }
        model_cls = model_map.get(model_type)
        if not model_cls:
            return [JSONResponse({"error": f"Unknown type: {model_type}"}, status_code=HTTPStatus.BAD_REQUEST)]
        try:
            note_dbid = Note.objects.values_list("dbid", flat=True).get(id=note_id)
            # Filter out non-editable fields.
            fields.pop("updated_at", None)
            model_cls.objects.update_or_create(note_id=note_dbid, defaults=fields)
        except Note.DoesNotExist:
            return [JSONResponse({"error": "Note not found"}, status_code=HTTPStatus.NOT_FOUND)]
        except Exception:
            log.exception(f"debug cache update FAILED: note_id={note_id}, type={model_type}")
            return [JSONResponse({"error": "Update failed"}, status_code=HTTPStatus.INTERNAL_SERVER_ERROR)]
        return [JSONResponse({"status": "ok"}, status_code=HTTPStatus.OK)]

    @api.get("/config")
    def get_config(self) -> list[Union[Response, Effect]]:
        try:
            backend = get_backend_from_secrets(self.secrets)
        except ScribeError as exc:
            return [JSONResponse({"error": str(exc)}, status_code=HTTPStatus.BAD_REQUEST)]
        try:
            staff_id = self.request.headers.get("canvas-logged-in-user-id")
            config = backend.get_transcription_config(user_external_id=staff_id)
        except ScribeError as exc:
            return [JSONResponse({"error": str(exc)}, status_code=HTTPStatus.INTERNAL_SERVER_ERROR)]
        return [JSONResponse(config, status_code=HTTPStatus.OK)]

    @api.get("/dictation-config")
    def get_dictation_config(self) -> list[Union[Response, Effect]]:
        """Return the Nabla dictate-ws config for talking into a single field post-generation.

        Mirrors ``/config`` but for the separate dictation endpoint. Provides the
        same per-user Nabla WS credentials; a backend that does not support
        dictation raises ScribeError (→ 500). The field text/caret is supplied
        client-side, so no note_id is needed here.
        """
        try:
            backend = get_backend_from_secrets(self.secrets)
        except ScribeError as exc:
            return [JSONResponse({"error": str(exc)}, status_code=HTTPStatus.BAD_REQUEST)]
        try:
            staff_id = self.request.headers.get("canvas-logged-in-user-id")
            config = backend.get_dictation_config(user_external_id=staff_id)
        except ScribeError as exc:
            return [JSONResponse({"error": str(exc)}, status_code=HTTPStatus.INTERNAL_SERVER_ERROR)]
        return [JSONResponse(config, status_code=HTTPStatus.OK)]

    @api.get("/transcript")
    def get_transcript(self) -> list[Union[Response, Effect]]:
        note_id = self.request.query_params.get("note_id", "")
        if not note_id:
            return [JSONResponse({"error": "note_id is required"}, status_code=HTTPStatus.BAD_REQUEST)]
        data = _load_transcript(note_id)
        return [JSONResponse(data, status_code=HTTPStatus.OK)]

    @api.post("/save-transcript")
    def post_save_transcript(self) -> list[Union[Response, Effect]]:
        try:
            data: dict[str, Any] = json.loads(self.request.body)
        except (json.JSONDecodeError, ValueError) as exc:
            return [JSONResponse({"error": f"Invalid JSON: {exc}"}, status_code=HTTPStatus.BAD_REQUEST)]
        note_id = str(data.get("note_id", ""))
        if not note_id:
            return [JSONResponse({"error": "note_id is required"}, status_code=HTTPStatus.BAD_REQUEST)]
        if denial := _authorize_edit(note_id, self.request):
            return [denial]
        staff_id = self.request.headers.get("canvas-logged-in-user-id") or ""
        items = data.get("transcript", {}).get("items", [])
        finalized = bool(data.get("finalized", False))
        _save_transcript(note_id, items, finalized=finalized, provider_id=staff_id)
        return [JSONResponse({"status": "ok"}, status_code=HTTPStatus.OK)]

    @api.get("/summary")
    def get_summary(self) -> list[Union[Response, Effect]]:
        note_id = self.request.query_params.get("note_id", "")
        if not note_id:
            return [JSONResponse({"error": "note_id is required"}, status_code=HTTPStatus.BAD_REQUEST)]
        data = _load_summary(note_id, parse_alert_facility_commands(self.secrets.get("AlertFacilityCommands")))
        if data is None:
            return [
                JSONResponse(
                    {"note": None, "commands": [], "approved": False, "was_finalized": False}, status_code=HTTPStatus.OK
                )
            ]
        return [JSONResponse(data, status_code=HTTPStatus.OK)]

    @api.get("/last-exam")
    def get_last_exam(self) -> list[Union[Response, Effect]]:
        """Carry-forward source: the most recent prior Physical Exam / Review of
        Systems the provider documented in Scribe (last note they were the provider
        on). Returns ``{"sections": [...]}`` ([] when none found). ``kind`` is
        ``physical_exam`` | ``ros``.
        """
        note_uuid = str(self.request.query_params.get("note_id", ""))
        kind = str(self.request.query_params.get("kind", ""))
        # Edit-gate: carry-forward overwrites the working note, so it's provider-only.
        if denial := _authorize_edit(note_uuid, self.request):
            return [denial]
        if kind not in _EXAM_KIND_TO_COMMAND_TYPE:
            return [JSONResponse({"error": "invalid kind"}, status_code=HTTPStatus.BAD_REQUEST)]
        headers = getattr(self.request, "headers", {}) or {}
        staff_id = headers.get("canvas-logged-in-user-id") or ""
        sections = _last_exam_sections(note_uuid, staff_id, kind)
        return [JSONResponse({"sections": sections}, status_code=HTTPStatus.OK)]

    @api.post("/merge-exam-template")
    def post_merge_exam_template(self) -> list[Union[Response, Effect]]:
        """Merge the note's visit-template exam scaffold into one card's sections.

        Provider-initiated. Generation leaves the exam as the AI produced it, and this
        runs only when the provider asks for the template defaults, so no template
        wording enters a note unless somebody chose it.

        ``sections`` in the body is whatever the card holds right now, which means edits
        made before the click are merged into rather than discarded.

        A merge that cannot happen returns 200 with ``merged: false`` and a reason,
        rather than an error status. The frontend has to tell the provider what happened:
        they waited several seconds for this, so a silent no-op is not acceptable the way
        it is for carry-forward.
        """
        try:
            data: dict[str, Any] = json.loads(self.request.body)
        except (json.JSONDecodeError, ValueError) as exc:
            return [JSONResponse({"error": f"Invalid JSON: {exc}"}, status_code=HTTPStatus.BAD_REQUEST)]

        note_uuid = str(data.get("note_id", ""))
        # Edit-gate: this rewrites the working note, so it is provider-only.
        if denial := _authorize_edit(note_uuid, self.request):
            return [denial]

        kind = str(data.get("kind", ""))
        if kind not in _EXAM_MERGE_SPECS:
            return [JSONResponse({"error": "invalid kind"}, status_code=HTTPStatus.BAD_REQUEST)]

        def refused(reason: str) -> list[Union[Response, Effect]]:
            return [JSONResponse({"merged": False, "reason": reason}, status_code=HTTPStatus.OK)]

        if kind not in parse_exam_merge_kinds(self.secrets.get(Constants.SECRET_SCRIBE_EXAM_TEMPLATE_MERGE)):
            return refused("not_enabled")

        template = _resolve_merge_template(self.secrets, note_uuid, data.get("selected_template_name"))
        if template is None:
            return refused("no_template")

        # MSE only exists on a psychiatry visit, gated on the visit template the
        # operator picked rather than on section presence.
        if kind == "mental_status_exam" and not template.get("is_psychiatry"):
            return refused("not_psychiatry")

        field, _section_key, _label = _EXAM_MERGE_SPECS[kind]
        template_sections = _clean_template_sections(template.get(field))
        if not template_sections:
            return refused("no_template_exam")

        raw_sections = data.get("sections")
        encounter_sections = _clean_template_sections(raw_sections)
        if not encounter_sections and isinstance(raw_sections, list) and raw_sections:
            return [JSONResponse({"error": "malformed sections"}, status_code=HTTPStatus.BAD_REQUEST)]

        merged_data = _merge_exam_kind(
            kind,
            template_sections,
            encounter_sections,
            note_uuid=note_uuid,
            api_key=self.secrets.get("AnthropicAPIKey", ""),
            # Rule 5 needs these: a denial is wrong when another section of the same
            # note positively records the finding.
            note_sections=_merge_note_sections(note_uuid),
        )
        if merged_data is None:
            return refused("merge_failed")

        return [JSONResponse({"merged": True, **merged_data}, status_code=HTTPStatus.OK)]

    @api.post("/save-summary")
    def post_save_summary(self) -> list[Union[Response, Effect]]:
        try:
            data: dict[str, Any] = json.loads(self.request.body)
        except (json.JSONDecodeError, ValueError) as exc:
            return [JSONResponse({"error": f"Invalid JSON: {exc}"}, status_code=HTTPStatus.BAD_REQUEST)]
        note_id = str(data.get("note_id", ""))
        if not note_id:
            return [JSONResponse({"error": "note_id is required"}, status_code=HTTPStatus.BAD_REQUEST)]
        if denial := _authorize_save_summary(note_id, self.request):
            return [denial]
        payload: dict[str, Any] = {
            "note": data.get("note", {}),
            "commands": data.get("commands", []),
            "approved": bool(data.get("approved", False)),
        }
        if "recommendations" in data:
            payload["recommendations"] = data["recommendations"]
        if "unmatched_conditions" in data:
            payload["unmatched_conditions"] = data["unmatched_conditions"]
        if "diagnosis_suggestions" in data:
            payload["diagnosis_suggestions"] = data["diagnosis_suggestions"]
        if "interaction_warnings" in data:
            payload["interaction_warnings"] = data["interaction_warnings"]
        if "selected_template_name" in data:
            payload["selected_template_name"] = data["selected_template_name"]
        if "mode" in data:
            payload["mode"] = data["mode"]
        _save_summary(note_id, payload)
        return [JSONResponse({"status": "ok"}, status_code=HTTPStatus.OK)]

    @api.post("/configure-command-buttons")
    def post_configure_command_buttons(self) -> list[Union[Response, Effect]]:
        """Hide or restore all chart-section command buttons for the note's patient.

        Called by the Scribe frontend on note-tab changes: hide while the Scribe
        tab is active, restore when the user navigates to any other tab. The
        effect is sticky and patient-scoped, so restores are explicit (here and on
        NOTE_CLOSED). Authorization is read-level: any staff who can load the chart
        (author, scribe, covering provider) may toggle their own button visibility.

        Requires the ScribeHideChartButtons secret. Without it the request is
        accepted and does nothing, in either direction.
        """
        try:
            data: dict[str, Any] = json.loads(self.request.body)
        except (json.JSONDecodeError, ValueError) as exc:
            return [JSONResponse({"error": f"Invalid JSON: {exc}"}, status_code=HTTPStatus.BAD_REQUEST)]
        note_id = str(data.get("note_id", ""))
        if not note_id:
            return [JSONResponse({"error": "note_id is required"}, status_code=HTTPStatus.BAD_REQUEST)]
        if denial := _authorize_read(note_id, self.request):
            return [denial]
        try:
            patient_id = Note.objects.values_list("patient__id", flat=True).get(id=note_id)
        except Note.DoesNotExist:
            return [JSONResponse({"error": "Note not found"}, status_code=HTTPStatus.NOT_FOUND)]

        # The whole feature is behind ScribeHideChartButtons. With it off the
        # plugin leaves chart-button visibility alone in both directions, so the
        # off state is behaviorally identical to the plugin before KOALA-5808.
        # Checked here, after the validation and lookups above, so the 400/403/404
        # responses stay identical whatever the secret says.
        if not command_button_hiding_enabled(self.secrets):
            return [JSONResponse({"status": "ok"}, status_code=HTTPStatus.OK)]

        hidden = bool(data.get("hidden", False))
        visibility = ConfigureCommandButtons.Visibility.HIDDEN if hidden else ConfigureCommandButtons.Visibility.VISIBLE
        return [
            JSONResponse({"status": "ok"}, status_code=HTTPStatus.OK),
            configure_command_buttons_effect(patient_id, visibility),
        ]

    @api.get("/summary-progress")
    def get_summary_progress(self) -> list[Union[Response, Effect]]:
        """Return current progress of the generate-summary pipeline."""
        note_id = self.request.query_params.get("note_id", "")
        key = f"{_PROGRESS_CACHE_KEY_PREFIX}{note_id}"
        try:
            cache = get_cache()
            raw = cache.get(key)
        except Exception:
            raw = None
        if raw is None:
            return [JSONResponse({"step": -1, "total": 0, "label": ""}, status_code=HTTPStatus.OK)]
        return [JSONResponse(json.loads(raw), status_code=HTTPStatus.OK)]

    @api.post("/generate-summary")
    def post_generate_summary(self) -> list[Union[Response, Effect]]:
        """Run the full summary pipeline: note → commands → recommendations → diagnoses.

        Returns the complete summary in one response and caches it.
        """
        try:
            backend = get_backend_from_secrets(self.secrets)
        except ScribeError as exc:
            return [JSONResponse({"error": str(exc)}, status_code=HTTPStatus.BAD_REQUEST)]
        try:
            data: dict[str, Any] = json.loads(self.request.body)
        except (json.JSONDecodeError, ValueError) as exc:
            return [JSONResponse({"error": f"Invalid JSON: {exc}"}, status_code=HTTPStatus.BAD_REQUEST)]

        note_id = str(data.get("note_id", ""))
        if not note_id:
            return [JSONResponse({"error": "note_id is required"}, status_code=HTTPStatus.BAD_REQUEST)]
        if denial := _authorize_edit(note_id, self.request):
            return [denial]
        # Generating saves approved=False, so on an approved note it must be asked
        # for on purpose. A screen opened before the approval can't know about it,
        # so the stored value decides, not the screen's.
        if not data.get("clear_approval") and _summary_is_approved(note_id):
            return [
                JSONResponse(
                    {"error": APPROVED_NOTE_ERROR, "code": APPROVED_NOTE_CODE, "retry": False},
                    status_code=HTTPStatus.CONFLICT,
                )
            ]

        total = len(SUMMARY_STEPS)

        # ── Step 0: Generate note ──
        _save_progress(note_id, 0, total, SUMMARY_STEPS[0])

        transcript_data = data.get("transcript", {})
        transcript_items = transcript_data.get("items", [])
        loaded_data: dict[str, Any] | None = None
        if not transcript_items:
            loaded_data = _load_transcript(note_id)
            if loaded_data and loaded_data["items"]:
                transcript_items = loaded_data["items"]
                transcript_data = {"items": transcript_items}

        if not transcript_items:
            # "retry": False — generating again from the same transcript can't succeed.
            return [JSONResponse({"error": NO_TRANSCRIPT_ERROR, "retry": False}, status_code=HTTPStatus.BAD_REQUEST)]

        is_finalized = (loaded_data or {}).get("finalized", False) if not data.get("transcript") else True
        if not is_finalized:
            return [
                JSONResponse(
                    {"error": "Transcript is still in progress. Finish recording before generating a summary."},
                    status_code=HTTPStatus.BAD_REQUEST,
                )
            ]

        transcript = _parse_transcript(transcript_data)
        patient_context = _parse_patient_context(data)
        visit_template_name = str(data.get("selected_template_name", "") or "")
        note_uuid = str(data.get("note_uuid", ""))
        _emit_template_audit(note_uuid, visit_template_name)
        try:
            note = backend.generate_note(
                transcript,
                patient_context=patient_context,
                visit_template_name=visit_template_name,
            )
        except ScribeError as exc:
            # A friendly Nabla error (e.g. transcript too short) is about the transcript
            # itself, so generating again from it can't succeed.
            retry = str(exc) not in NablaClient._FRIENDLY_ERRORS.values()
            return [JSONResponse({"error": str(exc), "retry": retry}, status_code=HTTPStatus.INTERNAL_SERVER_ERROR)]

        raw_response = getattr(backend, "_last_raw_note_response", None)
        note_dict: dict[str, Any] = {
            "title": note.title,
            "sections": [{"key": s.key, "title": s.title, "text": s.text} for s in note.sections],
        }
        is_psychiatry_visit = NablaBackend.is_psychiatry_template(visit_template_name)

        # ── Step 1: Generate normalized data ──
        _save_progress(note_id, 1, total, SUMMARY_STEPS[1])
        # Retired ICD-10 codes are left out of every code Scribe suggests or drafts: Canvas
        # refuses an Assess on one, and a Diagnose with one puts it on the chart and claim.
        retired_codes = retired_icd10_codes()
        search_conditions = search_without_retired(CanvasScience.search_conditions, retired_codes)
        section_conditions: dict[str, list[dict[str, Any]]] = {}
        normalized_observations: list[Observation] = []
        try:
            normalized = backend.generate_normalized_data(note)
            # KOALA-5603: prefer the patient's specific active-problem-list code
            # when Nabla emitted an unspecified-parent (e.g. E11.9 -> E11.65).
            # The downstream frontend belt converts a diagnose to an assess
            # only on EXACT ICD-10 match, so the rewrite has to land before
            # _match_conditions_to_sections / split_plan_into_diagnoses run.
            patient_id_for_hint = str(data.get("patient_id", ""))
            active_conditions = without_retired(
                _load_active_patient_conditions(patient_id_for_hint), retired_codes, lambda c: c.code
            )
            normalized.conditions = prefer_patient_specific_codes(
                normalized.conditions,
                active_conditions,
            )
            normalized.conditions = without_retired_codings(normalized.conditions, retired_codes)
            section_conditions = _match_conditions_to_sections(note, normalized.conditions)
            normalized_observations = normalized.observations
        except Exception:
            log.exception("generate_normalized_data failed (non-critical)")
            # Surface the upstream failure to prod observability without leaking
            # PHI: payload carries only the step identifier so we can
            # distinguish "Nabla returned no observations" (silent path
            # divergence) from "Nabla call raised" (outage / rate limit /
            # credential issue).
            if note_uuid:
                audit_event(note_uuid, "NORMALIZED_DATA_FAILED", {"step": "normalized"})

        # ── Step 2: Extract commands + A&P split ──
        _save_progress(note_id, 2, total, SUMMARY_STEPS[2])
        # Emit vitals telemetry from a single extraction pass:
        #  * VITALS_SOURCE — which parser populated the proposal
        #    (observations / regex / both / none). Classifies off the FINAL
        #    surviving fields so a fully-refused observation panel doesn't
        #    inflate the observations side of the metric.
        #  * VITALS_FIELD_REFUSED — fields the parser dropped during
        #    validation (out_of_range / ambiguous_unit / atomic_bp_partial).
        #    Only emitted when refusals are non-empty: silent on the happy
        #    path so the audit log stays signal-dense.
        # No values, no PHI — just field names + reason categories.
        if note_uuid:
            vitals_telemetry = extract_vitals_with_telemetry(note, normalized_observations)
            audit_event(
                note_uuid,
                "VITALS_SOURCE",
                {"source": vitals_telemetry.source},
            )
            if vitals_telemetry.refusals:
                audit_event(
                    note_uuid,
                    "VITALS_FIELD_REFUSED",
                    {
                        "refused_fields": [r.field for r in vitals_telemetry.refusals],
                        "reasons": [r.reason for r in vitals_telemetry.refusals],
                    },
                )
        proposals = extract_commands(
            note,
            observations=normalized_observations,
            is_psychiatry=is_psychiatry_visit,
        )
        annotate_duplicates(proposals, note_uuid)
        prefill_assess_backgrounds_for_proposals(proposals, note_uuid)
        commands_list: list[dict[str, Any]] = [
            {
                "command_type": p.command_type,
                "display": p.display,
                "data": p.data,
                "selected": p.selected,
                "section_key": p.section_key,
                "already_documented": p.already_documented,
                "from_transcript": p.from_transcript,
            }
            for p in proposals
        ]
        # A&P split: replace plan command with per-condition diagnose commands.
        # KOALA_5635_PREFILL_DIAGNOSE — pass ``note`` so split_plan stamps
        # ``condition_id`` on diagnose proposals whose icd10_code matches an
        # active condition on the patient; then run the dict-shaped diagnose
        # carry-forward on the resulting commands_list. The upstream
        # ``prefill_assess_backgrounds_for_proposals`` call above handles only
        # assess proposals (which don't exist after the split — but the
        # symmetric call here covers the new diagnose proposals the split
        # produced). Wired only at this single site because diagnose proposals
        # do not appear at /extract-commands or /recommend-commands — they're
        # produced solely by split_plan_into_diagnoses in this flow.
        # Pre-validate the UUID shape before the ORM lookup. Django's UUIDField
        # raises ``django.core.exceptions.ValidationError`` (NOT ``ValueError``
        # and NOT ``Note.DoesNotExist``) for malformed UUIDs; the plugin sandbox
        # does NOT expose ``django.core.exceptions``, so we absorb that path
        # upfront with ``uuid.UUID`` (allow-listed in the sandbox). The lookup
        # catch then narrows to ``Note.DoesNotExist`` without swallowing real
        # programming errors (AttributeError, TypeError, etc).
        #
        # NOTE: ``prefill_assess_backgrounds`` (~line 119 in builder.py) and
        # ``prefill_assess_backgrounds_for_proposals`` (~line 211 in builder.py)
        # both have the same latent ValidationError gap (``except
        # (Note.DoesNotExist, ValueError)``). Deferred to a follow-up ticket
        # per round-2 scope discipline; not exercised by any current fixture
        # so the risk is dormant. Find by grep for the narrow tuple.
        note_for_split: Note | None = None
        if note_uuid:
            try:
                uuid.UUID(str(note_uuid))
            except (ValueError, TypeError, AttributeError):
                note_for_split = None
            else:
                try:
                    note_for_split = Note.objects.select_related("patient").get(id=note_uuid)
                except Note.DoesNotExist:
                    note_for_split = None
        # Feed the grounded ranker the patient's full condition history (active +
        # inactive) for selection/provenance, and the science service for the
        # fallback/unspecified-refinement lookups. ``note`` still drives the
        # active-only condition_id stamping (diagnose→assess flip eligibility).
        chart_conditions = without_retired(
            _load_patient_condition_history(str(data.get("patient_id", ""))), retired_codes, lambda c: c.code
        )
        commands_list, unmatched_conditions = split_plan_into_diagnoses(
            commands_list,
            section_conditions,
            note=note_for_split,
            chart_conditions=chart_conditions,
            science_search=search_conditions,
        )
        prefill_diagnose_backgrounds(commands_list, note_uuid)

        # Generation deliberately does NOT merge the visit template into the exam.
        # The note carries only the AI's findings, and the provider merges the template
        # in per card via POST /merge-exam-template. See that endpoint for why.

        # ── Step 3: Recommend commands ──
        _save_progress(note_id, 3, total, SUMMARY_STEPS[3])
        recommendations_list: list[dict[str, Any]] = []
        rec_proposals: list[CommandProposal] = []
        api_key = self.secrets.get("AnthropicAPIKey", "")
        if api_key:
            try:
                patient_id = str(data.get("patient_id", ""))
                zip_codes = resolve_zip_codes(patient_id, note_id) or None
                allowlist = self.secrets.get(Constants.SECRET_SCRIBE_PRESCRIPTION_STAFFERS, "")
                provider_id = _note_provider_id(note_uuid)
                dispense_engine_enabled = prescription_dispense_enabled(allowlist, provider_id)
                log.info(
                    f"Prescription dispense engine: {'ON' if dispense_engine_enabled else 'OFF'} "
                    f"(allowlist_set={bool((allowlist or '').strip())})"
                )
                rec_proposals = recommend_commands(
                    note,
                    api_key,
                    zip_codes=zip_codes,
                    transcript=transcript,
                    dispense_engine_enabled=dispense_engine_enabled,
                    aoe_enabled=lab_aoe_enabled(self.secrets.get(Constants.SECRET_SCRIBE_LAB_AOE)),
                    labs_enabled=lab_recommendations_enabled(
                        self.secrets.get(Constants.SECRET_SCRIBE_LAB_RECOMMENDATIONS)
                    ),
                    imaging_enabled=imaging_recommendations_enabled(
                        self.secrets.get(Constants.SECRET_SCRIBE_IMAGING_RECOMMENDATIONS)
                    ),
                )
                annotate_duplicates(rec_proposals, note_uuid)
                prefill_assess_backgrounds_for_proposals(rec_proposals, note_uuid)
                recommendations_list = [
                    {
                        "command_type": p.command_type,
                        "display": p.display,
                        "data": p.data,
                        "selected": p.selected,
                        "section_key": p.section_key,
                        "already_documented": p.already_documented,
                        "from_transcript": p.from_transcript,
                    }
                    for p in rec_proposals
                ]
            except Exception:
                log.exception("recommend_commands failed (non-critical)")

        # KOALA-6644: the defect was invisible — a dropped PRN produced no error, no log
        # line and no audit row, so the only signal was absence. Record how many as-needed
        # mentions the transcript carried against how many medications were actually
        # recovered from it. Mentions with zero recoveries is the remaining-silent-drop
        # case, and is what a later remediation sweep can select on.
        #
        # Deliberately outside the try above: that block swallows the entire recommendation
        # stage as "non-critical", so emitting inside it would lose the telemetry in exactly
        # the runs where a medication went missing. Emitted only when the transcript
        # mentioned as-needed dosing at all, so the audit log stays signal-dense (mirrors
        # VITALS_FIELD_REFUSED). Counts only — no drug names, no sigs, no transcript text.
        if note_uuid and transcript:
            prn_mentions = len(find_keyword_matches(transcript, PRN_PATTERN))
            if prn_mentions:
                audit_event(
                    note_uuid,
                    "MEDS_PRN_TRANSCRIPT",
                    {
                        "prn_mentions": prn_mentions,
                        "recovered_from_transcript": sum(1 for p in rec_proposals if p.from_transcript),
                    },
                )

        # ── Step 3b: Check medication interactions ──
        interaction_warnings: list[dict[str, Any]] = []
        if recommendations_list:
            try:
                interaction_warnings = check_recommendation_interactions(recommendations_list, note_uuid)
            except Exception:
                log.exception("interaction check failed (non-critical)")

        # ── Step 4: Collect grounded suggestions for uncoded blocks ──
        # The A&P belt already stamped ranked, science/chart-grounded
        # ``candidate_suggestions`` on each uncoded diagnose proposal (no LLM, no
        # invented codes). Surface them as a ``block_id -> options`` map — the
        # stable association key, replacing the old mutable-header keying.
        _save_progress(note_id, 4, total, SUMMARY_STEPS[4])
        # Grounded-LLM resolver: for the blocks the deterministic belt could not code,
        # retrieve real ICD-10 codes and let the LLM select the best (auto-apply on high
        # confidence) or curate a grounded picker. Best-effort — never invents a code,
        # never overrides a code the belt already applied, never crashes generation.
        if api_key:
            uncoded_blocks = [
                DiagnosisBlockContext(
                    block_id=c["data"]["block_id"],
                    header=c["data"].get("condition_header", ""),
                    body=c["data"].get("today_assessment", ""),
                    candidates=c["data"].get("candidate_suggestions") or [],
                )
                for c in commands_list
                if c.get("command_type") == "diagnose"
                and not c.get("data", {}).get("icd10_code")
                and c.get("data", {}).get("block_id")
            ]
            if uncoded_blocks:
                try:
                    resolutions = resolve_uncoded_blocks(
                        uncoded_blocks,
                        lambda: make_llm_client(api_key),
                        search_conditions,
                        # The belt matches chart conditions on the block header by word
                        # overlap, so a symptom/synonym header leaves an already-charted
                        # diagnosis out of the pool and unreachable (KOALA-6439).
                        chart_pool_options(chart_conditions),
                    )
                    by_block = {
                        c["data"].get("block_id"): c for c in commands_list if c.get("command_type") == "diagnose"
                    }
                    for block_id, resolution in resolutions.items():
                        command = by_block.get(block_id)
                        if command is None:
                            continue
                        # Never auto-apply — only surface the resolver's grounded suggestions;
                        # the provider picks the code in the picker.
                        if resolution.suggestions:
                            command["data"]["candidate_suggestions"] = resolution.suggestions
                except Exception:
                    log.exception("diagnosis LLM resolver failed (non-critical)")

        # The belt + resolver have stamped ranked, science/chart-grounded
        # ``candidate_suggestions`` on each still-uncoded diagnose proposal (no invented
        # codes). Surface them as a ``block_id -> options`` map — the stable association
        # key, replacing the old mutable-header keying.
        diagnosis_suggestions: dict[str, Any] = {
            c["data"]["block_id"]: c["data"]["candidate_suggestions"]
            for c in commands_list
            if c.get("command_type") == "diagnose"
            and not c.get("data", {}).get("icd10_code")
            and c.get("data", {}).get("block_id")
            and c.get("data", {}).get("candidate_suggestions")
        }

        # ── Step 4b: Give generic referrals a validated indication ──
        # Match each referral's condition to a code already in the note — a coded
        # diagnose command or an active-chart (unmatched) condition — so a generic,
        # provider-less referral is commit-ready. Never fabricates a code, and never
        # links from a still-uncoded block's ranked suggestions (that would stamp a
        # guess the provider may not pick); those are linked to the provider's final
        # code at reconciliation time by the frontend live-linker.
        if recommendations_list:
            try:
                link_referral_diagnoses(recommendations_list, commands_list, unmatched_conditions)
            except Exception:
                log.exception("link_referral_diagnoses failed (non-critical)")

        # ── Alert Facility: stamp per-type defaults onto freshly generated cards ──
        # So a new command/recommendation shows its default without being opened.
        # Only for command types the AlertFacilityCommands secret allows; runs only on
        # fresh generation (never on cache reload or /note-commands), and setdefault
        # leaves any explicit value untouched.
        alert_facility_commands = parse_alert_facility_commands(self.secrets.get("AlertFacilityCommands"))
        _inject_alert_facility_defaults(commands_list, alert_facility_commands)
        _inject_alert_facility_defaults(recommendations_list, alert_facility_commands)

        # ── Save to database ──
        # `mode` and `selected_template_name` are owned by the session lifecycle
        # (Start AI / Start Manual, template picker) — generate-summary only
        # forwards them when the frontend explicitly sends them. Omitting the
        # key here lets `_save_summary`'s guard preserve the DB column.
        summary_payload: dict[str, Any] = {
            "note": note_dict,
            "commands": commands_list,
            "approved": False,
            "recommendations": recommendations_list,
            "unmatched_conditions": unmatched_conditions,
            "diagnosis_suggestions": diagnosis_suggestions,
            "interaction_warnings": interaction_warnings,
        }
        if "mode" in data:
            summary_payload["mode"] = data["mode"]
        if "selected_template_name" in data:
            summary_payload["selected_template_name"] = data["selected_template_name"]
        if raw_response is not None:
            summary_payload["raw_response"] = raw_response
        raw_normalized_response = getattr(backend, "_last_raw_normalized_response", None)
        if raw_normalized_response is not None:
            summary_payload["raw_normalized_response"] = raw_normalized_response
        _save_summary(note_id, summary_payload)

        return [
            JSONResponse(
                {
                    "note": note_dict,
                    "commands": commands_list,
                    "recommendations": recommendations_list,
                    "section_conditions": section_conditions,
                    "unmatched_conditions": unmatched_conditions,
                    "diagnosis_suggestions": diagnosis_suggestions,
                    "interaction_warnings": interaction_warnings,
                },
                status_code=HTTPStatus.OK,
            )
        ]

    @api.post("/generate-note")
    def post_generate_note(self) -> list[Union[Response, Effect]]:
        try:
            backend = get_backend_from_secrets(self.secrets)
        except ScribeError as exc:
            return [JSONResponse({"error": str(exc)}, status_code=HTTPStatus.BAD_REQUEST)]
        try:
            data: dict[str, Any] = json.loads(self.request.body)
        except (json.JSONDecodeError, ValueError) as exc:
            return [JSONResponse({"error": f"Invalid JSON: {exc}"}, status_code=HTTPStatus.BAD_REQUEST)]

        transcript_data = data.get("transcript", {})
        transcript_items = transcript_data.get("items", [])

        # If no transcript items in body, load from database using note_id.
        note_id = str(data.get("note_id", ""))
        loaded_data: dict[str, Any] | None = None
        if not transcript_items and note_id:
            loaded_data = _load_transcript(note_id)
            if loaded_data and loaded_data["items"]:
                transcript_items = loaded_data["items"]
                transcript_data = {"items": transcript_items}

        if not transcript_items:
            return [JSONResponse({"error": NO_TRANSCRIPT_ERROR}, status_code=HTTPStatus.BAD_REQUEST)]

        # Only allow generation from finalized transcripts.
        is_finalized = (loaded_data or {}).get("finalized", False) if not data.get("transcript") else True
        if not is_finalized:
            return [
                JSONResponse(
                    {"error": "Transcript is still in progress. Finish recording before generating a summary."},
                    status_code=HTTPStatus.BAD_REQUEST,
                )
            ]

        transcript = _parse_transcript(transcript_data)
        patient_context = _parse_patient_context(data)
        visit_template_name = str(data.get("selected_template_name", "") or "")
        # NABLA_TEMPLATE_PATH + NEAR_MISS observability fires on every
        # generate_note call (both the summary pipeline and this raw endpoint),
        # so Brigade can compare template path adoption against psych-named
        # templates that don't exact-match the gating set.
        note_uuid = str(data.get("note_uuid", "") or data.get("note_id", ""))
        _emit_template_audit(note_uuid, visit_template_name)
        try:
            note = backend.generate_note(
                transcript,
                patient_context=patient_context,
                visit_template_name=visit_template_name,
            )
        except ScribeError as exc:
            return [JSONResponse({"error": str(exc)}, status_code=HTTPStatus.INTERNAL_SERVER_ERROR)]
        return [
            JSONResponse(
                {
                    "title": note.title,
                    "sections": [{"key": s.key, "title": s.title, "text": s.text} for s in note.sections],
                },
                status_code=HTTPStatus.OK,
            )
        ]

    @api.post("/generate-normalized-data")
    def post_generate_normalized_data(self) -> list[Union[Response, Effect]]:
        try:
            backend = get_backend_from_secrets(self.secrets)
        except ScribeError as exc:
            return [JSONResponse({"error": str(exc)}, status_code=HTTPStatus.BAD_REQUEST)]
        try:
            data: dict[str, Any] = json.loads(self.request.body)
        except (json.JSONDecodeError, ValueError) as exc:
            return [JSONResponse({"error": f"Invalid JSON: {exc}"}, status_code=HTTPStatus.BAD_REQUEST)]
        note = _parse_note(data.get("note", {}))
        try:
            result = backend.generate_normalized_data(note)
        except ScribeError as exc:
            return [JSONResponse({"error": str(exc)}, status_code=HTTPStatus.INTERNAL_SERVER_ERROR)]
        return [
            JSONResponse(
                {
                    "conditions": [_serialize_condition(c) for c in result.conditions],
                    "observations": [
                        {
                            "display": o.display,
                            "value": o.value,
                            "unit": o.unit,
                            "coding": [{"system": e.system, "code": e.code, "display": e.display} for e in o.coding],
                        }
                        for o in result.observations
                    ],
                    "section_conditions": _match_conditions_to_sections(note, result.conditions),
                },
                status_code=HTTPStatus.OK,
            )
        ]

    @api.post("/extract-commands")
    def post_extract_commands(self) -> list[Union[Response, Effect]]:
        try:
            data: dict[str, Any] = json.loads(self.request.body)
        except (json.JSONDecodeError, ValueError) as exc:
            return [JSONResponse({"error": f"Invalid JSON: {exc}"}, status_code=HTTPStatus.BAD_REQUEST)]
        note = _parse_note(data.get("note", {}))
        visit_template_name = str(data.get("selected_template_name", "") or "")
        is_psychiatry = NablaBackend.is_psychiatry_template(visit_template_name)
        proposals = extract_commands(note, is_psychiatry=is_psychiatry)
        note_uuid = str(data.get("note_uuid", ""))
        annotate_duplicates(proposals, note_uuid)
        prefill_assess_backgrounds_for_proposals(proposals, note_uuid)
        return [
            JSONResponse(
                {
                    "commands": [
                        {
                            "command_type": p.command_type,
                            "display": p.display,
                            "data": p.data,
                            "selected": p.selected,
                            "section_key": p.section_key,
                            "already_documented": p.already_documented,
                            "from_transcript": p.from_transcript,
                        }
                        for p in proposals
                    ],
                },
                status_code=HTTPStatus.OK,
            )
        ]

    @api.post("/recommend-commands")
    def post_recommend_commands(self) -> list[Union[Response, Effect]]:
        try:
            data: dict[str, Any] = json.loads(self.request.body)
        except (json.JSONDecodeError, ValueError) as exc:
            return [JSONResponse({"error": f"Invalid JSON: {exc}"}, status_code=HTTPStatus.BAD_REQUEST)]
        api_key = self.secrets.get("AnthropicAPIKey", "")
        if not api_key:
            return [
                JSONResponse(
                    {"error": "AnthropicAPIKey secret is not configured"},
                    status_code=HTTPStatus.BAD_REQUEST,
                )
            ]
        note = _parse_note(data.get("note", {}))
        patient_id = str(data.get("patient_id", ""))
        rec_note_id = str(data.get("note_id", ""))
        zip_codes = resolve_zip_codes(patient_id, rec_note_id) or None
        allowlist = self.secrets.get(Constants.SECRET_SCRIBE_PRESCRIPTION_STAFFERS, "")
        dispense_engine_enabled = prescription_dispense_enabled(allowlist, _note_provider_id(rec_note_id))
        # The medication recommenders fall back to the transcript when the generated note has
        # dropped a PRN, so this endpoint must supply it too — otherwise re-running
        # recommendations standalone silently reintroduces KOALA-6644.
        transcript_data = data.get("transcript", {})
        if not transcript_data.get("items") and rec_note_id:
            try:
                transcript_data = _load_transcript(rec_note_id)
            except Exception:
                # Recovering PRNs is an enhancement over the note-only path; never let a
                # missing or unreadable transcript fail the whole endpoint.
                log.exception("Could not load transcript for recommendations; falling back to note only")
                transcript_data = {}
        transcript = _parse_transcript(transcript_data) if transcript_data.get("items") else None
        try:
            proposals = recommend_commands(
                note,
                api_key,
                zip_codes=zip_codes,
                transcript=transcript,
                dispense_engine_enabled=dispense_engine_enabled,
                aoe_enabled=lab_aoe_enabled(self.secrets.get(Constants.SECRET_SCRIBE_LAB_AOE)),
                labs_enabled=lab_recommendations_enabled(self.secrets.get(Constants.SECRET_SCRIBE_LAB_RECOMMENDATIONS)),
                imaging_enabled=imaging_recommendations_enabled(
                    self.secrets.get(Constants.SECRET_SCRIBE_IMAGING_RECOMMENDATIONS)
                ),
            )
        except Exception:
            log.exception("recommend_commands failed")
            return [
                JSONResponse(
                    {"error": "Recommendation generation failed"},
                    status_code=HTTPStatus.INTERNAL_SERVER_ERROR,
                )
            ]
        note_uuid = str(data.get("note_uuid", ""))
        annotate_duplicates(proposals, note_uuid)
        prefill_assess_backgrounds_for_proposals(proposals, note_uuid)
        return [
            JSONResponse(
                {
                    "commands": [
                        {
                            "command_type": p.command_type,
                            "display": p.display,
                            "data": p.data,
                            "selected": p.selected,
                            "section_key": p.section_key,
                            "already_documented": p.already_documented,
                            "from_transcript": p.from_transcript,
                        }
                        for p in proposals
                    ],
                },
                status_code=HTTPStatus.OK,
            )
        ]

    @api.post("/suggest-diagnoses")
    def post_suggest_diagnoses(self) -> list[Union[Response, Effect]]:
        try:
            data: dict[str, Any] = json.loads(self.request.body)
        except (json.JSONDecodeError, ValueError) as exc:
            return [JSONResponse({"error": f"Invalid JSON: {exc}"}, status_code=HTTPStatus.BAD_REQUEST)]
        conditions = data.get("conditions", [])
        if not conditions or not isinstance(conditions, list):
            return [JSONResponse({"suggestions": {}}, status_code=HTTPStatus.OK)]
        try:
            # Grounded in the science service only — no LLM, no invented codes.
            suggestions = suggest_diagnoses(
                conditions, search_without_retired(CanvasScience.search_conditions, retired_icd10_codes())
            )
        except Exception:
            log.exception("suggest_diagnoses failed")
            return [
                JSONResponse(
                    {"error": "Diagnosis suggestion failed"},
                    status_code=HTTPStatus.INTERNAL_SERVER_ERROR,
                )
            ]
        return [JSONResponse({"suggestions": suggestions}, status_code=HTTPStatus.OK)]

    @api.post("/fill-questionnaires")
    def post_fill_questionnaires(self) -> list[Union[Response, Effect]]:
        """Draft answers for one or more questionnaires from the visit transcript.

        Batched rather than one request per questionnaire so every chunk on the note
        shares a single warmed prompt cache; see ``fill_questionnaires`` for why the
        first chunk runs alone.
        """
        try:
            data: dict[str, Any] = json.loads(self.request.body)
        except (json.JSONDecodeError, ValueError) as exc:
            return [JSONResponse({"error": f"Invalid JSON: {exc}"}, status_code=HTTPStatus.BAD_REQUEST)]
        note_uuid = str(data.get("note_uuid", ""))
        if not note_uuid:
            return [JSONResponse({"error": "note_uuid is required"}, status_code=HTTPStatus.BAD_REQUEST)]
        if denial := _authorize_edit(note_uuid, self.request):
            return [denial]

        raw_dbids = data.get("questionnaire_dbids")
        if raw_dbids is None and "questionnaire_dbid" in data:
            raw_dbids = [data["questionnaire_dbid"]]
        try:
            questionnaire_dbids = [int(dbid) for dbid in (raw_dbids or [])]
        except (TypeError, ValueError):
            return [JSONResponse({"error": "questionnaire_dbids must be integers"}, status_code=HTTPStatus.BAD_REQUEST)]
        if not questionnaire_dbids:
            return [JSONResponse({"error": "questionnaire_dbids is required"}, status_code=HTTPStatus.BAD_REQUEST)]

        allowlist = self.secrets.get(Constants.SECRET_SCRIBE_QUESTIONNAIRE_FILL_STAFFERS, "")
        if not questionnaire_fill_enabled(allowlist, _note_provider_id(note_uuid)):
            return [JSONResponse({"results": [], "disabled": True}, status_code=HTTPStatus.OK)]

        api_key = self.secrets.get("AnthropicAPIKey", "")
        if not api_key:
            return [
                JSONResponse(
                    {"error": "AnthropicAPIKey secret is not configured"},
                    status_code=HTTPStatus.BAD_REQUEST,
                )
            ]

        # time.time(), not time.monotonic(): the sandbox allowlists module attributes by
        # name and monotonic is not on the list, which 500s the request with no plugin log.
        started = time.time()
        try:
            transcript_data = _load_transcript(note_uuid)
            if not transcript_data.get("finalized"):
                # Answers drafted from a partial transcript address questions the visit has
                # not reached yet, and the grounding rule cannot catch it because the quote
                # it cites is genuinely real.
                return [
                    JSONResponse(
                        {"error": "Transcript is still in progress."},
                        status_code=HTTPStatus.BAD_REQUEST,
                    )
                ]
            outcomes, telemetry = fill_questionnaires(
                questionnaire_dbids,
                _parse_transcript(transcript_data),
                api_key,
                model=self.secrets.get(Constants.SECRET_SCRIBE_FILL_MODEL, "") or DEFAULT_FILL_MODEL,
                effort=self.secrets.get(Constants.SECRET_SCRIBE_FILL_EFFORT, "") or DEFAULT_FILL_EFFORT,
            )
        except Exception:
            log.exception("fill_questionnaires failed")
            audit_event(
                note_uuid,
                "QUESTIONNAIRE_FILL_FAILED",
                {"questionnaire_dbids": questionnaire_dbids, "reason": "unhandled"},
            )
            return [
                JSONResponse(
                    {"error": "Questionnaire fill failed"},
                    status_code=HTTPStatus.INTERNAL_SERVER_ERROR,
                )
            ]

        telemetry["elapsed_ms"] = int((time.time() - started) * 1000)
        results: list[dict[str, Any]] = []
        for outcome in outcomes:
            if outcome.status == STATUS_PARTIAL:
                # Checked before ``outcome.error``, which a partial also carries. It needs
                # its own row rather than the failure one, because the answers that did land
                # are going into the chart and the audit has to hold them - same reason the
                # filled branch records ``items``. ``unread`` is the count of questions the
                # model never saw, which is the part a provider cannot otherwise tell from a
                # question the model read and declined to answer.
                audit_event(
                    note_uuid,
                    "QUESTIONNAIRE_FILL_PARTIAL",
                    {
                        "questionnaire_dbid": outcome.questionnaire_dbid,
                        "drafted": outcome.drafted,
                        "total": outcome.total,
                        "unread": len(outcome.unread),
                        "reason": (outcome.error or "")[:200],
                        "items": [item.model_dump() for item in outcome.items],
                        **telemetry,
                    },
                )
            elif outcome.error:
                # Emitted per questionnaire, not per run: a chunk failing on one screener
                # while another fills fine is exactly the case that used to disappear into
                # a silent None.
                audit_event(
                    note_uuid,
                    "QUESTIONNAIRE_FILL_FAILED",
                    {"questionnaire_dbid": outcome.questionnaire_dbid, "reason": outcome.error[:200]},
                )
            elif outcome.status == STATUS_FILLED:
                audit_event(
                    note_uuid,
                    "QUESTIONNAIRE_FILLED",
                    {
                        "questionnaire_dbid": outcome.questionnaire_dbid,
                        "drafted": outcome.drafted,
                        "total": outcome.total,
                        "items": [item.model_dump() for item in outcome.items],
                        **telemetry,
                    },
                )
            elif outcome.status == STATUS_ABSTAINED:
                # The abstention rate is the best calibration signal this feature has: too
                # high and the prompt is over-conservative, zero and the model is inventing
                # answers. Without this row a clean abstention wrote nothing at all and we
                # could measure neither. ``assessed`` separates the model considering every
                # question and declining from it returning nothing, which look identical
                # from outside but want different follow-up.
                audit_event(
                    note_uuid,
                    "QUESTIONNAIRE_FILL_EMPTY",
                    {
                        "questionnaire_dbid": outcome.questionnaire_dbid,
                        "total": outcome.total,
                        "assessed": outcome.assessed,
                        **telemetry,
                    },
                )
            results.append(
                {
                    "questionnaire_dbid": outcome.questionnaire_dbid,
                    "status": outcome.status,
                    "data": outcome.data,
                    "drafted": outcome.drafted,
                    "total": outcome.total,
                    "unread": len(outcome.unread),
                    "error": outcome.error,
                }
            )
        # Defensive .get: a telemetry line must never be the thing that fails the request.
        failures = telemetry.get("failures") or {}
        failure_summary = ", ".join(f"{kind}={count}" for kind, count in sorted(failures.items())) or "none"
        log.info(
            f"questionnaire fill: {telemetry.get('chunks', 0)} chunk(s) in {telemetry.get('elapsed_ms', 0)}ms, "
            f"cache_read={telemetry.get('cache_read_tokens', 0)} cache_write={telemetry.get('cache_write_tokens', 0)}, "
            f"failures: {failure_summary}"
        )
        return [JSONResponse({"results": results}, status_code=HTTPStatus.OK)]

    @api.get("/check-interactions")
    def get_check_interactions(self) -> list[Union[Response, Effect]]:
        """Check a single medication for drug-drug and drug-allergy interactions."""
        fdb_code = self.request.query_params.get("fdb_code", "").strip() or None
        medication_name = self.request.query_params.get("medication_name", "").strip()
        note_id = self.request.query_params.get("note_id", "").strip()
        if not note_id:
            return [JSONResponse({"error": "note_id is required"}, status_code=HTTPStatus.BAD_REQUEST)]
        if not fdb_code and not medication_name:
            return [
                JSONResponse(
                    {"drug_interactions": [], "allergy_interactions": [], "medication_display": ""},
                    status_code=HTTPStatus.OK,
                )
            ]
        try:
            result = check_single_medication_interactions(fdb_code, medication_name, note_id)
        except Exception:
            log.exception("check_single_medication_interactions failed")
            return [
                JSONResponse(
                    {"drug_interactions": [], "allergy_interactions": [], "medication_display": medication_name},
                    status_code=HTTPStatus.OK,
                )
            ]
        return [JSONResponse(result, status_code=HTTPStatus.OK)]

    @api.post("/insert-commands")
    def post_insert_commands(self) -> list[Union[Response, Effect]]:
        try:
            data: dict[str, Any] = json.loads(self.request.body)
        except (json.JSONDecodeError, ValueError) as exc:
            return [JSONResponse({"error": f"Invalid JSON: {exc}"}, status_code=HTTPStatus.BAD_REQUEST)]
        note_uuid = str(data.get("note_uuid", ""))
        if not note_uuid:
            return [JSONResponse({"error": "note_uuid is required"}, status_code=HTTPStatus.BAD_REQUEST)]
        if denial := _authorize_edit(note_uuid, self.request):
            return [denial]
        commands = data.get("commands", [])
        # Pass the note_uuid so refill / adjust_prescription parsers can verify
        # the source medication is active on the patient before we ORIGINATE.
        # This catches the failure mode where REVIEW raises ValidationError and
        # rolls back the transaction while insert-commands still returns 200.
        validation_errors = validate_proposals(commands, note_uuid=note_uuid)
        if validation_errors:
            audit_event(note_uuid, "VALIDATION_FAILED", {"errors": validation_errors})
            return [
                JSONResponse(
                    {"error": "Validation failed", "validation_errors": validation_errors},
                    status_code=HTTPStatus.BAD_REQUEST,
                )
            ]
        feature_flags = {
            "AlertFacilityCommands": parse_alert_facility_commands(self.secrets.get("AlertFacilityCommands"))
        }
        # Carry-forward assess backgrounds from prior signed notes BEFORE building
        # effects, so the SDK command constructor sees the prefilled value. This
        # mirrors the symmetric placement of ``annotate_duplicates`` (called by
        # the same callers, parallel to the build/validate pipeline).
        prefill_assess_backgrounds(commands, note_uuid)
        effects, metadata_pending, attempted, build_errors = build_effects(commands, note_uuid, feature_flags)
        if build_errors:
            audit_event(
                note_uuid,
                "VALIDATION_FAILED",
                {"errors": build_errors, "source": "build"},
            )
            return [
                JSONResponse(
                    {"error": "Validation failed", "validation_errors": build_errors},
                    status_code=HTTPStatus.BAD_REQUEST,
                )
            ]
        # HIPAA: the audit payload intentionally omits ``display``. For
        # HPI / ROS / PE / lab_results / current_medications, ``display`` is
        # free-text clinical narrative; persisting it into the audit log would
        # be PHI in a log, even with 80-char truncation. Structural identifiers
        # (command_type, section_key) and aggregate counts carry enough signal
        # for incident triage without leaking content. Mirrors the
        # AMEND_EXISTING_COMMANDS hardening (KOALA-5485).
        audit_event(
            note_uuid,
            "INSERT_COMMANDS",
            {
                "command_count": len(commands),
                "effect_count": len(effects),
                "commands": [
                    {
                        "type": c.get("command_type", ""),
                        "section_key": c.get("section_key", ""),
                    }
                    for c in commands
                ],
                "metadata_pending_count": len(metadata_pending),
            },
        )
        return [
            JSONResponse(
                {
                    "inserted": len(effects),
                    "metadata_pending": metadata_pending,
                    "attempted": attempted,
                },
                status_code=HTTPStatus.OK,
            ),
            *effects,
        ]

    @api.post("/carry-forward-background")
    def post_carry_forward_background(self) -> list[Union[Response, Effect]]:
        """Return the carried-forward ``background`` for one (note, condition).

        Why this exists as its own endpoint (vs. relying on the /insert-commands
        belt that already prefills): the user needs to SEE the carried value in
        the assess command's edit drawer BEFORE clicking Approve. The
        /insert-commands belt fires server-side at approval time, so it never
        reaches the UI. This endpoint lets the frontend pull the value when the
        provider creates an assess command client-side (handleAddCondition).

        Read-only — no audit event, no PHI logged. The auth gate matches every
        other mutating-shaped endpoint in this view because a leak would expose
        ``has prior assessment for this condition``-shaped metadata about
        another provider's patient.
        """
        try:
            data: dict[str, Any] = json.loads(self.request.body)
        except (json.JSONDecodeError, ValueError) as exc:
            return [JSONResponse({"error": f"Invalid JSON: {exc}"}, status_code=HTTPStatus.BAD_REQUEST)]
        note_uuid = str(data.get("note_uuid", ""))
        if not note_uuid:
            return [JSONResponse({"error": "note_uuid is required"}, status_code=HTTPStatus.BAD_REQUEST)]
        condition_id = str(data.get("condition_id", "")).strip()
        if not condition_id:
            return [JSONResponse({"error": "condition_id is required"}, status_code=HTTPStatus.BAD_REQUEST)]
        if denial := _authorize_edit(note_uuid, self.request):
            return [denial]
        try:
            # ``ValueError`` covers a malformed UUID that slips past _authorize_edit
            # (unlikely — auth's ``Note.objects.values().get(id=...)`` catches it
            # first — but keep the defensive net so a future auth refactor doesn't
            # turn this into a 500). Mirrors ``prefill_assess_backgrounds``.
            note = Note.objects.select_related("patient").get(id=note_uuid)
        except (Note.DoesNotExist, ValueError):
            return [JSONResponse({"error": "Note not found"}, status_code=HTTPStatus.NOT_FOUND)]
        # Reuse the same helper /insert-commands uses, so the carry-forward
        # contract is single-sourced (changes to scoping rules land in one place).
        # The helper mutates the dict in place when a prior is found and leaves
        # it untouched otherwise — read the result via ``.get`` rather than
        # branching on a separate return value.
        scratch: dict[str, Any] = {"condition_id": condition_id}
        carry_forward_assess_background(scratch, note)
        return [JSONResponse({"background": scratch.get("background")}, status_code=HTTPStatus.OK)]

    @api.post("/edit-existing-commands")
    def post_edit_existing_commands(self) -> list[Union[Response, Effect]]:
        """Amend already-documented commands in the editable sections (KOALA-5485).

        Accepts proposals carrying an existing ``command_uuid`` and a ``section_key``
        in ``EDITABLE_AMEND_SECTIONS``. RFV (chief_complaint) routes through a
        direct EDIT; CustomCommand-routed sections route through EnterInError(old)
        + Originate(new) (home-app auto-commits); dedicated SDK class sections
        (HPI, medication_statement) route through EnterInError + Originate +
        Commit. See ``build_amend_edit_effects`` for the routing rationale.

        Returns ``attempted``: a list with ``old_command_uuid``,
        ``new_command_uuid`` (equal to old for direct_edit), ``section_key``,
        ``command_type``, ``mode``, ``display``. The frontend re-stamps
        ``ScribeSummary.commands`` from this list before calling
        ``/verify-commands``.

        Returns ``conflicts`` when a proposal's current Command.state on the
        server is incompatible with the requested operation (e.g., the user has
        a stale tab and is trying to amend an already-voided row). The frontend
        surfaces this so the user can reload before retrying.

        Concurrency (residual race): the eligibility check and effect emission
        are NOT atomic. The plugin sandbox bans ``from django.db import
        transaction`` (only ``from django.db.transaction import atomic`` is
        whitelisted), and even if it didn't, ``select_for_update()`` against
        the ``commands_command`` plugin view fails at the SQL layer (Postgres
        rejects ``FOR UPDATE`` on a view containing outer joins). More
        fundamentally, plugin effects are emitted onto the home-app effect
        bus and processed in a separate transaction, so a plugin-side
        ``atomic()`` would not bound the EnterInError lifecycle anyway.

        The pre-check catches the *common* case (one tab is genuinely stale -
        its submit arrives well after Tab A's EIE has landed). It cannot
        close the microsecond window between two near-simultaneous submits
        against a still-``committed`` row: both reads can see the valid
        state, both branches emit EnterInError(X) + Originate(Y1)/Originate(Y2),
        and the user ends up with two amended commands where they expected
        one. Home-app's idempotent handling of a duplicate EnterInError
        against an already-voided row is the safety net for the EIE side;
        the duplicate Originate(Y2) is the visible artifact and is accepted
        as an extremely rare residual race. Closing it from the plugin side
        would require a cross-repo home-app change (out of scope here).

        Audit writes fire AFTER the state read and effect emission. The
        ``audit_event()`` helper catches broad ``Exception`` via
        ``log.exception(...)``; the historical ordering (state read first,
        audit last) is preserved so that an audit-write failure cannot
        suppress the response. Pinned by
        ``test_edit_existing_commands_audit_fires_after_state_check``.

        ``was_finalized`` interaction: once a note has been approved at least
        once, ``ScribeSummary.was_finalized`` is True (one-way latch in
        ``_save_summary``). The frontend uses this to pin amendment-mode UI on
        re-Approve. If ``/insert-commands`` fails AFTER a successful
        ``/edit-existing-commands``, the frontend rolls back ``approved``
        in-memory but persists the re-stamped command uuids in cache; the
        amendment-mode UI stays pinned because ``was_finalized`` is sticky.
        That's intentional - the user can retry insertion without losing the
        amended state.
        """
        try:
            data: dict[str, Any] = json.loads(self.request.body)
        except (json.JSONDecodeError, ValueError) as exc:
            return [JSONResponse({"error": f"Invalid JSON: {exc}"}, status_code=HTTPStatus.BAD_REQUEST)]
        note_uuid = str(data.get("note_uuid", ""))
        if not note_uuid:
            return [JSONResponse({"error": "note_uuid is required"}, status_code=HTTPStatus.BAD_REQUEST)]
        if denial := _authorize_edit(note_uuid, self.request):
            return [denial]

        commands = data.get("commands", [])
        # Re-use the existing per-field length validation so amendment edits
        # can't smuggle past, e.g., 10k-char narratives.
        validation_errors = validate_proposals(commands)
        if validation_errors:
            audit_event(note_uuid, "VALIDATION_FAILED", {"errors": validation_errors})
            return [
                JSONResponse(
                    {"error": "Validation failed", "validation_errors": validation_errors},
                    status_code=HTTPStatus.BAD_REQUEST,
                )
            ]

        # KOALA-5485 cross-tab concurrency check: reject any proposal whose
        # underlying Command row is in an incompatible state. This catches the
        # case where Tab A amends HPI X -> Y, and stale Tab B then submits
        # its own amend against X (already entered_in_error). Without this
        # check we'd happily emit EIE(X) on a voided row.
        #
        # Valid eligible (allowlisted + uuid present) proposals get their
        # state fetched in one query, then bucketed:
        #   - DIRECT_EDIT (RFV/chief_complaint): row must be 'staged'.
        #   - void+recreate (everything else): row must NOT be 'entered_in_error'.
        # Missing rows in the DB (e.g., uuid never landed) are treated as
        # conflicts so a buggy or stale frontend doesn't get a silent no-op.
        # NOTE on ``command_not_found``: this corner case can fire legitimately
        # in an Originate-then-Amend race (the originate effect has been
        # accepted server-side but the Command row hasn't been written yet,
        # or the originate was reverted). The user sees a 409 with reason
        # ``command_not_found`` and reloads - benign UX cost for the
        # defense-in-depth guard against stale frontends.
        #
        # NO atomic guarantee. The state read and effect emission are NOT
        # serialized at the DB level: (a) the sandbox bans ``from django.db
        # import transaction`` (only ``from django.db.transaction import
        # atomic`` is whitelisted), (b) ``select_for_update()`` on the
        # commands_command plugin view fails at the SQL layer (FOR UPDATE on
        # an outer-joined view), and (c) the EnterInError effect is processed
        # by home-app in its own transaction so a plugin-side ``atomic()``
        # would not bound the EIE lifecycle anyway. The pre-check serializes
        # the *common* stale-tab case (Tab B's submit arrives after Tab A's
        # EIE has landed). It does NOT close the microsecond race window
        # between two near-simultaneous submits against a still-``committed``
        # row - both reads pass, both branches emit. Residual artifact: a
        # duplicate Originate(Y2) on the same row. Home-app idempotent
        # handling of duplicate EnterInError is the only safety net we have
        # for now; closing the Originate side requires home-app changes.
        # An order (prescribe/refill/refer/imaging_order/lab_order/
        # adjust_prescription) ad-hoc'd into the note shares the _ad_hoc
        # section_key with editable command_types like ``task`` and ``plan``;
        # filter denied command_types out of the eligibility set here so the
        # conflict pre-check doesn't issue a Command-state lookup for them
        # AND so they're silently dropped (consistent with the existing
        # section-not-allowlisted behavior) rather than surfacing a
        # ``state_mismatch`` 409.
        eligible = [
            c
            for c in commands
            if c.get("section_key", "") in EDITABLE_AMEND_SECTIONS
            and c.get("command_type", "") not in NON_EDITABLE_AMEND_COMMAND_TYPES
            and c.get("command_uuid", "")
        ]
        conflicts: list[dict[str, Any]] = []
        effects: list[Effect] = []
        attempted: list[dict[str, Any]] = []
        if eligible:
            wanted_uuids = [c["command_uuid"] for c in eligible]
            # ``Command.id`` is a UUIDField backed by Postgres ``uuid``, so
            # ``.values_list("id", ...)`` yields ``uuid.UUID`` objects, not
            # strings. ``hash(UUID(x)) != hash(str(x))``, so a dict keyed by
            # the raw values misses every lookup against the string
            # ``command_uuid`` we get from JSON - turning every proposal into a
            # spurious ``command_not_found`` 409. Coerce to ``str`` here so the
            # dict shape matches ``state_by_uuid``'s declared type and the
            # lookups below. ``post_verify_commands`` further down already
            # follows this convention.
            state_by_uuid: dict[str, str] = {
                str(uid): state for uid, state in Command.objects.filter(id__in=wanted_uuids).values_list("id", "state")
            }
            for proposal in eligible:
                section_key = proposal.get("section_key", "")
                cmd_uuid = proposal.get("command_uuid", "")
                current_state = state_by_uuid.get(cmd_uuid)
                reason: str | None = None
                if current_state is None:
                    reason = "command_not_found"
                elif section_key in DIRECT_EDIT_SECTIONS:
                    if current_state != "staged":
                        reason = "state_mismatch_expected_staged"
                else:
                    if current_state == "entered_in_error":
                        reason = "state_mismatch_already_voided"
                if reason:
                    conflicts.append(
                        {
                            "section_key": section_key,
                            "command_type": proposal.get("command_type", ""),
                            "command_uuid": cmd_uuid,
                            "current_state": current_state or "missing",
                            "reason": reason,
                        }
                    )
        if not conflicts:
            # Non-eligible proposals (section not allowlisted, no uuid) are
            # silently dropped by build_amend_edit_effects and logged at WARN
            # there. We don't surface them in the response - they signal a
            # stale or buggy frontend, not a user-facing condition.
            # feature_flags is threaded through so a void+recreate re-emits
            # per-command metadata (e.g. Alert Facility) for the recreated
            # command — otherwise an amended command reads back as pre-feature.
            feature_flags = {
                "AlertFacilityCommands": parse_alert_facility_commands(self.secrets.get("AlertFacilityCommands"))
            }
            effects, attempted = build_amend_edit_effects(commands, note_uuid, feature_flags)

        # Audit fires after the state read + effect-emission step. ``audit_event``
        # catches broad Exception via log.exception, so an audit-write failure
        # cannot suppress the response.
        if conflicts:
            audit_event(
                note_uuid,
                "AMEND_CONFLICT",
                {"conflicts": conflicts, "submitted_count": len(commands)},
            )
            return [
                JSONResponse(
                    {
                        "error": "State mismatch - reload required",
                        "conflicts": conflicts,
                    },
                    status_code=HTTPStatus.CONFLICT,
                )
            ]

        # HIPAA: the audit payload intentionally omits ``display``. For
        # HPI / ROS / PE / lab_results / current_medications, ``display``
        # is free-text clinical narrative; persisting it into the audit log
        # would be PHI in a log, even truncated. The audit entries are built
        # via dict comprehension over ``_AMEND_AUDIT_ENTRY_KEYS`` (a fixed
        # module-level whitelist) so that a future change adding new keys to
        # ``attempted`` records cannot silently propagate PHI here. Pinned
        # by ``test_amend_audit_payload_does_not_propagate_new_attempted_keys``.
        audit_event(
            note_uuid,
            "AMEND_EXISTING_COMMANDS",
            {
                "edit_count": len(attempted),
                "effect_count": len(effects),
                "entries": [{k: a[k] for k in _AMEND_AUDIT_ENTRY_KEYS if k in a} for a in attempted],
            },
        )
        return [
            JSONResponse(
                {"attempted": attempted},
                status_code=HTTPStatus.OK,
            ),
            *effects,
        ]

    @api.post("/delete-existing-commands")
    def post_delete_existing_commands(self) -> list[Union[Response, Effect]]:
        """Amend-mode delete of already-documented commands (KOALA-5485 charge regression).

        Driver: perform (charge) commands render as a checkbox list (no
        ChargeRow), so the only amend gesture available is "uncheck the box."
        Without this endpoint the uncheck silently no-ops - handleInsert
        filters the deselected command out of the insertable list, and because
        no edit happened the ``_amend_edited`` tag is never set either, so the
        existing amend POST drops it. The chart stays committed.

        Accepts proposals carrying an existing ``command_uuid`` and a
        ``section_key`` in ``EDITABLE_AMEND_SECTIONS``. Each valid proposal
        emits exactly ONE ``EnterInError`` effect - no Originate, no Commit.
        The frontend filters deleted commands out of its working array after
        success; they never reach ``/insert-commands``.

        Sibling-not-merged design: kept distinct from ``/edit-existing-commands``
        because (a) the conflict-check has ONE state bucket (not two) -
        ``state != 'entered_in_error'``; (b) the audit payload is structurally
        different (no new uuid to record); (c) the frontend already sends two
        POSTs (delete first, then edit) so collapsing them into one
        round-trip buys nothing.

        Audit-log event_type is the SHARED ``AMEND_EXISTING_COMMANDS`` to
        keep the trail readable; payload carries a ``deleted`` array instead
        of ``entries``. Same PHI whitelist guards the entries (no ``display``).

        Returns ``conflicts`` when a proposal's underlying Command row is
        already in ``entered_in_error`` (cross-tab race or stale UI). Frontend
        prompts reload.
        """
        try:
            data: dict[str, Any] = json.loads(self.request.body)
        except (json.JSONDecodeError, ValueError) as exc:
            return [JSONResponse({"error": f"Invalid JSON: {exc}"}, status_code=HTTPStatus.BAD_REQUEST)]
        note_uuid = str(data.get("note_uuid", ""))
        if not note_uuid:
            return [JSONResponse({"error": "note_uuid is required"}, status_code=HTTPStatus.BAD_REQUEST)]
        if denial := _authorize_edit(note_uuid, self.request):
            return [denial]

        commands = data.get("commands", [])
        # Re-use the existing per-field length validation. A delete proposal
        # carries (cpt_code, description, notes) for perform but the per-field
        # rules don't trip on it; pass through anyway for defense in depth so a
        # mis-routed malformed proposal can't smuggle past.
        validation_errors = validate_proposals(commands)
        if validation_errors:
            audit_event(note_uuid, "VALIDATION_FAILED", {"errors": validation_errors})
            return [
                JSONResponse(
                    {"error": "Validation failed", "validation_errors": validation_errors},
                    status_code=HTTPStatus.BAD_REQUEST,
                )
            ]

        # Cross-tab concurrency check. Same shape as ``/edit-existing-commands``
        # but with ONE state bucket: the row must NOT be ``entered_in_error``.
        # Missing row -> conflict (don't silently no-op on a stale frontend).
        # Same residual race caveats apply (state read + effect emission are
        # not atomic), same defenses (idempotent EIE on home-app side).
        eligible = [
            c
            for c in commands
            if c.get("section_key", "") in EDITABLE_AMEND_SECTIONS
            and c.get("command_type", "") not in NON_EDITABLE_AMEND_COMMAND_TYPES
            and c.get("command_uuid", "")
        ]
        conflicts: list[dict[str, Any]] = []
        effects: list[Effect] = []
        attempted: list[dict[str, Any]] = []
        if eligible:
            wanted_uuids = [c["command_uuid"] for c in eligible]
            # See ``post_edit_existing_commands`` for the UUID->str coercion
            # rationale. Postgres ``UUIDField`` returns ``uuid.UUID``, dict keys
            # are strings - hash mismatch would turn every legitimate delete
            # into a spurious ``command_not_found`` 409.
            state_by_uuid: dict[str, str] = {
                str(uid): state for uid, state in Command.objects.filter(id__in=wanted_uuids).values_list("id", "state")
            }
            for proposal in eligible:
                section_key = proposal.get("section_key", "")
                cmd_uuid = proposal.get("command_uuid", "")
                current_state = state_by_uuid.get(cmd_uuid)
                reason: str | None = None
                if current_state is None:
                    reason = "command_not_found"
                elif current_state == "entered_in_error":
                    reason = "state_mismatch_already_voided"
                if reason:
                    conflicts.append(
                        {
                            "section_key": section_key,
                            "command_type": proposal.get("command_type", ""),
                            "command_uuid": cmd_uuid,
                            "current_state": current_state or "missing",
                            "reason": reason,
                        }
                    )
        if not conflicts:
            effects, attempted = build_amend_delete_effects(commands, note_uuid)

        if conflicts:
            audit_event(
                note_uuid,
                "AMEND_CONFLICT",
                {"conflicts": conflicts, "submitted_count": len(commands), "operation": "delete"},
            )
            return [
                JSONResponse(
                    {
                        "error": "State mismatch - reload required",
                        "conflicts": conflicts,
                    },
                    status_code=HTTPStatus.CONFLICT,
                )
            ]

        # HIPAA: the audit payload uses the same ``_AMEND_AUDIT_ENTRY_KEYS``
        # whitelist as ``AMEND_EXISTING_COMMANDS`` (no ``display``). Carries a
        # ``deleted`` array alongside the existing ``entries`` shape so the
        # combined event_type stays readable but a future change adding new
        # keys to ``attempted`` records cannot silently leak PHI.
        audit_event(
            note_uuid,
            "AMEND_EXISTING_COMMANDS",
            {
                "delete_count": len(attempted),
                "effect_count": len(effects),
                "deleted": [{k: a[k] for k in _AMEND_AUDIT_ENTRY_KEYS if k in a} for a in attempted],
            },
        )
        return [
            JSONResponse(
                {"attempted": attempted},
                status_code=HTTPStatus.OK,
            ),
            *effects,
        ]

    @api.post("/enrich-charges")
    def post_enrich_charges(self) -> list[Union[Response, Effect]]:
        """Write diagnosis pointers + modifiers onto each charge's BillingLineItem.

        Called by the frontend AFTER /insert-commands has committed the charge
        PerformCommands (so their BLIs exist). Deterministic, no event handlers.
        ``removed_charges`` carries PerformCommand uuids whose BLI should be
        removed (amendment charge removal).
        """
        try:
            payload = json.loads(self.request.body or b"{}")
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            return [JSONResponse({"error": f"Invalid JSON: {exc}"}, status_code=HTTPStatus.BAD_REQUEST)]

        note_uuid = str(payload.get("note_uuid", ""))
        auth = _authorize_edit(note_uuid, self.request)
        if auth is not None:
            return [auth]

        charges = payload.get("charges", []) or []
        removed = payload.get("removed_charges", []) or []

        validation_errors = validate_charge_enrichment(charges)
        if validation_errors:
            audit_event(note_uuid, "ENRICH_CHARGES_VALIDATION_FAILED", {"count": len(validation_errors)})
            return [JSONResponse({"errors": validation_errors}, status_code=HTTPStatus.UNPROCESSABLE_ENTITY)]

        effects, enriched, errors = build_charge_enrichment_effects(charges, removed, note_uuid)
        audit_event(
            note_uuid,
            "ENRICH_CHARGES",
            {"enriched": len(enriched), "removed_requested": len(removed), "errors": len(errors)},
        )
        return [JSONResponse({"enriched": enriched, "errors": errors}, status_code=HTTPStatus.OK), *effects]

    @api.post("/insert-metadata")
    def post_insert_metadata(self) -> list[Union[Response, Effect]]:
        """Phase 2: upsert command metadata after commands have been created."""
        try:
            data: dict[str, Any] = json.loads(self.request.body)
        except (json.JSONDecodeError, ValueError) as exc:
            return [JSONResponse({"error": f"Invalid JSON: {exc}"}, status_code=HTTPStatus.BAD_REQUEST)]
        note_uuid = str(data.get("note_uuid", ""))
        if not note_uuid:
            return [JSONResponse({"error": "note_uuid is required"}, status_code=HTTPStatus.BAD_REQUEST)]
        if denial := _authorize_edit(note_uuid, self.request):
            return [denial]
        pending = data.get("pending", [])
        if not pending:
            return [JSONResponse({"ok": True}, status_code=HTTPStatus.OK)]
        effects = build_metadata_effects(pending)
        return [JSONResponse({"ok": True, "metadata_count": len(effects)}, status_code=HTTPStatus.OK), *effects]

    @api.post("/verify-commands")
    def post_verify_commands(self) -> list[Union[Response, Effect]]:
        """Verify that attempted commands exist on the note with anchor objects."""
        try:
            data: dict[str, Any] = json.loads(self.request.body)
        except (json.JSONDecodeError, ValueError) as exc:
            return [JSONResponse({"error": f"Invalid JSON: {exc}"}, status_code=HTTPStatus.BAD_REQUEST)]
        note_uuid = str(data.get("note_uuid", ""))
        attempted_raw: list[dict[str, Any]] = data.get("attempted", [])
        if not note_uuid or not attempted_raw:
            return [JSONResponse({"verified": [], "failed": []}, status_code=HTTPStatus.OK)]

        # KOALA-4800: dedup by command_uuid and drop entries without one before
        # counting. The verification banner shows len(verified) + len(failed);
        # a caller that passes the same command twice — or a stale/empty uuid —
        # would otherwise inflate that total and surface phantom `not_found`
        # failures for commands that are actually on the note. Defensive
        # backstop mirroring the frontend's dedup at the attempted-set build.
        attempted: list[dict[str, Any]] = []
        seen_uuids: set[str] = set()
        for a in attempted_raw:
            command_uuid = a.get("command_uuid")
            if not command_uuid or command_uuid in seen_uuids:
                continue
            seen_uuids.add(command_uuid)
            attempted.append(a)
        if not attempted:
            return [JSONResponse({"verified": [], "failed": []}, status_code=HTTPStatus.OK)]

        uuids = [a["command_uuid"] for a in attempted]
        cmd_rows = {
            str(row["id"]): row
            for row in Command.objects.filter(
                id__in=uuids,
                note__id=note_uuid,
            ).values("id", "anchor_object_type", "anchor_object_dbid", "state")
        }
        # A command can exist on the note and still be missing from its body: a later
        # note save can overwrite the body with a stale copy, and the note then opens
        # blank. Removed (entered_in_error) commands are not expected in the body.
        note = Note.objects.only("body").filter(id=note_uuid).first()
        body_text = json.dumps(note.body) if note else ""
        verified: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        for a in attempted:
            row = cmd_rows.get(a["command_uuid"])
            if not (row and row["anchor_object_dbid"]):
                reason = "no_anchor" if row else "not_found"
                failed.append({**a, "reason": reason})
            elif row.get("state") != "entered_in_error" and a["command_uuid"] not in body_text:
                failed.append({**a, "reason": "not_in_body"})
            else:
                verified.append(a)

        # HIPAA: ``display`` is intentionally omitted - it carries free-text
        # clinical narrative for many command types. The audit retains the
        # structural identifier (``command_uuid``) and ``type``; that's enough
        # for incident triage without leaking PHI. Mirrors INSERT_COMMANDS /
        # AMEND_EXISTING_COMMANDS hardening (KOALA-5485).
        audit_event(
            note_uuid,
            "COMMANDS_VERIFIED",
            {
                "total": len(verified) + len(failed),
                "verified": [
                    {
                        "type": v.get("command_type", ""),
                        "command_uuid": v.get("command_uuid", ""),
                    }
                    for v in verified
                ],
                "failed": [
                    {
                        "type": f.get("command_type", ""),
                        "command_uuid": f.get("command_uuid", ""),
                        "reason": f.get("reason", ""),
                    }
                    for f in failed
                ],
            },
        )
        return [JSONResponse({"verified": verified, "failed": failed}, status_code=HTTPStatus.OK)]

    @api.get("/note-commands")
    def get_note_commands(self) -> list[Union[Response, Effect]]:
        """Return every Command on the note for sync into the Scribe tab.

        The Scribe normally only knows about commands it generated or inserted
        itself (cached in ``ScribeSummary.commands``). This endpoint reflects
        whatever's actually on the note's command rail — including ad-hoc
        commands added via the EHR's note-body editor outside the Scribe iframe.

        Every synced command goes into the ``from_the_note`` section as a
        single, uniform locked card — no routing into the existing SOAP groups
        or per-type render branches.
        """
        from canvas_sdk.v1.data.command import Command

        note_uuid = str(self.request.query_params.get("note_id", ""))
        if not note_uuid:
            return [JSONResponse({"error": "note_id is required"}, status_code=HTTPStatus.BAD_REQUEST)]
        # KOALA_5689_NOTE_COMMANDS_READ_AUTH: read-only display sync — must keep
        # working post-sign so ad-hoc commands added on the Commands tab surface in
        # the Scribe tab without forcing the user to amend. Uses _authorize_read
        # (no editable_note gate, no staff-is-provider gate) instead of
        # _authorize_edit. Access scoping is delegated to the home-app's outer
        # chart-access permissions — any staff who can load the patient's chart
        # (covering MAs, supervisors, providers) must see the same ADDITIONAL
        # COMMANDS view. Re-adding an author-only check here reintroduces the
        # same silent-no-op storm just on a different population.
        if denial := _authorize_read(note_uuid, self.request):
            return [denial]

        rows = list(
            Command.objects.filter(note__id=note_uuid)
            .exclude(state="entered_in_error")
            .values("id", "schema_key", "data")
        )

        # Alert Facility lives in command metadata (not Command.data), so read it
        # back in one batched query and surface it as a detail row — keeping the
        # flag visible on the flat cards, consistent with the pre-commit view.
        # Only for command types the AlertFacilityCommands secret allows.
        allowed_commands = parse_alert_facility_commands(self.secrets.get("AlertFacilityCommands"))
        allowed_schema_keys = {sk for sk, ct in COMMAND_TYPE_BY_SCHEMA_KEY.items() if ct in allowed_commands}
        alert_facility_by_command: dict[str, str] = {}
        if allowed_schema_keys:
            from canvas_sdk.v1.data.command import CommandMetadata

            alert_command_ids = [row["id"] for row in rows if (row.get("schema_key") or "") in allowed_schema_keys]
            if alert_command_ids:
                for meta in CommandMetadata.objects.filter(
                    command__id__in=alert_command_ids, key="alert_facility"
                ).values("command__id", "value"):
                    alert_facility_by_command[str(meta["command__id"])] = meta["value"]

        commands: list[dict[str, Any]] = []
        for row in rows:
            schema_key = row.get("schema_key") or ""
            data = row.get("data") or {}
            details = _details_for_command(data)
            if schema_key in allowed_schema_keys:
                # Show the flag only when the command actually recorded one. Post-feature
                # commands always carry an explicit alert_facility metadata row (build_effects
                # writes one via pending_metadata); a missing row means a pre-feature (or
                # non-Scribe) command, which we leave blank so historical cards are unaltered.
                command_id = str(row["id"])
                if command_id in alert_facility_by_command:
                    details.append({"label": "Alert Facility", "value": alert_facility_by_command[command_id]})
            commands.append(
                {
                    "command_uuid": str(row["id"]),
                    "command_type": schema_key,
                    "section_key": FROM_THE_NOTE_SECTION,
                    "label": _humanize_schema_key(schema_key),
                    "data": data,
                    "details": details,
                    "already_documented": True,
                    "_from_note": True,
                }
            )
        return [JSONResponse({"commands": commands}, status_code=HTTPStatus.OK)]

    @api.post("/sign-note")
    def post_sign_note(self) -> list[Union[Response, Effect]]:
        """Sign the note after all commands have been inserted (no prescriptions)."""
        try:
            data: dict[str, Any] = json.loads(self.request.body)
        except (json.JSONDecodeError, ValueError) as exc:
            return [JSONResponse({"error": f"Invalid JSON: {exc}"}, status_code=HTTPStatus.BAD_REQUEST)]
        note_uuid = str(data.get("note_uuid", ""))
        if not note_uuid:
            return [JSONResponse({"error": "note_uuid is required"}, status_code=HTTPStatus.BAD_REQUEST)]
        if denial := _authorize_edit(note_uuid, self.request):
            return [denial]
        audit_event(note_uuid, "SIGN_NOTE", {})
        note_effect = NoteEffect(instance_id=note_uuid)
        return [JSONResponse({"ok": True}, status_code=HTTPStatus.OK), note_effect.lock(), note_effect.sign()]

    @api.get("/search-medications")
    def get_search_medications(self) -> list[Union[Response, Effect]]:
        query = self.request.query_params.get("query", "").strip()
        if not query:
            return [JSONResponse({"results": []}, status_code=HTTPStatus.OK)]
        results = CanvasScience.medication_details([query])
        serialized = [
            {
                "fdb_code": r.fdb_code,
                "description": r.description,
                "quantities": [
                    {
                        "quantity": q.quantity,
                        "representative_ndc": q.representative_ndc,
                        "clinical_quantity_description": q.clinical_quantity_description,
                        "ncpdp_quantity_qualifier_code": q.ncpdp_quantity_qualifier_code,
                        "ncpdp_quantity_qualifier_description": q.ncpdp_quantity_qualifier_description,
                    }
                    for q in r.quantities
                ],
            }
            for r in results
        ]
        return [JSONResponse({"results": serialized}, status_code=HTTPStatus.OK)]

    @api.get("/search-allergies")
    def get_search_allergies(self) -> list[Union[Response, Effect]]:
        query = self.request.query_params.get("query", "").strip()
        if not query:
            return [JSONResponse({"results": []}, status_code=HTTPStatus.OK)]
        results = CanvasScience.search_allergy(
            [query],
            [AllergenType.ALLERGEN_GROUP, AllergenType.MEDICATION, AllergenType.INGREDIENT],
        )
        return [
            JSONResponse(
                {
                    "results": [
                        {
                            "concept_id": r.concept_id_value,
                            "description": r.concept_id_description,
                            "concept_id_type": r.concept_id_type,
                        }
                        for r in results
                    ],
                },
                status_code=HTTPStatus.OK,
            )
        ]

    @api.get("/lab-partners")
    def get_lab_partners(self) -> list[Union[Response, Effect]]:
        """Return active lab partners."""
        partners = [
            {"id": str(p["id"]), "name": p["name"]}
            for p in LabPartner.objects.filter(active=True).order_by("name").values("id", "name")
        ]
        return [JSONResponse({"lab_partners": partners}, status_code=HTTPStatus.OK)]

    @api.get("/lab-partner-tests")
    def get_lab_partner_tests(self) -> list[Union[Response, Effect]]:
        """Return tests for a lab partner, optionally filtered by search query."""
        partner_id = self.request.query_params.get("partner_id", "").strip()
        if not partner_id:
            return [JSONResponse({"error": "partner_id is required"}, status_code=HTTPStatus.BAD_REQUEST)]
        query = self.request.query_params.get("query", "").strip()
        qs = LabPartnerTest.objects.filter(lab_partner__id=partner_id).order_by("order_name")
        if query:
            qs = qs.filter(order_name__icontains=query)
        tests = [
            {"order_code": t["order_code"], "order_name": t["order_name"]}
            for t in qs.values("order_code", "order_name")[:50]
        ]
        return [JSONResponse({"tests": tests}, status_code=HTTPStatus.OK)]

    @api.get("/assignees")
    def get_assignees(self) -> list[Union[Response, Effect]]:
        """Return a merged list of active staff members and teams for task assignment."""
        return [JSONResponse({"assignees": _load_assignees()}, status_code=HTTPStatus.OK)]

    @api.get("/task-labels")
    def get_task_labels(self) -> list[Union[Response, Effect]]:
        """Return active task labels."""
        labels = [
            {"name": tl["name"], "color": tl["color"]}
            for tl in TaskLabel.objects.filter(
                Q(modules__contains=["tasks"]) | Q(modules=[]) | Q(modules__isnull=True),
                active=True,
            )
            .order_by("position")
            .values("name", "color")
        ]
        return [JSONResponse({"labels": labels}, status_code=HTTPStatus.OK)]

    @api.get("/patient-conditions")
    def get_patient_conditions(self) -> list[Union[Response, Effect]]:
        """Return committed, non-entered-in-error conditions for a patient.

        Shape: ``{"conditions": [{condition_id, code, formatted_code, display, system}, ...]}``.
        The frontend's diagnose -> assess belt fetches against this endpoint
        and matches on ``code``; share :func:`_load_active_patient_conditions`
        with ``post_generate_summary`` so any change to "what counts as an
        active problem-list entry" lands in both places simultaneously."""
        patient_id = self.request.query_params.get("patient_id", "").strip()
        if not patient_id:
            return [JSONResponse({"error": "patient_id is required"}, status_code=HTTPStatus.BAD_REQUEST)]
        active = _load_active_patient_conditions(patient_id)
        retired = retired_icd10_codes()
        # Retired codes stay listed (they can still be resolved or linked to an order) but are
        # marked, because Canvas refuses an Assess on one.
        results = [
            {
                "condition_id": a.condition_id,
                "code": a.code,
                "formatted_code": _format_icd10_code(a.code),
                "display": a.display,
                "system": a.system,
                "retired": is_retired(a.code, retired),
            }
            for a in active
        ]
        return [JSONResponse({"conditions": results}, status_code=HTTPStatus.OK)]

    @api.get("/patient-medications")
    def get_patient_medications(self) -> list[Union[Response, Effect]]:
        """Return active medications for a patient."""
        patient_id = self.request.query_params.get("patient_id", "").strip()
        if not patient_id:
            return [JSONResponse({"error": "patient_id is required"}, status_code=HTTPStatus.BAD_REQUEST)]
        medications = list(
            Medication.objects.filter(
                patient__id=patient_id, status=Status.ACTIVE, committer__isnull=False
            ).prefetch_related("codings")
        )
        sigs = _latest_sigs_by_medication([m.dbid for m in medications])
        results = []
        for m in medications:
            # min() by dbid rather than .codings.first(): first() sorts an unordered related
            # queryset with order_by("pk"), and that clone starts with an empty result cache,
            # so it throws away the prefetch above and queries once per medication. This reads
            # the prefetched rows and still picks the row first() picked.
            coding = min(m.codings.all(), key=lambda c: c.dbid, default=None)
            if not coding:
                continue
            results.append({"id": str(m.id), "name": coding.display, "sig": sigs.get(m.dbid, "")})
        return [JSONResponse({"medications": results}, status_code=HTTPStatus.OK)]

    @api.get("/patient-allergies")
    def get_patient_allergies(self) -> list[Union[Response, Effect]]:
        """Return active allergies for a patient."""
        patient_id = self.request.query_params.get("patient_id", "").strip()
        if not patient_id:
            return [JSONResponse({"error": "patient_id is required"}, status_code=HTTPStatus.BAD_REQUEST)]
        allergies = AllergyIntolerance.objects.filter(
            patient__id=patient_id, status=Status.ACTIVE, committer__isnull=False
        ).prefetch_related("codings")
        results = []
        for a in allergies:
            # Same prefetch-preserving pick as get_patient_medications above.
            coding = min(a.codings.all(), key=lambda c: c.dbid, default=None)
            if not coding:
                continue
            results.append({"id": str(a.id), "name": coding.display})
        return [JSONResponse({"allergies": results}, status_code=HTTPStatus.OK)]

    @api.get("/patient-medications-for-refill")
    def get_patient_medications_for_refill(self) -> list[Union[Response, Effect]]:
        """Return active medications with their latest prescription data for refill."""
        patient_id = self.request.query_params.get("patient_id", "").strip()
        if not patient_id:
            return [JSONResponse({"error": "patient_id is required"}, status_code=HTTPStatus.BAD_REQUEST)]
        medications = list(
            Medication.objects.filter(
                patient__id=patient_id, status=Status.ACTIVE, committer__isnull=False
            ).prefetch_related("codings")
        )
        # A medication recorded through the Medication Statement command has no
        # Prescription row, so every field below falls back to None/"" for it. The
        # sig is the one a prescriber has to see: without it two entries of the same
        # drug are indistinguishable in the picker. Fill only that gap, and only when
        # the prescription has nothing, so the label still matches the rest of the
        # prefill whenever a prescription is what supplied it.
        fallback_sigs = _latest_sigs_by_medication([m.dbid for m in medications])
        results: list[dict[str, Any]] = []
        for m in medications:
            fdb_coding = next(
                (c for c in m.codings.all() if "fdb" in (c.system or "").lower()),
                None,
            )
            if not fdb_coding:
                continue
            rx = (
                Prescription.objects.filter(medication__id=str(m.id), committer__isnull=False)
                .order_by("-written_date")
                .first()
            )
            results.append(
                {
                    "medication_name": fdb_coding.display,
                    "fdb_code": fdb_coding.code,
                    "national_drug_code": m.national_drug_code,
                    "potency_unit_code": m.potency_unit_code,
                    "sig": (rx.sig_original_input if rx else "") or fallback_sigs.get(m.dbid, ""),
                    "quantity_to_dispense": rx.dispense_quantity if rx else None,
                    "days_supply": rx.duration_in_days if rx else None,
                    "refills": rx.count_of_refills_allowed if rx else None,
                    "substitutions": "allowed" if (rx and rx.generic_substitutions_allowed) else "not_allowed",
                    "note_to_pharmacist": rx.note_to_pharmacist if rx else "",
                }
            )
        return [JSONResponse({"medications": results}, status_code=HTTPStatus.OK)]

    @api.get("/search-diagnoses")
    def get_search_diagnoses(self) -> list[Union[Response, Effect]]:
        """Search ICD-10 diagnosis codes via the science service."""
        query = self.request.query_params.get("query", "").strip()
        if not query:
            return [JSONResponse({"results": []}, status_code=HTTPStatus.OK)]
        try:
            resp = science_http.get_json(f"/search/condition/?query={query}&limit=25")
            data = resp.json() or {}
        except Exception:
            log.exception("Diagnosis search failed")
            return [JSONResponse({"results": []}, status_code=HTTPStatus.OK)]
        sorted_results = without_retired(
            sorted(data.get("results", []), key=lambda r: r.get("score", 0), reverse=True),
            retired_icd10_codes(),
            lambda r: r.get("icd10_code"),
        )
        results = [
            {
                "code": r["icd10_code"],
                "display": r.get("icd10_text", ""),
                "formatted_code": _format_icd10_code(r["icd10_code"]),
            }
            for r in sorted_results
            if r.get("icd10_code")
        ]
        return [JSONResponse({"results": results}, status_code=HTTPStatus.OK)]

    @api.get("/search-charges")
    def get_search_charges(self) -> list[Union[Response, Effect]]:
        """Search CPT codes by code or description."""
        query = self.request.query_params.get("query", "").strip()
        if not query:
            return [JSONResponse({"results": []}, status_code=HTTPStatus.OK)]

        exclude_raw = self.request.query_params.get("exclude", "")
        exclude_codes = [c.strip() for c in exclude_raw.split(",") if c.strip()] if exclude_raw else []

        qs = ChargeDescriptionMaster.objects.filter(Q(cpt_code__icontains=query) | Q(short_name__icontains=query))
        if exclude_codes:
            qs = qs.exclude(cpt_code__in=exclude_codes)
        qs = qs.order_by("cpt_code")[:20]
        results = [{"cpt_code": r.cpt_code, "short_name": r.short_name, "full_name": r.name} for r in qs]
        return [JSONResponse({"results": results}, status_code=HTTPStatus.OK)]

    @api.get("/search-family-history")
    def get_search_family_history(self) -> list[Union[Response, Effect]]:
        """Search family history conditions (SNOMED) via the science service."""
        query = self.request.query_params.get("query", "").strip()
        if not query:
            return [JSONResponse({"results": []}, status_code=HTTPStatus.OK)]
        try:
            resp = science_http.get_json(f"/search/family-history/?query={query}&limit=25")
            data = resp.json() or {}
        except Exception:
            log.exception("Family history search failed")
            return [JSONResponse({"results": []}, status_code=HTTPStatus.OK)]
        results = [
            {
                "code": str(r.get("concept_id", "")),
                "display": r.get("term", ""),
                "system": "http://snomed.info/sct",
            }
            for r in data.get("results", [])
            if r.get("concept_id") or r.get("term")
        ]
        return [JSONResponse({"results": results}, status_code=HTTPStatus.OK)]

    @api.get("/search-family-relation")
    def get_search_family_relation(self) -> list[Union[Response, Effect]]:
        """Search family relation types (SNOMED CT) via the science service."""
        query = self.request.query_params.get("query", "").strip()
        if not query:
            return [JSONResponse({"results": []}, status_code=HTTPStatus.OK)]
        try:
            resp = science_http.get_json(f"/search/family-relation/?query={query}&limit=25")
            data = resp.json() or {}
        except Exception:
            log.exception("Family relation search failed")
            return [JSONResponse({"results": []}, status_code=HTTPStatus.OK)]
        results = [
            {
                "code": str(r.get("concept_id", "")),
                "display": r.get("term", ""),
                "system": "http://snomed.info/sct",
            }
            for r in data.get("results", [])
            if r.get("concept_id") or r.get("term")
        ]
        return [JSONResponse({"results": results}, status_code=HTTPStatus.OK)]

    @api.get("/search-medical-history")
    def get_search_medical_history(self) -> list[Union[Response, Effect]]:
        """Search medical history conditions (ICD-10) via the science service."""
        query = self.request.query_params.get("query", "").strip()
        if not query:
            return [JSONResponse({"results": []}, status_code=HTTPStatus.OK)]
        try:
            resp = science_http.get_json(f"/search/medical-history-condition/?query={query}&limit=100")
            data = resp.json() or {}
        except Exception:
            log.exception("Medical history search failed")
            return [JSONResponse({"results": []}, status_code=HTTPStatus.OK)]
        results = [
            {
                "code": r.get("icd10_code", ""),
                "display": r.get("icd10_text", ""),
                "system": "http://hl7.org/fhir/sid/icd-10-cm",
            }
            for r in data.get("results", [])
            if r.get("icd10_code") or r.get("icd10_text")
        ]
        return [JSONResponse({"results": results}, status_code=HTTPStatus.OK)]

    @api.get("/search-surgical-history")
    def get_search_surgical_history(self) -> list[Union[Response, Effect]]:
        """Search surgical history procedures (SNOMED) via the science service."""
        query = self.request.query_params.get("query", "").strip()
        if not query:
            return [JSONResponse({"results": []}, status_code=HTTPStatus.OK)]
        try:
            resp = science_http.get_json(f"/search/surgical-history-procedure/?query={query}&limit=100")
            data = resp.json() or {}
        except Exception:
            log.exception("Surgical history search failed")
            return [JSONResponse({"results": []}, status_code=HTTPStatus.OK)]
        results = [
            {
                "code": str(r.get("concept_id", "")),
                "display": r.get("term", ""),
                "system": "http://snomed.info/sct",
            }
            for r in data.get("results", [])
            if r.get("concept_id") or r.get("term")
        ]
        return [JSONResponse({"results": results}, status_code=HTTPStatus.OK)]

    @api.get("/search-imaging")
    def get_search_imaging(self) -> list[Union[Response, Effect]]:
        """Search imaging codes via the science service."""
        query = self.request.query_params.get("query", "").strip()
        return [JSONResponse({"results": search_imaging_codes(query)}, status_code=HTTPStatus.OK)]

    @api.get("/ordering-providers")
    def get_ordering_providers(self) -> list[Union[Response, Effect]]:
        """Return active staff who are prescribers, optionally filtered by search term."""
        query = self.request.query_params.get("query", "").strip()
        qs = (
            Staff.objects.filter(
                active=True,
                roles__role_type=StaffRole.RoleType.PROVIDER,
                roles__domain__in=StaffRole.RoleDomain.clinical_domains(),
            )
            .distinct()
            .order_by("last_name", "first_name")
        )
        if query:
            qs = qs.filter(Q(first_name__icontains=query) | Q(last_name__icontains=query))
        providers = [{"id": str(s.id), "label": s.credentialed_name} for s in qs]
        return [JSONResponse({"providers": providers}, status_code=HTTPStatus.OK)]

    @api.get("/search-imaging-centers")
    def get_search_imaging_centers(self) -> list[Union[Response, Effect]]:
        """Search for radiology imaging centers via the science service."""
        query = self.request.query_params.get("query", "").strip()
        if not query:
            return [JSONResponse({"results": []}, status_code=HTTPStatus.OK)]

        patient_id = self.request.query_params.get("patient_id", "").strip()
        note_id = self.request.query_params.get("note_id", "").strip()
        zip_codes = resolve_zip_codes(patient_id, note_id)

        results = search_imaging_centers(query, zip_codes or None)
        return [JSONResponse({"results": results}, status_code=HTTPStatus.OK)]

    @api.get("/search-refer-providers")
    def get_search_refer_providers(self) -> list[Union[Response, Effect]]:
        """Search for providers to refer to via the science service."""
        query = self.request.query_params.get("query", "").strip()
        if not query:
            return [JSONResponse({"results": []}, status_code=HTTPStatus.OK)]

        patient_id = self.request.query_params.get("patient_id", "").strip()
        note_id = self.request.query_params.get("note_id", "").strip()
        zip_codes = resolve_zip_codes(patient_id, note_id)

        results = search_refer_providers(query, zip_codes or None)
        return [JSONResponse({"results": results}, status_code=HTTPStatus.OK)]

    @api.get("/search-questionnaires")
    def get_search_questionnaires(self) -> list[Union[Response, Effect]]:
        """Search active questionnaires by name or search tags."""
        query = self.request.query_params.get("query", "").strip()
        qs = QuestionnaireModel.objects.filter(status="AC", use_case_in_charting="QUES")
        if query:
            qs = qs.filter(Q(name__icontains=query) | Q(search_tags__icontains=query))
        questionnaires = qs.order_by("name")[:25]
        results = [{"dbid": q.dbid, "name": q.name} for q in questionnaires]
        return [JSONResponse({"results": results}, status_code=HTTPStatus.OK)]

    @api.get("/search-pharmacies")
    def get_search_pharmacies(self) -> list[Union[Response, Effect]]:
        """Search pharmacies. Returns patient preferred pharmacies when no query is provided."""
        query = self.request.query_params.get("query", "").strip()
        patient_id = self.request.query_params.get("patient_id", "").strip()

        def _format_pharmacy(details: dict) -> dict:
            name = details.get("organization_name") or ""
            address = details.get("address_line_1") or ""
            city = details.get("city") or ""
            state = details.get("state") or ""
            address_parts = [p for p in [address, city, state] if p]
            return {
                "ncpdp_id": details.get("ncpdp_id") or "",
                "name": name,
                "address": ", ".join(address_parts) if address_parts else "",
            }

        if query:
            try:
                search_results = pharmacy_http.search_pharmacies(search_term=query)
                results = [_format_pharmacy(r) for r in search_results]
                results = [r for r in results if r["ncpdp_id"] and (r["name"] or r["address"])]
            except Exception:
                results = []
            return [JSONResponse({"results": results}, status_code=HTTPStatus.OK)]

        # No query — return the patient's preferred pharmacies.
        if not patient_id:
            return [JSONResponse({"results": []}, status_code=HTTPStatus.OK)]

        try:
            patient = Patient.objects.get(id=patient_id)
        except Patient.DoesNotExist:
            return [JSONResponse({"results": []}, status_code=HTTPStatus.OK)]

        preferred_pharmacy = patient.preferred_pharmacy
        results = []
        if preferred_pharmacy:
            ncpdp_id = preferred_pharmacy.get("pharmacy_ncpdp_id", "")
            if ncpdp_id:
                results.append(
                    {
                        "ncpdp_id": ncpdp_id,
                        "name": preferred_pharmacy.get("pharmacy_name", "") or ncpdp_id,
                        "address": preferred_pharmacy.get("pharmacy_address", ""),
                        "preferred": True,
                    }
                )

        return [JSONResponse({"results": results}, status_code=HTTPStatus.OK)]

    @api.get("/questionnaire-details")
    def get_questionnaire_details(self) -> list[Union[Response, Effect]]:
        """Load a questionnaire's full definition (questions + response options)."""
        dbid = self.request.query_params.get("dbid", "").strip()
        if not dbid:
            return [JSONResponse({"error": "dbid required"}, status_code=HTTPStatus.BAD_REQUEST)]
        try:
            questionnaire = QuestionnaireModel.objects.get(dbid=int(dbid))
        except (QuestionnaireModel.DoesNotExist, ValueError):
            return [JSONResponse({"error": "not found"}, status_code=HTTPStatus.NOT_FOUND)]

        return [JSONResponse(resolve_questionnaire_definition(questionnaire), status_code=HTTPStatus.OK)]

    @api.get("/visit-templates")
    def get_visit_templates(self) -> list[Union[Response, Effect]]:
        """Load visit templates with resolved questionnaire definitions.

        ``exam_merge_kinds`` tells the frontend which cards may offer the merge button.
        The secret is still the only gate; this just saves the client from guessing.
        """
        return [
            JSONResponse(
                {
                    "templates": _load_templates(self.secrets),
                    "exam_merge_kinds": sorted(
                        parse_exam_merge_kinds(self.secrets.get(Constants.SECRET_SCRIBE_EXAM_TEMPLATE_MERGE))
                    ),
                },
                status_code=HTTPStatus.OK,
            )
        ]

    @api.post("/save-audit-log")
    def post_save_audit_log(self) -> list[Union[Response, Effect]]:
        """Append audit events to the per-note audit log."""
        try:
            data: dict[str, Any] = json.loads(self.request.body)
        except (json.JSONDecodeError, ValueError):
            return [JSONResponse({"error": "Invalid JSON"}, status_code=HTTPStatus.BAD_REQUEST)]
        note_id = data.get("note_id", "")
        new_events = data.get("events", [])
        if not note_id or not new_events:
            return [JSONResponse({"ok": True}, status_code=HTTPStatus.OK)]
        note_dbid = Note.objects.values_list("dbid", flat=True).get(id=note_id)
        obj, created = ScribeAuditLog.objects.get_or_create(note_id=note_dbid, defaults={"events": new_events})
        if not created:
            obj.events = list(obj.events) + new_events
            obj.save()
        broadcast = Broadcast(
            channel=f"scribe-{note_id}",
            message={"type": "AUDIT_EVENTS", "note_id": note_id, "events": new_events},
        )
        return [JSONResponse({"ok": True}, status_code=HTTPStatus.OK), broadcast.apply()]

    @api.get("/audit-log")
    def get_audit_log(self) -> list[Union[Response, Effect]]:
        """Return the audit event log for a note."""
        note_id = self.request.query_params.get("note_id", "")
        if not note_id:
            return [JSONResponse({"events": []}, status_code=HTTPStatus.OK)]
        note_dbid = Note.objects.values_list("dbid", flat=True).get(id=note_id)
        row = ScribeAuditLog.objects.filter(note_id=note_dbid).values("events").first()
        events = row["events"] if row else []
        return [JSONResponse({"events": events}, status_code=HTTPStatus.OK)]
