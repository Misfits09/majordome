"use client";

import React, { useCallback } from "react";
import Link from "next/link";
import { KeyRound } from "lucide-react";
import { useAccess } from "../../lib/access";
import { getJson, useLoad } from "../../lib/useLoad";

/** Says, before a first message fails, that no key exists for any model to answer it. */
export const ModelKeyNotice: React.FC = () => {
  const load = useCallback(() => getJson<{ available?: boolean }>("/v1/me/model-access"), []);
  // A failed check says nothing: sending still reports what went wrong.
  const { data } = useLoad(load);
  const { isAdmin, capabilities, loaded } = useAccess();
  if (data?.available !== false || !loaded) return null;
  const link = "font-semibold text-brand underline underline-offset-2";
  return (
    <p
      role="status"
      data-testid="model-key-notice"
      className="mb-2 flex items-start gap-2 rounded-xl border border-amber-500/50 bg-amber-500/10 px-3 py-2 text-xs text-foreground"
    >
      <KeyRound className="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden="true" />
      <span>
        No model provider key is set up, so no message can be answered.{" "}
        {isAdmin ? (
          <Link href="/settings/org/models" className={link}>
            Add a provider key
          </Link>
        ) : (
          <>
            Ask an administrator of your organization to add one
            {capabilities.includes("bring_own_keys") ? (
              <>
                , or{" "}
                <Link href="/settings/user/keys" className={link}>
                  add your own
                </Link>
              </>
            ) : null}
            .
          </>
        )}
      </span>
    </p>
  );
};
