/** Heard by `CopyFailedNotice`: the browser refused to copy, and the person is told. */
export const COPY_FAILED_EVENT = "majordome:copy-failed";

async function writeClipboard(text: string): Promise<boolean> {
  try {
    // Only a secure context has this: not a site reached over plain HTTP.
    if (!navigator.clipboard?.writeText) return false;
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    return false;
  }
}

function copyBySelection(text: string): boolean {
  const focused = document.activeElement as HTMLElement | null;
  // Inside the dialog that holds the focus: one that keeps it inside would take it back.
  const host = focused?.closest("[role=dialog],[role=alertdialog]") ?? document.body;
  const field = document.createElement("textarea");
  field.value = text;
  field.readOnly = true;
  field.style.position = "fixed";
  field.style.opacity = "0";
  host.appendChild(field);
  field.select();
  try {
    return document.execCommand("copy");
  } catch {
    return false;
  } finally {
    field.remove();
    focused?.focus();
  }
}

/** Copies `text`, and says so on screen when the browser would not. */
export async function copyText(text: string): Promise<boolean> {
  if ((await writeClipboard(text)) || copyBySelection(text)) return true;
  window.dispatchEvent(new CustomEvent<string>(COPY_FAILED_EVENT, { detail: text }));
  return false;
}
