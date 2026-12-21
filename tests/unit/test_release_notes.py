"""Release policy tests with temporary files and mocked subprocesses."""
from __future__ import annotations

import contextlib
import io
from pathlib import Path
import re
import subprocess
import tempfile
import unittest
from unittest import mock

from helpers import ROOT, write

import release

VERSION = '9.9.9'
TODAY = '2026-10-26'
FIX = [('Night run', 'no longer stops half way.')]
ADD = [('Session alarms', 'reach the session start first.')]


def section(version: str, date: str = TODAY, **groups: list[tuple[str, str]]) -> str:
    lines = [f'## [{version}] - {date}', '']
    for group, items in groups.items():
        lines += [f'### {group}', '', *(f'- **{label}:** {text}' for label, text in items), '']
    return '\n'.join(lines) + '\n'


def changelog(*sections: str, unreleased: str = '') -> str:
    return ('# Changelog\n\nEvery release, newest first.\n\n- **PATCH** (1.2.1): fixes only.\n\n'
            f'## [Unreleased]\n\n{unreleased}' + ''.join(sections))


def notes(version: str, labels: list[str]) -> str:
    bullets = ''.join(f'- **{label}:** what it does.\n' for label in labels)
    return (f'# NeoMyelin v{version}\n\nWhat changed.\n\n## What\'s new\n\n### Area\n\n{bullets}\n'
            '## Rollback notes\n\n- **Going back:** install the release before this one.\n')


class FakeRun:
    """Stands in for subprocess.run: records each command and succeeds with empty output (a clean
    `git status`, a green gate, a push and a `gh` call that worked)."""

    def __init__(self):
        self.calls: list[list[str]] = []

    def __call__(self, command, *args, **kwargs):
        self.calls.append([str(part) for part in command])
        return subprocess.CompletedProcess(command, 0, stdout='', stderr='')

    def starting(self, *prefix: str) -> list[list[str]]:
        return [call for call in self.calls if call[:len(prefix)] == list(prefix)]


class ReleaseCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.notes = self.base / 'releases'
        self.changelog = self.base / 'CHANGELOG.md'
        self.run = FakeRun()
        archive = self.base / f'neomyelin-v{VERSION}.zip'
        self.build = mock.Mock(return_value=(archive, archive.with_name(archive.name + '.sha256')))
        self.zip_gate = mock.Mock(return_value=0)
        for patch in (mock.patch.object(release, 'NOTES', self.notes),
                      mock.patch.object(release, 'CHANGELOG', self.changelog),
                      mock.patch.object(release, 'today', return_value=TODAY),
                      mock.patch.object(release, 'zip_gate', self.zip_gate),
                      mock.patch.object(release.subprocess, 'run', self.run),
                      mock.patch.object(release, 'product_files', return_value=['install.py']),
                      mock.patch.object(release, 'check', return_value=[]),
                      mock.patch.object(release, 'build_zip', self.build)):
            patch.start()
            self.addCleanup(patch.stop)

    def release(self, *argv: str, version: str = VERSION) -> tuple[int, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = release.main([version, *argv])
        return code, err.getvalue()

    def describe(self, version: str = VERSION, previous: str = '9.9.8', date: str = TODAY, unreleased: str = '',
                 labels: list[str] | None = None, **groups: list[tuple[str, str]]) -> Path:
        """CHANGELOG.md with [version] on top of [previous], and notes whose What's new has the same
        labels (or `labels`)."""
        groups = groups or {'Fixed': FIX}
        write(self.changelog, changelog(section(version, date, **groups),
                                        section(previous, '2026-10-01', Added=[('Start', 'it starts.')]),
                                        unreleased=unreleased))
        if labels is None:
            labels = [label for items in groups.values() for label, _ in items]
        return write(self.notes / f'v{version}.md', notes(version, labels))

    def refused(self, version: str = VERSION) -> str:
        code, err = self.release(version=version)
        self.assertEqual(code, 1, err)
        self.assertEqual(self.run.calls, [])  # no git status, no gate, no push, no gh
        self.build.assert_not_called()
        return err


class ReleaseNotesTests(ReleaseCase):
    def test_a_version_with_a_leading_zero_is_no_version(self):
        # `01.3.0` compared equal to the changelog's [1.3.0] and reached the build.
        for version in ('01.3.0', '1.03.0', '1.3.00'):
            with self.subTest(version=version), self.assertRaises(SystemExit), \
                    mock.patch('sys.stderr', io.StringIO()):
                release.main([version])
        for version in ('1.3.0', '0.10.0', '10.0.1'):
            self.assertIsNotNone(release.VERSION_RE.fullmatch(version), version)

    def test_missing_notes_stop_before_anything_runs_and_name_the_file(self):
        code, err = self.release()
        self.assertEqual(code, 1)
        self.assertIn('release notes missing', err)
        self.assertIn(str(self.notes / f'v{VERSION}.md'), err)
        self.assertEqual(self.run.calls, [])  # no git status, no gate, no push, no gh
        self.build.assert_not_called()

    def test_empty_or_non_utf8_notes_stop_too(self):
        # A non-UTF-8 file would pass the gate's grep unread (it skips what it cannot decode).
        for data, problem in ((b' \r\n\n', 'empty'), ('Café notes'.encode('cp1252'), 'not UTF-8')):
            with self.subTest(problem=problem):
                (self.notes / f'v{VERSION}.md').parent.mkdir(parents=True, exist_ok=True)
                (self.notes / f'v{VERSION}.md').write_bytes(data)
                code, err = self.release()
                self.assertEqual(code, 1)
                self.assertIn(f'release notes {problem}', err)
                self.assertEqual(self.run.calls, [])
                self.build.assert_not_called()

    def test_a_red_gate_inside_the_zip_stops_before_the_public_repo(self):
        # What users unpack is gated, not only the dev tree (2026-10-12: two tests passed here, failed there).
        self.describe()
        self.zip_gate.return_value = 1
        code, err = self.release()
        self.assertEqual(code, 1)
        self.assertIn('inside', err)
        self.assertEqual(self.run.starting('gh'), [])

    def test_a_build_without_publish_calls_no_gh(self):
        self.describe()
        code, err = self.release()
        self.assertEqual(code, 0, err)
        self.build.assert_called_once()
        self.assertEqual(self.run.starting('gh'), [])


class ChangelogTests(ReleaseCase):
    """Each refusal stops before `git status`, the gate and the build, and names its fix."""

    def test_a_described_release_of_each_weight_passes_and_builds(self):
        breaking = [('Vault format', '**BREAKING** receipts move to a new folder; the notes say how.')]
        cases = (('1.2.1', {'Fixed': FIX}), ('1.2.1', {'Security': FIX}),
                 ('1.3.0', {'Added': ADD, 'Fixed': FIX}), ('1.3.0', {'Removed': ADD}),
                 ('1.3.0', {'Deprecated': ADD}), ('2.0.0', {'Changed': breaking, 'Fixed': FIX}))
        for version, groups in cases:
            with self.subTest(version=version, groups=list(groups)):
                self.build.reset_mock()
                self.describe(version, previous='1.2.0', **groups)
                code, err = self.release(version=version)
                self.assertEqual(code, 0, err)
                self.build.assert_called_once()

    def test_labels_match_whatever_their_case_or_closing_colon_and_may_sit_outside_whats_new(self):
        # "Going back" is in the notes under Rollback notes, not What's new: the notes still carry it.
        self.describe(labels=['night RUN'], Fixed=FIX + [('Going back', 'works from any release.')])
        code, err = self.release()
        self.assertEqual(code, 0, err)

    def test_a_missing_or_non_utf8_changelog_stops_the_release(self):
        write(self.notes / f'v{VERSION}.md', notes(VERSION, ['Night run']))
        self.assertIn('CHANGELOG.md is missing', self.refused())
        self.changelog.write_bytes(changelog(section(VERSION, Fixed=[('Café', 'opens.')])).encode('cp1252'))
        self.assertIn('CHANGELOG.md is not UTF-8', self.refused())

    def test_no_section_dated_today_stops_the_release(self):
        self.describe()
        write(self.changelog, changelog(section('9.9.8', '2026-10-01', Added=ADD)))
        err = self.refused()
        self.assertIn(f'no `## [{VERSION}] - {TODAY}` section', err)
        self.describe(date='2026-10-25')
        err = self.refused()
        self.assertIn(f'[{VERSION}] is dated 2026-10-25, not today: make the heading `## [{VERSION}] - {TODAY}`', err)

    def test_lines_left_in_unreleased_stop_the_release(self):
        self.describe(unreleased='### Added\n\n- **Later:** still being built.\n\n')
        err = self.refused()
        self.assertIn(f'## [Unreleased] still holds 1 line(s): move them under `## [{VERSION}] - {TODAY}`', err)

    def test_a_number_that_is_not_the_next_one_is_refused(self):
        for version, groups in (('1.4.0', {'Added': ADD}), ('1.2.2', {'Fixed': FIX}), ('2.1.0', {'Added': ADD})):
            with self.subTest(version=version):
                self.describe(version, previous='1.2.0', **groups)
                err = self.refused(version)
                self.assertIn(f'{version} is not the next number after 1.2.0, the section below it: '
                              f'release 1.2.1, 1.3.0 or 2.0.0', err)

    def test_a_release_below_a_newer_section_is_refused(self):
        write(self.notes / 'v1.2.1.md', notes('1.2.1', ['Night run']))
        write(self.changelog, changelog(section('1.3.0', Added=ADD), section('1.2.1', Fixed=FIX),
                                        section('1.2.0', '2026-10-12', Added=ADD)))
        self.assertIn('[1.3.0] sits above [1.2.1]: a release is the newest section', self.refused('1.2.1'))

    def test_a_newer_version_dated_before_the_one_below_is_refused(self):
        self.describe(previous='1.2.0', Fixed=FIX)
        write(self.changelog, changelog(section(VERSION, TODAY, Fixed=FIX), section('9.9.8', '2026-10-30', Added=ADD)))
        self.assertIn(f'[{VERSION}] - {TODAY} sits above [9.9.8] - 2026-10-30; newest first', self.refused())

    def test_the_number_must_match_the_weight_of_the_lines(self):
        breaking = [('Vault format', 'receipts move to a new folder. **BREAKING**')]
        cases = (('1.3.0', {'Fixed': FIX}, 'it has only Fixed and Security lines, which make a PATCH: release 1.2.1'),
                 ('1.3.0', {'Security': FIX}, 'which make a PATCH: release 1.2.1'),
                 ('1.2.1', {'Added': ADD}, '"Session alarms" is under Added, and a PATCH carries only Fixed and '
                                           'Security lines: release 1.3.0'),
                 ('1.2.1', {'Fixed': FIX, 'Changed': ADD}, '"Session alarms" is under Changed'),
                 ('1.2.1', {'Removed': ADD}, '"Session alarms" is under Removed'),
                 ('2.0.0', {'Added': ADD}, 'no line is marked **BREAKING**, and only a vault-format break is a '
                                           'MAJOR: release 1.3.0'),
                 ('2.0.0', {'Fixed': FIX}, 'no line is marked **BREAKING**'),
                 ('1.3.0', {'Changed': breaking}, '"Vault format" is marked **BREAKING**, which breaks the vault '
                                                  'format: release 2.0.0'),
                 ('1.2.1', {'Fixed': breaking}, 'release 2.0.0 instead'),
                 # the mark on a wrapped second line, as the real file wraps at about 100 characters
                 ('1.3.0', {'Changed': [('Vault format', 'receipts move to a new folder\n  in the vault. **BREAKING**')]},
                  '"Vault format" is marked **BREAKING**'))
        for version, groups, expected in cases:
            with self.subTest(version=version, groups=list(groups)):
                self.describe(version, previous='1.2.0', **groups)
                self.assertIn(expected, self.refused(version))

    def test_labels_the_release_notes_lack_are_refused_by_name(self):
        self.describe(labels=['Night run'], Fixed=FIX + [('Crash on start', 'is gone.')])
        err = self.refused()
        self.assertIn(f'"Crash on start" is in CHANGELOG.md [{VERSION}] but not in', err)
        self.assertNotIn('Night run', err)

    def test_whats_new_labels_the_changelog_lacks_are_refused_by_name(self):
        self.describe(labels=['Night run', 'Faster recall'])
        err = self.refused()
        self.assertIn(f'"Faster recall" is under What\'s new in', err)
        self.assertIn(f'but not in CHANGELOG.md [{VERSION}]: add a change line with this bold label', err)

    def test_notes_without_whats_new_are_refused(self):
        self.describe()
        write(self.notes / f'v{VERSION}.md', f'# NeoMyelin v{VERSION}\n\n- **Night run:** fixed.\n')
        self.assertIn("has no `## What's new` section", self.refused())

    def test_the_changelog_keeps_its_own_format(self):
        top = section(VERSION, Fixed=FIX)
        below = section('9.9.8', '2026-10-01', Added=ADD)
        cases = {
            'no bold label': (changelog(top.replace('- **Night run:** no', '- Night run: no'), below),
                              'start the line with a bold label'),
            'unknown group': (changelog(top.replace('### Fixed', '### Fixes'), below), '"### Fixes" is not a group'),
            'bad heading': (changelog(top.replace(f'] - {TODAY}', f'] {TODAY}'), below),
                            'write the heading as `## [x.y.z] - YYYY-MM-DD`'),
            'not a date': (changelog(top.replace(TODAY, '2026-13-40'), below), '2026-13-40 is not a date'),
            'no unreleased on top': (changelog(top, below).replace('## [Unreleased]\n', ''),
                                     'the first section must be `## [Unreleased]`'),
            'oldest first': (changelog(below, top), 'newest first, each version once'),
            'empty group': (changelog(top.replace('### Fixed', '### Added\n\n### Fixed'), below),
                            '"### Added" has no lines'),
            'loose text': (changelog(top + 'We also tidied up.\n\n', below), 'text outside a change line'),
            'no lines': (changelog(f'## [{VERSION}] - {TODAY}\n\n', below), f'[{VERSION}] has no change lines'),
        }
        for case, (text, expected) in cases.items():
            with self.subTest(case=case):
                write(self.notes / f'v{VERSION}.md', notes(VERSION, ['Night run']))
                write(self.changelog, text)
                self.assertIn(expected, self.refused())


class RealChangelogTests(unittest.TestCase):
    """The shipped CHANGELOG.md, back-filled from the published releases."""

    def setUp(self):
        self.text = (ROOT / 'CHANGELOG.md').read_text(encoding='utf-8')
        self.sections, self.problems = release.parse_changelog(self.text)

    def test_it_parses_with_every_release_and_the_date_github_published_it(self):
        self.assertEqual(self.problems, [])
        self.assertEqual(self.sections[0].heading, '## [Unreleased]')
        # `gh release view vX.Y.Z --repo Estaed/neomyelin --json publishedAt`, 2026-10-26.
        self.assertEqual([(item.name, item.date) for item in self.sections[-5:]],
                         [('1.2.0', '2026-10-12'), ('1.1.0', '2026-10-10'), ('1.0.2', '2026-10-07'),
                          ('1.0.1', '2026-10-07'), ('1.0.0', '2026-10-01')])
        self.assertIsNone(re.search(r'Task-\d', self.text))  # written for users: no task ids

    def test_its_1_2_0_section_agrees_with_the_frozen_release_notes(self):
        notes = (ROOT / 'docs' / 'releases' / 'v1.2.0.md').read_text(encoding='utf-8')
        self.assertEqual(len(release.notes_labels(notes)[1]), 15)  # the check below is not vacuous
        section = next(item for item in self.sections if item.name == '1.2.0')
        self.assertEqual(release.label_problems(section, notes, 'docs/releases/v1.2.0.md'), [])


class ShippedFilesTests(unittest.TestCase):
    def test_this_test_stays_with_release_py_in_the_dev_repo(self):
        tracked = 'scripts/release.py\nscripts/gate.py\ntests/unit/test_gate.py\ntests/unit/test_release_notes.py\n'
        with mock.patch.object(release, 'git', return_value=tracked):
            self.assertEqual(release.product_files(), ['scripts/gate.py', 'tests/unit/test_gate.py'])

    def test_the_changelog_ships_and_a_product_without_it_is_refused(self):
        with mock.patch.object(release, 'git', return_value='CHANGELOG.md\nnotes.md\nREADME.md\n'):
            self.assertEqual(release.product_files(), ['CHANGELOG.md', 'README.md'])
        self.assertIn('missing: CHANGELOG.md', release.check([]))


if __name__ == '__main__':
    unittest.main()
