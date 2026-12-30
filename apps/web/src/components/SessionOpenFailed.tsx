"use client";

import React from "react";
import { RefreshCw } from "lucide-react";
import { Button } from "./ui/Button";

/** In place of a conversation that could not be read: the server answered with an error, or not at all. */
export const SessionOpenFailed: React.FC<{ onRetry: () => void }> = ({ onRetry }) => (
  <div role="alert" data-testid="session-open-failed" className="flex max-w-sm flex-col items-center gap-3 p-6 text-center">
    <h2 className="text-lg font-semibold text-foreground">This conversation did not open</h2>
    <p className="text-sm text-neutral-600 dark:text-neutral-300">
      The server did not send it. Check your connection, then try again.
    </p>
    <Button onClick={onRetry}>
      <RefreshCw className="h-4 w-4" aria-hidden="true" /> Retry
    </Button>
  </div>
);
