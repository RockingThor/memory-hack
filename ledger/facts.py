"""Normalization and supersession rules for extracted facts."""

import re

_ALIASES = {
    'resides_in': 'lives_in', 'live_in': 'lives_in', 'living_in': 'lives_in',
    'gym_schedule': 'gym_time', 'gym_at': 'gym_time',
    'dentist_time': 'dentist_appointment', 'deadline': 'migration_deadline',
    'reports_to': 'manager', 'allergy': 'allergies', 'allergic_to': 'allergies',
    'person': 'people',
}
_MULTI_VALUED = {'allergies', 'people'}


def normalize_relation(value):
    relation = re.sub(r'[^\w]+', '_', value.casefold()).strip('_')
    return _ALIASES.get(relation, relation)


def is_multi_valued(relation):
    return normalize_relation(relation) in _MULTI_VALUED


def normalize_text(value):
    return ' '.join(str(value).casefold().split())


def matches_tombstone(values, terms):
    from .forget import matches
    return matches(' '.join(str(value) for value in values if value is not None), terms)


def matches_appointment(fact, commitment):
    """Match a user's appointment fact using its relation, title and old date."""
    subject = normalize_text(fact['subject'] or '')
    people = normalize_text(commitment.get('attendees') or '')
    if subject not in ('user', 'self', 'me') and (not subject or subject not in people):
        return False
    title = normalize_text(commitment.get('title') or '')
    relation = normalize_relation(fact['relation'] or '')
    words = {word for word in re.findall(r'[a-z0-9]+', title)
             if len(word) >= 4 and word not in {'with', 'from', 'meeting', 'appointment', 'event'}}
    fact_text = normalize_text(' '.join(str(fact[field] or '') for field in ('relation', 'value', 'quote')))
    old_start = str(commitment.get('start') or '')
    title_match = any(re.search(r'(?<!\w)' + re.escape(word) + r'(?!\w)', fact_text) for word in words)
    date_match = bool(old_start and old_start[:10] in fact_text)
    relation_match = bool(title and normalize_relation(title) in relation)
    appointment_relation = any(word in relation for word in ('appointment', 'meeting', 'event', 'schedule'))
    return (relation_match or (title_match and (appointment_relation or date_match)) or
            (date_match and (appointment_relation or fact['kind'] == 'event')))
