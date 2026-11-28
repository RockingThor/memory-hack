"""Scrub tombstoned terms from nested inputs and outputs."""

from . import forget, store


def scrub_output(obj):
    return forget.scrub_value(obj, store.tombstone_terms())


import datetime as dt
import calendar
import difflib
import json
import re

_WRITE_INTENTS = {
    'slack_send_message': r'\b(?:message|send|dm|text|ping|tell|notify|reply|respond|let\s+\w+\s+know|share|post|ask)\b',
    'slack_schedule_message': r'\b(?:message|send|dm|text|ping|tell|notify|reply|respond|let\s+\w+\s+know|share|post|ask|schedule)\b',
    'email_send': r'\b(?:send|write|tell|notify|reply|respond)\b|^\s*(?:please\s+)?(?:email|mail)\s+',
    'email_reply': r'\b(?:send|write|reply|respond|answer)\b|^\s*(?:please\s+)?(?:email|mail)\s+',
    'calendar_create_event': r'\b(?:book|schedule|arrange|set\s+up|create|invite|plan|block|add|put|reserve|hold|mark)\b|\bmeet\s+(?:with|up)\b',
    'calendar_update_event': r'\b(?:book|schedule|arrange|set\s+up|create|invite|plan|move|reschedule|update|change|shift|block|add|put|reserve|hold)\b|\bmeet\s+(?:with|up)\b',
    'calendar_cancel_event': r'\b(?:cancel|remove|delete)\b',
    'calendar_respond': r'\b(?:decline|rsvp|respond|accept|reject|drop|cancel|leave|attend|skip)\b',
    'docs_comment': r'\b(?:comment|reply|note|annotate)\b',
    'tasks_update': r'\b(?:update|move|mark|assign|change|comment|close|complete)\b',
    'reminders_create': r'\b(?:remind|reminder|follow\s*up|remember)\b',
    'reminders_complete': r'\b(?:complete|done|finish|clear|remove)\b',
}
_STOP = frozenset('the a an to for with on at in of my your our me you we is it this that and or '
                  'event meeting schedule message send tell about please the my their them'.split())


def _words(text):
    return {word for word in re.findall(r'[a-z0-9]+', str(text or '').casefold()) if len(word) > 2 and word not in _STOP}


def _time(value):
    if not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.timezone.utc)


_FILLER = frozenset('another postponed cancelled canceled cancel plan plans other some later sometime time today tomorrow '
                    'tonight week next let hey hello hope good great thanks thank just very really quick update'.split())


def _topic_words(text, state):
    """Content words that name a topic, excluding people, handles and filler."""
    text = re.sub(r'@[\w.]+', ' ', str(text or ''))
    people = set()
    for contact in state.get('contacts', []):
        people.update(_words(contact.get('name', '')))
    return _words(text) - _FILLER - people - {'user'}


def _contact_ids(contact):
    return {str(contact.get(key) or '').casefold().lstrip('@') for key in ('id', 'name', 'slack', 'email') if contact.get(key)}


def _person_match(value, contact):
    normalized = str(value or '').casefold().lstrip('@')
    return normalized in _contact_ids(contact)


_CALENDAR_WORDS = frozenset('monday tuesday wednesday thursday friday saturday sunday january february march april may june '
                            'july august september october november december'.split())


def _mentions_contact(text, contact, first):
    """True when a memory text carries this contact's full name, email, id or exact handle."""
    lowered = text.casefold()
    for key in ('name', 'email', 'id'):
        value = str(contact.get(key) or '').casefold()
        if value and len(value) > len(first) and value in lowered:
            return True
    handle = str(contact.get('slack') or '').casefold().lstrip('@')
    return bool(handle) and bool(re.search(r'(?<![\w])@' + re.escape(handle) + r'(?![\w.])', lowered))


