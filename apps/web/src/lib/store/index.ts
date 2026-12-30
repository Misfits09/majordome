import { create } from "zustand";
import { createAgentsSlice } from "./agents";
import { createComposerSlice } from "./composer";
import { createGatesSlice } from "./gates";
import { createLayoutSlice } from "./layout";
import { createSessionsSlice } from "./sessions";
import { createSettingsSlice } from "./settings";
import { createStreamSlice } from "./stream";
import type { MissionStore } from "./types";

export { DEFAULT_AGENTS } from "./helpers";
export type { IncomingUserMessage, MissionStore, OwnUserMessage } from "./types";

/** The cockpit's state, assembled from slices that each own one concern. */
export const useMissionStore = create<MissionStore>()((...args) => ({
  ...createSessionsSlice(...args),
  ...createAgentsSlice(...args),
  ...createStreamSlice(...args),
  ...createGatesSlice(...args),
  ...createComposerSlice(...args),
  ...createLayoutSlice(...args),
  ...createSettingsSlice(...args),
}));
