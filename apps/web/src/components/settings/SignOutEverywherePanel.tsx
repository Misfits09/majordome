"use client";

import React, { useState } from "react";
import { MonitorX } from "lucide-react";
import { sendJson } from "../../lib/external-sources";
import { Button } from "../ui/Button";
import { useConfirm } from "../ui/ConfirmDialog";

/** Ends every sign-in of the person: a lost laptop, a browser left open somewhere. */
export function SignOutEverywherePanel() {
  const [confirm, dialog] = useConfirm();
  const [error, setError] = useState<string | null>(null);

  const signOut = async () => {
    const agreed = await confirm({
      title: "Sign out everywhere?",
      message: "Every browser you are signed in with is signed out, this one included. Your API tokens and runners keep working.",
      confirmLabel: "Sign out everywhere",
      tone: "danger",
    });
    if (!agreed) return;
    setError(null);
    try {
      await sendJson("/api/auth/logout-everywhere", "POST");
      window.location.assign("/login");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not sign you out.");
    }
  };

  return (
    <section className="space-y-3 rounded-xl border border-surface-border bg-surface-card p-6" data-testid="sign-out-everywhere">
      <h2 className="flex items-center gap-2 text-sm font-semibold text-foreground">
        <MonitorX className="h-4 w-4 text-brand" aria-hidden="true" />
        Your sign-ins
      </h2>
      <p className="text-xs text-neutral-600 dark:text-neutral-400">
        A sign-in lasts 30 days. End all of them if you lost a device or left a browser open.
      </p>
      <Button size="sm" onClick={() => void signOut()}>
        Sign out everywhere
      </Button>
      {error && (
        <p role="alert" className="text-xs text-rose-600 dark:text-rose-400">
          {error}
        </p>
      )}
      {dialog}
    </section>
  );
}
