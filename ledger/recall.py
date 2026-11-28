"""Read-only, bounded retrieval from the ledger's safe, sourced records."""

from collections import defaultdict
import calendar
import datetime as dt
import json
import re

from . import facts, forget, guard, store
from .tokens import estimate_tokens

_STOP = frozenset('a an and are as at be by can did do does for from has have how i in is it '
                  'me my of on or our the their this to was what when where which who will with '
                  'would you your about tell know please many much now current latest up anyone anybody '
                  'anything someone somebody something recently recent around should'.split())
_WEEKDAYS = {name.lower(): number for number, name in enumerate(calendar.day_name)}
_RELATIONS = {
    'allergy': {'allergies'}, 'allergies': {'allergies'}, 'allergic': {'allergies'},
    'sister': {'sister'}, 'brother': {'brother'}, 'cousin': {'cousin'},
    'flight': {'flight', 'flight_time', 'travel', 'travel_date', 'booked_flight', 'flight_booking'},
    'gym': {'gym_time', 'gym', 'gym_schedule'},
    'appointment': {'appointment', 'dentist_appointment', 'doctor_appointment'},
    'deadline': {'deadline', 'migration_deadline', 'due_date'},
    'routine': {'routine'},
}
_QUERY_ALIASES = {
    'ask': {'ask', 'asked', 'request', 'requested', 'please', 'review'},
    'asked': {'ask', 'asked', 'request', 'requested', 'please', 'review'},
    'meet': {'meet', 'meeting', 'coffee', 'catch'},
    'coming': {'coming', 'dinner', 'attend', 'hosting'},
    'important': {'important', 'priority', 'urgent', 'deadline'},
    'watch': {'watch', 'watched', 'watching', 'episode', 'episodes'},
    'watched': {'watch', 'watched', 'watching', 'episode', 'episodes'},
    'episodes': {'episode', 'episodes', 'watched', 'watching'},
    'trip': {'trip', 'travel', 'flight', 'gift'},
    'left': {'todo', 'pending', 'remaining'},
}


def _parse_time(value, zone=None):
    if not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    except (ValueError, TypeError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=zone or dt.timezone.utc)


def _tokens(text):
    return [word for word in re.findall(r"[\w]+", text.casefold().replace('_', ' ')) if len(word) > 1 and word not in _STOP]


def _window(question, now):
    """Return a half-open local datetime interval for an explicit date expression."""
    lower = question.casefold()
    day = now.date()
    iso = re.search(r'\b(\d{4}-\d{2}-\d{2})\b', lower)
    if iso:
        try:
            day = dt.date.fromisoformat(iso.group(1))
        except ValueError:
            return None
    elif re.search(r'\bnext week\b', lower):
        day += dt.timedelta(days=7 - day.weekday())
        start = dt.datetime.combine(day, dt.time.min, now.tzinfo)
        return start, start + dt.timedelta(days=7)
    elif re.search(r'\bthis week\b', lower):
        day -= dt.timedelta(days=day.weekday())
        start = dt.datetime.combine(day, dt.time.min, now.tzinfo)
        return start, start + dt.timedelta(days=7)
    elif re.search(r'\btomorrow\b', lower):
        day += dt.timedelta(days=1)
    elif re.search(r'\btoday\b', lower):
        pass
    else:
        weekday = next((number for name, number in _WEEKDAYS.items() if re.search(r'\b' + name + r'\b', lower)), None)
        ordinal = re.search(r'\bon\s+(?:the\s+)?(\d{1,2})(?:st|nd|rd|th)\b', lower)
        if weekday is not None:
            delta = (weekday - day.weekday()) % 7
            if re.search(r'\bnext\s+' + re.escape(calendar.day_name[weekday].lower()) + r'\b', lower) and delta == 0:
                delta = 7
            day += dt.timedelta(days=delta)
        elif ordinal:
            number = int(ordinal.group(1))
            for offset in range(13):
                month_index = day.year * 12 + day.month - 1 + offset
                year, month = divmod(month_index, 12)
                try:
                    candidate = dt.date(year, month + 1, number)
                except ValueError:
                    continue
                if candidate >= day:
                    day = candidate
                    break
            else:
                return None
        else:
            return None
    start = dt.datetime.combine(day, dt.time.min, now.tzinfo)
    return start, start + dt.timedelta(days=1)


