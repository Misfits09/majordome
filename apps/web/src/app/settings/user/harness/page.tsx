"use client";

import React from "react";
import { SettingsPage } from "../../../../components/settings/SettingsPage";
import { RunnersPanel, SubscriptionsPanel } from "../../../../components/settings/HarnessPanels";
import { SchemaSettingsForm } from "../../../../components/settings/SchemaSettingsForm";

export default function Page() {
  return (
    <SettingsPage
      section="Personal"
      title="Subscriptions & runners"
      description="Your own Claude subscription and the machines that run Claude Code and Codex turns for you."
    >
      <SubscriptionsPanel />
      <RunnersPanel />
      <SchemaSettingsForm domain="harness" mode="user" title="When my subscription is spent" />
    </SettingsPage>
  );
}
