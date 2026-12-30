import type { StateCreator } from "zustand";
import type {
  AttachmentInfo,
} from "../../types/mission";
import { postAttachment } from "../attachmentUpload";
import type { MissionStore, ComposerSlice } from "./types";

/** The conversation without these messages of the person, shown before the server took them. */
function withoutOwnPrompts(state: MissionStore, ids: string[]): Pick<MissionStore, "flightLog" | "pendingSelfPrompts"> {
  const awaited = new Set(state.pendingSelfPrompts.map((p) => p.messageId).filter((id) => ids.includes(id)));
  if (awaited.size === 0) return { flightLog: state.flightLog, pendingSelfPrompts: state.pendingSelfPrompts };
  return {
    flightLog: state.flightLog.filter((entry) => !entry.messageId || !awaited.has(entry.messageId)),
    pendingSelfPrompts: state.pendingSelfPrompts.filter((p) => !awaited.has(p.messageId)),
  };
}

export const createComposerSlice: StateCreator<MissionStore, [], [], ComposerSlice> = (set, get) => ({
  pendingMessages: [],
  addPendingMessage: (message) =>
    set((state) => ({
      ...withoutOwnPrompts(state, [message.messageId]),
      pendingMessages: state.pendingMessages.some((m) => m.messageId === message.messageId)
        ? // The server says how it was kept, which may differ from what was asked for.
          state.pendingMessages.map((m) =>
            m.messageId === message.messageId ? { ...m, delivery: message.delivery, reason: message.reason } : m
          )
        : [...state.pendingMessages, message],
    })),
  setPendingMessages: (pendingMessages) =>
    set((state) => {
      const awaited = new Set(state.pendingSelfPrompts.map((p) => p.messageId));
      // Taken by a turn since the list was made: it is in the conversation now.
      const taken = new Set(state.flightLog.map((e) => e.messageId).filter((id) => id && !awaited.has(id)));
      const waiting = pendingMessages.filter((m) => !taken.has(m.messageId));
      return { ...withoutOwnPrompts(state, waiting.map((m) => m.messageId)), pendingMessages: waiting };
    }),
  removePendingMessage: (messageId) =>
    set((state) => ({ pendingMessages: state.pendingMessages.filter((m) => m.messageId !== messageId) })),
  composerSeed: null,
  seedComposer: (text) => set({ composerSeed: { text, nonce: Date.now() } }),
  giveBackMessage: ({ messageId, content, attachments = [], stopped }, reason) =>
    set((state) => {
      const { composerSeed: waiting, pendingAttachments } = state;
      return {
        ...withoutOwnPrompts(state, [messageId]),
        pendingMessages: state.pendingMessages.filter((m) => m.messageId !== messageId),
        composerSeed: waiting
          ? { text: `${waiting.text}\n\n${content}`, nonce: Date.now() }
          : // Sent again after a Stop it is a new message: the server may have stopped this one.
            { text: content, messageId: stopped ? undefined : messageId, nonce: Date.now() },
        pendingAttachments: [
          ...attachments.filter((file) => !pendingAttachments.some((a) => a.attachmentId === file.attachmentId)),
          ...pendingAttachments,
        ],
        attachmentError: `Your message was not sent: ${reason}`,
      };
    }),
  clearComposerSeed: () => set({ composerSeed: null }),
  pendingAttachments: [],
  attachmentError: null,
  suggestedFollowup: null,
  setSuggestedFollowup: (suggestedFollowup) => set({ suggestedFollowup }),
  uploadAttachment: async (file: File) => {
    const session = get().session;
    const sessionId = session?.session_id;
    const isDraft = !sessionId || session.is_draft || sessionId === "draft" || sessionId === "new";

    const tempId = `pending-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
    if (isDraft || !sessionId) {
      // No session exists before the first message: keep the file here, the first send uploads it.
      const staged: AttachmentInfo = {
        attachmentId: tempId,
        name: file.name,
        mime: file.type || "application/octet-stream",
        size: file.size,
        sha256: "",
        workspacePath: "",
        status: "staged",
        file,
      };
      set((state) => ({ pendingAttachments: [...state.pendingAttachments, staged], attachmentError: null }));
      return;
    }

    const staged: AttachmentInfo = {
      attachmentId: tempId,
      name: file.name,
      mime: file.type || "application/octet-stream",
      size: file.size,
      sha256: "",
      workspacePath: "",
      status: "uploading",
    };
    set((state) => ({
      pendingAttachments: [...state.pendingAttachments, staged],
      attachmentError: null,
    }));

    try {
      const data = await postAttachment(sessionId, file);
      set((state) => ({
        pendingAttachments: state.pendingAttachments.map((item) =>
          item.attachmentId === tempId
            ? {
                ...item,
                attachmentId: data.attachment_id,
                name: data.name,
                mime: data.mime,
                size: data.size,
                sha256: data.sha256,
                workspacePath: data.workspace_path,
                preview: data.preview ?? null,
                status: "ready" as const,
              }
            : item
        ),
        attachmentError: data.workspace_path
          ? state.attachmentError
          : `${data.name} could not be copied into the sandbox. Remove it and attach it again.`,
      }));
    } catch (err) {
      const message = err instanceof Error ? err.message : String(err);
      set((state) => ({
        pendingAttachments: state.pendingAttachments.map((item) =>
          item.attachmentId === tempId ? { ...item, status: "error" as const, error: message } : item
        ),
        attachmentError: message,
      }));
    }
  },
  removeAttachment: (attachmentId) =>
    set((state) => ({
      pendingAttachments: state.pendingAttachments.filter(
        (item) => item.attachmentId !== attachmentId
      ),
    })),
  clearAttachments: () => set({ pendingAttachments: [], attachmentError: null }),
});
