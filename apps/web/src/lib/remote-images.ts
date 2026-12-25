/**
 * Images from other sites. The browser never fetches one by itself (the content security policy
 * forbids it): the API does, when the reader clicks or when the organization trusts the host.
 */

// `http:host/x` is a path on an http page but another site on an https one (and the reverse), and a
// page rendered on the server does not know which it is: an address is read against both.
const HERE = ["http://this-site.invalid", "https://this-site.invalid"];

function readAgainst(src: string, here: string): URL | null {
  try {
    const url = new URL(src, here);
    if (url.origin === here || url.protocol === "data:" || url.protocol === "blob:") return null;
    if (typeof window !== "undefined" && url.origin === window.location.origin) return null;
    return url;
  } catch {
    return null;
  }
}

/** The image's address when a browser could read it as another site's, else null. */
export function remoteImageUrl(src: string): URL | null {
  return HERE.map((here) => readAgainst(src, here)).find((url) => url !== null) ?? null;
}

/** Whether to ask without a click; the API decides, on every host a redirect leads to. */
export function isTrustedHost(hostname: string, trusted: string[]): boolean {
  return trusted.some((host) =>
    host.startsWith("*.") ? hostname.endsWith(host.slice(1)) : hostname === host,
  );
}

let trustedHosts: Promise<string[]> | null = null;

/** The hosts whose images show at once; asked for once per page load. */
export function trustedImageHosts(): Promise<string[]> {
  trustedHosts ??= fetch("/v1/remote-images/hosts")
    .then(async (res) => (res.ok ? ((await res.json()) as { hosts: string[] }).hosts : []))
    .catch(() => []);
  return trustedHosts;
}

export async function loadRemoteImage(url: string, automatic: boolean): Promise<Blob> {
  const res = await fetch("/v1/remote-images", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ url, automatic }),
  });
  if (!res.ok) throw new Error(`The image could not be loaded (${res.status})`);
  return res.blob();
}