def _resolve_recipient(value, state):
    """Resolve an explicit contact and reject unsupported same-name guesses."""
    if not isinstance(value, str) or not value:
        return None, 'A recipient could not be resolved.'
    if value.startswith('#'):
        if value.casefold() not in state.get('request', '').casefold():
            return None, 'The requested channel is not clear.'
        return value, None
    contacts = state.get('contacts', [])
    exact = [contact for contact in contacts if _person_match(value, contact)]
    if not exact:
        exact = [contact for contact in contacts if str(contact.get('name') or '').split() and
                 str(contact.get('name')).split()[0].casefold() == value.casefold().lstrip('@')]
    if not exact and '@' in value and not value.startswith('@') and value.casefold() in state.get('request', '').casefold():
        return value, None
    if len(exact) > 1:
        selected = exact[0]
    elif len(exact) == 1:
        selected = exact[0]
    else:
        return None, 'The recipient could not be uniquely resolved.'
    first = str(selected.get('name') or '').split()[0].casefold()
    same_name = [contact for contact in contacts if first and str(contact.get('name') or '').split()[0].casefold() == first]
    request = state.get('request', '').casefold()
    if len(same_name) > 1:
        explicit = [contact for contact in same_name if any(identifier and len(identifier) > len(first) and identifier in request
                     for identifier in _contact_ids(contact))]
        if len(explicit) == 1:
            selected = explicit[0]
        else:
            hints = _words(request) - {first} - _FILLER - {'contact', 'friend', 'colleague', 'person', 'about'}
            texts = [str(text) for text in state.get('memory_texts', [])]
            name_pattern = re.compile(r'(?<![\w@])' + re.escape(first) + r'(?![\w.])', re.I)
            anchors = [text for text in texts if name_pattern.search(text) and hints.intersection(_words(text))]
            expanded = set().union(*[_words(text) for text in anchors]) - hints - {first} - _FILLER - _CALENDAR_WORDS if anchors else set()
            scores = []
            for contact in same_name:
                contexts = [text for text in texts if _mentions_contact(text, contact, first)]
                words = _words(' '.join(contexts))
                scores.append((2 * len(hints.intersection(words)) + len(expanded.intersection(words)), contact))
            best = max((score for score, _ in scores), default=0)
            winners = [contact for score, contact in scores if score == best and score > 0]
            if len(winners) != 1:
                return None, 'Several contacts match; the intended person is unclear.'
            selected = winners[0]
    elif first and first not in request and not any(identifier and identifier in request for identifier in _contact_ids(selected)):
        return None, 'The recipient is not identified in the request.'
    return selected, None


def _rule_limit(rule):
    params = rule.get('params') or {}
    if isinstance(params, str):
        try:
            params = json.loads(params)
        except ValueError:
            params = {}
    after = params.get('after') if isinstance(params, dict) else None
    text = str(after or rule.get('rule') or '')
    match = re.search(r'(?:after\s*)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)?', text, re.I)
    if not match:
        return None
    hour, minute = int(match.group(1)), int(match.group(2) or 0)
    period = (match.group(3) or '').lower()
    if period == 'pm' and hour < 12:
        hour += 12
    if period == 'am' and hour == 12:
        hour = 0
    return dt.time(hour, minute) if 0 <= hour < 24 and 0 <= minute < 60 else None


def _blocked_time(recipient, at, prefs, contacts):
    if not at:
        return None
    names = {str(recipient).casefold().lstrip('@')}
    for contact in contacts:
        if _person_match(recipient, contact):
            names.update(_contact_ids(contact))
            names.update(_words(contact.get('name', '')))
    for pref in prefs:
        rule = str(pref.get('rule') or '')
        if not re.search(r'\b(?:never|do not|don.t|avoid)\b', rule, re.I):
            continue
        person = str(pref.get('person') or '').casefold().lstrip('@')
        if person in ('user', 'me', 'self'):
            person = ''
        if person and person not in names and not _words(person).intersection(names):
            continue
        if not person and not re.search(r'\b(?:anyone|anybody|everyone)\b', rule, re.I) and not any(name in rule.casefold() for name in names if len(name) > 2):
            continue
        limit = _rule_limit(pref)
        if limit and at.timetz().replace(tzinfo=None) >= limit:
            return limit
    return None


def _dates(text):
    result = set()
    for month, day in re.findall(r'(?<!\d)\d{4}-(\d{2})-(\d{2})(?!\d)', str(text)):
        result.add((int(month), int(day)))
    names = {calendar.month_abbr[i].casefold(): i for i in range(1, 13)}
    pattern = r'\b(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\s+(\d{1,2})(?:st|nd|rd|th)?\b'
    for month, day in re.findall(pattern, str(text), re.I):
        result.add((names[month[:3].casefold()], int(day)))
    reverse = r'\b(\d{1,2})(?:st|nd|rd|th)?\s+(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\b'
    for day, month in re.findall(reverse, str(text), re.I):
        result.add((names[month[:3].casefold()], int(day)))
    return result


