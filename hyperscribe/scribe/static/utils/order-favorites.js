// Order Favorites (a separate plugin) from the Scribe tab. Its API is called as the
// signed-in staff member, so it stays the only place favorites are stored and its rules
// (who sees what, out-of-date lab checks) still apply. Nothing here stores favorites.

export const ORDER_FAVORITES_API = '/plugin-io/api/order_favorites';

async function call(fetchFn, method, path, body) {
  const res = await fetchFn(`${ORDER_FAVORITES_API}${path}`, {
    method,
    credentials: 'same-origin',
    headers: body ? { 'Content-Type': 'application/json' } : {},
    body: body ? JSON.stringify(body) : undefined,
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || 'Order Favorites is not available right now.');
  return data;
}

// The provider's favorites, loaded once when first needed (that load also tells whether
// Order Favorites is installed), again after a save from Scribe, and when the window
// regains focus (the provider may have edited favorites in the Order Favorites app).
// status: 'idle' | 'ready' | 'unavailable'.
export function createFavoritesStore(fetchFn = (...args) => fetch(...args), focusTarget = globalThis.window) {
  let state = { status: 'idle', favorites: [] };
  let inflight = null;
  const listeners = new Set();
  const set = (next) => {
    state = next;
    listeners.forEach(fn => fn(state));
  };
  const refresh = () => {
    if (!inflight) {
      inflight = call(fetchFn, 'GET', '/panel/data')
        .then(
          d => set({ status: 'ready', favorites: d.favorites || [] }),
          // A failed refresh keeps the list already loaded.
          () => set(state.status === 'ready' ? state : { status: 'unavailable', favorites: [] }),
        )
        .finally(() => { inflight = null; });
    }
    return inflight;
  };
  focusTarget?.addEventListener?.('focus', () => { if (state.status === 'ready') refresh(); });
  return {
    get: () => state,
    subscribe(fn) {
      listeners.add(fn);
      if (state.status === 'idle') refresh();
      return () => listeners.delete(fn);
    },
    refresh,
    async save(body) {
      const saved = await call(fetchFn, 'POST', '/favorites', body);
      await refresh();
      return saved;
    },
  };
}

export const favoritesStore = createFavoritesStore();

// The orders to add for the picked favorites: order sets become their favorites, each
// favorite once. Lab favorites the plugin marks out of date are skipped whole, as it does.
export function expandFavorites(pickedIds, favorites) {
  const byId = new Map(favorites.map(f => [f.id, f]));
  const orders = [];
  const skipped = [];
  const seen = new Set();
  for (const id of pickedIds) {
    const picked = byId.get(id);
    if (!picked) continue;
    const members = picked.kind === 'set' ? (picked.items || []).map(i => byId.get(i)).filter(Boolean) : [picked];
    for (const fav of members) {
      if ((fav.kind !== 'rx' && fav.kind !== 'lab') || seen.has(fav.id)) continue;
      seen.add(fav.id);
      (fav.kind === 'lab' && (fav.stale || []).length ? skipped : orders).push(fav);
    }
  }
  return { orders, skipped };
}

// A favorite as a Scribe order card, filled in the way the card itself saves its data.
export function favoriteToCommand(fav) {
  const card = { selected: true, section_key: '_ad_hoc', already_documented: false };
  if (fav.kind === 'lab') {
    const tests = fav.tests || [];
    const diagnoses = fav.diagnoses || [];
    return {
      ...card,
      command_type: 'lab_order',
      display: fav.name,
      data: {
        lab_partner: fav.lab_partner_id || null,
        lab_partner_name: fav.lab_partner_name || null,
        tests_order_codes: tests.map(t => t.code),
        test_names: tests.map(t => t.name || t.code),
        diagnosis_codes: diagnoses.map(d => d.code),
        diagnosis_displays: diagnoses.map(d => d.text || d.code),
        fasting_required: !!fav.fasting,
        comment: fav.comment || null,
      },
    };
  }
  const ndc = fav.representative_ndc || '';
  const qualifier = fav.ncpdp_quantity_qualifier_code || '';
  const hasUnit = !!(ndc && qualifier);
  return {
    ...card,
    command_type: 'prescribe',
    display: fav.medication || fav.name,
    data: {
      fdb_code: fav.fdb_code || null,
      medication_text: fav.medication || fav.name,
      sig: fav.sig || '',
      days_supply: fav.days_supply ?? null,
      quantity_to_dispense: fav.quantity != null && fav.quantity !== '' ? Number(fav.quantity) : null,
      // Same encoded form recommendations use, so the card's unit list pre-selects it.
      type_to_dispense: hasUnit ? `${ndc}|1|${qualifier}` : null,
      type_to_dispense_label: hasUnit ? fav.unit || null : null,
      representative_ndc: hasUnit ? ndc : null,
      quantities: hasUnit
        ? [{ representative_ndc: ndc, ncpdp_quantity_qualifier_code: qualifier, clinical_quantity_description: fav.unit || '', quantity: 1 }]
        : [],
      refills: fav.refills ?? null,
      // Favorites don't store this; match the default of a new prescription.
      substitutions: 'allowed',
      pharmacy: fav.pharmacy_ncpdp_id || null,
      pharmacy_name: fav.pharmacy_ncpdp_id ? fav.pharmacy_name || null : null,
    },
  };
}

// A Scribe Rx or lab card as a new personal favorite, or null when the card can't be one
// yet (no coded medication, or no lab and tests).
export function commandToFavorite(commandType, data) {
  if (!data) return null;
  if (commandType === 'prescribe') {
    if (!data.fdb_code || !/^\d+$/.test(String(data.fdb_code))) return null;
    const parts = String(data.type_to_dispense || '').split('|');
    const qualifier = parts.length === 3 ? parts[2] : parts[0];
    const ndc = data.representative_ndc || (parts.length === 3 ? parts[0] : '');
    const hasUnit = !!(ndc && qualifier);
    const name = String(data.medication_text || '').trim();
    return {
      kind: 'rx',
      name: name.slice(0, 120),
      fdb_code: String(data.fdb_code),
      medication: name,
      sig: data.sig || '',
      days_supply: data.days_supply ?? null,
      quantity: data.quantity_to_dispense ?? null,
      representative_ndc: hasUnit ? ndc : '',
      ncpdp_quantity_qualifier_code: hasUnit ? qualifier : '',
      unit: hasUnit ? data.type_to_dispense_label || '' : '',
      refills: data.refills ?? null,
      pharmacy_ncpdp_id: data.pharmacy || '',
      pharmacy_name: data.pharmacy ? data.pharmacy_name || '' : '',
    };
  }
  if (commandType === 'lab_order') {
    const codes = data.tests_order_codes || [];
    if (!data.lab_partner || codes.length === 0) return null;
    const names = data.test_names || [];
    return {
      kind: 'lab',
      name: codes.map((c, i) => names[i] || c).join(', ').slice(0, 120),
      lab_partner_id: data.lab_partner,
      tests: codes.map((code, i) => ({ code, name: names[i] || '' })),
      diagnoses: (data.diagnosis_codes || []).map((code, i) => ({ code, text: (data.diagnosis_displays || [])[i] || '' })),
      comment: data.comment || '',
      fasting: !!data.fasting_required,
    };
  }
  return null;
}
