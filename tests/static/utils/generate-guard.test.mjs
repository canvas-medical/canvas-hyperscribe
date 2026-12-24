import { test } from 'node:test';
import assert from 'node:assert/strict';
import {
  APPROVED_NOTE_CODE,
  isApprovedNoteRefusal,
  clearApprovalRequested,
} from '../../../hyperscribe/scribe/static/utils/generate-guard.js';

test('a 409 with the approved-note code is a refusal', () => {
  assert.equal(isApprovedNoteRefusal(409, { code: APPROVED_NOTE_CODE, error: 'x' }), true);
});

test('other conflicts and errors are not', () => {
  assert.equal(isApprovedNoteRefusal(409, { error: 'State mismatch - reload required' }), false);
  assert.equal(isApprovedNoteRefusal(400, { code: APPROVED_NOTE_CODE }), false);
  assert.equal(isApprovedNoteRefusal(409, null), false);
  assert.equal(isApprovedNoteRefusal(200, { note: {} }), false);
});

test('only an explicit clearApproval option counts as agreement', () => {
  assert.equal(clearApprovalRequested({ clearApproval: true }), true);
  assert.equal(clearApprovalRequested(undefined), false);
  assert.equal(clearApprovalRequested({ clearApproval: 'yes' }), false);
  // A click event passed straight from onClick.
  assert.equal(clearApprovalRequested({ type: 'click', target: {} }), false);
});
