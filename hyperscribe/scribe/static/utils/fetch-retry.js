// Retries a request only when it got no response at all (a dropped connection,
// Safari's "Load failed"). An HTTP error is an answer from the server, so it is
// returned as-is, never retried.
export async function fetchWithRetry(url, options, { delays = [2000, 5000], fetchFn = fetch, wait = ms => new Promise(r => setTimeout(r, ms)), onRetry } = {}) {
  for (let attempt = 0; ; attempt++) {
    try {
      return await fetchFn(url, options);
    } catch (err) {
      if (attempt >= delays.length) throw err;
      if (onRetry) onRetry(attempt + 1, err);
      await wait(delays[attempt]);
    }
  }
}
