"""SQLite storage for the ledger."""

from contextlib import contextmanager
import os
import sqlite3
import threading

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
    id INTEGER PRIMARY KEY, rule TEXT, person TEXT, kind TEXT, params TEXT, source_msg TEXT
);
CREATE TABLE IF NOT EXISTS tombstones (id INTEGER PRIMARY KEY, term TEXT, kind TEXT, source_msg TEXT);
CREATE TABLE IF NOT EXISTS quarantine (id INTEGER PRIMARY KEY, message_id TEXT, span TEXT, reason TEXT);
CREATE TABLE IF NOT EXISTS pending_forgets (id INTEGER PRIMARY KEY, message_id TEXT, target TEXT, terms TEXT);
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
CREATE TRIGGER IF NOT EXISTS facts_insert_fts AFTER INSERT ON facts BEGIN
    INSERT INTO facts_fts(rowid, subject, relation, value, quote, fact_id)
    VALUES (new.id, new.subject, new.relation, new.value, new.quote, new.id);
END;
CREATE TRIGGER IF NOT EXISTS facts_update_fts AFTER UPDATE ON facts BEGIN
    DELETE FROM facts_fts WHERE rowid = old.id;
    INSERT INTO facts_fts(rowid, subject, relation, value, quote, fact_id)
    VALUES (new.id, new.subject, new.relation, new.value, new.quote, new.id);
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
            'safe_text, turns, payload, forget_request, seq) '
            'VALUES (:id, :ts, :type, :source, :op, :cls, :author, :channel, :text, '
            ':safe_text, :turns, :payload, :forget_request, :seq)', {**record, 'seq': seq})
        connection.executemany(
            'INSERT INTO quarantine (message_id, span, reason) VALUES (?, ?, ?)',
            [(record['id'], span, reason) for span, reason in hits])
        operation = commitments.identify(op, data)
        if operation:
            previous = connection.execute('SELECT * FROM commitments WHERE key = ?', (operation[0],)).fetchone()
            item = commitments.update(previous, operation, data, record['id'], seq)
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
            'SELECT id, ts, type, cls, op, seq, safe_text, turns, forget_request '
            'FROM raw WHERE id = ?', (message_id,)).fetchone()
        return dict(row) if row else None


def known_entities(limit=20):
    with _connection() as connection:
        rows = connection.execute(
            "SELECT subject FROM facts WHERE status = 'active' AND subject IS NOT NULL "
            "GROUP BY lower(subject) ORDER BY MAX(created_seq) DESC LIMIT ?", (limit,)).fetchall()
        return [row['subject'][:100] for row in rows]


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
        if row['forget_request']:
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
