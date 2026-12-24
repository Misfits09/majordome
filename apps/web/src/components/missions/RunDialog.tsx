"use client";

import React, { useState } from "react";
import { Play } from "lucide-react";
import { Button } from "../ui/Button";
import { Field, Input, Textarea } from "../ui/Field";
import { Modal } from "../ui/Modal";
import type { Mission, RunCredentials } from "../../lib/missions";
import { useCallerServers } from "./callerServers";

export interface RunRequest {
  text?: string;
  credentials: RunCredentials;
}

/**
 * Asks whoever starts a run by hand for the credentials its MCP servers need. They go with this
 * one run: the platform deletes them when it ends, so a repeated run asks again.
 */
export const RunDialog: React.FC<{
  mission: Mission;
  /** A finished run is repeated: what it is about is already known. */
  again?: boolean;
  onStart: (request: RunRequest) => Promise<string | null>;
  onClose: () => void;
}> = ({ mission, again = false, onStart, onClose }) => {
  const known = useCallerServers();
  const [text, setText] = useState("");
  const [values, setValues] = useState<RunCredentials>({});
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const start = async (event: React.FormEvent) => {
    event.preventDefault();
    // A server left entirely empty is not given: the run works without it when it is optional.
    const credentials = Object.fromEntries(
      Object.entries(values)
        .map(([id, given]) => [id, Object.fromEntries(Object.entries(given).filter(([, value]) => value))] as const)
        .filter(([, given]) => Object.keys(given).length > 0),
    );
    setBusy(true);
    setError(null);
    const problem = await onStart({ ...(again ? {} : { text }), credentials });
    setBusy(false);
    if (problem) setError(problem);
    else onClose();
  };
  return (
    <Modal title={`${again ? "Run again" : "Run"} "${mission.name}"`} onClose={onClose} testId="mission-run-dialog" className="sm:max-w-xl">
      <form onSubmit={(e) => void start(e)} className="space-y-4">
        {!again && (
          <Field label="What this run is about (optional)">
            {(control) => <Textarea {...control} rows={2} data-testid="mission-run-text" value={text} onChange={(e) => setText(e.target.value)} />}
          </Field>
        )}
        {mission.caller_servers.map(({ server_id, required }) => {
          const server = known.find((s) => s.id === server_id);
          return (
            <fieldset key={server_id} className="space-y-2">
              <legend className="text-xs font-semibold text-foreground">
                {server?.name ?? server_id}
                {!required && " (optional)"}
              </legend>
              {(server?.caller_values ?? []).map((name) => (
                <Field key={name} label={name}>
                  {(control) => (
                    <Input
                      {...control}
                      type="password"
                      autoComplete="off"
                      required={required}
                      data-testid={`mission-run-credential-${name}`}
                      value={values[server_id]?.[name] ?? ""}
                      onChange={(e) => setValues((v) => ({ ...v, [server_id]: { ...v[server_id], [name]: e.target.value } }))}
                    />
                  )}
                </Field>
              ))}
            </fieldset>
          );
        })}
        <p className="text-xs text-neutral-600 dark:text-neutral-400">
          Used for this run only: encrypted while it lasts, then deleted. For a header, give the whole value: &quot;Bearer&quot; and the token, for example.
        </p>
        {error && (
          <p role="alert" data-testid="mission-run-problem" className="text-sm text-rose-600 dark:text-rose-400">
            {error}
          </p>
        )}
        <div className="flex justify-end gap-2">
          <Button variant="ghost" onClick={onClose}>
            Cancel
          </Button>
          <Button type="submit" variant="primary" data-testid="mission-run-start" disabled={busy}>
            <Play className="h-3.5 w-3.5" aria-hidden="true" /> Start the run
          </Button>
        </div>
      </form>
    </Modal>
  );
};
