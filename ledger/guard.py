"""Scrub tombstoned terms from nested inputs and outputs."""

from . import forget, store


def scrub_output(obj):
    return forget.scrub_value(obj, store.tombstone_terms())
