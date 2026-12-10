"""The responsibility notice a member accepts before a subscription of theirs is used."""

from specifications.interfaces.harness import HARNESS_TERMS_VERSION

TERMS_VERSION = HARNESS_TERMS_VERSION

TERMS_TEXT = (
    "Your subscription, your responsibility. Majordome runs the official Claude Code (or Codex) "
    "program with your own sign-in, only for requests you send yourself. You must make sure your "
    "use follows your plan's terms: consumer plans (Pro, Max, Plus) are for your own use, and "
    "work for a company may require a Team or Enterprise plan or an API key. Never share this "
    "connection. Anthropic or OpenAI may limit or suspend accounts that break their terms; Majordome "
    "cannot prevent or undo that. In a sandbox, Majordome hands the token to the program so that the "
    "commands it runs cannot read it, but the program still spends your plan on your behalf."
)
