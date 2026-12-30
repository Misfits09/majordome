"use client";

import { useEffect } from "react";
import type { AttachmentInfo } from "../types/mission";

/**
 * Requests one part of the cockpit makes of another that has no shared parent state to hold
 * them (the command palette asking the conversation to open its search, say).
 */
type CockpitRequest = "open-transcript-search" | "approval-rules-changed";

const EVENT = "majordome:cockpit-request";

export function requestCockpit(request: CockpitRequest): void {
  window.dispatchEvent(new CustomEvent<CockpitRequest>(EVENT, { detail: request }));
}

export function useCockpitRequest(request: CockpitRequest, handler: () => void): void {
  useEffect(() => {
    const listener = (event: Event) => {
      if ((event as CustomEvent<CockpitRequest>).detail === request) handler();
    };
    window.addEventListener(EVENT, listener);
    return () => window.removeEventListener(EVENT, listener);
  }, [request, handler]);
}

const SEND_EVENT = "majordome:cockpit-send";

interface SendRequest {
  text: string;
  attachments: AttachmentInfo[];
}

/** Send ``text`` to the open conversation as the person (a review from the Changes tab, say):
 * it steers the running turn, or starts one. ``attachments`` are files the session already has. */
export function requestSend(text: string, attachments: AttachmentInfo[] = []): void {
  window.dispatchEvent(new CustomEvent<SendRequest>(SEND_EVENT, { detail: { text, attachments } }));
}

export function useCockpitSend(handler: (text: string, attachments: AttachmentInfo[]) => void): void {
  useEffect(() => {
    const listener = (event: Event) => {
      const { text, attachments } = (event as CustomEvent<SendRequest>).detail;
      handler(text, attachments);
    };
    window.addEventListener(SEND_EVENT, listener);
    return () => window.removeEventListener(SEND_EVENT, listener);
  }, [handler]);
}
