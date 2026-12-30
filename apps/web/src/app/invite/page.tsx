"use client";

import React, { Suspense, useEffect, useState } from "react";
import { useSearchParams } from "next/navigation";
import { InviteSignUp, type Invitation } from "../../components/InviteSignUp";
import { useAuth } from "../../components/AuthProvider";
import { Button, buttonClass } from "../../components/ui/Button";
import { refreshAccess } from "../../lib/access";
import { detailOf } from "../../lib/responseDetail";
import { signInUrl } from "../../lib/return-path";

interface Joined {
  id: string;
  name: string;
  role: string;
}

const post = (url: string, body: unknown): Promise<Response> =>
  fetch(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });

/** What the link is for: `undefined` while it is read, a message when it does not work any more. */
function useInvitation(token: string): Invitation | string | undefined {
  const [found, setFound] = useState<Invitation | string>();
  useEffect(() => {
    if (!token) return;
    post("/api/auth/invitations/lookup", { token })
      .then(async (res) => setFound(res.ok ? await res.json() : await detailOf(res, "This invitation could not be read.")))
      .catch(() => setFound("The server does not answer. Reload the page to try again."));
  }, [token]);
  return found;
}

function AcceptInvite() {
  const token = useSearchParams().get("token") ?? "";
  const invitation = useInvitation(token);
  const { user, isLoading, logout } = useAuth();
  const [joined, setJoined] = useState<Joined | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const accept = async () => {
    setBusy(true);
    setError(null);
    const res = await post("/v1/invites/accept", { token }).catch(() => null);
    setBusy(false);
    if (res?.status === 401) window.location.assign(signInUrl());
    else if (!res?.ok) setError(res ? await detailOf(res, "This invitation could not be used.") : "The server does not answer.");
    else setJoined((await res.json()) as Joined);
  };

  const open = async () => {
    if (!joined) return;
    const res = await post("/v1/auth/switch-org", { org_id: joined.id });
    if (!res.ok) {
      setError(await detailOf(res, "Could not open the organization."));
      return;
    }
    await refreshAccess();
    window.location.assign("/chat/draft");
  };

  if (!token) return <p className="text-sm text-neutral-600 dark:text-neutral-400">This link has no invitation in it.</p>;
  if (joined) {
    return (
      <>
        <p role="status" className="text-sm text-foreground">
          You joined {joined.name} as {joined.role}.
        </p>
        <Button variant="primary" onClick={() => void open()}>
          Open {joined.name}
        </Button>
        <Problem text={error} />
      </>
    );
  }
  if (typeof invitation === "string") return <Problem text={invitation} />;
  if (!invitation || isLoading) return <p role="status" className="text-sm text-neutral-600 dark:text-neutral-400">Reading the invitation…</p>;
  return (
    <>
      <p className="text-sm text-neutral-600 dark:text-neutral-400">
        <strong className="font-semibold text-foreground">{invitation.email}</strong> is invited to{" "}
        <strong className="font-semibold text-foreground">{invitation.organization}</strong> on Majordome, as {invitation.role}.
      </p>
      {user ? (
        <div className="flex flex-wrap gap-2">
          <Button variant="primary" data-testid="invite-accept" disabled={busy} onClick={() => void accept()}>
            {busy ? "Joining…" : "Accept the invitation"}
          </Button>
          <Button onClick={() => void logout(signInUrl())}>Use another account</Button>
        </div>
      ) : (
        <>
          {invitation.can_set_password && <InviteSignUp token={token} />}
          <a href={signInUrl()} className={buttonClass(invitation.can_set_password ? "secondary" : "primary")}>
            {invitation.can_set_password ? "I have an account: sign in" : "Sign in to accept"}
          </a>
        </>
      )}
      <Problem text={error} />
    </>
  );
}

function Problem({ text }: { text: string | null }) {
  if (!text) return null;
  return (
    <p role="alert" className="text-sm text-rose-600 dark:text-rose-400">
      {text}
    </p>
  );
}

export default function InvitePage() {
  return (
    <main className="flex min-h-dvh items-center justify-center bg-surface-base p-6">
      <div className="w-full max-w-md space-y-4 rounded-xl border border-surface-border bg-surface-card p-6">
        <h1 className="font-display text-lg font-semibold text-foreground">Join an organization</h1>
        <Suspense fallback={null}>
          <AcceptInvite />
        </Suspense>
      </div>
    </main>
  );
}
