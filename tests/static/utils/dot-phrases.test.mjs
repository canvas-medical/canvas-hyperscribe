import { test } from 'node:test';
import assert from 'node:assert/strict';
import {
  expandPhrases, withFillIns, createPhrasesStore, DOT_PHRASES_API, phraseQuery, matchingPhrases, insertPhrase,
} from '../../../hyperscribe/scribe/static/utils/dot-phrases.js';

const phrase = (code, preview, extra = {}) => ({ code, text: preview, preview, use_in: null, rx_sig: false, rx_note_to_pharmacist: false, ...extra });

const catalog = (...phrases) => ({
  phrases: new Map(phrases.map(p => [p.code, p])),
  limits: { allergy: 20 },
  rxMax: { sig: 1000, note_to_pharmacist: 210 },
});

const book = catalog(
  phrase('cough', 'Supportive care, fluids and rest.'),
  phrase('side', 'Pain on the [right / left] side.'),
  phrase('labnote', 'Draw before noon.', { use_in: ['laborder'] }),
  phrase('bid', 'Take 1 tablet by mouth twice daily.', { rx_sig: true }),
  phrase('long', 'This text is far too long for the field.'),
);

test('a code is swapped for the phrase text, filled in for the patient', () => {
  const { data, fillIns } = expandPhrases('plan', { narrative: 'Viral URI. .cough Return if worse.' }, [], book);
  assert.equal(data.narrative, 'Viral URI. Supportive care, fluids and rest. Return if worse.');
  assert.deepEqual(fillIns, []);
});

test('text that only looks like a code is left alone', () => {
  const text = 'Give 2.5 mL. See note.cough and .unknown';
  assert.equal(expandPhrases('plan', { narrative: text }, [], book).data.narrative, text);
});

test('a phrase only expands in the commands it is set up for', () => {
  assert.equal(expandPhrases('plan', { narrative: '.labnote' }, [], book).data.narrative, '.labnote');
  assert.equal(expandPhrases('lab_order', { comment: '.labnote' }, [], book).data.comment, 'Draw before noon.');
  // Orders skip phrases without their own list, as their text leaves the chart.
  assert.equal(expandPhrases('lab_order', { comment: '.cough' }, [], book).data.comment, '.cough');
});

test('a prescription sig only takes phrases checked for the sig', () => {
  assert.equal(expandPhrases('prescribe', { sig: '.bid' }, [], book).data.sig, 'Take 1 tablet by mouth twice daily.');
  assert.equal(expandPhrases('prescribe', { sig: '.cough' }, [], book).data.sig, '.cough');
});

test('a phrase too long for the field stays as typed', () => {
  assert.equal(expandPhrases('allergy', { reaction: '.long' }, [], book).data.reaction, '.long');
});

test('fill-ins are kept until the provider fills them in', () => {
  const first = expandPhrases('hpi', { narrative: '.side' }, [], book);
  assert.equal(first.data.narrative, 'Pain on the [right / left] side.');
  assert.deepEqual(first.fillIns, ['[right / left]']);

  const still = expandPhrases('hpi', { narrative: 'Pain on the [right / left] side, worse at night.' }, first.fillIns, book);
  assert.deepEqual(still.fillIns, ['[right / left]']);

  const done = expandPhrases('hpi', { narrative: 'Pain on the left side.' }, first.fillIns, book);
  assert.deepEqual(done.fillIns, []);
});

test('without phrases loaded, codes stay and earlier fill-ins are still tracked', () => {
  const { data, fillIns } = expandPhrases('hpi', { narrative: '.side [right / left]' }, ['[right / left]'], null);
  assert.equal(data.narrative, '.side [right / left]');
  assert.deepEqual(fillIns, ['[right / left]']);
});

test('commands with no text fields are untouched', () => {
  const data = { sections: [] };
  assert.equal(expandPhrases('physical_exam', data, [], book).data, data);
});

