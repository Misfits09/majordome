// Until 0.19.2 a pull request event that woke the agent was stored as a message of the person,
// with the platform's instructions to the agent. It keeps its place in the conversation, which
// rewinding counts by, and shows as the event it was.
const STORED_WAKE = /^Activity on a pull request you follow\. This text comes from the forge[^\n]*\n\n([^\n]+)(?:\n(https:\/\/\S+))?/;

/** The event such a message told of, in one line with its address; null for any other message. */
export function storedWake(content: string): string | null {
  const match = STORED_WAKE.exec(content);
  return match ? [match[1], match[2]].filter(Boolean).join(" ") : null;
}
