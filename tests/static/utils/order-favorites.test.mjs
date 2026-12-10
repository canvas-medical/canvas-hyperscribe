import { test } from 'node:test';
import assert from 'node:assert/strict';
import {
  expandFavorites, favoriteToCommand, commandToFavorite, createFavoritesStore, ORDER_FAVORITES_API,
} from '../../../hyperscribe/scribe/static/utils/order-favorites.js';

const rx = {
  id: 1, kind: 'rx', name: 'Metformin 500', fdb_code: '123456', medication: 'Metformin 500 mg tablet',
  sig: 'Take 1 tablet twice daily', days_supply: 30, quantity: '60', unit: 'Tablet',
  representative_ndc: '00093101', ncpdp_quantity_qualifier_code: 'C48542', refills: 2,
  pharmacy_ncpdp_id: '', pharmacy_name: '', stale: [],
};
const lab = {
  id: 2, kind: 'lab', name: 'Lipid panel', lab_partner_id: 'p-1', lab_partner_name: 'Quest',
  tests: [{ code: '7600', name: 'Lipid Panel' }], diagnoses: [{ code: 'E785', text: 'Hyperlipidemia' }],
  comment: 'Fasting', fasting: true, stale: [],
};
const staleLab = { ...lab, id: 3, name: 'Old panel', stale: ['7600'] };
const set = { id: 4, kind: 'set', name: 'Diabetes visit', items: [1, 2, 3] };

test('order sets become their favorites, each once, out-of-date labs skipped', () => {
  const { orders, skipped } = expandFavorites([1, 4], [rx, lab, staleLab, set]);
  assert.deepEqual(orders.map(f => f.id), [1, 2]);
  assert.deepEqual(skipped.map(f => f.id), [3]);
});

test('unknown ids and set members that are gone are ignored', () => {
  const { orders } = expandFavorites([99, 4], [rx, { ...set, items: [1, 42] }]);
  assert.deepEqual(orders.map(f => f.id), [1]);
});

test('an Rx favorite becomes a filled-in Prescribe card with its sig and unit', () => {
  const cmd = favoriteToCommand(rx);
  assert.equal(cmd.command_type, 'prescribe');
  assert.equal(cmd.section_key, '_ad_hoc');
  assert.equal(cmd.display, 'Metformin 500 mg tablet');
  assert.equal(cmd.data.fdb_code, '123456');
  assert.equal(cmd.data.sig, 'Take 1 tablet twice daily');
  assert.equal(cmd.data.substitutions, 'allowed');
  assert.equal(cmd.data.quantity_to_dispense, 60);
  assert.equal(cmd.data.type_to_dispense, '00093101|1|C48542');
  assert.equal(cmd.data.type_to_dispense_label, 'Tablet');
  assert.equal(cmd.data.refills, 2);
  assert.equal(cmd.data.pharmacy, null);
});

test('an Rx favorite with blanks leaves them blank for the prescriber', () => {
  const cmd = favoriteToCommand({ ...rx, sig: '', quantity: null, representative_ndc: '', ncpdp_quantity_qualifier_code: '', refills: null });
  assert.equal(cmd.data.sig, '');
  assert.equal(cmd.data.quantity_to_dispense, null);
  assert.equal(cmd.data.type_to_dispense, null);
  assert.deepEqual(cmd.data.quantities, []);
  assert.equal(cmd.data.refills, null);
});

test('a lab favorite becomes a filled-in Lab order card', () => {
  const cmd = favoriteToCommand(lab);
  assert.equal(cmd.command_type, 'lab_order');
  assert.deepEqual(cmd.data.tests_order_codes, ['7600']);
  assert.deepEqual(cmd.data.test_names, ['Lipid Panel']);
  assert.deepEqual(cmd.data.diagnosis_codes, ['E785']);
  assert.equal(cmd.data.lab_partner, 'p-1');
  assert.equal(cmd.data.fasting_required, true);
});

