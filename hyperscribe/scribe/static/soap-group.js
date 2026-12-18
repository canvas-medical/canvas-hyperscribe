import { h } from 'https://esm.sh/preact@10.25.4';
import { useState, useEffect, useRef, useCallback } from 'https://esm.sh/preact@10.25.4/hooks';
import htm from 'https://esm.sh/htm@3.1.1';
import { useAutosave, useCloseOnOutside, SaveStatus } from '/plugin-io/api/hyperscribe/scribe/static/utils/autosave.js';
import { assessableConditions } from '/plugin-io/api/hyperscribe/scribe/static/utils/assessable-conditions.js';
import { CommandRow } from '/plugin-io/api/hyperscribe/scribe/static/command-row.js';
import { AllergyRow } from '/plugin-io/api/hyperscribe/scribe/static/allergy-row.js';
import { MedicationRow } from '/plugin-io/api/hyperscribe/scribe/static/medication-row.js';
import { VitalsRow } from '/plugin-io/api/hyperscribe/scribe/static/vitals-row.js';
import { TaskRow } from '/plugin-io/api/hyperscribe/scribe/static/task-row.js';
import { OrderRow } from '/plugin-io/api/hyperscribe/scribe/static/order-row.js';
import { FavoritesButton } from '/plugin-io/api/hyperscribe/scribe/static/favorites-picker.js';
import { HistoryReviewRow } from '/plugin-io/api/hyperscribe/scribe/static/history-review-row.js';
import { ExamSectionsRow } from '/plugin-io/api/hyperscribe/scribe/static/sections-exam-row.js';
import { HistoryEntryRow } from '/plugin-io/api/hyperscribe/scribe/static/history-entry-row.js';
import { DiagnoseRow } from '/plugin-io/api/hyperscribe/scribe/static/diagnose-row.js';
import { QuestionnaireRow } from '/plugin-io/api/hyperscribe/scribe/static/questionnaire-row.js';
import { ChargeMatrix } from '/plugin-io/api/hyperscribe/scribe/static/charge-matrix.js';
import { editorKey, markUnsent, addNowHeld } from '/plugin-io/api/hyperscribe/scribe/static/utils/add-now-hold.js';
import { medicationOptionLabel } from './med-option-label.js';

const html = htm.bind(h);

// KOALA-5485: section_keys whose already-documented commands can be edited
// during amendment. RFV (chief_complaint) goes through a direct EDIT effect;
// CustomCommand-routed sections (_ros, _history_review, _chart_review,
// physical_exam, lab_results, imaging_results) go through EnterInError +
// Originate; everything else goes through EnterInError + Originate + Commit.
//
// Covers every command_type in `_BUILDERS` EXCEPT orders (prescribe, refill,
// adjust_prescription, refer, imaging_order, lab_order) and questionnaires
// (which need a 4-effect amend route, deferred to a follow-up ticket).
//
// MIRRORED in three places - keep all in sync until single-sourcing lands
// (follow-up ticket):
//   - hyperscribe/scribe/commands/builder.py (EDITABLE_AMEND_SECTIONS)
//   - hyperscribe/scribe/static/summary.js (EDITABLE_AMEND_SECTIONS)
//   - hyperscribe/scribe/static/soap-group.js (this file)
const EDITABLE_AMEND_SECTIONS = new Set([
  // DIRECT_EDIT
  'chief_complaint',
  // CUSTOM_COMMAND_ROUTED
  '_ros',
  '_history_review',
  '_chart_review',
  'mental_status_exam',
  'physical_exam',
  'lab_results',
  'imaging_results',
  // VOID_RECREATE - SOAP-section-anchored
  'history_of_present_illness',
  'current_medications',
  'allergies',
  'vitals',
  'past_medical_history',
  'past_surgical_history',
  'family_history',
  'assessment_and_plan',
  'plan',
  // VOID_RECREATE - ad-hoc buckets (rows added during a session retain these
  // section_keys after approval+reload).
  '_ad_hoc',
  '_objective_ad_hoc',
  '_history_ad_hoc',
  '_subjective_ad_hoc',
  '_charges_ad_hoc',
]);

// Command types that MUST NEVER be amended, regardless of section_key.
// Three reasons a command_type lands here (see builder.py for fuller writeup):
//   1. STRUCTURALLY IMPOSSIBLE: no COMMIT_*_COMMAND interpreter in home-app.
//   2. STRUCTURALLY AWKWARD: EIE works, no COMMIT - needs a 4-effect route.
//   3. POLICY EXCLUDED: full wiring exists, but amend-after-dispatch is the
//      wrong abstraction (a cancel/resend workflow is the right shape).
//
// Questionnaire IS amendable now (originate(commit=True) shortcut — backend
// emits EIE + originate-with-values-and-commit, 2 effects).
//
// MIRRORED with builder.py's NON_EDITABLE_AMEND_COMMAND_TYPES.
const NON_EDITABLE_AMEND_COMMAND_TYPES = new Set([
  // 1. Structurally impossible (no COMMIT_*_COMMAND interpreter):
  'prescribe',
  'refill',
  'adjust_prescription',
  // 2. Structurally awkward (EIE exists, no COMMIT - 4-effect route needed):
  'refer',
  'imaging_order',
  // 3. Policy excluded (full wiring exists; amend after lab-partner ticket
  //    dispatch creates downstream confusion - cancel/resend is the right shape):
  'lab_order',
]);

// rowLockedDuringAmendment(command, readOnly, isAmending) returns true when
// the row should remain read-only. The existing behavior was simply
// `readOnly || already_documented`; during amendment we relax the lock for
// commands whose section_key is in the editable allowlist AND whose
// command_type is not in the denylist.
function rowLocked(command, readOnly, isAmending) {
  if (readOnly) return true;
  // "On the note" means either flag — same predicate as the insertable
  // filter (8ea1df36 back-compat fix) and handleMakeChanges. Pre-existing
  // finalized notes signed before the explicit already_documented stamp
  // shipped carry command_uuid but not the flag; without command_uuid
  // here those pre-stamp rows fall through as "not on the note" and look
  // editable in amend mode — visually inconsistent against post-stamp
  // rows AND lets the user think they can amend a NON_EDITABLE command
  // type (questionnaire, prescribe, refer, etc.) which the backend will
  // reject.
  const onNote = command.already_documented || command.command_uuid;
  if (!onNote) return false;
  if (
    isAmending &&
    command.command_uuid &&
    EDITABLE_AMEND_SECTIONS.has(command.section_key) &&
    !NON_EDITABLE_AMEND_COMMAND_TYPES.has(command.command_type)
  ) {
    return false;
  }
  return true;
}

const CHARGE_SEARCH_BASE = '/plugin-io/api/hyperscribe/scribe-session';

const REMOVAL_TYPES = new Set(['stop_medication', 'remove_allergy', 'resolve_condition']);

function RemovalRow({ command, commandIndex, onEdit, onDelete, readOnly, patientId, alertFacilityCommands = new Set() }) {
  const data = command.data || {};
  const type = command.command_type;
  const hasItem = !!(data.medication_id || data.allergy_id || data.condition_id);
  const [items, setItems] = useState([]);
  const [loading, setLoading] = useState(false);

  const config = {
    // descriptionField reads the sig off the endpoint payload; descriptionDataField
    // persists it onto the command so the card still reads correctly after the stop
    // is committed and the medication leaves the patient's active list. Only
    // stop_medication carries them, so allergy and condition options are unchanged.
    stop_medication: { endpoint: 'patient-medications', listKey: 'medications', idField: 'medication_id', nameField: 'medication_name', descriptionField: 'sig', descriptionDataField: 'medication_sig', labelPlural: 'medications', placeholder: 'Select medication to stop...', actionLabel: 'STOP' },
    remove_allergy: { endpoint: 'patient-allergies', listKey: 'allergies', idField: 'allergy_id', nameField: 'allergy_name', labelPlural: 'allergies', placeholder: 'Select allergy to remove...', actionLabel: 'REMOVE' },
    resolve_condition: { endpoint: 'patient-conditions', listKey: 'conditions', idField: 'condition_id', nameField: 'condition_name', labelPlural: 'conditions', placeholder: 'Select condition to resolve...', actionLabel: 'RESOLVE' },
  }[type];

  useEffect(() => {
    if (hasItem || !patientId || !config) return;
    let cancelled = false;
    setLoading(true);
    fetch(`${CHARGE_SEARCH_BASE}/${config.endpoint}?patient_id=${encodeURIComponent(patientId)}`)
      .then(r => r.json())
      .then(json => {
        if (cancelled) return;
        const list = json[config.listKey] || json.conditions || [];
        setItems(list.map(item => ({
          id: item.id || item.condition_id,
          name: item.name || item.display || '',
          description: config.descriptionField ? (item[config.descriptionField] || '') : '',
        })));
      })
      .catch(() => setItems([]))
      .finally(() => { if (!cancelled) setLoading(false); });
    return () => { cancelled = true; };
  }, [hasItem, patientId, type]);

  const handleSelectChange = (e) => {
    const selectedId = e.target.value;
    if (!selectedId) return;
    const item = items.find(i => i.id === selectedId);
    if (!item) return;
    onEdit(commandIndex, {
      ...data,
      [config.idField]: item.id,
      [config.nameField]: item.name,
      ...(config.descriptionDataField ? { [config.descriptionDataField]: item.description || '' } : {}),
    });
  };

  const handleRemove = (e) => {
    e.stopPropagation();
    onDelete(commandIndex);
  };

  if (!hasItem) {
    return html`
      <div class="removal-row">
        ${loading
          ? html`<span class="removal-loading">Loading...</span>`
          : items.length > 0
            ? html`<select class="removal-select" onChange=${handleSelectChange} autoFocus>
                <option value="">${config.placeholder}</option>
                ${items.map(item => html`<option key=${item.id} value=${item.id}>${medicationOptionLabel(item.name, item.description)}</option>`)}
              </select>`
            : html`<span class="removal-empty">No active ${config.labelPlural}</span>`
        }
      </div>
    `;
  }

  const itemName = data[config.nameField] || '';
  // The directions the medication was stopped at, captured at selection. Absent on a
  // command created before this shipped or loaded back from a documented note, which
  // renders as the name alone. Shown in full rather than truncated: a card can wrap.
  const itemDescription = config.descriptionDataField ? (data[config.descriptionDataField] || '') : '';
  return html`
    <div class="removal-row${readOnly ? ' read-only' : ''}">
      <span class="removal-action-label">${config.actionLabel}</span>
      <span class="removal-item-name">${itemName}${itemDescription && html`<span class="removal-item-sig">${itemDescription}</span>`}</span>
    </div>
    ${type === 'stop_medication' && readOnly && (data.rationale || (alertFacilityCommands.has(command.command_type) && (data.alert_facility === true || data.alert_facility === false))) && html`
      <div style="margin-top: 2px;">
        ${data.rationale && html`<div style="font-size: 13px; color: #6b7280;">${data.rationale}</div>`}
        ${alertFacilityCommands.has(command.command_type) && (data.alert_facility === true || data.alert_facility === false) && html`<div class="order-view-alert-facility">Alert Facility: ${data.alert_facility ? 'Yes' : 'No'}</div>`}
      </div>
    `}
    ${type === 'stop_medication' && hasItem && !readOnly && html`
      <div class="history-form-field" style="margin-top: 8px;">
        <label class="history-form-label">Rationale</label>
        <input
          type="text"
          class="history-form-input"
          value=${data.rationale || ''}
          onInput=${(e) => onEdit(commandIndex, { ...data, rationale: e.target.value })}
          placeholder="Reason for stopping..."
        />
      </div>
      ${alertFacilityCommands.has(command.command_type) && html`
      <div class="history-form-field" style="margin-top: 8px;">
        <button type="button" class="alert-facility-toggle" onClick=${() => onEdit(commandIndex, { ...data, alert_facility: !data.alert_facility })}>
          <div class="toggle-switch${data.alert_facility === true ? ' on' : ''}">
            <div class="toggle-knob" />
          </div>
          Alert Facility
        </button>
      </div>
      `}
    `}
  `;
}

const NARRATIVE_SECTIONS = new Set(['chief_complaint', 'history_of_present_illness', 'plan', 'assessment_and_plan', 'appointments', 'lab_results', 'imaging_results']);
const PLAN_SECTIONS = new Set(['plan', 'assessment_and_plan']);
const ORDER_TYPES = new Set(['prescribe', 'refill', 'adjust_prescription', 'lab_order', 'imaging_order', 'refer']);
const HISTORY_TYPES = new Set(['familyHistory', 'medicalHistory', 'surgicalHistory']);

// Map section keys to the history command type that belongs under them.
const SECTION_TO_HISTORY_TYPE = {
  'past_medical_history': 'medicalHistory',
  'past_surgical_history': 'surgicalHistory',
  'family_history': 'familyHistory',
};
const HISTORY_ADD_LABELS = {
  'medicalHistory': '+ Medical Hx',
  'surgicalHistory': '+ Surgical Hx',
  'familyHistory': '+ Family Hx',
};