test('the code being typed is read from the text before the cursor', () => {
  assert.equal(phraseQuery('Plan: .cou'), 'cou');
  assert.equal(phraseQuery('.'), '');
  assert.equal(phraseQuery('Line one\n.Side'), 'side');
  assert.equal(phraseQuery('Give 2.5'), null);
  assert.equal(phraseQuery('end of sentence.'), null);
  assert.equal(phraseQuery('.cough done'), null);
});

test('the popup lists phrases allowed in the field, starred first', () => {
  const starred = catalog(phrase('cough', 'A'), phrase('cold', 'B', { favorite: true }), phrase('labnote', 'C', { use_in: ['laborder'] }));
  assert.deepEqual(matchingPhrases(starred, 'plan', 'note', 'c').map(p => p.code), ['cold', 'cough']);
  assert.deepEqual(matchingPhrases(starred, 'plan', 'note', '').map(p => p.code), ['cold', 'cough']);
  assert.deepEqual(matchingPhrases(starred, 'lab_order', 'note', '').map(p => p.code), ['labnote']);
  assert.deepEqual(matchingPhrases(book, 'prescribe', 'sig', '').map(p => p.code), ['bid']);
  assert.deepEqual(matchingPhrases(book, 'allergy', 'note', 'lo'), []);
  assert.deepEqual(matchingPhrases(book, 'physical_exam', 'note', ''), []);
  assert.deepEqual(matchingPhrases(null, 'plan', 'note', ''), []);
});

test('inserting replaces the typed code with the phrase text and puts the cursor after it', () => {
  const value = 'Viral URI. .co Return if worse.';
  const caret = 'Viral URI. .co'.length;
  const result = insertPhrase(value, caret, phrase('cough', 'Fluids and rest.'));
  assert.equal(result.value, 'Viral URI. Fluids and rest. Return if worse.');
  assert.equal(result.caret, 'Viral URI. Fluids and rest.'.length);
});

test('fill-ins from a phrase put in from the popup are tracked too', async () => {
  const body = { phrases: [phrase('side', 'Pain on the [right / left] side.')], field_limits: {}, rx_fields: {} };
  const store = createPhrasesStore(fakeFetch({ ok: true, body }).fn, fakeWindow());
  await store.load('note-1');
  const { fillIns } = expandPhrases('hpi', { narrative: 'Pain on the [right / left] side.' }, [], store.get());
  assert.deepEqual(fillIns, ['[right / left]']);
});

test('the fill-in record is set or removed', () => {
  assert.deepEqual(withFillIns({ a: 1 }, ['***']), { a: 1, _phrase_fill_ins: ['***'] });
  assert.deepEqual(withFillIns({ a: 1, _phrase_fill_ins: ['***'] }, []), { a: 1 });
});

function fakeFetch(answer) {
  const calls = [];
  const fn = async (url) => {
    calls.push(url);
    return { ok: answer.ok, json: async () => answer.body };
  };
  return { fn, calls };
}

function fakeWindow() {
  const handlers = [];
  return { addEventListener: (type, fn) => { if (type === 'focus') handlers.push(fn); }, focus: () => handlers.forEach(fn => fn()) };
}

test('phrases load once for the note and again when the window regains focus', async () => {
  const body = { phrases: [phrase('cough', 'Rest.')], field_limits: { allergy: 512 }, rx_fields: { sig: { label: 'Sig', max: 1000 } } };
  const { fn, calls } = fakeFetch({ ok: true, body });
  const win = fakeWindow();
  const store = createPhrasesStore(fn, win);
  assert.equal(store.get(), null);
  await store.load('note-1');
  await store.load('note-1');
  assert.equal(calls.length, 1);
  assert.ok(calls[0].startsWith(`${DOT_PHRASES_API}/phrases?note_id=note-1&tz=`));
  assert.equal(store.get().phrases.get('cough').preview, 'Rest.');
  assert.equal(store.get().rxMax.sig, 1000);
  win.focus();
  await new Promise(r => setTimeout(r, 0));
  assert.equal(calls.length, 2);
});

test('without Dot Phrases installed there is nothing to expand with', async () => {
  const { fn } = fakeFetch({ ok: false, body: {} });
  const store = createPhrasesStore(fn, fakeWindow());
  await store.load('note-1');
  assert.equal(store.get(), null);
});
