"use client";

import { askToLeave } from "../../../lib/useUnsavedGuard";
import React, { useState } from "react";
import { AlertCircle, CheckCircle2, Code2, GitBranch, Paperclip, Sparkles } from "lucide-react";
import { useConfirm } from "../../../components/ui/ConfirmDialog";
import { Disclosure } from "../../../components/ui/Disclosure";
import { SettingsPage } from "../../../components/settings/SettingsPage";
import { StarterSkillsPanel } from "../../../components/settings/StarterSkillsPanel";
import { useMoveConfirmation } from "../../../components/settings/Owner";
import { ResourceBrowser } from "../../../components/settings/resources/ResourceBrowser";
import { SkillEditor } from "../../../components/skills/SkillEditor";
import { Badge } from "../../../components/ui/Badge";
import { useOwnedSections } from "../../../lib/useOwnedSections";
import { canManageOwner, ownerKey } from "../../../lib/ownership";
import type { CustomSkillConfig } from "../../../types/mission";
import { getJson, useLoad } from "../../../lib/useLoad";

/** What the right pane shows: a stored skill, a new one, or nothing yet. */
type Selection = { kind: "skill"; id: string } | { kind: "new"; seq: number } | null;

const listSkills = () => getJson<CustomSkillConfig[]>("/v1/skills");
const NONE: CustomSkillConfig[] = [];

