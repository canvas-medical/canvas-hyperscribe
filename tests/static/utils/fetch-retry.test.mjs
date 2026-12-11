import { test } from 'node:test';
import assert from 'node:assert/strict';
import { fetchWithRetry } from '../../../hyperscribe/scribe/static/utils/fetch-retry.js';

const noWait = async () => {};

test('retries a network failure and returns the later response', async () => {
  let calls = 0;
  const fetchFn = async () => { calls += 1; if (calls < 3) throw new TypeError('Load failed'); return 'ok'; };
  const retries = [];
  const res = await fetchWithRetry('/x', {}, { fetchFn, wait: noWait, onRetry: n => retries.push(n) });
  assert.equal(res, 'ok');
  assert.deepEqual(retries, [1, 2]);
});

test('gives up after the last delay and throws the network error', async () => {
  let calls = 0;
  const fetchFn = async () => { calls += 1; throw new TypeError('Load failed'); };
  await assert.rejects(fetchWithRetry('/x', {}, { fetchFn, wait: noWait }), /Load failed/);
  assert.equal(calls, 3);
});

test('returns an HTTP error response without retrying', async () => {
  let calls = 0;
  const fetchFn = async () => { calls += 1; return { ok: false, status: 500 }; };
  const res = await fetchWithRetry('/x', {}, { fetchFn, wait: noWait });
  assert.equal(res.status, 500);
  assert.equal(calls, 1);
});
