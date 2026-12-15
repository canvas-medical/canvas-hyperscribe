import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createAutosaver, saveStatusText, clickStaysInEditor } from '../../../hyperscribe/scribe/static/utils/autosaver.js';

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

test('a draft the saver has not been given yet reads as unsaved', () => {
  // An editor renders its new draft before update() runs, so it asks about that draft.
  const timers = fakeTimers();
  const saver = createAutosaver(() => {}, { title: 'Call back' }, { timers });
  assert.equal(saver.dirty({ title: 'Call back Monday' }), true);
  assert.equal(saver.dirty({ title: 'Call back' }), false);
  saver.update({ title: 'Call back Monday' });
  timers.run();
  assert.equal(saver.dirty({ title: 'Call back Monday' }), false);
});

// A tiny element tree: enough contains() and closest() for clickStaysInEditor.
function el(tag, attrs = {}, children = []) {
  const node = { tag, attrs, children, parent: null };
  children.forEach(c => { c.parent = node; });
  node.contains = (other) => { for (let n = other; n; n = n.parent) if (n === node) return true; return false; };
  node.closest = (selector) => {
    const parts = selector.split(',').map(s => s.trim());
    const matches = (n) => parts.some(p => p.startsWith('[')
      ? p.slice(1, -1).split('=')[0] in n.attrs
      : p === n.tag);
    for (let n = node; n; n = n.parent) if (matches(n)) return n;
    return null;
  };
  return node;
}

function card() {
  const input = el('input');
  const editor = el('div', {}, [input]);
  const addNow = el('button');
  const pill = el('span');
  const actions = el('div', {}, [pill, addNow]);
  const block = el('div', { 'data-add-now-card': '' }, [el('div', {}, [editor]), actions]);
  const other = el('div');
  el('body', {}, [block, other]);
  return { input, editor, addNow, pill, actions, block, other };
}

test('a click in the editor stays with it', () => {
  const c = card();
  assert.equal(clickStaysInEditor(c.input, c.editor), true);
});

test('a click on the empty part of the card, by Add Now, stays with the editor', () => {
  const c = card();
  assert.equal(clickStaysInEditor(c.actions, c.editor), true);
  assert.equal(clickStaysInEditor(c.pill, c.editor), true);
  assert.equal(clickStaysInEditor(c.block, c.editor), true);
});

test('a click on a button in the card closes the editor first, so its change is sent', () => {
  const c = card();
  assert.equal(clickStaysInEditor(c.addNow, c.editor), false);
});

test('a click outside the card closes the editor', () => {
  const c = card();
  assert.equal(clickStaysInEditor(c.other, c.editor), false);
});

test('outside a card that opts in, only the editor itself counts', () => {
  const input = el('input');
  const editor = el('div', {}, [input]);
  const padding = el('div');
  el('div', {}, [editor, padding]);
  assert.equal(clickStaysInEditor(input, editor), true);
  assert.equal(clickStaysInEditor(padding, editor), false);
  assert.equal(clickStaysInEditor(null, editor), false);
});
