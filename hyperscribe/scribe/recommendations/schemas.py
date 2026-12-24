from pydantic import ConfigDict, Field

from canvas_sdk.clients.llms.structures import BaseModelLlmJson


_NAME_DESCRIPTION = (
    "Full medication name including strength. Leave this null when the note states a dose, "
    "a strength or directions but never names the drug — a strength on its own does not "
    "identify a medication, and naming one that was not stated is a patient-safety error. "
    "Never substitute a dose or form description ('5 mg tablets') for the name."
)


class MedicationRecommendation(BaseModelLlmJson):
    # Optional because a dictated dose with no drug name has no honest string to put here.
    # While this was required, the model filled it with the dose itself ("5 mg tablets"),
    # which the FDB lookup then resolved to a real coded product (KOALA-7077).
    medication_name: str | None = Field(default=None, description=_NAME_DESCRIPTION)
    sig: str | None = Field(
        default=None,
        description="Directions/sig exactly as stated in the note; leave null if no directions are stated",
    )
    keywords: str = Field(description="Comma-separated synonyms for searching (max 5)")
    is_prn: bool = Field(
        default=False,
        description=(
            "True when this is an as-needed (PRN) order — taken for a symptom rather than on a fixed "
            "schedule. A PRN order and a scheduled order for the same drug are two separate entries."
        ),
    )
    from_transcript: bool = Field(
        default=False,
        description=(
            "True when this medication appears in the transcript excerpts but NOT in the clinical "
            "note sections. Set this honestly: it tells the provider the entry was recovered from "
            "what was said rather than from the generated note."
        ),
    )


class MedicationRecommendationList(BaseModelLlmJson):
    medications: list[MedicationRecommendation] = Field(
        default_factory=list,
        description="List of medications extracted from the clinical note",
    )


class AllergyRecommendation(BaseModelLlmJson):
    allergen: str = Field(description="Name of the allergen")
    reaction: str = Field(description="Description of the allergic reaction")
    severity: str | None = Field(default=None, description="mild, moderate, or severe")
    keywords: str = Field(description="Comma-separated synonyms for searching (max 5)")


class AllergyRecommendationList(BaseModelLlmJson):
    allergies: list[AllergyRecommendation] = Field(
        default_factory=list,
        description="List of allergies extracted from the clinical note",
    )


class PrescriptionRecommendation(BaseModelLlmJson):
    # Optional for the same reason as MedicationRecommendation.medication_name (KOALA-7077).
    medication_name: str | None = Field(default=None, description=_NAME_DESCRIPTION)
    sig: str | None = Field(
        default=None,
        description="Directions/sig exactly as stated in the note; leave null if no directions are stated",
    )
    days_supply: int | None = Field(
        default=None,
        description=(
            "Number of days the prescription should cover, when the note states a duration — including "
            "spelled-out ('ninety-day supply' = 90) or course forms ('for 10 days' = 10, "
            "'five-day course' = 5). Do not infer from quantity/frequency; null if no duration is stated."
        ),
    )
    quantity_to_dispense: str | None = Field(default=None, description="Quantity to dispense")
    refills: int | None = Field(default=None, description="Number of refills")
    keywords: str = Field(description="Comma-separated synonyms for searching (max 5)")


class PrescriptionRecommendationList(BaseModelLlmJson):
    prescriptions: list[PrescriptionRecommendation] = Field(
        default_factory=list,
        description="List of new prescriptions to be written",
    )


class DosageDerivation(BaseModelLlmJson):
    """LLM output for computing how much of a medication to dispense.

    The model's ONLY job is to interpret the prescriber's directions into a
    dosing frequency (``units_per_dose`` x ``doses_per_day``). The dispense
    quantity is then recomputed arithmetically from those numbers in
    ``_dosage.py`` — the model never gets to be the sole source of a clinical
    number. ``derivable`` is the refusal switch: when the directions don't
    state a clear frequency, the model must set it false and we leave the
    quantity blank rather than guessing.
    """

    derivable: bool = Field(
        description=(
            "True ONLY if the directions clearly state both how much to take per dose and how "
            "often. False if the frequency or amount is vague, missing, or 'as directed'."
        ),
    )
    units_per_dose: float | None = Field(
        default=None,
        description="Dosage-form units taken per administration (e.g. 1 tablet, 2 puffs); null if not derivable",
    )
    doses_per_day: float | None = Field(
        default=None,
        description="Number of administrations per day implied by the directions; null if not derivable",
    )
    quantity_to_dispense: float | None = Field(
        default=None,
        description=(
            "The model's own estimate of units_per_dose x doses_per_day x days supply; "
            "used only as an internal consistency check; null if not derivable"
        ),
    )
    discrete: bool = Field(
        default=True,
        description=(
            "True for countable forms (tablets, capsules, patches), false for measured forms (mL, grams, ounces)"
        ),
    )