// Returns true if a command/recommendation would have been inserted by handleInsert.
function wasInserted(cmd, isRec = false) {
  // Items added via "Add Now" were already inserted — show them in approved view.
  if (cmd._added_now) return true;
  if (isRec) {
    // KOALA-5687: mirror the command branch's KOALA-5485 semantics for recs.
    // An accepted recommendation inserted via the Approve flow carries a
    // command_uuid AND already_documented — it IS on the note and must keep
    // rendering in its SOAP section in the approved/readOnly view. The previous
    // `accepted && !already_documented` test hid EVERY such inserted rec
    // (medication_statement, allergy, refer, task, prescribe) post-approve; that
    // was latent until KOALA-5687 stopped them reshuffling into ADDITIONAL
    // COMMANDS, which had been the only thing rendering them. already_documented
    // WITHOUT a command_uuid is external/legacy chart context → stay hidden.
    if (!cmd.accepted || !cmd.display) return false;
    if (cmd.already_documented && !cmd.command_uuid) return false;
    return true;
  }
  // KOALA-5485 changed ``already_documented`` semantics: it now also gets
  // stamped on commands inserted via THIS session's Approve (so amendment
  // mode can identify what's in the chart). A command with both flags set
  // — ``already_documented: true`` AND a ``command_uuid`` — was inserted by
  // this session and should still render post-approve. Only commands with
  // ``already_documented: true`` AND no ``command_uuid`` came from outside
  // this session (legacy chart commands loaded for context) and should hide.
  if (cmd.already_documented && !cmd.command_uuid) return false;
  if (!cmd.display) return false;
  // KOALA-5687: tolerate a missing `data` object. A thin `from_the_note` card
  // (label + details, no structured `data`) must never reach this function in a
  // SOAP group post-fix, but an unguarded `cmd.data.x` read here would throw and
  // blank the entire Scribe tab if one ever did. Default to {} so an incomplete
  // command is treated as "not inserted" instead of crashing the render.
  const data = cmd.data || {};
  if (cmd.command_type === 'imaging_order' && (!data.image_code || !data.service_provider || !data.ordering_provider_id || !data.diagnosis_codes || data.diagnosis_codes.length === 0)) return false;
  if (cmd.command_type === 'prescribe' && (!data.fdb_code || !data.sig || data.quantity_to_dispense == null || !data.type_to_dispense || data.refills == null)) return false;
  if ((cmd.command_type === 'refill' || cmd.command_type === 'adjust_prescription') && !data.fdb_code) return false;
  if (cmd.command_type === 'lab_order' && (!data.lab_partner || !data.tests_order_codes || data.tests_order_codes.length === 0)) return false;
  if (cmd.command_type === 'refer' && (!data.service_provider || !data.clinical_question || !data.notes_to_specialist || !data.diagnosis_codes || data.diagnosis_codes.length === 0)) return false;
  if (cmd.command_type === 'perform' && (!data.cpt_code || cmd.selected === false)) return false;
  if (cmd.command_type === 'diagnose' && (!data.icd10_code || !data.accepted)) return false;
  return true;
}

// Map group title → review command section key + label + position
const REVIEW_COMMANDS = {
  SUBJECTIVE: { sectionKey: '_ros', label: 'ROS', color: 'ros', position: 'after' },
  HISTORY: { sectionKey: '_history_review', label: 'History Review', color: 'history_review', position: 'before' },
  OBJECTIVE: { sectionKey: '_chart_review', label: 'Chart Review', color: 'chart_review', position: 'before' },
};

// Note section keys that are fully represented by a review command.
const REVIEW_SOURCE_KEYS = {
  '_ros': 'review_of_systems',
};

function getCoveredKeys(commandBySectionKey) {
  const covered = new Set();
  for (const { sectionKey } of Object.values(REVIEW_COMMANDS)) {
    const cmds = commandBySectionKey && commandBySectionKey[sectionKey];
    if (cmds && cmds.length > 0) {
      for (const sec of cmds[0].command.data.sections || []) {
        covered.add(sec.key);
      }
      // Also cover the original note section that was split into this review command.
      const sourceKey = REVIEW_SOURCE_KEYS[sectionKey];
      if (sourceKey) covered.add(sourceKey);
    }
  }
  return covered;
}

export function parseAPBlocks(text) {
  if (!text) return [];
  const lines = text.split('\n');
  const blocks = [];
  let current = null;

  for (const line of lines) {
    const trimmed = line.trim();
    if (trimmed === '') {
      // Blank line — finalize current block if it exists.
      if (current) {
        blocks.push(current);
        current = null;
      }
      continue;
    }
    const isBullet = /^[-•*]/.test(trimmed);
    if (!isBullet && current === null) {
      // Non-bullet line without an active block → new problem header.
      current = { header: trimmed, body: [] };
    } else if (!isBullet && current && current.body.length === 0) {
      // Another non-bullet line before any bullets — append to header.
      current.header += '\n' + trimmed;
    } else if (current) {
      current.body.push(trimmed);
    } else {
      // Bullet without a preceding header — orphan block.
      current = { header: '', body: [trimmed] };
    }
  }
  if (current) blocks.push(current);
  return blocks;
}

function significantWords(text) {
  const stop = new Set(['a','an','the','of','and','or','with','without','in','on','for','to','by','is','are','was','were','not','no','possible','probable','likely','suspected']);
  return text.toLowerCase().replace(/[^a-z0-9\s]/g, '').split(/\s+/).filter(w => w.length > 1 && !stop.has(w));
}

function wordOverlap(a, b) {
  const setA = new Set(significantWords(a));
  const wordsB = significantWords(b);
  if (setA.size === 0 || wordsB.length === 0) return 0;
  const matches = wordsB.filter(w => setA.has(w)).length;
  return matches / Math.min(setA.size, wordsB.length);
}

export function matchCondition(header, conditions) {
  if (!conditions || !header) return null;
  const norm = header.toLowerCase();

  // Pass 1: exact substring match (either direction).
  for (const c of conditions) {
    const display = (c.display || '').toLowerCase();
    if (display && (norm.includes(display) || display.includes(norm))) return c;
    for (const code of (c.coding || [])) {
      const cd = (code.display || '').toLowerCase();
      if (cd && (norm.includes(cd) || cd.includes(norm))) return c;
    }
  }

  // Pass 2: significant-word overlap (>= 50%).
  let best = null;
  let bestScore = 0;
  for (const c of conditions) {
    const display = c.display || '';
    const score = Math.max(
      wordOverlap(header, display),
      ...(c.coding || []).map(code => wordOverlap(header, code.display || ''))
    );
    if (score > bestScore) {
      bestScore = score;
      best = c;
    }
  }
  return bestScore >= 0.5 ? best : null;
}

function formatIcdCode(raw) {
  const code = raw.replace(/\./g, '').trim().toUpperCase();
  return code.length > 3 ? code.slice(0, 3) + '.' + code.slice(3) : code;
}


const API_BASE = '/plugin-io/api/hyperscribe/scribe-session';
const DEBOUNCE_MS = 300;

const ICON_X = html`<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round"><line x1="6" y1="6" x2="18" y2="18"/><line x1="6" y1="18" x2="18" y2="6"/></svg>`;
const ICON_CHECK = html`<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><polyline points="4 12 10 18 20 6"/></svg>`;
const ICON_LOCK = html`<svg class="command-row-icon-lock" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="11" width="18" height="11" rx="2" ry="2"/><path d="M7 11V7a5 5 0 0 1 10 0v4"/></svg>`;
const ICON_PENCIL = html`<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 20h9"/><path d="M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4Z"/></svg>`;

// Standalone delete-X action button used by most row render branches. Suppressed
// in readOnly mode and for any command that's already in the chart (e.g. synced
// from the note body — those are view-only in the Scribe). Callers that share a
// recommendation-actions container with sibling controls (Add Now, Accept/Reject
// pairs) inline the rec-remove-x button directly instead of using this helper.
function renderDeleteAction(command, readOnly, onDelete, index) {
  if (readOnly || command.already_documented) return null;
  return html`
    <div class="recommendation-actions">
      <button type="button" class="rec-remove-x" onClick=${() => onDelete(index)} title="Remove">${ICON_X}</button>
    </div>
  `;
}

// Shared inner content for a recommendation card's <div class="recommendation-actions">.
// Used by every recommendation type so the accept/reject/accepted/settled states stay
// identical. Returns null (empty actions) for read-only, not-yet-documented rows.
//   - already in chart  -> quiet "Added" / "Already in chart" settled status (no buttons)
//   - rejected (shown)  -> "Rejected" + Accept (restore)
//   - accepted          -> optional "Add Now" + neutral remove ✕ (✕ rejects = hides, recoverable)
//   - unreviewed        -> Reject + Accept (Accept disabled when acceptDisabled)
// onAddNow is the callable only for orderable types (null otherwise). onAccept/onReject
// are () => void. command is read for _adding / _added_now / already_documented.
// unsent: the card's editor has a change not yet sent; Add Now waits for it (see add-now-hold.js).
function renderRecActions({ command, index, isAccepted, isRejected, incomplete, missingLabel, acceptDisabled, readOnly, onAccept, onReject, onAddNow, unsent = false }) {
  if (command.already_documented) {
    const label = command._added_now ? 'Added' : 'Already in chart';
    return html`<span class="rec-settled"><span class="rec-settled-label">${label}</span><span class="rec-settled-check">${ICON_CHECK}</span></span>`;
  }
  if (readOnly) return null;
  if (isRejected) {
    return html`
      <span class="rec-rejected-badge">Rejected</span>
      <button type="button" class="rec-accept-btn" onClick=${onAccept} title="Restore recommendation">Accept</button>
    `;
  }
  if (isAccepted) {
    const adding = command._adding;
    return html`
      ${incomplete && html`<span class="rec-warning-pill">Missing: ${missingLabel}</span>`}
      ${onAddNow && !adding && !incomplete && html`<button type="button" class="rec-btn-add-now" disabled=${unsent} onClick=${() => !unsent && onAddNow(command, true, index)}>Add Now</button>`}
      ${adding && html`<button type="button" class="rec-btn-add-now" disabled>Adding...</button>`}
      ${!adding && html`<button type="button" class="rec-remove-x" onClick=${onReject} title="Remove">${ICON_X}</button>`}
    `;
  }
  return html`
    ${incomplete && html`<span class="rec-warning-pill">Missing: ${missingLabel}</span>`}
    <button type="button" class="rec-reject-btn" onClick=${onReject}>Reject</button>
    <button type="button" class="rec-accept-btn" disabled=${acceptDisabled} onClick=${() => { if (!acceptDisabled) onAccept(); }}>Accept</button>
  `;
}

// Action column for a CONDITION card (diagnose + assess). Deliberately NOT renderRecActions:
// condition cards have no Accept/Reject at all any more — picking a code from the picker IS the
// accept, and the ✕ here IS the reject. The other recommendation families keep renderRecActions
// unchanged.
//   - already in chart -> quiet "Added" / "Already in chart" settled status, no ✕
//   - dismissed        -> NOTHING; the whole card is the restore target (see rec-dismissed)
//   - read-only        -> over-limit pills only
//   - otherwise        -> a single ✕ that dismisses
// `overLimit` is a list of warning labels; they surface even on read-only/locked rows so an
// over-2048 background/assessment is never silently hidden.
function renderConditionActions({ command, isDismissed, readOnly, onDismiss, overLimit = [] }) {
  const pills = overLimit.map((label, i) => html`<span key=${'ol' + i} class="rec-warning-pill">${label}</span>`);
  if (command.already_documented) {
    const label = command._added_now ? 'Added' : 'Already in chart';
    return html`
      <div class="recommendation-actions">
        ${pills}
        <span class="rec-settled"><span class="rec-settled-label">${label}</span><span class="rec-settled-check">${ICON_CHECK}</span></span>
      </div>
    `;
  }
  // A dismissed card is read-only and carries no controls; pills would be noise on it.
  if (isDismissed) return null;
  if (readOnly) return pills.length ? html`<div class="recommendation-actions">${pills}</div>` : null;
  return html`
    <div class="recommendation-actions">
      ${pills}
      <button type="button" class="rec-remove-x" onClick=${onDismiss} title="Dismiss">${ICON_X}</button>
    </div>
  `;
}

// Keyboard activation for a dismissed condition card. The card IS the restore control, so it
// has to behave like one: Tab-reachable (tabindex="0"), Enter/Space activate. Without this the
// only way back from an accidental dismiss would be mouse-only.
function dismissedKeyDown(onRestore) {
  return (e) => {
    if (e.key === 'Enter' || e.key === ' ' || e.key === 'Spacebar') {
      e.preventDefault();
      onRestore();
    }
  };
}

