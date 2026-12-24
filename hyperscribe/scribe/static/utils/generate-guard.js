// Generating a summary saves the note as not approved. The server refuses it on an
// approved note unless the request says the provider agreed, because a screen opened
// before the approval (another tab, an iPad) can't know the note was approved.

export const APPROVED_NOTE_CODE = 'approved_note';

export const CLEAR_APPROVAL_MESSAGE =
  'This note is already approved. Generating again replaces the summary and clears the approval, ' +
  'so it will need to be reviewed and approved again.';

// True when the server refused Generate because the stored note is approved.
export function isApprovedNoteRefusal(status, data) {
  return status === 409 && !!data && data.code === APPROVED_NOTE_CODE;
}

// A click handler passes its event as the first argument, so only an explicit
// { clearApproval: true } counts as the provider's agreement.
export function clearApprovalRequested(opts) {
  return !!opts && opts.clearApproval === true;
}
