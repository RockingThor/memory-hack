"""Deterministic updates to calendar, task and reminder commitments."""

import json

_OPERATIONS = {
    'add_event': ('event', 'add'), 'update_event': ('event', 'update'),
    'cancel_event': ('event', 'cancel'), 'rsvp_event': ('event', 'rsvp'),
    'add_task': ('task', 'add'), 'update_task': ('task', 'update'),
    'add_task_comment': ('task', 'comment'),
    'add_reminder': ('reminder', 'add'), 'complete_reminder': ('reminder', 'complete'),
}


def identify(op, data):
    operation = _OPERATIONS.get(op)
    if not operation:
        return None
    kind, action = operation
    key = data.get('key') if kind == 'task' else data.get('id')
    return (str(key), kind, action) if key is not None else None


def update(previous, operation, data, message_id, seq):
    """Return the new commitment and its prior values for storage."""
    key, kind, action = operation
    item = dict(previous) if previous else {'key': key, 'kind': kind}
    history = json.loads(item.get('history') or '[]')
    prior = {field: item.get(field) for field in ('title', 'start', 'end', 'status', 'reason', 'attendees')}
    details = json.loads(item.get('details') or '{}')
    if previous:
        history.append({'source_msg': message_id, 'previous': prior, 'details': details.copy()})
    details.update(data)

    fields = {'title': ('title', 'text'), 'start': ('start', 'due'), 'end': ('end',),
              'reason': ('reason', 'note'), 'attendees': ('attendees',)}
    for field, names in fields.items():
        for name in names:
            if name in data:
                value = data[name]
                item[field] = json.dumps(value, ensure_ascii=False) if isinstance(value, (list, dict)) else value
                break

    if kind == 'event' and action == 'update' and prior['start'] and 'start' in data and data['start'] != prior['start']:
        history[-1]['note'] = f"moved from {prior['start']}"
    if action == 'add':
        item['status'] = 'active' if kind == 'event' else data.get('status', 'open')
    elif action == 'cancel':
        item['status'] = 'cancelled'
    elif action == 'complete':
        item['status'] = 'done'
    elif action == 'rsvp':
        response = data.get('response')
        if response == 'declined':
            item['status'] = 'declined'
        elif response in ('accepted', 'tentative'):
            item['status'] = 'active'
    elif 'status' in data:
        item['status'] = data['status']

    item.update(kind=kind, source_msg=message_id, updated_seq=seq,
                history=json.dumps(history, ensure_ascii=False),
                details=json.dumps(details, ensure_ascii=False))
    return item
