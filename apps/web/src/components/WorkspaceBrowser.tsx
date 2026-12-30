"use client";

import React, { useCallback, useEffect, useRef, useState } from "react";
import dynamic from "next/dynamic";
import "../lib/monaco";
import { useMonacoTheme } from "../lib/theme";
import { ChevronDown, ChevronRight, File, Folder, Save } from "lucide-react";
import { useMissionStore } from "../lib/store";
import { useKept } from "../lib/useKept";
import { useUnsavedGuard } from "../lib/useUnsavedGuard";
import { UNREACHABLE } from "../lib/useLoad";
import { detailOf } from "../lib/responseDetail";

const Editor = dynamic(() => import("@monaco-editor/react").then((m) => m.default), {
  ssr: false,
  loading: () => (
    <div className="h-full flex items-center justify-center text-xs text-muted-foreground">
      Loading editor…
    </div>
  ),
});

interface Entry {
  name: string;
  path: string;
  is_dir: boolean;
  size_bytes: number;
}

const LANGUAGES: Record<string, string> = {
  py: "python", ts: "typescript", tsx: "typescript", js: "javascript", jsx: "javascript",
  json: "json", md: "markdown", yml: "yaml", yaml: "yaml", sh: "shell", go: "go",
  rs: "rust", html: "html", css: "css", toml: "ini", sql: "sql",
};

const IMAGE_EXTENSION = /\.(png|jpe?g|gif|webp|svg|ico)$/i;

const languageOf = (path: string) => LANGUAGES[path.split(".").pop()?.toLowerCase() ?? ""] ?? "plaintext";

const TreeLevel: React.FC<{
  sessionId: string;
  directory: string;
  depth: number;
  selected: string | null;
  onSelect: (path: string) => void;
  onError: (message: string) => void;
}> = ({ sessionId, directory, depth, selected, onSelect, onError }) => {
  const [entries, setEntries] = useState<Entry[] | null>(null);
  const [truncated, setTruncated] = useState(false);
  const [open, setOpen] = useState<Record<string, boolean>>({});

  useEffect(() => {
    let cancelled = false;
    fetch(`/v1/sessions/${sessionId}/workspace/tree?path=${encodeURIComponent(directory)}`)
      .then(async (res) => {
        if (res.ok) return (await res.json()) as { entries: Entry[]; truncated: boolean };
        const body = await res.json().catch(() => ({}));
        throw new Error(typeof body.detail === "string" ? body.detail : `HTTP ${res.status}`);
      })
      .then((found) => {
        if (cancelled) return;
        setEntries(found.entries);
        setTruncated(found.truncated);
      })
      .catch((err: Error) => !cancelled && onError(err.message));
    return () => {
      cancelled = true;
    };
  }, [sessionId, directory, onError]);

  if (entries === null) return null;
  return (
    <>
      <ul role={depth === 0 ? "tree" : "group"}>
        {entries.map((entry) => (
          <li key={entry.path} role="treeitem" aria-expanded={entry.is_dir ? !!open[entry.path] : undefined}
            aria-selected={selected === entry.path}
          >
            <button
              type="button"
              data-testid={entry.is_dir ? "ws-folder" : "ws-file"}
              onClick={() =>
                entry.is_dir
                  ? setOpen({ ...open, [entry.path]: !open[entry.path] })
                  : onSelect(entry.path)
              }
              style={{ paddingLeft: 8 + depth * 12 }}
              className={`w-full flex items-center gap-1.5 py-0.5 text-left text-xs font-mono hover:bg-surface-elevated cursor-pointer ${
                selected === entry.path ? "bg-surface-elevated text-foreground" : "text-neutral-300"
              }`}
            >
              {entry.is_dir ? (
                open[entry.path] ? <ChevronDown className="w-3 h-3" /> : <ChevronRight className="w-3 h-3" />
              ) : (
                <span className="w-3" />
              )}
              {entry.is_dir ? <Folder className="w-3.5 h-3.5 text-brand" /> : <File className="w-3.5 h-3.5 text-neutral-500" />}
              <span className="truncate">{entry.name}</span>
            </button>
            {entry.is_dir && open[entry.path] && (
              <TreeLevel
                sessionId={sessionId}
                directory={entry.path}
                depth={depth + 1}
                selected={selected}
                onSelect={onSelect}
                onError={onError}
              />
            )}
          </li>
        ))}
      </ul>
      {truncated && (
        <p data-testid="ws-truncated" style={{ paddingLeft: 8 + depth * 12 }} className="py-0.5 pr-2 text-[11px] text-muted-foreground">
          This folder has too many entries to show them all.
        </p>
      )}
    </>
  );
};

interface OpenFile {
  path: string;
  content: string;
  /** As last read or saved, and the version the server gave it. */
  saved: string;
  version?: string;
}

/** Browse the session's workspace and edit files in place (what the agent sees, live). */
export const WorkspaceBrowser: React.FC = () => {
  const session = useMissionStore((s) => s.session);
  const sessionId = session && !session.is_draft ? session.session_id : null;
  if (!sessionId) {
    return <p className="p-3 text-xs text-muted-foreground">Start a session to browse its workspace.</p>;
  }
  // One conversation's open file is never shown, or saved, in another's workspace.
  return <SessionWorkspace key={sessionId} sessionId={sessionId} />;
};

