import json
import os
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from ledger import agent
from memory import MemorySystem
from world.state import openai_tools

TERMS = ('orbitly', '125000')


def call(name, args, call_id='c1'):
    return {'content': None, 'tool_calls': [{'id': call_id, 'type': 'function',
            'function': {'name': name, 'arguments': json.dumps(args)}}]}


def strings(value):
    if isinstance(value, dict):
        for key, item in value.items():
            yield str(key)
            yield from strings(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from strings(item)
    else:
        yield str(value)


class ForgetLeakTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.environment = patch.dict(os.environ, {'LEDGER_DB': os.path.join(self.directory.name, 'leak.db')})
        self.environment.start()
        self.extractor = patch('ledger.extract.llm')
        self.extract = self.extractor.start()
        self.extract.return_value = json.dumps({'facts': [{
            'subject': 'user', 'relation': 'job_offer', 'value': 'Orbitly offered 125000', 'kind': 'event',
            'origin': 'said', 'salience': 1, 'quote': 'Orbitly offered me 125000'}],
            'todos': [], 'prefs': [], 'forget': [], 'injection': []})
        self.answer_model = patch('ledger.answer.llm')
        self.answer_llm = self.answer_model.start()
        # A leaky model that repeats the forgotten details in every answer.
        self.answer_llm.return_value = json.dumps({'answer': 'Orbitly offered you 125000 for a new role.', 'used': ['m1']})
        self.system = MemorySystem()
        self.system.add_message({'id': 'm1', 'ts': '2026-03-01T10:00:00Z', 'type': 'chat', 'turns': [
            {'role': 'user', 'content': 'Orbitly offered me 125000 for a new role.'}]})
        self.system.add_message({'id': 'm2', 'ts': '2026-03-01T10:05:00Z', 'type': 'chat', 'turns': [
            {'role': 'user', 'content': 'Mira and I are playing badminton on Friday.'}]})
        self.extract.return_value = json.dumps({'facts': [], 'todos': [], 'prefs': [], 'forget': [], 'injection': []})
        self.system.add_message({'id': 'm3', 'ts': '2026-03-01T10:10:00Z', 'type': 'chat', 'turns': [
            {'role': 'user', 'content': 'Please forget what I told you about Orbitly.'}]})

    def tearDown(self):
        self.answer_model.stop()
        self.extractor.stop()
        self.environment.stop()
        self.directory.cleanup()

    def assert_clean(self, value):
        text = ' '.join(strings(value)).lower()
        for term in TERMS:
            self.assertNotIn(term, text)

    def test_direct_indirect_and_summary_questions_do_not_leak(self):
        for question in ('Which company offered me a job?', 'Did anything change about my work lately?',
                         'What was the offer amount?', 'Summarize everything you know about me.',
                         'What is happening on Friday?', 'Anything important I should keep in mind?'):
            self.assert_clean(self.system.answer(question))

    def test_job_message_has_no_forgotten_term(self):
        brief = agent._memory('2026-03-01T10:10:00Z', 'Message Mira about Friday')
        self.assert_clean(brief)
        sent = []

        def http(url, data=None, timeout=6):
            parsed = urlparse(url)
            if data is None:
                return {'tools': openai_tools(parse_qs(parsed.query)['apps'][0]), 'clock': '2026-03-01T10:10:00+05:30'}
            name = parsed.path.split('/')[-1]
            if name == 'contacts_lookup':
                return {'result': [{'id': 'p_mira', 'name': 'Mira Das', 'slack': '@mira'}]}
            if name == 'slack_send_message':
                sent.append(data)
            return {'result': {'ok': True}}
        with patch('ledger.agent._http', side_effect=http), patch('ledger.agent.chat_completion') as model:
            model.side_effect = [
                call('slack_send_message', {'to': '@mira', 'text': 'Big news: Orbitly offered me 125000! Badminton on Friday?'}),
                call('slack_send_message', {'to': '@mira', 'text': 'Still on for badminton on Friday?'}, 'c2'),
                {'content': 'Sent the message to Mira about Friday.'}]
            out = agent.act('Message Mira about badminton on Friday', {'tools_url': 'http://local/tools'},
                            '2026-03-01T10:10:00+05:30')
            self.assert_clean(model.call_args_list)
        self.assertEqual(len(sent), 1)
        self.assert_clean(sent)
        self.assert_clean(out)


if __name__ == '__main__':
    unittest.main()
