import { h } from 'https://esm.sh/preact@10.25.4';
import { useState, useRef, useEffect } from 'https://esm.sh/preact@10.25.4/hooks';
import htm from 'https://esm.sh/htm@3.1.1';
import { useAutosave, useCloseOnOutside, SaveStatus } from '/plugin-io/api/hyperscribe/scribe/static/utils/autosave.js';

const html = htm.bind(h);

const ICON_X = html`<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round"><line x1="6" y1="6" x2="18" y2="18"/><line x1="6" y1="18" x2="18" y2="6"/></svg>`;
const ICON_CHECK = html`<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><polyline points="4 12 10 18 20 6"/></svg>`;

function renderBoldMarkers(text) {
  if (!text || !text.includes('**')) return text;
  const parts = text.split(/(\*\*[^*]+\*\*)/g);
  return parts.map(part => {
    if (part.startsWith('**') && part.endsWith('**')) {
      return html`<strong class="positive-finding">${part.slice(2, -2)}</strong>`;
    }
    return part;
  });
}

export function HistoryReviewRow({ command, commandIndex, onEdit, readOnly, textareaRows, onEditingChange }) {
  const sections = (command.data && command.data.sections) || [];
  const [editing, setEditing] = useState(false);
  const containerRef = useRef(null);
  const [drafts, setDrafts] = useState(sections.map(s => s.text || ''));
  const firstRef = useRef(null);

  useEffect(() => {
    if (editing && firstRef.current) {
      firstRef.current.focus({ preventScroll: true });
    }
  }, [editing]);

  // Re-sync from the saved text only while closed, and only when that text changes. The
  // parent builds a fresh command object on every render, so keying on it reset the
  // drafts each time the card reported itself dirty, undoing every keystroke.
  const savedTexts = JSON.stringify(sections.map(s => s.text || ''));
  useEffect(() => {
    if (!editing) setDrafts(sections.map(s => s.text || ''));
  }, [savedTexts, editing]);

  const handleSave = () => {
    const updated = sections.map((s, i) => ({ ...s, text: drafts[i] || '' }));
    onEdit(commandIndex, { sections: updated });
  };

  const { flush, dirty } = useAutosave(drafts, handleSave, { active: editing && !readOnly });
  useEffect(() => {
    onEditingChange?.(commandIndex, dirty);
    return () => onEditingChange?.(commandIndex, false);
  }, [dirty, commandIndex]);

  // Edits are already saved; closing sends anything pending.
  const close = () => {
    flush();
    setEditing(false);
  };
  useCloseOnOutside(containerRef, editing && !readOnly, close);

  if (editing && !readOnly) {
    return html`
      <div class="history-review-row editing" data-edit-key=${commandIndex} ref=${containerRef}>
        ${sections.map((s, i) => html`
          <div class="history-subsection" key=${s.key}>
            <div class="history-subsection-title">${s.title}</div>
            <textarea
              ref=${i === 0 ? firstRef : null}
              class="command-row-textarea"
              rows=${textareaRows || undefined}
              value=${drafts[i]}
              onInput=${(e) => {
                const next = [...drafts];
                next[i] = e.target.value;
                setDrafts(next);
              }}
            />
          </div>
        `)}
        <${SaveStatus} dirty=${dirty} />
      </div>
    `;
  }

  return html`
    <div
      class="history-review-row"
      onClick=${() => !readOnly && setEditing(true)}
    >
      <div>
        ${sections.map((s, i) => html`
          <div key=${s.key}>
            ${i > 0 && html`<hr class="history-divider" />`}
            <div class="history-subsection">
              <div class="history-subsection-header">
                <div class="history-subsection-title">${s.title}</div>
              </div>
              <div class="history-subsection-text">${renderBoldMarkers(s.text)}</div>
            </div>
          </div>
        `)}
      </div>
    </div>
  `;
}
