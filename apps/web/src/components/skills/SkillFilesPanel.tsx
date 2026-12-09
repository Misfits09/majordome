"use client";

import React from "react";
import { FilePlus2, Paperclip, Trash2, Upload } from "lucide-react";
import { Button } from "../ui/Button";
import { CHECKBOX_CLASS } from "../ui/checkbox";

/** One file a skill carries, as the editor holds it before the save. */
export interface SkillFileDraft {
  path: string;
  content: string;
  executable: boolean;
}

interface Props {
  files: SkillFileDraft[];
  /** Absent in a read-only panel: the files of a synchronised skill come from its repository. */
  onChange?: (files: SkillFileDraft[]) => void;
  readOnly?: boolean;
}

// The API enforces every bound (and says which one a save broke); this one only spares the page
// from reading a large file into a text box.
const MAX_FILE_BYTES = 1_000_000;

function replaceAt(files: SkillFileDraft[], index: number, next: SkillFileDraft): SkillFileDraft[] {
  return files.map((file, at) => (at === index ? next : file));
}

/**
 * The supporting files of a skill: one row per file (its path, its text, whether it is
 * executable), and the ways to add one. A skill of a source lists its paths and nothing else.
 */
export const SkillFilesPanel: React.FC<Props> = ({ files, onChange, readOnly = false }) => {
  const [localError, setLocalError] = React.useState<string | null>(null);

  const update = (next: SkillFileDraft[]) => {
    setLocalError(null);
    onChange?.(next);
  };

  const addFile = () => update([...files, { path: "", content: "", executable: false }]);

  const read = async (file: File): Promise<SkillFileDraft | string> => {
    if (file.size > MAX_FILE_BYTES) return `${file.name} is ${file.size.toLocaleString()} bytes: a file carries at most 1 MB of text.`;
    try {
      const content = await file.text();
      if (content.includes("\u0000")) return `${file.name} is not text: only UTF-8 text files are accepted.`;
      return { path: file.name, content, executable: content.startsWith("#!") };
    } catch {
      return `${file.name} was not read.`;
    }
  };

  const uploadFiles = async (picked: File[]) => {
    const outcomes = await Promise.all(picked.map(read));
    const added = outcomes.filter((o): o is SkillFileDraft => typeof o !== "string");
    const refused = outcomes.filter((o): o is string => typeof o === "string");
    if (added.length > 0) update([...files, ...added]);
    setLocalError(refused.length > 0 ? refused.join(" ") : null);
  };

  return (
    <div className="space-y-2" data-testid="skill-files-panel">
      <div className="flex items-center justify-between">
        <span className="text-[11px] font-semibold text-muted-foreground flex items-center gap-1.5">
          <Paperclip className="w-3 h-3 text-brand" aria-hidden="true" />
          Supporting files
          <span className="font-normal">
            {files.length > 0 ? `(${files.length})` : "(none)"}
          </span>
        </span>
        {!readOnly && (
          <div className="flex items-center gap-2">
            <Button size="sm" variant="ghost" onClick={addFile} data-testid="skill-file-add">
              <FilePlus2 className="h-3.5 w-3.5" aria-hidden="true" />
              Add file
            </Button>
            <label className="inline-flex cursor-pointer items-center gap-1.5 rounded-md border border-surface-border px-2 py-1 text-[12px] text-muted-foreground hover:text-foreground">
              <Upload className="h-3.5 w-3.5" aria-hidden="true" />
              Upload text files
              <input
                type="file"
                accept="text/*,.md,.sh,.py,.json,.yaml,.yml,.txt,.csv,.toml,.sql"
                multiple
                data-testid="skill-file-upload"
                className="sr-only"
                onChange={(e) => {
                  void uploadFiles(Array.from(e.target.files ?? []));
                  e.target.value = "";
                }}
              />
            </label>
          </div>
        )}
      </div>

      {readOnly ? (
        files.length === 0 ? (
          <p className="text-[12px] text-muted-foreground" data-testid="skill-files-empty">
            This skill carries no file.
          </p>
        ) : (
          <ul className="space-y-1" data-testid="skill-files-readonly">
            {files.map((file, index) => (
              <li key={`${file.path}-${index}`} className="flex items-center gap-2 text-[12px] font-mono text-foreground">
                <Paperclip className="h-3 w-3 text-neutral-500" aria-hidden="true" />
                {file.path}
                {file.executable && <span className="text-muted-foreground">(executable)</span>}
              </li>
            ))}
          </ul>
        )
      ) : files.length === 0 ? (
        <p className="text-[12px] text-muted-foreground" data-testid="skill-files-empty">
          No supporting file. Add the scripts and references the instructions name; the agent finds
          them in the skill&apos;s folder.
        </p>
      ) : (
        <div className="space-y-2">
          {files.map((file, index) => (
            <div key={index} className="rounded-lg border border-border bg-surface p-2.5 space-y-2">
              <div className="flex items-center gap-2">
                <input
                  type="text"
                  value={file.path}
                  placeholder="references/refund-policy.md"
                  aria-label={`Path of file ${index + 1}`}
                  data-testid={`skill-file-path-${index}`}
                  onChange={(e) => update(replaceAt(files, index, { ...file, path: e.target.value }))}
                  className="flex-1 rounded-md border border-surface-border bg-surface px-2 py-1 font-mono text-[12px] text-foreground"
                />
                <label className="flex items-center gap-1.5 text-[11px] text-muted-foreground">
                  <input
                    type="checkbox"
                    className={CHECKBOX_CLASS}
                    checked={file.executable}
                    data-testid={`skill-file-executable-${index}`}
                    onChange={(e) =>
                      update(replaceAt(files, index, { ...file, executable: e.target.checked }))
                    }
                  />
                  executable
                </label>
                <button
                  type="button"
                  title={`Remove ${file.path || "this file"}`}
                  aria-label={`Remove ${file.path || `file ${index + 1}`}`}
                  data-testid={`skill-file-remove-${index}`}
                  onClick={() => update(files.filter((_, at) => at !== index))}
                  className="p-1 rounded-md text-neutral-500 hover:text-rose-400 hover:bg-rose-950/40"
                >
                  <Trash2 className="h-3.5 w-3.5" />
                </button>
              </div>
              <textarea
                value={file.content}
                rows={4}
                placeholder="The file's text. Paths in the instructions resolve in the skill's folder."
                aria-label={`Text of ${file.path || `file ${index + 1}`}`}
                data-testid={`skill-file-content-${index}`}
                onChange={(e) => update(replaceAt(files, index, { ...file, content: e.target.value }))}
                className="w-full rounded-md border border-surface-border bg-surface p-2 font-mono text-[12px] text-foreground"
              />
            </div>
          ))}
        </div>
      )}

      {localError && (
        <p className="text-[12px] text-rose-400" data-testid="skill-files-error">
          {localError}
        </p>
      )}
    </div>
  );
};