function AssessNarrative({ command, commandIndex, onEdit, readOnly, onEditingChange }) {
  const data = command.data || {};
  const [editing, setEditing] = useState(false);
  const [narrative, setNarrative] = useState(data.narrative || '');
  const [background, setBackground] = useState(data.background || '');
  // Whether the Background field is shown in edit mode. True when there's
  // preexisting background; the "+ Add background" pill flips it on otherwise.
  const [showBackground, setShowBackground] = useState((data.background || '').length > 0);
  const backgroundRef = useRef(null);
  const narrativeRef = useRef(null);
  // Only auto-focus background when the user explicitly clicks "+ Add background".
  const addedBgRef = useRef(false);

  // Sync local state when ``data`` changes from outside (e.g. carry-forward
  // fetch returning AFTER first render of this row). useState initializes
  // only once at mount, so without this effect a provider opening the edit
  // view before the fetch lands sees an empty textarea. We only sync when
  // not editing, so an in-progress edit isn't clobbered by a late prop change.
  useEffect(() => {
    if (!editing) {
      setNarrative(data.narrative || '');
      setBackground(data.background || '');
      setShowBackground((data.background || '').length > 0);
    }
  }, [data.narrative, data.background, editing]);

  useEffect(() => {
    if (editing && narrativeRef.current) narrativeRef.current.focus({ preventScroll: true });
  }, [editing]);

  useEffect(() => {
    if (showBackground && addedBgRef.current && backgroundRef.current) {
      backgroundRef.current.focus({ preventScroll: true });
      addedBgRef.current = false;
    }
  }, [showBackground]);

  const handleSave = () => {
    onEdit(commandIndex, { ...data, narrative, background }, 'assess');
  };

  const valid = narrative.length <= 2048 && background.length <= 2048;
  const { flush, dirty } = useAutosave([narrative, background], handleSave, { active: editing && !readOnly, valid });
  useEffect(() => {
    onEditingChange?.(commandIndex, dirty);
    return () => onEditingChange?.(commandIndex, false);
  }, [dirty, commandIndex]);
  const editRef = useRef(null);
  // Edits are already saved; closing sends anything pending. Over the limit stays open.
  const close = () => {
    if (!valid) return;
    flush();
    setEditing(false);
  };
  useCloseOnOutside(editRef, editing && !readOnly, close);

  const handleAddBackground = () => {
    addedBgRef.current = true;
    setShowBackground(true);
  };

  if (editing && !readOnly) {
    return html`
      <div class="diagnose-edit-area editing" data-edit-key=${commandIndex} data-command-type=${command.command_type} ref=${editRef}>
        ${showBackground
          ? html`
            <div class="diagnose-field">
              <div class="diagnose-body-label">Background</div>
              <textarea
                ref=${backgroundRef}
                class="command-row-textarea"
                rows=${2}
                maxLength=${2048}
                value=${background}
                onInput=${(e) => setBackground(e.target.value)}
              />
              <div class="diagnose-bg-footer">
                <span class="diagnose-bg-help">Carries forward to future notes</span>
                <span class="char-counter${background.length > 1900 ? background.length > 2048 ? ' over-limit' : ' near-limit' : ''}"><span class="cc-num">${background.length}</span> / 2048</span>
              </div>
            </div>
          `
          : html`
            <div class="refer-disclosures">
              <button type="button" class="refer-add-pill" onClick=${handleAddBackground}>+ Add background</button>
            </div>
          `}
        <div class="diagnose-field">
          <div class="diagnose-body-label">Today's assessment</div>
          <textarea
            ref=${narrativeRef}
            class="command-row-textarea"
            rows=${5}
            maxLength=${2048}
            value=${narrative}
            onInput=${(e) => setNarrative(e.target.value)}
          />
          <div class="char-counter${narrative.length > 1900 ? narrative.length > 2048 ? ' over-limit' : ' near-limit' : ''}"><span class="cc-num">${narrative.length}</span> / 2048</div>
        </div>
        <${SaveStatus} dirty=${dirty} valid=${valid} />
      </div>
    `;
  }

  const narrativeText = data.narrative || '';
  const backgroundText = data.background || '';
  const hasBackground = backgroundText.length > 0;
  const hasNarrative = narrativeText.length > 0;
  // Collapsed view: Background block only when present; no char counters.
  // Over-limit is surfaced as a warning pill in the actions column.
  return html`
    <div
      class="diagnose-row-body${readOnly ? '' : ' editable'}"
      onClick=${() => !readOnly && setEditing(true)}
    >
      ${hasBackground && html`
        <div class="diagnose-body-label">Background</div>
        ${backgroundText.split('\n').map((line, i) => html`<div key=${'b' + i} class="diagnose-body-line">${line}</div>`)}
      `}
      <div class="diagnose-body-label">Today's assessment</div>
      ${hasNarrative
        ? narrativeText.split('\n').map((line, i) => html`<div key=${'n' + i} class="diagnose-body-line">${line}</div>`)
        : html`<div class="diagnose-body-empty">No assessment text</div>`}
    </div>
  `;
}

function AddConditionSearch({ onAdd, patientId }) {
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState('');
  const [results, setResults] = useState([]);
  const [searching, setSearching] = useState(false);
  const [searched, setSearched] = useState(false);
  const [existingConditions, setExistingConditions] = useState([]);
  const [loadingConditions, setLoadingConditions] = useState(false);
  const timer = useRef(null);
  const containerRef = useRef(null);

  useEffect(() => {
    if (!open || !patientId) return;
    setLoadingConditions(true);
    fetch(`${API_BASE}/patient-conditions?patient_id=${encodeURIComponent(patientId)}`)
      .then(res => res.json())
      .then(data => setExistingConditions(assessableConditions(data.conditions)))
      .catch(err => { console.error('Failed to fetch existing conditions:', err); setExistingConditions([]); })
      .finally(() => setLoadingConditions(false));
  }, [open, patientId]);

  const doSearch = useCallback(async (q) => {
    if (!q || q.length < 2) { setResults([]); setSearched(false); return; }
    setSearching(true);
    try {
      const res = await fetch(`${API_BASE}/search-diagnoses?query=${encodeURIComponent(q)}`);
      const json = await res.json();
      setResults(json.results || []);
    } catch (err) {
      console.error('Add condition search failed:', err);
      setResults([]);
    } finally {
      setSearching(false);
      setSearched(true);
    }
  }, []);

  const handleInput = (e) => {
    const val = e.target.value;
    setQuery(val);
    if (timer.current) clearTimeout(timer.current);
    timer.current = setTimeout(() => doSearch(val), DEBOUNCE_MS);
  };

  const handleSelect = (r) => {
    onAdd(r.code, r.display, null);
    setQuery('');
    setResults([]);
    setSearched(false);
    setOpen(false);
  };

  const handleSelectExisting = (c) => {
    onAdd(c.code, c.display, c.condition_id);
    setQuery('');
    setResults([]);
    setSearched(false);
    setOpen(false);
  };

  const close = () => { setOpen(false); setQuery(''); setResults([]); setSearched(false); };

  // Filter existing conditions by query text.
  const q = query.trim().toLowerCase();
  const filteredExisting = q
    ? existingConditions.filter(c =>
        (c.display || '').toLowerCase().includes(q) ||
        (c.code || '').toLowerCase().includes(q) ||
        (c.formatted_code || '').toLowerCase().includes(q))
    : existingConditions;

  const showDropdown = open && (
    (!loadingConditions && filteredExisting.length > 0) ||
    results.length > 0 ||
    searching ||
    (!searching && searched && results.length === 0 && query.length >= 2)
  );

  if (!open) {
    return html`<button type="button" class="ad-hoc-btn" onClick=${() => setOpen(true)}>+ Add Condition</button>`;
  }

  return html`
    <div class="add-condition-picker" ref=${containerRef}>
      <div class="add-condition-input-row">
        <input
          type="text"
          class="add-condition-input"
          value=${query}
          onInput=${handleInput}
          placeholder="Search existing or new diagnosis..."
          autoFocus
        />
        <button type="button" class="add-condition-close" onClick=${close}>×</button>
      </div>
      ${showDropdown && html`
        <div class="add-condition-dropdown">
          ${loadingConditions && html`<div class="add-condition-loading">Loading...</div>`}
          ${!loadingConditions && filteredExisting.length > 0 && html`
            <div class="add-condition-section-label">Patient conditions</div>
            ${filteredExisting.map(c => html`
              <div
                key=${'ex-' + c.condition_id}
                class="add-condition-option existing"
                onMouseDown=${(e) => { e.preventDefault(); handleSelectExisting(c); }}
              >
                <span class="add-condition-option-name">${c.display}</span>
                ${c.formatted_code && html`<span class="add-condition-option-code">${c.formatted_code}</span>`}
              </div>
            `)}
          `}
          ${results.length > 0 && html`
            <div class="add-condition-section-label">New diagnosis</div>
            ${results.map(r => html`
              <div
                key=${'sr-' + r.code}
                class="add-condition-option"
                onMouseDown=${(e) => { e.preventDefault(); handleSelect(r); }}
              >
                <span class="add-condition-option-name">${r.display}</span>
                ${r.formatted_code && html`<span class="add-condition-option-code">${r.formatted_code}</span>`}
              </div>
            `)}
          `}
          ${searching && html`<div class="add-condition-loading">Searching...</div>`}
          ${!searching && searched && results.length === 0 && query.length >= 2 && html`
            <div class="add-condition-empty">No new diagnoses found</div>
          `}
        </div>
      `}
    </div>
  `;
}

