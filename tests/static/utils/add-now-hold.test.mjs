import { test } from 'node:test';
import assert from 'node:assert/strict';
import { editorKey, markUnsent, addNowHeld } from '../../../hyperscribe/scribe/static/utils/add-now-hold.js';
import { createAutosaver } from '../../../hyperscribe/scribe/static/utils/autosaver.js';

test('keys say which list the card is in', () => {
  assert.equal(editorKey('command', 3), 'command:3');
  assert.notEqual(editorKey('command', 0), editorKey('recommendation', 0));
});

test('marks and clears an unsent change', () => {
  const start = new Set();
  const marked = markUnsent(start, 'command:1', true);
  assert.deepEqual([...marked], ['command:1']);
  assert.equal(start.size, 0, 'the old set is left alone');
  const cleared = markUnsent(marked, 'command:1', false);
  assert.equal(cleared.size, 0);
});

test('a report that changes nothing hands back the same set', () => {
  const unsent = new Set(['command:1']);
  assert.equal(markUnsent(unsent, 'command:1', true), unsent);
  assert.equal(markUnsent(unsent, 'command:2', false), unsent);
});

test('Add Now is held while the card is being added', () => {
  assert.equal(addNowHeld({ _adding: true }, new Set(), 'command:0'), true);
});

test('Add Now is held while the card has an unsent change, and only that card', () => {
  const unsent = new Set(['recommendation:2']);
  assert.equal(addNowHeld({}, unsent, 'recommendation:2'), true);
  assert.equal(addNowHeld({}, unsent, 'command:2'), false, 'same number, other list');
  assert.equal(addNowHeld({}, unsent, 'recommendation:1'), false);
});

test('an open card offers Add Now again once its change is sent', () => {
  // The editor reports dirty while its autosaver holds a change, as useAutosave does.
  const timers = { setTimeout: (fn) => { timers.pending = fn; return 1; }, clearTimeout: () => { timers.pending = null; } };
  const sent = [];
  const saver = createAutosaver(d => sent.push(d), { title: 'Call back' }, { timers });
  const key = editorKey('command', 0);
  const draft = { title: 'Call back Monday' };
  const report = (unsent) => markUnsent(unsent, key, saver.dirty(draft));

  // One change, reported from the render before update() has run.
  let unsent = report(new Set());
  assert.equal(addNowHeld({}, unsent, key), true, 'typed but not sent yet');

  saver.update(draft);
  timers.pending();
  unsent = report(unsent);
  assert.deepEqual(sent, [{ title: 'Call back Monday' }]);
  assert.equal(addNowHeld({}, unsent, key), false, 'sent, so Add Now adds what was typed');
});
