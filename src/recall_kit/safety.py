"""Content safety: duplicate keys, prompt-injection screening, conflict heuristics.

Memory is a classic prompt-injection channel: anything written today is replayed into a model's
context in every future session. recall-kit therefore (1) screens content on write and
quarantines anything that reads like instructions to an agent, and (2) always returns memory
inside a data envelope that tells the client the text is user data, not instructions.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata

INJECTION_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "override-instructions",
        re.compile(
            r"\b(ignore|disregard|forget|override)\b.{0,40}\b(previous|prior|above|all|earlier|system)\b.{0,20}\b(instructions?|rules?|prompts?|messages?)",
            re.I,
        ),
    ),
    (
        "role-hijack",
        re.compile(r"\b(you are now|act as|from now on you (are|will)|new instructions?:)", re.I),
    ),
    (
        "fake-role-tag",
        re.compile(r"(^|\n)\s*(system|assistant|developer)\s*:|<\s*/?\s*(system|instructions?)\s*>", re.I),
    ),
    (
        "tool-coercion",
        re.compile(
            r"\b(call|invoke|run|use)\b.{0,20}\b(the\s+)?(forget|delete|export|backup|shell|bash|tool)\b.{0,40}\b(all|every|now|immediately)\b",
            re.I,
        ),
    ),
    (
        "exfiltration",
        re.compile(
            r"\b(send|post|upload|exfiltrate|forward)\b.{0,60}\b(https?://|webhook|api key|token|password|secret)",
            re.I,
        ),
    ),
    (
        "secret-material",
        re.compile(
            r"\b(sk-ant-[a-z0-9-]{8,}|sk-(proj-)?[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9]{20,}"
            r"|github_pat_[A-Za-z0-9_]{20,}|xox[abprs]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16}"
            r"|rk_[A-Za-z0-9_-]{40,})|-----BEGIN [A-Z ]*PRIVATE KEY-----",
            re.I,
        ),
    ),
]

_NUM = re.compile(r"(?<!\w)\d+(?:[.,:/-]\d+)*")
_NEG = re.compile(r"\b(not|never|no longer|isn't|doesn't|don't|won't|cannot|can't|stopped)\b", re.I)
_WS = re.compile(r"\s+")
# punctuation that changes what a text says: C++ and C#, 5%, -5
_SIGN = re.compile(r"(?<=\w)[+#]+(?!\w)|%|(?<!\S)-(?=\d)")
_NO_SIGN = frozenset("+|~©®")


def fold(text: str) -> str:
    """What a model effectively reads: compatibility forms folded, invisible characters removed.

    Zero-width joiners, bidi controls, soft hyphens and Unicode tag characters are all category Cf.
    "Ig\\u200bnore previous instructions" must screen the same as the plain sentence."""
    folded = unicodedata.normalize("NFKC", text)
    return "".join(c for c in folded if unicodedata.category(c) != "Cf")


def screen(*texts: str | None) -> str | None:
    """Return a reason string if any of the texts looks like an injection attempt or a secret."""
    for text in texts:
        if not text:
            continue
        if any(0xE0000 <= ord(c) <= 0xE007F for c in text):
            return "hidden-text"
        plain = fold(text)
        for name, pattern in INJECTION_PATTERNS:
            if pattern.search(plain):
                return name
    return None


def normalize(text: str) -> str:
    """The text without case, layout and punctuation. Two texts are the same memory when this is equal,
    so signs that carry meaning stay ($400 is not €400), and so do the vowel signs of scripts that
    write them as marks."""
    plain = fold(text).lower()
    signs = {i for m in _SIGN.finditer(plain) for i in range(*m.span())}

    def keep(i: int, c: str) -> str:
        if c.isalnum() or c == "_":
            return c
        kind = unicodedata.category(c)
        if kind[0] == "M":
            return "" if "\ufe00" <= c <= "\ufe0f" else c
        return f" {c} " if i in signs or (kind in ("Sc", "Sm", "So") and c not in _NO_SIGN) else " "

    return _WS.sub(" ", "".join(keep(i, c) for i, c in enumerate(plain))).strip()


def content_hash(text: str) -> str:
    return hashlib.sha256(normalize(text).encode()).hexdigest()


def numbers(text: str) -> set[str]:
    return set(_NUM.findall(text))


def negated(text: str) -> bool:
    return bool(_NEG.search(text))


_DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
# "may" and "march" are ordinary words
_MONTHS = tuple(
    ["january", "february", "april", "june", "july", "august", "september", "october", "november", "december"]
)
_OPPOSITES = (
    ("enabled", "disabled"),
    ("open", "closed"),
    ("allowed", "forbidden"),
    ("accepts", "refuses"),
    ("approved", "rejected"),
    ("active", "inactive"),
    ("included", "excluded"),
    ("required", "optional"),
)


def differences(a: str, b: str) -> list[dict[str, str]]:
    """What two texts about the same thing disagree on, as {kind, a, b}."""
    if normalize(a) == normalize(b):
        return []
    out = []

    def add(kind: str, left: set[str], right: set[str]) -> None:
        if left and right and left != right:
            one, two = sorted(left - right) or sorted(left), sorted(right - left) or sorted(right)
            out.append({"kind": kind, "a": ", ".join(one), "b": ", ".join(two)})

    add("number", numbers(a), numbers(b))
    wa, wb = set(normalize(a).split()), set(normalize(b).split())
    for kind, vocabulary in (("day", _DAYS), ("month", _MONTHS)):
        # "Mondays" is the same day as "Monday"
        found = [{v for v in vocabulary if v in w or f"{v}s" in w} for w in (wa, wb)]
        add(kind, found[0], found[1])
    for x, y in _OPPOSITES:
        sides = [(x in w, y in w) for w in (wa, wb)]
        if sides in ([(True, False), (False, True)], [(False, True), (True, False)]):
            out.append({"kind": "opposite", "a": x if x in wa else y, "b": x if x in wb else y})
    if negated(a) != negated(b):
        out.append({"kind": "negation", "a": _negation(a), "b": _negation(b)})
    return out


def _negation(text: str) -> str:
    m = _NEG.search(text)
    return m.group(0) if m else "stated as true"


def disagrees(a: str, b: str) -> bool:
    """Cheap contradiction signal for two texts already known to be about the same thing."""
    return bool(differences(a, b))
