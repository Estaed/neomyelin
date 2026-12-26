#!/usr/bin/env python3
"""Turn-end reminders: a receipt, a knowledge note for each learning, and the reply's language.

    hook: python .brain/scripts/receipt_gate.py --harness claude|codex|agy --event <Event>

Session start context alone forgets mid-session; the receipt is what makes the vault
accumulate. The receipt reminder fires once per session, in and outside the vault, and never
again after it was shown, after a receipt carrying this session's value exists in `receipts/`, or
after a prompt holding the opt-out marker (OPT_OUT: `[no-record]`). Once that receipt exists and
holds a `**Learning**` item while no note under `knowledge/concepts/` was written or changed since
the session began, a second reminder asks for the note, once per session (the nightly knowledge
audit only catches it a day later). The language check (language_gate.py) asks, once per turn,
for a reply that slid into English to be rewritten in the language the user wrote in. Reminders
due at the same Stop go out as one block.

Claude Code and Codex (one shape for both):
    UserPromptSubmit   counts a human prompt; notes the opt-out and the prompt's language
    PostToolUse        counts a file edit (matcher Edit|Write|MultiEdit|NotebookEdit|apply_patch)
    Stop               3+ edits, or 2+ prompts, and no receipt; a receipt with a learning and no
                       note; or a reply in English (`last_assistant_message`) to a prompt that was
                       not: `{"decision": "block", "reason": ...}`; `stop_hook_active` (the Stop
                       that follows a block) always passes. A positive background-work signal
                       defers the entire check until an idle Stop.

Antigravity (`agy`) runs Stop after every agent loop, so only a Stop with `fullyIdle` (the turn
is over) counts as a turn. agy has no edit or prompt event this layer uses and its Stop output
has no verified way to show text, so after 2 idle turns without a receipt the reminder is
queued and agy_hook.py shows it once, through PreInvocation's `injectSteps`, at the start of
the next turn; the learning reminder is queued the same way. The language check needs the
prompt and the reply, which agy's events do not carry, so agy has none. The conversation id is
the session id.

Session events under .state/receipt_gate/ are append-only. Claude Stops also remember a
bounded set of expiring task hashes. State is pruned after 7 days. Any error lets the turn end.
"""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

STATE_DIR = SCRIPT_DIR / '.state' / 'receipt_gate'
STALE_SECONDS = 7 * 24 * 3600
EDITS = 3   # edits that make a session "changed files" (the original's threshold)
TURNS = 2   # prompts (Claude, Codex) or idle turns (agy) that make it "several turns"
# A prompt holding this marker: this session is not recorded.
OPT_OUT = ('[no-record]',)  # prompt_recall.OPT_OUT
INVOKED_ENV = 'NEOMYELIN_INVOKED_BY'  # memory_context.INVOKED_ENV: the layer's own processes
HARNESSES = ('claude', 'codex', 'agy')  # also brain.py's --harness names
EVENTS = ('UserPromptSubmit', 'PostToolUse', 'Stop')
TEXTS = {
    'edited': 'Files changed in this session and it has no receipt yet. If the work is done, write one now',
    'chat': ('This session ran several turns without changing files and has no receipt yet. If an '
             'answer or a decision worth keeping came out of it, write one now'),
    'turns': 'This conversation ran several turns and has no receipt yet. If something worth keeping came out of it, write one now',
}
LEARNING = ('[Memory: Learning] This session\'s receipt has a **Learning** item, but no note in '
            '`{vault}/knowledge/concepts/` was written or changed in this session. Each learning '
            'becomes a short note there plus its row in `knowledge/index.md`; if a note already '
            'covers it, update that note.')


def digest(session_id: str) -> str:
    return hashlib.sha256(session_id.encode('utf-8')).hexdigest()


def _events_file(key: str) -> Path:
    return STATE_DIR / f'{key}.events'


def record(key: str, kind: str) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with _events_file(key).open('a', encoding='utf-8', newline='\n') as handle:
        handle.write(f'{kind} {time.time():.0f}\n')


