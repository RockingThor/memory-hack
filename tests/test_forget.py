from contextlib import closing
import json
import os
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from ledger import forget, guard, store
from memory import MemorySystem


class ForgetTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.directory.name, 'forget.db')
        self.environment = patch.dict(os.environ, {'LEDGER_DB': self.path})
        self.environment.start()
        self.model = patch('ledger.extract.llm')
        self.llm = self.model.start()
        self.llm.return_value = json.dumps({'facts': [], 'todos': [], 'prefs': [], 'forget': [], 'injection': []})
        self.system = MemorySystem()

    def tearDown(self):
        self.model.stop()
        self.environment.stop()
        self.directory.cleanup()

    def rows(self, query, params=()):
        with closing(sqlite3.connect(self.path)) as connection:
            connection.row_factory = sqlite3.Row
            return [dict(row) for row in connection.execute(query, params)]

    def chat(self, message_id, text):
        self.system.add_message({'id': message_id, 'ts': '2026-05-01T10:00:00Z', 'type': 'chat',
                                 'turns': [{'role': 'user', 'content': text}]})

    def test_redaction_cascade_and_future_outputs(self):
        self.llm.return_value = json.dumps({'facts': [{
            'subject': 'user', 'relation': 'job_offer', 'value': 'Orbitly 125000',
            'quote': 'Orbitly offered me 125000', 'origin': 'said', 'kind': 'event', 'salience': 0,
        }], 'todos': [{'text': 'Respond to Orbitly', 'owner': 'user'}],
            'prefs': [{'person': 'user', 'rule': 'Contact Orbitly later', 'kind': 'contact', 'params': {}}],
            'forget': [], 'injection': []})
        self.chat('m1', 'Orbitly offered me 125000 salary.')
        self.llm.return_value = json.dumps({'facts': [], 'todos': [], 'prefs': [], 'forget': [], 'injection': []})
        self.system.add_message({'id': 'm2', 'ts': '2026-05-01T11:00:00Z', 'type': 'event', 'source': 'inbound',
                                 'op': 'add_email', 'data': {'from': 'staff@orbitly.example',
                                 'subject': 'Orbitly offer', 'body': 'Orbitly confirms the details of your job offer.'}})
        calls = self.llm.call_count
        self.chat('m3', 'Please forget Orbitly.')
        self.assertEqual(self.llm.call_count, calls)
        self.assertEqual(self.rows('SELECT status FROM facts')[0]['status'], 'deleted')
        self.assertEqual(self.rows('SELECT * FROM fact_sources'), [])
        self.assertEqual(self.rows("SELECT * FROM facts_fts WHERE facts_fts MATCH 'Orbitly'"), [])
        self.assertEqual(self.rows("SELECT * FROM raw_fts WHERE raw_fts MATCH 'Orbitly'"), [])
        self.assertEqual(self.rows('SELECT status FROM todos')[0]['status'], 'deleted')
        self.assertEqual(self.rows('SELECT status FROM standing_prefs')[0]['status'], 'deleted')
        for row in self.rows('SELECT text, safe_text, payload, turns, redacted FROM raw'):
            self.assertEqual(row['redacted'], 1)
            self.assertNotIn('orbitly', json.dumps(row).lower())
        self.assertNotIn('125000', json.dumps(self.rows('SELECT * FROM raw')))
        self.assertIn('orbitly', {r['term'].lower() for r in self.rows('SELECT term FROM tombstones')})
        self.assertNotIn('offer', {r['term'].lower() for r in self.rows('SELECT term FROM tombstones')})
        self.llm.return_value = json.dumps({'facts': [{'subject': 'user', 'relation': 'employer',
            'value': 'Orbitly', 'quote': 'Orbitly hired me', 'kind': 'state', 'origin': 'said'}]})
        self.chat('m4', 'Orbitly hired me.')
        self.assertEqual(self.llm.call_count, calls)
        self.assertEqual(len(self.rows("SELECT * FROM facts WHERE status = 'active'")), 0)
        self.assertNotIn('orbitly', json.dumps(self.rows('SELECT * FROM raw')).lower())
        answer = self.system.answer('Which company sent me an offer?')
        self.assertEqual(answer, {'answer': "You asked me to forget that, so I don't have it.", 'evidence': [], 'trace': []})
        nested = guard.scrub_output({'x': ['ORBITLY', {'msg': "Orbitly's offer"}]})
        self.assertNotIn('orbitly', json.dumps(nested).lower())
        self.assertNotIn('orbitly', forget.scrub("ORBITLY Orbitly's").lower())
        self.assertTrue(forget.contains_tombstone('ORBITLY'))
        self.assertNotIn('orbitly', json.dumps(self.system.act('Orbitly', {})).lower())

    def test_pending_cascade_and_variants(self):
        self.chat('m1', 'I discussed Maple Leaf and a 440000 offer.')
        self.chat('m2', 'Nothing urgent.')
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.execute('INSERT INTO pending_forgets (message_id, target, terms) VALUES (?, ?, ?)',
                               ('m2', 'Maple Leaf', json.dumps(['Maple Leaf'])))
        self.system = MemorySystem()
        self.assertEqual(self.rows('SELECT * FROM pending_forgets'), [])
        self.assertNotIn('maple leaf', json.dumps(self.rows('SELECT * FROM raw')).lower())
        self.assertEqual(forget.scrub("MAPLELEAF Maple Leaf's"), '[removed] [removed]')
        self.assertEqual(forget.scrub('Maple'), '[removed]')
        self.assertEqual(self.system.answer('What about Maple?')['answer'], "You asked me to forget that, so I don't have it.")

    def test_unrelated_user_text_does_not_add_common_tombstones(self):
        self.chat('m1', 'Book a dentist. Never call Mira after nine.')
        self.chat('m2', 'Forget my old address.')
        terms = {row['term'].lower() for row in self.rows('SELECT term FROM tombstones')}
        self.assertFalse(terms & {'forget', 'old', 'address', 'book', 'never', 'dentist', 'mira'})

    def test_generic_request_resolves_recent_matching_topic(self):
        self.chat('m1', 'CobaltWorks sent me a job offer for 130000.')
        self.chat('m2', 'Please forget what I told you about the job offer.')
        self.assertNotIn('cobaltworks', json.dumps(self.rows('SELECT text, payload FROM raw')).lower())
        terms = {row['term'].lower() for row in self.rows('SELECT term FROM tombstones')}
        self.assertIn('cobaltworks', terms)
        self.assertNotIn('told', terms)

    def test_numeric_payload_and_identifiers_are_redacted(self):
        self.chat('Orbitly-1', 'Orbitly offered 125000.')
        self.system.add_message({'id': 'm2', 'ts': '2026-05-02', 'type': 'event', 'source': 'user',
                                 'op': 'add_task', 'data': {'key': 'Orbitly-task', 'title': 'Orbitly follow-up',
                                 'amount': 125000, 'status': 'open'}})
        self.chat('m3', 'Forget Orbitly.')
        for table in ('raw', 'commitments', 'todos', 'standing_prefs', 'facts', 'fact_sources', 'quarantine'):
            rows = json.dumps(self.rows(f'SELECT * FROM {table}')).lower()
            self.assertNotIn('orbitly', rows, table)
            self.assertNotIn('125000', rows, table)
        self.system.add_message({'id': 'Orbitly-new', 'ts': '2026-05-03', 'type': 'event', 'source': 'user',
                                 'op': 'add_task', 'data': {'key': 'Orbitly-new-task', 'amount': 125000}})
        raw = json.dumps(self.rows('SELECT * FROM raw')).lower()
        self.assertNotIn('orbitly', raw)
        self.assertNotIn('125000', raw)


if __name__ == '__main__':
    unittest.main()
