import { Badge, type BadgeTone } from "../../../components/ui/Badge";
import { timeAgo } from "../../../lib/relative-time";
import type { SlackBotConnection } from "./types";

const STATES: Record<SlackBotConnection["state"], { label: string; tone: BadgeTone }> = {
  connected: { label: "Connected", tone: "success" },
  connecting: { label: "Connecting…", tone: "warning" },
  error: { label: "Not connected", tone: "danger" },
  offline: { label: "Offline", tone: "neutral" },
  disabled: { label: "Off", tone: "neutral" },
};

/** Whether a bot is connected, and why not when it is not. */
export function BotConnection({ connection }: { connection?: SlackBotConnection }) {
  if (!connection) return null;
  const { label, tone } = STATES[connection.state];
  return (
    <div className="space-y-1" data-testid={`slack-bot-state-${connection.id}`}>
      <Badge tone={tone} shape="pill">
        {label}
      </Badge>
      {connection.error && (
        <p className="text-[12px] text-rose-700 dark:text-rose-400">
          {connection.error}
          {connection.reported_at > 0 && ` (${timeAgo(connection.reported_at * 1000)})`}
        </p>
      )}
    </div>
  );
}