def _name_info(question, names):
    lower = question.casefold()
    people = set()
    for name in names:
        if not isinstance(name, str) or not name.strip():
            continue
        name = name.strip()
        if name.casefold() in {'user', 'self', 'me', 'assistant'}:
            continue
        escaped = re.escape(name.casefold())
        person_context = re.search(r'\b(?:does|did|has|had|will)\s+' + escaped + r'(?!\w)', lower)
        possessive = re.search(r'(?<!\w)' + escaped + r"['’]s\b", lower)
        if name.startswith('@') or name[0].isupper() or person_context or possessive:
            people.add(name)
    people = sorted(people, key=str.casefold)
    matches = []
    for name in people:
        clean = name.lstrip('@')
        if re.search(r'(?<!\w)' + re.escape(clean.casefold()) + r'(?!\w)', lower):
            matches.append(name)
    # Exact full names override their first-name matches.
    full = [name for name in matches if ' ' in name.strip()]
    if full:
        selected_firsts = {name.lstrip('@').split()[0].casefold() for name in full}
        for name in people:
            first = name.lstrip('@').split()[0]
            if first.casefold() not in selected_firsts and re.search(r'(?<!\w)' + re.escape(first.casefold()) + r'(?!\w)', lower):
                full.append(name)
        unique = sorted(set(full), key=str.casefold)
        firsts = [name.lstrip('@').split()[0].casefold() for name in unique]
        if len(firsts) != len(set(firsts)):
            return 'ambiguous', unique
        return ('multiple', unique) if len(unique) > 1 else (unique[0], unique)
    else:
        for name in people:
            first = name.lstrip('@').split()[0]
            if len(first) > 1 and re.search(r'(?<!\w)' + re.escape(first.casefold()) + r'(?!\w)', lower):
                if name not in matches:
                    matches.append(name)
    if matches:
        unique = sorted(set(matches), key=str.casefold)
        if len(unique) > 1:
            firsts = [name.lstrip('@').split()[0].casefold() for name in unique]
            return ('ambiguous' if len(firsts) != len(set(firsts)) else 'multiple'), unique
        return unique[0], unique
    # Only infer an unknown person from a grammatical person slot or possessive.
    unknown = []
    ignored = set(_WEEKDAYS) | set(calendar.month_name[i].lower() for i in range(1, 13)) | {
        'what', 'which', 'when', 'where', 'who', 'how', 'does', 'did', 'is', 'are', 'am',
        'can', 'tell', 'my', 'i', 'today', 'tomorrow', 'next', 'this', 'the', 'user', 'do',
    }
    match = re.search(r"\b(?:does|did|has|had|will)\s+([a-z][\w-]*)(?:['’]s)?\b", lower)
    if not match:
        match = re.search(r"^\s*(?:is|was)\s+([a-z][\w-]*)\b|\bwho\s+is\s+([a-z][\w-]*)\b", lower)
    if match:
        candidate = next((group for group in match.groups() if group), '')
        if candidate and candidate not in ignored | _STOP | set(_RELATIONS) | {
                'he', 'she', 'they', 'his', 'her', 'their', 'anyone', 'someone', 'everyone',
                'anything', 'something', 'anybody', 'somebody', 'migration', 'calendar', 'locker',
                'dentist', 'schedule'}:
            unknown.append(candidate)
    if unknown:
        return 'unknown', unknown
    if re.search(r'\b(?:i|me|my|mine|myself)\b', lower):
        return 'user', []
    return None, []


def _score(text, query_tokens):
    present = set(_tokens(text or ''))
    return len(present.intersection(query_tokens))


