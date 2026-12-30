"use client";

import React, { useEffect, useState } from "react";
import { LogIn, WifiOff, RefreshCw } from "lucide-react";
import { useMissionStore } from "../lib/store";
import { signInUrl } from "../lib/return-path";

/** How long the live connection may be down before the banner says so (a reconnect is usually faster). */
const GRACE_MS = 1500;
/** The same for a conversation whose connection never opened: a first one takes longer. */
const FIRST_GRACE_MS = 5000;

/**
 * Says when the live view is not receiving updates: "Offline" while the browser has no
 * network, "Reconnecting…" while the socket retries. Opening a session does not flash it: a
 * first connection is given longer. A connection the server refused is not retried:
 * the banner says why at once, and how to go on.
 */
const BANNER =
  "flex flex-wrap items-center justify-center gap-2 border-b border-amber-500/40 bg-amber-500/10 px-4 py-1.5 text-xs text-amber-800 dark:text-amber-200";

export const ConnectionBanner: React.FC = () => {
  const connected = useMissionStore((s) => s.connected);
  const refusal = useMissionStore((s) => s.liveRefusal);
  const [everConnected, setEverConnected] = useState(false);
  const [visible, setVisible] = useState(false);
  const [online, setOnline] = useState(() => (typeof navigator === "undefined" ? true : navigator.onLine));

  useEffect(() => {
    const update = () => setOnline(navigator.onLine);
    window.addEventListener("online", update);
    window.addEventListener("offline", update);
    return () => {
      window.removeEventListener("online", update);
      window.removeEventListener("offline", update);
    };
  }, []);

  useEffect(() => {
    if (connected) {
      setEverConnected(true);
      setVisible(false);
      return;
    }
    const timer = setTimeout(() => setVisible(true), everConnected ? GRACE_MS : FIRST_GRACE_MS);
    return () => clearTimeout(timer);
  }, [connected, everConnected]);

  if (refusal) {
    return (
      <div role="alert" data-testid="connection-refused" className={BANNER}>
        <LogIn className="h-3.5 w-3.5" aria-hidden="true" />
        {refusal === "signed_out" && (
          <>
            You are signed out, so this page is no longer up to date.
            <a href={signInUrl()} className="font-semibold underline">
              Sign in again
            </a>
          </>
        )}
        {refusal === "no_access" && "You no longer have access to this conversation: ask its owner to share it again."}
        {refusal === "missing" && "This conversation was deleted. What you see is the last this page received."}
      </div>
    );
  }
  if (!visible) return null;
  return (
    <div
      role="status"
      aria-live="polite"
      data-testid="connection-banner"
      className={BANNER}
    >
      {online ? (
        <>
          <RefreshCw className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />
          Reconnecting… live updates are paused and will resume where they stopped.
        </>
      ) : (
        <>
          <WifiOff className="h-3.5 w-3.5" aria-hidden="true" />
          Offline: live updates resume when the network is back.
        </>
      )}
    </div>
  );
};