export function SoapGroup({ title, groupColor, sections, commandBySectionKey, onEditCommand, onDeleteCommand, adHocCommands, assignees, onAddTask, onAddOrder, onAddFavoriteOrders, onAddPlan, onMoveToPlan, onAddAppointment, onAddVitals, onAddPhysicalExam, onAddMentalStatusExam, onAddMedication, onAddAllergy, onAddStopMedication, onAddRemoveAllergy, onAddResolveCondition, onAddHistory, onAddQuestionnaire, onAddCharge, readOnly, canEdit = true, isAmending = false, sectionConditions, patientId, noteId, staffId, staffName, recommendations, onEditRecommendation, onDeleteRecommendation, onAcceptRecommendation, onRejectRecommendation, onAddCondition, unmatchedConditions, diagnosisSuggestions, noteDiagnoses = [], onAddNow, hideRejected, alertFacilityCommands, onEditingChange, questionnaireScores, chargeMatrixDiagnoses = [], chargeMatrixCharges = [], searchCharges = () => {}, suggestedCharges = [], onToggleChargePointer = () => {}, onReorderDiagnoses = () => {}, onAddChargeModifier = () => {}, onRemoveChargeModifier = () => {}, onSetChargeComment = () => {}, onClearChargeComment = () => {}, onRemoveChargeByUuid = () => {}, examTemplates, onCarryForwardExam, onMergeExamTemplate, examMergeKinds, examMergeTemplate, isPsychiatry = false, dictation, transcriptFinalized = false, questionnaireFillEnabled = true }) {
  const isCharges = title === 'CHARGES';
  const coveredKeys = getCoveredKeys(commandBySectionKey);

  // Row-level lock for expansion/editing. `readOnly` alone keeps layout parity
  // (non-authors still SEE every card), but a non-author viewer (`!canEdit`)
  // must not be able to expand a card into its edit form — so fold the viewer
  // capability into the value fed to `rowLocked`. Visibility (the recommendation
  // filter below) intentionally stays on the raw `readOnly`.
  const viewerReadOnly = readOnly || !canEdit;

  // Open editors with a change not yet sent (see add-now-hold.js). Add Now waits on these.
  const [unsentEdits, setUnsentEdits] = useState(() => new Set());
  const reportEditing = (list) => (key, isUnsent) => {
    onEditingChange?.(key, isUnsent);
    setUnsentEdits(prev => markUnsent(prev, editorKey(list, key), isUnsent));
  };
  const reportCommandEditing = useCallback(reportEditing('command'), [onEditingChange]);
  const reportRecEditing = useCallback(reportEditing('recommendation'), [onEditingChange]);
  const commandAddNowHeld = (entry) => addNowHeld(entry.command, unsentEdits, editorKey('command', entry.index));

  // In approved (readOnly) mode, only show items that actually made it into the note.
  // When hideRejected is on, also filter out rejected recommendations before approval.
  const shouldHideRejected = hideRejected || readOnly;
  const visibleRecs = (recommendations || [])
    .map((c, origIndex) => ({ ...c, _origIndex: origIndex }))
    .filter(c => readOnly ? wasInserted(c, true) : shouldHideRejected ? !c.rejected : true);
  const visibleAdHoc = readOnly
    ? (adHocCommands || []).filter(e => wasInserted(e.command))
    : (adHocCommands || []);

  return html`
    <div class="summary-section" data-soap-group>
      <div class="section-header">
        <span class="section-title" data-section-title>${title}</span>
      </div>
      <div class="section-body">
        ${(() => {
          const review = REVIEW_COMMANDS[title];
          if (!review || review.position !== 'before') return null;
          const cmds = commandBySectionKey && commandBySectionKey[review.sectionKey];
          if (!cmds || cmds.length === 0) return null;
          const entry = cmds[0];
          // Filter out sections that are rendered as structured cards.
          const STRUCTURED_KEYS = new Set();
          const filteredSections = (entry.command.data.sections || []).filter(s => !STRUCTURED_KEYS.has(s.key));
          if (filteredSections.length === 0) return null;
          const filteredCommand = { ...entry.command, data: { ...entry.command.data, sections: filteredSections } };
          const rowReadOnly = rowLocked(entry.command, viewerReadOnly, isAmending);
          return html`
            <div class=${`content-block rec-narrative${rowReadOnly && entry.command.already_documented ? ' command-locked' : ''}`}>
              ${rowReadOnly && entry.command.already_documented && ICON_LOCK}
              <${HistoryReviewRow}
                command=${filteredCommand}
                commandIndex=${entry.index}
                onEdit=${onEditCommand}
                readOnly=${rowReadOnly}
                onEditingChange=${onEditingChange}
              />
            </div>
          `;
        })()}
        ${sections.map(s => {
          const key = s.key.toLowerCase();
          const hasRecsForKey = visibleRecs.length > 0 &&
            ((key === 'current_medications' && visibleRecs.some(r => r.command_type === 'medication_statement')) ||
             (key === 'allergies' && visibleRecs.some(r => r.command_type === 'allergy')) ||
             (key === 'prescription' && visibleRecs.some(r => r.command_type === 'prescribe')));
          const DEDICATED_SECTION_KEYS = new Set(['current_medications', 'allergies']);
          const HISTORY_SECTION_KEYS = new Set(['past_medical_history', 'past_surgical_history', 'family_history']);
          if (coveredKeys.has(key) && !hasRecsForKey && !DEDICATED_SECTION_KEYS.has(key) && !HISTORY_SECTION_KEYS.has(key)) return null;
          const cmds = commandBySectionKey && commandBySectionKey[key];

          if (key === 'appointments') {
            // Appointments component: always present (ENSURE_KEYS). Renders EVERY plan
            // command here — including cards moved via "Move to plan" — as an editable
            // narrative with Remove. When empty and editable, a "Tap to enter text"
            // placeholder promotes into a real command via onAddAppointment (mirrors the
            // Physical Exam always-on editor). Uncoded diagnoses never live here, so no
            // ICD gate applies.
            const apptCmds = (cmds || []).filter(e => e.command.command_type === 'plan');
            const apptPlaceholder = { command_type: 'plan', section_key: 'appointments', display: '', selected: true, already_documented: false, data: { narrative: '' } };
            if (readOnly && apptCmds.length === 0) return null;
            const apptRows = apptCmds.length === 0 && !readOnly && onAddAppointment
              ? [{ command: apptPlaceholder, index: 'appointments_placeholder', placeholder: true }]
              : apptCmds;
            return html`
              <div class="subsection" key=${s.key}>
                <div class="subsection-title" data-section-title>Wrap Up</div>
                ${apptRows.map((entry, i) => {
                  const apptRowReadOnly = !entry.placeholder && rowLocked(entry.command, readOnly, isAmending);
                  const showRemove = !entry.placeholder && !readOnly && !entry.command.already_documented && !entry.command._adding;
                  // recommendation-block flex → content left, remove-X pinned upper-right,
                  // matching every other card.
                  return html`
                    <div class=${`content-block recommendation-block rec-narrative${apptRowReadOnly && entry.command.already_documented ? ' command-locked' : ''}`} key=${`appt-${i}`}>
                      ${apptRowReadOnly && entry.command.already_documented && ICON_LOCK}
                      <div class="recommendation-content">
                        <${CommandRow}
                          command=${entry.command}
                          commandIndex=${entry.index}
                          onEdit=${entry.placeholder ? (_, data) => onAddAppointment(data) : onEditCommand}
                          readOnly=${apptRowReadOnly}
                          onEditingChange=${onEditingChange}
                        />
                      </div>
                      ${showRemove && html`<div class="recommendation-actions"><button type="button" class="rec-remove-x" onClick=${() => onDeleteCommand(entry.index)} title="Remove">${ICON_X}</button></div>`}
                    </div>
                  `;
                })}
              </div>
            `;
          }

          if (cmds && NARRATIVE_SECTIONS.has(key)) {
            const isPlan = PLAN_SECTIONS.has(key);
            // If the A&P has been split into per-condition commands, render each diagnose as DiagnoseRow and assess as CommandRow.
            const hasConditionCommands = isPlan && cmds.some(e => e.command.command_type === 'diagnose' || e.command.command_type === 'assess');
            if (hasConditionCommands) {
              return html`
                ${/* Distinct key per structural variant: the empty A&P (fallback branch
                     below) and the narrative-only branch render the SAME section under
                     key=s.key. Sharing the key made Preact reconcile these very different
                     subtrees IN PLACE on the empty→first-condition transition, leaving
                     stale card handlers (card looked present but was uneditable) and the
                     "+ Add Condition" button matched against a card vnode (button vanished).
                     A variant-specific key forces a clean remount instead. */ ''}
                <div class="subsection" key=${s.key + '-conditions'}>
                  <div class="subsection-title" data-section-title>${key === 'assessment_and_plan' ? 'Conditions' : s.title}</div>
                  ${cmds.filter(e => e.command.command_type === 'assess' && (!shouldHideRejected || !(e.command.data && e.command.data.rejected))).map(entry => {
                    const aData = entry.command.data || {};
                    const aCode = aData.icd10_code ? aData.icd10_code.replace(/\./g, '').trim().toUpperCase() : '';
                    const aFormatted = aCode.length > 3 ? aCode.slice(0, 3) + '.' + aCode.slice(3) : aCode;
                    // Dismissal now matches the diagnose card: the ✕ marks `data.rejected` (hidden
                    // by the top-bar toggle, restorable by clicking the card) instead of deleting
                    // the row outright. The two condition-card types show an identical ✕ in an
                    // identical place, so they must not differ in permanence — an assess card
                    // carries AI-written assessment text that a mis-click should not destroy.
                    const aDismissed = !!aData.rejected;
                    const assessRowReadOnly = rowLocked(entry.command, viewerReadOnly, isAmending) || aDismissed;
                    const dismissAssess = () => onEditCommand(entry.index, { ...aData, rejected: true }, 'assess');
                    const restoreAssess = () => onEditCommand(entry.index, { ...aData, rejected: false }, 'assess');
                    const aRestorable = aDismissed && !readOnly;
                    return html`
                      <div
                        class=${`content-block recommendation-block rec-assess${aDismissed ? ' rec-dismissed' : ''}${assessRowReadOnly && entry.command.already_documented ? ' command-locked' : ''}`}
                        key=${entry.index}
                        role=${aRestorable ? 'button' : null}
                        tabIndex=${aRestorable ? 0 : null}
                        title=${aRestorable ? 'Restore this condition' : null}
                        onClick=${aRestorable ? restoreAssess : null}
                        onKeyDown=${aRestorable ? dismissedKeyDown(restoreAssess) : null}
                      >
                        ${assessRowReadOnly && entry.command.already_documented && ICON_LOCK}
                        <div class="recommendation-content">
                          <div class="diagnose-row">
                            <div class="diagnose-row-header">
                              <span class="diagnose-row-title">${entry.command.display}</span>
                              ${aFormatted ? html`<span class="diagnose-icd-code">${aFormatted}</span>` : ''}
                              ${aDismissed && html`<span class="rec-dismissed-badge">Dismissed${!readOnly ? ' · click to restore' : ''}</span>`}
                              ${/* Change on an assess (existing-condition) card: re-pick the ICD-10
                                  code. A different code means a different condition, so convert to a
                                  fresh uncoded diagnose (drops condition_id → no false assess against
                                  the chart problem) and open the picker. handleEdit's diagnose branch
                                  replaces data wholesale, so omitting condition_id here removes it. */ ''}
                              ${!assessRowReadOnly && html`
                                <button
                                  type="button"
                                  class="diagnose-change-btn"
                                  title="Change diagnosis"
                                  onClick=${() => onEditCommand(entry.index, { icd10_code: null, icd10_display: '', condition_header: entry.command.display || '', today_assessment: aData.narrative || '', background: aData.background || null }, 'diagnose')}
                                >${ICON_PENCIL} Change</button>
                              `}
                            </div>
                            <${AssessNarrative}
                              command=${entry.command}
                              commandIndex=${entry.index}
                              onEdit=${onEditCommand}
                              readOnly=${assessRowReadOnly}
                              onEditingChange=${onEditingChange}
                            />
                          </div>
                        </div>
                        ${(() => {
                          const overLimit = [];
                          if ((aData.background || '').length > 2048) overLimit.push('Background too long');
                          if ((aData.narrative || '').length > 2048) overLimit.push('Assessment too long');
                          return renderConditionActions({
                            command: entry.command,
                            isDismissed: aDismissed,
                            readOnly: readOnly || entry.command._adding,
                            onDismiss: dismissAssess,
                            overLimit,
                          });
                        })()}
                      </div>
                    `;
                  })}
                  ${cmds.filter(e => e.command.command_type === 'diagnose' && (!readOnly || wasInserted(e.command)) && (!shouldHideRejected || !(e.command.data && e.command.data.rejected))).map(entry => {
                    // KOALA-5687: default `data` to {} — an unguarded read here
                    // throws and blanks the whole tab if a dataless card ever
                    // lands in this group (see wasInserted note).
                    const dxData = entry.command.data || {};
                    const hasCode = !!dxData.icd10_code;
                    // `accepted` is now purely derived from "has a code" (summary.js handleEdit),
                    // so a coded card IS an accepted card. There is no separate accept step and
                    // no Accept button — picking a code from the picker is the accept.
                    const isDismissed = !!dxData.rejected;
                    const header = dxData.condition_header || '';
                    // Ranked, grounded code options for an uncoded card. The belt
                    // stamps them directly on the command (data.candidate_suggestions),
                    // keyed by the stable block_id; fall back to the block_id-keyed
                    // diagnosisSuggestions map. (Header-string keying was fragile and
                    // is gone.)
                    const blockId = dxData.block_id || '';
                    // Uncoded card: ranked grounded options to pick from. The belt stamps
                    // them on the command (data.candidate_suggestions), keyed by block_id;
                    // fall back to the block_id-keyed diagnosisSuggestions map.
                    const suggestions = (!hasCode && !isDismissed
                      && (dxData.candidate_suggestions
                        || (diagnosisSuggestions && blockId && diagnosisSuggestions[blockId]))) || null;

                    const dismissDiagnose = () => onEditCommand(entry.index, { ...dxData, rejected: true }, 'diagnose');
                    const restoreDiagnose = () => onEditCommand(entry.index, { ...dxData, rejected: false }, 'diagnose');
                    // A dismissed card becomes the restore control itself, so it needs to be a
                    // real button: Tab-reachable and Enter/Space activated. It carries no other
                    // control at all.
                    const dxRestorable = isDismissed && !readOnly;

                    const diagnoseRowReadOnly = rowLocked(entry.command, viewerReadOnly, isAmending);
                    return html`
                      <div
                        class=${`content-block recommendation-block rec-diagnose${isDismissed ? ' rec-dismissed' : ''}${!hasCode && !isDismissed && !readOnly && !entry.command.already_documented ? ' rec-needs-review' : ''}${(readOnly || isAmending) && diagnoseRowReadOnly && entry.command.already_documented ? ' command-locked' : ''}`}
                        key=${entry.index}
                        role=${dxRestorable ? 'button' : null}
                        tabIndex=${dxRestorable ? 0 : null}
                        title=${dxRestorable ? 'Restore this condition' : null}
                        onClick=${dxRestorable ? restoreDiagnose : null}
                        onKeyDown=${dxRestorable ? dismissedKeyDown(restoreDiagnose) : null}
                      >
                        ${(readOnly || isAmending) && diagnoseRowReadOnly && entry.command.already_documented && ICON_LOCK}
                        <div class="recommendation-content">
                          <${DiagnoseRow}
                            command=${entry.command}
                            commandIndex=${entry.index}
                            onEdit=${onEditCommand}
                            onMoveToPlan=${diagnoseRowReadOnly || isDismissed ? null : onMoveToPlan}
                            readOnly=${diagnoseRowReadOnly || isDismissed}
                            dismissed=${isDismissed}
                            dismissedRestorable=${dxRestorable}
                            suggestions=${suggestions}
                            onEditingChange=${onEditingChange}
                          />
                        </div>
                        ${/* No Accept/Reject: picking a code from the picker is the accept, and the
                            single ✕ here is the reject. Over-limit pills are layered in so an
                            over-2048 background/assessment is never silently hidden, on editable
                            and read-only rows alike. A dismissed card gets no action column —
                            the card itself restores. */ ''}
                        ${(() => {
                          const overLimit = [];
                          if ((dxData.background || '').length > 2048) overLimit.push('Background too long');
                          if ((dxData.today_assessment || '').length > 2048) overLimit.push('Assessment too long');
                          return renderConditionActions({
                            command: entry.command,
                            isDismissed,
                            readOnly,
                            onDismiss: dismissDiagnose,
                            overLimit,
                          });
                        })()}
                      </div>
                    `;
                  })}
                  ${/* Plan narratives living in the A&P split view — including diagnosis
                      cards the provider reclassified via "Move to plan". Rendered as a
                      plain narrative (no ICD-10 code), with a Remove action. */ ''}
                  ${cmds.filter(e => e.command.command_type === 'plan' && (!readOnly || wasInserted(e.command))).map(entry => {
                    const planRowReadOnly = rowLocked(entry.command, readOnly, isAmending);
                    return html`
                      <div class=${`content-block rec-narrative${planRowReadOnly && entry.command.already_documented ? ' command-locked' : ''}`} key=${entry.index}>
                        ${planRowReadOnly && entry.command.already_documented && ICON_LOCK}
                        <${CommandRow}
                          command=${entry.command}
                          commandIndex=${entry.index}
                          onEdit=${onEditCommand}
                          readOnly=${planRowReadOnly}
                          onEditingChange=${onEditingChange}
                        />
                        ${!readOnly && !entry.command.already_documented && !entry.command._adding && html`<div class="recommendation-actions"><button type="button" class="rec-remove-x" onClick=${() => onDeleteCommand(entry.index)} title="Remove">${ICON_X}</button></div>`}
                      </div>
                    `;
                  })}
                  ${/* The "Other detected conditions" section was removed: the
                      grounded ranker now relocates block-relevant conditions onto
                      their own cards, so what remained here was incidental detection
                      that invited accidental one-click coding. The backend
                      ``unmatched_conditions`` data is still emitted (referral
                      indication linking + analysis), just not surfaced as a section. */ ''}
                  ${(visibleAdHoc.filter(e => e.command.command_type === 'resolve_condition')).map(re => {
                    const reRowReadOnly = rowLocked(re.command, viewerReadOnly, isAmending);
                    return html`
                    <div class=${`content-block recommendation-block rec-removal${reRowReadOnly && re.command.already_documented ? ' command-locked' : ''}`} key=${re.index}>
                      ${reRowReadOnly && re.command.already_documented && ICON_LOCK}
                      <div class="recommendation-content">
                        <${RemovalRow}
                          command=${re.command}
                          commandIndex=${re.index}
                          onEdit=${onEditCommand}
                          onDelete=${onDeleteCommand}
                          readOnly=${reRowReadOnly}
                          patientId=${patientId}
                          alertFacilityCommands=${alertFacilityCommands}
                        />
                      </div>
                      ${!readOnly && !re.command.already_documented && !re.command._adding && html`<div class="recommendation-actions"><button type="button" class="rec-remove-x" onClick=${() => onDeleteCommand(re.index)} title="Remove">${ICON_X}</button></div>`}
                    </div>
                  `;})}
                  ${(onAddCondition || onAddResolveCondition) && !readOnly && html`
                    <div class="ad-hoc-buttons">
                      ${onAddCondition && html`<${AddConditionSearch} onAdd=${onAddCondition} patientId=${patientId} />`}
                      ${onAddResolveCondition && html`<button type="button" class="ad-hoc-btn removal-btn" onClick=${onAddResolveCondition}>- Resolve Condition</button>`}
                    </div>
                  `}
                </div>
              `;
            }
            const entry = cmds[0];
            if (readOnly && !entry.command.display) return null;
            const showConditionBtns = isPlan && (onAddCondition || onAddResolveCondition) && !readOnly;
            const planResolves = isPlan ? visibleAdHoc.filter(e => e.command.command_type === 'resolve_condition') : [];
            const narrativeRowReadOnly = rowLocked(entry.command, viewerReadOnly, isAmending);
            return html`
              <div class="subsection" key=${isPlan ? s.key + '-narrative' : s.key}>
                <div class="subsection-title" data-section-title>${key === 'assessment_and_plan' ? 'Conditions' : s.title}</div>
                <div class=${`content-block rec-narrative${narrativeRowReadOnly && entry.command.already_documented ? ' command-locked' : ''}`}>
                  ${narrativeRowReadOnly && entry.command.already_documented && ICON_LOCK}
                  <${CommandRow}
                    command=${entry.command}
                    commandIndex=${entry.index}
                    onEdit=${onEditCommand}
                    readOnly=${narrativeRowReadOnly}
                    onEditingChange=${onEditingChange}
                    dictation=${dictation}
                  />
                </div>
                ${planResolves.map(re => {
                  const reRowReadOnly = rowLocked(re.command, viewerReadOnly, isAmending);
                  return html`
                  <div class=${`content-block recommendation-block rec-removal${reRowReadOnly && re.command.already_documented ? ' command-locked' : ''}`} key=${re.index}>
                    ${reRowReadOnly && re.command.already_documented && ICON_LOCK}
                    <div class="recommendation-content">
                      <${RemovalRow}
                        command=${re.command}
                        commandIndex=${re.index}
                        onEdit=${onEditCommand}
                        onDelete=${onDeleteCommand}
                        readOnly=${reRowReadOnly}
                        patientId=${patientId}
                      />
                    </div>
                    ${!readOnly && !re.command.already_documented && !re.command._adding && html`<div class="recommendation-actions"><button type="button" class="rec-remove-x" onClick=${() => onDeleteCommand(re.index)} title="Remove">${ICON_X}</button></div>`}
                  </div>
                `;})}
                ${showConditionBtns && html`
                  <div class="ad-hoc-buttons">
                    ${onAddCondition && html`<${AddConditionSearch} onAdd=${onAddCondition} patientId=${patientId} />`}
                    ${onAddResolveCondition && html`<button type="button" class="ad-hoc-btn removal-btn" onClick=${onAddResolveCondition}>- Resolve Condition</button>`}
                  </div>
                `}
              </div>
            `;
          }

          if (key === 'vitals') {
            const adHocVitals = visibleAdHoc.filter(e => e.command.command_type === 'vitals');
            const allVitals = [...(cmds || []), ...adHocVitals];
            const hasAny = allVitals.some(e => Object.values(e.command.data || {}).some(v => v != null));
            if (readOnly && !hasAny) return null;
            if (allVitals.length === 0 && !onAddVitals) return null;
            return html`
              <div class="subsection" key=${s.key}>
                <div class="subsection-title" data-section-title>${s.title}</div>
                ${allVitals.map((entry, idx) => {
                  const vitalsRowReadOnly = rowLocked(entry.command, viewerReadOnly, isAmending);
                  return html`
                  <div class=${`content-block rec-vitals${vitalsRowReadOnly && entry.command.already_documented ? ' command-locked' : ''}`} key=${entry.index}>
                    ${vitalsRowReadOnly && entry.command.already_documented && ICON_LOCK}
                    <${VitalsRow}
                      command=${entry.command}
                      commandIndex=${entry.index}
                      onEdit=${onEditCommand}
                      readOnly=${vitalsRowReadOnly}
                      onEditingChange=${onEditingChange}
                      questionnaireScores=${idx === 0 ? questionnaireScores : []}
                    />
                  </div>
                `;})}
                ${onAddVitals && !readOnly && html`
                  <div class="ad-hoc-buttons">
                    <button type="button" class="ad-hoc-btn" onClick=${onAddVitals}>+ Vitals</button>
                  </div>
                `}
              </div>
            `;
          }

          // Mental Status Exam: psychiatry-only, mirrors the Physical Exam card and
          // renders directly above it (section order in SKELETON/ENSURE places
          // mental_status_exam before physical_exam). Gated on isPsychiatry so a
          // stray command on a non-psych visit never surfaces the card.
          if (key === 'mental_status_exam') {
            // Psychiatry-only: the section is never surfaced on non-psych
            // visits. On a psychiatry visit it is always surfaced, even when
            // Nabla omitted the mental_health_exam section — mirroring the
            // Physical Exam card. When no MSE command exists, render the empty
            // "Click to add" editor against a synthetic placeholder; the first
            // Save routes through onAddMentalStatusExam, which promotes the
            // draft into a real, index-addressable command. The empty
            // placeholder never reaches the chart — the `insertable` filter
            // drops MSE commands with no sections.
            if (!isPsychiatry) return null;
            if (cmds) {
              const entry = cmds[0];
              const mseRowReadOnly = rowLocked(entry.command, viewerReadOnly, isAmending);
              return html`
                <div class="subsection" key=${s.key}>
                  <div class="subsection-title" data-section-title>${s.title}</div>
                  <div class=${`content-block rec-narrative${mseRowReadOnly && entry.command.already_documented ? ' command-locked' : ''}`}>
                    ${mseRowReadOnly && entry.command.already_documented && ICON_LOCK}
                    <${ExamSectionsRow}
                      command=${entry.command}
                      commandIndex=${entry.index}
                      onEdit=${onEditCommand}
                      readOnly=${mseRowReadOnly}
                      onEditingChange=${onEditingChange}
                      sectionKind="mental_status_exam"
                      templates=${examTemplates}
                      onCarryForward=${onCarryForwardExam}
                      onMergeTemplate=${onMergeExamTemplate}
                      mergeKinds=${examMergeKinds}
                      mergeTemplate=${examMergeTemplate}
                    />
                  </div>
                </div>
              `;
            }
            // No MSE command yet. Only offer the empty editor when editable.
            if (readOnly || !onAddMentalStatusExam) return null;
            const msePlaceholder = { command_type: 'mental_status_exam', section_key: 'mental_status_exam', display: '', selected: true, already_documented: false, data: { sections: [] } };
            return html`
              <div class="subsection" key=${s.key}>
                <div class="subsection-title" data-section-title>${s.title}</div>
                <div class="content-block rec-narrative">
                  <${ExamSectionsRow}
                    command=${msePlaceholder}
                    commandIndex="mental_status_exam_placeholder"
                    onEdit=${(_, data) => onAddMentalStatusExam(data)}
                    readOnly=${false}
                    onEditingChange=${onEditingChange}
                    sectionKind="mental_status_exam"
                    templates=${examTemplates}
                    onCarryForward=${onCarryForwardExam}
                    onMergeTemplate=${onMergeExamTemplate}
                    mergeKinds=${examMergeKinds}
                    mergeTemplate=${examMergeTemplate}
                  />
                </div>
              </div>
            `;
          }

          if (key === 'physical_exam') {
            // Physical Exam is a standard section on EVERY visit type (psychiatry
            // included): ENSURE_KEYS forces it in even when Nabla omits it. Render
            // the documented card when a command exists, otherwise the empty
            // "Click to add" editor whose first Save routes through
            // onAddPhysicalExam to create the command. No visit-type branching.
            if (cmds) {
              const entry = cmds[0];
              const peRowReadOnly = rowLocked(entry.command, viewerReadOnly, isAmending);
              return html`
                <div class="subsection" key=${s.key}>
                  <div class="subsection-title" data-section-title>${s.title}</div>
                  <div class=${`content-block rec-narrative${peRowReadOnly && entry.command.already_documented ? ' command-locked' : ''}`}>
                    ${peRowReadOnly && entry.command.already_documented && ICON_LOCK}
                    <${ExamSectionsRow}
                      command=${entry.command}
                      commandIndex=${entry.index}
                      onEdit=${onEditCommand}
                      readOnly=${peRowReadOnly}
                      onEditingChange=${onEditingChange}
                      sectionKind="physical_exam"
                      templates=${examTemplates}
                      onCarryForward=${onCarryForwardExam}
                      onMergeTemplate=${onMergeExamTemplate}
                      mergeKinds=${examMergeKinds}
                      mergeTemplate=${examMergeTemplate}
                    />
                  </div>
                </div>
              `;
            }
            // No PE command yet: render the always-on empty "Click to add" editor
            // against a synthetic placeholder; the provider's first Save routes
            // through onAddPhysicalExam, which promotes the draft into a real,
            // index-addressable command. The empty placeholder never reaches the
            // chart — the `insertable` filter drops PE commands with no sections.
            if (readOnly || !onAddPhysicalExam) return null;
            const pePlaceholder = { command_type: 'physical_exam', section_key: 'physical_exam', display: '', selected: true, already_documented: false, data: { sections: [] } };
            return html`
              <div class="subsection" key=${s.key}>
                <div class="subsection-title" data-section-title>${s.title}</div>
                <div class="content-block rec-narrative">
                  <${ExamSectionsRow}
                    command=${pePlaceholder}
                    commandIndex="physical_exam_placeholder"
                    onEdit=${(_, data) => onAddPhysicalExam(data)}
                    readOnly=${false}
                    onEditingChange=${onEditingChange}
                    sectionKind="physical_exam"
                    templates=${examTemplates}
                    onCarryForward=${onCarryForwardExam}
                    onMergeTemplate=${onMergeExamTemplate}
                    mergeKinds=${examMergeKinds}
                    mergeTemplate=${examMergeTemplate}
                  />
                </div>
              </div>
            `;
          }

          if (key === 'current_medications') {
            const medRecs = visibleRecs
              .map(cmd => ({ command: cmd, index: cmd._origIndex }))
              .filter(e => e.command.command_type === 'medication_statement');
            const adHocMeds = visibleAdHoc.filter(e => e.command.command_type === 'medication_statement');
            const adHocStopMeds = visibleAdHoc.filter(e => e.command.command_type === 'stop_medication');
            if (cmds || medRecs.length > 0 || adHocMeds.length > 0 || adHocStopMeds.length > 0 || onAddMedication) {
              return html`
                <div class="subsection" key=${s.key}>
                  <div class="subsection-title" data-section-title>Med List Updates</div>
                  ${(cmds || []).map(entry => {
                    const medRowReadOnly = rowLocked(entry.command, viewerReadOnly, isAmending);
                    return html`
                    <div data-add-now-card class=${`content-block recommendation-block rec-medication${medRowReadOnly && entry.command.already_documented ? ' command-locked' : ''}`} key=${entry.index}>
                      ${medRowReadOnly && entry.command.already_documented && ICON_LOCK}
                      <div class="recommendation-content">
                        <${MedicationRow}
                          command=${entry.command}
                          commandIndex=${entry.index}
                          onEdit=${onEditCommand}
                          onDelete=${onDeleteCommand}
                          alertFacilityCommands=${alertFacilityCommands}
                          readOnly=${medRowReadOnly}
                          onEditingChange=${reportCommandEditing}
                        />
                      </div>
                      ${!readOnly && html`
                        <div class="recommendation-actions">
                          ${entry.command.already_documented
                            ? html`<span class="rec-documented-badge">${entry.command._added_now ? 'Added' : 'Already in chart'}</span>`
                            : onAddNow && entry.command.display && html`<button type="button" class="rec-btn-add-now" disabled=${commandAddNowHeld(entry)} onClick=${() => !commandAddNowHeld(entry) && onAddNow(entry.command, false, entry.index)}>${entry.command._adding ? 'Adding...' : 'Add Now'}</button>`
                          }
                          ${!entry.command.already_documented && !entry.command._adding && html`<button type="button" class="rec-remove-x" onClick=${() => onDeleteCommand(entry.index)} title="Remove">${ICON_X}</button>`}
                        </div>
                      `}
                    </div>
                  `;})}
                  ${adHocMeds.map(entry => {
                    const adHocMedRowReadOnly = rowLocked(entry.command, viewerReadOnly, isAmending);
                    return html`
                    <div data-add-now-card class=${`content-block recommendation-block rec-medication${adHocMedRowReadOnly && entry.command.already_documented ? ' command-locked' : ''}`} key=${entry.index}>
                      ${adHocMedRowReadOnly && entry.command.already_documented && ICON_LOCK}
                      <div class="recommendation-content">
                        <${MedicationRow}
                          command=${entry.command}
                          commandIndex=${entry.index}
                          onEdit=${onEditCommand}
                          onDelete=${onDeleteCommand}
                          alertFacilityCommands=${alertFacilityCommands}
                          readOnly=${adHocMedRowReadOnly}
                          onEditingChange=${reportCommandEditing}
                        />
                      </div>
                      ${!readOnly && html`
                        <div class="recommendation-actions">
                          ${entry.command.already_documented
                            ? html`<span class="rec-documented-badge">${entry.command._added_now ? 'Added' : 'Already in chart'}</span>`
                            : onAddNow && entry.command.display && html`<button type="button" class="rec-btn-add-now" disabled=${commandAddNowHeld(entry)} onClick=${() => !commandAddNowHeld(entry) && onAddNow(entry.command, false, entry.index)}>${entry.command._adding ? 'Adding...' : 'Add Now'}</button>`
                          }
                          ${!entry.command.already_documented && !entry.command._adding && html`<button type="button" class="rec-remove-x" onClick=${() => onDeleteCommand(entry.index)} title="Remove">${ICON_X}</button>`}
                        </div>
                      `}
                    </div>
                  `;})}
                  ${medRecs.map(entry => {
                    const isAccepted = entry.command.accepted && !entry.command.rejected;
                    const isRejected = entry.command.rejected;
                    const isUnreviewed = !isAccepted && !isRejected;
                    const medRecRowReadOnly = rowLocked(entry.command, viewerReadOnly, isAmending);
                    return html`
                    <div data-add-now-card class=${`content-block recommendation-block rec-medication${isRejected ? ' rec-rejected' : ''}${isUnreviewed && !readOnly && !entry.command.already_documented ? ' rec-needs-review' : ''}${(readOnly || isAmending) && medRecRowReadOnly && entry.command.already_documented ? ' command-locked' : ''}`} key=${'rec-med-' + entry.index}>
                      ${(readOnly || isAmending) && medRecRowReadOnly && entry.command.already_documented && ICON_LOCK}
                      <div class="recommendation-content">
                        <${MedicationRow}
                          command=${entry.command}
                          commandIndex=${entry.index}
                          onEdit=${onEditRecommendation}
                          alertFacilityCommands=${alertFacilityCommands}
                          readOnly=${medRecRowReadOnly || isRejected}
                          onEditingChange=${reportRecEditing}                        />
                      </div>
                      <div class="recommendation-actions">
                        ${renderRecActions({ command: entry.command, index: entry.index, isAccepted, isRejected, incomplete: false, missingLabel: '', acceptDisabled: false, readOnly, onAccept: () => onAcceptRecommendation(entry.index), onReject: () => onRejectRecommendation(entry.index), onAddNow, unsent: unsentEdits.has(editorKey('recommendation', entry.index)) })}
                      </div>
                    </div>
                    `;
                  })}
                  ${adHocStopMeds.map(entry => {
                    const stopMedRowReadOnly = rowLocked(entry.command, viewerReadOnly, isAmending);
                    return html`
                    <div class=${`content-block recommendation-block rec-removal${stopMedRowReadOnly && entry.command.already_documented ? ' command-locked' : ''}`} key=${entry.index}>
                      ${stopMedRowReadOnly && entry.command.already_documented && ICON_LOCK}
                      <div class="recommendation-content">
                        <${RemovalRow}
                          command=${entry.command}
                          commandIndex=${entry.index}
                          onEdit=${onEditCommand}
                          onDelete=${onDeleteCommand}
                          readOnly=${stopMedRowReadOnly}
                          patientId=${patientId}
                          alertFacilityCommands=${alertFacilityCommands}
                        />
                      </div>
                      ${!readOnly && html`<div class="recommendation-actions">
                        ${entry.command.already_documented
                          ? html`<span class="rec-documented-badge">${entry.command._added_now ? 'Added' : 'Already in chart'}</span>`
                          : onAddNow && entry.command.display && html`<button type="button" class="rec-btn-add-now" disabled=${commandAddNowHeld(entry)} onClick=${() => !commandAddNowHeld(entry) && onAddNow(entry.command, false, entry.index)}>${entry.command._adding ? 'Adding...' : 'Add Now'}</button>`
                        }
                        ${!entry.command.already_documented && !entry.command._adding && html`<button type="button" class="rec-remove-x" onClick=${() => onDeleteCommand(entry.index)} title="Remove">${ICON_X}</button>`}
                      </div>`}
                    </div>
                  `;})}
                  ${(onAddMedication || onAddStopMedication) && !readOnly && html`
                    <div class="ad-hoc-buttons">
                      ${onAddMedication && html`<button type="button" class="ad-hoc-btn" onClick=${onAddMedication}>+ Medication</button>`}
                      ${onAddStopMedication && html`<button type="button" class="ad-hoc-btn removal-btn" onClick=${onAddStopMedication}>- Stop Medication</button>`}
                    </div>
                  `}
                </div>
              `;
            }
          }

          if (key === 'allergies') {
            const allergyRecs = visibleRecs
              .map(cmd => ({ command: cmd, index: cmd._origIndex }))
              .filter(e => e.command.command_type === 'allergy');
            const adHocAllergies = visibleAdHoc.filter(e => e.command.command_type === 'allergy');
            const adHocRemoveAllergies = visibleAdHoc.filter(e => e.command.command_type === 'remove_allergy');
            if (cmds || allergyRecs.length > 0 || adHocAllergies.length > 0 || adHocRemoveAllergies.length > 0 || onAddAllergy) {
              return html`
                <div class="subsection" key=${s.key}>
                  <div class="subsection-title" data-section-title>Allergy List Updates</div>
                  ${(cmds || []).map(entry => {
                    const allergyRowReadOnly = rowLocked(entry.command, viewerReadOnly, isAmending);
                    return html`
                    <div class=${`content-block recommendation-block rec-allergy${allergyRowReadOnly && entry.command.already_documented ? ' command-locked' : ''}`} key=${entry.index}>
                      ${allergyRowReadOnly && entry.command.already_documented && ICON_LOCK}
                      <div class="recommendation-content">
                        <${AllergyRow}
                          command=${entry.command}
                          commandIndex=${entry.index}
                          onEdit=${onEditCommand}
                          onDelete=${onDeleteCommand}
                          readOnly=${allergyRowReadOnly}
                          onEditingChange=${onEditingChange}
                        />
                      </div>
                      ${renderDeleteAction(entry.command, readOnly, onDeleteCommand, entry.index)}
                    </div>
                  `;})}
                  ${adHocAllergies.map(entry => {
                    const adHocAllergyRowReadOnly = rowLocked(entry.command, viewerReadOnly, isAmending);
                    return html`
                    <div class=${`content-block recommendation-block rec-allergy${adHocAllergyRowReadOnly && entry.command.already_documented ? ' command-locked' : ''}`} key=${entry.index}>
                      ${adHocAllergyRowReadOnly && entry.command.already_documented && ICON_LOCK}
                      <div class="recommendation-content">
                        <${AllergyRow}
                          command=${entry.command}
                          commandIndex=${entry.index}
                          onEdit=${onEditCommand}
                          onDelete=${onDeleteCommand}
                          readOnly=${adHocAllergyRowReadOnly}
                          onEditingChange=${onEditingChange}
                        />
                      </div>
                      ${renderDeleteAction(entry.command, readOnly, onDeleteCommand, entry.index)}
                    </div>
                  `;})}
                  ${allergyRecs.map(entry => {
                    const isAccepted = entry.command.accepted && !entry.command.rejected;
                    const isRejected = entry.command.rejected;
                    const allergyRecRowReadOnly = rowLocked(entry.command, viewerReadOnly, isAmending);
                    return html`
                    <div class=${`content-block recommendation-block rec-allergy${isRejected ? ' rec-rejected' : ''}${!isAccepted && !isRejected && !readOnly && !entry.command.already_documented ? ' rec-needs-review' : ''}${(readOnly || isAmending) && allergyRecRowReadOnly && entry.command.already_documented ? ' command-locked' : ''}`} key=${'rec-allergy-' + entry.index}>
                      ${(readOnly || isAmending) && allergyRecRowReadOnly && entry.command.already_documented && ICON_LOCK}
                      <div class="recommendation-content">
                        <${AllergyRow}
                          command=${entry.command}
                          commandIndex=${entry.index}
                          onEdit=${onEditRecommendation}
                          readOnly=${allergyRecRowReadOnly || isRejected}
                          onEditingChange=${onEditingChange}                        />
                      </div>
                      <div class="recommendation-actions">
                        ${renderRecActions({ command: entry.command, index: entry.index, isAccepted, isRejected, incomplete: false, missingLabel: '', acceptDisabled: false, readOnly, onAccept: () => onAcceptRecommendation(entry.index), onReject: () => onRejectRecommendation(entry.index), onAddNow: null })}
                      </div>
                    </div>
                    `;
                  })}
                  ${adHocRemoveAllergies.map(entry => {
                    const removeAllergyRowReadOnly = rowLocked(entry.command, viewerReadOnly, isAmending);
                    return html`
                    <div class=${`content-block recommendation-block rec-removal${removeAllergyRowReadOnly && entry.command.already_documented ? ' command-locked' : ''}`} key=${entry.index}>
                      ${removeAllergyRowReadOnly && entry.command.already_documented && ICON_LOCK}
                      <div class="recommendation-content">
                        <${RemovalRow}
                          command=${entry.command}
                          commandIndex=${entry.index}
                          onEdit=${onEditCommand}
                          onDelete=${onDeleteCommand}
                          readOnly=${removeAllergyRowReadOnly}
                          patientId=${patientId}
                          alertFacilityCommands=${alertFacilityCommands}
                        />
                      </div>
                      ${!readOnly && !entry.command.already_documented && !entry.command._adding && html`<div class="recommendation-actions"><button type="button" class="rec-remove-x" onClick=${() => onDeleteCommand(entry.index)} title="Remove">${ICON_X}</button></div>`}
                    </div>
                  `;})}
                  ${(onAddAllergy || onAddRemoveAllergy) && !readOnly && html`
                    <div class="ad-hoc-buttons">
                      ${onAddAllergy && html`<button type="button" class="ad-hoc-btn" onClick=${onAddAllergy}>+ Allergy</button>`}
                      ${onAddRemoveAllergy && html`<button type="button" class="ad-hoc-btn removal-btn" onClick=${onAddRemoveAllergy}>- Remove Allergy</button>`}
                    </div>
                  `}
                </div>
              `;
            }
          }

          // Suppress raw prescription text — Rx recs are rendered by the fallback IIFE below.
          if (key === 'prescription') return null;

          const historyType = SECTION_TO_HISTORY_TYPE[key];
          const historyEntries = historyType
            ? visibleAdHoc.filter(e => e.command.command_type === historyType)
            : [];
          // Never render the raw note A&P text: its content is command-driven (diagnose/
          // plan commands), so raw `s.text` is always a duplicate — and it becomes a stale,
          // uneditable duplicate once every card is moved to Wrap Up (which empties
          // assessment_and_plan of commands and drops rendering into this fallback).
          // Never print raw note text for a key a review command already renders
          // inside its card (chart_review covers allergies / current_medications /
          // immunizations; history_review covers the five history keys; see
          // getCoveredKeys). Same reasoning as the assessment_and_plan exclusion
          // above: the card is the live, editable copy, so the raw section text is
          // a stale uneditable duplicate. This used to check covered HISTORY keys
          // only, which left current_medications and allergies printing a second,
          // unstyled copy below their card whenever the dedicated branch above
          // found nothing to render (KOALA-5631 follow-up).
          //
          // Those two keys are the ONLY ones this guard newly suppresses. The
          // other covered keys never reach this line: social_history and
          // past_obstetric_history are in the server's _HISTORY_REVIEW_KEYS
          // (extractor.py) but absent from HISTORY_SECTION_KEYS here, and
          // immunizations is absent from DEDICATED_SECTION_KEYS, so the early
          // return near the top of this map already drops all three whenever a
          // review command covers them. That early return is load-bearing for
          // those keys, not redundant with this guard.
          const showHistoryText = s.text && !coveredKeys.has(key) && key !== 'assessment_and_plan';
          // social_history has no manual input affordance (not in NARRATIVE_SECTIONS,
          // no SECTION_TO_HISTORY_TYPE entry), so an empty Social History section is a
          // dead, un-fillable header. Hide it whenever it has nothing to show; the AI
          // path still renders it once it supplies history_review content.
          if (key === 'social_history' && !showHistoryText && historyEntries.length === 0 && !cmds) return null;
          if (readOnly && !showHistoryText && !cmds && historyEntries.length === 0) return null;
          // Plan sections render their Add/Resolve Condition buttons (and any ad-hoc
          // resolves) from the fall-through branch below, even with no narrative command.
          // Without this exemption an empty A&P (e.g. manual mode, where no empty plan
          // card is pre-seeded) would be dropped here, taking those buttons with it.
          const planAddable = PLAN_SECTIONS.has(key) && (onAddCondition || onAddResolveCondition);
          if (!showHistoryText && historyEntries.length === 0 && !onAddHistory && !cmds && !planAddable) return null;
          return html`
            <div class="subsection" key=${PLAN_SECTIONS.has(key) ? s.key + '-empty' : s.key}>
              <div class="subsection-title" data-section-title>${key === 'assessment_and_plan' ? 'Conditions' : s.title}</div>
              ${showHistoryText && html`<p class="section-text">${s.text}</p>`}
              ${historyEntries.map(entry => {
                const historyRowReadOnly = rowLocked(entry.command, viewerReadOnly, isAmending);
                return html`
                <div class=${`content-block recommendation-block rec-history${historyRowReadOnly && entry.command.already_documented ? ' command-locked' : ''}`} key=${entry.index}>
                  ${historyRowReadOnly && entry.command.already_documented && ICON_LOCK}
                  <div class="recommendation-content">
                    <${HistoryEntryRow}
                      command=${entry.command}
                      commandIndex=${entry.index}
                      onEdit=${onEditCommand}
                      onDelete=${onDeleteCommand}
                      readOnly=${historyRowReadOnly}
                      onEditingChange=${onEditingChange}
                    />
                  </div>
                  ${!readOnly && !entry.command.already_documented && !entry.command._adding && html`<div class="recommendation-actions"><button type="button" class="rec-remove-x" onClick=${() => onDeleteCommand(entry.index)} title="Remove">${ICON_X}</button></div>`}
                </div>
              `;})}
              ${historyType && onAddHistory && !readOnly && html`
                <div class="ad-hoc-buttons">
                  <button type="button" class="ad-hoc-btn" onClick=${() => onAddHistory(historyType)}>${HISTORY_ADD_LABELS[historyType]}</button>
                </div>
              `}
              ${PLAN_SECTIONS.has(key) && (() => {
                const adHocResolves = visibleAdHoc.filter(e => e.command.command_type === 'resolve_condition');
                return html`
                  ${adHocResolves.map(entry => {
                    const resolveRowReadOnly = rowLocked(entry.command, viewerReadOnly, isAmending);
                    return html`
                    <div class=${`content-block recommendation-block rec-removal${resolveRowReadOnly && entry.command.already_documented ? ' command-locked' : ''}`} key=${entry.index}>
                      ${resolveRowReadOnly && entry.command.already_documented && ICON_LOCK}
                      <div class="recommendation-content">
                        <${RemovalRow}
                          command=${entry.command}
                          commandIndex=${entry.index}
                          onEdit=${onEditCommand}
                          onDelete=${onDeleteCommand}
                          readOnly=${resolveRowReadOnly}
                          patientId=${patientId}
                          alertFacilityCommands=${alertFacilityCommands}
                        />
                      </div>
                      ${!readOnly && !entry.command.already_documented && !entry.command._adding && html`<div class="recommendation-actions"><button type="button" class="rec-remove-x" onClick=${() => onDeleteCommand(entry.index)} title="Remove">${ICON_X}</button></div>`}
                    </div>
                  `;})}
                  ${(onAddCondition || onAddResolveCondition) && !readOnly && html`
                    <div class="ad-hoc-buttons">
                      ${onAddCondition && html`<${AddConditionSearch} onAdd=${onAddCondition} patientId=${patientId} />`}
                      ${onAddResolveCondition && html`<button type="button" class="ad-hoc-btn removal-btn" onClick=${onAddResolveCondition}>- Resolve Condition</button>`}
                    </div>
                  `}
                `;
              })()}
            </div>
          `;
        })}
        ${(() => {
          const review = REVIEW_COMMANDS[title];
          if (!review || review.position !== 'after') return null;
          const cmds = commandBySectionKey && commandBySectionKey[review.sectionKey];
          if (!cmds || cmds.length === 0) return null;
          const entry = cmds[0];
          const rosRowReadOnly = rowLocked(entry.command, viewerReadOnly, isAmending);
          return html`
            <div class="subsection-title" data-section-title>Review of Systems</div>
            <div class=${`content-block rec-narrative${rosRowReadOnly && entry.command.already_documented ? ' command-locked' : ''}`}>
              ${rosRowReadOnly && entry.command.already_documented && ICON_LOCK}
              <${ExamSectionsRow}
                command=${entry.command}
                commandIndex=${entry.index}
                onEdit=${onEditCommand}
                readOnly=${rosRowReadOnly}
                onEditingChange=${onEditingChange}
                sectionKind="ros"
                templates=${examTemplates}
                onCarryForward=${onCarryForwardExam}
                onMergeTemplate=${onMergeExamTemplate}
                mergeKinds=${examMergeKinds}
                mergeTemplate=${examMergeTemplate}
              />
            </div>
          `;
        })()}
        ${visibleAdHoc.map(entry => {
          const type = entry.command.command_type;
          if (type === 'medication_statement') return null;
          if (type === 'allergy') return null;
          if (type === 'stop_medication') return null;
          if (type === 'remove_allergy') return null;
          if (type === 'resolve_condition') return null;
          if (type === 'task') {
            const taskRowReadOnly = rowLocked(entry.command, viewerReadOnly, isAmending);
            return html`
              <div data-add-now-card class=${`content-block recommendation-block rec-task${taskRowReadOnly && entry.command.already_documented ? ' command-locked' : ''}`} key=${entry.index}>
                ${taskRowReadOnly && entry.command.already_documented && ICON_LOCK}
                <div class="recommendation-content">
                  <${TaskRow}
                    command=${entry.command}
                    commandIndex=${entry.index}
                    onEdit=${onEditCommand}
                    onDelete=${onDeleteCommand}
                    assignees=${assignees}
                    readOnly=${taskRowReadOnly}
                    onEditingChange=${reportCommandEditing}
                  />
                </div>
                ${!readOnly && html`<div class="recommendation-actions">
                  ${entry.command.already_documented
                    ? html`<span class="rec-documented-badge">${entry.command._added_now ? 'Added' : 'Already in chart'}</span>`
                    : onAddNow && entry.command.display && html`<button type="button" class="rec-btn-add-now" disabled=${commandAddNowHeld(entry)} onClick=${() => !commandAddNowHeld(entry) && onAddNow(entry.command, false, entry.index)}>${entry.command._adding ? 'Adding...' : 'Add Now'}</button>`
                  }
                  ${!entry.command.already_documented && !entry.command._adding && html`<button type="button" class="rec-remove-x" onClick=${() => onDeleteCommand(entry.index)} title="Remove">${ICON_X}</button>`}
                </div>`}
              </div>
            `;
          }
          if (ORDER_TYPES.has(type)) {
            const d = entry.command.data;
            const orderMissing = [];
            if (type === 'prescribe' && entry.command.display) {
              if (!d.fdb_code) orderMissing.push('Medication');
              if (!d.sig) orderMissing.push('Sig');
              if (d.quantity_to_dispense == null) orderMissing.push('Qty');
              if (!d.type_to_dispense) orderMissing.push('Dispense type');
              if (d.refills == null) orderMissing.push('Refills');
            }
            if (type === 'lab_order' && entry.command.display) {
              if (!d.lab_partner) orderMissing.push('Lab partner');
              if (!d.tests_order_codes || d.tests_order_codes.length === 0) orderMissing.push('Tests');
            }
            if (type === 'imaging_order' && entry.command.display) {
              if (!d.image_code) orderMissing.push('Image');
              if (!d.service_provider) orderMissing.push('Imaging center');
              if (!d.ordering_provider_id) orderMissing.push('Ordering provider');
              if (!d.diagnosis_codes || d.diagnosis_codes.length === 0) orderMissing.push('Indications');
            }
            if (type === 'refer' && entry.command.display) {
              if (!d.service_provider) orderMissing.push('Provider');
              if (!d.clinical_question) orderMissing.push('Clinical question');
              if (!d.notes_to_specialist) orderMissing.push('Notes to specialist');
              if (!d.diagnosis_codes || d.diagnosis_codes.length === 0) orderMissing.push('Indications');
            }
            const orderIncomplete = orderMissing.length > 0;
            const orderRowReadOnly = rowLocked(entry.command, viewerReadOnly, isAmending);
            return html`
              <div data-add-now-card class=${`content-block recommendation-block rec-order${orderRowReadOnly && entry.command.already_documented ? ' command-locked' : ''}`} key=${entry.index}>
                ${orderRowReadOnly && entry.command.already_documented && ICON_LOCK}
                <div class="recommendation-content">
                  <${OrderRow}
                    command=${entry.command}
                    commandIndex=${entry.index}
                    onEdit=${onEditCommand}
                    onDelete=${onDeleteCommand}
                    readOnly=${orderRowReadOnly}
                    alertFacilityCommands=${alertFacilityCommands}
                    patientId=${patientId}
                    noteId=${noteId}
                    staffId=${staffId}
                    staffName=${staffName}
                    noteDiagnoses=${noteDiagnoses}
                    onEditingChange=${reportCommandEditing}
                  />
                </div>
                ${!readOnly && html`<div class="recommendation-actions">
                  ${orderIncomplete && html`<span class="rec-warning-pill">Missing: ${orderMissing.join(', ')}</span>`}
                  ${entry.command.already_documented
                    ? html`<span class="rec-documented-badge">${entry.command._added_now ? 'Added' : 'Already in chart'}</span>`
                    : onAddNow && entry.command.display && !orderIncomplete && html`<button type="button" class="rec-btn-add-now" disabled=${commandAddNowHeld(entry)} onClick=${() => !commandAddNowHeld(entry) && onAddNow(entry.command, false, entry.index)}>${entry.command._adding ? 'Adding...' : 'Add Now'}</button>`
                  }
                  ${!entry.command.already_documented && !entry.command._adding && html`<button type="button" class="rec-remove-x" onClick=${() => onDeleteCommand(entry.index)} title="Remove">${ICON_X}</button>`}
                </div>`}
              </div>
            `;
          }
          if (type === 'history_review') {
            return html`
              <div class="content-block recommendation-block rec-narrative" key=${entry.index}>
                <div class="recommendation-content">
                  <${HistoryReviewRow}
                    command=${entry.command}
                    commandIndex=${entry.index}
                    onEdit=${onEditCommand}
                    onDelete=${onDeleteCommand}
                    onEditingChange=${onEditingChange}
                  />
                </div>
                ${!readOnly && !entry.command.already_documented && !entry.command._adding && html`<div class="recommendation-actions"><button type="button" class="rec-remove-x" onClick=${() => onDeleteCommand(entry.index)} title="Remove">${ICON_X}</button></div>`}
              </div>
            `;
          }
          if (HISTORY_TYPES.has(type)) return null;
          if (type === 'questionnaire') return null;
          if (type === 'plan') {
            const planRowReadOnly = rowLocked(entry.command, viewerReadOnly, isAmending);
            return html`
              <div class=${`content-block recommendation-block rec-plan${planRowReadOnly && entry.command.already_documented ? ' command-locked' : ''}`} key=${entry.index}>
                ${planRowReadOnly && entry.command.already_documented && ICON_LOCK}
                <div class="recommendation-content">
                  <${CommandRow}
                    command=${entry.command}
                    commandIndex=${entry.index}
                    onEdit=${onEditCommand}
                    onDelete=${onDeleteCommand}
                    readOnly=${planRowReadOnly}
                    onEditingChange=${onEditingChange}
                    dictation=${dictation}
                  />
                </div>
                ${!readOnly && !entry.command.already_documented && !entry.command._adding && html`<div class="recommendation-actions"><button type="button" class="rec-remove-x" onClick=${() => onDeleteCommand(entry.index)} title="Remove">${ICON_X}</button></div>`}
              </div>
            `;
          }
          if (type === 'perform') return null;
          if (REMOVAL_TYPES.has(type)) {
            const removalRowReadOnly = rowLocked(entry.command, viewerReadOnly, isAmending);
            return html`
              <div class=${`content-block recommendation-block rec-removal${removalRowReadOnly && entry.command.already_documented ? ' command-locked' : ''}`} key=${entry.index}>
                ${removalRowReadOnly && entry.command.already_documented && ICON_LOCK}
                <div class="recommendation-content">
                  <${RemovalRow}
                    command=${entry.command}
                    commandIndex=${entry.index}
                    onEdit=${onEditCommand}
                    onDelete=${onDeleteCommand}
                    readOnly=${removalRowReadOnly}
                    patientId=${patientId}
                  />
                </div>
                ${!readOnly && !entry.command.already_documented && !entry.command._adding && html`<div class="recommendation-actions"><button type="button" class="rec-remove-x" onClick=${() => onDeleteCommand(entry.index)} title="Remove">${ICON_X}</button></div>`}
              </div>
            `;
          }
          return null;
        })}
        ${(() => {
          // Lab recommendations render inline after the ad hoc orders above rather than
          // in a titled subsection: providers read AI-recommended and note-generated
          // labs as one list.
          if (title !== 'ASSESSMENT & PLAN') return null;
          const labRecs = visibleRecs
            .map(cmd => ({ command: cmd, index: cmd._origIndex }))
            .filter(e => e.command.command_type === 'lab_order');
          if (labRecs.length === 0) return null;
          return labRecs.map(entry => {
            const data = entry.command.data || {};
            const aoeAnswers = Array.isArray(data.aoe_answers) ? data.aoe_answers : [];
            const missingAoes = Array.isArray(data.missing_required_aoes) ? data.missing_required_aoes : [];
            const missingFields = [];
            if (!data.lab_partner) missingFields.push('Lab partner');
            if (!data.tests_order_codes || data.tests_order_codes.length === 0) missingFields.push('Tests');
            if (!data.diagnosis_codes || data.diagnosis_codes.length === 0) missingFields.push('Diagnoses');
            const isIncomplete = missingFields.length > 0;
            const isAccepted = entry.command.accepted && !entry.command.rejected;
            const isRejected = entry.command.rejected;
            const labRecRowReadOnly = rowLocked(entry.command, viewerReadOnly, isAmending);
            return html`
            <div data-add-now-card class=${`content-block recommendation-block rec-lab${isRejected ? ' rec-rejected' : ''}${!isAccepted && !isRejected && !readOnly && !entry.command.already_documented ? ' rec-needs-review' : ''}${(readOnly || isAmending) && labRecRowReadOnly && entry.command.already_documented ? ' command-locked' : ''}`} key=${'rec-lab-' + entry.index}>
              ${(readOnly || isAmending) && labRecRowReadOnly && entry.command.already_documented && ICON_LOCK}
              <div class="recommendation-content">
                <${OrderRow}
                  command=${entry.command}
                  commandIndex=${entry.index}
                  onEdit=${onEditRecommendation}
                  readOnly=${labRecRowReadOnly || isRejected}
                  alertFacilityCommands=${alertFacilityCommands}
                  patientId=${patientId}
                  noteId=${noteId}
                  staffId=${staffId}
                  staffName=${staffName}
                  noteDiagnoses=${noteDiagnoses}
                  isRecommendation=${true}
                  onEditingChange=${reportRecEditing}
                />
                ${(aoeAnswers.length > 0 || missingAoes.length > 0) && html`
                  <div class="rec-aoe-summary">
                    ${aoeAnswers.map((a, i) => html`
                      <div class="rec-aoe-line" key=${'aoe-' + i}>
                        <span class="rec-aoe-q">${a.question_body}:</span>
                        ${' '}${a.answer_label || a.answer_value}
                        ${a.confidence === 'medium' && html`<span class="rec-aoe-confidence-medium">(inferred)</span>`}
                      </div>
                    `)}
                    ${missingAoes.map((m, i) => html`
                      <span class="rec-warning-pill" key=${'aoe-missing-' + i}>Needs AOE: ${m.question_body}</span>
                    `)}
                  </div>
                `}
              </div>
              <div class="recommendation-actions">
                ${renderRecActions({ command: entry.command, index: entry.index, isAccepted, isRejected, incomplete: isIncomplete, missingLabel: missingFields.join(', '), acceptDisabled: isIncomplete, readOnly, onAccept: () => onAcceptRecommendation(entry.index), onReject: () => onRejectRecommendation(entry.index), onAddNow, unsent: unsentEdits.has(editorKey('recommendation', entry.index)) })}
              </div>
            </div>
            `;
          });
        })()}
        ${(() => {
          const questionnaireCommands = visibleAdHoc
            .filter(e => e.command.command_type === 'questionnaire');
          if (questionnaireCommands.length === 0 && !onAddQuestionnaire) return null;
          return html`
            <div class="subsection">
              <div class="subsection-title" data-section-title>Questionnaires</div>
              ${questionnaireCommands.map(entry => {
                const questionnaireRowReadOnly = rowLocked(entry.command, viewerReadOnly, isAmending);
                return html`
                <div class=${`content-block recommendation-block rec-questionnaire${questionnaireRowReadOnly && entry.command.already_documented ? ' command-locked' : ''}`} key=${entry.index}>
                  ${questionnaireRowReadOnly && entry.command.already_documented && ICON_LOCK}
                  <div class="recommendation-content">
                    <${QuestionnaireRow}
                      command=${entry.command}
                      commandIndex=${entry.index}
                      onEdit=${onEditCommand}
                      onDelete=${onDeleteCommand}
                      readOnly=${questionnaireRowReadOnly}
                      onEditingChange=${onEditingChange}
                      noteId=${noteId}
                      canFill=${transcriptFinalized}
                      fillEnabled=${questionnaireFillEnabled}
                    />
                  </div>
                  ${!readOnly && !entry.command.already_documented && !entry.command._adding && html`<div class="recommendation-actions"><button type="button" class="rec-remove-x" onClick=${() => onDeleteCommand(entry.index)} title="Remove">${ICON_X}</button></div>`}
                </div>
              `;})}
              ${onAddQuestionnaire && !readOnly && html`
                <div class="ad-hoc-buttons">
                  <button type="button" class="ad-hoc-btn" onClick=${onAddQuestionnaire}>+ Questionnaire</button>
                </div>
              `}
            </div>
          `;
        })()}
        ${isCharges ? html`<${ChargeMatrix}
          diagnoses=${chargeMatrixDiagnoses}
          charges=${chargeMatrixCharges}
          isAmending=${isAmending}
          readOnly=${readOnly}
          searchCharges=${searchCharges}
          suggested=${suggestedCharges}
          onTogglePointer=${onToggleChargePointer}
          onReorderDiagnoses=${onReorderDiagnoses}
          onAddModifier=${onAddChargeModifier}
          onRemoveModifier=${onRemoveChargeModifier}
          onSetComment=${onSetChargeComment}
          onClearComment=${onClearChargeComment}
          onAddCharge=${onAddCharge}
          onRemoveCharge=${onRemoveChargeByUuid}
        />` : null}
        ${(() => {
          // Render Rx recommendations in the PLAN group (raw prescription text is suppressed above).
          if (title !== 'ASSESSMENT & PLAN') return null;
          const rxRecs = visibleRecs
            .map(cmd => ({ command: cmd, index: cmd._origIndex }))
            .filter(e => e.command.command_type === 'prescribe');
          if (rxRecs.length === 0) return null;
          return html`
            <div class="subsection">
              <div class="subsection-title" data-section-title>Prescriptions</div>
              ${rxRecs.map(entry => {
                const d = entry.command.data;
                const missingFields = [];
                if (!d.fdb_code) missingFields.push('Medication');
                if (d.quantity_to_dispense == null) missingFields.push('Qty');
                if (!d.type_to_dispense) missingFields.push('Dispense type');
                if (!d.sig) missingFields.push('Sig');
                if (d.refills == null) missingFields.push('Refills');
                const isIncomplete = missingFields.length > 0;
                const isAccepted = entry.command.accepted && !entry.command.rejected;
                const isRejected = entry.command.rejected;
                const rxRecRowReadOnly = rowLocked(entry.command, viewerReadOnly, isAmending);

                return html`
                <div data-add-now-card class=${`content-block recommendation-block rec-prescribe${isRejected ? ' rec-rejected' : ''}${!isAccepted && !isRejected && !readOnly && !entry.command.already_documented ? ' rec-needs-review' : ''}${(readOnly || isAmending) && rxRecRowReadOnly && entry.command.already_documented ? ' command-locked' : ''}`} key=${'rec-rx-' + entry.index}>
                  ${(readOnly || isAmending) && rxRecRowReadOnly && entry.command.already_documented && ICON_LOCK}
                  <div class="recommendation-content">
                    <${OrderRow}
                      command=${entry.command}
                      commandIndex=${entry.index}
                      onEdit=${onEditRecommendation}
                      readOnly=${rxRecRowReadOnly || isRejected}
                      alertFacilityCommands=${alertFacilityCommands}
                      patientId=${patientId}
                      noteId=${noteId}
                      staffId=${staffId}
                      staffName=${staffName}
                      noteDiagnoses=${noteDiagnoses}
                      isRecommendation=${true}
                      onEditingChange=${reportRecEditing}                    />
                  </div>
                  <div class="recommendation-actions">
                    ${renderRecActions({ command: entry.command, index: entry.index, isAccepted, isRejected, incomplete: isIncomplete, missingLabel: missingFields.join(', '), acceptDisabled: isIncomplete, readOnly, onAccept: () => onAcceptRecommendation(entry.index), onReject: () => onRejectRecommendation(entry.index), onAddNow, unsent: unsentEdits.has(editorKey('recommendation', entry.index)) })}
                  </div>
                </div>
                `;
              })}
            </div>
          `;
        })()}
        ${(() => {
          // Render Refer recommendations in the PLAN group.
          if (title !== 'ASSESSMENT & PLAN') return null;
          const referRecs = visibleRecs
            .map(cmd => ({ command: cmd, index: cmd._origIndex }))
            .filter(e => e.command.command_type === 'refer');
          if (referRecs.length === 0) return null;
          return html`
            <div class="subsection">
              <div class="subsection-title" data-section-title>Referrals</div>
              ${referRecs.map(entry => {
                const missingFields = [];
                if (!entry.command.data.service_provider) missingFields.push('Provider');
                if (!entry.command.data.clinical_question) missingFields.push('Clinical question');
                if (!entry.command.data.notes_to_specialist) missingFields.push('Notes to specialist');
                if (!entry.command.data.diagnosis_codes || entry.command.data.diagnosis_codes.length === 0) missingFields.push('Indications');
                const isIncomplete = missingFields.length > 0;
                const isAccepted = entry.command.accepted && !entry.command.rejected;
                const isRejected = entry.command.rejected;
                const referRecRowReadOnly = rowLocked(entry.command, viewerReadOnly, isAmending);

                return html`
                <div data-add-now-card class=${`content-block recommendation-block rec-refer${isRejected ? ' rec-rejected' : ''}${!isAccepted && !isRejected && !readOnly && !entry.command.already_documented ? ' rec-needs-review' : ''}${(readOnly || isAmending) && referRecRowReadOnly && entry.command.already_documented ? ' command-locked' : ''}`} key=${'rec-refer-' + entry.index}>
                  ${(readOnly || isAmending) && referRecRowReadOnly && entry.command.already_documented && ICON_LOCK}
                  <div class="recommendation-content">
                    <${OrderRow}
                      command=${entry.command}
                      commandIndex=${entry.index}
                      onEdit=${onEditRecommendation}
                      readOnly=${referRecRowReadOnly || isRejected}
                      alertFacilityCommands=${alertFacilityCommands}
                      patientId=${patientId}
                      noteId=${noteId}
                      staffId=${staffId}
                      staffName=${staffName}
                      noteDiagnoses=${noteDiagnoses}
                      isRecommendation=${true}
                      onEditingChange=${reportRecEditing}                    />
                  </div>
                  <div class="recommendation-actions">
                    ${renderRecActions({ command: entry.command, index: entry.index, isAccepted, isRejected, incomplete: isIncomplete, missingLabel: missingFields.join(', '), acceptDisabled: isIncomplete, readOnly, onAccept: () => onAcceptRecommendation(entry.index), onReject: () => onRejectRecommendation(entry.index), onAddNow, unsent: unsentEdits.has(editorKey('recommendation', entry.index)) })}
                  </div>
                </div>
                `;
              })}
            </div>
          `;
        })()}
        ${(() => {
          // Render Imaging recommendations in the PLAN group.
          if (title !== 'ASSESSMENT & PLAN') return null;
          const imagingRecs = visibleRecs
            .map(cmd => ({ command: cmd, index: cmd._origIndex }))
            .filter(e => e.command.command_type === 'imaging_order');
          if (imagingRecs.length === 0) return null;
          return html`
            <div class="subsection">
              <div class="subsection-title" data-section-title>Imaging</div>
              ${imagingRecs.map(entry => {
                const d = entry.command.data || {};
                const missingFields = [];
                if (!d.image_code) missingFields.push('Image');
                if (!d.service_provider) missingFields.push('Imaging center');
                if (!d.ordering_provider_id) missingFields.push('Ordering provider');
                if (!d.diagnosis_codes || d.diagnosis_codes.length === 0) missingFields.push('Indications');
                const isIncomplete = missingFields.length > 0;
                const isAccepted = entry.command.accepted && !entry.command.rejected;
                const isRejected = entry.command.rejected;
                const imagingRecRowReadOnly = rowLocked(entry.command, viewerReadOnly, isAmending);

                return html`
                <div data-add-now-card class=${`content-block recommendation-block rec-imaging${isRejected ? ' rec-rejected' : ''}${!isAccepted && !isRejected && !readOnly && !entry.command.already_documented ? ' rec-needs-review' : ''}${(readOnly || isAmending) && imagingRecRowReadOnly && entry.command.already_documented ? ' command-locked' : ''}`} key=${'rec-imaging-' + entry.index}>
                  ${(readOnly || isAmending) && imagingRecRowReadOnly && entry.command.already_documented && ICON_LOCK}
                  <div class="recommendation-content">
                    <${OrderRow}
                      command=${entry.command}
                      commandIndex=${entry.index}
                      onEdit=${onEditRecommendation}
                      readOnly=${imagingRecRowReadOnly || isRejected}
                      alertFacilityCommands=${alertFacilityCommands}
                      patientId=${patientId}
                      noteId=${noteId}
                      staffId=${staffId}
                      staffName=${staffName}
                      noteDiagnoses=${noteDiagnoses}
                      isRecommendation=${true}
                      onEditingChange=${reportRecEditing}                    />
                  </div>
                  <div class="recommendation-actions">
                    ${renderRecActions({ command: entry.command, index: entry.index, isAccepted, isRejected, incomplete: isIncomplete, missingLabel: missingFields.join(', '), acceptDisabled: isIncomplete, readOnly, onAccept: () => onAcceptRecommendation(entry.index), onReject: () => onRejectRecommendation(entry.index), onAddNow, unsent: unsentEdits.has(editorKey('recommendation', entry.index)) })}
                  </div>
                </div>
                `;
              })}
            </div>
          `;
        })()}
        ${(() => {
          if (title !== 'ASSESSMENT & PLAN') return null;
          const taskRecs = visibleRecs
            .map(cmd => ({ command: cmd, index: cmd._origIndex }))
            .filter(e => e.command.command_type === 'task');
          if (taskRecs.length === 0) return null;
          return html`
            <div class="subsection">
              <div class="subsection-title" data-section-title>Recommended Tasks</div>
              ${taskRecs.map(entry => {
                const isAccepted = entry.command.accepted && !entry.command.rejected;
                const isRejected = entry.command.rejected;
                const taskRecRowReadOnly = rowLocked(entry.command, viewerReadOnly, isAmending);
                return html`
                <div data-add-now-card class=${`content-block recommendation-block rec-task${isRejected ? ' rec-rejected' : ''}${!isAccepted && !isRejected && !readOnly && !entry.command.already_documented ? ' rec-needs-review' : ''}${(readOnly || isAmending) && taskRecRowReadOnly && entry.command.already_documented ? ' command-locked' : ''}`} key=${'rec-task-' + entry.index}>
                  ${(readOnly || isAmending) && taskRecRowReadOnly && entry.command.already_documented && ICON_LOCK}
                  <div class="recommendation-content">
                    <${TaskRow}
                      command=${entry.command}
                      commandIndex=${entry.index}
                      onEdit=${onEditRecommendation}
                      onDelete=${onDeleteRecommendation}
                      assignees=${assignees}
                      readOnly=${taskRecRowReadOnly || isRejected}
                      onEditingChange=${reportRecEditing}                    />
                    ${entry.command.data.due_date_hint && html`<div class="rec-hint">Suggested timing: ${entry.command.data.due_date_hint}</div>`}
                    ${entry.command.data.assignee_hint && html`<div class="rec-hint">Suggested assignee: ${entry.command.data.assignee_hint}</div>`}
                  </div>
                  <div class="recommendation-actions">
                    ${renderRecActions({ command: entry.command, index: entry.index, isAccepted, isRejected, incomplete: false, missingLabel: '', acceptDisabled: false, readOnly, onAccept: () => onAcceptRecommendation(entry.index), onReject: () => onRejectRecommendation(entry.index), onAddNow, unsent: unsentEdits.has(editorKey('recommendation', entry.index)) })}
                  </div>
                </div>
                `;
              })}
            </div>
          `;
        })()}
        ${onAddTask && html`
          <div class="ad-hoc-buttons">
            <button type="button" class="ad-hoc-btn" onClick=${onAddTask}>+ Task</button>
            <button type="button" class="ad-hoc-btn" onClick=${onAddOrder}>+ Order</button>
            ${onAddPlan && html`<button type="button" class="ad-hoc-btn" onClick=${onAddPlan}>+ Plan</button>`}
            ${onAddFavoriteOrders && html`<${FavoritesButton} onAdd=${onAddFavoriteOrders} />`}
          </div>
        `}
      </div>
    </div>
  `;
}
