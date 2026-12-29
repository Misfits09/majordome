"use client";

import React, { useCallback, useEffect, useState } from "react";
import { History, RotateCcw } from "lucide-react";
import { Button } from "../ui/Button";
import { detailOf } from "../../lib/responseDetail";
import type { CustomSkillConfig } from "../../types/mission";

interface SkillVersion {
  id: string;
  body: string;
  files: string[];
  commit: string;
  cause: "sync" | "import" | "edit" | "proposal" | "restore";
  created_at: number;
}

const CAUSE: Record<SkillVersion["cause"], string> = {
  sync: "a synchronisation",
  import: "an import",
  edit: "an edit",
  proposal: "an approved proposal",
  restore: "a restore",
};

interface Props {
  skillId: string;
  /** Changes whenever the skill is saved, so the list is read again. */
  revision: string;
  canRestore: boolean;
  onRestored: (skill: CustomSkillConfig) => void;
  onError: (message: string) => void;
}

/** What the skill held before its last changes, each one click from being put back. */
export const SkillVersions: React.FC<Props> = ({ skillId, revision, canRestore, onRestored, onError }) => {
  const [versions, setVersions] = useState<SkillVersion[]>([]);
  const [busy, setBusy] = useState(false);
  const url = `/v1/skills/${encodeURIComponent(skillId)}/versions`;

  const load = useCallback(async () => {
    const res = await fetch(url);
    if (res.ok) setVersions((await res.json()) as SkillVersion[]);
  }, [url]);

  useEffect(() => {
    void load();
  }, [load, revision]);

  const restore = async (version: SkillVersion) => {
    setBusy(true);
    try {
      const res = await fetch(`${url}/${version.id}/restore`, { method: "POST" });
      if (!res.ok) throw new Error(await detailOf(res, "The version was not restored."));
      onRestored((await res.json()) as CustomSkillConfig);
      await load();
    } catch (err: unknown) {
      onError(err instanceof Error ? err.message : "The version was not restored.");
    } finally {
      setBusy(false);
    }
  };

  if (versions.length === 0) return null;
  return (
    <section aria-label="Earlier versions" data-testid="skill-versions" className="space-y-2 border-t border-border/60 pt-3">
      <h3 className="flex items-center gap-1.5 text-[12px] font-semibold text-foreground">
        <History className="h-3.5 w-3.5 text-brand" aria-hidden="true" /> Earlier versions
      </h3>
      <ul className="space-y-1.5">
        {versions.map((version) => (
          <li key={version.id} data-testid="skill-version" className="rounded-lg border border-border p-2 text-[12px]">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <span className="text-muted-foreground">
                Replaced by {CAUSE[version.cause]} on {new Date(version.created_at * 1000).toLocaleString()}
                {version.commit ? ` (from ${version.commit.slice(0, 7)})` : ""}
              </span>
              {canRestore && (
                <Button size="sm" variant="ghost" disabled={busy} data-testid="skill-version-restore" onClick={() => void restore(version)}>
                  <RotateCcw className="h-3.5 w-3.5" aria-hidden="true" /> Restore
                </Button>
              )}
            </div>
            <details>
              <summary className="cursor-pointer text-foreground">Instructions{version.files.length > 0 ? ` and ${version.files.length} file(s)` : ""}</summary>
              <pre className="mt-1 max-h-48 overflow-auto whitespace-pre-wrap font-mono text-xs text-foreground">{version.body}</pre>
              {version.files.length > 0 && <p className="mt-1 font-mono text-xs text-muted-foreground">{version.files.join(", ")}</p>}
            </details>
          </li>
        ))}
      </ul>
    </section>
  );
};
