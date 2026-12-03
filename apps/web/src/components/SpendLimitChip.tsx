"use client";

import React, { useEffect, useState } from "react";
import { Wallet } from "lucide-react";

interface LimitView {
  label: string;
  mode: string;
  remaining: number;
  amount: number;
  resets_at: number | null;
}

const PERIOD_WORDS: Record<string, string> = {
  day: "today",
  week: "this week",
  month: "this month",
  rolling_24h: "in 24 h",
  rolling_7d: "in 7 days",
  session: "in this session",
  turn: "this turn",
};

const SPEND_POLL_MS = 8000;

/** The tightest spend limit for this person in this session: "$3.10 left today". */
export const SpendLimitChip: React.FC<{ sessionId: string | undefined; running: boolean }> = ({ sessionId, running }) => {
  const [tightest, setTightest] = useState<(LimitView & { period: string }) | null>(null);

  useEffect(() => {
    if (!sessionId) {
      setTightest(null);
      return;
    }
    let cancelled = false;
    const load = () =>
      fetch(`/v1/sessions/${sessionId}/spend`)
        .then((res) => (res.ok ? res.json() : null))
        .then((body: { tightest?: (LimitView & { period: string }) | null } | null) => {
          if (!cancelled) setTightest(body?.tightest ?? null);
        })
        .catch(() => undefined);
    void load();
    // The spend moves call by call while a turn runs (the session's cost beside it is read as
    // often), and once more when it ends.
    const timer = running ? setInterval(() => void load(), SPEND_POLL_MS) : undefined;
    return () => {
      cancelled = true;
      if (timer) clearInterval(timer);
    };
  }, [sessionId, running]);

  if (!tightest) return null;
  const low = tightest.amount > 0 && tightest.remaining / tightest.amount < 0.2;
  return (
    <div
      data-testid="spend-limit-chip"
      title={`${tightest.label}: $${tightest.remaining.toFixed(2)} of $${tightest.amount.toFixed(2)} left ${PERIOD_WORDS[tightest.period] ?? ""}${
        tightest.resets_at ? `, resets ${new Date(tightest.resets_at * 1000).toLocaleString()}` : ""
      }`}
      className={`h-8 shrink-0 items-center gap-1.5 whitespace-nowrap rounded-lg border px-2.5 text-[12px] ${low ? "hidden md:flex" : "hidden 2xl:flex"} ${
        low
          ? "border-amber-500/40 bg-amber-500/10 text-amber-700 dark:text-amber-300"
          : "border-surface-border bg-surface-card text-neutral-600 dark:text-neutral-400"
      }`}
    >
      <Wallet className="h-3 w-3" aria-hidden="true" />
      ${tightest.remaining.toFixed(2)} left
    </div>
  );
};
