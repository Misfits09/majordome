"use client";

import { useUnsavedGuard } from "../../lib/useUnsavedGuard";
import React, { useEffect, useRef, useState } from "react";
import { AlertCircle, Code2, FileArchive, Loader2, RotateCw, Trash2 } from "lucide-react";
import { Button } from "../ui/Button";
import { Field, Input, Textarea } from "../ui/Field";
import { CHECKBOX_CLASS } from "../ui/checkbox";
import { OwnerBadge, OwnerSelect } from "../settings/Owner";
import { SkillSourceBadge, SkillSourceNotice } from "./SkillSourceBadge";
import { SkillFilesPanel, type SkillFileDraft } from "./SkillFilesPanel";
import { SourceImportPanel } from "./SourceImportPanel";
import { SkillVersions } from "./SkillVersions";
import { ownerFields, ownerKey, type OwnerKey } from "../../lib/ownership";
import type { MoveTarget } from "../settings/MoveDialog";
import type { CustomSkillConfig } from "../../types/mission";

interface SkippedFile {
  path: string;
  reason: string;
}

/** What `POST /v1/skills/parse` reads from an uploaded SKILL.md or zipped skill folder. */
interface SkillDraft {
  name: string;
  description: string;
  body: string;
  files: SkillFileDraft[];
  skipped: SkippedFile[];
}

type FilesState = { kind: "loading" } | { kind: "loaded" } | { kind: "failed" };

interface Props {
  /** The skill being edited, or null for a new one. */
  skill: CustomSkillConfig | null;
  /** Whether the person may change it (a new skill: whether they may create one). */
  canManage: boolean;
  /** The owners the person may give it, and the one a new skill starts with. */
  owners: OwnerKey[];
  startOwner: OwnerKey;
  confirmMove: (name: string, from: OwnerKey, to: OwnerKey, target?: MoveTarget) => Promise<boolean>;
  onSaved: (skill: CustomSkillConfig, message: string) => void;
  onDeleted: (skill: CustomSkillConfig) => void;
  onImportedFromSource: (names: string[]) => void;
  onProposed: (message: React.ReactNode) => void;
  onError: (message: string) => void;
}

const OWNED_BY: Record<string, string> = { user: "your personal", team: "your team's", org: "the organization's" };

/** What the skill's name loads for the person, when another skill shares it. */
function sameName(skill: CustomSkillConfig | null): string {
  if (skill?.overridden_by) {
    return `For you, “${skill.name}” loads ${OWNED_BY[skill.overridden_by]} skill of the same name, not this one.`;
  }
  if (skill?.overrides?.length) {
    return `For you, this skill is used instead of ${skill.overrides.map((o) => OWNED_BY[o]).join(" and ")} skill of the same name.`;
  }
  return "";
}

async function detailOf(res: Response, fallback: string): Promise<string> {
  const body = await res.json().catch(() => ({}));
  return typeof body.detail === "string" ? body.detail : fallback;
}

/**
 * The editor of one skill, in the right pane of Settings → Skills. A new skill is written here,
 * filled from an upload (a SKILL.md, or a skill's folder as .zip/.skill, as Claude and Codex
 * package one) or imported from a connected source; a synchronised skill's change is proposed as
 * a pull request. Mounted again for each skill (keyed by its id), so no state crosses skills.
 */
