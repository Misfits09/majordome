"""One streamed text (the answer or the reasoning), scrubbed of secrets as it goes.

A secret can arrive in pieces, so what could still become one waits for the next chunk; an
event that ends the model's text releases it.
"""

from __future__ import annotations

from api.services.redaction import Redactor


class HeldStream:
    def __init__(self, redactor: Redactor | None) -> None:
        self._redactor = redactor
        self._held = ""

    def add(self, delta: str) -> str:
        """What can be published now that ``delta`` arrived."""
        if self._redactor is None:
            return delta
        self._held += delta
        cut = self._redactor.settled(self._held)
        ready, self._held = self._held[:cut], self._held[cut:]
        return self._redactor.scrub(ready)

    def release(self) -> str:
        """Everything still waiting: nothing more of this text is coming."""
        if self._redactor is None:
            return ""
        ready, self._held = self._held, ""
        return self._redactor.scrub(ready)
