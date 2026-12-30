import React from "react";
import { AlertCircle } from "lucide-react";
import { Button } from "./Button";

/** Why something could not be read, with a way to try again. Renders nothing when it was. */
export const LoadError: React.FC<{ what: string; error: string | null; onRetry: () => void }> = ({ what, error, onRetry }) =>
  error ? (
    <div
      role="alert"
      data-testid="load-error"
      className="flex flex-wrap items-center gap-2 rounded-lg border border-rose-500/40 bg-rose-500/10 px-3 py-2 text-xs text-rose-800 dark:text-rose-300"
    >
      <AlertCircle className="h-4 w-4 shrink-0" aria-hidden="true" />
      <span className="min-w-0 flex-1 break-words">
        Could not load {what}. {error}
      </span>
      <Button size="sm" onClick={onRetry}>
        Retry
      </Button>
    </div>
  ) : null;
