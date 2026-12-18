import { phraseQuery, matchingPhrases, insertPhrase } from '/plugin-io/api/hyperscribe/scribe/static/utils/dot-phrases.js';

// Dot Phrases popup: typing "." at the start of a word in a Scribe text box lists the matching
// phrases; arrow keys move, Enter or Tab inserts the filled-in text, Esc closes. It listens to
// the whole page, so editors only need data-command-type on their editing row (and
// data-phrase-field on prescription inputs). Plain DOM, placed inside the editing row so a
// click on it counts as a click inside the editor. Returns a function that removes it.

// Styles a hidden copy of a text box needs to wrap its text the same way.
const MIRROR_STYLES = [
  'boxSizing', 'width', 'paddingTop', 'paddingRight', 'paddingBottom', 'paddingLeft',
  'borderTopWidth', 'borderRightWidth', 'borderBottomWidth', 'borderLeftWidth',
  'fontFamily', 'fontSize', 'fontWeight', 'fontStyle', 'letterSpacing', 'lineHeight',
  'textTransform', 'wordSpacing', 'tabSize',
];

export function installPhrasePopup(getCatalog, doc = document) {
  const win = doc.defaultView;
  let field = null;
  let items = [];
  let active = 0;
  let query = null;
  let box = null;
  let pressing = false;

  const close = () => {
    box?.remove();
    box = null;
    field = null;
    items = [];
    query = null;
    pressing = false;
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

  // Top and bottom of the line the cursor is on. A text box is copied into a hidden element
  // that wraps the same way, and a marker at the cursor gives the line's position.
  const caretLine = (el) => {
    const rect = el.getBoundingClientRect();
    if (el.tagName !== 'TEXTAREA') return { top: rect.top, bottom: rect.bottom, left: rect.left };
    const style = win.getComputedStyle(el);
    const mirror = doc.createElement('div');
    for (const name of MIRROR_STYLES) mirror.style[name] = style[name];
    Object.assign(mirror.style, {
      position: 'absolute', visibility: 'hidden', top: '0', left: '-9999px',
      whiteSpace: 'pre-wrap', overflowWrap: 'break-word', overflow: 'hidden',
    });
    mirror.textContent = el.value.slice(0, el.selectionStart);
    const marker = doc.createElement('span');
    marker.textContent = '​';
    mirror.append(marker);
    doc.body.append(mirror);
    const top = rect.top + marker.offsetTop - el.scrollTop;
    const bottom = top + marker.offsetHeight;
    mirror.remove();
    return { top, bottom, left: rect.left };
  };

  // The part of this page the provider can see: on an iPad the keyboard covers the bottom of
  // the screen, which the top window's visual viewport leaves out. Scribe runs in a frame, so
  // that area is moved into this frame's coordinates.
  const visibleArea = () => {
    let top = 0;
    let bottom = win.innerHeight;
    try {
      let offset = 0;
      let w = win;
      while (w.frameElement) {
        offset += w.frameElement.getBoundingClientRect().top;
        w = w.parent;
      }
      const vv = w.visualViewport;
      if (vv) {
        top = Math.max(top, vv.offsetTop - offset);
        bottom = Math.min(bottom, vv.offsetTop + vv.height - offset);
      }
    } catch {
      // A parent page on another site: only this frame's own area is known.
    }
    return { top, bottom };
  };

  // Just under the cursor's line, or just above it when there's no room below.
  const position = () => {
    if (!box || !field) return;
    const line = caretLine(field);
    const area = visibleArea();
    const height = box.offsetHeight;
    const below = line.bottom + 4;
    const above = line.top - 4 - height;
    const fitsBelow = below + height <= area.bottom;
    const fitsAbove = above >= area.top;
    const top = fitsBelow || (!fitsAbove && area.bottom - line.bottom >= line.top - area.top) ? below : above;
    box.style.top = `${top}px`;
    box.style.left = `${line.left}px`;
    box.style.maxWidth = `${Math.min(480, field.getBoundingClientRect().width)}px`;
  };

  const render = () => {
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
    position();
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
      // Keep focus in the text box while clicking or tapping a phrase.
      box.addEventListener('mousedown', (ev) => ev.preventDefault());
      box.addEventListener('pointerdown', () => { pressing = true; });
      box.addEventListener('click', () => { pressing = false; });
      box.addEventListener('pointercancel', () => { pressing = false; });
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

  // A tap on a phrase can take focus from the text box on touch screens; keep the list open for it.
  const onFocusOut = (e) => { if (e.target === field && !pressing) close(); };
  // Scrolling, the keyboard opening and resizing move the text box: follow it rather than close.
  const onMove = () => position();

  let viewport = null;
  try {
    viewport = win.top.visualViewport;
  } catch {
    viewport = win.visualViewport;
  }

  doc.addEventListener('input', onInput, true);
  doc.addEventListener('keydown', onKey, true);
  doc.addEventListener('focusout', onFocusOut, true);
  doc.addEventListener('scroll', onMove, true);
  win.addEventListener('resize', onMove);
  viewport?.addEventListener('resize', onMove);
  viewport?.addEventListener('scroll', onMove);
  return () => {
    close();
    doc.removeEventListener('input', onInput, true);
    doc.removeEventListener('keydown', onKey, true);
    doc.removeEventListener('focusout', onFocusOut, true);
    doc.removeEventListener('scroll', onMove, true);
    win.removeEventListener('resize', onMove);
    viewport?.removeEventListener('resize', onMove);
    viewport?.removeEventListener('scroll', onMove);
  };
}
