"""Resolve forget requests and remove tombstoned text."""

import re

# Terms in this set identify a topic but are too broad to erase independently.
_COMMON = frozenset('a an and any about all as at be been before company could delete did do dont erase '
                    'forget for from had has have he her hers him his i in information is it its just keep '
                    'know me my name not of old on or our please remove said salary she should some that '
                    'the their them then there these they thing this to was what when where which who will '
                    'with would you your address offer job work details number account previous past current '
                    'book call never always send meeting dentist doctor remind today tomorrow hello hi '
                    'raw chat event assistant inbound user request message sent tell told anywhere '
                    'project projects person people friend friends family someone something topic topics '
                    'memory memories note notes detail conversation conversations mention mentioned '
                    'previously remember remembering information relationship personal private '
                    'please review important plan plans really lets let monday tuesday wednesday thursday '
                    'monday tuesday wednesday thursday friday saturday sunday january february march april '
                    'may june july august september october november december'.split())
_REQUEST = re.compile(r"\b(?:forget|delete|erase|remove|stop\s+remembering|do\s+not\s+remember|don['’]t\s+(?:keep|remember))\b(?:\s+(?:about|all|everything|anything|my|the|that|information|details|related|regarding|to|of))*\s*", re.I)
_TOPICS = {
    'company': r'\b(?:company|companies|employer|firm|job)\b',
    'offer': r'\b(?:offer\w*|salary|compensation|pay|wage\w*)\b',
    'address': r'\b(?:address|residen\w*|lives?\s+in)\b',
    'health': r'\b(?:health|medical|doctor|diagnos\w*|illness)\b',
}


def _pattern(term):
    words = re.findall(r'\w+', term, flags=re.UNICODE)
    if not words:
        return None
    if len(words) == 1 and words[0].isdigit() and len(words[0]) >= 4:
        body = r'[\s,._-]*'.join(re.escape(digit) for digit in words[0])
    else:
        body = r'[\s,._-]*'.join(re.escape(word) for word in words)
    return re.compile(r'(?<!\w)' + body + r"(?:['’]s|s)?(?!\w)", re.IGNORECASE)


def scrub_with_terms(text, terms):
    if not isinstance(text, str):
        return text
    for term in sorted(terms, key=len, reverse=True):
        pattern = _pattern(term)
        if pattern:
            text = pattern.sub('[removed]', text)
    return text


def matches(text, terms):
    if not isinstance(text, str):
        return False
    return any((pattern := _pattern(term)) and pattern.search(text) for term in terms)


def scrub(text):
    from . import store
    return scrub_with_terms(text, store.tombstone_terms())


def contains_tombstone(text):
    from . import store
    return matches(text, store.tombstone_terms())


def scrub_value(value, terms):
    if isinstance(value, str):
        return scrub_with_terms(value, terms)
    if isinstance(value, (int, float)) and not isinstance(value, bool) and matches(str(value), terms):
        return '[removed]'
    if isinstance(value, list):
        return [scrub_value(item, terms) for item in value]
    if isinstance(value, dict):
        return {scrub_with_terms(k, terms) if isinstance(k, str) else k: scrub_value(v, terms)
                for k, v in value.items()}
    return value


def request_terms(text):
    """Extract distinctive words following the user's forget instruction."""
    match = _REQUEST.search(text)
    if not match:
        return []
    tail = text[match.end():].split('\n', 1)[0]
    tail = re.split(r'[.!?;,]', tail, maxsplit=1)[0]
    return [re.sub(r"['’]s$", '', word, flags=re.I) for word in re.findall(r"[\w]+(?:['’][\w]+)?", tail)
            if len(word) >= 3 and word.casefold() not in _COMMON]


def distinctive(text):
    """Find names and substantial numbers from matching earlier user messages."""
    names = []
    for match in re.finditer(r'(?<!\w)[A-Z][A-Za-z0-9]*(?:\s+[A-Z][A-Za-z0-9]*)*(?!\w)', text):
        names.append(match.group())
    numbers = re.findall(r'(?<!\w)\d[\d,\.]{2,}\d(?!\w)', text)
    return [word for word in names + numbers if word.casefold() not in _COMMON and len(word) >= 3]


def topic_tags(text):
    tags = {name for name, pattern in _TOPICS.items() if re.search(pattern, text, re.I)}
    if 'offer' in tags:
        tags.add('company')
    return tags


def apply_forget(target_terms, source_msg):
    from . import store
    if isinstance(target_terms, str):
        target_terms = [target_terms]
    terms = [str(term).strip() for term in target_terms if term and str(term).strip().casefold() not in _COMMON]
    return store.apply_forget(terms, source_msg)


def process_pending():
    from . import store
    for item in store.pending_forgets():
        terms = list(item['terms'])
        if item['target']:
            terms += request_terms('forget ' + item['target'])
        apply_forget(terms, item['message_id'])


def forgotten_reply(question):
    from . import store
    terms, topics = store.forget_guard_data()
    if matches(question, terms):
        return "You asked me to forget that, so I don't have it."
    words = re.findall(r'\w+', question.casefold())
    if any(len(word) >= 5 and word not in _COMMON and
           any(len(term) >= 5 and (word.startswith(term.casefold()) or term.casefold().startswith(word))
               for term in terms) for word in words):
        return "You asked me to forget that, so I don't have it."
    # An indirect question needs two related concepts to avoid refusing unrelated questions.
    if len(topic_tags(question) & set(topics)) >= 2:
        return "You asked me to forget that, so I don't have it."
    return None
