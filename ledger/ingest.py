"""Classify and store incoming messages without calling a model."""

import json

from . import safety, store


def _event_text(message):
    data = message.get('data') or {}
    op = message.get('op', '')
    if op == 'add_message':
        header = ' '.join(str(x) for x in ('slack', data.get('channel') or data.get('to'), data.get('from')) if x)
        body = data.get('text', '')
    elif op == 'add_email':
        header = f"email from {data.get('from', '')} to {data.get('to', '')} subject {data.get('subject', '')}"
        body = data.get('body', '')
    else:
        header = op or 'event'
        body = json.dumps(data, ensure_ascii=False)
    if not isinstance(body, str):
        body = json.dumps(body, ensure_ascii=False)
    return f'[{header}] {body}'


def ingest(message):
    """Persist the message and return its assigned arrival sequence."""
    kind = message.get('type')
    source = message.get('source')
    op = message.get('op')
    data = message.get('data') or {}
    hits = []
    turns = []
    forget_request = False
    if kind == 'chat':
        lines = []
        safe_lines = []
        for turn in message.get('turns', []):
            role = turn.get('role', '')
            content = turn.get('content', '')
            if not isinstance(content, str):
                content = json.dumps(content, ensure_ascii=False)
            turn_hits = safety.quarantined_spans(content, untrusted=role != 'user')
            safe_content = safety.mask_spans(content, turn_hits)
            if role == 'user' and safety.is_forget_request(safe_content):
                forget_request = True
            hits.extend((span, 'untrusted instruction or account information') for _, _, span in turn_hits)
            turns.append({'role': role, 'safe_content': safe_content,
                          'cls': 'user_said' if role == 'user' else 'assistant'})
            lines.append(f'{role}: {content}')
            safe_lines.append(f'{role}: {safe_content}')
        text, safe_text = '\n'.join(lines), '\n'.join(safe_lines)
        cls = 'user_said' if any(t['role'] == 'user' for t in turns) else 'assistant'
    else:
        cls = {'user': 'user_action', 'assistant': 'assistant', 'inbound': 'inbound'}.get(source, 'inbound')
        text = _event_text(message)
        untrusted = source != 'user' or op == 'add_email' or 'doc' in (op or '')
        found = safety.quarantined_spans(text, untrusted=untrusted)
        safe_text = safety.mask_spans(text, found)
        hits.extend((span, 'untrusted instruction or account information') for _, _, span in found)
    author = data.get('from') or data.get('author')
    channel = data.get('channel') or data.get('to')
    if author is not None and not isinstance(author, str):
        author = json.dumps(author, ensure_ascii=False)
    if channel is not None and not isinstance(channel, str):
        channel = json.dumps(channel, ensure_ascii=False)
    record = {
        'id': message['id'], 'ts': message.get('ts'), 'type': kind, 'source': source,
        'op': op, 'cls': cls, 'author': author,
        'channel': channel, 'text': text, 'safe_text': safe_text,
        'turns': json.dumps(turns, ensure_ascii=False), 'payload': json.dumps(message, ensure_ascii=False),
        'forget_request': int(forget_request),
    }
    return store.ingest_message(record, hits, op, data)
