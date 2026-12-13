"use client";

import Link from "next/link";
import { MessageSquarePlus } from "lucide-react";

/** In place of a conversation the server does not have: deleted, or from an earlier installation. */
export function SessionMissing() {
  return (
    <main className="flex h-full w-full flex-col items-center justify-center gap-3 bg-surface-base px-6 text-center text-foreground">
      <h1 className="text-lg font-semibold">This conversation no longer exists</h1>
      <p className="max-w-sm text-sm text-muted-foreground">It was deleted, or it belonged to an earlier installation.</p>
      <Link
        href="/chat/draft"
        className="mt-2 inline-flex items-center gap-2 rounded-lg border border-border bg-surface px-4 py-2 text-sm font-medium hover:bg-elevated"
      >
        <MessageSquarePlus className="h-4 w-4" aria-hidden="true" /> Start a new conversation
      </Link>
    </main>
  );
}
