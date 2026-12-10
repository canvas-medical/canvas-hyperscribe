import { h } from 'https://esm.sh/preact@10.25.4';
import { useState, useEffect } from 'https://esm.sh/preact@10.25.4/hooks';
import htm from 'https://esm.sh/htm@3.1.1';
import {
  ORDER_FAVORITES_API, favoritesStore, expandFavorites, favoriteToCommand, commandToFavorite,
} from '/plugin-io/api/hyperscribe/scribe/static/utils/order-favorites.js';

const html = htm.bind(h);

const GROUPS = [['rx', 'Prescriptions'], ['lab', 'Labs'], ['set', 'Order sets']];

function useFavorites() {
  const [state, setState] = useState(favoritesStore.get());
  useEffect(() => favoritesStore.subscribe(setState), []);
  return state;
}

// "Favorites" button in the Plan's add row: picks Order Favorites and adds them as Scribe
// order cards. Hidden when the Order Favorites plugin isn't installed.
export function FavoritesButton({ onAdd }) {
  const { status, favorites } = useFavorites();
  const [open, setOpen] = useState(false);
  if (status !== 'ready') return null;
  return html`
    <button type="button" class="ad-hoc-btn" data-action="order-favorites" onClick=${() => setOpen(o => !o)}>★ Favorites</button>
    ${open && html`<${FavoritesPanel} favorites=${favorites} onAdd=${onAdd} onClose=${() => setOpen(false)} />`}
  `;
}

function FavoritesPanel({ favorites, onAdd, onClose }) {
  const [error, setError] = useState(null);
  const [picked, setPicked] = useState([]);
  const [query, setQuery] = useState('');

  const toggle = (id) => setPicked(p => (p.includes(id) ? p.filter(x => x !== id) : [...p, id]));
  const add = () => {
    const { orders, skipped } = expandFavorites(picked, favorites);
    if (orders.length) onAdd(orders.map(favoriteToCommand));
    if (!skipped.length) {
      onClose();
      return;
    }
    setPicked([]);
    setError(`Not added, because the lab no longer offers some of its tests: ${skipped.map(f => f.name).join(', ')}. Fix it in Order Favorites.`);
  };

  const q = query.trim().toLowerCase();
  const shown = favorites.filter(f => !f.hidden && (!q || f.name.toLowerCase().includes(q)));
  return html`
    <div class="favorites-panel" data-section-title="Order favorites">
      <div class="favorites-panel-header">
        <input type="search" class="favorites-search" placeholder="Search favorites" value=${query} onInput=${(e) => setQuery(e.target.value)} />
        <a class="favorites-manage" href=${`${ORDER_FAVORITES_API}/admin/`} target="_blank" rel="noopener">Manage favorites</a>
      </div>
      ${error && html`<p class="error">${error}</p>`}
      ${shown.length === 0 && html`<p class="favorites-empty">No favorites${q ? ' match your search' : ' yet'}.</p>`}
      ${GROUPS.map(([kind, label]) => {
        const items = shown.filter(f => f.kind === kind);
        return items.length > 0 && html`
          <div class="favorites-group">
            <div class="favorites-group-title">${label}</div>
            ${items.map(f => {
              const stale = f.kind === 'lab' && (f.stale || []).length > 0;
              return html`
                <label class=${`favorites-item${stale ? ' favorites-item--stale' : ''}`}>
                  <input type="checkbox" checked=${picked.includes(f.id)} disabled=${stale} onChange=${() => toggle(f.id)} />
                  <span>${f.name}${f.kind === 'rx' && f.sig ? html` <span class="favorites-detail">${f.sig}</span>` : ''}${stale ? html` <span class="favorites-detail">Needs fixing in Order Favorites</span>` : ''}</span>
                </label>
              `;
            })}
          </div>
        `;
      })}
      <div class="favorites-actions">
        <button type="button" class="form-btn" data-action="close-favorites" onClick=${onClose}>Close</button>
        <button type="button" class="generate-btn" data-action="add-favorites" disabled=${picked.length === 0} onClick=${add}>Add ${picked.length || ''} to note</button>
      </div>
    </div>
  `;
}

// "Save as favorite" on an open Rx or lab card: adds it to the provider's own favorites in
// Order Favorites. Shown only when the card has enough to be a favorite.
export function SaveAsFavorite({ commandType, data }) {
  const { status: listStatus } = useFavorites();
  const [status, setStatus] = useState(null);
  const body = commandToFavorite(commandType, data);
  if (listStatus !== 'ready' || !body) return null;
  const save = () => {
    setStatus('Saving…');
    favoritesStore.save(body).then(() => setStatus('Saved to your favorites')).catch(e => setStatus(e.message));
  };
  return html`
    <div class="save-as-favorite">
      <button type="button" class="ad-hoc-btn" data-action="save-as-favorite" onClick=${save} disabled=${status === 'Saving…'}>☆ Save as favorite</button>
      ${status && html`<span class="favorites-detail">${status}</span>`}
    </div>
  `;
}
