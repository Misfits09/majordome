"use client";

import React, { useState } from "react";
import { sendJson } from "../lib/external-sources";
import { Button } from "./ui/Button";
import { Field, Input } from "./ui/Field";

export interface Invitation {
  organization: string;
  email: string;
  role: string;
  expires_at: number;
  has_account: boolean;
  can_set_password: boolean;
}

/** The name and password of a person who has no account: the invitation makes it. */
export function InviteSignUp({ token }: { token: string }) {
  const [name, setName] = useState("");
  const [password, setPassword] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const submit = async (event: React.FormEvent) => {
    event.preventDefault();
    setBusy(true);
    setError(null);
    try {
      await sendJson("/api/auth/invitations/accept", "POST", { token, name, password });
      window.location.assign("/chat/draft");
    } catch (err) {
      setError(err instanceof Error ? err.message : "The invitation could not be used.");
      setBusy(false);
    }
  };

  return (
    <form onSubmit={submit} className="space-y-3" data-testid="invite-sign-up">
      <Field label="Your name">
        {(control) => (
          <Input {...control} required maxLength={255} autoComplete="name" value={name} onChange={(e) => setName(e.target.value)} />
        )}
      </Field>
      <Field label="Password" hint="At least 12 characters. A long passphrase is better than a short complex password.">
        {(control) => (
          <Input
            {...control}
            type="password"
            required
            minLength={12}
            autoComplete="new-password"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
          />
        )}
      </Field>
      {error && (
        <p role="alert" className="text-sm text-rose-600 dark:text-rose-400">
          {error}
        </p>
      )}
      <Button type="submit" variant="primary" fullWidth disabled={busy}>
        {busy ? "Joining…" : "Create my account and join"}
      </Button>
    </form>
  );
}
