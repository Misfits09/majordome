const TRY_TIMEOUT_MS = 15_000;
const WAITS_MS = [1_000, 3_000];

/**
 * Read something a page cannot do without, trying again when it fails or the server errs. Given
 * up once after a few seconds, a list stayed empty until the person reloaded the page.
 */
export async function fetchPatiently(url: string): Promise<Response> {
  for (const wait of WAITS_MS) {
    try {
      const res = await fetch(url, { signal: AbortSignal.timeout(TRY_TIMEOUT_MS) });
      if (res.status < 500) return res;
    } catch {
      // Tried again below.
    }
    await new Promise((resolve) => setTimeout(resolve, wait));
  }
  return fetch(url, { signal: AbortSignal.timeout(TRY_TIMEOUT_MS) });
}
