"""Check the evidence presented to the nightly model with a disposable vault."""
import datetime as dt
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from helpers import make_vault, receipt

import reactions


REAL_LOG = reactions._git_log
START = dt.datetime(2026, 2, 10, 7).astimezone()
MESSAGE = 'Please keep all the useful examples in the guide.'


class ReactionBudgetTests(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.vault, self.cfg = make_vault(base)
        self.cfg['projects_root'] = str(base / 'projects')
        self.projects = Path(self.cfg['projects_root'])
        self.enterContext(mock.patch.object(reactions, '_now', return_value=START + dt.timedelta(hours=9)))
        message = ((START + dt.timedelta(minutes=1)).isoformat(), 'claude', MESSAGE)
        self.enterContext(mock.patch.object(reactions, 'messages', return_value=[message]))
        self.git = self.enterContext(mock.patch.object(reactions, '_git_log', return_value=''))
        self.ask = self.enterContext(mock.patch.object(reactions.stage, 'ask_json', return_value=[]))

    def record(self, n, body):
        when = START + dt.timedelta(minutes=n + 2)
        receipt(self.vault, str(n), body, event_id=f'fix-{n:03}', created_at=when.isoformat())

    def test_all_markers_reach_the_model_in_order_under_the_existing_cap(self):
        markers = [f'CORRECTION: proof-{n:03}' for n in range(90)]
        for n, marker in enumerate(markers):
            self.record(n, 'x' * 830 + '\n' + marker)
        text = reactions.receipts(START, self.cfg)
        self.assertLessEqual(len(text), 70_000)
        ok, info = reactions.run(self.cfg)
        self.assertTrue(ok, info)
        self.ask.assert_called_once()
        prompt = self.ask.call_args.args[0]
        self.assertIn(text, prompt)
        self.assertEqual([line for line in prompt.splitlines() if line.startswith('CORRECTION:')], markers)

    def test_last_project_survives_a_large_list_of_files(self):
        for name in ('a', 'z'):
            (self.projects / name / '.git').mkdir(parents=True)
        first = '\n'.join(f'{n:07x} 02-10 07:00 Update guide {n} — ' + 'p' * 700 for n in range(120))
        last = 'beef123 02-10 08:00 Keep examples'
        self.git.side_effect = lambda repo, start: {'a': first, 'z': last}.get(repo.name, '')
        ok, info = reactions.run(self.cfg)
        self.assertTrue(ok, info)
        prompt = self.ask.call_args.args[0]
        self.assertTrue(last in prompt, 'last project was omitted')
        self.assertIn('0000000 02-10 07:00 Update guide 0', prompt)
        self.assertLessEqual(len(reactions.commits(START, self.cfg)), 70_000)

    def test_oversized_primary_evidence_does_not_manufacture_debt(self):
        self.record(0, 'CORRECTION: ' + 'z' * 80_000)
        prior = {'open': [{'id': 'old', 'quote': 'previous', 'lesson': 'keep'}],
                 'closed': {'known': 'already fixed'}, 'last': START.isoformat()}
        reactions.write_state(self.cfg, prior)
        self.ask.return_value = [{'kind': 'objection', 'handled': False, 'quote': MESSAGE,
                                  'lesson': 'Keep examples', 'where': 'Rules'}]
        ok, info = reactions.run(self.cfg)
        state = reactions.read_state(self.cfg)
        self.assertEqual(state['open'], prior['open'])
        self.assertEqual(state['closed'], prior['closed'])
        self.assertRegex(info.lower(), r'omit|incomplete|exceed|overflow|budget|too large|truncat|skipp')
        self.assertLessEqual(self.ask.call_count, 1)
        text = reactions.receipts(START, self.cfg)
        self.assertLessEqual(len(text), 70_000)
        self.assertNotIn('z' * 100, text)

    def test_failed_model_retry_preserves_the_window_and_creates_one_item(self):
        self.record(0, 'REACTION: a different suggestion')
        self.ask.side_effect = [ValueError('bad reply'), [
            {'kind': 'objection', 'quote': MESSAGE, 'lesson': 'Keep examples', 'handled': False}]]
        self.assertFalse(reactions.run(self.cfg)[0])
        self.assertNotIn('last', reactions.read_state(self.cfg))
        self.assertTrue(reactions.run(self.cfg)[0])
        self.assertEqual(self.ask.call_args_list[0], self.ask.call_args_list[1])
        self.assertEqual(len(reactions.read_state(self.cfg)['open']), 1)
        self.assertTrue(reactions.run(self.cfg)[0])
        self.assertEqual(self.ask.call_count, 2)

    def test_explicit_retry_after_overflow_does_not_rewind_the_next_night(self):
        self.record(0, 'CORRECTION: ' + 'z' * 80_000)
        ok, info = reactions.run(self.cfg)
        self.assertFalse(ok, info)
        self.assertIn('--retry', info)
        self.assertIn('1 marked', info)
        self.ask.assert_not_called()
        pending = reactions.read_state(self.cfg)
        self.assertEqual(len(pending['incomplete']), 1)
        self.assertNotIn(MESSAGE, str(pending))
        later = START + dt.timedelta(days=1)
        with mock.patch.object(reactions, '_now', return_value=later), \
                mock.patch.object(reactions, 'messages', return_value=[]):
            self.assertTrue(reactions.run(self.cfg)[0])
        cursor = reactions.read_state(self.cfg)['last']
        self.assertFalse(reactions.run(self.cfg, retry=True)[0])
        self.ask.assert_not_called()
        self.record(0, 'CORRECTION: short enough')
        self.assertTrue(reactions.run(self.cfg, retry=True)[0])
        self.ask.assert_called_once()
        self.assertIn(MESSAGE, self.ask.call_args.args[0])
        state = reactions.read_state(self.cfg)
        self.assertEqual(state['last'], cursor)
        self.assertFalse(state.get('incomplete'))
        self.assertTrue(reactions.run(self.cfg, retry=True)[0])
        self.ask.assert_called_once()

    def test_exact_limit_includes_record_headings_and_separators(self):
        for n in range(2):
            self.record(n, 'REACTION: ' + str(n) * 100)
        full = reactions.receipts(START, self.cfg)
        for cap in (len(full), len(full) - 1):
            with self.subTest(cap=cap), mock.patch.object(reactions, 'MAX_RECEIPTS', cap):
                text = reactions.receipts(START, self.cfg)
                self.assertLessEqual(len(text), cap)
                if cap == len(full):
                    self.assertEqual(text, full)
                else:
                    self.assertIn('omitted', text)
                    self.assertEqual(text.count('REACTION:'), 1)

    def test_marker_grammar_matches_receipt_evidence(self):
        self.record(0, 'x' * 950 + '\n-\u00a0CORRECTION: preserve this fix')
        self.assertIn('preserve this fix', reactions.receipts(START, self.cfg))
        for n in range(1, 91):
            self.record(n, 'Reaction time improved ' + 'b' * 820 + '\nREACTION: "good"')
        self.assertTrue(reactions.run(self.cfg)[0])
        self.ask.assert_called_once()

    def test_replaced_messages_cannot_clear_an_unassessed_window(self):
        self.record(0, 'CORRECTION: ' + 'z' * 80_000)
        self.assertFalse(reactions.run(self.cfg)[0])
        self.record(0, 'CORRECTION: short enough')
        different = ((START + dt.timedelta(minutes=1)).isoformat(), 'claude', 'Different request')
        with mock.patch.object(reactions, 'messages', return_value=[different]):
            self.assertFalse(reactions.run(self.cfg, retry=True)[0])
        self.ask.assert_not_called()
        self.assertTrue(reactions.read_state(self.cfg)['incomplete'])
        self.assertTrue(reactions.run(self.cfg, retry=True)[0])
        self.ask.assert_called_once()

    def test_long_message_keeps_correction_at_the_end(self):
        text = 'z' * 600 + ' Please never overwrite the report title again.'
        message = ((START + dt.timedelta(minutes=1)).isoformat(), 'claude', text)
        with mock.patch.object(reactions, 'messages', return_value=[message]):
            self.assertTrue(reactions.run(self.cfg)[0])
        self.assertIn(text, self.ask.call_args.args[0])

    def test_failed_git_read_does_not_clear_incomplete_evidence(self):
        self.record(0, 'CORRECTION: ' + 'z' * 80_000)
        self.assertFalse(reactions.run(self.cfg)[0])
        self.record(0, 'CORRECTION: short enough')
        (self.vault / '.git').mkdir()
        with mock.patch.object(reactions, '_git_log', REAL_LOG), \
                mock.patch.object(reactions.subprocess, 'run', side_effect=TimeoutError('busy')):
            ok, info = reactions.run(self.cfg, retry=True)
        self.assertFalse(ok, info)
        self.assertTrue(reactions.read_state(self.cfg)['incomplete'])
        self.ask.assert_not_called()

    def test_model_retry_requires_individual_handling_commits_and_markers(self):
        self.record(0, 'CORRECTION: retain examples\nREACTION: good')
        self.git.return_value = 'abcd123 02-10 08:00 Handle examples\nfeed123 02-10 08:05 Styling'
        self.ask.side_effect = ValueError('bad reply')
        self.assertFalse(reactions.run(self.cfg)[0])
        self.ask.reset_mock(side_effect=True)
        self.git.return_value = 'feed123 02-10 08:05 Styling'
        self.assertFalse(reactions.run(self.cfg)[0])
        self.git.return_value = 'abcd123 02-10 08:00 Handle examples\nfeed123 02-10 08:05 Styling'
        self.record(0, 'REACTION: good')
        self.assertFalse(reactions.run(self.cfg, retry=1)[0])
        self.ask.assert_not_called()
        self.record(0, 'CORRECTION: retain examples\nREACTION: good')
        self.assertTrue(reactions.run(self.cfg, retry=1)[0])
        self.ask.assert_called_once()

    def test_optional_git_absent_with_unversioned_vault(self):
        with mock.patch.object(reactions, '_git_log', REAL_LOG), \
                mock.patch.object(reactions.subprocess, 'run', side_effect=FileNotFoundError('git')):
            ok, info = reactions.run(self.cfg)
            self.assertTrue(ok, info)
            self.ask.assert_called_once()
            (self.vault / '.git').mkdir()
            with self.assertRaises(OSError):
                REAL_LOG(self.vault, START)

    def test_oversized_message_does_not_hide_ordinary_message_at_same_instant_on_retry(self):
        stamp = (START + dt.timedelta(minutes=1)).isoformat()
        items = [(stamp, 'claude', 'a' * 80_000), (stamp, 'claude', MESSAGE)]
        with mock.patch.object(reactions, 'messages', return_value=items):
            self.git.side_effect = TimeoutError('busy')
            self.assertFalse(reactions.run(self.cfg)[0])
            self.git.side_effect = None
            for _ in range(3):
                for n in range(len(reactions.read_state(self.cfg).get('incomplete', [])), 0, -1):
                    reactions.run(self.cfg, retry=n)
                if self.ask.called:
                    break
        self.ask.assert_called_once()
        self.assertIn(MESSAGE, self.ask.call_args.args[0])
        self.assertEqual(sum(w['messages'] for w in reactions.read_state(self.cfg)['incomplete']), 1)

    def test_missing_tail_after_oversized_message_stays_tracked(self):
        items = [((START + dt.timedelta(minutes=i)).isoformat(), 'claude', text)
                 for i, text in enumerate((MESSAGE, 'x' * 80_000, 'Remember the new examples.'), 1)]

        def history(start, end, *_):
            return [row for row in items if start < dt.datetime.fromisoformat(row[0]) <= end]

        with mock.patch.object(reactions, 'messages', side_effect=history):
            reactions.run(self.cfg)
            reactions.run(self.cfg)
            items.pop()
            reactions.run(self.cfg)
        state = reactions.read_state(self.cfg)
        tracked = sum(w['messages'] for w in state.get('incomplete', []))
        tracked += state.get('batch', {}).get('messages', 0)
        reviewed = sum('Remember the new examples.' in c.args[0] for c in self.ask.call_args_list)
        self.assertEqual(tracked + reviewed, 2)

    def test_deferred_retry_keeps_evidence_seen_on_both_branches(self):
        styling = 'feed123 02-10 08:05 Styling'
        handled = 'abcd123 02-10 08:00 Handle examples'
        self.git.return_value = styling
        self.ask.side_effect = ValueError('bad reply')
        self.assertFalse(reactions.run(self.cfg)[0])
        self.ask.reset_mock(side_effect=True)
        self.ask.return_value = [{'kind': 'objection', 'quote': MESSAGE, 'handled': False}]
        self.git.return_value = handled
        self.assertFalse(reactions.run(self.cfg)[0])
        self.git.return_value = styling
        self.assertFalse(reactions.run(self.cfg, retry=1)[0])
        self.ask.assert_not_called()
        self.git.return_value = styling + '\n' + handled
        self.ask.return_value = []
        self.assertTrue(reactions.run(self.cfg, retry=1)[0])
        self.ask.assert_called_once()
