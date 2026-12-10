// Dot Phrases (a separate plugin) in the Scribe tab. That plugin swaps a code like .metf500 for
// its text only while a command is still staged in the note, and Scribe adds its commands
// already committed, so Scribe swaps the codes itself, with the same rules. Phrases are read
// from the plugin's API as the signed-in staff member, filled in for this note's patient.

export const DOT_PHRASES_API = '/plugin-io/api/dot_phrases';

// Same pattern as the plugin: a code starts a word, then a letter, then letters or numbers.
const CODE_RE = /(^|\s)\.([a-z][a-z0-9]{0,63})(?=\s|$)/gi;
// What a phrase leaves for the provider: [choices], [blanks], *** and placeholders with no value.
const FILL_IN_RE = /\[[^\[\]\n]+\]|\*\*\*|\{[a-z_]+\}/gi;

// Phrases without their own "Use in" list skip these, as in the plugin: their text leaves the chart.
const DEFAULT_OFF = new Set(['refer', 'imaging', 'laborder']);

// Scribe command type -> the plugin's command key and the text fields it expands.
// Prescription fields are named by the prescription field they are ('sig', 'note_to_pharmacist').
const RX = { key: 'rx', fields: { sig: 'sig', note_to_pharmacist: 'note_to_pharmacist' } };
const PHRASE_FIELDS = {
  plan: { key: 'plan', fields: { narrative: 'note' } },
  hpi: { key: 'hpi', fields: { narrative: 'note' } },
  rfv: { key: 'rfv', fields: { comment: 'note' } },
  perform: { key: 'perform', fields: { notes: 'note' } },
  assess: { key: 'assess', fields: { background: 'note', narrative: 'note' } },
  diagnose: { key: 'diagnose', fields: { background: 'note', today_assessment: 'note' } },
  allergy: { key: 'allergy', fields: { reaction: 'note' } },
  remove_allergy: { key: 'removeallergy', fields: { narrative: 'note' } },
  resolve_condition: { key: 'resolve', fields: { rationale: 'note' } },
  stop_medication: { key: 'stopmed', fields: { rationale: 'note' } },
  medication_statement: { key: 'medstmt', fields: { sig: 'note' } },
  task: { key: 'task', fields: { title: 'note', comment: 'note' } },
  refer: { key: 'refer', fields: { notes_to_specialist: 'note', comment: 'note' } },
  imaging_order: { key: 'imaging', fields: { additional_details: 'note', comment: 'note' } },
  lab_order: { key: 'laborder', fields: { comment: 'note' } },
  vitals: { key: 'vitals', fields: { note: 'note' } },
  medicalHistory: { key: 'pmh', fields: { comments: 'note' } },
  surgicalHistory: { key: 'psh', fields: { comment: 'note' } },
  familyHistory: { key: 'fhx', fields: { note: 'note' } },
  prescribe: RX,
  refill: RX,
  adjust_prescription: RX,
};

// The provider's phrases for this note, loaded once and again when the window regains focus
// (they may have edited phrases in the Dot Phrases app). get() is null until loaded, and stays
// null when the plugin isn't installed, so codes are left as typed.
export function createPhrasesStore(fetchFn = (...args) => fetch(...args), focusTarget = globalThis.window) {
  let catalog = null;
  let url = null;
  let inflight = null;
  const refresh = () => {
    if (!inflight) {
      inflight = fetchFn(url, { credentials: 'same-origin' })
        .then(res => (res.ok ? res.json() : null))
        .then(data => {
          if (data && Array.isArray(data.phrases)) catalog = toCatalog(data);
        })
        .catch(() => {})
        .finally(() => { inflight = null; });
    }
    return inflight;
  };
  focusTarget?.addEventListener?.('focus', () => { if (catalog) refresh(); });
  return {
    get: () => catalog,
    load(noteId) {
      if (url) return inflight || Promise.resolve();
      const tz = Intl.DateTimeFormat().resolvedOptions().timeZone || '';
      url = `${DOT_PHRASES_API}/phrases?note_id=${encodeURIComponent(noteId)}&tz=${encodeURIComponent(tz)}`;
      return refresh();
    },
  };
}

function toCatalog(data) {
  const phrases = new Map();
  for (const p of data.phrases) phrases.set(String(p.code).toLowerCase(), p);
  const rxMax = {};
  for (const [field, spec] of Object.entries(data.rx_fields || {})) rxMax[field] = spec.max;
  // Every fill-in any phrase leaves, so one put in from the popup is tracked like a typed code's.
  const fillIns = new Set(data.phrases.flatMap(p => String(p.preview ?? p.text).match(FILL_IN_RE) || []));
  return { phrases, limits: data.field_limits || {}, rxMax, fillIns };
}