def _sources(row, source_ids, raw, now):
    valid = []
    for source_id in source_ids:
        source = raw.get(source_id)
        if not source or source['redacted'] or not source['safe_text']:
            continue
        timestamp = _parse_time(source['ts'], now.tzinfo)
        if timestamp and timestamp <= now:
            valid.append(source_id)
    return valid


def _raw_text(row, owner):
    if row['type'] == 'chat':
        try:
            turns = json.loads(row['turns'] or '[]')
        except (ValueError, TypeError):
            return ''
        if turns:
            selected = [turn.get('safe_content', '') for turn in turns if turn.get('role') == 'user']
            return '\n'.join(text for text in selected if isinstance(text, str))
    text = row['safe_text'] or ''
    author, channel = row.get('author'), row.get('channel')
    match = re.match(r'\[slack [^\]]*\]\s*', text)
    if match and row.get('cls') == 'inbound' and author:
        where = 'the user in a direct message' if str(channel or '').startswith('@') else (channel or 'a channel')
        return f"{author} wrote to {where}: {text[match.end():]}"
    return text


def _within_window(item, window, zone):
    if not window:
        return True
    start = _parse_time(item.get('start'), zone)
    if not start:
        return False
    end = _parse_time(item.get('end'), zone) or start + dt.timedelta(microseconds=1)
    return start < window[1] and end > window[0]


def _fact_event_time(item, zone):
    if item.get('kind') != 'event':
        return None
    match = re.search(r'\b\d{4}-\d{2}-\d{2}(?:T\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:\d{2})?)?', str(item.get('value') or ''))
    return _parse_time(match.group(), zone) if match else None


def _line(kind, item):
    ids = ','.join(item['message_ids']) or '?'
    if kind == 'facts':
        line = f"[{ids}] {item['subject']} {item['relation']}: {item['value']}"
        if 'days_until' in item:
            line += f" ({item['days_until']} days from now)"
        for previous in item.get('previous', []):
            line += f"; previous {previous['value']} (until {previous.get('valid_to') or '?'}, [{','.join(previous['message_ids'])}])"
        return line
    if kind == 'commitments':
        line = f"[{ids}] {item.get('title') or item['kind']}: {item.get('start') or ''} {item.get('status') or ''} {item.get('reason') or ''}".strip()
        if 'days_until' in item:
            line += f" ({item['days_until']} days from now)"
        for previous in item.get('previous', []):
            line += f"; previous {previous['value']} (until {previous.get('valid_to') or '?'}, [{','.join(previous['message_ids'])}])"
        return line
    if kind == 'todos':
        return f"[{ids}] To-do for {item['owner']}: {item['text']} {item.get('due') or ''}".strip()
    if kind == 'prefs':
        line = f"[{ids}] Preference for {item.get('person') or 'user'}: {item['rule']}"
        if item.get('params') not in ('', '{}', 'null', None):
            line += f" {item['params']}"
        return line
    text = ' '.join(item['text'].split())
    return f"[{ids}] ({item['ts']}, {item['source_class']}) {text}"


def _clip(text, maximum):
    if estimate_tokens(text) <= maximum:
        return text
    low, high = 0, len(text)
    while low < high:
        middle = (low + high + 1) // 2
        if estimate_tokens(text[:middle] + '…') <= maximum:
            low = middle
        else:
            high = middle - 1
    return text[:low] + '…'


