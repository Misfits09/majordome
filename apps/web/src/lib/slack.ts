/** The Slack thread a session came from, for "Open in Slack", or null for other sessions. */
export function slackThreadLink(metadata: Record<string, unknown> | undefined): string | null {
  const permalink = metadata?.slack_permalink;
  if (typeof permalink === "string" && permalink.startsWith("https://")) return permalink;
  const channel = metadata?.slack_channel_id;
  if (typeof channel !== "string" || !channel) return null;
  // Sessions created before permalinks were stored open the channel.
  return `https://slack.com/app_redirect?channel=${encodeURIComponent(channel)}`;
}

/**
 * Send the browser to Slack to connect the person's own account; Slack sends it back to
 * `returnTo` with `?slack=connected` or `?slack=failed&reason=…`. Resolves to an error message
 * when the API refuses to start (no OAuth client set up, or a role that may not connect).
 */
export async function startSlackConnect(returnTo: string): Promise<string | null> {
  const res = await fetch(`/v1/slack/connect/start?return_to=${encodeURIComponent(returnTo)}`, { method: "POST" });
  const body = await res.json().catch(() => ({}));
  if (res.ok && typeof body.authorization_url === "string") {
    window.location.assign(body.authorization_url);
    return null;
  }
  return typeof body.detail === "string" ? body.detail : `Could not start connecting Slack (HTTP ${res.status})`;
}

/** What Slack's redirect back said, read from the page's query string, or null. */
export function slackConnectOutcome(search: URLSearchParams): { ok: boolean; text: string } | null {
  const outcome = search.get("slack");
  if (outcome === "connected") return { ok: true, text: "Slack account connected." };
  if (outcome === "failed") return { ok: false, text: search.get("reason") || "Connecting Slack failed." };
  return null;
}
