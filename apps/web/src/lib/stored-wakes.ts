// Until 0.19.2 a pull request event that woke the agent was stored as a message of the person,
// with the platform's instructions to the agent. It keeps its place in the conversation, which
// rewinding counts by, and shows as the event it was.
const STORED_WAKE = /^Activity on a pull request you follow\. This text comes from the forge[^\n]*\n\n([^\n]+)(?:\n(https:\/\/\S+))?/;

// And one that came while it worked, which named no event.
const STORED_MISSED = /^There was activity on a pull request you follow while you were working \(listed in your context\)\./;

/** The event such a message told of, in one line with its address; null for any other message. */
export function storedWake(content: string): string | null {
  if (STORED_MISSED.test(content)) return "Activity on a followed pull request while the agent was working.";
  const match = STORED_WAKE.exec(content);
  return match ? [match[1], match[2]].filter(Boolean).join(" ") : null;
}
