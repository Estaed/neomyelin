"""Stale recall must not serve text after the owner withdraws it."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from helpers import make_vault, task, write, write_config

import prompt_recall
import recall


QUERY = 'amber temple copper sandstone fountain'
PUBLIC = 'knowledge/control.md'


class RecallScopeTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.vault, cfg = make_vault(root)
        self.enterContext(mock.patch.dict(os.environ, {
            'NEOMYELIN_CONFIG': str(write_config(root, cfg)), 'NEOMYELIN_RECALL': 'bm25',
        }))
        self.enterContext(mock.patch.object(recall, 'STATE_DIR', root / 'index'))
        self.enterContext(mock.patch.object(prompt_recall, 'STATE_DIR', root / 'state'))
        self.enterContext(mock.patch.object(prompt_recall, 'background_refresh'))
        self.enterContext(mock.patch.object(recall, '_embed', side_effect=self.embed))
        write(self.vault / PUBLIC, 'amber temple copper sandstone guide')
        for n in range(6):
            write(self.vault / f'notes/{n}.md', 'bread starters')
        self.note = write(self.vault / 'knowledge/a.md', '# Withdrawn\n\n' + QUERY)
        self.other = write(self.vault / 'knowledge/b.md', QUERY)
        task(self.vault, 'old', title=QUERY, status='active')

    @staticmethod
    def embed(texts):
        return [[1., 0.] if 'fountain' in text else
                [0.9, 0.1] if 'guide' in text else [0., 1.] for text in texts]

    def withdraw(self):
        private = self.vault / '700-Private' / 'a.md'
        private.parent.mkdir()
        self.note.rename(private)
        self.other.unlink()
        task(self.vault, 'old', title=QUERY, status='done')
        return private

    def test_withdrawal_precedes_ranking_and_survives_interrupted_refresh(self):
        for engine in ('bm25', 'ollama'):
            recall.build(engine)
        private = self.withdraw()
        for engine in ('bm25', 'ollama'):
            with self.subTest(engine=engine), mock.patch.dict(os.environ, NEOMYELIN_RECALL=engine):
                warnings = []
                with mock.patch.object(recall, 'build', side_effect=AssertionError('unexpected refresh')):
                    hits = recall.search(QUERY, k=1, refresh=False, log=warnings.append)[1]
                    self.assertEqual([r['path'] for r in hits], [PUBLIC])
                    self.assertTrue(any('stale' in w for w in warnings))
                    self.assertEqual([h['path'] for h in prompt_recall.find(QUERY, True)], [PUBLIC])
                with mock.patch.object(recall, '_save_index', side_effect=OSError('interrupted')):
                    with self.assertRaises(OSError):
                        recall.build(engine)
                self.assertEqual([h['path'] for h in recall.search(QUERY, refresh=False)[1]], [PUBLIC])
                self.assertEqual([h['path'] for h in recall.search(QUERY)[1]], [PUBLIC])
        private.rename(self.note)
        self.assertIn('knowledge/a.md', [h['path'] for h in recall.search(QUERY)[1]])

    def test_path_reuse_with_identical_size_and_timestamp_does_not_restore_cached_text(self):
        recall.build('bm25')
        private = self.withdraw()
        stamp = private.stat().st_mtime_ns
        self.note.write_bytes(b'X' * private.stat().st_size)
        os.utime(self.note, ns=(stamp, stamp))
        hits = recall.search(QUERY, refresh=False)[1]
        self.assertEqual([row['path'] for row in hits], [PUBLIC])
        block = prompt_recall.context_for(json.dumps({'session_id': 'scope', 'prompt': QUERY}))
        self.assertIn(PUBLIC, block)
        self.assertNotIn('Withdrawn', block)
        self.assertNotIn('knowledge/a.md', block)

    def test_unreadable_public_file_is_not_a_cached_fallback(self):
        recall.build('bm25')
        original = Path.read_bytes

        def read(path):
            if path == self.note:
                raise PermissionError('unavailable')
            return original(path)

        with mock.patch.object(Path, 'read_bytes', read):
            for refresh in (False, True):
                hits = recall.search('withdrawn', refresh=refresh)[1]
                self.assertEqual(hits, [])

    def test_old_folder_replaced_by_link_into_private_is_out_of_scope(self):
        import skills_hub

        folder = self.vault / 'knowledge'
        hidden = self.vault / '700-Private' / 'notes'
        hidden.parent.mkdir()
        for engine in ('bm25', 'ollama'):
            recall.build(engine)
        folder.rename(hidden)
        if not skills_hub.make_link(folder, hidden):
            self.skipTest('directory links unavailable')
        try:
            for engine in ('bm25', 'ollama'):
                with self.subTest(engine=engine), mock.patch.dict(os.environ, NEOMYELIN_RECALL=engine):
                    for refresh in (False, True):
                        hits = recall.search(QUERY, refresh=refresh)[1]
                        self.assertFalse(any(h['path'].startswith('knowledge/') for h in hits))
        finally:
            skills_hub.unlink(folder)
        self.assertTrue((hidden / 'a.md').exists())

    def test_long_task_with_new_due_date_keeps_its_match_but_changed_text_does_not(self):
        title = 'observatory alignment procedure'
        for engine in ('bm25', 'ollama'):
            with self.subTest(engine=engine), mock.patch.dict(os.environ, NEOMYELIN_RECALL=engine):
                def save(day, suffix):
                    task(self.vault, 'survey', title=title, next_action='x' * 300 + suffix,
                         status='active', due_at=f'2026-08-{day}')

                def matches():
                    return [h['path'] for h in recall.search(title, refresh=False, k=20)[1]]

                save(12, 'a')
                recall.build(engine)
                save(15, 'a')
                self.assertIn('tasks/survey.md', matches())
                save(15, 'b')
                self.assertNotIn('tasks/survey.md', matches())

    def test_withdrawal_while_assembling_later_hit_invalidates_earlier_preview(self):
        for engine in ('bm25', 'ollama'):
            with self.subTest(engine=engine), mock.patch.dict(os.environ, NEOMYELIN_RECALL=engine):
                recall.build(engine)
                seen = []
                original = recall._summary
                private = self.vault / '700-Private' / 'withdrawn.md'
                private.parent.mkdir(exist_ok=True)

                def withdraw_first(vault, key, *args):
                    if len(seen) == 1:
                        (vault / seen[0]).rename(private)
                    seen.append(key)
                    return original(vault, key, *args)

                with mock.patch.object(recall, '_summary', withdraw_first):
                    hits = recall.search(QUERY, refresh=False)[1]
                self.assertTrue(private.exists())
                private.rename(self.vault / seen[0])
                self.assertNotIn(seen[0], [hit['path'] for hit in hits])
                self.assertIn(PUBLIC, [hit['path'] for hit in hits])

    @unittest.skipUnless(os.name == 'nt', 'Windows task paths are case insensitive')
    def test_windows_capitalized_tasks_stay_closed_after_refresh(self):
        folder = self.vault / 'tasks'
        folder.rename(self.vault / 'intermediate')
        (self.vault / 'intermediate').rename(self.vault / 'Tasks')
        if not folder.exists():
            self.skipTest('case-sensitive directory')
        for engine in ('bm25', 'ollama'):
            with self.subTest(engine=engine), mock.patch.dict(os.environ, NEOMYELIN_RECALL=engine):
                path = task(self.vault, 'old', title=QUERY, status='active', due_at='2026-08-12')
                recall.build(engine)
                hits = recall.search(QUERY, refresh=False)[1]
                self.assertIn('due 2026-08-12', prompt_recall.format_hits(self.vault, hits))
                task(self.vault, 'old', title=QUERY, status='done')
                with path.open('a', encoding='utf-8') as stream:
                    stream.write(QUERY)
                for refresh in (False, True, False):
                    self.assertFalse(any(h['path'].endswith('/old.md')
                                         for h in recall.search(QUERY, refresh=refresh)[1]))

    def test_directory_exclusions_preserve_unicode_regex_matches(self):
        for name in ('700-PR\u0130VATE', '900-ARCH\u0130VE'):
            with self.subTest(folder=name):
                write(self.vault / name / 'hidden.md', QUERY)
                self.assertNotIn(name + '/hidden.md', recall.documents(self.vault))
