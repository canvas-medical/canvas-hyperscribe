// Add Now on an open card.
//
// An open editor autosaves a moment after the last change, and holds a change
// it can't save (a field over its limit, a task with no title). Until the change
// is sent, the card's command still has the old values, and Add Now would add
// those. So each editor reports whether it has an unsent change, and Add Now
// waits for it to be sent.

// Ad-hoc commands and recommendations are both numbered from 0, so the key says
// which list the card is in: 'command' or 'recommendation'.
export function editorKey(list, index) {
  return `${list}:${index}`;
}

// `unsent` with `key` marked (or cleared). Hands back the same set when nothing
// changes, so a report that changes nothing doesn't re-render.
export function markUnsent(unsent, key, isUnsent) {
  if (unsent.has(key) === !!isUnsent) return unsent;
  const next = new Set(unsent);
  if (isUnsent) next.add(key);
  else next.delete(key);
  return next;
}

// Add Now is held while the card is being added or its editor has an unsent change.
export function addNowHeld(command, unsent, key) {
  return !!command._adding || unsent.has(key);
}
