"use client";

import React, { useCallback, useEffect, useState } from "react";
import { AlertCircle, CheckCircle2, MessagesSquare } from "lucide-react";
import { SettingsPage } from "../../../components/settings/SettingsPage";
import { SchemaSettingsForm } from "../../../components/settings/SchemaSettingsForm";
import { OrgScopeSection } from "../../../components/settings/ScopedSettingsSection";
import { Button } from "../../../components/ui/Button";
import { useAccess } from "../../../lib/access";

interface ChatAccount {
  platform: string;
  label: string;
  linked: boolean;
  user_name: string;
}

interface LinkCode {
  code: string;
  expires_at: number;
}

// While a code is shown, the message that uses it arrives in the chat, not here.
const CHECK_EVERY_MS = 3000;

async function refusal(res: Response): Promise<string> {
  const body = await res.json().catch(() => ({}));
  return typeof body.detail === "string" ? body.detail : `HTTP ${res.status}`;
}

/** Who the person is on Microsoft Teams, Mattermost and Discord: linked, the bot works as them there. */
export default function ChatAccountsPage() {
  const { isAdmin } = useAccess();
  const [agents, setAgents] = useState<{ value: string; label: string }[]>([]);
  const [accounts, setAccounts] = useState<ChatAccount[] | null>(null);
  const [code, setCode] = useState<LinkCode | null>(null);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async () => {
    const res = await fetch("/v1/chat/accounts");
    if (!res.ok) {
      setError(await refusal(res));
      return;
    }
    const found = ((await res.json()) as { accounts: ChatAccount[] }).accounts;
    setAccounts((before) => {
      // The code was used: an account is linked that was not.
      const was = new Set((before ?? []).filter((a) => a.linked).map((a) => a.platform));
      if (before && found.some((a) => a.linked && !was.has(a.platform))) setCode(null);
      return found;
    });
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  useEffect(() => {
    if (!isAdmin) return;
    fetch("/v1/agents")
      .then((res) => (res.ok ? res.json() : []))
      .then((found: { id: string; name: string }[]) => setAgents(found.map((a) => ({ value: a.id, label: a.name }))))
      .catch(() => {});
  }, [isAdmin]);

  useEffect(() => {
    if (!code) return;
    const timer = setInterval(() => {
      if (Date.now() / 1000 > code.expires_at) setCode(null);
      else void load();
    }, CHECK_EVERY_MS);
    return () => clearInterval(timer);
  }, [code, load]);

  const makeCode = async () => {
    setError(null);
    const res = await fetch("/v1/chat/link-codes", { method: "POST" });
    if (res.ok) setCode((await res.json()) as LinkCode);
    else setError(await refusal(res));
  };

  const unlink = async (platform: string) => {
    setError(null);
    const res = await fetch(`/v1/chat/accounts/${platform}`, { method: "DELETE" });
    if (!res.ok) setError(await refusal(res));
    await load();
  };

  return (
    <SettingsPage
      section="You"
      title="Chat accounts"
      description="Link who you are on Microsoft Teams, Mattermost or Discord, so the bot works for you there as your own account. Slack has its own page."
      icon={<MessagesSquare className="h-5 w-5" aria-hidden="true" />}
    >
      <div className="space-y-4">
        {error && (
          <p role="alert" className="flex items-center gap-2 text-xs text-rose-600 dark:text-rose-400">
            <AlertCircle className="h-4 w-4" aria-hidden="true" /> {error}
          </p>
        )}
        {accounts?.length === 0 && (
          <p className="text-xs text-muted-foreground" data-testid="chat-none">
            No chat platform is connected for your organization. Whoever operates this deployment can connect one.
          </p>
        )}
        {accounts?.map((account) => (
          <section
            key={account.platform}
            className="flex items-center justify-between gap-3 rounded-lg border border-border bg-surface-card p-4"
            data-testid={`chat-account-${account.platform}`}
          >
            <div className="space-y-1">
              <h3 className="text-xs font-semibold text-foreground">{account.label}</h3>
              {account.linked ? (
                <p className="flex items-center gap-2 text-xs text-foreground">
                  <CheckCircle2 className="h-4 w-4 text-emerald-500" aria-hidden="true" /> Linked as {account.user_name}
                </p>
              ) : (
                <p className="text-xs text-muted-foreground">
                  Not linked: the bot cannot push or open pull requests for you there.
                </p>
              )}
            </div>
            {account.linked && (
              <Button variant="secondary" onClick={() => unlink(account.platform)}>
                Unlink
              </Button>
            )}
          </section>
        ))}
        {accounts?.some((account) => !account.linked) && (
          <section className="space-y-3 rounded-lg border border-border bg-surface-card p-4" aria-label="Link an account">
            {code ? (
              <>
                <p className="text-xs text-foreground">Send this to the bot in a direct message, from the account to link:</p>
                <code className="block rounded-md bg-surface-elevated px-3 py-2 text-sm text-foreground" data-testid="chat-link-code">
                  connect {code.code}
                </code>
                <p className="text-xs text-muted-foreground">
                  It works once, for ten minutes. Whoever sends it is linked to you, so do not share it or post it in a channel.
                </p>
              </>
            ) : (
              <Button onClick={makeCode}>Make a link code</Button>
            )}
          </section>
        )}
        {isAdmin && (
          <OrgScopeSection
            title="Chat platforms"
            description="Which agent answers on Microsoft Teams, Mattermost and Discord, where, and for whom."
          >
            <SchemaSettingsForm domain="chat" mode="org" title="Organization policy" selectOptions={{ agent: agents }} />
          </OrgScopeSection>
        )}
      </div>
    </SettingsPage>
  );
}
