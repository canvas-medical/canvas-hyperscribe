// CommandRow imports Preact and htm from esm.sh, and the JS test job installs no
// packages. These hooks swap those imports for a minimal stand-in (state, ref, effect
// and context hooks, and an `html` that records the template), and point the plugin's
// own /plugin-io paths at the local files, so the real component runs here.
import { test, mock } from 'node:test';
import assert from 'node:assert/strict';
import { register } from 'node:module';
import { pathToFileURL } from 'node:url';

const stub = `
  export const h = () => null, Fragment = 'Fragment';
  export const useState = (init) => globalThis.__fakeReact.useState(init);
  export const useRef = () => globalThis.__fakeReact.useRef();
  export const useEffect = (fn, deps) => globalThis.__fakeReact.useEffect(fn, deps);
  export const createContext = (value) => ({ value, Provider: 'Provider' });
  export const useContext = (ctx) => ctx.value;
  export default function html(strings, ...values) { return { strings, values }; }
`;
const staticRoot = pathToFileURL(new URL('../../hyperscribe/scribe/static/', import.meta.url).pathname).href;
register(`data:text/javascript,${encodeURIComponent(`
  export async function resolve(spec, ctx, next) {
    if (spec.startsWith('https://esm.sh/')) return { url: 'data:text/javascript,' + encodeURIComponent(${JSON.stringify(stub)}), shortCircuit: true };
    if (spec.startsWith('/plugin-io/api/hyperscribe/scribe/static/')) return { url: ${JSON.stringify(staticRoot)} + spec.slice('/plugin-io/api/hyperscribe/scribe/static/'.length), shortCircuit: true };
    return next(spec, ctx);
  }
`)}`);

// The document listeners useCloseOnOutside adds, so a test can press outside the editor.
const listeners = {};
globalThis.document = {
  addEventListener: (type, fn) => { listeners[type] = fn; },
  removeEventListener: (type, fn) => { if (listeners[type] === fn) delete listeners[type]; },
};

// One component instance: hook slots persist across renders, like Preact's, and
// effects run after each render when their deps change.
function mount(Component, props) {
  const slots = [];
  let i = 0;
  let queue = [];
  globalThis.__fakeReact = {
    useState(init) {
      const k = i++;
      if (!(k in slots)) slots[k] = typeof init === 'function' ? init() : init;
      return [slots[k], (v) => { slots[k] = typeof v === 'function' ? v(slots[k]) : v; }];
    },
    useRef() { const k = i++; if (!(k in slots)) slots[k] = { current: null }; return slots[k]; },
    useEffect(fn, deps) {
      const k = i++;
      const prev = slots[k];
      if (!prev || !deps || deps.some((d, j) => !Object.is(d, prev.deps[j]))) {
        queue.push(() => { prev?.cleanup?.(); slots[k] = { deps, cleanup: fn() }; });
      }
    },
  };
  return {
    render: (next = props) => {
      props = next;
      i = 0;
      queue = [];
      const tree = Component(props);
      queue.forEach(run => run());
      return tree;
    },
  };
}

// The value bound to `attr` (e.g. 'onClick=', 'value=') in the rendered template,
// optionally only where the tag's text so far contains `near` (e.g. a class name).
function bound(tree, attr, near = '') {
  const walk = (node) => {
    if (!node || typeof node !== 'object' || !node.strings) return undefined;
    for (let k = 0; k < node.values.length; k++) {
      const before = node.strings[k];
      const tag = before.slice(before.lastIndexOf('<'));
      if (before.trimEnd().endsWith(attr) && tag.includes(near)) return node.values[k];
      const inner = walk(node.values[k]);
      if (inner !== undefined) return inner;
    }
    return undefined;
  };
  return walk(tree);
}

const { CommandRow } = await import('../../hyperscribe/scribe/static/command-row.js');

test('editing after dictation keeps the dictated text', () => {
  mock.timers.enable({ apis: ['setTimeout'] });
  const saved = [];
  const hpi = (narrative) => ({ command_type: 'hpi', display: narrative, data: { narrative } });
  const props = { command: hpi('Typed text.'), commandIndex: 1, onEdit: (i, data) => saved.push(data.narrative) };
  const row = mount(CommandRow, props);
  const pressOutside = () => {
    bound(row.render(), 'ref=').current = { contains: () => false };
    listeners.pointerdown({ target: {} });
    listeners.click({ target: {} });
  };

  // 1. The provider edits the HPI; it saves once typing pauses, and they click away.
  row.render();
  bound(row.render(), 'onClick=')();
  bound(row.render(), 'onInput=')({ target: { value: 'Typed text!' } });
  row.render();
  mock.timers.tick(1000);
  assert.equal(saved.at(-1), 'Typed text!');
  pressOutside();
  // 2. Dictation appends to the field while the editor is closed.
  row.render({ ...props, command: hpi('Typed text! Dictated text.') });
  // 3. The provider reopens the editor: it shows the dictated text.
  bound(row.render(), 'onClick=')();
  assert.equal(bound(row.render(), 'value='), 'Typed text! Dictated text.');
  // 4. Editing saves on top of the dictated text, not the old draft.
  bound(row.render(), 'onInput=')({ target: { value: 'Typed text! Dictated text. More.' } });
  row.render();
  mock.timers.tick(1000);
  assert.equal(saved.at(-1), 'Typed text! Dictated text. More.');
  mock.timers.reset();
});

test('a touch drag outside does not close the editor; a tap does', () => {
  const hpi = { command_type: 'hpi', display: 'Text.', data: { narrative: 'Text.' } };
  const row = mount(CommandRow, { command: hpi, commandIndex: 1, onEdit: () => {} });
  row.render();
  bound(row.render(), 'onClick=')();
  bound(row.render(), 'ref=').current = { contains: () => false };
  listeners.pointerdown({ target: {} }); // scroll gesture: press, no click
  assert.ok(bound(row.render(), 'value=') !== undefined, 'still editing');
  listeners.click({ target: {} });
  assert.equal(bound(row.render(), 'value='), undefined);
});