export const SkillEditor: React.FC<Props> = ({
  skill,
  canManage,
  owners,
  startOwner,
  confirmMove,
  onSaved,
  onDeleted,
  onImportedFromSource,
  onProposed,
  onError,
}) => {
  const source = skill?.source ?? null;
  const storedOwner = skill ? ownerKey(skill) : null;
  const [mode, setMode] = useState<"write" | "source">("write");
  const [owner, setOwner] = useState<OwnerKey>(storedOwner ?? startOwner);
  const [title, setTitle] = useState(skill?.title || skill?.name || "");
  const [description, setDescription] = useState(skill?.description ?? "");
  const [body, setBody] = useState(skill?.body ?? "");
  const [active, setActive] = useState(skill?.is_active !== false);
  const [files, setFiles] = useState<SkillFileDraft[]>(
    source ? (source.files ?? []).map((path) => ({ path, content: "", executable: false })) : [],
  );
  // A skill's files are fetched for its editor; until they are here (or when they could not be
  // read) a save leaves them out, so it can never erase what the editor did not show.
  const [filesState, setFilesState] = useState<FilesState>(skill && !source && (skill.files?.length ?? 0) > 0 ? { kind: "loading" } : { kind: "loaded" });
  const [reload, setReload] = useState(0);
  const [skipped, setSkipped] = useState<SkippedFile[]>([]);
  const [importing, setImporting] = useState(false);
  const [saving, setSaving] = useState(false);
  const savingRef = useRef(false);
  const [touched, setTouched] = useState(false);
  const guard = useUnsavedGuard(touched);

  useEffect(() => {
    if (!skill || filesState.kind !== "loading") return;
    // The editor is mounted per skill; ``cancelled`` drops an answer that arrives after it left.
    let cancelled = false;
    void (async () => {
      try {
        const res = await fetch(`/v1/skills/${encodeURIComponent(skill.id)}/files`);
        if (!res.ok) throw new Error(String(res.status));
        const data: { path: string; content?: string; executable?: boolean }[] = await res.json();
        if (cancelled) return;
        setFiles(data.map((f) => ({ path: f.path, content: f.content ?? "", executable: !!f.executable })));
        setFilesState({ kind: "loaded" });
      } catch {
        if (!cancelled) setFilesState({ kind: "failed" });
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [skill, filesState.kind, reload]);

  const isNew = skill === null;
  const editable = canManage;

  const applyDraft = (draft: SkillDraft) => {
    setTouched(true);
    setTitle(draft.name);
    setDescription(draft.description);
    setBody(draft.body);
    setFiles(draft.files.map((f) => ({ path: f.path, content: f.content, executable: f.executable })));
    setSkipped(draft.skipped);
    setFilesState({ kind: "loaded" });
  };

  const importUpload = async (file: File | undefined) => {
    if (!file) return;
    setImporting(true);
    try {
      const form = new FormData();
      form.append("file", file);
      const res = await fetch("/v1/skills/parse", { method: "POST", body: form });
      if (!res.ok) throw new Error(await detailOf(res, `${file.name} could not be read as a skill.`));
      applyDraft(await res.json());
    } catch (err: unknown) {
      onError(err instanceof Error ? err.message : `${file.name} could not be read as a skill.`);
    } finally {
      setImporting(false);
    }
  };

  const propose = async (target: CustomSkillConfig) => {
    if (!source) return;
    const res = await fetch(`/v1/skills/${encodeURIComponent(target.id)}/change-request`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ title: title.trim(), description: description.trim(), body: body.trim() }),
    });
    if (!res.ok) throw new Error(await detailOf(res, "The pull request was not opened."));
    const change: { url: string; number: number } = await res.json();
    setTouched(false);
    onProposed(
      <span data-testid="skill-change-opened">
        Pull request opened on {source.repository}:{" "}
        <a href={change.url} target="_blank" rel="noreferrer" className="underline">
          #{change.number}
        </a>
        . The skill changes here once it is merged.
      </span>,
    );
  };

  const write = async () => {
    if (skill && storedOwner && !(await confirmMove(title.trim(), storedOwner, owner, { kind: "skill", id: skill.id }))) return;
    const payload = {
      ...(skill ? { id: skill.id } : {}),
      title: title.trim(),
      description: description.trim() || undefined,
      body: body.trim(),
      is_active: active,
      ...(filesState.kind === "loaded"
        ? { files: files.map((f) => ({ path: f.path.trim(), content: f.content, executable: f.executable })) }
        : {}),
      ...ownerFields(owner),
    };
    const res = await fetch("/v1/skills", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    if (!res.ok) throw new Error(await detailOf(res, "The skill was not saved."));
    const saved: CustomSkillConfig = await res.json();
    setTouched(false);
    onSaved(saved, `${skill ? "Updated" : "Created"} skill '${saved.title || saved.name}'`);
  };

  // A pull request or a skill takes a moment to come back: a second click meanwhile would open a
  // second, identical pull request. The ref guards the clicks that land before the re-render.
  const save = async () => {
    if (savingRef.current) return;
    if (!title.trim() || !body.trim()) {
      onError("A skill needs a title and instructions.");
      return;
    }
    savingRef.current = true;
    setSaving(true);
    try {
      if (skill && source) await propose(skill);
      else await write();
    } catch (err: unknown) {
      onError(err instanceof Error ? err.message : "The skill was not saved.");
    } finally {
      savingRef.current = false;
      setSaving(false);
    }
  };

  const remove = async () => {
    if (skill) onDeleted(skill);
  };

  // A synchronised skill's content is its repository's; its owner and activation are decided
  // here, and saved apart from the change being proposed.
  const saveSettings = async () => {
    if (!skill || savingRef.current) return;
    const name = skill.title || skill.name || "";
    if (storedOwner && !(await confirmMove(name, storedOwner, owner, { kind: "skill", id: skill.id }))) return;
    savingRef.current = true;
    setSaving(true);
    try {
      const res = await fetch("/v1/skills", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ id: skill.id, title: name, description: skill.description, body: skill.body, is_active: active, ...ownerFields(owner) }),
      });
      if (!res.ok) throw new Error(await detailOf(res, "The skill was not saved."));
      const saved: CustomSkillConfig = await res.json();
      setTouched(false);
      onSaved(saved, `Updated skill '${saved.title || saved.name}'`);
    } catch (err: unknown) {
      onError(err instanceof Error ? err.message : "The skill was not saved.");
    } finally {
      savingRef.current = false;
      setSaving(false);
    }
  };

  const restored = (saved: CustomSkillConfig) => {
    setTitle(saved.title || saved.name || "");
    setDescription(saved.description);
    setBody(saved.body);
    if (saved.source) {
      setFiles((saved.source.files ?? []).map((path) => ({ path, content: "", executable: false })));
    } else {
      setFilesState({ kind: "loading" });
      setReload((n) => n + 1);
    }
    setTouched(false);
    onSaved(saved, `Restored an earlier version of '${saved.title || saved.name}'`);
  };

  const activation = (
    <label className="flex items-center gap-2 text-[12px] text-foreground">
      <input
        type="checkbox"
        className={CHECKBOX_CLASS}
        checked={active}
        disabled={!editable}
        data-testid="skill-active"
        onChange={(e) => setActive(e.target.checked)}
      />
      On: agents may load it
    </label>
  );

  const heading = source ? "Propose a change" : isNew ? "New skill" : editable ? "Edit skill" : "Skill";

  return (
    <div className="space-y-4" data-testid="skill-form" onChange={() => editable && setTouched(true)}>
      {guard.dialog}
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border/60 pb-3">
        <div className="flex min-w-0 flex-wrap items-center gap-2">
          <Code2 className="h-4 w-4 text-brand" aria-hidden="true" />
          <h2 className="font-display text-sm font-semibold text-foreground" data-testid="skill-editor-title">
            {heading}
          </h2>
          {skill && <OwnerBadge owned={skill} />}
          {source && <SkillSourceBadge source={source} />}
        </div>
        {skill && editable && (
          <Button size="sm" variant="ghost" onClick={remove} data-testid="skill-delete" aria-label={`Delete ${skill.title || skill.name}`}>
            <Trash2 className="h-3.5 w-3.5" aria-hidden="true" /> Delete
          </Button>
        )}
      </div>

      {source && <SkillSourceNotice source={source} />}
      {sameName(skill) && (
        <p className="text-[12px] text-amber-700 dark:text-amber-400" data-testid="skill-same-name">
          {sameName(skill)}
        </p>
      )}
      {source && editable && (
        <div className="flex flex-wrap items-end justify-between gap-3 rounded-lg border border-border p-3">
          <OwnerSelect testId="skill-owner" value={owner} options={owners} onChange={setOwner} />
          {activation}
          <Button size="sm" variant="secondary" onClick={() => void saveSettings()} disabled={saving} data-testid="skill-settings-save">
            Save owner and activation
          </Button>
        </div>
      )}
      {source && (
        <p className="rounded-lg border border-cyan/30 bg-cyan/5 p-3 text-[12px] text-foreground" data-testid="skill-source-edit-note">
          This skill follows {source.repository} ({source.ref}). Your change is proposed as a pull request on the repository,
          opened with your linked GitHub account; the skill changes here once it is merged.
        </p>
      )}

      {isNew && (
        <div className="flex gap-1" role="group" aria-label="How to add the skill">
          <Button size="sm" variant={mode === "write" ? "primary" : "ghost"} aria-pressed={mode === "write"} data-testid="skill-mode-write" onClick={() => setMode("write")}>
            Write or upload
          </Button>
          <Button size="sm" variant={mode === "source" ? "primary" : "ghost"} aria-pressed={mode === "source"} data-testid="skill-mode-source" onClick={() => setMode("source")}>
            Import from source
          </Button>
        </div>
      )}

      {isNew && mode === "source" ? (
        <>
          <OwnerSelect testId="skill-owner" value={owner} options={owners} onChange={setOwner} />
          <SourceImportPanel key={owner} owner={owner} onImported={onImportedFromSource} />
        </>
      ) : (
        <>
          {isNew && (
            <div className="rounded-lg border border-dashed border-border p-3 text-[12px] text-muted-foreground">
              <label className="flex flex-wrap items-center gap-2">
                <FileArchive className="h-3.5 w-3.5 text-brand" aria-hidden="true" />
                <span>
                  Have a skill already? Upload its <code>SKILL.md</code>, or its folder as a <code>.zip</code> or <code>.skill</code>: the
                  form fills in for you to review.
                </span>
                <input
                  type="file"
                  accept=".md,.zip,.skill,text/markdown,application/zip"
                  data-testid="skill-import-file"
                  aria-label="Upload a SKILL.md, .zip or .skill"
                  disabled={importing}
                  onChange={(e) => {
                    void importUpload(e.target.files?.[0]);
                    e.target.value = "";
                  }}
                  className="text-[12px]"
                />
                {importing && <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />}
              </label>
              {skipped.length > 0 && (
                <div className="mt-2 text-amber-700 dark:text-amber-300" data-testid="skill-import-skipped">
                  Not carried ({skipped.length}): {skipped.map((s) => `${s.path} (${s.reason})`).join(", ")}. A skill here carries
                  text files only; keep the others in a repository connected as a source.
                </div>
              )}
            </div>
          )}

          {!source && <OwnerSelect testId="skill-owner" value={owner} options={owners} onChange={setOwner} disabled={!editable} />}

          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <Field label="Skill Title *">
              {(control) => (
                <Input {...control} placeholder="e.g. release-notes" value={title} onChange={(e) => setTitle(e.target.value)} readOnly={!editable} />
              )}
            </Field>
            <Field label="Short Description">
              {(control) => (
                <Input
                  {...control}
                  placeholder="When the agent should use this skill"
                  value={description}
                  onChange={(e) => setDescription(e.target.value)}
                  readOnly={!editable}
                />
              )}
            </Field>
          </div>

          <Field label="Skill Instructions / Prompt Body *">
            {(control) => (
              <Textarea
                {...control}
                rows={10}
                placeholder="Detailed Markdown instructions for the agent..."
                value={body}
                onChange={(e) => setBody(e.target.value)}
                readOnly={!editable}
                className="font-mono text-xs"
              />
            )}
          </Field>

          {filesState.kind === "loading" && (
            <p className="flex items-center gap-1.5 text-[12px] text-muted-foreground" role="status">
              <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" /> Loading the skill&apos;s files…
            </p>
          )}
          {filesState.kind === "failed" && (
            <p className="flex flex-wrap items-center gap-2 rounded-lg border border-rose-500/40 bg-rose-500/10 p-2 text-[12px] text-rose-700 dark:text-rose-300" role="alert" data-testid="skill-files-failed">
              <AlertCircle className="h-3.5 w-3.5" aria-hidden="true" />
              The skill&apos;s files could not be loaded; saving now keeps them as they are.
              <Button size="sm" variant="ghost" onClick={() => { setFilesState({ kind: "loading" }); setReload((n) => n + 1); }}>
                <RotateCw className="h-3.5 w-3.5" aria-hidden="true" /> Retry
              </Button>
            </p>
          )}
          {filesState.kind === "loaded" && (
            <SkillFilesPanel
              files={files}
              onChange={(next) => {
                setTouched(true);
                setFiles(next);
              }}
              readOnly={!!source || !editable}
            />
          )}

          {!source && activation}

          {editable && (
            <div className="flex items-center justify-end gap-2 border-t border-border/60 pt-3">
              <Button size="sm" variant="primary" onClick={save} disabled={saving} aria-busy={saving} data-testid="skill-save">
                {saving && <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />}
                {source ? (saving ? "Opening pull request…" : "Propose change") : saving ? "Saving…" : "Save skill"}
              </Button>
            </div>
          )}
          {skill && (
            <SkillVersions
              skillId={skill.id}
              revision={`${skill.updated_at}:${skill.source?.commit ?? ""}`}
              canRestore={editable}
              onRestored={restored}
              onError={onError}
            />
          )}
        </>
      )}
    </div>
  );
};
