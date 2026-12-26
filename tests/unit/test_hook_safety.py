"""Exercise the hook entry points with real, isolated state."""
import datetime as dt
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from helpers import ROOT, make_vault, write


class HookSafetyTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.vault, cfg = make_vault(self.base)
        self.scripts = self.vault / '.brain' / 'scripts'
        shutil.copytree(ROOT / 'brain' / 'scripts', self.scripts,
                        ignore=shutil.ignore_patterns('.state', '__pycache__'))
        self.cfg = write(self.scripts.parent / 'config.json', json.dumps(cfg))
        self.home = self.base / 'home'
        self.home.mkdir()
        self.env = dict(os.environ, HOME=str(self.home), USERPROFILE=str(self.home),
                        NEOMYELIN_CONFIG=str(self.cfg), NEOMYELIN_INVOKED_BY='', PYTHONUTF8='1')

    def run_hook(self, script, args, payload):
        result = subprocess.run([sys.executable, str(self.scripts / script), *args],
                                input=json.dumps(payload), text=True, encoding='utf-8', env=self.env,
                                capture_output=True, cwd=self.vault, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout) if result.stdout.strip() else None

    def event(self, name, **payload):
        return self.run_hook('receipt_gate.py', ['--harness', 'claude', '--event', name],
                             {'session_id': 'garden', **payload})

    def test_background_task_defers_one_reminder_until_completion(self):
        for _ in range(3):
            self.event('PostToolUse', tool_name='Edit')
        transcript = self.home / '.claude' / 'projects' / 'sample' / 'garden.jsonl'
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        rows = [
            {'type': 'assistant', 'message': {'role': 'assistant', 'content': [
                {'type': 'tool_use', 'name': 'Bash', 'id': 'tool1', 'input': {'run_in_background': True}}]}},
            {'type': 'user', 'toolUseResult': {'backgroundTaskId': 'work1'},
             'message': {'role': 'user', 'content': [
                 {'type': 'tool_result', 'tool_use_id': 'tool1', 'content': 'started'}]}},
        ]

        def stop():
            write(transcript, ''.join(json.dumps(dict(row, timestamp=now, sessionId='garden')) + '\n'
                                      for row in rows))
            return self.event('Stop', transcript_path=str(transcript))

        self.assertIsNone(stop())
        rows.append({'type': 'queue-operation', 'operation': 'enqueue', 'content':
                     '<task-notification><task-id>work1</task-id><status>completed</status></task-notification>'})
        answer = stop()
        self.assertEqual(answer['decision'], 'block')
        self.assertIn('[Memory: Receipt]', answer['reason'])
        self.assertIsNone(self.event('Stop', stop_hook_active=True))
        self.assertIsNone(stop())

    def test_stop_failure_is_visible_once_without_recording_payload(self):
        secret = 'sensitive-marker-827'
        self.cfg.write_text('invalid', encoding='utf-8')
        for _ in range(2):
            self.assertIsNone(self.event('Stop', session_id=secret, last_assistant_message=secret))
        self.assertFalse(any(secret.encode() in f.read_bytes() for f in self.scripts.parent.rglob('*')
                             if f.is_file()))
        self.cfg.write_text(json.dumps(make_vault(self.base)[1]), encoding='utf-8')
        result = subprocess.run([sys.executable, str(self.scripts / 'doctor.py'), '--json',
                                 '--home', str(self.home)], env=self.env, cwd=self.vault,
                                capture_output=True, text=True, encoding='utf-8', timeout=45)
        report = json.loads(result.stdout)
        warnings = [c for c in report['checks'] if c['status'] != 'OK' and c['name'] == 'Hook activity'
                    and ('receipt_gate' in str(c).lower() or 'stop' in str(c).lower())]
        self.assertEqual(len(warnings), 1, warnings)
        self.assertNotIn(secret, result.stdout)

    def test_broken_git_checker_denies_git_and_allows_other_tools(self):
        write(self.scripts / 'git_guard.py', "raise ImportError('sensitive-marker-827')\n")

        def check(command):
            return self.run_hook('git_gate.py', ['--pre-tool-use'],
                                 {'tool_name': 'Bash', 'tool_input': {'command': command},
                                  'cwd': str(self.vault)})

        # A read-only Git command normally passes, so it distinguishes a failed
        # checker from an ordinary whole-tree refusal.
        for command in ('git status', ['bash', '-lc', 'git reset --hard']):
            with self.subTest(command=command):
                answer = check(command)
                self.assertIsNotNone(answer)
                output = answer['hookSpecificOutput']
                self.assertEqual(output['hookEventName'], 'PreToolUse')
                self.assertEqual(output['permissionDecision'], 'deny')
                self.assertNotIn('sensitive-marker-827', str(answer))
        for other in ('python -V', 'rg -n git README.md', 'cat .git/HEAD', 'echo git reset --hard'):
            with self.subTest(other=other):
                self.assertIsNone(check(other))

    def test_background_count_and_rewrite_do_not_spend_the_reminder(self):
        for _ in range(3):
            self.event('PostToolUse', tool_name='Edit')
        self.assertIsNone(self.event('Stop', background_task_count=2))
        self.assertIsNone(self.event('Stop', stop_hook_active=True))
        self.assertEqual(self.event('Stop', background_task_count=0)['decision'], 'block')
        self.assertIsNone(self.event('Stop'))

    def test_temporary_language_failure_cannot_consume_an_undelivered_reminder(self):
        for _ in range(3):
            self.event('PostToolUse', tool_name='Edit')
        module = self.scripts / 'language_gate.py'
        saved = module.rename(module.with_suffix('.hold'))
        try:
            first = self.event('Stop')
        finally:
            saved.rename(module)
        delivered = [answer for answer in (first, self.event('Stop'), self.event('Stop')) if answer]
        self.assertEqual(len(delivered), 1)
        self.assertIn('[Memory: Receipt]', delivered[0]['reason'])

    def test_opt_out_survives_a_language_module_failure(self):
        module = self.scripts / 'language_gate.py'
        saved = module.rename(module.with_suffix('.hold'))
        try:
            self.event('UserPromptSubmit', prompt='[no-record] Work privately.')
        finally:
            saved.rename(module)
        for _ in range(3):
            self.event('PostToolUse', tool_name='Edit')
        self.assertIsNone(self.event('Stop'))

    def test_completed_jobs_after_long_output_and_multiple_notifications(self):
        for _ in range(3):
            self.event('PostToolUse', tool_name='Edit')
        path = self.home / '.claude' / 'projects' / 'example' / 'garden.jsonl'
        rows = [{'type': 'user', 'toolUseResult': {'backgroundTaskId': name}}
                for name in ('first', 'second')]

        def stop():
            now = dt.datetime.now(dt.timezone.utc).isoformat()
            write(path, ''.join(json.dumps(dict(row, sessionId='garden', timestamp=now)) + '\n'
                                for row in rows))
            return self.event('Stop', transcript_path=str(path))

        self.assertIsNone(stop())
        rows.extend([{'type': 'user', 'message': {'content': 'x' * 17_000}}] * 65)
        self.assertIsNone(stop())
        rows.append({'type': 'user', 'isMeta': True, 'message': {'content': [
            {'type': 'text', 'text': f'<task-notification><task-id>{name}</task-id>'
                                     '<status>completed</status></task-notification>'}
            for name in ('first', 'second')]}})
        self.assertEqual(stop()['decision'], 'block')
        self.assertIsNone(stop())

    def test_git_fallback_understands_shell_script_boundaries(self):
        (self.scripts / 'git_guard.py').rename(self.scripts / 'git_guard.hold')

        def check(value):
            return self.run_hook('git_gate.py', ['--pre-tool-use'],
                                 {'tool_name': 'Bash', 'tool_input': {'command': value}})

        for value in (['bash', '-lc', '--', 'git reset --hard'],
                      'cd repo && \\\ngit reset --hard', 'echo result # ok\ngit reset --hard'):
            with self.subTest(command=value):
                result = check(value)
                self.assertIsNotNone(result)
                self.assertEqual(result['hookSpecificOutput']['permissionDecision'], 'deny')
        for value in ("rg -n git README.md # don't edit", "echo OK # don't run git here",
                      "cat <<'EXAMPLE'\ngit status\nEXAMPLE\n"):
            with self.subTest(command=value):
                self.assertIsNone(check(value))

    def test_no_subagents_does_not_mean_no_shell_jobs(self):
        for _ in range(3):
            self.event('PostToolUse', tool_name='Edit')
        path = self.home / '.claude' / 'projects' / 'example' / 'garden.jsonl'
        row = {'type': 'user', 'sessionId': 'garden', 'toolUseResult': {'backgroundTaskId': 'job'}}
        write(path, json.dumps(row) + '\n')
        self.assertIsNone(self.event('Stop', transcript_path=str(path), active_subagent_count=0))
        self.assertIsNone(self.event('Stop', transcript_path=str(path), has_background_agents=False))
        done = {'type': 'queue-operation', 'operation': 'enqueue', 'sessionId': 'garden',
                'content': '<task-notification><task-id>job</task-id><status>completed</status></task-notification>'}
        write(path, json.dumps(row) + '\n' + json.dumps(done) + '\n')
        self.assertEqual(self.event('Stop', transcript_path=str(path))['decision'], 'block')
        self.assertIsNone(self.event('Stop', transcript_path=str(path)))

    def test_missing_checker_handles_env_options_and_literal_redirects(self):
        def invoke(value):
            return self.run_hook('git_gate.py', ['--pre-tool-use'],
                                 {'tool_name': 'Bash', 'tool_input': {'command': value}})

        (self.scripts / 'git_guard.py').rename(self.scripts / 'git_guard.hold')
        for value in (['env', '--', 'bash', '-lc', 'git reset --hard'],
                      ['env', '-u', 'GIT_DIR', '-u', 'GIT_WORK_TREE', 'bash', '-c', 'git reset --hard']):
            with self.subTest(command=value):
                result = invoke(value)
                self.assertIsNotNone(result)
                self.assertEqual(result['hookSpecificOutput']['permissionDecision'], 'deny')
        self.assertIsNone(invoke("cat > README.md <<'EOF'\ngit status\nEOF\n"))
        self.assertIsNone(invoke(['env', '-u', 'GIT_DIR', 'echo', 'git']))
