interface Listed {
  attachment_id: string;
  retrieval_token: string | null;
}

/** Saves a file sent with a message; false when the session no longer has it. */
export async function openAttachment(sessionId: string, attachmentId: string, name: string): Promise<boolean> {
  const base = `/v1/sessions/${sessionId}/attachments`;
  try {
    // The retrieval token is short-lived: asked for when the file is.
    const listed = await fetch(base);
    if (!listed.ok) return false;
    const { attachments } = (await listed.json()) as { attachments: Listed[] };
    const token = attachments.find((a) => a.attachment_id === attachmentId)?.retrieval_token;
    if (!token) return false;
    const res = await fetch(`${base}/${attachmentId}?token=${encodeURIComponent(token)}`);
    if (!res.ok) return false;
    const url = URL.createObjectURL(await res.blob());
    const link = document.createElement("a");
    link.href = url;
    link.download = name;
    link.click();
    setTimeout(() => URL.revokeObjectURL(url), 30_000);
    return true;
  } catch {
    return false;
  }
}
