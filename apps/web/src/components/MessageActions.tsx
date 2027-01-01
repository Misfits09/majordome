"use client";

import React, { useState, useEffect } from "react";
import { Pencil, RotateCcw, ThumbsDown, ThumbsUp } from "lucide-react";
import { requestSend } from "../lib/cockpit-events";
import { filesLeftBehind, laterTurns, rewindSession } from "../lib/turns";
import type { AttachmentInfo } from "../types/mission";
import { Button } from "./ui/Button";
import { useConfirm } from "./ui/ConfirmDialog";
import { isComposing } from "../lib/composing";

const BUTTON = "cursor-pointer rounded-md p-1.5 text-neutral-600 hover:bg-surface-elevated hover:text-foreground disabled:opacity-50 dark:text-neutral-400";

/** Go back to just before turn ``turn`` (its message and everything after are removed), then
 * send ``prompt`` in its place, with the files sent with it. Turn 1 has nothing before it to go
 * back to. */
async function replaceTurn(
  sessionId: string,
  turn: number,
  lastTurn: number,
  prompt: string,
  attachments: AttachmentInfo[],
): Promise<string | null> {
  if (turn < 2) return "The first message cannot be replaced; fork the conversation instead.";
  const { problem } = await rewindSession(sessionId, turn - 1, { shown: lastTurn });
  if (problem === null) requestSend(prompt, attachments.filter((a) => a.attachmentId));
  return problem;
}

/** Edit a message you sent and send it again in its place. */
export const UserMessageActions: React.FC<{
  sessionId: string | null;
  turn: number;
  /** The last turn of the conversation. */
  lastTurn: number;
  /** What replacing it removes besides its answer, in words. */
  work: string;
  content: string;
  attachments?: AttachmentInfo[];
  busy: boolean;
}> = ({
  sessionId,
  turn,
  lastTurn,
  work,
  content,
  attachments = [],
  busy,
}) => {
  const [editing, setEditing] = useState(false);
  const [text, setText] = useState(content);
  const [error, setError] = useState("");
  const [sending, setSending] = useState(false);
  if (!sessionId) return null;
  if (!editing) {
    return (
      <button
        type="button"
        data-testid="message-edit"
        aria-label="Edit and resend"
        title={turn < 2 ? "The first message cannot be edited; fork instead" : "Edit and resend"}
        disabled={busy || turn < 2}
        onClick={() => setEditing(true)}
        className={BUTTON}
      >
        <Pencil className="h-3.5 w-3.5" aria-hidden="true" />
      </button>
    );
  }
  const submit = async () => {
    setSending(true);
    const problem = await replaceTurn(sessionId, turn, lastTurn, text.trim(), attachments);
    setSending(false);
    if (problem) setError(problem);
    else setEditing(false);
  };
  return (
    <div className="mt-2 w-full space-y-1" data-testid="message-editor">
      <textarea
        aria-label="Edited message"
        value={text}
        onChange={(e) => setText(e.target.value)}
        rows={Math.min(8, Math.max(2, text.split("\n").length))}
        className="w-full rounded border border-border bg-surface-base p-2 text-sm text-foreground"
      />
      {error && <p role="alert" className="text-xs text-red-700 dark:text-red-300">{error}</p>}
      <p className="text-xs text-neutral-600 dark:text-neutral-400">
        {turn < lastTurn ? `${laterTurns(lastTurn - turn)} from the conversation. ` : ""}
        {work}
        {filesLeftBehind(attachments)}Files in the workspace stay as they are.
      </p>
      <div className="flex gap-2">
        <button type="button" data-testid="message-resend" disabled={!text.trim() || sending || busy} onClick={() => void submit()} className="rounded bg-brand px-3 py-1 text-xs font-semibold text-white disabled:opacity-50">
          Send
        </button>
        <button type="button" onClick={() => setEditing(false)} className="rounded border border-border px-3 py-1 text-xs">
          Cancel
        </button>
      </div>
    </div>
  );
};

type Rating = "up" | "down";

/** The caller's own ratings in a conversation, by turn: a rated answer still looks rated later. */
export function useMyRatings(sessionId: string | null, running: boolean): Map<number, Rating> {
  const [read, setRead] = useState<{ sessionId: string; ratings: Map<number, Rating> } | null>(null);
  useEffect(() => {
    if (!sessionId) return;
    let current = true;
    fetch(`/v1/sessions/${sessionId}/feedback`)
      .then((res) => (res.ok ? res.json() : []))
      .then((found: { turn_number: number; rating: Rating }[]) => {
        if (current) setRead({ sessionId, ratings: new Map(found.map((f) => [f.turn_number, f.rating])) });
      })
      // Unread ratings only leave the buttons unpressed.
      .catch(() => undefined);
    return () => {
      current = false;
    };
    // Read again when a turn starts or ends: it may have replaced a rated answer.
  }, [sessionId, running]);
  return read && read.sessionId === sessionId ? read.ratings : NO_RATINGS;
}