def history(key: str) -> tuple[Counter, float | None]:
    """(event kind -> count, time of the first event)."""
    counts: Counter = Counter()
    first = None
    try:
        lines = _events_file(key).read_text(encoding='utf-8').splitlines()
    except FileNotFoundError:
        return counts, None
    for line in lines:
        kind, _, stamp = line.partition(' ')
        if kind not in ('prompt', 'optout', 'edit', 'turn') or not stamp.isdecimal():
            raise ValueError('Invalid receipt event')
        counts[kind] += 1
        first = min(first, float(stamp)) if first is not None else float(stamp)
    return counts, first


def _frontmatter(text: str) -> dict:
    lines = text.splitlines()
    if not lines or lines[0].strip() != '---':
        return {}
    try:
        end = next(index for index, line in enumerate(lines[1:], 1) if line.strip() == '---')
        value = json.loads('\n'.join(lines[1:end]))
    except (StopIteration, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def find_receipt(vault: Path, session: str, since: float | None) -> Path | None:
    """A receipt (receipts/*.md, JSON frontmatter) carrying this session's value. Receipts are
    written once, so files older than the session's first event are not read."""
    floor = (since or 0) - 120
    for path in (vault / 'receipts').glob('*.md'):
        try:
            if path.stat().st_mtime < floor:
                continue
            if _frontmatter(path.read_text(encoding='utf-8-sig')).get('session') == session:
                return path
        except (OSError, UnicodeError):
            continue
    return None


def has_receipt(vault: Path, session: str, since: float | None) -> bool:
    return find_receipt(vault, session, since) is not None


def notes_changed(vault: Path, since: float | None) -> bool:
    """A note under knowledge/concepts/ written or changed since the session's first event; by any
    tool or shell, so its mtime decides, not the edit events. An unknown start never nags."""
    if since is None:
        return True
    for path in (vault / 'knowledge' / 'concepts').rglob('*.md'):
        try:
            if path.stat().st_mtime >= since - 2:
                return True
        except OSError:
            continue
    return False


def learning_reminder(key: str, vault: Path, receipt: Path, since: float | None) -> str:
    """Once per session: the receipt holds a learning and no note was written for it."""
    from knowledge_audit import learnings  # noqa: PLC0415 - only a session with a receipt needs it
    try:
        body = receipt.read_text(encoding='utf-8-sig').split('---', 2)[2]
    except (OSError, UnicodeError, IndexError):
        return ''
    if not learnings(body) or notes_changed(vault, since) or (STATE_DIR / f'{key}.learned').exists():
        return ''
    return LEARNING.format(vault=vault.as_posix())


def reminder(kind: str, harness: str, vault: Path, session: str) -> str:
    python = 'py -3' if os.name == 'nt' else 'python3'  # each platform's default launcher
    command = f'{python} "{vault.as_posix()}/brain.py" receipt --file <receipt.json> --harness {harness}'
    return (f'[Memory: Receipt] {TEXTS[kind]}: {command}, with "session": "{session}" in the JSON. '
            'If the work is not done, write it when it is; if the session is not worth a record, '
            'say so in one sentence and stop.')


def _claim(path: Path) -> bool:
    """Create the marker; False when it already existed (another Stop got there first)."""
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    try:
        with path.open('x', encoding='utf-8'):
            pass
    except FileExistsError:
        return False
    return True


def _cleanup() -> None:
    cutoff = time.time() - STALE_SECONDS
    try:
        for path in STATE_DIR.iterdir():
            try:
                if path.stat().st_mtime < cutoff:
                    path.unlink()
            except OSError:
                continue
    except OSError:
        pass


def _session_id(harness: str, payload: dict) -> str:
    value = payload.get('conversationId' if harness == 'agy' else 'session_id')
    return value if isinstance(value, str) else ''


def on_prompt(payload: dict) -> None:
    from prompt_recall import prompt_text, human_turn  # noqa: PLC0415 - only this event needs it
    session_id = _session_id('claude', payload)
    prompt = prompt_text(payload)
    if not session_id or not prompt.strip():
        return
    key = digest(session_id)
    if any(marker in prompt for marker in OPT_OUT):
        record(key, 'optout')
    elif human_turn(payload, prompt):
        record(key, 'prompt')
    else:
        return
    # Overwritten by each human prompt: the language check judges the reply to the latest one.
    import language_gate
    (STATE_DIR / f'{key}.lang').write_text(language_gate.prompt_language(prompt), encoding='utf-8',
                                            newline='\n')


def language_reminder(key: str, payload: dict, cfg: dict) -> str:
    import language_gate
    try:
        verdict = (STATE_DIR / f'{key}.lang').read_text(encoding='utf-8').strip()
    except FileNotFoundError:
        return ''
    if not language_gate.drifted(verdict, payload.get('last_assistant_message'), cfg.get('language')):
        return ''
    return language_gate.REASON.format(user=cfg.get('user_name') or 'the user')


def on_edit(payload: dict) -> None:
    session_id = _session_id('claude', payload)
    if session_id:
        record(digest(session_id), 'edit')


def record_reminders(harness: str, key: str, vault: Path) -> tuple[str, str]:
    """(receipt reminder, learning reminder); at most one of them is not ''."""
    counts, first = history(key)
    if counts['optout']:
        return '', ''
    session = key[:24]
    receipt = find_receipt(vault, session, first)
    if receipt is not None:
        return '', learning_reminder(key, vault, receipt, first)
    done = STATE_DIR / f'{key}.done'
    if done.exists():
        return '', ''
    if harness == 'agy':
        kind = 'turns' if counts['turn'] >= TURNS else ''
    else:
        kind = 'edited' if counts['edit'] >= EDITS else 'chat' if counts['prompt'] >= TURNS else ''
    if not kind:
        return '', ''
    return reminder(kind, harness, vault, session), ''


# After a Stop block the user sees the old answer, the hook line, then the next message; comparing
# the two cost time and confused (measured in the original brain, 2026-11-03). So the extra turn ends
# with the whole answer again.
REWRITE_TAIL = ("Then, as your last message, write your whole answer to the user again from the top: fix "
                "what this changed and repeat the rest, even if nothing changed. They read only the "
                "message below this hook, not the one above it.")


TASK_FIELDS = (
    'background_tasks', 'background_task_count', 'active_background_tasks', 'active_background_task_count',
    'running_background_tasks', 'pending_background_tasks', 'background_tasks_running',
    'background_tasks_active', 'has_active_background_tasks', 'has_running_background_tasks',
    'has_background_tasks',
)
AGENT_FIELDS = (
    'background_agent_count', 'active_background_agents', 'has_background_agents',
    'active_subagent_count', 'active_subagents',
)
WORK_FIELDS = ('has_background_work', 'background_work_active')
TRANSCRIPT_BYTES = 8 * 1024 * 1024
TRANSCRIPT_LINES = 32768
TASK_LIMIT = 128
TASK_TTL = 24 * 3600
NOTIFICATION = re.compile(r'\s*<task-notification>\s*<task-id>([^<\s]+)</task-id>')
TERMINAL = {'completed', 'failed', 'killed', 'stopped', 'cancelled', 'canceled', 'timed_out'}


def _notification_ids(item: dict):
    """Only harness notifications can retire a task. A user can quote the exact same XML."""
    origin = item.get('origin')
    kind = origin.get('kind') if isinstance(origin, dict) else origin
    if kind == 'human':
        return
    if item.get('type') == 'queue-operation' and item.get('operation') == 'enqueue':
        content = item.get('content')
    elif item.get('isMeta') is True or item.get('type') == 'system' or kind == 'task-notification':
        message = item.get('message')
        content = message.get('content') if isinstance(message, dict) else item.get('content')
    else:
        return
    for block in content if isinstance(content, list) else [content]:
        if isinstance(block, dict) and block.get('type') == 'text':
            block = block.get('text')
        if not isinstance(block, str) or not block.rstrip().endswith('</task-notification>'):
            continue
        match = NOTIFICATION.match(block)
        status = re.search(r'<status>([^<]*)</status>', block)
        if match and (not status or status[1].strip() in TERMINAL):
            yield match[1]


def _session_tail(filename: object, session_id: str):
    if not isinstance(filename, str) or filename.replace('\\', '/').startswith('//'):
        return
    path = Path(filename)
    try:
        if not path.is_absolute() or path.suffix != '.jsonl' or path.is_symlink() or not path.is_file():
            return
        with path.open('rb') as handle:
            start = max(0, handle.seek(0, os.SEEK_END) - TRANSCRIPT_BYTES)
            handle.seek(start)
            tail = handle.read(TRANSCRIPT_BYTES)
    except (OSError, ValueError):
        return
    if start:
        tail = tail.partition(b'\n')[2]  # discard an incomplete first record
    for line in tail.rstrip(b'\n').rsplit(b'\n', TRANSCRIPT_LINES)[-TRANSCRIPT_LINES:]:
        # Most rows are conversation or tool output. Only structured evidence below counts.
        if b'"toolUseResult"' not in line and b'task-notification' not in line:
            continue
        try:
            item = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if (not isinstance(item, dict) or item.get('isSidechain')
                or item.get('sessionId', path.stem) != session_id):
            continue
        yield item


def _read_tasks(path: Path, now: int) -> dict[str, int]:
    try:
        if not path.is_file() or path.is_symlink():
            return {}
        with path.open('rb') as handle:
            saved = json.loads(handle.read(16384))
        if isinstance(saved, dict) and len(saved) <= TASK_LIMIT:
            return {key: expiry for key, expiry in saved.items()
                    if re.fullmatch('(?:agent:)?[0-9a-f]{64}', key) and type(expiry) is int
                    and 0 <= expiry <= now + TASK_TTL}
    except (OSError, ValueError, RecursionError):
        pass
    return {}


def _write_tasks(path: Path, tasks: dict[str, int]) -> None:
    if not tasks:
        path.unlink(missing_ok=True)
        return
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    handle = tempfile.NamedTemporaryFile(dir=STATE_DIR, delete=False)
    try:
        with handle:
            handle.write(json.dumps(tasks).encode('ascii'))
        os.replace(handle.name, path)
    finally:
        Path(handle.name).unlink(missing_ok=True)


def _claude_busy(filename: object, session_id: str, tasks_idle: bool, agents_idle: bool) -> bool:
    """Remember known launches beyond the tail. Re-reading a launch never extends its life."""
    def idle(key: str) -> bool:
        return agents_idle if key.startswith('agent:') else tasks_idle

    def finish(task_id: str) -> None:
        # A notification carries a task ID without a kind. Older caches used bare hashes for both.
        hashed = digest(task_id)
        tasks.pop(hashed, None)
        tasks.pop('agent:' + hashed, None)

    path = STATE_DIR / f'{digest(session_id)}.busy'
    now = int(time.time())
    saved = _read_tasks(path, now)
    tasks = {key: 0 if idle(key) else expiry for key, expiry in saved.items()
             if expiry > now or not filename}
    for item in _session_tail(filename, session_id):
        result = item.get('toolUseResult')
        if isinstance(result, dict):
            launch = result.get('backgroundTaskId')
            agent = not launch and result.get('status') == 'async_launched'
            if agent:
                launch = result.get('agentId')
            if isinstance(launch, str) and launch.strip():
                hashed = digest(launch)
                key = 'agent:' + hashed if agent else hashed
                if agent:
                    tasks.pop(hashed, None)
                started = now
                try:
                    started = min(now, int(datetime.fromisoformat(item['timestamp']).timestamp()))
                except (KeyError, TypeError, ValueError, OverflowError, OSError):
                    pass
                # Zero prevents a still-visible, explicitly retired launch from being replayed.
                tasks[key] = 0 if idle(key) else saved.get(key, saved.get(hashed, started + TASK_TTL))
            # TaskOutput carries a structured task even if the notification is missing.
            task = result.get('task', result)
            if (isinstance(task, dict) and isinstance(task.get('status'), str)
                    and task['status'] in TERMINAL):
                finished = (task.get('task_id') or task.get('taskId') or task.get('id')
                            or task.get('agentId') or launch)
                if isinstance(finished, str):
                    finish(finished)
        for finished in _notification_ids(item):
            finish(finished)
    if len(tasks) > TASK_LIMIT:
        tasks = dict(sorted(tasks.items(), key=lambda pair: pair[1])[-TASK_LIMIT:])
    if tasks != saved:
        _write_tasks(path, tasks)
    return any(expiry > now for expiry in tasks.values())


def _work_signal(payload: dict, fields: tuple[str, ...]) -> bool | None:
    explicit = None
    for field in fields:
        first, *rest = field.split('_')
        for key in (field, first + ''.join(word.title() for word in rest)):
            value = payload.get(key)
            if isinstance(value, int) and value >= 0:  # includes booleans, excludes strings and containers
                explicit = bool(explicit or value)
    return explicit


def _busy(harness: str, payload: dict, session_id: str) -> bool:
    tasks = _work_signal(payload, TASK_FIELDS)
    agents = _work_signal(payload, AGENT_FIELDS)
    work = _work_signal(payload, WORK_FIELDS)
    explicit = bool(tasks or agents or work)
    if harness == 'claude':
        # A zero count can only retire the kind of work it describes. Positive signals win.
        idle = work is False and not explicit
        pending = _claude_busy(payload.get('transcript_path'), session_id,
                               tasks_idle=idle or tasks is False, agents_idle=idle or agents is False)
        return explicit or pending
    return explicit


def on_stop(harness: str, payload: dict, *, emit: bool = False) -> dict | None:
    """The Stop answer for Claude and Codex; agy's reminders are queued (see agy_reminder)."""
    if payload.get('stop_hook_active') is True:
        return None
    if harness == 'agy' and payload.get('fullyIdle') is not True:
        return None
    session_id = _session_id(harness, payload)
    if not session_id or _busy(harness, payload, session_id):
        return None
    import config
    key = digest(session_id)
    _cleanup()
    if harness == 'agy':
        record(key, 'turn')
    cfg = config.load()
    language = '' if harness == 'agy' else language_reminder(key, payload, cfg)
    receipt_text, learning_text = record_reminders(harness, key, config.vault_path(cfg))
    text = receipt_text or learning_text
    marker = STATE_DIR / (key + ('.done' if receipt_text else '.learned'))
    # Claim only after every check succeeded. Release only our own claim if delivery fails.
    if text and not _claim(marker):
        text = ''
    try:
        if harness == 'agy':
            if text:
                suffix = 'pending' if receipt_text else 'learning'
                (STATE_DIR / f'{key}.{suffix}').write_text(text, encoding='utf-8', newline='\n')
            return None
        if not language and not text:
            return None
        reason = '\n\n'.join(filter(None, (language, text, REWRITE_TAIL)))
        answer = {'decision': 'block', 'reason': reason}
        if emit:
            print(json.dumps(answer, ensure_ascii=False), flush=True)
        return answer
    except (Exception, SystemExit):
        if text:
            marker.unlink(missing_ok=True)
        raise


def _take(path: Path) -> str:
    try:
        text = path.read_text(encoding='utf-8')
        path.unlink()
    except OSError:
        return ''
    return text


def agy_reminder(conversation_id: object) -> str:
    """The queued agy reminders for this conversation, once; '' when there is none."""
    import config
    if not isinstance(conversation_id, str) or not conversation_id:
        return ''
    key = digest(conversation_id)
    text = _take(STATE_DIR / f'{key}.pending')
    try:
        if text and has_receipt(config.vault_path(config.load()), key[:24], history(key)[1]):
            text = ''
    except (config.ConfigError, OSError):
        pass
    return '\n\n'.join(part for part in (text, _take(STATE_DIR / f'{key}.learning')) if part)


def respond(harness: str, event: str, raw: str, *, emit: bool = False) -> dict | None:
    try:
        payload = json.loads(raw) if raw.strip() else {}
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    if event == 'Stop':
        return on_stop(harness, payload, emit=emit)
    if harness != 'agy':
        (on_prompt if event == 'UserPromptSubmit' else on_edit)(payload)
    return None


class _Parser(argparse.ArgumentParser):
    def error(self, message: str):  # exit 2 would make the harness block the prompt or the stop
        self.print_usage(sys.stderr)
        print(f'{self.prog}: error: {message}', file=sys.stderr)
        raise SystemExit(1)


def main(argv: list[str] | None = None) -> int:
    parser = _Parser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--harness', choices=HARNESSES, required=True)
    parser.add_argument('--event', choices=EVENTS, required=True)
    args = parser.parse_args(argv)
    if os.environ.get(INVOKED_ENV):
        return 0
    failed = False
    try:
        import config
        config.force_utf8()
        raw = '' if sys.stdin is None or sys.stdin.isatty() else sys.stdin.buffer.read().decode('utf-8', 'replace')
        respond(args.harness, args.event, raw, emit=True)
    except (Exception, SystemExit):  # bookkeeping must never stop the session
        failed = True
    try:
        import hook_health
        hook_health.record(args.event, failed)
    except (Exception, SystemExit):
        pass
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
