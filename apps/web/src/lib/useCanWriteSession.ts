"use client";

import { useAccess } from "./access";
import { useMissionStore } from "./store";

/** Whether this person may act on the open session: their role allows writing, and the session does. */
export function useCanWriteSession(): boolean {
  const readOnly = useMissionStore((state) => state.readOnlyReason !== null);
  return useAccess().canWrite && !readOnly;
}
