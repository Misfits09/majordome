import { NextRequest, NextResponse } from "next/server";
import { contentSecurityPolicy, policyMode, setSecurityHeaders } from "./lib/security-headers";

/*
 * Reachable without a session:
 * - /login (authentication entry point)
 * - /invite (an invitation's link: its token is the credential, and it makes the account)
 * - /shared/:token (a public session link: its signed token is the credential)
 * - /favicon.ico, /icon.svg, /apple-icon.png (Next.js convention icons)
 * - the public/ logo assets (components fetch these directly, e.g. MajordomeIcon)
 */
const OPEN_PATHS =
  /^\/(login|invite$|shared\/|favicon.ico|icon.svg|apple-icon.png|favicon.svg|favicon-16x16.png|favicon-32x32.png|apple-touch-icon.png|logo.svg)/;
/** Passed on to the API, which sets its own headers. */
const API_PATHS = /^\/(api|health)(\/|$)/;

/** The end-to-end suite signs nobody in. Only on this machine: elsewhere the API refuses every call
 * without a session, and skipping the sign-in page would leave a broken one. */
function isTestRun(request: NextRequest): boolean {
  return process.env.PLAYWRIGHT_TEST === "true" && /^(localhost|127\.0\.0\.1)(:\d+)?$/.test(publicHost(request));
}

function needsSignIn(request: NextRequest): boolean {
  if (isTestRun(request)) return false;
  if (OPEN_PATHS.test(request.nextUrl.pathname)) return false;
  // Check unified backend session cookie (the API verifies it)
  return !request.cookies.get("majordome_session")?.value;
}

/** The host people open; "" when a header holds anything but one, which must not reach the policy. */
function publicHost(request: NextRequest): string {
  const host = request.headers.get("x-forwarded-host") ?? request.headers.get("host") ?? "";
  return /^[\w.:[\]-]+$/.test(host) ? host : "";
}

function withSecurityHeaders(request: NextRequest): NextResponse {
  const mode = policyMode(process.env.MAJORDOME_CONTENT_SECURITY_POLICY);
  const nonce = btoa(crypto.randomUUID());
  const policy = contentSecurityPolicy({
    host: publicHost(request),
    nonce,
    development: process.env.NODE_ENV === "development",
    webSocketUrl: process.env.NEXT_PUBLIC_WS_URL,
  });
  const forwarded = new Headers(request.headers);
  forwarded.delete("x-nonce");
  forwarded.delete("content-security-policy");
  if (mode !== "off") {
    // Next.js reads the nonce from this header and puts it on the scripts it writes.
    forwarded.set("content-security-policy", policy);
    forwarded.set("x-nonce", nonce);
  }
  const response = NextResponse.next({ request: { headers: forwarded } });
  setSecurityHeaders(response.headers, mode, policy);
  return response;
}

export function proxy(request: NextRequest) {
  if (needsSignIn(request)) {
    const loginUrl = new URL("/login", request.url);
    // With the query: an invitation link carries its token there.
    loginUrl.searchParams.set("return_to", request.nextUrl.pathname + request.nextUrl.search);
    return NextResponse.redirect(loginUrl);
  }
  if (API_PATHS.test(request.nextUrl.pathname)) return NextResponse.next();
  return withSecurityHeaders(request);
}

export const config = {
  // Everything but the API (`/v1`, sign-in) and Next.js's own assets. The API checks who calls it
  // itself, and a request that passes through here is buffered and cut at 10 MB, which broke
  // larger uploads (an app preview's answers also set their own headers).
  matcher: ["/((?!v1/|api/auth|_next/static|_next/image).*)"],
};