const NO_RATINGS = new Map<number, Rating>();

/** Rate an answer (with an optional comment) and regenerate it. */
export const AnswerActions: React.FC<{
  sessionId: string | null;
  turn: number;
  /** The last turn of the conversation. */
  lastTurn: number;
  /** What regenerating removes besides this answer, in words. */
  work: string;
  prompt: string | null;
  /** The files sent with ``prompt``. */
  attachments?: AttachmentInfo[];
  busy: boolean;
  /** The caller's rating of this answer, as the server holds it. */
  saved?: Rating | null;
  onFork: () => void;
}> = ({
  sessionId,
  turn,
  lastTurn,
  work,
  prompt,
  attachments = [],
  busy,
  saved = null,
  onFork,
}) => {
  const [confirm, confirmDialog] = useConfirm();
  const [given, setRating] = useState<Rating | null>(null);
  const rating = given ?? saved;
  const [asking, setAsking] = useState(false);
  const [comment, setComment] = useState("");
  const [note, setNote] = useState("");
  if (!sessionId || turn < 1) return null;

  const rate = async (value: "up" | "down", text = "") => {
    const res = await fetch(`/v1/sessions/${sessionId}/feedback`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ turn_number: turn, rating: value, comment: text }),
    }).catch(() => null);
    if (res?.ok) {
      setRating(value);
      setNote("Thanks, noted.");
    } else {
      setNote("The rating was not saved.");
    }
    setAsking(false);
  };

  const regenerate = async () => {
    if (!prompt) return;
    const removed = turn < lastTurn ? `${laterTurns(lastTurn - turn)} from the conversation. ` : "";
    const missing = filesLeftBehind(attachments);
    const loses = removed || work;
    if (
      (loses || missing) &&
      !(await confirm({
        title: removed ? "Regenerate an earlier answer?" : work ? "Regenerate and remove this work?" : "Regenerate without its files?",
        message: `${removed}${work}${missing}Files in the workspace stay as they are.${loses ? ` To keep ${removed ? "the turns" : "it"}, fork from this answer and ask again there.` : ""}`,
        confirmLabel: loses ? "Remove and regenerate" : "Regenerate",
        tone: "danger",
        extra: (close) => (
          <Button
            size="sm"
            data-testid="regenerate-fork"
            onClick={() => {
              close();
              onFork();
            }}
          >
            Fork from here instead
          </Button>
        ),
      }))
    ) {
      return;
    }
    const problem = await replaceTurn(sessionId, turn, lastTurn, prompt, attachments);
    if (problem) setNote(problem);
  };

  return (
    <>
      {confirmDialog}
      <button type="button" data-testid="answer-thumbs-up" aria-label="Good answer" aria-pressed={rating === "up"} onClick={() => void rate("up")} className={BUTTON}>
        <ThumbsUp className={`h-3.5 w-3.5 ${rating === "up" ? "text-emerald-700 dark:text-emerald-400" : ""}`} aria-hidden="true" />
      </button>
      <button type="button" data-testid="answer-thumbs-down" aria-label="Bad answer" aria-pressed={rating === "down"} onClick={() => setAsking(true)} className={BUTTON}>
        <ThumbsDown className={`h-3.5 w-3.5 ${rating === "down" ? "text-red-700 dark:text-red-400" : ""}`} aria-hidden="true" />
      </button>
      {prompt && (
        <button
          type="button"
          data-testid="answer-regenerate"
          aria-label="Regenerate the answer"
          title={turn < 2 ? "The first answer cannot be regenerated; fork instead" : "Regenerate the answer"}
          disabled={busy || turn < 2}
          onClick={() => void regenerate()}
          className={BUTTON}
        >
          <RotateCcw className="h-3.5 w-3.5" aria-hidden="true" />
        </button>
      )}
      {asking && (
        <span className="flex items-center gap-1" data-testid="answer-feedback-form">
          <input
            aria-label="What was wrong (optional)"
            placeholder="What was wrong? (optional)"
            value={comment}
            onChange={(e) => setComment(e.target.value)}
            onKeyDown={(e) => e.key === "Enter" && !isComposing(e) && void rate("down", comment)}
            className="w-48 rounded border border-border bg-surface-base px-1.5 py-0.5 text-xs"
          />
          <button type="button" onClick={() => void rate("down", comment)} className="rounded border border-border px-1.5 py-0.5 text-xs">
            Send
          </button>
        </span>
      )}
      {note && <span role="status" className="text-[12px] text-neutral-600 dark:text-neutral-400">{note}</span>}
    </>
  );
};
