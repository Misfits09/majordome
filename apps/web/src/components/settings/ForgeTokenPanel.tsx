"use client";

import React, { useCallback, useEffect, useState } from "react";
import { CheckCircle2, AlertCircle, Trash2 } from "lucide-react";
import { Button } from "../ui/Button";
import { Field, Input } from "../ui/Field";

interface ForgeStatus {
  linked: boolean;
  username: string;
  url: string;
}

export type ForgeKind = "gitlab" | "bitbucket";

const FORGES: Record<ForgeKind, { label: string; placeholder: string; scopes: string[]; needsEmail: boolean }> = {
  gitlab: { label: "GitLab", placeholder: "glpat-…", scopes: ["read_repository", "write_repository", "api"], needsEmail: false },
  bitbucket: {
    label: "Bitbucket",
    placeholder: "ATATT…",
    // Atlassian's own names; a write scope does not include reading.
    scopes: [
      "read:user:bitbucket",
      "read:repository:bitbucket",
      "write:repository:bitbucket",
      "read:pullrequest:bitbucket",
      "write:pullrequest:bitbucket",
      "read:pipeline:bitbucket",
      "write:pipeline:bitbucket",
    ],
    needsEmail: true,
  },
};

/** The person's access token on a forge besides GitHub: the agent clones, publishes and answers reviews with it. */
export const ForgeTokenPanel: React.FC<{ kind: ForgeKind }> = ({ kind }) => {
  const { label, placeholder, scopes, needsEmail } = FORGES[kind];
  const endpoint = `/v1/user/credentials/${kind}`;
  const [email, setEmail] = useState("");
  const [status, setStatus] = useState<ForgeStatus | null>(null);
  const [token, setToken] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async () => {
    try {
      const res = await fetch(endpoint);
      if (res.ok) setStatus(await res.json());
    } catch {
      // The rest of the page still works without this section.
    }
  }, [endpoint]);

  useEffect(() => {
    load();
  }, [load]);

  const save = async () => {
    setBusy(true);
    setError(null);
    try {
      const res = await fetch(endpoint, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ token, email }),
      });
      if (!res.ok) {
        const body = await res.json().catch(() => ({}));
        setError(typeof body.detail === "string" ? body.detail : `${label} did not accept this token.`);
        return;
      }
      setStatus(await res.json());
      setToken("");
    } finally {
      setBusy(false);
    }
  };

  const remove = async () => {
    setBusy(true);
    try {
      await fetch(endpoint, { method: "DELETE" });
      await load();
    } finally {
      setBusy(false);
    }
  };

  return (
    <section
      className="p-4 rounded-lg border border-border bg-surface-card space-y-3"
      aria-labelledby={`${kind}-token-title`}
      data-testid={`${kind}-token-panel`}
    >
      <h3 id={`${kind}-token-title`} className="text-xs font-semibold text-foreground">
        {label}
      </h3>
      <p className="text-xs text-muted-foreground">
        For repositories on {status?.url ?? label}: the agent clones them, publishes branches, opens pull or merge requests
        and answers their reviews with this token (scopes{" "}
        {scopes.map((scope, i) => (
          <React.Fragment key={scope}>
            {i > 0 && ", "}
            <code>{scope}</code>
          </React.Fragment>
        ))}
        ). The sandbox never receives it.
      </p>
      {status?.linked ? (
        <div className="flex items-center justify-between gap-3">
          <span className="flex items-center gap-2 text-xs text-foreground">
            <CheckCircle2 className="h-4 w-4 text-emerald-500" aria-hidden="true" />
            Token added{status.username ? ` for @${status.username}` : ""}
          </span>
          <Button variant="secondary" onClick={remove} disabled={busy} data-testid={`${kind}-token-remove`}>
            <Trash2 className="w-3.5 h-3.5" aria-hidden="true" /> Remove
          </Button>
        </div>
      ) : (
        <div className="flex items-end gap-2">
          {needsEmail && (
            <Field label="Atlassian e-mail" className="flex-1">
              {(control) => (
                <Input
                  {...control}
                  type="email"
                  autoComplete="off"
                  value={email}
                  onChange={(e) => setEmail(e.target.value)}
                  data-testid={`${kind}-token-email`}
                />
              )}
            </Field>
          )}
          <Field label={`${label} ${needsEmail ? "API" : "access"} token`} className="flex-1">
            {(control) => (
              <Input
                {...control}
                type="password"
                autoComplete="off"
                value={token}
                onChange={(e) => setToken(e.target.value)}
                placeholder={placeholder}
                data-testid={`${kind}-token-input`}
              />
            )}
          </Field>
          <Button onClick={save} disabled={busy || token.trim().length < 8 || (needsEmail && !email.includes("@"))} data-testid={`${kind}-token-save`}>
            Save
          </Button>
        </div>
      )}
      {error && (
        <p role="alert" className="flex items-center gap-2 text-xs text-rose-600 dark:text-rose-400">
          <AlertCircle className="w-4 h-4" aria-hidden="true" /> {error}
        </p>
      )}
    </section>
  );
};
