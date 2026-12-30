/** The page of this site `wanted` names, or the start page: a link to the sign-in page must not
 * lead to another site (`//evil.example`), nor back to the sign-in page. */
export function safeReturnPath(wanted: string | null, origin: string = window.location.origin): string {
  if (!wanted?.startsWith("/")) return "/";
  try {
    const url = new URL(wanted, origin);
    // The parser also turns `/\\evil.example` and tabs into the other site they lead to.
    // Without the dots of `/..//evil.example`, what is left names the other site again.
    if (url.origin !== origin || url.pathname.startsWith("//") || url.pathname === "/login") return "/";
    return url.pathname + url.search + url.hash;
  } catch {
    return "/";
  }
}

/** The token of the invitation `path` opens, or "". */
export function invitationIn(path: string): string {
  const [page, query = ""] = path.split("?");
  return page === "/invite" ? (new URLSearchParams(query.split("#")[0]).get("token") ?? "") : "";
}

const CHANGE_PASSWORD = "/settings/user/profile";

/** Where a temporary password is replaced, before anything else and on the way to `next`. */
export function changePasswordUrl(next: string): string {
  return `${CHANGE_PASSWORD}?change_password=1&return_to=${encodeURIComponent(next)}`;
}

/** Where to sign in, to come back to the page open now. */
export function signInUrl(): string {
  return `/login?return_to=${encodeURIComponent(window.location.pathname + window.location.search)}`;
}
