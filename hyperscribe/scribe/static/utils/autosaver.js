// Saves an editor's draft while the provider types: after `delay` ms without a
// change, or at once on flush (the editor closing). An invalid draft is held, not saved.
export function createAutosaver(commit, initial, { delay = 600, timers = globalThis } = {}) {
  let savedKey = JSON.stringify(initial);
  let draft = initial;
  let valid = true;
  let timer = null;
  // `next` lets an editor ask about the draft it is rendering, before update() has seen it.
  const isDirty = (next = draft) => JSON.stringify(next) !== savedKey;
  const flush = () => {
    timers.clearTimeout(timer);
    timer = null;
    if (!valid || !isDirty()) return;
    savedKey = JSON.stringify(draft);
    commit(draft);
  };
  return {
    // A new baseline (the editor opened on these values): nothing to save yet.
    reset(next) {
      timers.clearTimeout(timer);
      timer = null;
      draft = next;
      valid = true;
      savedKey = JSON.stringify(next);
    },
    update(next, nextValid = true) {
      draft = next;
      valid = nextValid;
      timers.clearTimeout(timer);
      timer = valid && isDirty() ? timers.setTimeout(flush, delay) : null;
    },
    flush,
    dirty: isDirty,
  };
}

// Text for the save status under an open editor. `status` is the summary save
// ('saving' | 'saved' | 'error'); `dirty` means this editor has a change not yet sent.
export function saveStatusText(status, dirty, valid = true) {
  if (!valid) return 'Not saved: fix the field to save';
  if (dirty || status === 'saving') return 'Saving…';
  if (status === 'error') return 'Error: not saved, retrying';
  return 'Saved';
}

// Controls in a card: a click on one still closes the open editor, which sends its change first.
const CARD_CONTROLS = 'button, a, input, select, textarea, [role="button"]';

// Whether a click on `target` stays with the open `editor`: inside it, or anywhere else in
// its card (padding, the Add Now row) that isn't a control. Cards opt in with data-add-now-card.
export function clickStaysInEditor(target, editor) {
  if (!target || !editor) return false;
  if (editor.contains(target)) return true;
  const card = editor.closest?.('[data-add-now-card]');
  return !!card && card.contains(target) && !target.closest?.(CARD_CONTROLS);
}
