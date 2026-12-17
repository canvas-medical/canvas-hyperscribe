class Constants:
    ANTHROPIC_CHAT_TEXT = "claude-sonnet-5-5"  # LLM model used for text completion
    ANTHROPIC_REASONING_TEXT = "claude-opus-5-5"
    AWS3_LINK_EXPIRATION_SECONDS = 1200  # duration of an AWS S3 link
    API_SIGNED_EXPIRATION_SECONDS = 3600
    CYCLE_TRANSCRIPT_OVERLAP_MIN = 5
    CYCLE_TRANSCRIPT_OVERLAP_MAX = 250
    CYCLE_TRANSCRIPT_OVERLAP_DEFAULT = 100
    DISCUSSION_CACHED_DURATION = 90  # minutes before a discussion is cleared
    ELEVEN_LABS_AUDIO = "scribe_v1"  # model used for speech to text
    GOOGLE_CHAT_ALL = "models/gemini-2.5-flash"  # LLM model used for speech to text and text completion
    GOOGLE_REASONING_TEXT = "models/gemini-2.5-pro"

    # number of staged common commands to use the hierarchical detection flow
    HIERARCHICAL_DETECTION_THRESHOLD_MIN = 0
    HIERARCHICAL_DETECTION_THRESHOLD_MAX = 999
    HIERARCHICAL_DETECTION_THRESHOLD_DEFAULT = 5

    MAX_AUDIO_INTERVAL_SECONDS = "15"
    MAX_AUTHENTICATION_TIME = 3600
    MAX_ATTEMPTS_LLM_HTTP = 3
    MAX_ATTEMPTS_LLM_JSON = 3
    MAX_ATTEMPTS_CANVAS_SERVICES = 2
    MAX_TIME_OUT_CANVAS_SERVICES = 7
    MAX_CHARGE_DESCRIPTIONS = (
        500  # limit to the charge descriptions submitted to the LLM to retrieve the CPT code of a Perform command
    )
    CYCLE_DATA_MAX_ATTEMPTS = 3
    CYCLE_DATA_PAUSE_SECONDS = 3
    STUCK_SESSION_WAITING_CYCLES_THRESHOLD = 5
    # max parallel executions
    MAX_WORKERS_MIN = 1
    MAX_WORKERS_MAX = 10
    MAX_WORKERS_DEFAULT = 3
    # type of LLM to use (choice limited to the rubric generation and scores)
    TEXT_MODEL_TYPE = "TextModelType"
    TEXT_MODEL_REASONING = "reasoning"
    TEXT_MODEL_CHAT = "chat"

    MEMORY_LOG_LABEL = "main"
    OPENAI_CHAT_AUDIO = "gpt-4o-audio-preview"  # LLM model used for speech to text
    OPENAI_CHAT_TEXT = "gpt-4.1"  # LLM model used for text completion
    OPENAI_CHAT_TEXT_O3 = "o3"
    OPENAI_REASONING_TEXT = "o3"  # LLM model used for reasoning
    O3_TEMPERATURE = 1.0
    QUESTIONNAIRE_1STEP_MAX_QUESTIONS = 4  # number of questions before triggering a 2-step questionnaire flow
    VENDOR_ANTHROPIC = "Anthropic"
    VENDOR_ELEVEN_LABS = "ElevenLabs"
    VENDOR_GOOGLE = "Google"
    VENDOR_NABLA = "Nabla"
    VENDOR_OPENAI = "OpenAI"
    VENDOR_NOTION_API_VERSION = "2022-06-28"
    VENDOR_NOTION_API_BASE_URL = "https://api.notion.com/v1/pages"
    #
    FAUX_NOTE_UUID = "_NoteUuid"
    FAUX_PATIENT_UUID = "_PatientUuid"
    FAUX_PROVIDER_UUID = "_ProviderUuid"
    # schema_key field values of the Command view (canvas_sdk.v1.data.command.Command)
    SCHEMA_KEY_ADJUST_PRESCRIPTION = "adjustPrescription"
    SCHEMA_KEY_ALLERGY = "allergy"
    SCHEMA_KEY_ASSESS = "assess"
    SCHEMA_KEY_CLOSE_GOAL = "closeGoal"
    SCHEMA_KEY_DIAGNOSE = "diagnose"
    SCHEMA_KEY_FAMILY_HISTORY = "familyHistory"
    SCHEMA_KEY_FOLLOW_UP = "followUp"
    SCHEMA_KEY_GOAL = "goal"
    SCHEMA_KEY_HISTORY_OF_PRESENT_ILLNESS = "hpi"
    SCHEMA_KEY_IMAGING_ORDER = "imagingOrder"
    SCHEMA_KEY_IMMUNIZATION = "immunizationStatement"
    SCHEMA_KEY_IMMUNIZE = "immunize"
    SCHEMA_KEY_INSTRUCT = "instruct"
    SCHEMA_KEY_LAB_ORDER = "labOrder"
    SCHEMA_KEY_MEDICAL_HISTORY = "medicalHistory"
    SCHEMA_KEY_MEDICATION = "medicationStatement"
    SCHEMA_KEY_PERFORM = "perform"
    SCHEMA_KEY_PHYSICAL_EXAM = "exam"
    SCHEMA_KEY_PLAN = "plan"
    SCHEMA_KEY_PRESCRIPTION = "prescribe"
    SCHEMA_KEY_QUESTIONNAIRE = "questionnaire"
    SCHEMA_KEY_REASON_FOR_VISIT = "reasonForVisit"
    SCHEMA_KEY_REFER = "refer"
    SCHEMA_KEY_REFILL = "refill"
    SCHEMA_KEY_REMOVE_ALLERGY = "removeAllergy"
    SCHEMA_KEY_RESOLVE_CONDITION = "resolveCondition"
    SCHEMA_KEY_REVIEW_OF_SYSTEM = "ros"
    SCHEMA_KEY_STOP_MEDICATION = "stopMedication"
    SCHEMA_KEY_STRUCTURED_ASSESSMENT = "structuredAssessment"
    SCHEMA_KEY_SURGERY_HISTORY = "surgicalHistory"
    SCHEMA_KEY_TASK = "task"
    SCHEMA_KEY_UPDATE_DIAGNOSE = "updateDiagnosis"
    SCHEMA_KEY_UPDATE_GOAL = "updateGoal"
    SCHEMA_KEY_VITALS = "vitals"
    # Template permissions — shared cache prefix must match brigade_note_templates/template_cache.py.
    # We bypass the plugin-scoped get_cache() (which auto-prefixes with the calling
    # plugin's name) so that both plugins read/write the same cache keys.
    TEMPLATE_SHARED_CACHE_PREFIX = "note_template_permissions"
    # Cache key prefix (must match note_templates/utils/constants.py)
    TEMPLATE_COMMAND_PERMISSIONS_KEY_PREFIX = "note_template_cmd_perms_"
    #
    CUSTOMER_IDENTIFIER = "CUSTOMER_IDENTIFIER"
    #
    SECRET_API_SIGNING_KEY = "APISigningKey"
    SECRET_AUDIO_HOST = "AudioHost"
    SECRET_AUDIO_HOST_PRE_SHARED_KEY = "AudioHostSharedSecret"
    SECRET_AUDIO_INTERVAL = "AudioIntervalSeconds"
    SECRET_AUDIO_LLM_KEY = "KeyAudioLLM"
    SECRET_AUDIO_LLM_VENDOR = "VendorAudioLLM"
    SECRET_AUDIT_LLM = "AuditLLMDecisions"
    SECRET_AWS_BUCKET_LOGS = "AwsBucketLogs"
    SECRET_AWS_BUCKET_TUNING = "AwsBucketTuning"
    SECRET_AWS_KEY = "AwsKey"
    SECRET_AWS_REGION = "AwsRegion"
    SECRET_AWS_SECRET = "AwsSecret"
    SECRET_COMMANDS_LIST = "CommandsList"
    SECRET_COMMANDS_POLICY = "CommandsPolicy"
    SECRET_CUSTOM_PROMPTS = "CustomPrompts"
    SECRET_CYCLE_TRANSCRIPT_OVERLAP = "CycleTranscriptOverlap"
    SECRET_HIERARCHICAL_DETECTION_THRESHOLD = "HierarchicalDetectionThreshold"
    SECRET_IS_TUNING = "IsTuning"
    SECRET_MAX_WORKERS = "MaxWorkers"
    SECRET_STAFFERS_LIST = "StaffersList"
    SECRET_STAFFERS_POLICY = "StaffersPolicy"
    SECRET_STRUCTURED_RFV = "StructuredReasonForVisit"
    SECRET_TEXT_LLM_KEY = "KeyTextLLM"
    SECRET_TEXT_LLM_VENDOR = "VendorTextLLM"
    SECRET_NOTION_FEEDBACK_DATABASE_ID = "NotionFeedbackDatabaseId"
    SECRET_SCRIBE_BACKEND = "ScribeBackend"  # JSON: {"vendor": "nabla", "region": "us", ...}
    SECRET_SCRIBE_NOTE_TYPES = "ScribeNoteTypes"  # Comma-separated note type names
    SECRET_ALERT_FACILITY_COMMANDS = "AlertFacilityCommands"  # Comma-separated command types
    SECRET_SCRIBE_DEBUG_STAFFERS = "ScribeDebugStaffers"  # Comma-separated staff keys for debug apps
    SECRET_VISIT_TEMPLATES = "VisitTemplates"  # JSON: {"templates": [...]}
    # Comma-separated section kinds whose card offers the provider a button to merge
    # the visit-template scaffold into the AI findings: ros, physical_exam,
    # mental_status_exam. Nothing merges automatically - generation leaves the exam as
    # the AI produced it, and the merge is one provider click per card.
    # Unset/blank = no button on any of them; the manual Template menu still works.
    SECRET_SCRIBE_EXAM_TEMPLATE_MERGE = "ScribeExamTemplateMerge"
    SECRET_NOTION_API_KEY = "NotionAPIKey"
    SECRET_MODALITY = "Modality"
    SECRET_SCRIBE_TAB_NAME = "ScribeTabName"
    # Strict "true" enables hiding the chart-section command buttons while the
    # Scribe tab is active; any other value (including unset) leaves them visible.
    SECRET_SCRIBE_HIDE_CHART_BUTTONS = "ScribeHideChartButtons"
    MODALITY_SCRIBE = "scribe"
    # PILOT: remove SECRET_SCRIBE_PILOT_STAFFERS when scribe pilot ends
    SECRET_SCRIBE_PILOT_STAFFERS = "ScribePilotStaffers"
    # Comma-separated staff keys allowed the prescription dispense-field engine
    # (quantity / days supply / refills / dispense type). Blank = all users.
    SECRET_SCRIBE_PRESCRIPTION_STAFFERS = "ScribePrescriptionStaffers"
    # Comma-separated staff keys allowed to fill questionnaires from the visit
    # transcript. Blank = all users, matching the dispense-staffers convention.
    SECRET_SCRIBE_QUESTIONNAIRE_FILL_STAFFERS = "ScribeQuestionnaireFillStaffers"
    # Model and reasoning effort for the questionnaire fill, both overridable so
    # they can be retuned without a deploy.
    SECRET_SCRIBE_FILL_MODEL = "ScribeFillModel"
    SECRET_SCRIBE_FILL_EFFORT = "ScribeFillEffort"
    # Opt-in switch for the lab Ask-On-Order-Entry pass. Blank/unset = off, because the
    # answers are review-only today: LabOrderCommand has no AOE field to write them to.
    SECRET_SCRIBE_LAB_AOE = "ScribeLabAoeEnabled"
    # Opt-in switch for lab order recommendations as a whole. Blank/unset = off, so an
    # instance only gets them once someone has chosen to turn them on.
    SECRET_SCRIBE_LAB_RECOMMENDATIONS = "ScribeLabRecommendationsEnabled"
    # Opt-in switch for imaging order recommendations. Blank/unset = off.
    SECRET_SCRIBE_IMAGING_RECOMMENDATIONS = "ScribeImagingRecommendationsEnabled"
    SECRET_TRIAL_STAFFERS_LIST = "TrialStaffersList"
    # JSON credentials which take precedence over the secrets
    AWS_S3_CREDENTIALS_LOGS = "S3CredentialsLogs"
    AWS_S3_CREDENTIALS_TUNING = "S3CredentialsTuning"
    #
    NOTE_SECTION_ASSESSMENT = "Assessment"
    NOTE_SECTION_HISTORY = "History"
    NOTE_SECTION_OBJECTIVE = "Objective"
    NOTE_SECTION_PLAN = "Plan"
    NOTE_SECTION_PROCEDURES = "Procedures"
    NOTE_SECTION_SUBJECTIVE = "Subjective"
    NOTE_SECTIONS = [
        NOTE_SECTION_ASSESSMENT,
        NOTE_SECTION_HISTORY,
        NOTE_SECTION_OBJECTIVE,
        NOTE_SECTION_PLAN,
        NOTE_SECTION_PROCEDURES,
        NOTE_SECTION_SUBJECTIVE,
    ]
    #
    TRIAL_PATIENT_FIRST_NAME_STARTSWITH = "Hyperscribe"
    TRIAL_PATIENT_LAST_NAME_STARTSWITH = "ZZTest"
    #
    PROGRESS_END_OF_MESSAGES = "EOF"
    PROGRESS_EXPIRATION_SECONDS = 7200
    PROGRESS_SECTION_EVENTS = "events:7"
    PROGRESS_SECTION_MEDICAL_NEW = "events:1"
    PROGRESS_SECTION_MEDICAL_UPDATED = "events:2"
    PROGRESS_SECTION_TECHNICAL = "events:4"
    PROGRESS_SECTION_TRANSCRIPT = "transcript"
    PROGRESS_SETTING_KEY = "sendProgress"
    #
    PLUGIN_API_BASE_ROUTE = "/plugin-io/api/hyperscribe"
    PLUGIN_WS_BASE_ROUTE = "/plugin-io/ws/hyperscribe"
    #
    AUDIO_IDLE_PAUSE = "pause"
    AUDIO_IDLE_RESUME = "resume"
    AUDIO_IDLE_END = "end"
    #
    WS_CHANNEL_PROGRESSES = "progresses"
    USER_TYPE_STAFF = "Staff"
