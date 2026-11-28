import os
import tempfile
import unittest

from ledger import guard, store

FRIEND = {'id': 'p_friend', 'name': 'Sam Rivera', 'slack': '@sam', 'email': 'sam.rivera@mail.example', 'team': None}
COLLEAGUE = {'id': 'p_work', 'name': 'Sam Okafor', 'slack': '@sam.o', 'email': 'sam.okafor@corp.example', 'team': 'Platform'}
MEMORY = ['[slack @user @sam] great squash game today, same court next week?',
          'Played squash with Sam, lost again',
          '[slack @user @sam.o] can you review my deployment pull request before Thursday?']


class TwoNamesTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        store.init(os.path.join(self.directory.name, 'names.db'))

    def tearDown(self):
        self.directory.cleanup()

    def state(self, request):
        return {'request': request, 'clock': '2026-03-01T10:00:00+05:30', 'contacts': [FRIEND, COLLEAGUE],
                'memory_texts': list(MEMORY), 'events': [], 'events_by_id': {}, 'calendar_checked': True,
                'read_threads': {}, 'tasks_read': set(), 'self_ids': []}

    def decide(self, request, handle):
        brief = {'commitments': [], 'prefs': [], 'travel': [], 'facts': []}
        return guard.check_write('slack_send_message', {'to': handle, 'text': 'On my way'}, brief, self.state(request))

    def test_hobby_request_picks_the_friend(self):
        self.assertTrue(self.decide('Tell Sam I am late for squash tonight', '@sam')['allowed'])
        redirect = self.decide('Tell Sam I am late for squash tonight', '@sam.o')
        self.assertFalse(redirect['allowed'])
        self.assertEqual(redirect['recipient'], '@sam')

    def test_work_request_picks_the_colleague(self):
        self.assertTrue(self.decide('Tell Sam the deployment pull request is merged', '@sam.o')['allowed'])
        redirect = self.decide('Tell Sam the deployment pull request is merged', '@sam')
        self.assertFalse(redirect['allowed'])
        self.assertEqual(redirect['recipient'], '@sam.o')

    def test_unlinked_request_is_blocked(self):
        for handle in ('@sam', '@sam.o'):
            decision = self.decide('Tell Sam I will be late', handle)
            self.assertFalse(decision['allowed'])
            self.assertNotIn('recipient', decision)


if __name__ == '__main__':
    unittest.main()
