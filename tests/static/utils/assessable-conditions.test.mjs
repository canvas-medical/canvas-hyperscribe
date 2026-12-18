import { test } from 'node:test';
import assert from 'node:assert/strict';
import { assessableConditions } from '../../../hyperscribe/scribe/static/utils/assessable-conditions.js';

test('leaves out conditions with a retired code', () => {
  const conditions = [
    { condition_id: 'c1', code: 'G20', retired: true },
    { condition_id: 'c2', code: 'E1165', retired: false },
    { condition_id: 'c3', code: 'I10' },
  ];
  assert.deepEqual(assessableConditions(conditions).map(c => c.condition_id), ['c2', 'c3']);
});

test('handles a missing list', () => {
  assert.deepEqual(assessableConditions(undefined), []);
  assert.deepEqual(assessableConditions(null), []);
});
