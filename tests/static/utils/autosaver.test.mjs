import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createAutosaver, saveStatusText } from '../../../hyperscribe/scribe/static/utils/autosaver.js';

// Manual timers: run() fires whatever is pending.
function fakeTimers() {
  let pending = null;
  return {
    setTimeout: (fn) => { pending = fn; return 1; },
    clearTimeout: () => { pending = null; },
    run: () => { const fn = pending; pending = null; fn?.(); },
  };
}

test('saves a changed draft once typing pauses', () => {
  const timers = fakeTimers();
  const saved = [];
  const saver = createAutosaver(d => saved.push(d), 'a', { timers });
  saver.update('ab');
  saver.update('abc');
  assert.equal(saver.dirty(), true);
  timers.run();
  assert.deepEqual(saved, ['abc']);
  assert.equal(saver.dirty(), false);
});

test('does not save an unchanged draft', () => {
  const timers = fakeTimers();
  const saved = [];
  const saver = createAutosaver(d => saved.push(d), { a: 1 }, { timers });
  saver.update({ a: 1 });
  saver.flush();
  assert.deepEqual(saved, []);
});

test('holds an invalid draft until it is valid again', () => {
  const timers = fakeTimers();
  const saved = [];
  const saver = createAutosaver(d => saved.push(d), '', { timers });
  saver.update('too long', false);
  saver.flush();
  assert.deepEqual(saved, []);
  assert.equal(saver.dirty(), true);
  saver.update('ok', true);
  saver.flush();
  assert.deepEqual(saved, ['ok']);
});

test('flush saves at once and cancels the pending save', () => {
  const timers = fakeTimers();
  const saved = [];
  const saver = createAutosaver(d => saved.push(d), '', { timers });
  saver.update('x');
  saver.flush();
  timers.run();
  assert.deepEqual(saved, ['x']);
});

test('reset takes a new baseline without saving', () => {
  const timers = fakeTimers();
  const saved = [];
  const saver = createAutosaver(d => saved.push(d), '', { timers });
  saver.reset('from the note');
  saver.flush();
  assert.deepEqual(saved, []);
  assert.equal(saver.dirty(), false);
});

test('status text', () => {
  assert.equal(saveStatusText('saved', false), 'Saved');
  assert.equal(saveStatusText('saved', true), 'Saving…');
  assert.equal(saveStatusText('saving', false), 'Saving…');
  assert.equal(saveStatusText('error', false), 'Error: not saved, retrying');
  assert.equal(saveStatusText('saved', true, false), 'Not saved: fix the field to save');
});
