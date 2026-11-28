from contextlib import closing
import io
import json
import os
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from ledger import debug
from memory import MemorySystem


class DebugTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.directory.name, 'debug.db')
        self.environment = patch.dict(os.environ, {'LEDGER_DB': self.path})
        self.environment.start()
        self.system = MemorySystem()

    def tearDown(self):
        self.environment.stop()
        self.directory.cleanup()

    def test_state_scrubs_forgotten_terms_even_in_surviving_rows(self):
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.execute('INSERT INTO tombstones (term) VALUES (?)', ('Orbitly',))
            connection.execute("INSERT INTO facts (subject, relation, value, status, created_seq) VALUES (?, ?, ?, 'active', 1)",
                               ('user', 'employer', "Orbitly's office"))
        state = debug.state(self.system)
        self.assertEqual(state['counts']['tombstones'], 1)
        self.assertEqual(state['counts']['facts'], 1)
        self.assertNotIn('orbitly', json.dumps(state).lower())
        self.assertIn('[removed]', state['facts'][0]['value'])

    def test_debug_page_is_served_and_unknown_paths_pass_through(self):
        class Handler:
            path = '/debug'
            wfile = io.BytesIO()
            def send_response(self, status): self.status = status
            def send_header(self, name, value): pass
            def end_headers(self): pass
        handler = Handler()
        self.assertTrue(debug.handle_get(handler, self.system))
        self.assertEqual(handler.status, 200)
        self.assertIn(b'/debug/state', handler.wfile.getvalue())
        handler.path = '/other'
        self.assertFalse(debug.handle_get(handler, self.system))
