"""The words of a text that are worth matching, shared by memory and knowledge search."""

import re

_WORD = re.compile(r"[^\W_]{2,}")
# A term of a search: a word, or an identifier with its separators ("E-1042", "api.acme.dev").
_TERM = re.compile(r"\w[\w.\-:/]*\w")
STOPWORDS = frozenset(
    "a about all also am an and any are as at be been but by can could did do does for from "
    "get had has have he her here his how if in into is it its just me more my no not now of "
    "on or our out please she should so some than that the their them then there these they "
    "this to too up us use used uses was we were what when where which who why will with "
    "would you your "
    "au aux avec ce ces dans de des du elle en est et il je la le les leur mais nous ou par "
    "pas pour que qui se son sont sur tu un une vous".split()
)


def keywords(text: str) -> list[str]:
    """The words of ``text`` worth matching, a plural read as its singular."""
    words = (w for w in _WORD.findall(text.lower()) if w not in STOPWORDS)
    return list(dict.fromkeys(w[:-1] if len(w) > 3 and w.endswith("s") else w for w in words))


def search_terms(text: str) -> list[str]:
    """The words and whole identifiers of ``text``, for a full-text search."""
    return list(dict.fromkeys(t for t in _TERM.findall(text.lower()) if t not in STOPWORDS))