test('a card round-trips back to the favorite it came from', () => {
  const rxBody = commandToFavorite('prescribe', favoriteToCommand(rx).data);
  assert.equal(rxBody.kind, 'rx');
  assert.equal(rxBody.fdb_code, '123456');
  assert.equal(rxBody.sig, rx.sig);
  assert.equal(rxBody.representative_ndc, '00093101');
  assert.equal(rxBody.ncpdp_quantity_qualifier_code, 'C48542');
  assert.equal(rxBody.unit, 'Tablet');

  const labBody = commandToFavorite('lab_order', favoriteToCommand(lab).data);
  assert.deepEqual(labBody.tests, [{ code: '7600', name: 'Lipid Panel' }]);
  assert.deepEqual(labBody.diagnoses, [{ code: 'E785', text: 'Hyperlipidemia' }]);
  assert.equal(labBody.lab_partner_id, 'p-1');
  assert.equal(labBody.name, 'Lipid Panel');
});

test('a card that can not be a favorite yet gives nothing to save', () => {
  assert.equal(commandToFavorite('prescribe', { medication_text: 'Typed, not picked' }), null);
  assert.equal(commandToFavorite('lab_order', { lab_partner: 'p-1', tests_order_codes: [] }), null);
  assert.equal(commandToFavorite('imaging_order', { image_code: 'x' }), null);
});

test('a unit without a representative NDC is left off, as Order Favorites requires both', () => {
  const body = commandToFavorite('prescribe', { fdb_code: '1', medication_text: 'X', type_to_dispense: 'C48542', type_to_dispense_label: 'Tablet' });
  assert.equal(body.ncpdp_quantity_qualifier_code, '');
  assert.equal(body.unit, '');
});

// A fetch stand-in that records calls and answers from a queue of { ok, body }.
function fakeFetch(...answers) {
  const calls = [];
  const fn = async (url, opts) => {
    calls.push(`${opts.method} ${url}`);
    const a = answers.length > 1 ? answers.shift() : answers[0];
    return { ok: a.ok, json: async () => a.body };
  };
  return { fn, calls };
}

// A window stand-in whose focus event the test can fire.
function fakeWindow() {
  const handlers = [];
  return { addEventListener: (type, fn) => { if (type === 'focus') handlers.push(fn); }, focus: () => handlers.forEach(h => h()) };
}

const tick = () => new Promise(r => setTimeout(r, 0));

test('loads once when first needed; opening the list again makes no call', async () => {
  const { fn, calls } = fakeFetch({ ok: true, body: { favorites: [rx] } });
  const store = createFavoritesStore(fn, fakeWindow());
  const seen = [];
  store.subscribe(s => seen.push(s.status));
  store.subscribe(() => {});
  await tick();
  assert.equal(store.get().status, 'ready');
  assert.deepEqual(store.get().favorites.map(f => f.id), [1]);
  assert.deepEqual(calls, [`GET ${ORDER_FAVORITES_API}/panel/data`]);
  assert.deepEqual(seen, ['ready']);
});

test('unavailable when Order Favorites is not installed', async () => {
  const { fn } = fakeFetch({ ok: false, body: {} });
  const store = createFavoritesStore(fn, fakeWindow());
  store.subscribe(() => {});
  await tick();
  assert.equal(store.get().status, 'unavailable');
});

test('saving from Scribe reloads the list', async () => {
  const { fn, calls } = fakeFetch(
    { ok: true, body: { favorites: [] } },
    { ok: true, body: { favorite: rx } },
    { ok: true, body: { favorites: [rx] } },
  );
  const store = createFavoritesStore(fn, fakeWindow());
  store.subscribe(() => {});
  await tick();
  await store.save({ kind: 'rx' });
  assert.deepEqual(store.get().favorites.map(f => f.id), [1]);
  assert.deepEqual(calls.map(c => c.split(' ')[0]), ['GET', 'POST', 'GET']);
});

test('coming back to the tab reloads the list, and a failed reload keeps the old one', async () => {
  const win = fakeWindow();
  const { fn, calls } = fakeFetch({ ok: true, body: { favorites: [rx] } }, { ok: false, body: {} });
  const store = createFavoritesStore(fn, win);
  store.subscribe(() => {});
  await tick();
  win.focus();
  await tick();
  assert.equal(calls.length, 2);
  assert.equal(store.get().status, 'ready');
  assert.deepEqual(store.get().favorites.map(f => f.id), [1]);
});
