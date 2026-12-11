import type { RobotPose } from "../components/brand/robotArt";
import type { FlightLogEntry } from "../types/mission";
import { describeToolCall } from "./activity";

/**
 * What Rocky shows while a turn runs, read from the newest entry of the conversation: thinking
 * while the model reasons, searching while it reads or looks things up, working while it edits or
 * runs commands, waiting on a durable wait, tidying while the context is compacted. Anything
 * else plays the loading loop.
 */
export function activityPose(log: readonly FlightLogEntry[]): RobotPose {
  const last = log[log.length - 1];
  if (!last) return "loading";
  if (last.notice?.kind === "compaction") return "tidying";
  if (last.wait && last.wait.status === "waiting") return "waiting";
  const call = last.toolCall;
  if (call && call.status === "pending") {
    if (call.name.startsWith("wait")) return "waiting";
    const { kind } = describeToolCall(call);
    if (kind === "read" || kind === "search" || kind === "web") return "searching";
    if (kind === "edit" || kind === "run" || kind === "git") return "working";
    return "loading";
  }
  if (last.isReasoningActive) return "thinking";
  return "loading";
}