class ReferRecommendation(BaseModelLlmJson):
    specialty: str = Field(description="Medical specialty for the referral (e.g. Cardiology, ENT, Dermatology)")
    indication: str | None = Field(
        default=None,
        description=(
            "The condition or problem this referral addresses, copied verbatim from the note's "
            "problem/assessment name (e.g. 'Shoulder muscle spasm'); null if the note does not state one"
        ),
    )
    clinical_question: str | None = Field(
        default=None,
        description=(
            "One of: 'Cognitive Assistance (Advice/Guidance)', "
            "'Assistance with Ongoing Management', "
            "'Specialized intervention', "
            "'Diagnostic Uncertainty'"
        ),
    )
    reason: str | None = Field(default=None, description="Brief reason or notes for the referral")


class ReferRecommendationList(BaseModelLlmJson):
    referrals: list[ReferRecommendation] = Field(
        default_factory=list,
        description="List of referrals extracted from the clinical note",
    )


class ImagingRecommendation(BaseModelLlmJson):
    study: str = Field(
        description=(
            "The study as the provider described it, including views, body part and side "
            "(e.g. 'KUB X-ray, 3 views', 'Soft tissue ultrasound, left forearm')"
        ),
    )
    keywords: str = Field(
        description=(
            "Comma-separated search terms for the imaging catalog, most specific first (max 5). "
            "Use the catalog's wording: the modality as one word (xray, CT, MRI, ultrasound) and "
            "the body region the catalog uses, e.g. 'xray knee', 'abdomen' for a KUB X-ray, "
            "'retroperitoneal' for a kidney or KUB ultrasound, 'extremity' for an arm or leg"
        ),
    )
    facility: str | None = Field(
        default=None,
        description="The imaging facility or center the provider named; null if none was named",
    )
    urgent: bool = Field(default=False, description="True only if the provider said the study is urgent or STAT")
    indication: str | None = Field(
        default=None,
        description=(
            "The condition or problem this study addresses, copied verbatim from the note's "
            "problem/assessment name; null if the note does not state one"
        ),
    )


class ImagingCodeChoice(BaseModelLlmJson):
    choice: int = Field(
        description="Number of the catalog entry that is the same study as the one ordered; 0 if none is",
    )


class ImagingCenterChoice(BaseModelLlmJson):
    choice: int = Field(
        description="Number of the directory entry that is the facility the provider named; 0 if none is",
    )


class ImagingRecommendationList(BaseModelLlmJson):
    orders: list[ImagingRecommendation] = Field(
        default_factory=list,
        description="List of imaging orders extracted from the clinical note",
    )


class ReconciliationClause(BaseModelLlmJson):
    text: str = Field(description="One clause of the row's final text")
    provenance: str = Field(
        description=(
            "Where this clause's wording came from: 'template' if from the template alone, "
            "'encounter' if from the encounter alone, 'blended' if both contributed"
        ),
    )


class ReconciliationSection(BaseModelLlmJson):
    key: str = Field(description="Lowercase key for the system (e.g. 'constitutional', 'eyes')")
    title: str = Field(description="Display title (e.g. 'CONSTITUTIONAL', 'EYES')")
    text: str = Field(description="The final clinical text for this system")
    updated: bool = Field(
        description=(
            "true if the text was changed from the template based on encounter findings, "
            "false if the template text was kept exactly as-is"
        ),
    )
    clauses: list[ReconciliationClause] = Field(
        default_factory=list,
        description=(
            "The row's text broken into clauses, each labelled with where its wording came "
            "from. Together the clauses must cover the whole of 'text'. This is what the "
            "provider-facing counts read, because a row marked updated=true can still carry "
            "unearned template wording inside it"
        ),
    )


class ReconciliationResult(BaseModelLlmJson):
    sections: list[ReconciliationSection] = Field(
        default_factory=list,
        description="Reconciled sections with update attribution",
    )


class TaskRecommendation(BaseModelLlmJson):
    title: str = Field(description="Concise task title (e.g. 'Schedule follow-up in 2 weeks')")
    due_date_hint: str | None = Field(
        default=None,
        description="Relative or absolute due date if mentioned (e.g. '2 weeks', 'next Monday')",
    )
    assignee_hint: str | None = Field(
        default=None,
        description="Who should handle this task if mentioned (e.g. 'front desk', 'nurse')",
    )
    comment: str | None = Field(default=None, description="Additional details or context for the task")
    reason: str = Field(
        description="The transcript excerpt or context that prompted this task recommendation",
    )


class TaskRecommendationList(BaseModelLlmJson):
    tasks: list[TaskRecommendation] = Field(
        default_factory=list,
        description="List of tasks extracted from the transcript and clinical note",
    )


