import type { APIRequestContext } from "@playwright/test";
import { API_URL } from "./env";

/**
 * Deletes the person's own missions. Every spec is the same person, who may have twenty: what one
 * leaves behind is refused to a later one. A mission whose run is still ending stays until the next call.
 */
export async function removeOwnMissions({ request }: { request: APIRequestContext }): Promise<void> {
  const missions = (await (await request.get(`${API_URL}/v1/missions`)).json()) as { id: string; scope: string }[];
  for (const { id } of missions.filter((mission) => mission.scope === "user")) {
    await request.delete(`${API_URL}/v1/missions/${id}`);
  }
}
