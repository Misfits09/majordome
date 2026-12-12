import { createHmac } from "node:crypto";
import { expect, type APIRequestContext } from "@playwright/test";
import { API_URL, SERVICES_URL } from "./env";

/** What the fake GitLab, Bitbucket, Mattermost and Discord were sent, and people speaking there. */

export interface ServiceCall {
  service: "gitlab" | "bitbucket";
  method: string;
  path: string;
  body: Record<string, unknown> | null;
}

export async function callsTo(request: APIRequestContext, service: ServiceCall["service"]): Promise<ServiceCall[]> {
  const calls = (await (await request.get(`${SERVICES_URL}/_control/calls`)).json()) as ServiceCall[];
  return calls.filter((call) => call.service === service);
}

type Platform = "mattermost" | "discord";

export async function say(request: APIRequestContext, platform: Platform, message: Record<string, unknown>): Promise<string> {
  const res = await request.post(`${SERVICES_URL}/_control/${platform}/say`, { data: message });
  expect(res.ok()).toBe(true);
  return ((await res.json()) as { id: string }).id;
}

/** The text of every message the bot has in one thread (or direct chat), in order. */
export async function botSaid(request: APIRequestContext, platform: Platform, thread: string): Promise<string> {
  const posts = (await (await request.get(`${SERVICES_URL}/_control/${platform}/posts`)).json()) as Record<string, string>[];
  return posts
    .filter((post) => (platform === "discord" ? post.channel_id === thread : post.root_id === thread))
    .map((post) => post.message ?? post.content)
    .join("\n---\n");
}

export async function signedBitbucketEvent(request: APIRequestContext, key: string, payload: unknown, secret = "e2e-bitbucket-secret") {
  const body = JSON.stringify(payload);
  return request.post(`${API_URL}/v1/webhooks/bitbucket`, {
    data: body,
    headers: {
      "Content-Type": "application/json",
      "X-Event-Key": key,
      "X-Request-UUID": crypto.randomUUID(),
      "X-Hub-Signature": `sha256=${createHmac("sha256", secret).update(body).digest("hex")}`,
    },
  });
}
