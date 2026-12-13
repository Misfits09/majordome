/** What the server said went wrong, short enough to show; `fallback` when it did not say. */
export async function detailOf(res: Response, fallback: string): Promise<string> {
  const detail: unknown = await res
    .json()
    .then((body: { detail?: unknown } | null) => body?.detail)
    .catch(() => null);
  return typeof detail === "string" && detail ? detail.slice(0, 300) : fallback;
}
