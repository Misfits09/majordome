"use client";

import React, { useCallback, useState } from "react";
import { useConfirm, type ConfirmOptions } from "../components/ui/ConfirmDialog";
import { detailOf } from "./responseDetail";
import { UNREACHABLE } from "./useLoad";

interface Removal extends ConfirmOptions {
  url: string;
  method?: "DELETE" | "POST" | "PUT";
  body?: unknown;
}

/**
 * Anything that destroys: asks first, checks the reply and says why when it failed. `remove`
 * resolves true when it is done; render `ui` once, near what is removed.
 */
export function useDelete(): { remove: (removal: Removal) => Promise<boolean>; ui: React.ReactNode } {
  const [confirm, dialog] = useConfirm();
  const [problem, setProblem] = useState<string | null>(null);
  const remove = useCallback(
    async ({ url, method = "DELETE", body, ...ask }: Removal) => {
      if (!(await confirm({ tone: "danger", confirmLabel: "Delete", ...ask }))) return false;
      setProblem(null);
      const res = await fetch(url, {
        method,
        headers: body === undefined ? undefined : { "Content-Type": "application/json" },
        body: body === undefined ? undefined : JSON.stringify(body),
      }).catch(() => null);
      if (res?.ok) return true;
      setProblem(res ? await detailOf(res, "That did not work.") : UNREACHABLE);
      return false;
    },
    [confirm],
  );
  const ui = (
    <>
      {dialog}
      {problem && (
        <p role="alert" data-testid="delete-error" className="text-xs text-rose-600 dark:text-rose-400">
          {problem}
        </p>
      )}
    </>
  );
  return { remove, ui };
}