def retrieve(question, now):
    """Return relevant safe records and a context of at most 2,800 estimated tokens."""
    empty = {'facts': [], 'commitments': [], 'todos': [], 'prefs': [], 'messages': [],
             'context': '', 'evidence_ids': [], 'confidence': 'none', 'owner': None, 'candidates': []}
    current = _parse_time(now)
    if not current:
        return empty
    query_tokens = set(_tokens(question))
    expanded = set(query_tokens)
    for token in query_tokens:
        expanded.update(_RELATIONS.get(token, set()))
        expanded.update(_QUERY_ALIASES.get(token, set()))
    scoring_terms = expanded - set(_WEEKDAYS) - {'today', 'tomorrow', 'yesterday', 'week', 'weeks'}
    data = store.recall_snapshot(sorted(expanded))
    raw_all = {row['id']: row for row in data['raw']}
    raw = {key: row for key, row in raw_all.items()
           if not row['redacted'] and not row['forget_request'] and row['safe_text'] and
           (timestamp := _parse_time(row['ts'], current.tzinfo)) and timestamp <= current and
           not forget.matches(json.dumps(row, ensure_ascii=False), data['tombstones'])}
    raw_by_seq = {row['seq']: row for row in raw_all.values() if row.get('seq') is not None}
    source_map = defaultdict(list)
    for link in data['fact_sources']:
        source_map[link['fact_id']].append(link['message_id'])
    available_facts = []
    for row in data['facts']:
        if row['status'] == 'deleted' or not row['subject'] or not row['relation'] or not row['value']:
            continue
        created = raw_by_seq.get(row.get('created_seq'))
        if row.get('created_seq') is not None and (not created or created['id'] not in raw):
            continue
        source_ids = _sources(row, source_map[row['id']], raw, current)
        quote = facts.normalize_text(row.get('quote') or '')
        if not source_ids or not quote:
            continue
        if not any(quote in facts.normalize_text(_raw_text(raw[source_id], None)) for source_id in source_ids):
            continue
        item = dict(row, message_ids=source_ids)
        if forget.matches(json.dumps(item, ensure_ascii=False), data['tombstones']):
            continue
        available_facts.append(item)
    names = [row['subject'] for row in available_facts]
    for row in raw.values():
        author = row.get('author')
        if author:
            names.append(author if author.startswith('@') or author[0].isupper() else '@' + author)
    owner, named = _name_info(question, names)
    if re.search(r'\b(?:am|do|did|have|will|can|should)\s+i\b', question, re.I):
        owner = 'user'
    empty.update(owner=owner, candidates=named)
    if owner in ('ambiguous', 'unknown'):
        return guard.scrub_output(empty)

    fact_by_id = {row['id']: row for row in available_facts}
    successor_ids = {row['supersedes_id'] for row in available_facts if row.get('supersedes_id')}
    all_successors = {row['supersedes_id'] for row in data['facts'] if row.get('supersedes_id')}
    requested_relations = set()
    for token in query_tokens:
        requested_relations.update(_RELATIONS.get(token, set()))
    requested_relations = {facts.normalize_relation(relation) for relation in requested_relations}
    window = _window(question, current)
    candidates = []
    mismatch = []
    selected_fact_ids = set()

    for row in available_facts:
        if row['id'] in successor_ids:
            continue
        if row['status'] != 'active' and row['id'] not in all_successors:
            continue
        relation = facts.normalize_relation(row['relation'])
        relation_matches = relation in requested_relations or (
            any(relation.endswith('_' + requested) for requested in requested_relations
                if requested not in {'sister', 'brother', 'cousin', 'allergies'}))
        if requested_relations and not relation_matches:
            continue
        event_time = _fact_event_time(row, current.tzinfo)
        if window and event_time and not (window[0] <= event_time < window[1]):
            continue
        lexical = _score(' '.join(str(row.get(key) or '') for key in ('subject', 'relation', 'value', 'quote')), scoring_terms)
        relation_hit = bool(requested_relations and relation_matches)
        important = bool(re.search(r'\b(?:important|priority|urgent|keep in mind)\b', question, re.I) and row.get('salience'))
        if not lexical and not relation_hit and not important:
            continue
        subject = row['subject']
        correct_owner = (owner is None or subject.casefold() == owner.casefold() or
                         (owner == 'multiple' and subject.casefold() in {name.casefold() for name in named}))
        related_important = owner == 'user' and important and not requested_relations
        previous = []
        earlier = row.get('supersedes_id')
        visited = set()
        while earlier in fact_by_id and earlier not in visited:
            visited.add(earlier)
            old = fact_by_id[earlier]
            previous.append({'value': _clip(str(old['value']), 100), 'valid_to': old.get('valid_to'),
                             'message_ids': list(old['message_ids'])})
            earlier = old.get('supersedes_id')
        item = {'subject': subject, 'relation': relation, 'value': _clip(str(row['value']), 200),
                'kind': row.get('kind'), 'origin': row.get('origin'), 'quote': _clip(str(row['quote']), 200),
                'valid_from': row.get('valid_from'), 'message_ids': list(row['message_ids']),
                'owner': subject, 'salience': row.get('salience') or 0}
        if event_time and re.search(r'\bhow many days\b', question, re.I):
            item['days_until'] = (event_time.astimezone(current.tzinfo).date() - current.date()).days
        if previous:
            item['previous'] = previous[:3]
            for past in previous:
                item['message_ids'].extend(source for source in past['message_ids'] if source not in item['message_ids'])
        if not correct_owner and not related_important:
            if owner == 'user' and relation_hit:
                item['owner_mismatch'] = True
                mismatch.append(('facts', item, (lexical, item['salience'], row['created_seq'] or 0)))
            continue
        if related_important and not correct_owner:
            item['related'] = True
        priority = (2, item['salience'], lexical,
                    row['created_seq'] or 0, int(row['id'] in data['fact_ranks']))
        candidates.append(('facts', item, priority))
        selected_fact_ids.add(row['id'])

    for row in data['commitments']:
        if row['status'] == 'deleted':
            continue
        try:
            history = json.loads(row.get('history') or '[]')
        except (ValueError, TypeError):
            continue
        if not isinstance(history, list):
            continue
        item = dict(row)
        for entry in reversed(history):
            if not isinstance(entry, dict) or not isinstance(entry.get('previous'), dict):
                continue
            update = raw_all.get(entry.get('source_msg'))
            update_time = _parse_time(update['ts'], current.tzinfo) if update else None
            if update_time and update_time <= current:
                break
            item.update(entry['previous'])
        # Event source IDs are found from safe event text, never the original payload.
        source_ids = []
        for message in raw.values():
            if message.get('op') not in ('add_event', 'update_event', 'cancel_event', 'rsvp_event',
                                         'add_task', 'update_task', 'add_reminder', 'complete_reminder'):
                continue
            safe = message['safe_text'] or ''
            try:
                event_data = json.loads(safe.partition('] ')[2])
            except (ValueError, TypeError):
                continue
            if isinstance(event_data, dict) and str(event_data.get('key') or event_data.get('id') or '') == str(row['key']):
                source_ids.append(message['id'])
        if not source_ids:
            continue
        if not _within_window(item, window, current.tzinfo):
            continue
        lexical = _score(' '.join(str(item.get(key) or '') for key in ('kind', 'title', 'status', 'reason')), scoring_terms)
        calendar_query = bool(query_tokens & {'calendar', 'schedule', 'appointments', 'upcoming'})
        if not lexical and not calendar_query:
            continue
        if owner not in (None, 'user'):
            continue
        result = {'kind': item.get('kind'), 'title': _clip(str(item.get('title') or ''), 150),
                  'start': item.get('start'), 'end': item.get('end'), 'status': item.get('status'),
                  'reason': _clip(str(item.get('reason') or ''), 100), 'owner': 'user',
                  'message_ids': source_ids}
        previous = []
        for entry in reversed(history):
            if not isinstance(entry, dict) or not isinstance(entry.get('previous'), dict):
                continue
            update = raw.get(entry.get('source_msg'))
            old_start = entry['previous'].get('start')
            if not update or not old_start or old_start == result['start']:
                continue
            old_sources = [source for source in source_ids if raw[source]['seq'] < update['seq']]
            if old_sources:
                previous.append({'value': old_start, 'valid_to': update['ts'], 'message_ids': old_sources})
        if previous:
            result['previous'] = previous[:3]
        if re.search(r'\bhow many days\b', question, re.I) and result['start']:
            start = _parse_time(result['start'], current.tzinfo)
            if start:
                result['days_until'] = (start.astimezone(current.tzinfo).date() - current.date()).days
        if not forget.matches(json.dumps(result, ensure_ascii=False), data['tombstones']):
            candidates.append(('commitments', result, (2 if result['status'] not in ('cancelled', 'declined') else 1, 0,
                                                        lexical, max(raw[source]['seq'] for source in source_ids), 0)))

    for collection, kind in ((data['todos'], 'todos'), (data['prefs'], 'prefs')):
        for row in collection:
            if kind == 'todos' and str(row.get('status') or '').casefold() in (
                    'done', 'completed', 'deleted', 'closed', 'cancelled', 'canceled', 'resolved', 'archived'):
                continue
            if kind == 'prefs' and str(row.get('status') or 'active').casefold() != 'active':
                continue
            source = raw.get(row.get('source_msg'))
            if not source:
                continue
            text = row.get('text') if kind == 'todos' else row.get('rule')
            if not text or not _score(text, scoring_terms):
                continue
            item_owner = row.get('owner') if kind == 'todos' else row.get('person')
            item_owner = item_owner or 'user'
            if owner and item_owner.casefold() != owner.casefold() and not (
                    owner == 'multiple' and item_owner.casefold() in {name.casefold() for name in named}):
                continue
            if kind == 'todos':
                item = {'text': _clip(str(text), 180), 'owner': item_owner, 'due': row.get('due'),
                        'status': row.get('status'), 'message_ids': [row['source_msg']]}
            else:
                item = {'rule': _clip(str(text), 180), 'person': item_owner, 'owner': item_owner,
                        'kind': row.get('kind'), 'params': _clip(str(row.get('params') or ''), 100),
                        'message_ids': [row['source_msg']]}
            if not forget.matches(json.dumps(item, ensure_ascii=False), data['tombstones']):
                candidates.append((kind, item, (1, 0, _score(text, scoring_terms), source['seq'], 0)))

    historical_ids = {source for kind, item, _ in candidates if kind == 'facts'
                      for previous in item.get('previous', []) for source in previous['message_ids']}
    for message_id, rank in data['raw_ranks'].items():
        row = raw.get(message_id)
        if not row or message_id in historical_ids:
            continue
        if owner == 'user' and row['type'] != 'chat':
            personal = query_tokens & {'allergy', 'allergies', 'allergic', 'sister', 'brother', 'cousin'}
            if row['cls'] not in ('user_action', 'inbound') or (row['cls'] == 'inbound' and personal):
                continue
        if owner == 'multiple' and (row.get('author') or '').lstrip('@').casefold() not in {name.lstrip('@').casefold() for name in named}:
            continue
        if owner not in (None, 'user', 'multiple') and (row.get('author') or '').lstrip('@').casefold() != owner.lstrip('@').casefold():
            continue
        text = _raw_text(row, owner)
        lexical = _score(text, scoring_terms)
        if not lexical:
            continue
        # Relationship words must appear as words in the safe source, not just in FTS metadata.
        kinship = query_tokens & {'sister', 'brother', 'cousin'}
        if kinship and not (kinship & set(_tokens(text))):
            continue
        item = {'text': _clip(text, 300), 'owner': 'user' if row['type'] == 'chat' or row['cls'] == 'user_action' else row.get('author') or row['cls'],
                'source_class': row['cls'], 'ts': row['ts'], 'message_ids': [message_id]}
        if not forget.matches(json.dumps(item, ensure_ascii=False), data['tombstones']):
            candidates.append(('messages', item, (1, 0, lexical, row['seq'], -rank)))

    # One hop via a non-user subject or value, source message, or explicit date.
    initial_facts = [item for kind, item, _ in candidates if kind == 'facts']
    link_terms = set()
    link_sources = set()
    for item in initial_facts:
        link_sources.update(item['message_ids'])
        if item['value']:
            link_terms.update(word for word in _tokens(item['value']) if len(word) >= 4)
        link_terms.update(re.findall(r'\b\d{4}-\d{2}-\d{2}\b', item['value']))
        link_terms.update(re.findall(r'\b\d{4}-\d{2}-\d{2}\b', item['quote']))
    if initial_facts and not (query_tokens & {'sister', 'brother', 'cousin'}):
        for row in available_facts:
            if row['id'] in successor_ids or row['status'] != 'active':
                continue
            event_time = _fact_event_time(row, current.tzinfo)
            if window and event_time and not (window[0] <= event_time < window[1]):
                continue
            if row['id'] in selected_fact_ids or (owner == 'user' and row['subject'].casefold() != 'user'):
                continue
            shared_source = bool(link_sources.intersection(row['message_ids']))
            row_text = str(row['subject']) + ' ' + str(row['value']) + ' ' + str(row['quote'])
            linked = bool(shared_source or
                          link_terms.intersection(_tokens(row_text)) or
                          link_terms.intersection(re.findall(r'\b\d{4}-\d{2}-\d{2}\b', row_text)))
            if owner not in (None, 'user', 'multiple') and row['subject'].casefold() != owner.casefold():
                subject_terms = {term for term in _tokens(row['subject']) if len(term) >= 4}
                linked = linked and (shared_source or bool(subject_terms and subject_terms <= link_terms))
            if linked:
                item = {'subject': row['subject'], 'relation': facts.normalize_relation(row['relation']),
                        'value': _clip(str(row['value']), 200), 'kind': row.get('kind'), 'origin': row.get('origin'),
                        'quote': _clip(str(row['quote']), 200), 'valid_from': row.get('valid_from'),
                        'message_ids': list(row['message_ids']), 'owner': row['subject'], 'salience': row.get('salience') or 0}
                candidates.append(('facts', item, (0, item['salience'], 0, row['created_seq'] or 0, 0)))

    correct_facts = any(kind == 'facts' for kind, _, _ in candidates)
    if owner == 'user' and not correct_facts and mismatch:
        candidates = [(kind, item, (0, priority[1], priority[0], priority[2], 0)) for kind, item, priority in mismatch]
    candidates.sort(key=lambda entry: entry[2], reverse=True)
    if owner == 'multiple':
        best = []
        for name in named:
            match = next((candidate for candidate in candidates if candidate[0] == 'facts' and
                          candidate[1]['owner'].casefold() == name.casefold()), None)
            if match:
                best.append(match)
        candidates = best + [candidate for candidate in candidates if candidate not in best]

    result = dict(empty)
    result.update({name: [] for name in ('facts', 'commitments', 'todos', 'prefs', 'messages')})
    lines = []
    for kind, item, _ in candidates:
        line = _line(kind, item)
        # Keep individual items and their evidence compact even for long raw messages.
        line = _clip(line, 400)
        proposed = '\n'.join(lines + [line])
        if estimate_tokens(proposed) > 2800:
            continue
        result[kind].append(item)
        lines.append(line)
        for message_id in item['message_ids']:
            if message_id not in result['evidence_ids']:
                result['evidence_ids'].append(message_id)
    result['context'] = '\n'.join(lines)
    if any(item.get('owner_mismatch') for item in result['facts']) and not correct_facts:
        result['confidence'] = 'none'
    elif result['facts'] or result['commitments']:
        result['confidence'] = 'high'
    elif result['todos'] or result['prefs']:
        result['confidence'] = 'low'
    elif result['messages']:
        meaningful = scoring_terms - {'time', 'number', 'date', 'day', 'days', 'due', 'until', 'again'}
        if any(_score(item['text'], meaningful) for item in result['messages']):
            result['confidence'] = 'low'
    return guard.scrub_output(result)
