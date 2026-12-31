"use client";

import React from "react";
import { SlidersHorizontal } from "lucide-react";
import { SchemaSettingsForm, type CustomControl } from "../../../../components/settings/SchemaSettingsForm";
import { RememberedApprovalsPanel } from "../../../../components/settings/RememberedApprovalsPanel";
import { NotificationSwitch } from "../../../../components/settings/NotificationSwitch";
import { DefaultAgentPanel } from "../../../../components/settings/DefaultAgentPanel";
import { SettingsPage } from "../../../../components/settings/SettingsPage";
import { ThemeToggle } from "../../../../components/Theme/ThemeToggle";
import { ModelPicker } from "../../../../components/ui/ModelPicker";

const CONTROLS = {
  preferred_model: ({ id, value, disabled, onChange }: CustomControl) => (
    <ModelPicker
      id={id}
      data-testid="preferred-model"
      value={value}
      disabled={disabled}
      onChange={onChange}
      inheritLabel="Organization default"
    />
  ),
};

const NOTIFICATION_CONTROLS = {
  turn_notifications: ({ id, value, disabled, onChecked }: CustomControl) => (
    <NotificationSwitch id={id} checked={value === "true"} disabled={disabled} onChange={(checked) => onChecked?.(checked)} />
  ),
};

export default function Page() {
  return (
    <SettingsPage
      section="You"
      title="Preferences"
      icon={<SlidersHorizontal className="h-5 w-5" aria-hidden="true" />}
      description="Your default agent and model, how much the agent waits for you, notifications and appearance."
    >
      <DefaultAgentPanel />
      <SchemaSettingsForm
        domain="user_preferences"
        mode="user"
        title="Working with the agent"
        description="Each value follows the organization's default until you choose your own (an administrator may lock some)."
        only={["preferred_model", "permission_mode", "suggest_next_questions", "git_branch_prefix"]}
        controls={CONTROLS}
      />
      <SchemaSettingsForm
        domain="user_preferences"
        idScope="notify"
        mode="user"
        title="Notifications"
        description="Tell you when a turn of one of your conversations ends or waits for you while you are not looking at it, or have left."
        only={["turn_notifications", "notification_sound", "slack_when_away"]}
        controls={NOTIFICATION_CONTROLS}
      />
      <RememberedApprovalsPanel />
      <section className="space-y-3">
        <h2 className="font-display text-base font-semibold text-foreground">Appearance</h2>
        <div className="flex items-center gap-3 rounded-xl border border-surface-border bg-surface-card p-4 text-xs text-foreground">
          <span>Theme</span>
          <ThemeToggle />
        </div>
      </section>
    </SettingsPage>
  );
}
