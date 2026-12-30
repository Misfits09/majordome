import type React from "react";

/**
 * Whether a key belongs to an input method composing text (Japanese, Chinese, Korean, accents):
 * the Enter that accepts a word, or the Escape that drops it, is not a command to the page.
 */
export function isComposing(event: KeyboardEvent | React.KeyboardEvent): boolean {
  const key = "nativeEvent" in event ? event.nativeEvent : event;
  // Safari ends the composition first and then sends the Enter, marked only by its key code.
  return key.isComposing || key.keyCode === 229;
}
