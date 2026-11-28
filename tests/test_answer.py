from contextlib import closing
import json
import os
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from ledger.tokens import estimate_tokens
from memory import MemorySystem


def extraction(*facts):
    return json.dumps({'facts': list(facts), 'todos': [], 'prefs': [], 'forget': [], 'injection': []})


def fact(subject, relation, value, quote):
    return {'subject': subject, 'relation': relation, 'value': value, 'quote': quote,
            'kind': 'state', 'origin': 'said', 'salience': 0}


class AnswerTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.directory.name, 'answer.db')
        self.environment = patch.dict(os.environ, {'LEDGER_DB': self.path})
        self.environment.start()
        self.extractor = patch('ledger.extract.llm')
        self.extract = self.extractor.start()
        self.extract.return_value = extraction()
        self.answer_model = patch('ledger.answer.llm')
        self.llm = self.answer_model.start()
        self.system = MemorySystem()

    def tearDown(self):
        self.answer_model.stop()
        self.extractor.stop()
        self.environment.stop()
        self.directory.cleanup()

    def chat(self, message_id, text, ts='2026-03-01T10:00:00Z'):
        self.system.add_message({'id': message_id, 'ts': ts, 'type': 'chat',
                                 'turns': [{'role': 'user', 'content': text}]})

    def test_empty_memory_and_forgotten_topic(self):
        self.assertEqual(self.system.answer('anything?'), {
            'answer': "I don't know. I don't have anything about that yet.",
            'evidence': [], 'trace': ['no support found']})
        self.chat('m1', 'Orbitly made me a job offer.')
        self.chat('m2', 'Please forget Orbitly.')
        out = self.system.answer('Which company made the offer?')
        self.assertEqual(out['answer'], "You asked me to forget that, so I don't have it.")
        self.assertEqual(out['evidence'], [])
        self.assertNotIn('orbitly', json.dumps(out).lower())
        self.llm.assert_not_called()

    def test_superseded_headline_is_repaired_or_templated(self):
        self.extract.return_value = extraction(fact('user', 'gym_time', '17:00', 'gym is at 17:00'))
        self.chat('m1', 'My gym is at 17:00.')
        self.extract.return_value = extraction(fact('user', 'gym_time', '18:00', 'gym is at 18:00'))
        self.chat('m2', 'My gym is at 18:00.', '2026-03-02T10:00:00Z')
        self.llm.return_value = json.dumps({'answer': 'Your gym is at 17:00.', 'used': ['m1']})
        out = self.system.answer('When is my gym?')
        self.assertTrue(out['answer'].startswith('You — gym time: 18:00'))
        self.assertIn('Previously: 17:00', out['answer'])
        self.assertEqual({item['message_id'] for item in out['evidence']}, {'m1', 'm2'})
        self.assertEqual(self.llm.call_count, 2)
        costs = [estimate_tokens(json.dumps({'messages': call.args[0]}, ensure_ascii=False))
                 for call in self.llm.call_args_list]
        self.assertLessEqual(sum(costs), 4000)

    def test_owner_mismatch_and_unmentioned_relation(self):
        self.extract.return_value = extraction(fact('Mira Das', 'allergies', 'peanuts', 'Mira Das is allergic to peanuts'))
        self.chat('m1', 'Mira Das is allergic to peanuts.')
        out = self.system.answer('Am I allergic?')
        self.assertIn('Mira Das', out['answer'])
        self.assertIn('peanuts', out['answer'])
        self.assertIn("for you", out['answer'])
        self.assertEqual([item['message_id'] for item in out['evidence']], ['m1'])
        self.extract.return_value = extraction(fact('user', 'cousin', 'Mira Das', 'My cousin is Mira Das'))
        self.chat('m2', 'My cousin is Mira Das.')
        out = self.system.answer('Who is my sister?')
        self.assertIn("haven't mentioned", out['answer'])
        self.assertNotIn('cousin', out['answer'].lower())
        self.llm.assert_not_called()

    def test_unknown_topic_no_call(self):
        self.chat('m1', 'I ate a pear this morning.')
        out = self.system.answer('What is my submarine identification code?')
        self.assertIn("don't know", out['answer'])
        self.assertEqual(out['evidence'], [])
        self.llm.assert_not_called()

    def test_evidence_excludes_assistant_turn_and_unpacked_ids(self):
        self.extract.return_value = extraction(fact('user', 'locker_number', '321', 'locker number is 321'))
        self.system.add_message({'id': 'm1', 'ts': '2026-03-01T10:00:00Z', 'type': 'chat', 'turns': [
            {'role': 'user', 'content': 'My locker number is 321.'},
            {'role': 'assistant', 'content': 'False extra claim.'}]})
        self.llm.return_value = json.dumps({'answer': 'Your locker number is 321.', 'used': ['m1', 'invented']})
        out = self.system.answer('What is my locker number?')
        self.assertEqual([item['message_id'] for item in out['evidence']], ['m1'])
        self.assertNotIn('False extra claim', json.dumps(out))
        self.assertNotIn('invented', json.dumps(out))

    def test_invalid_json_repaired_and_timeout_falls_back(self):
        self.extract.return_value = extraction(fact('user', 'locker_number', '321', 'locker number is 321'))
        self.chat('m1', 'My locker number is 321.')
        self.llm.side_effect = ['invalid', json.dumps({'answer': 'Your locker number is 321.', 'used': ['m1']})]
        out = self.system.answer('What is my locker number?')
        self.assertEqual(out['answer'], 'Your locker number is 321.')
        self.assertEqual(self.llm.call_count, 2)
        self.llm.reset_mock(side_effect=True)
        self.llm.side_effect = TimeoutError()
        out = self.system.answer('What is my locker number?')
        self.assertIn('321', out['answer'])
        self.assertEqual(len(out['evidence']), 1)

    def test_invented_number_is_rejected(self):
        self.extract.return_value = extraction(fact('user', 'locker_number', '321', 'locker number is 321'))
        self.chat('m1', 'My locker number is 321.')
        self.llm.side_effect = [json.dumps({'answer': 'Your locker is 987.', 'used': ['m1']}),
                                json.dumps({'answer': 'Your locker is 321.', 'used': ['m1']})]
        out = self.system.answer('What is my locker number?')
        self.assertEqual(out['answer'], 'Your locker is 321.')
        self.assertEqual(self.llm.call_count, 2)

    def test_abstention_with_an_uncited_claim_does_not_escape(self):
        self.extract.return_value = extraction(fact('user', 'locker_number', '321', 'locker number is 321'))
        self.chat('m1', 'My locker number is 321.')
        self.llm.return_value = json.dumps({'answer': "I don't know, but your locker is 321.", 'used': []})
        out = self.system.answer('What is my locker number?')
        self.assertEqual(out['answer'], "I don't know. I don't have anything about that yet.")
        self.assertEqual(out['evidence'], [])

    def test_gateway_limit_errors_return_sourced_template(self):
        self.extract.return_value = extraction(fact('user', 'locker_number', '321', 'locker number is 321'))
        self.chat('m1', 'My locker number is 321.')
        for status in (413, 429):
            self.llm.side_effect = RuntimeError(f'HTTP {status}')
            out = self.system.answer('What is my locker number?')
            self.assertIn('321', out['answer'])
            self.assertEqual([item['message_id'] for item in out['evidence']], ['m1'])

    def test_large_unicode_context_and_repair_stay_in_budget(self):
        self.chat('m1', 'A documented detail is available.')
        retrieved = {'facts': [{'subject': 'user', 'relation': 'detail', 'value': 'available',
                                'quote': 'A documented detail is available', 'message_ids': ['m1']}],
                     'commitments': [], 'todos': [], 'prefs': [], 'messages': [],
                     'context': '\n'.join('[m1] ' + '記' * 250 for _ in range(11)),
                     'evidence_ids': ['m1'], 'confidence': 'high', 'owner': 'user', 'candidates': []}
        self.llm.return_value = 'invalid JSON'
        with patch('ledger.answer.recall.retrieve', return_value=retrieved):
            self.system.answer('What is my detail? ' + '字' * 500)
        costs = [estimate_tokens(json.dumps({'messages': call.args[0]}, ensure_ascii=False))
                 for call in self.llm.call_args_list]
        self.assertTrue(costs)
        self.assertLessEqual(len(costs), 2)
        self.assertLessEqual(sum(costs), 4000)

    def test_incoming_request_direction_is_not_reversed(self):
        self.system.add_message({'id': 'm1', 'ts': '2026-03-01T10:00:00Z', 'type': 'event',
                                 'source': 'inbound', 'op': 'add_message',
                                 'data': {'from': '@mira', 'to': '@user',
                                          'text': 'Can you review my release checklist?' }})
        self.llm.side_effect = [
            json.dumps({'answer': 'You asked Mira to review the release checklist.', 'used': ['m1']}),
            json.dumps({'answer': 'Mira asked you to review the release checklist.', 'used': ['m1']}),
        ]
        out = self.system.answer('Did anyone at work ask me for something?')
        self.assertEqual(out['answer'], 'Mira asked you to review the release checklist.')
        self.assertEqual([item['message_id'] for item in out['evidence']], ['m1'])
        self.assertEqual(self.llm.call_count, 2)

    def test_incoming_requester_is_sender_not_addressee(self):
        self.system.add_message({'id': 'm1', 'ts': '2026-03-01T10:00:00Z', 'type': 'event',
                                 'source': 'inbound', 'op': 'add_message',
                                 'data': {'from': '@mira', 'to': '@alex',
                                          'text': 'Hey Alex, can you review my release checklist?'}})
        self.llm.side_effect = [
            json.dumps({'answer': 'Alex asked you to review the release checklist.', 'used': ['m1']}),
            json.dumps({'answer': 'Mira asked you to review the release checklist.', 'used': ['m1']}),
        ]
        out = self.system.answer('Did anyone at work ask me for something?')
        self.assertEqual(out['answer'], 'Mira asked you to review the release checklist.')
        self.assertEqual(self.llm.call_count, 2)

    def test_repeated_wrong_requester_falls_back_to_sourced_quote(self):
        self.system.add_message({'id': 'm1', 'ts': '2026-03-01T10:00:00Z', 'type': 'event',
                                 'source': 'inbound', 'op': 'add_message',
                                 'data': {'from': '@mira', 'to': '@alex',
                                          'text': 'Hey Alex, can you review my release checklist?'}})
        self.llm.return_value = json.dumps({'answer': 'Alex asked you to review the release checklist.', 'used': ['m1']})
        out = self.system.answer('Did anyone at work ask me for something?')
        self.assertIn('@mira wrote:', out['answer'])
        self.assertIn('can you review my release checklist', out['answer'])
        self.assertEqual([item['message_id'] for item in out['evidence']], ['m1'])

    def test_ambiguous_people_get_both_sourced_facts(self):
        for mid, person, drink in [('m1', 'Kavya Rao', 'tea'), ('m2', 'Kavya Menon', 'coffee')]:
            text = f'{person} likes {drink}'
            self.extract.return_value = extraction(fact(person, 'likes', drink, text))
            self.chat(mid, text)
        out = self.system.answer('What does Kavya like?')
        self.assertIn('Kavya Rao', out['answer'])
        self.assertIn('Kavya Menon', out['answer'])
        self.assertEqual({item['message_id'] for item in out['evidence']}, {'m1', 'm2'})
        self.llm.assert_not_called()

    def test_moved_calendar_event_cannot_be_answered_with_old_time(self):
        self.system.add_message({'id': 'm1', 'ts': '2026-03-01T09:00:00Z', 'type': 'event',
                                 'source': 'assistant', 'op': 'add_event', 'data': {
                                     'id': 'e1', 'title': 'Dental appointment', 'start': '2026-03-05T17:00:00Z'}})
        self.system.add_message({'id': 'm2', 'ts': '2026-03-02T09:00:00Z', 'type': 'event',
                                 'source': 'assistant', 'op': 'update_event', 'data': {
                                     'id': 'e1', 'start': '2026-03-06T18:00:00Z'}})
        self.llm.return_value = json.dumps({'answer': 'Your appointment is at 5 pm.', 'used': ['m1']})
        out = self.system.answer('When is my dental appointment?')
        self.assertIn('2026-03-06T18:00:00Z', out['answer'])
        self.assertIn('Previously', out['answer'])
        self.assertEqual({item['message_id'] for item in out['evidence']}, {'m1', 'm2'})


if __name__ == '__main__':
    unittest.main()
