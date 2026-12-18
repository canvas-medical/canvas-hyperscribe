import { h, createContext } from 'https://esm.sh/preact@10.25.4';
import { useState, useRef, useEffect, useContext } from 'https://esm.sh/preact@10.25.4/hooks';
import htm from 'https://esm.sh/htm@3.1.1';
import { createAutosaver, saveStatusText, clickStaysInEditor } from '/plugin-io/api/hyperscribe/scribe/static/utils/autosaver.js';

const html = htm.bind(h);

// The summary save status ('saving' | 'saved' | 'error'), provided by the Scribe root.
export const SaveStatusContext = createContext('saved');

// Autosave for an editor whose draft is `draft` while `active` (open). Returns
// flush (save now, used when closing) and whether a change is still unsent.
export function useAutosave(draft, commit, { active, valid = true }) {
  const commitRef = useRef(commit);
  commitRef.current = commit;
  const saver = useRef(null);
  if (!saver.current) saver.current = createAutosaver((d) => commitRef.current(d), draft);
  const key = JSON.stringify(draft);
  useEffect(() => {
    if (active) saver.current.reset(draft);
  }, [active]);
  useEffect(() => {
    if (active) saver.current.update(draft, valid);
  }, [key, valid, active]);
  const activeRef = useRef(active);
  activeRef.current = active;
  useEffect(() => () => {
    if (activeRef.current) saver.current.flush();
  }, []);
  // Ask about this render's draft: update() runs after the render, so the saver's own
  // draft is one change behind and a single change would read as saved.
  return { flush: saver.current.flush, dirty: active && (!valid || saver.current.dirty(draft)) };
}

// Calls `close` on a click or tap outside `ref`, or on Escape, while `active`. A
// touch drag to scroll is not a click, and a press that began inside (selecting
// text, then releasing outside) doesn't count.
export function useCloseOnOutside(ref, active, close) {
  const closeRef = useRef(close);
  closeRef.current = close;
  useEffect(() => {
    if (!active) return;
    let downInside = false;
    const onDown = (e) => {
      downInside = clickStaysInEditor(e.target, ref.current);
    };
    const onClick = (e) => {
      if (!downInside && ref.current && !clickStaysInEditor(e.target, ref.current)) closeRef.current();
    };
    const onKey = (e) => {
      if (e.key === 'Escape' && ref.current?.contains(e.target)) closeRef.current();
    };
    document.addEventListener('pointerdown', onDown, true);
    document.addEventListener('click', onClick, true);
    document.addEventListener('keydown', onKey, true);
    return () => {
      document.removeEventListener('pointerdown', onDown, true);
      document.removeEventListener('click', onClick, true);
      document.removeEventListener('keydown', onKey, true);
    };
  }, [active]);
}

// An editor split into a form (owns the draft) inside a row (owns open/close). The
// form autosaves and reports { dirty, valid, empty } through onStatus; the row closes
// on a click outside or Escape, drops a new row left empty, and stays open while invalid.
export function useFormAutosave(draft, commit, { valid = true, empty = false, onStatus }) {
  const { dirty } = useAutosave(draft, commit, { active: true, valid });
  useEffect(() => {
    onStatus?.({ dirty, valid, empty });
  }, [dirty, valid, empty]);
  return dirty;
}

export function useAutosaveRow({ editKey, isNew, readOnly, onEditingChange, onDelete }) {
  const [editing, setEditing] = useState(isNew);
  const [status, setStatus] = useState({ dirty: false, valid: true, empty: isNew });
  const ref = useRef(null);
  const createdEmpty = useRef(isNew);
  const unsaved = editing && status.dirty;
  useEffect(() => {
    onEditingChange?.(editKey, unsaved);
    return () => onEditingChange?.(editKey, false);
  }, [unsaved, editKey]);
  const close = () => {
    if (createdEmpty.current && status.empty && onDelete) {
      onDelete(editKey);
      return;
    }
    if (!status.valid) return;
    setEditing(false);
  };
  useCloseOnOutside(ref, editing && !readOnly, close);
  return { editing, setEditing, ref, setStatus };
}

export function SaveStatus({ dirty, valid = true }) {
  const status = useContext(SaveStatusContext);
  const state = !valid || (!dirty && status === 'error') ? 'error' : dirty || status === 'saving' ? 'saving' : 'saved';
  return html`<div class="save-status save-status--${state}" data-save-status=${state} role="status" aria-live="polite">${saveStatusText(status, dirty, valid)}</div>`;
}
