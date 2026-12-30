"use client";

import { useUnsavedGuard } from "../../../lib/useUnsavedGuard";
import React, { useCallback, useRef, useState } from "react";
import { Plus } from "lucide-react";
import { Modal } from "../../ui/Modal";
import type { McpRunnerStatus, McpServerConfig } from "../../../types/mission";
import { AuthStep } from "./form/AuthStep";
import { ConnectionStep } from "./form/ConnectionStep";
import { PresetStep } from "./form/PresetStep";
import { ToolsStep } from "./form/ToolsStep";
import { STEP_LABELS, useMcpServerForm, type McpServerFormState, type Step } from "./form/useMcpServerForm";
import { OwnerSelect } from "../Owner";
import type { OwnerKey } from "../../../lib/ownership";
import type { MoveTarget } from "../MoveDialog";

interface McpServerFormProps {
  owner: OwnerKey;
  /** The owners the person may register a server for. */
  owners: OwnerKey[];
  confirmMove?: (name: string, from: OwnerKey, to: OwnerKey, target?: MoveTarget) => Promise<boolean>;
  isAdmin: boolean;
  /** Whether command servers can run here; null while it is still being checked. */
  runner: McpRunnerStatus | null;
  onSaved: (server: McpServerConfig, message: string) => void;
  onCancel: () => void;
  /** Edit this registered server instead of registering a new one. */
  editing?: McpServerConfig;
}

const STEP_COMPONENTS: Record<Step, React.FC<{ form: McpServerFormState }>> = {
  preset: PresetStep,
  connection: ConnectionStep,
  auth: AuthStep,
  tools: ToolsStep,
};

function titleOf(owner: OwnerKey, editing?: McpServerConfig): string {
  if (editing) return `Edit ${editing.name}`;
  if (owner === "org") return "Register an organization MCP server";
  return owner === "me" ? "Register a personal MCP server" : "Register a team MCP server";
}

const StepList: React.FC<{ form: McpServerFormState }> = ({ form }) => (
  <ol aria-label="Steps" className="flex flex-wrap gap-2 text-[12px]">
    {form.steps.map((name, index) => (
      <li key={name}>
        <button
          type="button"
          data-testid={`mcp-step-${name}`}
          aria-current={form.step === name ? "step" : undefined}
          onClick={() => form.setStep(name)}
          className={`rounded-full border px-2 py-0.5 ${form.step === name ? "border-brand bg-brand/10 text-brand" : "border-border text-neutral-500"}`}
        >
          {index + 1}. {STEP_LABELS[name]}
        </button>
      </li>
    ))}
  </ol>
);

const Footer: React.FC<{ form: McpServerFormState; onCancel: () => void }> = ({ form, onCancel }) => {
  const { steps, stepIndex, editing, signsIn } = form;
  return (
    <div className="flex flex-wrap items-center justify-between gap-2 border-t border-border/60 pt-3">
      <span className="flex items-center gap-2">
        {stepIndex > 0 && (
          <button
            type="button"
            onClick={() => form.setStep(steps[stepIndex - 1])}
            className="rounded-lg border border-border px-3 py-1.5 text-xs text-foreground"
          >
            Back
          </button>
        )}
        {stepIndex < steps.length - 1 && (
          <button
            type="button"
            data-testid="mcp-next"
            onClick={() => form.setStep(steps[stepIndex + 1])}
            className="rounded-lg border border-border px-3 py-1.5 text-xs text-foreground"
          >
            Next
          </button>
        )}
      </span>
      <div className="flex items-center gap-2">
        <button
          type="button"
          onClick={onCancel}
          className="rounded-lg border border-border px-3 py-1.5 text-xs text-neutral-600 hover:text-foreground dark:text-neutral-400"
        >
          CANCEL
        </button>
        <button
          type="button"
          data-testid="mcp-save"
          onClick={() => void form.save()}
          disabled={form.isCommand && form.commandBlocker !== null}
          className="flex items-center gap-1.5 rounded-lg border border-cyan/40 bg-cyan px-4 py-1.5 text-xs font-semibold text-slate-950 shadow-sm transition-all hover:bg-cyan/90 disabled:opacity-50"
        >
          <Plus className="h-3.5 w-3.5" aria-hidden="true" />
          <span data-testid="mcp-save-label">{signsIn ? (editing ? "Save & sign in" : "Add & sign in") : "Probe & connect server"}</span>
        </button>
      </div>
    </div>
  );
};

/** Registers a new MCP server, or edits a registered one, as a wizard: a preset (new servers
 * only), the connection, its sign-in or variables, then the tools it offers and the guidance. */
export const McpServerForm: React.FC<McpServerFormProps> = ({ owner, owners, confirmMove, isAdmin, runner, onSaved, onCancel, editing }) => {
  const form = useMcpServerForm({ owner, owners, confirmMove, isAdmin, runner, editing, onSaved });
  const CurrentStep = STEP_COMPONENTS[form.step];
  const [touched, setTouched] = useState(false);
  const guard = useUnsavedGuard(touched);
  const closing = useRef({ leave: guard.leave, onCancel });
  closing.current = { leave: guard.leave, onCancel };
  // Stable: the dialog takes the focus again whenever what closes it changes.
  const cancel = useCallback(() => {
    void closing.current.leave().then((agreed) => agreed && closing.current.onCancel());
  }, []);
  return (
    <Modal title={titleOf(form.owner, editing)} onClose={cancel} testId="mcp-server-modal">
      {guard.dialog}
      <div
        className="contents"
        onChange={(e) => {
          // What was typed is work to lose; a choice in a list is made again in a click.
          const field = e.target as HTMLInputElement;
          if (!["checkbox", "radio", "select-one"].includes(field.type)) setTouched(true);
        }}
      >
      {form.step !== "preset" && (
        <OwnerSelect testId="mcp-owner" value={form.owner} options={form.owners} onChange={form.setOwner} />
      )}
      {form.sharesAccount && (
        <label className="flex items-start gap-2 text-xs text-foreground">
          <input type="checkbox" checked={form.keepAccount} onChange={(e) => form.setKeepAccount(e.target.checked)} />
          <span>
            Keep the signed-in account: everyone who can use the server will act as it. Otherwise this save
            disconnects it.
          </span>
        </label>
      )}
      <CurrentStep form={form} />
      {form.formError && (
        <p role="alert" data-testid="mcp-form-error" className="text-xs text-rose-600 dark:text-rose-400">
          {form.formError}
        </p>
      )}
      <StepList form={form} />
      <Footer form={form} onCancel={cancel} />
      </div>
    </Modal>
  );
};
