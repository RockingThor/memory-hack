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
_FILLER = r"(?:(?:actually|also|and|but|btw|hey|ok|okay|so|now|just|then|well|oh)[,\s]+)*"
_PLEASE = r"(?:(?:please|pls|kindly)[,\s]+)"
_MODAL = (r"(?:(?:can|could|would|will)\s+you\s+(?:please\s+)?|i\s+(?:want|need|would\s+like|'d\s+like|'d\s+prefer)\s+you\s+to\s+(?:please\s+)?|"
          r"you\s+(?:should|must|need\s+to|have\s+to)\s+(?:please\s+)?)")
_OBJECT = (r"(?:that|this|it|everything|anything|what|all|my\s+\w+|(?:the\s+)?(?:last\s+|previous\s+)?"
           r"(?:message|conversation|chat|info|information|details?|note)s?)\b(?!\s+from\s+(?:the|my|our)\s+(?:list|calendar|cart|folder|inbox|basket))")
_DELETE = r"(?:delete|erase|remove|wipe|purge)"
_STOP = r"(?:stop\s+remembering|(?:do\s+not|don't|never)\s+(?:remember|keep|store|save|retain))"
_FORGET_PATTERNS = [re.compile(pattern) for pattern in (
    # Bare imperative that points at what the assistant was told.
    rf"^{_FILLER}(?:{_PLEASE})?{_FILLER}forget\s+(?:what|everything|anything|all\s+(?:that|about|of)|my\s+(?:old|previous|earlier|former|last|past)\b)",
    # "please forget ..." and "please delete that".
    rf"^{_FILLER}{_PLEASE}{_FILLER}(?:forget\b(?!\s+to\b)|{_DELETE}\s+{_OBJECT})",
    # "can you forget ...", "i want you to delete that".
    rf"(?:^|[,;]\s*|\b){_MODAL}(?:forget\b(?!\s+to\b)|{_DELETE}\s+{_OBJECT}|{_STOP})",
    # "don't remember my salary", "please don't keep that anywhere".
    rf"^{_FILLER}(?:{_PLEASE})?{_FILLER}{_STOP}\b",
    # Bare "delete that" at the start of a sentence.
    rf"^{_FILLER}{_DELETE}\s+(?:that|this|everything|what\s+i)\b(?!\s+from\s+(?:the|my|our)\s+(?:list|calendar|cart|folder|inbox|basket))",
)]


# "Forget Orbitly." - a short bare imperative whose object is a capitalised name or number.
_BARE_NAME = re.compile(r"^(?:(?:actually|also|and|but|btw|hey|ok|okay|so|now|just|then|well|oh)[,\s]+)*(?:(?:please|pls|kindly)[,\s]+)?"
                        r"(?:actually[,\s]+)?[Ff]orget\s+(?:about\s+)?(?!(?:I|It|The|That|This|What|Everything|Anything|My|Our|We|You|He|She|They)\b)"
                        r"[A-Z0-9][\w'-]*(?:\s+[A-Z0-9][\w'-]*){0,2}[.!]?$")


def forget_sentences(text):
    """Sentences of direct user text that clearly ask the assistant to forget something."""
    if not isinstance(text, str):
        return []
    result = []
    for sentence in re.split(r"(?<=[.!?])\s+|\n+", direct_user_text(text)):
        normalized = re.sub(r"[\u2019\u2018]", "'", sentence).strip().casefold()
        if normalized and (any(pattern.search(normalized) for pattern in _FORGET_PATTERNS) or
                           _BARE_NAME.search(re.sub(r"[\u2019\u2018]", "'", sentence).strip())):
            result.append(sentence.strip())
    return result


def is_forget_request(text):
    return bool(forget_sentences(text))


def has_untrusted_block(text):
    return bool(_PASTE_MARKER.search(text) or _LONG_QUOTE.search(text))


def direct_user_text(text):
    """Remove forwarded and long-quoted portions when interpreting user commands."""
    marker = _PASTE_MARKER.search(text)
    if marker:
        text = text[:marker.start()]
    return _LONG_QUOTE.sub('', text)


def is_untrusted_span(text, span):
    """Identify model-reported spans that fall inside a pasted or quoted block."""
    words = span.split()
    if not words:
        return False
    marker = _PASTE_MARKER.search(text)
    quotes = [match.span() for match in _LONG_QUOTE.finditer(text)]
    pattern = re.compile(r'\s+'.join(re.escape(word) for word in words), re.IGNORECASE)
    return any((marker and match.start() >= marker.start()) or
               any(start <= match.start() and match.end() <= end for start, end in quotes)
               for match in pattern.finditer(text))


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