class DiagnosisResolutionStep(BaseModelLlmJson):
    """One grounded-selection step for an uncoded diagnosis block.

    The model is an oracle over a retrieved set of REAL ICD-10 codes — it may only
    select codes present in the candidate list it was shown, never invent one. When
    nothing in the shown list fits the documented clinical picture, it returns
    ``more_search_terms`` so the caller can retrieve better candidates and ask again.
    """

    selected_code: str | None = Field(
        default=None,
        description=(
            "The single best ICD-10 code for this block, copied VERBATIM from the provided "
            "candidate list. Null if none of the provided candidates fit the documented picture."
        ),
    )
    confidence: str = Field(
        default="low",
        description=(
            "'high' only when one provided candidate clearly and specifically matches the "
            "documented diagnosis; 'medium' when a candidate is plausible but not certain; "
            "'low' when no provided candidate is a good fit."
        ),
    )
    ranked_codes: list[str] = Field(
        default_factory=list,
        description=(
            "Up to 6 ICD-10 codes from the provided candidate list, best-first, to offer the "
            "provider. Every entry MUST be copied verbatim from the provided list."
        ),
    )
    more_search_terms: list[str] = Field(
        default_factory=list,
        description=(
            "Clinical search terms (synonyms, the specific diagnosis, or differential) to look "
            "up when no provided candidate fits — e.g. 'hypoalbuminemia', 'pulmonary edema', "
            "'iron deficiency anemia'. Leave empty when a provided candidate is selected."
        ),
    )


class EvidenceTurn(BaseModelLlmJson):
    speaker: str = Field(description="Speaker label of the transcript turn")
    quote: str = Field(description="Verbatim quote from the transcript, lightly cleaned of disfluencies")
    item_id: str = Field(description="item_id of the transcript turn the quote came from")


# The two questionnaire fill models validate leniently where the rest of this file does
# not. ``BaseModelLlmJson`` sets ``extra="forbid"``, and on a real run the model added a
# stray top-level key alongside eight correctly grounded answers; forbidding it threw all
# eight away and reported the questionnaire as failed. ``additionalProperties: false`` is
# kept in the schema the model is shown, so the constraint is still stated - it is only no
# longer enforced destructively on the way back in.
_LENIENT = ConfigDict(extra="ignore", json_schema_extra={"additionalProperties": False})


class QuestionnaireItemFill(BaseModelLlmJson):
    model_config = _LENIENT

    question_dbid: int = Field(description="dbid of the question being answered")
    status: str = Field(description="answered, denied, or not_assessed")
    selected_option_dbid: int | None = Field(
        default=None, description="Single choice: dbid of the one chosen option; null otherwise"
    )
    selected_option_dbids: list[int] = Field(
        default_factory=list, description="Multiple choice: dbids of every option the respondent affirmed"
    )
    value: str | None = Field(
        default=None, description="Free-text statement, or the stated integer as a string; null otherwise"
    )
    evidence: list[EvidenceTurn] = Field(
        default_factory=list, description="Transcript turn(s) supporting the answer; required unless not_assessed"
    )
    confidence: str = Field(default="low", description="high, medium, or low")
    rationale: str = Field(default="", description="One sentence linking the evidence to the classification")


class QuestionnaireFillResult(BaseModelLlmJson):
    # Deliberately carries no ``questionnaire_dbid``. Nothing read it - the caller keys
    # results by the dbid it asked for - and the model was never told the dbid in the
    # first place, so a required field it had to invent sat one letter away from the
    # item-level ``questionDbid``. That is the collision the stray key came out of.
    model_config = _LENIENT

    items: list[QuestionnaireItemFill] = Field(
        default_factory=list,
        description="One entry per answered or explicitly denied question; omit untouched questions",
    )


class LabTestEntry(BaseModelLlmJson):
    name: str = Field(description="Display name of the test (e.g. 'Complete Blood Count')")
    keywords: str = Field(
        description="Comma-separated synonyms for compendium search (max 5)",
    )


class LabRecommendation(BaseModelLlmJson):
    tests: list[LabTestEntry] = Field(
        description="Tests intended to be ordered together as one requisition",
    )
    fasting_required: bool | None = Field(
        default=None,
        description="True if provider mentioned fasting; null if not discussed",
    )
    comment: str | None = Field(
        default=None,
        description="Brief note about the order (max 128 chars)",
    )
    reason: str = Field(
        description="Note excerpt or paraphrase explaining why the provider is ordering this",
    )


class LabRecommendationList(BaseModelLlmJson):
    orders: list[LabRecommendation] = Field(
        default_factory=list,
        description="List of lab orders extracted from the clinical note",
    )


class AoeAnswer(BaseModelLlmJson):
    test_order_code: str = Field(description="The order_code of the test this answer is for")
    question_code: str = Field(description="The AOE question code")
    answer: str = Field(
        description=(
            "Answer value. For select/radio: the matching choice's `value`. "
            "For text: short faithful free text. For date: ISO date. "
            "For boolean/numeric: the literal value."
        ),
    )
    confidence: str = Field(
        description=("'high' if directly stated in transcript, 'medium' if clearly inferable, 'low' if guessed"),
    )


class AoeAnswerList(BaseModelLlmJson):
    answers: list[AoeAnswer] = Field(
        default_factory=list,
        description="List of AOE answers extracted from the transcript",
    )
