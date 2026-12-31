"use client";

import React from "react";
import { Trash2 } from "lucide-react";
import { useDelete } from "../../lib/useDelete";
import { LoadError } from "../ui/LoadError";
import { CHECK_TOOLS } from "../../lib/turn-summary";
import { getJson, useLoad } from "../../lib/useLoad";

interface Rule {
  id: string;
  scope: string;
  tool: string;
  command: string;
  repository: string;
  last_used_at: number | null;
}

const readRules = () => getJson<{ allowed_scopes: string[]; rules: Rule[] }>("/v1/approval-rules");

const coveredCalls = (rule: Rule) =>
  rule.command || (CHECK_TOOLS.has(rule.tool) ? `${rule.tool} with the project's own command` : `every ${rule.tool} call`);

/** The approvals you chose to remember for a repository, each revocable. */
export const RememberedApprovalsPanel: React.FC = () => {
  const deletion = useDelete();

  const { data, error: loadError, reload: load } = useLoad(readRules);
  const rules = data?.rules ?? null;
  const allowed = data?.allowed_scopes ?? [];

  const revoke = async (rule: Rule) => {
    const done = await deletion.remove({
      title: "Revoke this approval?",
      message: `The agent asks again before ${rule.command ? `running “${rule.command}”` : `using ${rule.tool}`} in ${rule.repository}.`,
      confirmLabel: "Revoke",
      url: `/v1/approval-rules/${rule.id}`,
    });
    if (done) await load();
  };

  return (
    <section className="space-y-2" data-testid="remembered-approvals">
      <h2 className="font-display text-base font-semibold text-foreground">Remembered approvals</h2>
      {data && (
        <p className="text-xs text-neutral-600 dark:text-neutral-400">
          {allowed.includes("repository")
            ? "Commands you allowed for good in a repository. Approvals remembered for one session are listed and revoked beside its permission mode."
            : "Your organization does not let approvals be remembered for a repository."}
        </p>
      )}
      {deletion.ui}
      <LoadError what="the remembered approvals" error={loadError} onRetry={() => void load()} />
      {rules && rules.length > 0 && (
        <ul className="divide-y divide-border rounded-lg border border-border text-xs">
          {rules.map((rule) => (
            <li key={rule.id} className="flex items-center gap-3 px-3 py-2">
              <span className="font-mono text-foreground">{coveredCalls(rule)}</span>
              <span className="text-neutral-600 dark:text-neutral-400">{rule.repository}</span>
              <button
                type="button"
                aria-label={`Revoke ${rule.command || rule.tool} in ${rule.repository}`}
                onClick={() => void revoke(rule)}
                className="ml-auto rounded p-1 text-neutral-600 hover:bg-surface-elevated dark:text-neutral-400"
              >
                <Trash2 className="h-3.5 w-3.5" aria-hidden="true" />
              </button>
            </li>
          ))}
        </ul>
      )}
      {rules && rules.length === 0 && <p className="text-xs text-neutral-600 dark:text-neutral-400">None.</p>}
    </section>
  );
};