export default function SkillsSettingsPage() {
  const [confirm, confirmDialog] = useConfirm();
  const [confirmMove, moveDialog] = useMoveConfirmation();
  const { data, error: loadError, reload: fetchSkills, setData: setSkills } = useLoad(listSkills);
  const skills = data ?? NONE;
  const [selection, setSelection] = useState<Selection>(null);
  const [errorBanner, setErrorBanner] = useState<string | null>(null);
  const [successBanner, setSuccessBanner] = useState<React.ReactNode>(null);


  const sections = useOwnedSections(skills);
  const { access, teams } = sections;

  const flash = (message: React.ReactNode, ms = 4000) => {
    setErrorBanner(null);
    setSuccessBanner(message);
    setTimeout(() => setSuccessBanner(null), ms);
  };
  const fail = (message: string) => {
    setSuccessBanner(null);
    setErrorBanner(message);
    setTimeout(() => setErrorBanner(null), 6000);
  };

  const selected = selection?.kind === "skill" ? (skills.find((s) => s.id === selection.id) ?? null) : null;

  const handleDelete = async (skill: CustomSkillConfig) => {
    const name = skill.title || skill.name || "this skill";
    if (!(await confirm({ title: `Delete the skill “${name}”?`, message: "Agents can no longer load it.", confirmLabel: "Delete", tone: "danger" }))) return;
    const res = await fetch(`/v1/skills/${encodeURIComponent(skill.id)}`, { method: "DELETE" });
    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      fail(typeof err.detail === "string" ? err.detail : "The skill was not deleted.");
      return;
    }
    setSkills((prev) => prev.filter((s) => s.id !== skill.id));
    setSelection(null);
    flash(`Deleted skill '${name}'`, 3000);
  };

  const editor =
    selection === null ? (
      <div className="flex h-full min-h-48 flex-col items-center justify-center gap-2 text-center text-xs text-muted-foreground" data-testid="skill-detail-empty">
        <Code2 className="h-6 w-6 text-neutral-500" aria-hidden="true" />
        <p>Choose a skill to read or edit it, or create one: write it, upload a SKILL.md or a zipped skill folder, or import it from a source.</p>
      </div>
    ) : (
      <SkillEditor
        key={selection.kind === "skill" ? selection.id : `new-${selection.seq}`}
        skill={selected}
        canManage={selected ? canManageOwner(access, teams, ownerKey(selected)) : sections.creatable.length > 0}
        owners={sections.creatable}
        startOwner={sections.startOwner ?? "me"}
        confirmMove={confirmMove}
        onSaved={(saved, message) => {
          setSkills((prev) => [...prev.filter((s) => s.id !== saved.id), saved]);
          setSelection({ kind: "skill", id: saved.id });
          flash(message);
        }}
        onDeleted={(skill) => void handleDelete(skill)}
        onImportedFromSource={(names) => {
          setSelection(null);
          void fetchSkills();
          flash(`Imported ${names.length === 1 ? `skill '${names[0]}'` : `${names.length} skills`}`);
        }}
        onProposed={(message) => {
          setSelection(null);
          flash(message, 8000);
        }}
        onError={fail}
      />
    );

  return (
    <SettingsPage
      section="Build"
      wide
      title="Skills"
      icon={<Code2 className="h-5 w-5" aria-hidden="true" />}
      description="Instructions and the files they use, which agents load when a task calls for them: yours, your teams' and the organization's."
    >
      {confirmDialog}
      {moveDialog}

      {errorBanner && (
        <div role="alert" className="flex items-center gap-2 rounded-lg border border-rose-800/60 bg-rose-950/60 p-3 text-xs text-rose-400">
          <AlertCircle className="h-4 w-4 shrink-0" aria-hidden="true" />
          <span>{errorBanner}</span>
        </div>
      )}
      {successBanner && (
        <div role="status" className="flex items-center gap-2 rounded-lg border border-emerald-800/60 bg-emerald-950/60 p-3 text-xs text-emerald-400">
          <CheckCircle2 className="h-4 w-4 shrink-0" aria-hidden="true" />
          <span>{successBanner}</span>
        </div>
      )}

      <ResourceBrowser<CustomSkillConfig>
        noun={{ one: "skill", many: "skills" }}
        items={skills}
        idOf={(skill) => skill.id}
        rowOf={(skill) => {
          const fileCount = skill.files?.length ?? 0;
          return {
            title: skill.title || skill.name || "Untitled skill",
            subtitle: skill.description,
            enabled: skill.is_active !== false,
            badges: (
              <>
                {skill.source && (
                  <Badge tone={skill.source.status === "synced" ? "info" : "warning"} data-testid="skill-source-badge" title={`From ${skill.source.repository}`}>
                    <GitBranch className="h-3 w-3" aria-hidden="true" />
                    {skill.source.name}
                    {skill.source.plugin ? ` · ${skill.source.plugin}` : ""}
                  </Badge>
                )}
                {fileCount > 0 && (
                  <Badge tone="neutral" shape="tag" data-testid="skill-file-count" title={`${fileCount} supporting file${fileCount === 1 ? "" : "s"}`}>
                    <Paperclip className="h-3 w-3" aria-hidden="true" />
                    {fileCount}
                  </Badge>
                )}
              </>
            ),
          };
        }}
        searchTextOf={(skill) => [skill.name, skill.source?.repository, skill.source?.plugin, ...(skill.files ?? [])].join(" ")}
        selectedId={selection?.kind === "skill" ? selection.id : null}
        onSelect={(skill) =>
          (selection?.kind !== "skill" || selection.id !== skill.id) &&
          void askToLeave().then((agreed) => agreed && setSelection({ kind: "skill", id: skill.id }))
        }
        testIdPrefix="skill"
        status={data !== null ? undefined : loadError ? "failed" : "loading"}
        onRetry={() => void fetchSkills()}
        create={{
          label: "New skill",
          onClick: () => void askToLeave().then((agreed) => agreed && setSelection({ kind: "new", seq: Date.now() })),
          disabled: sections.creatable.length === 0,
        }}
        detail={editor}
      />

      <Disclosure
        testId="starter-skills-toggle"
        summary={
          <span className="flex items-center gap-1.5">
            <Sparkles className="h-3.5 w-3.5 text-brand" aria-hidden="true" />
            Starter skills shipped with the platform
          </span>
        }
      >
        <StarterSkillsPanel isAdmin={access.isAdmin} />
      </Disclosure>
    </SettingsPage>
  );
}