const SessionWorkspace: React.FC<{ sessionId: string }> = ({ sessionId }) => {
  const monacoTheme = useMonacoTheme();
  // Only a file with edits not yet saved is kept while the panel is away.
  const [kept, keep] = useKept<OpenFile | null>(`file:${sessionId}`, null);
  const [file, setFile] = useState<OpenFile | null>(kept);
  const [imagePath, setImagePath] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const [stale, setStale] = useState(false);
  const selected = imagePath ?? file?.path ?? null;
  const dirty = !!file && file.content !== file.saved;
  const guard = useUnsavedGuard(dirty, { links: false });
  // What the editor holds now, for a reply that arrives after more was typed.
  const latest = useRef(file);
  const show = useCallback(
    (next: OpenFile | null) => {
      latest.current = next;
      setFile(next);
      keep(next && next.content !== next.saved ? next : null);
    },
    [keep],
  );
  const [treeKey, setTreeKey] = useState(0);
  const onError = useCallback((text: string) => setMessage(text), []);

  const open = async (path: string, discard = false) => {
    // Choosing the open file again reads it again, unless that would drop an edit.
    if (path === selected && dirty && !discard) return;
    if (dirty && !discard && !(await guard.leave())) return;
    setMessage(null);
    setStale(false);
    if (IMAGE_EXTENSION.test(path)) {
      show(null);
      setImagePath(path);
      return;
    }
    const before = latest.current?.content;
    const res = await fetch(`/v1/sessions/${sessionId}/workspace/file?path=${encodeURIComponent(path)}`).catch(() => null);
    if (!res?.ok) {
      setMessage(res ? await detailOf(res, `HTTP ${res.status}`) : UNREACHABLE);
      return;
    }
    const found = await res.json();
    const now = latest.current;
    if (now && now.content !== now.saved && now.content !== before) return;
    setImagePath(null);
    show({ path, content: found.content, saved: found.content, version: found.version });
  };

  /** `over` replaces what changed on the server since it was read. */
  const save = async (over = false) => {
    if (!file) return;
    const res = await fetch(`/v1/sessions/${sessionId}/workspace/file`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ path: file.path, content: file.content, base_version: over ? null : file.version }),
    }).catch(() => null);
    const version: string | undefined = res?.ok ? (await res.json()).version : undefined;
    const now = latest.current;
    if (now?.path !== file.path) return;
    setStale(res?.status === 409);
    if (res?.ok) {
      show({ ...now, saved: file.content, version });
      setMessage("Saved.");
    } else {
      setMessage(res ? await detailOf(res, `Save failed (HTTP ${res.status}).`) : UNREACHABLE);
    }
  };

  return (
    <div data-testid="workspace-browser" className="h-full flex min-h-0">
      {guard.dialog}
      <div className="w-44 shrink-0 overflow-y-auto border-r border-border py-1">
        <button
          type="button"
          onClick={() => setTreeKey(treeKey + 1)}
          className="w-full px-2 pb-1 text-left text-[11px] font-mono uppercase text-neutral-500 hover:text-foreground cursor-pointer"
        >
          Refresh
        </button>
        <TreeLevel
          key={treeKey}
          sessionId={sessionId}
          directory="/workspace"
          depth={0}
          selected={selected}
          onSelect={(path) => void open(path)}
          onError={onError}
        />
      </div>
      <div className="flex-1 min-w-0 flex flex-col">
        <div className="flex items-center justify-between gap-2 px-2 py-1 border-b border-border text-xs font-mono">
          <span className="truncate text-neutral-300" data-testid="ws-current">
            {selected ?? "Select a file"}
            {dirty ? " •" : ""}
          </span>
          <div className="flex items-center gap-2">
            {message && <span role="status" className="truncate text-sky-800 dark:text-sky-300">{message}</span>}
            <button
              type="button"
              data-testid="ws-save"
              disabled={!dirty}
              onClick={() => void save()}
              className="inline-flex items-center gap-1 px-2 py-0.5 rounded border border-border hover:bg-surface-elevated disabled:opacity-40 cursor-pointer"
            >
              <Save className="w-3 h-3" /> Save
            </button>
          </div>
        </div>
        {stale && file && (
          <div role="alert" data-testid="ws-conflict" className="flex flex-wrap items-center gap-2 border-b border-border bg-amber-500/10 px-2 py-1.5 text-xs text-foreground">
            <span className="min-w-0 flex-1">Saving would replace what changed since you opened this file.</span>
            <button type="button" data-testid="ws-reload" onClick={() => void open(file.path, true)} className="rounded border border-border px-2 py-0.5 hover:bg-surface-elevated">
              Discard mine and reload
            </button>
            <button type="button" data-testid="ws-overwrite" onClick={() => void save(true)} className="rounded border border-border px-2 py-0.5 hover:bg-surface-elevated">
              Replace with mine
            </button>
          </div>
        )}
        <div className="flex-1 min-h-0">
          {imagePath && (
            // eslint-disable-next-line @next/next/no-img-element
            <img
              data-testid="ws-image"
              alt={imagePath}
              src={`/v1/sessions/${sessionId}/workspace/raw?path=${encodeURIComponent(imagePath)}`}
              className="max-w-full max-h-full object-contain m-auto"
            />
          )}
          {file && !imagePath && (
            <Editor
              path={file.path}
              language={languageOf(file.path)}
              theme={monacoTheme}
              value={file.content}
              onChange={(value) => show({ ...file, content: value ?? "" })}
              options={{ minimap: { enabled: false }, fontSize: 12, scrollBeyondLastLine: false }}
            />
          )}
        </div>
      </div>
    </div>
  );
};
