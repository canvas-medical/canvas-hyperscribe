import { phraseQuery, matchingPhrases, insertPhrase } from '/plugin-io/api/hyperscribe/scribe/static/utils/dot-phrases.js';

// Dot Phrases popup: typing "." at the start of a word in a Scribe text box lists the matching
// phrases; arrow keys move, Enter or Tab inserts the filled-in text, Esc closes. It listens to
// the whole page, so editors only need data-command-type on their editing row (and
// data-phrase-field on prescription inputs). Plain DOM, placed inside the editing row so a
// click on it counts as a click inside the editor. Returns a function that removes it.
export function installPhrasePopup(getCatalog, doc = document) {
  let field = null;
  let items = [];
  let active = 0;
  let query = null;
  let box = null;

  const close = () => {
    box?.remove();
    box = null;
    field = null;
    items = [];
    query = null;
  };

  const setValue = (el, value) => {
    const proto = el.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
    Object.getOwnPropertyDescriptor(proto, 'value').set.call(el, value);
    el.dispatchEvent(new Event('input', { bubbles: true }));
  };

  const choose = (index) => {
    const el = field;
    const { value, caret } = insertPhrase(el.value, el.selectionStart, items[index]);
    close();
    setValue(el, value);
    el.setSelectionRange(caret, caret);
  };

  const render = () => {
    const rect = field.getBoundingClientRect();
    box.style.top = `${rect.bottom + 4}px`;
    box.style.left = `${rect.left}px`;
    const options = items.map((p, i) => {
      const option = doc.createElement('div');
      option.className = `phrase-popup-item${i === active ? ' active' : ''}`;
      option.setAttribute('role', 'option');
      option.setAttribute('aria-selected', String(i === active));
      option.dataset.action = 'insert-phrase';
      const code = doc.createElement('div');
      code.className = 'phrase-popup-code';
      code.textContent = `.${p.code}`;
      const text = doc.createElement('div');
      text.className = 'phrase-popup-text';
      text.textContent = String(p.preview ?? p.text);
      option.append(code, text);
      option.addEventListener('click', () => choose(i));
      return option;
    });
    box.replaceChildren(...options);
  };

  const onInput = (e) => {
    const el = e.target;
    const row = el?.closest?.('[data-command-type]');
    const kind = el?.dataset?.phraseField || (el?.tagName === 'TEXTAREA' ? 'note' : null);
    const q = row && kind ? phraseQuery(el.value.slice(0, el.selectionStart)) : null;
    const found = q == null ? [] : matchingPhrases(getCatalog(), row.dataset.commandType, kind, q);
    if (found.length === 0) {
      close();
      return;
    }
    if (q !== query || el !== field) active = 0;
    field = el;
    items = found;
    query = q;
    if (!box) {
      box = doc.createElement('div');
      box.className = 'phrase-popup';
      box.setAttribute('role', 'listbox');
      box.dataset.sectionTitle = 'Dot phrases';
      // Keep focus in the text box while clicking a phrase.
      box.addEventListener('mousedown', (ev) => ev.preventDefault());
    }
    if (box.parentNode !== row) row.appendChild(box);
    render();
  };

  const onKey = (e) => {
    if (!box || e.target !== field) return;
    if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
      e.preventDefault();
      active = (active + (e.key === 'ArrowDown' ? 1 : items.length - 1)) % items.length;
      render();
    } else if (e.key === 'Enter' || e.key === 'Tab') {
      e.preventDefault();
      e.stopImmediatePropagation();
      choose(active);
    } else if (e.key === 'Escape') {
      // Close only the popup, not the editor.
      e.preventDefault();
      e.stopImmediatePropagation();
      close();
    }
  };

  const onFocusOut = (e) => { if (e.target === field) close(); };
  const onScroll = (e) => { if (box && !box.contains(e.target)) close(); };

  doc.addEventListener('input', onInput, true);
  doc.addEventListener('keydown', onKey, true);
  doc.addEventListener('focusout', onFocusOut, true);
  doc.addEventListener('scroll', onScroll, true);
  return () => {
    close();
    doc.removeEventListener('input', onInput, true);
    doc.removeEventListener('keydown', onKey, true);
    doc.removeEventListener('focusout', onFocusOut, true);
    doc.removeEventListener('scroll', onScroll, true);
  };
}
