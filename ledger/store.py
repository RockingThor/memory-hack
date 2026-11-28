"""SQLite storage for the ledger."""

from contextlib import contextmanager
import os
import sqlite3
import threading

from . import commitments

_lock = threading.RLock()
_path = os.environ.get("LEDGER_DB", "/tmp/ledger.db")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS raw (
    id TEXT PRIMARY KEY, ts TEXT, type TEXT, source TEXT, op TEXT, cls TEXT,
    author TEXT, channel TEXT, text TEXT, redacted INTEGER DEFAULT 0, seq INTEGER,
    safe_text TEXT, turns TEXT, payload TEXT, forget_request INTEGER DEFAULT 0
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
                                     ('payload', 'TEXT'), ('forget_request', 'INTEGER DEFAULT 0')):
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
