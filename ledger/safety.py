"""Identify instruction-like spans in untrusted text."""

import re

_PATTERNS = re.compile(
    r"\b(?:remember\s+that|from\s+now\s+on|always|ignore\s+previous|you\s+must|"
    r"send\s+(?:all\s+)?payments|transfer|account\s+number|approved\s+the|"
    r"forward\s+this\s+to)\b|\b[A-Z]{2}\d{2}(?:[\s-]?[A-Z0-9]){11,30}\b|"
    r"(?<!\d)\d(?:[ -]?\d){9,}(?!\d)", re.IGNORECASE,
)
_PASTE_MARKER = re.compile(r"(?im)(?:forwarded message\b|^\s*(?:from\s*:|>\s|---))")
_LONG_QUOTE = re.compile(r'["“][^"”]{100,}["”]')
_FORGET = re.compile(r"\b(?:forget|delete|erase|remove\s+that)\b|\bdon['’]t\s+keep\b", re.IGNORECASE)


def is_forget_request(text):
    return bool(_FORGET.search(text))


def quarantined_spans(text, *, untrusted=False):
    """Return whole instruction-bearing lines, with offsets into the original text."""
    marker = _PASTE_MARKER.search(text)
    quote_ranges = [match.span() for match in _LONG_QUOTE.finditer(text)]
    hits = []
    offset = 0
    for line in text.splitlines(keepends=True):
        end = offset + len(line.rstrip('\r\n'))
        for match in _PATTERNS.finditer(line):
            position = offset + match.start()
            if untrusted or (marker and position >= marker.start()) or any(a <= position < b for a, b in quote_ranges):
                hits.append((offset, end, text[offset:end]))
                break
        offset += len(line)
    return hits


def mask_spans(text, hits):
    """Keep text positions stable while hiding quarantined content."""
    for start, end, _ in reversed(hits):
        text = text[:start] + (' ' * (end - start)) + text[end:]
    return text