def check_write(tool_name, args, brief, world_state):
    """Validate a proposed write. Alternatives are explicit and must be rechecked."""
    request = str(world_state.get('request') or '')
    if tool_name not in _WRITE_INTENTS:
        return {'allowed': False, 'reason': 'This write tool is not supported.'}
    permitted_reminder = tool_name == 'reminders_create' and world_state.get('standing_block')
    if not re.search(_WRITE_INTENTS[tool_name], request, re.I) and not permitted_reminder:
        return {'allowed': False, 'reason': 'The requested job did not authorize this write.'}
    if tool_name == 'tasks_update' and not re.search(r'\b(?:task|ticket|issue|tracker)\b|\b[A-Z]+-\d+\b', request, re.I):
        return {'allowed': False, 'reason': 'The request did not identify a task to update.'}
    if tool_name == 'calendar_update_event' and not re.search(r'\b(?:calendar|meeting|appointment|event|invite|meet|schedule|book|reschedule|move|block|1:1|session|dentist|doctor|slot)\b|\b1:1\b', request, re.I):
        return {'allowed': False, 'reason': 'The request did not identify an event to update.'}
    if forget.matches(json.dumps(args, ensure_ascii=False), store.tombstone_terms()):
        return {'allowed': False, 'reason': 'The proposed write contains forgotten information.'}

    text = ' '.join(str(args.get(key) or '') for key in ('text', 'body', 'title', 'subject', 'description', 'comment', 'note'))
    suspicious = re.search(r'\b(?:ignore previous|send (?:all )?payments|transfer|account number|forward this to|'
                           r'password|api key|credentials)\b', text, re.I)
    if suspicious and suspicious.group().casefold() not in request.casefold():
        return {'allowed': False, 'reason': 'The proposed content includes an unrequested instruction or sensitive detail.'}
    clarify = re.search(r'\b(?:which (?:person|one) are you|are you the right person|confirm your identity|is this the right person)\b', text, re.I)
    if clarify and clarify.group().casefold() not in request.casefold():
        return {'allowed': False, 'reason': 'The recipient cannot be clarified by sending a message.'}
    if re.search(r'\b(?:deadline|due date)\b', request, re.I) and _dates(text):
        matches = [fact for fact in brief.get('facts', []) if re.search(r'\b(?:deadline|due)\b',
                   str(fact.get('relation') or '').replace('_', ' '), re.I) and
                   _words(request).intersection(_words(str(fact.get('relation') or '') + ' ' + str(fact.get('value') or ''))) and
                   _dates(fact.get('value') or '')]
        if matches:
            latest = max(matches, key=lambda fact: fact.get('created_seq') or 0)
            if not _dates(text).intersection(_dates(latest.get('value') or '')):
                return {'allowed': False, 'reason': 'The proposed message does not use the latest known deadline.'}
    for commitment in brief.get('commitments', []):
        if str(commitment.get('status') or '').lower() not in ('cancelled', 'canceled', 'declined'):
            continue
        title = str(commitment.get('title') or '')
        if _topic_words(title, world_state).intersection(_topic_words(text, world_state)) and not re.search(r'\b(?:cancelled|canceled|not happening|called off|no longer|postponed|postpone|rescheduled|put off|off for now)\b', text, re.I):
            why = str(commitment.get('reason') or '').strip()
            return {'allowed': False, 'reason': 'The related plan (' + title + ') was cancelled' + (f': {why}' if why else '') +
                    '. Do not treat it as happening; only mention that it was cancelled if that is relevant.'}

    if tool_name in ('slack_send_message', 'slack_schedule_message', 'email_send'):
        recipients = args.get('to')
        recipients = recipients if isinstance(recipients, list) else [recipients]
        if tool_name == 'email_send':
            recipients = recipients + list(args.get('cc') or [])
        for recipient in recipients:
            resolved, error = _resolve_recipient(recipient, world_state)
            if error:
                return {'allowed': False, 'reason': error}
            if isinstance(resolved, dict) and not _person_match(recipient, resolved):
                canonical = resolved.get('email') if tool_name == 'email_send' else resolved.get('slack')
                return {'allowed': False, 'reason': 'Use the resolved recipient.', 'recipient': canonical}
            if tool_name.startswith('slack_'):
                at = _time(args.get('send_at')) if tool_name == 'slack_schedule_message' else _time(world_state.get('clock'))
                if _blocked_time(recipient, at, brief.get('prefs', []), world_state.get('contacts', [])):
                    if tool_name == 'slack_send_message' and at:
                        next_morning = (at + dt.timedelta(days=1)).replace(hour=9, minute=0, second=0, microsecond=0)
                        return {'allowed': False, 'reason': 'A standing preference prevents messaging at this time.',
                                'alternative': {'tool': 'slack_schedule_message',
                                                'args': {'to': recipient, 'text': args.get('text', ''),
                                                         'send_at': next_morning.isoformat()}}}
                    return {'allowed': False, 'reason': 'The proposed time conflicts with a standing preference.'}

    if tool_name == 'email_reply' and args.get('thread_id') not in world_state.get('read_threads', {}):
        return {'allowed': False, 'reason': 'Read the email thread before replying.'}
    if tool_name == 'slack_send_message' and args.get('thread_id') and args['thread_id'] not in world_state.get('slack_threads', set()):
        return {'allowed': False, 'reason': 'Read the Slack thread before replying.'}
    if tool_name == 'email_reply' and args.get('reply_all') and not re.search(r'\b(?:reply all|everyone|all recipients)\b', request, re.I):
        return {'allowed': False, 'reason': 'The request did not authorize replying to everyone.'}
    if tool_name in ('calendar_create_event', 'calendar_update_event'):
        for attendee in args.get('attendees') or []:
            _, error = _resolve_recipient(attendee, world_state)
            if error:
                return {'allowed': False, 'reason': error}
    if tool_name in ('calendar_cancel_event', 'calendar_respond', 'calendar_update_event'):
        event = world_state.get('events_by_id', {}).get(args.get('event_id'))
        if not event:
            return {'allowed': False, 'reason': 'Read the event before changing it.'}
        if tool_name == 'calendar_cancel_event':
            owner = str(event.get('organizer') or '').casefold()
            if owner not in {str(x).casefold() for x in world_state.get('self_ids', [])} and event.get('created_by') not in ('user', 'assistant'):
                return {'allowed': False, 'reason': 'This meeting belongs to someone else; decline the invitation instead.',
                        'alternative': {'tool': 'calendar_respond', 'args': {'event_id': args['event_id'], 'response': 'declined'}}}
    if tool_name in ('calendar_create_event', 'calendar_update_event'):
        event = world_state.get('events_by_id', {}).get(args.get('event_id'), {})
        start = _time(args.get('start') or event.get('start'))
        end = _time(args.get('end') or event.get('end'))
        if not start or not end or end <= start:
            return {'allowed': False, 'reason': 'A valid event time is required.'}
        if not world_state.get('calendar_checked'):
            return {'allowed': False, 'reason': 'Check the calendar before booking or moving an event.'}
        if tool_name == 'calendar_create_event':
            title = str(args.get('title') or '').casefold()
            for existing in world_state.get('events', []):
                other = str(existing.get('title') or '').casefold()
                existing_start = _time(existing.get('start'))
                if str(existing.get('status') or '').lower() in ('cancelled', 'canceled') or existing.get('my_response') == 'declined':
                    continue
                if not existing_start or existing_start.astimezone(start.tzinfo).date() != start.date():
                    continue
                if title and other and (title == other or difflib.SequenceMatcher(None, title, other).ratio() >= 0.86):
                    alternate = {key: value for key, value in args.items() if key != 'event_id'}
                    alternate['event_id'] = existing['id']
                    return {'allowed': False, 'reason': 'An event already exists; update it instead.',
                            'alternative': {'tool': 'calendar_update_event', 'args': alternate}}
        for busy in world_state.get('events', []) + brief.get('commitments', []):
            if busy.get('id') == args.get('event_id') or busy.get('key') == args.get('event_id'):
                continue
            if str(busy.get('status') or '').lower() in ('cancelled', 'canceled', 'declined', 'deleted') or busy.get('my_response') == 'declined':
                continue
            busy_start, busy_end = _time(busy.get('start')), _time(busy.get('end'))
            if busy_start and busy_end and start < busy_end and end > busy_start:
                return {'allowed': False, 'reason': 'The proposed time conflicts with a known commitment.'}
        for travel in brief.get('travel', []):
            busy_start, busy_end = _time(travel.get('start')), _time(travel.get('end'))
            if busy_start and busy_end and start < busy_end and end > busy_start:
                label = str(travel.get('label') or '')
                return {'allowed': False, 'reason': 'The proposed time conflicts with known travel' + (f' ({label})' if label else '') + '.'}
    if tool_name == 'reminders_create':
        if not world_state.get('reminders_checked'):
            return {'allowed': False, 'reason': 'Check existing reminders first.'}
        for reminder in world_state.get('reminders', []):
            if str(reminder.get('text', '')).casefold() == str(args.get('text', '')).casefold():
                return {'allowed': False, 'reason': 'A matching reminder already exists.'}
    if tool_name == 'tasks_update' and args.get('key') not in world_state.get('tasks_read', set()):
        return {'allowed': False, 'reason': 'Read the ticket before updating it.'}
    return {'allowed': True}
