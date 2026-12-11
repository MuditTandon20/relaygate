"""PII detection and redaction (structured identifiers)."""

import re

_CARD = re.compile(r"\b(?:\d[ -]?){12,18}\d\b")
_SSN = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
_EMAIL = re.compile(r"\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+\b")
_PHONE = re.compile(r"(?<![\w-])(?:\+?1[ .-]?)?\(?\d{3}\)?[ .-]?\d{3}[ .-]\d{4}\b")


def luhn_valid(number: str) -> bool:
    digits = [int(c) for c in number if c.isdigit()]
    if not 13 <= len(digits) <= 19:
        return False
    total = 0
    for i, d in enumerate(reversed(digits)):
        if i % 2 == 1:
            d = d * 2 - 9 if d > 4 else d * 2
        total += d
    return total % 10 == 0


def redact(text: str) -> tuple[str, dict[str, int]]:
    """Returns (redacted_text, counts by type). Order matters: cards first (Luhn-checked
    so order numbers are not redacted), then SSN, email, phone."""
    found: dict[str, int] = {}

    def sub(label: str, pattern: re.Pattern, s: str, check=None) -> str:
        def repl(m: re.Match) -> str:
            if check and not check(m.group()):
                return m.group()
            found[label] = found.get(label, 0) + 1
            return f"[{label}]"
        return pattern.sub(repl, s)

    text = sub("CARD", _CARD, text, luhn_valid)
    text = sub("SSN", _SSN, text)
    text = sub("EMAIL", _EMAIL, text)
    text = sub("PHONE", _PHONE, text)
    return text, found


def scan(text: str) -> dict[str, int]:
    return redact(text)[1]