export const phrasesStore = createPhrasesStore();

function worksIn(phrase, key, kind) {
  if (kind === 'sig') return !!phrase.rx_sig;
  if (kind === 'note_to_pharmacist') return !!phrase.rx_note_to_pharmacist;
  return phrase.use_in == null ? !DEFAULT_OFF.has(key) : phrase.use_in.includes(key);
}

// Why text can't go in a prescription field, as the plugin and Surescripts check it.
const rxProblem = (max, text) => text.length > max || /[^\x20-\x7E]/.test(text);

// Whether a phrase's filled text can go in the field at all.
function fits(catalog, key, kind, phrase) {
  const filled = String(phrase.preview ?? phrase.text);
  if (kind !== 'note') return !rxProblem(catalog.rxMax[kind], filled);
  const limit = catalog.limits[key];
  return limit == null || filled.length <= limit;
}

function expandField(text, key, kind, catalog) {
  const limit = kind === 'note' ? catalog.limits[key] : catalog.rxMax[kind];
  const fillIns = [];
  const expanded = text.replace(CODE_RE, (match, lead, code) => {
    const phrase = catalog.phrases.get(code.toLowerCase());
    if (!phrase || !worksIn(phrase, key, kind)) return match;
    const filled = phrase.preview ?? phrase.text;
    if (kind === 'note' ? limit != null && filled.length > limit : rxProblem(limit, filled)) return match;
    fillIns.push(...(filled.match(FILL_IN_RE) || []));
    return lead + filled;
  });
  // Each phrase fits but together they don't: leave every code as typed, as the plugin does.
  if (limit != null && expanded.length > limit) return { text, fillIns: [] };
  return { text: expanded, fillIns };
}

// The phrase code being typed just before the cursor ("." starting a word), or null.
export function phraseQuery(textBeforeCaret) {
  const match = /(^|\s)\.([a-z0-9]{0,64})$/i.exec(textBeforeCaret);
  return match ? match[2].toLowerCase() : null;
}

// Phrases set up for this command's field (kind 'note', 'sig' or 'note_to_pharmacist') whose
// code starts with the query: starred first, then by code.
export function matchingPhrases(catalog, commandType, kind, query, max = 8) {
  const spec = PHRASE_FIELDS[commandType];
  if (!catalog || !spec || !Object.values(spec.fields).includes(kind)) return [];
  return [...catalog.phrases.values()]
    .filter(p => String(p.code).toLowerCase().startsWith(query) && worksIn(p, spec.key, kind) && fits(catalog, spec.key, kind, p))
    .sort((a, b) => (b.favorite ? 1 : 0) - (a.favorite ? 1 : 0) || String(a.code).localeCompare(String(b.code)))
    .slice(0, max);
}

// Replaces the code being typed before the cursor with the phrase text. Returns the new value
// and where the cursor goes (after the inserted text).
export function insertPhrase(value, caret, phrase) {
  const before = value.slice(0, caret);
  const start = before.lastIndexOf('.');
  const text = String(phrase.preview ?? phrase.text);
  return { value: value.slice(0, start) + text + value.slice(caret), caret: start + text.length };
}

// Swaps the codes in a command's text fields. Returns the new data and the fill-ins still left
// to complete: earlier ones the provider hasn't filled in yet, plus any from this edit.
export function expandPhrases(commandType, data, previousFillIns, catalog) {
  const spec = PHRASE_FIELDS[commandType];
  if (!spec || !data) return { data, fillIns: [] };
  let next = data;
  const found = [...(previousFillIns || []), ...(catalog?.fillIns || [])];
  for (const [field, kind] of Object.entries(spec.fields)) {
    if (!catalog || typeof data[field] !== 'string') continue;
    const { text, fillIns } = expandField(data[field], spec.key, kind, catalog);
    if (text !== data[field]) next = { ...next, [field]: text };
    found.push(...fillIns);
  }
  const texts = Object.keys(spec.fields).map(f => next[f]).filter(t => typeof t === 'string');
  const fillIns = [...new Set(found)].filter(f => texts.some(t => t.includes(f)));
  return { data: next, fillIns };
}

// The command with its unfinished fill-ins recorded, or without the record when there are none.
export function withFillIns(command, fillIns) {
  const { _phrase_fill_ins, ...rest } = command;
  return fillIns.length ? { ...rest, _phrase_fill_ins: fillIns } : rest;
}
