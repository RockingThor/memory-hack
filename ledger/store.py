"""SQLite storage for the ledger."""

from contextlib import contextmanager
import os
import sqlite3
import threading
import hashlib

from . import commitments, facts, safety
import json
import re

_lock = threading.RLock()
_path = os.environ.get("LEDGER_DB", "/tmp/ledger.db")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS raw (
    id TEXT PRIMARY KEY, ts TEXT, type TEXT, source TEXT, op TEXT, cls TEXT,
    author TEXT, channel TEXT, text TEXT, redacted INTEGER DEFAULT 0, seq INTEGER,
    safe_text TEXT, turns TEXT, payload TEXT, forget_request INTEGER DEFAULT 0,
    extraction_calls INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS facts (
    id INTEGER PRIMARY KEY, subject TEXT, relation TEXT, value TEXT, kind TEXT,
    origin TEXT, salience INTEGER DEFAULT 0, quote TEXT, valid_from TEXT,
    valid_to TEXT, supersedes_id INTEGER, status TEXT DEFAULT 'active', created_seq INTEGER
);
CREATE TABLE IF NOT EXISTS fact_sources (fact_id INTEGER, message_id TEXT);
CREATE TABLE IF NOT EXISTS commitments (
    key TEXT PRIMARY KEY, kind TEXT, title TEXT, start TEXT, end TEXT, status TEXT,
    reason TEXT, attendees TEXT, source_msg TEXT, updated_seq INTEGER, history TEXT, details TEXT
);
CREATE TABLE IF NOT EXISTS todos (
    id INTEGER PRIMARY KEY, text TEXT, owner TEXT, due TEXT, status TEXT, source_msg TEXT
);
CREATE TABLE IF NOT EXISTS standing_prefs (
    id INTEGER PRIMARY KEY, rule TEXT, person TEXT, kind TEXT, params TEXT, source_msg TEXT,
    status TEXT DEFAULT 'active'
);
CREATE TABLE IF NOT EXISTS tombstones (id INTEGER PRIMARY KEY, term TEXT, kind TEXT, source_msg TEXT);
CREATE TABLE IF NOT EXISTS quarantine (id INTEGER PRIMARY KEY, message_id TEXT, span TEXT, reason TEXT);
CREATE TABLE IF NOT EXISTS pending_forgets (id INTEGER PRIMARY KEY, message_id TEXT, target TEXT, terms TEXT);
CREATE TABLE IF NOT EXISTS forget_topics (topic TEXT PRIMARY KEY);
CREATE VIRTUAL TABLE IF NOT EXISTS raw_fts USING fts5(text, id UNINDEXED);
CREATE VIRTUAL TABLE IF NOT EXISTS facts_fts USING fts5(subject, relation, value, quote, fact_id UNINDEXED);
CREATE TRIGGER IF NOT EXISTS raw_insert_fts AFTER INSERT ON raw BEGIN
    INSERT INTO raw_fts(rowid, text, id) VALUES (new.rowid, new.text, new.id);
END;
CREATE TRIGGER IF NOT EXISTS raw_update_fts AFTER UPDATE ON raw BEGIN
    DELETE FROM raw_fts WHERE rowid = old.rowid;
    INSERT INTO raw_fts(rowid, text, id) VALUES (new.rowid, new.text, new.id);
END;
CREATE TRIGGER IF NOT EXISTS raw_delete_fts AFTER DELETE ON raw BEGIN
    DELETE FROM raw_fts WHERE rowid = old.rowid;
END;
DROP TRIGGER IF EXISTS facts_insert_fts;
DROP TRIGGER IF EXISTS facts_update_fts;
CREATE TRIGGER facts_insert_fts AFTER INSERT ON facts WHEN new.status != 'deleted' BEGIN
    INSERT INTO facts_fts(rowid, subject, relation, value, quote, fact_id)
    VALUES (new.id, new.subject, new.relation, new.value, new.quote, new.id);
END;
CREATE TRIGGER facts_update_fts AFTER UPDATE ON facts BEGIN
    DELETE FROM facts_fts WHERE rowid = old.id;
    INSERT INTO facts_fts(rowid, subject, relation, value, quote, fact_id)
    SELECT new.id, new.subject, new.relation, new.value, new.quote, new.id WHERE new.status != 'deleted';
END;
CREATE TRIGGER IF NOT EXISTS facts_delete_fts AFTER DELETE ON facts BEGIN
    DELETE FROM facts_fts WHERE rowid = old.id;
END;
"""

_DROP = """
DROP TABLE IF EXISTS raw;
DROP TABLE IF EXISTS facts;
DROP TABLE IF EXISTS fact_sources;
DROP TABLE IF EXISTS commitments;
DROP TABLE IF EXISTS todos;
DROP TABLE IF EXISTS standing_prefs;
DROP TABLE IF EXISTS tombstones;
DROP TABLE IF EXISTS quarantine;
DROP TABLE IF EXISTS pending_forgets;
DROP TABLE IF EXISTS forget_topics;
DROP TABLE IF EXISTS raw_fts;
DROP TABLE IF EXISTS facts_fts;
"""


@contextmanager
def _connection():
    with _lock:
        connection = sqlite3.connect(_path, timeout=30)
        connection.row_factory = sqlite3.Row
        try:
            with connection:
                yield connection
        finally:
            connection.close()


def init(path=None):
    """Open or create the database at path, preserving any existing rows."""
    global _path
    with _lock:
        _path = os.fspath(path) if path is not None else os.environ.get("LEDGER_DB", "/tmp/ledger.db")
        with _connection() as connection:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA + "\nCOMMIT;")
            columns = {row['name'] for row in connection.execute('PRAGMA table_info(raw)')}
            for name, definition in (('safe_text', 'TEXT'), ('turns', 'TEXT'),
                                     ('payload', 'TEXT'), ('forget_request', 'INTEGER DEFAULT 0'),
                                     ('extraction_calls', 'INTEGER DEFAULT 0')):
                if name not in columns:
                    connection.execute(f'ALTER TABLE raw ADD COLUMN {name} {definition}')
            columns = {row['name'] for row in connection.execute('PRAGMA table_info(commitments)')}
            for name in ('history', 'details'):
                if name not in columns:
                    connection.execute(f'ALTER TABLE commitments ADD COLUMN {name} TEXT')
            columns = {row['name'] for row in connection.execute('PRAGMA table_info(standing_prefs)')}
            if 'status' not in columns:
                connection.execute("ALTER TABLE standing_prefs ADD COLUMN status TEXT DEFAULT 'active'")


def reset():
    """Atomically replace the ledger tables and indexes with empty ones."""
    with _connection() as connection:
        connection.executescript("BEGIN IMMEDIATE;\n" + _DROP + _SCHEMA + "\nCOMMIT;")


def insert_raw(id, ts=None, type=None, source=None, op=None, cls=None,
               author=None, channel=None, text=None, redacted=0):
    """Insert a raw record and assign its arrival sequence."""
    with _connection() as connection:
        connection.execute("BEGIN IMMEDIATE")
        seq = connection.execute("SELECT COALESCE(MAX(seq), 0) + 1 FROM raw").fetchone()[0]
        connection.execute(
            "INSERT INTO raw (id, ts, type, source, op, cls, author, channel, text, redacted, seq) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (id, ts, type, source, op, cls, author, channel, text, redacted, seq),
        )
        return seq


def search_raw(query, limit):
    """Search indexed raw text using an FTS5 query."""
    with _connection() as connection:
        rows = connection.execute(
            "SELECT raw.* FROM raw_fts JOIN raw ON raw.rowid = raw_fts.rowid "
            "WHERE raw_fts MATCH ? AND raw.redacted = 0 ORDER BY rank LIMIT ?",
            (query, limit),
        ).fetchall()
        return [dict(row) for row in rows]


def latest_state():
    """Return the timestamp and sequence of the latest stored message."""
    with _connection() as connection:
        row = connection.execute('SELECT ts, seq FROM raw ORDER BY seq DESC LIMIT 1').fetchone()
        return (row['ts'], row['seq']) if row else (None, 0)


def ingest_message(record, hits, op, data):
    """Commit the raw message, quarantine entries and world update together."""
    with _connection() as connection:
        connection.execute('BEGIN IMMEDIATE')
        seq = connection.execute('SELECT COALESCE(MAX(seq), 0) + 1 FROM raw').fetchone()[0]
        connection.execute(
            'INSERT INTO raw (id, ts, type, source, op, cls, author, channel, text, '
            'safe_text, turns, payload, forget_request, redacted, seq) '
            'VALUES (:id, :ts, :type, :source, :op, :cls, :author, :channel, :text, '
            ':safe_text, :turns, :payload, :forget_request, :redacted, :seq)',
            {'redacted': 0, **record, 'seq': seq})
        connection.executemany(
            'INSERT INTO quarantine (message_id, span, reason) VALUES (?, ?, ?)',
            [(record['id'], span, reason) for span, reason in hits])
        operation = commitments.identify(op, data)
        if operation and not record.get('redacted'):
            previous = connection.execute('SELECT * FROM commitments WHERE key = ?', (operation[0],)).fetchone()
            if previous and previous['status'] == 'deleted':
                return seq
            item = commitments.update(previous, operation, data, record['id'], seq)
            if previous and op == 'update_event' and data.get('start') and data['start'] != previous['start']:
                for fact in connection.execute("SELECT * FROM facts WHERE status = 'active'").fetchall():
                    if facts.matches_appointment(fact, dict(previous)):
                        connection.execute("UPDATE facts SET status = 'superseded', valid_to = ? WHERE id = ?",
                                           (data['start'], fact['id']))
            fields = ('key', 'kind', 'title', 'start', 'end', 'status', 'reason',
                      'attendees', 'source_msg', 'updated_seq', 'history', 'details')
            values = [item.get(field) for field in fields]
            connection.execute(
                'INSERT INTO commitments (key, kind, title, start, end, status, reason, attendees, source_msg, updated_seq, history, details) '
                'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) '
                'ON CONFLICT(key) DO UPDATE SET kind=excluded.kind, title=excluded.title, '
                'start=excluded.start, end=excluded.end, status=excluded.status, reason=excluded.reason, '
                'attendees=excluded.attendees, source_msg=excluded.source_msg, '
                'updated_seq=excluded.updated_seq, history=excluded.history, details=excluded.details', values)
        return seq


def extraction_input(message_id):
    """Expose only ingestion metadata and text approved for extraction."""
    with _connection() as connection:
        row = connection.execute(
            'SELECT id, ts, type, cls, op, seq, safe_text, turns, forget_request, redacted '
            'FROM raw WHERE id = ?', (message_id,)).fetchone()
        return dict(row) if row else None


def known_entities(limit=20):
    from . import forget
    with _connection() as connection:
        terms = [row['term'] for row in connection.execute('SELECT term FROM tombstones') if row['term']]
        rows = connection.execute(
            "SELECT subject FROM facts WHERE status = 'active' AND subject IS NOT NULL "
            "GROUP BY lower(subject) ORDER BY MAX(created_seq) DESC LIMIT ?", (limit,)).fetchall()
        return [row['subject'][:100] for row in rows if not forget.matches(row['subject'], terms)]


def record_extraction_call(message_id):
    with _connection() as connection:
        connection.execute('UPDATE raw SET extraction_calls = extraction_calls + 1 WHERE id = ?', (message_id,))


def complete_matching_todos(row):
    """Complete a to-do only when a completion identifies the same item."""
    if row['type'] == 'chat':
        text = '\n'.join(safety.direct_user_text(turn.get('safe_content', '')) for turn in json.loads(row['turns'] or '[]')
                         if turn.get('role') == 'user' and turn.get('cls') == 'user_said')
    else:
        text = row['safe_text'] or '' if row['cls'] == 'user_action' and row['op'] not in ('add_email', 'add_doc', 'update_doc', 'add_doc_comment') else ''
    is_completion = bool(re.search(r'\b(?:done|completed|finished|resolved)\b', text, re.IGNORECASE))
    with _connection() as connection:
        commitment = connection.execute(
            "SELECT title, status FROM commitments WHERE source_msg = ? AND kind IN ('task', 'reminder')",
            (row['id'],)).fetchone()
        title = ''
        if commitment and str(commitment['status']).casefold() in ('done', 'completed', 'closed', 'resolved'):
            title = facts.normalize_text(commitment['title'] or '')
        if not is_completion and not title:
            return
        for todo in connection.execute("SELECT id, text FROM todos WHERE status IS NULL OR lower(status) NOT IN ('done', 'completed')"):
            todo_text = facts.normalize_text(todo['text'] or '')
            if todo_text and ((is_completion and todo_text in facts.normalize_text(text)) or
                              (title and (title == todo_text or title in todo_text or todo_text in title))):
                connection.execute("UPDATE todos SET status = 'done' WHERE id = ?", (todo['id'],))


def save_extraction(row, extracted_facts, todos, prefs, forget, injections, safe_text):
    """Apply a validated extraction as one transaction, including source links."""
    with _connection() as connection:
        connection.execute('BEGIN IMMEDIATE')
        tombstones = [r['term'] for r in connection.execute('SELECT term FROM tombstones') if r['term']]
        for item in extracted_facts:
            if facts.matches_tombstone(item.values(), tombstones):
                continue
            subject = item['subject'].strip()
            relation = facts.normalize_relation(item['relation'])
            value = item['value'].strip()
            existing = connection.execute(
                "SELECT * FROM facts WHERE lower(subject) = lower(?) AND status = 'active' ORDER BY id DESC",
                (subject,)).fetchall()
            same_relation = [old for old in existing if facts.normalize_relation(old['relation'] or '') == relation]
            duplicate = next((old for old in same_relation if facts.normalize_text(old['value']) == facts.normalize_text(value)), None)
            if duplicate:
                connection.execute('INSERT INTO fact_sources (fact_id, message_id) '
                                   'SELECT ?, ? WHERE NOT EXISTS (SELECT 1 FROM fact_sources WHERE fact_id = ? AND message_id = ?)',
                                   (duplicate['id'], row['id'], duplicate['id'], row['id']))
                continue
            valid_from = item.get('valid_from') if isinstance(item.get('valid_from'), str) and item['valid_from'].strip() else row['ts']
            supersedes = None
            if same_relation and not facts.is_multi_valued(relation):
                supersedes = same_relation[0]['id']
                for old in same_relation:
                    connection.execute("UPDATE facts SET valid_to = ?, status = 'superseded' WHERE id = ?",
                                       (valid_from, old['id']))
            salience = 1 if item.get('salience') in (1, True, '1') else 0
            valid_to = item.get('valid_to') if isinstance(item.get('valid_to'), str) else None
            cursor = connection.execute(
                'INSERT INTO facts (subject, relation, value, kind, origin, salience, quote, valid_from, valid_to, supersedes_id, created_seq) '
                'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                (subject, relation, value, item['kind'], item['origin'], salience, item['quote'], valid_from,
                 valid_to, supersedes, row['seq']))
            connection.execute('INSERT INTO fact_sources (fact_id, message_id) VALUES (?, ?)', (cursor.lastrowid, row['id']))
        for item in todos:
            text = item.get('text')
            if not isinstance(text, str) or not text.strip() or facts.matches_tombstone(item.values(), tombstones):
                continue
            owner = item.get('owner') if isinstance(item.get('owner'), str) else None
            due = item.get('due') if isinstance(item.get('due'), str) else None
            connection.execute("INSERT INTO todos (text, owner, due, status, source_msg) VALUES (?, ?, ?, 'open', ?)",
                               (text.strip(), owner, due, row['id']))
        for item in prefs:
            rule = item.get('rule')
            if not isinstance(rule, str) or not rule.strip() or facts.matches_tombstone(item.values(), tombstones):
                continue
            person = item.get('person') if isinstance(item.get('person'), str) else None
            kind = item.get('kind') if isinstance(item.get('kind'), str) else None
            params = json.dumps(item.get('params'), ensure_ascii=False)
            connection.execute('INSERT INTO standing_prefs (rule, person, kind, params, source_msg) VALUES (?, ?, ?, ?, ?)',
                               (rule.strip(), person, kind, params, row['id']))
        if row['forget_request'] or forget:
            saved = False
            for item in forget:
                target = item.get('target')
                if not isinstance(target, str):
                    target = None
                terms = item.get('terms')
                terms = [term for term in terms if isinstance(term, str) and term.strip() and
                         facts.normalize_text(term) in facts.normalize_text(safe_text)] if isinstance(terms, list) else []
                if isinstance(target, str) and facts.normalize_text(target) not in facts.normalize_text(safe_text):
                    target = None
                if target or terms:
                    connection.execute('INSERT INTO pending_forgets (message_id, target, terms) VALUES (?, ?, ?)',
                                       (row['id'], target, json.dumps(terms, ensure_ascii=False)))
                    saved = True
            if not saved:
                connection.execute('INSERT INTO pending_forgets (message_id, target, terms) VALUES (?, NULL, ?)',
                                   (row['id'], '[]'))
        for span in injections:
            connection.execute('INSERT INTO quarantine (message_id, span, reason) VALUES (?, ?, ?)',
                               (row['id'], span, 'instruction identified in untrusted content'))
        if injections:
            connection.execute('UPDATE raw SET safe_text = ?, turns = ? WHERE id = ?',
                               (row['safe_text'], row['turns'], row['id']))


def tombstone_terms():
    with _connection() as connection:
        return [row['term'] for row in connection.execute('SELECT term FROM tombstones') if row['term']]


def forget_guard_data():
    with _connection() as connection:
        terms = [r['term'] for r in connection.execute('SELECT term FROM tombstones') if r['term']]
        topics = [r['topic'] for r in connection.execute('SELECT topic FROM forget_topics')]
        return terms, topics


def pending_forgets():
    with _connection() as connection:
        rows = connection.execute('SELECT message_id, target, terms FROM pending_forgets ORDER BY id').fetchall()
        return [{'message_id': row['message_id'], 'target': row['target'],
                 'terms': json.loads(row['terms'] or '[]')} for row in rows]


def apply_forget(target_terms, source_msg):
    """Resolve related terms and redact all affected state in one transaction."""
    from . import forget

    with _connection() as connection:
        connection.execute('BEGIN IMMEDIATE')
        source = connection.execute('SELECT seq, safe_text FROM raw WHERE id = ?', (source_msg,)).fetchone()
        source_seq = source['seq'] if source else 9223372036854775807
        terms = {term.strip() for term in target_terms if isinstance(term, str) and term.strip()}
        recent = connection.execute(
            "SELECT id, safe_text, turns FROM raw WHERE type = 'chat' AND seq < ? ORDER BY seq DESC LIMIT 20",
            (source_seq,)).fetchall()
        matched_ids = set()
        if terms:
            fts_query = ' OR '.join('"' + term.replace('"', '""') + '"' for term in terms)
            matched_ids = {row['id'] for row in connection.execute(
                'SELECT raw.id FROM raw_fts JOIN raw ON raw.rowid = raw_fts.rowid '
                'WHERE raw_fts MATCH ? AND raw.seq < ?', (fts_query, source_seq))}
        contexts = []
        for row in recent:
            turns = json.loads(row['turns'] or '[]')
            user_text = '\n'.join(t.get('safe_content', '') for t in turns if t.get('role') == 'user')
            if user_text and (row['id'] in matched_ids or forget.matches(user_text, terms)):
                contexts.append(user_text)
        if not contexts and not terms:
            request_text = source['safe_text'] or '' if source else ''
            requested_topics = forget.topic_tags(request_text)
            for row in recent:
                turns = json.loads(row['turns'] or '[]')
                user_text = '\n'.join(t.get('safe_content', '') for t in turns if t.get('role') == 'user')
                if user_text and ((requested_topics and requested_topics & forget.topic_tags(user_text)) or
                                  (not requested_topics and re.search(r'\b(?:it|that|this|them|those)\b', request_text, re.I))):
                    contexts.append(user_text)
                    break
        for text in contexts:
            terms.update(forget.distinctive(text))
        for term in list(terms):
            if ' ' in term:
                terms.update(word for word in re.findall(r'\w+', term)
                             if len(word) >= 3 and word.casefold() not in forget._COMMON)
        # Guard the database even if callers supply arbitrary terms.
        terms = {term for term in terms if len(term) >= 3 and
                 any(word.casefold() not in forget._COMMON for word in re.findall(r'\w+', term))}
        topics = set()
        for text in contexts:
            topics.update(forget.topic_tags(text))
        if source:
            topics.update(forget.topic_tags(source['safe_text'] or ''))
        for topic in topics:
            connection.execute('INSERT OR IGNORE INTO forget_topics (topic) VALUES (?)', (topic,))
        existing = {row['term'].casefold() for row in connection.execute('SELECT term FROM tombstones') if row['term']}
        for term in sorted(terms):
            if term.casefold() not in existing:
                connection.execute("INSERT INTO tombstones (term, kind, source_msg) VALUES (?, 'forget', ?)",
                                   (term, source_msg))
                existing.add(term.casefold())

        affected = set()
        for row in connection.execute('SELECT id, text, safe_text, turns, payload, author, channel FROM raw').fetchall():
            fields = [row['text'], row['safe_text'], row['turns'], row['payload'], row['author'], row['channel']]
            if not any(forget.matches(value or '', terms) for value in fields):
                continue
            affected.add(row['id'])
            turns = forget.scrub_value(json.loads(row['turns'] or '[]'), terms)
            payload = forget.scrub_value(json.loads(row['payload']), terms) if row['payload'] else None
            connection.execute('UPDATE raw SET text = ?, safe_text = ?, turns = ?, payload = ?, author = ?, channel = ?, redacted = 1 WHERE id = ?',
                               (forget.scrub_with_terms(row['text'], terms), forget.scrub_with_terms(row['safe_text'], terms),
                                json.dumps(turns, ensure_ascii=False), json.dumps(payload, ensure_ascii=False) if payload is not None else None,
                                forget.scrub_with_terms(row['author'], terms), forget.scrub_with_terms(row['channel'], terms), row['id']))

        deleted_facts = set()
        for row in connection.execute('SELECT * FROM facts').fetchall():
            sources = {r['message_id'] for r in connection.execute('SELECT message_id FROM fact_sources WHERE fact_id = ?', (row['id'],))}
            if sources & affected or forget.matches(' '.join(str(v or '') for v in row), terms):
                deleted_facts.add(row['id'])
        changed = True
        while changed:
            changed = False
            for row in connection.execute('SELECT id, supersedes_id FROM facts WHERE supersedes_id IS NOT NULL'):
                if row['supersedes_id'] in deleted_facts and row['id'] not in deleted_facts:
                    deleted_facts.add(row['id'])
                    changed = True
        for fact_id in deleted_facts:
            connection.execute("UPDATE facts SET subject=NULL, relation=NULL, value=NULL, kind=NULL, origin=NULL, "
                               "quote=NULL, valid_from=NULL, valid_to=NULL, supersedes_id=NULL, status='deleted' WHERE id=?", (fact_id,))
            connection.execute('DELETE FROM fact_sources WHERE fact_id = ?', (fact_id,))
            connection.execute('DELETE FROM facts_fts WHERE rowid = ?', (fact_id,))

        for table, columns in (('todos', ('text', 'owner', 'due')),
                               ('standing_prefs', ('rule', 'person', 'kind', 'params'))):
            for row in connection.execute(f'SELECT * FROM {table}').fetchall():
                if row['source_msg'] in affected or forget.matches(' '.join(str(row[c] or '') for c in columns), terms):
                    if table == 'todos':
                        connection.execute("UPDATE todos SET text=NULL, owner=NULL, due=NULL, status='deleted' WHERE id=?", (row['id'],))
                    else:
                        connection.execute("UPDATE standing_prefs SET rule=NULL, person=NULL, kind=NULL, params=NULL, status='deleted' WHERE id=?", (row['id'],))
        for row in connection.execute('SELECT * FROM commitments').fetchall():
            if row['source_msg'] in affected or forget.matches(' '.join(str(v or '') for v in row), terms) or any(
                    msg_id in (row['history'] or '') for msg_id in affected):
                connection.execute("UPDATE commitments SET title=NULL, start=NULL, end=NULL, status='deleted', "
                                   "reason=NULL, attendees=NULL, history='[]', details='{}' WHERE key=?", (row['key'],))
        for row in connection.execute('SELECT id, message_id, span FROM quarantine').fetchall():
            if row['message_id'] in affected or forget.matches(row['span'] or '', terms):
                connection.execute('DELETE FROM quarantine WHERE id=?', (row['id'],))
        for row in connection.execute('SELECT id, message_id, target, terms FROM pending_forgets').fetchall():
            if row['message_id'] == source_msg or row['message_id'] in affected or forget.matches(
                    (row['target'] or '') + ' ' + (row['terms'] or ''), terms):
                connection.execute('DELETE FROM pending_forgets WHERE id = ?', (row['id'],))
        for row in connection.execute('SELECT id FROM raw').fetchall():
            old_id = row['id']
            if not forget.matches(old_id, terms):
                continue
            new_id = 'redacted-' + hashlib.sha256(old_id.encode()).hexdigest()
            connection.execute('UPDATE raw SET id = ? WHERE id = ?', (new_id, old_id))
            for table, column in (('fact_sources', 'message_id'), ('quarantine', 'message_id'),
                                  ('pending_forgets', 'message_id'), ('tombstones', 'source_msg'),
                                  ('todos', 'source_msg'), ('standing_prefs', 'source_msg'),
                                  ('commitments', 'source_msg')):
                connection.execute(f'UPDATE {table} SET {column} = ? WHERE {column} = ?', (new_id, old_id))
        for row in connection.execute('SELECT key FROM commitments').fetchall():
            if forget.matches(row['key'], terms):
                new_key = 'redacted-' + hashlib.sha256(row['key'].encode()).hexdigest()
                connection.execute('UPDATE commitments SET key = ? WHERE key = ?', (new_key, row['key']))
        return len(terms)


def recall_snapshot(query_terms):
    """Read the fields and FTS ranks needed for recall in one database snapshot."""
    with _connection() as connection:
        connection.execute('BEGIN')
        raw = [dict(row) for row in connection.execute(
            'SELECT id, ts, seq, type, source, op, cls, author, channel, safe_text, turns, redacted, forget_request FROM raw')]
        fact_rows = [dict(row) for row in connection.execute('SELECT * FROM facts')]
        sources = [dict(row) for row in connection.execute('SELECT fact_id, message_id FROM fact_sources')]
        commitments = [dict(row) for row in connection.execute('SELECT * FROM commitments')]
        todos = [dict(row) for row in connection.execute('SELECT * FROM todos')]
        prefs = [dict(row) for row in connection.execute('SELECT * FROM standing_prefs')]
        terms = [row['term'] for row in connection.execute('SELECT term FROM tombstones') if row['term']]
        raw_ranks, fact_ranks = {}, {}
        if query_terms:
            query = ' OR '.join('"' + term.replace('"', '""') + '"' for term in query_terms[:20])
            raw_ranks = {row['id']: row['score'] for row in connection.execute(
                'SELECT raw.id, bm25(raw_fts) AS score FROM raw_fts '
                'JOIN raw ON raw.rowid = raw_fts.rowid WHERE raw_fts MATCH ? ORDER BY score LIMIT 500', (query,))}
            fact_ranks = {row['id']: row['score'] for row in connection.execute(
                'SELECT facts.id, bm25(facts_fts) AS score FROM facts_fts '
                'JOIN facts ON facts.id = facts_fts.rowid WHERE facts_fts MATCH ? ORDER BY score LIMIT 500', (query,))}
        return {'raw': raw, 'facts': fact_rows, 'fact_sources': sources, 'commitments': commitments,
                'todos': todos, 'prefs': prefs, 'tombstones': terms,
                'raw_ranks': raw_ranks, 'fact_ranks': fact_ranks}


def evidence_rows(message_ids):
    """Read only safe evidence fields for the specified source IDs."""
    if not message_ids:
        return []
    with _connection() as connection:
        placeholders = ','.join('?' for _ in message_ids)
        return [dict(row) for row in connection.execute(
            f'SELECT id, ts, type, safe_text, turns, redacted FROM raw WHERE id IN ({placeholders})',
            list(message_ids))]


def debug_snapshot():
    """Return aggregate counts and the latest non-deleted facts."""
    with _connection() as connection:
        connection.execute('BEGIN')
        counts = {}
        for table in ('raw', 'facts', 'commitments', 'todos', 'standing_prefs', 'quarantine', 'tombstones'):
            counts[table] = connection.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]
        recent = [dict(row) for row in connection.execute(
            "SELECT id, subject, relation, value, kind, origin, salience, valid_from, valid_to, status, created_seq "
            "FROM facts WHERE status != 'deleted' ORDER BY created_seq DESC, id DESC LIMIT 20")]
        return {'counts': counts, 'facts': recent}
