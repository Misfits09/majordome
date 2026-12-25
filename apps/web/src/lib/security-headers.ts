/**
 * The headers every page of the cockpit carries: a second line of defence, for the day something
 * the agent wrote gets past the renderer. Built per request because the scripts Next.js writes into
 * a page are allowed by a one-time nonce.
 */

export type PolicyMode = "enforce" | "report-only" | "off";

interface PolicyRequest {
  /** The host people open, with its port. */
  host: string;
  nonce: string;
  development: boolean;
  /** `NEXT_PUBLIC_WS_URL`: the live connection may be served elsewhere. */
  webSocketUrl?: string;
}

/** An unknown value keeps the protection on. */
export function policyMode(value: string | undefined): PolicyMode {
  const mode = (value ?? "").trim().toLowerCase();
  return mode === "off" || mode === "report-only" ? mode : "enforce";
}

function webSocketSources({ host, webSocketUrl }: PolicyRequest): string[] {
  // `'self'` covers the page's own host in current browsers; older ones need it spelled out.
  const sources = host ? [`ws://${host}`, `wss://${host}`] : [];
  const [hostname, port] = host.split(":");
  const isLocal = hostname === "localhost" || hostname === "127.0.0.1";
  // From source, the page talks to the API's own port (`getDefaultWsBaseUrl`).
  if (isLocal && (port === "3000" || port === "3333")) sources.push(`ws://${hostname}:8000`);
  if (webSocketUrl) {
    try {
      const url = new URL(webSocketUrl);
      sources.push(`${url.protocol}//${url.host}`);
    } catch {
      // Not an address: the page falls back to its own host too.
    }
  }
  return sources;
}

export function contentSecurityPolicy(request: PolicyRequest): string {
  const { nonce, development } = request;
  const directives: Record<string, string[]> = {
    "default-src": ["'self'"],
    // React's development build evaluates code; the production build does not.
    "script-src": ["'self'", `'nonce-${nonce}'`, ...(development ? ["'unsafe-eval'"] : [])],
    // Monaco, xterm and Mermaid write style elements and attributes.
    "style-src": ["'self'", "'unsafe-inline'"],
    // No other site: loading an image tells its host whatever the address holds.
    "img-src": ["'self'", "data:", "blob:"],
    "font-src": ["'self'", "data:"],
    "connect-src": ["'self'", ...webSocketSources(request)],
    // Monaco starts its workers from a blob.
    "worker-src": ["'self'", "blob:"],
    // App previews and HTML artifacts, each in a sandboxed frame.
    "frame-src": ["'self'"],
    "object-src": ["'none'"],
    "base-uri": ["'self'"],
    "form-action": ["'self'"],
    "frame-ancestors": ["'none'"],
  };
  return Object.entries(directives)
    .map(([name, sources]) => `${name} ${sources.join(" ")}`)
    .join("; ");
}

export function setSecurityHeaders(headers: Headers, mode: PolicyMode, policy: string): void {
  headers.set("X-Content-Type-Options", "nosniff");
  // Invitations and public links carry their secret in the address.
  headers.set("Referrer-Policy", "same-origin");
  if (mode === "report-only") headers.set("Content-Security-Policy-Report-Only", policy);
  if (mode !== "enforce") return;
  headers.set("Content-Security-Policy", policy);
  headers.set("X-Frame-Options", "DENY");
}
