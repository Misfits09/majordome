/**
 * The web server's way to the API: `/v1`, `/api` and `/health` are passed on to it, so the browser
 * needs one address. Route handlers and not `rewrites()`: Next.js writes rewrites into the build,
 * and an image built once would call the address of the machine that built it wherever it runs.
 */
const HOP_BY_HOP = ["connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailer", "transfer-encoding", "upgrade"];

export function backendUrl(): string {
  return (process.env.BACKEND_INTERNAL_URL || process.env.BACKEND_URL || "http://127.0.0.1:8000").replace(/\/+$/, "");
}

export async function proxyToBackend(request: Request): Promise<Response> {
  const { pathname, search, host, protocol } = new URL(request.url);
  const headers = new Headers(request.headers);
  // This server has answered `Expect: 100-continue` already, and `fetch` refuses to send it on.
  for (const name of [...HOP_BY_HOP, "host", "content-length", "expect"]) headers.delete(name);
  // Next.js adds the address it saw only when there is no X-Forwarded-For, so one a caller wrote
  // arrives here untouched, and the API believes it of this server. It is passed on only when the
  // operator says a proxy in front of the web app writes it.
  if (process.env.MAJORDOME_WEB_TRUST_FORWARDED_FOR !== "true") headers.delete("x-forwarded-for");
  // The API builds links and cookies for the address people use, not for this hop.
  if (!headers.has("x-forwarded-host")) headers.set("x-forwarded-host", request.headers.get("host") ?? host);
  if (!headers.has("x-forwarded-proto")) headers.set("x-forwarded-proto", protocol.replace(":", ""));
  // `fetch` decodes a compressed answer but keeps its headers, which would then be wrong.
  headers.set("accept-encoding", "identity");

  let upstream: Response;
  try {
    upstream = await fetch(`${backendUrl()}${pathname}${search}`, {
      method: request.method,
      headers,
      body: request.body,
      redirect: "manual",
      cache: "no-store",
      signal: request.signal,
      // Streams an upload instead of holding it in memory; required with a stream body.
      ...(request.body ? { duplex: "half" } : {}),
    } as RequestInit);
  } catch (error) {
    if (request.signal.aborted) return new Response(null, { status: 499 });
    console.error(`The API at ${backendUrl()} could not be reached:`, error);
    return Response.json(
      { detail: "The web app cannot reach the Majordome API. Check that it is running and that BACKEND_URL names it." },
      { status: 502 },
    );
  }
  const answer = new Headers(upstream.headers);
  for (const name of [...HOP_BY_HOP, "content-encoding", "content-length"]) answer.delete(name);
  return new Response(upstream.body, { status: upstream.status, statusText: upstream.statusText, headers: answer });
}
