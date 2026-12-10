"use client";

import React from "react";
import { MajordomeLoader } from "./MajordomeLoader";

interface SessionLoadingScreenProps {
  statusMessage?: string;
}

export const SessionLoadingScreen: React.FC<SessionLoadingScreenProps> = ({
  statusMessage = "Loading the conversation…",
}) => {
  return (
    <div
      data-testid="session-loading-screen"
      className="flex min-h-[460px] flex-1 flex-col items-center justify-center p-6 text-foreground select-none animate-in fade-in duration-300"
    >
      <div className="relative mb-6 flex items-center justify-center">
        <div
          aria-hidden="true"
          className="pointer-events-none absolute -inset-6 rounded-full bg-gradient-to-tr from-brand/20 via-brass/15 to-transparent blur-2xl motion-reduce:hidden"
        />
        <MajordomeLoader size="hero" className="relative" />
      </div>

      <div className="flex flex-col items-center text-center max-w-sm space-y-3">
        <div className="inline-flex items-center gap-2 rounded-full border border-primary/30 bg-primary/10 px-3 py-1 font-mono text-[12px] font-semibold text-primary uppercase tracking-wider shadow-sm">
          <span className="h-1.5 w-1.5 rounded-full bg-primary animate-ping" />
          <span>Connecting</span>
        </div>

        <h3 className="font-display text-lg font-semibold tracking-tight text-foreground sm:text-xl">
          Rocky is opening the conversation
        </h3>

        <p className="font-mono text-xs text-neutral-500 dark:text-neutral-400">
          {statusMessage}
        </p>

        <div
          aria-hidden="true"
          className="relative h-1 w-44 overflow-hidden rounded-full bg-surface-elevated/80 mt-2"
        >
          <div className="absolute inset-0 bg-gradient-to-r from-transparent via-brand to-transparent animate-shimmer" />
        </div>
      </div>

      <div
        aria-hidden="true"
        className="mt-10 w-full max-w-md space-y-3 opacity-30 pointer-events-none motion-reduce:hidden"
      >
        <div className="flex items-start gap-3">
          <div className="h-7 w-7 rounded-lg bg-surface-elevated animate-pulse shrink-0" />
          <div className="flex-1 space-y-1.5 pt-1">
            <div className="h-2.5 w-24 rounded bg-surface-elevated animate-pulse" />
            <div className="h-2 w-3/4 rounded bg-surface-elevated animate-pulse" />
          </div>
        </div>
        <div className="flex items-start gap-3 justify-end">
          <div className="flex-1 space-y-1.5 pt-1 flex flex-col items-end">
            <div className="h-2.5 w-20 rounded bg-surface-elevated animate-pulse" />
            <div className="h-2 w-1/2 rounded bg-surface-elevated animate-pulse" />
          </div>
          <div className="h-7 w-7 rounded-lg bg-surface-elevated animate-pulse shrink-0" />
        </div>
      </div>
    </div>
  );
};
