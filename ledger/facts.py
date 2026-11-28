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
    text = ' '.join(normalize_text(value) for value in values if value is not None)
    for term in terms:
        normalized = normalize_text(term)
        if normalized and re.search(r'(?<!\w)' + re.escape(normalized) + r'(?!\w)', text):
            return True
    return False
