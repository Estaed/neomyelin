#!/usr/bin/env python3
"""Nightly reaction audit: was the user's praise or objection written down where it lasts?

A method the user liked belongs in a skill or a note, an objection in the rules, a skill or a
task; left to the agent in the session, that step was the one it missed (measured on the
original brain: about 24 clear reactions in nine days, 7 recorded). After the habit scan, this
step gives a model the user's own messages since the last scan together with the same window's
commits (the vault and every repository under `projects_root`) and receipts. The model names
each reaction that carries a durable lesson, quoting it word for word, and says whether the
lesson landed somewhere. The script checks every quote against the messages and keeps the
unhandled ones in `.brain/.state/reactions.json`; the session start shows them as
`[reaction debt]` until a session handles one and runs `reactions.py close <id> "<where>"`.

    reactions.py                  the nightly run
    reactions.py --dry-run        print the prompt, no model call
    reactions.py --no-write       call the model, print what it found, record nothing
    reactions.py --since DAY      with --dry-run or --no-write: start from DAY (a trial)
    reactions.py --retry [N]      retry one batch from window N (default 1, the oldest)
    reactions.py list             the open debt and numbered incomplete windows
    reactions.py close <id> "<where it went>"
"""
from __future__ import annotations

import argparse
from collections import Counter, deque
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import NamedTuple

import config
import evidence
import habits
import stage

STATE = '.brain/.state/reactions.json'
SETTLE = dt.timedelta(hours=2)        # a newer message waits: its session may still handle it
FIRST_RUN = dt.timedelta(days=1)      # how far back the first run looks
# Character budgets (about 60k tokens in all). When the messages overflow, the newest wait for the
# next night: `last` advances only to the last message in the prompt, so none is skipped.
MAX_MESSAGES = 80_000
MAX_COMMITS = 70_000
MAX_RECEIPTS = 70_000
MAX_RECEIPT_BODY = 900
MAX_ATTEMPTS = 3  # after repeated model failures leave the window for explicit retry
MAX_REACTIONS = 30  # each of unhandled and handled per run; what the model leaves out past the cap is
                    # never scanned again (`last` moves on), so the cap sits well above a busy run
OPT_OUT = ('[no-record]',)            # receipt_gate.OPT_OUT
SKIPPED_PREFIXES = ('[Request interrupted',)
HABIT_EVENT = '-neomyelin-habit'      # the nightly habit receipts are not a session's work
HANDLED = re.compile(r'^\s*(?:[-*]\s+)?CORRECTION HANDLED:', re.I)


class StateError(Exception):
    """The state file exists but cannot be trusted; writing over it would lose open debt."""


def _now() -> dt.datetime:
    return dt.datetime.now().astimezone()


def _instant(stamp: str) -> dt.datetime:
    return dt.datetime.fromisoformat(stamp.replace('Z', '+00:00')).astimezone()


def _state_path(cfg: dict) -> Path:
    return config.vault_path(cfg) / STATE


def _validate_window(window: dict) -> None:
    if (_instant(window['start']) >= _instant(window['end'])
            or not isinstance(window['messages'], int) or window['messages'] < 1
            or not isinstance(window.get('digest', ''), str)
            or not isinstance(window.get('attempts', 0), int)):
        raise ValueError
    if 'evidence_start' in window:
        _instant(window['evidence_start'])
    for field in ('seen', 'sources'):
        values = window.get(field, [])
        if not isinstance(values, list) or not all(isinstance(key, str) for key in values):
            raise ValueError


def _failed_window(path: Path) -> dict | None:
    """A model failure pins the input window separately, leaving debt state untouched."""
    try:
        window = json.loads(path.read_text(encoding='utf-8'))
        _validate_window(window)
        return window
    except FileNotFoundError:
        return None
    except (OSError, AttributeError, KeyError, TypeError, ValueError) as exc:
        raise StateError(f'{path.name}: unreadable failed window') from exc


def read_state(cfg: dict) -> dict:
    """An empty state when there is no file; StateError when it is unreadable or malformed."""
    path = _state_path(cfg)
    try:
        text = path.read_text(encoding='utf-8-sig')
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeError) as exc:
        raise StateError(f'{path.name} unreadable: {exc}') from exc
    try:
        payload = json.loads(text)
    except ValueError as exc:
        raise StateError(f'{path.name} is not JSON: {exc}') from exc
    open_items = payload.get('open', []) if isinstance(payload, dict) else None
    if (not isinstance(open_items, list) or not isinstance(payload.get('closed', {}), dict)
            or not all(isinstance(item, dict) and isinstance(item.get('id'), str)
                       and isinstance(item.get('quote'), str) for item in open_items)):
        raise StateError(f'{path.name} is not in the expected shape')
    try:
        for key in ('last', 'retry_from'):
            if key in payload:
                _instant(payload[key])
        pending = payload.get('incomplete', [])
        if not isinstance(pending, list):
            raise ValueError
        for window in pending:
            _validate_window(window)
        if 'batch' in payload:
            _validate_window(payload['batch'])
        seen = payload.get('seen', [])
        if not isinstance(seen, list) or not all(isinstance(key, str) for key in seen):
            raise ValueError
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise StateError(f'{path.name}: unreadable scan window') from exc
    return payload


def write_state(cfg: dict, payload: dict) -> None:
    stage.atomic_write(_state_path(cfg), json.dumps(payload, ensure_ascii=False, indent=2) + '\n')


def messages(start: dt.datetime, end: dt.datetime, cfg: dict,
             home: Path | None = None) -> list[tuple[str, str, str]]:
    """The user's typed messages in (start, end], oldest first."""
    days = {start.date() + dt.timedelta(days=n) for n in range((end.date() - start.date()).days + 1)}
    found = habits.messages(days, cfg, home)
    return sorted((item for item in found if start < _instant(item[0]) <= end
                   and not any(marker in item[2] for marker in OPT_OUT)
                   and not item[2].startswith(SKIPPED_PREFIXES)),
                  key=lambda item: _instant(item[0]))


class _Block(NamedTuple):
    heading: str
    primary: list[str]
    full: str


def _ends(size: int):
    """Alternate the two ends for selection only. Render in the original order."""
    for i in range(size):
        yield size - 1 - i // 2 if i % 2 else i // 2


def _pack(blocks: list[_Block], budget: int, label: str, omitted: list[str] | None) -> str:
    """Reserve every attributed primary line before spending spare space on context."""
    parts = [block.heading + '\n'.join(block.primary) if block.primary else '' for block in blocks]
    # Charge each block two newlines, crediting the first separator up front.
    remaining = budget + 2 - sum(len(part) + 2 for part in parts if part)
    if remaining >= 0:
        for i in reversed(range(len(blocks))):
            block = blocks[i]
            full = block.heading + block.full
            extra = len(full) - len(parts[i]) + (0 if parts[i] else 2)
            if extra <= remaining:
                parts[i] = full
                remaining -= extra
        return '\n\n'.join(filter(None, parts))

    # Even the primary evidence overflows. Give each source a turn, skipping
    # oversized lines without cutting them or hiding the sources that follow.
    def notice(n: int) -> str:
        return f"{n} {label}{'' if n == 1 else 's'} omitted"

    count = sum(len(block.primary) for block in blocks)
    chosen: list[list[int]] = [[] for _ in blocks]
    turns = deque((i, _ends(len(blocks[i].primary))) for i in _ends(len(blocks)))
    used = 0
    while turns:
        i, indices = turns.popleft()
        j = next(indices, None)
        if j is None:
            continue
        turns.append((i, indices))
        extra = len(blocks[i].primary[j]) + (1 if chosen[i] else len(blocks[i].heading) + 2)
        if used + extra + len(notice(count - 1)) + 2 <= budget:
            chosen[i].append(j)
            used += extra
            count -= 1
    summary = notice(count)
    if omitted is not None:
        omitted.append(summary)
    parts = [block.heading + '\n'.join(block.primary[j] for j in sorted(indices))
             for block, indices in zip(blocks, chosen) if indices]
    if len(summary) + 2 > budget:
        return f'{count} omitted'[:budget]
    parts.append(f'[{summary}]')
    return '\n\n'.join(parts)


class _GitLog(str):
    """Keep the subject boundaries: a subject can itself contain ' — '."""
    subjects: list[str]


def _git_log(repo: Path, start: dt.datetime) -> str:
    try:
        result = subprocess.run(
            ['git', '-c', 'core.quotepath=false', 'log', f'--since={start.isoformat()}', '--name-only',
             '--format=@@ %h %ad %s', '--date=format:%m-%d %H:%M'],
            cwd=repo, capture_output=True, text=True, encoding='utf-8', errors='replace',
            env={**os.environ, 'LC_ALL': 'C'}, timeout=30, check=False)
    except FileNotFoundError:
        if repo.is_dir() and not (repo / '.git').exists():
            return ''
        raise
    if result.returncode:
        # An unversioned vault and a repository before its first commit are normal.
        # Other failures (including timeouts) must not look like empty history.
        error = result.stderr if isinstance(result.stderr, str) else ''
        unversioned = (not error or 'not a git repository' in error) and not (repo / '.git').exists()
        if result.returncode == 128 and (unversioned or 'does not have any commits yet' in error):
            return ''
        raise OSError(f'git log failed for {repo.name}')
    # One line per commit: its subject and at most six files; receipts and daily views are no signal.
    lines: list[str] = []
    subjects: list[str] = []
    files: list[str] = []

    def finish() -> None:
        if lines and files:
            more = f' (+{len(files) - 6})' if len(files) > 6 else ''
            lines[-1] += ' — ' + ', '.join(files[:6]) + more
        files.clear()

    for line in result.stdout.splitlines():
        line = line.strip()
        if line.startswith('@@ '):
            finish()
            lines.append(line[3:])
            subjects.append(line[3:])
        elif line and not line.startswith(('receipts/', 'daily/')):
            files.append(line)
    finish()
    log = _GitLog('\n'.join(lines))
    log.subjects = subjects
    return log


def _entries(folder: Path) -> list[Path]:
    """An absent optional folder is empty. Propagate errors listing an existing one."""
    try:
        return list(folder.iterdir())
    except FileNotFoundError:
        return []


def _source_key(path: Path, *parts: str | int) -> str:
    # Retain path keys for windows saved before individual evidence was tracked.
    data = str(path) if not parts else json.dumps([str(path), *parts])
    return hashlib.sha256(data.encode()).hexdigest()


def commits(start: dt.datetime, cfg: dict, *, omitted: list[str] | None = None,
            sources: set[str] | None = None) -> str:
    vault = config.vault_path(cfg)
    repos = [vault]
    projects = config.projects_root(cfg)
    if projects is not None:
        repos += sorted(path for path in _entries(projects)
                        if (path / '.git').exists() and path.resolve() != vault)
    blocks = []
    failure = None
    for repo in repos:
        try:
            log = _git_log(repo, start)
        except (OSError, subprocess.SubprocessError) as exc:
            # Remember what we can read in the other repositories before deferring.
            failure = exc
            continue
        if log:
            subjects = (log.subjects if isinstance(log, _GitLog)
                        else [line.partition(' — ')[0] for line in log.splitlines()])
            if sources is not None:
                sources.add(_source_key(repo))
                sources.update(_source_key(repo, subject) for subject in subjects)
            blocks.append(_Block(f'### {repo.name}\n', subjects, log))
    if failure:
        raise failure
    if not blocks:
        return '(no commits)'[:MAX_COMMITS]
    return _pack(blocks, MAX_COMMITS, 'commit', omitted)


def receipts(start: dt.datetime, cfg: dict, *, omitted: list[str] | None = None,
             sources: set[str] | None = None) -> str:
    blocks = []
    unreadable = 0
    for path in _entries(config.vault_path(cfg) / 'receipts'):
        if path.suffix.lower() != '.md':
            continue
        parsed = evidence.read_receipt(path)
        if parsed is None:
            unreadable += 1
            continue
        metadata, lines = parsed
        try:
            created = _instant(str(metadata.get('created_at')))
        except ValueError:
            unreadable += 1
            continue
        if created <= start or str(metadata.get('event_id', '')).endswith(HABIT_EVENT):
            continue
        body = lines[lines.index('---', 1) + 1:]
        if not any(line.strip() for line in body):
            continue
        # Keep a short opening excerpt and every marked line in its original position.
        marked: list[str] = []
        kept: list[str] = []
        size = 0
        clipped = False
        for line in body:
            primary = evidence.MARKER.match(line) or HANDLED.match(line)
            if primary:
                marked.append(line)
            if primary or size + len(line) <= MAX_RECEIPT_BODY:
                kept.append(line)
            elif not clipped:
                kept.append((line[:MAX_RECEIPT_BODY - 1] if not kept else '') + '…')
                clipped = True
            size += len(line) + 1
        source = ' '.join(str(metadata.get('event_id') or path.name).split())
        block = _Block(f'### {source}\n', marked, '\n'.join(kept))
        if marked and sources is not None:
            # Track every primary line before packing, including omitted ones.
            # A line too large even on its own can be shortened in the same
            # receipt. Require its marker kind and count to survive that edit.
            sources.add(_source_key(path))
            counts: Counter[str] = Counter()
            for line in marked:
                kind = line.partition(':')[0].strip().lstrip('-*').strip().upper()
                counts[kind] += 1
                sources.add(_source_key(path, source, kind, counts[kind]))
                if len(block.heading) + len(line) <= MAX_RECEIPTS:
                    counts[line] += 1
                    sources.add(_source_key(path, source, line, counts[line]))
        blocks.append((created, path.name, block))
    if unreadable:
        raise OSError(f'{unreadable} unreadable or malformed receipt(s)')
    if not blocks:
        return '(no receipts)'[:MAX_RECEIPTS]
    return _pack([block for _, _, block in sorted(blocks)], MAX_RECEIPTS, 'marked line', omitted)


def prompt(lines: list[str], commit_text: str, receipt_text: str, open_items: list[dict],
           cfg: dict) -> str:
    user, assistant = cfg['user_name'], cfg['assistant_name']
    companion = config.companion_dir(cfg)
    rules = f'`{companion.name}/Rules.md`' if companion else '`Rules.md`'
    known = '\n'.join(f'- {item["quote"]}' for item in open_items) or '(none)'
    return f"""Write in {cfg['language']}. Below are {user}'s own messages, the commits made in the same period and the session records (receipts). {user} works with an AI assistant, {assistant}, whose second brain keeps the rules ({rules}), skills, notes (`knowledge/concepts/`) and tasks (`tasks/`).

Your job: find {user}'s REACTIONS to a result or a behaviour of {assistant}, and decide for each whether its lesson was written somewhere it lasts.
- `praise`: {user} liked a result, a method or a style.
- `objection`: {user} disliked or corrected something, or asked why {assistant} did or did not do something.
Take only a reaction that carries a DURABLE lesson: a preference, method or mistake that will hold for the same kind of work next time. Leave out plain approval ("yes, do it", "ok"), questions, new requests, a one-off choice between options that was applied in that work, {user}'s own mistakes, and reactions to anything other than {assistant}.

`handled`: true when the lesson shows in the commits (a skill, the rules, a hook or script, a note or a task file changed for it) or in a receipt (an item that handles it, or a `CORRECTION:`/`REACTION:` line quoting it); put the commit hash or the receipt title in `evidence`. False when it was only applied in the work itself and written nowhere the next session would read. When unsure, false: the next session checks the debt.

Rules:
- Every reaction quotes the messages WORD FOR WORD: at least {evidence.MIN_QUOTE} characters, no double quotes, a piece that appears exactly in one message, in the message's own language.
- `lesson`: one sentence, what was liked or objected to and what to do next time.
- `where`: where the lesson should go (for example `skill:<name>`, `Rules`, `knowledge`, `tasks/<id>`).
- At most {MAX_REACTIONS} unhandled and {MAX_REACTIONS} handled reactions; pick the clearest. An empty list is a valid answer.
- Do not repeat the debts already open below.
Reply with only a JSON array, nothing else:
[{{"kind": "praise|objection", "quote": "<exact piece>", "lesson": "<one sentence>", "where": "<suggestion>", "handled": false, "evidence": "<hash, receipt title or empty>"}}]

## Debts already open
{known}

## {user}'s messages
{chr(10).join(lines)}

## Commits (same period and after)
{commit_text}

## Receipts (same period and after)
{receipt_text}
"""


def verified(proposals: list, texts: list[tuple[str, str]],
             known: frozenset[str] | set[str] = frozenset()) -> list[dict]:
    """Unhandled reactions whose quote appears word for word in a message; the day is the message's.
    Ids in `known` (already open or closed) are skipped before the cap, so repeats never crowd
    out a new one."""
    pool = [(stamp, evidence.normalize(text)) for stamp, text in texts]
    output: list[dict] = []
    for item in proposals:
        if not isinstance(item, dict) or item.get('handled') is not False:
            continue
        kind = item.get('kind')
        quote = evidence.normalize(str(item.get('quote', ''))).strip(' .,;:!?…')
        lesson = ' '.join(str(item.get('lesson', '')).split())
        if kind not in ('praise', 'objection') or not lesson or '"' in quote or len(quote) < evidence.MIN_QUOTE:
            continue
        stamp = next((stamp for stamp, text in pool if quote in text), None)
        item_id = hashlib.sha1(quote.encode('utf-8')).hexdigest()[:8]
        if stamp is None or item_id in known or any(found['id'] == item_id for found in output):
            continue
        output.append({'id': item_id, 'day': _instant(stamp).date().isoformat(), 'kind': kind,
                       'quote': quote, 'lesson': lesson,
                       'where': ' '.join(str(item.get('where', '')).split())})
        if len(output) == MAX_REACTIONS:
            break
    return output


def _prompt_lines(items: list[tuple[str, str, str]]) -> list[tuple[str, str]]:
    """(stamp, line) pairs from the oldest on, up to the message budget."""
    output = []
    total = 0
    for stamp, source, text in items:
        line = f"[{_instant(stamp):%m-%d %H:%M} {source}] {' '.join(text.split())}"
        # A budget of one is the legacy single-message mode.
        if total + len(line) > MAX_MESSAGES and (output or MAX_MESSAGES != 1):
            break
        output.append((stamp, line))
        total += len(line) + 1
    return output


def _message_key(item: tuple[str, str, str]) -> str:
    """Identify an assessed message at a tied timestamp without saving its text."""
    return hashlib.sha256(json.dumps(item).encode()).hexdigest()


def _digest(items: list[tuple[str, str, str]]) -> str:
    """Check the entire set, including text and source, without persisting messages."""
    return hashlib.sha256(''.join(sorted(map(_message_key, items))).encode()).hexdigest()


def _remainder(window: dict, items: list[tuple[str, str, str]], count: int) -> dict:
    """Pin the suffix after assessing or setting aside a prefix, even at a tied timestamp."""
    last = _instant(items[count - 1][0])
    seen = []
    if _instant(items[count][0]) == last:
        seen = [_message_key(item) for item in items[:count] if _instant(item[0]) == last]
        last -= dt.timedelta(microseconds=1)
        if last == _instant(window['start']):
            seen.extend(window.get('seen', []))
    tail = dict(window, start=last.isoformat(), messages=len(items) - count, seen=seen,
                evidence_start=window.get('evidence_start', window['start']), digest=_digest(items[count:]))
    tail.pop('attempts', None)
    return tail


def _advance(state: dict, retry: int, last: dt.datetime, remaining: dict | None) -> None:
    """Move only the cursor that was assessed. A replay must never rewind a later night."""
    if retry:
        pending = state['incomplete']
        if remaining:
            pending[retry - 1] = remaining
            return
        pending.pop(retry - 1)
        if not pending:
            del state['incomplete']
        if 'batch' in state or ('last' in state and _instant(state['last']) >= last):
            return
    state['last'] = last.isoformat()
    state.pop('retry_from', None)
    state.pop('seen', None)
    state.pop('batch', None)
    if remaining:
        state['batch'] = remaining


def run(cfg: dict, *, dry_run: bool = False, no_write: bool = False,
        since: dt.datetime | None = None, home: Path | None = None,
        retry: bool | int = False) -> tuple[bool, str]:
    if retry and since is not None:
        return False, '--since and --retry choose different windows'
    failure = _state_path(cfg).with_name('reactions.retry.json')
    try:
        state = read_state(cfg)
        failed = _failed_window(failure) if not retry and since is None else None
    except StateError as exc:
        return False, f'{exc}; left untouched to keep the open debt, fix the file'
    end = _now() - SETTLE
    pending = state.get('incomplete', [])
    cursor = state.get('last') or state.get('retry_from')
    start = _instant(cursor) if cursor else end - FIRST_RUN
    seen = state.get('seen', [])
    # Leave unassessed windows available for explicit retry, without letting one
    # oversized record block every subsequent night or repeating model work.
    window = failed or state.get('batch')
    if retry is not False:
        if not pending and retry == 1:
            return True, 'no incomplete windows'
        if not 1 <= retry <= len(pending):
            return False, 'choose a positive window number from reactions.py list'
        window = pending[retry - 1]
    if since is not None:     # a trial only: a wider window with --dry-run or --no-write
        start, seen, window = since, [], None
    elif window:
        start, end = _instant(window['start']), _instant(window['end'])
        seen = window.get('seen', [])
    elif pending:
        # Splitting an older retry can append an earlier interval to the list.
        through = max(_instant(entry['end']) for entry in pending)
        if not cursor or through > start:
            start, seen = through, []
    waiting = f'; {len(pending)} incomplete window(s), use --retry' if pending else ''
    if start >= end:
        return True, 'no settled window yet' + waiting

    previous_sources = window.get('sources', []) if window else []

    def save() -> None:
        write_state(cfg, state)
        if failed:
            failure.unlink(missing_ok=True)

    def defer(window: dict, reason: str) -> tuple[bool, str]:
        info = f"incomplete coverage: {reason}; {window['messages']} message(s) unassessed, no new debt"
        if dry_run or no_write:
            return True, info + ' (not recorded)'
        if not retry:
            state.pop('batch', None)
            state.setdefault('incomplete', []).append(dict(window, reason=reason))
            save()
        elif window.get('sources', []) != previous_sources:
            # Evidence may have become readable for the first time on retry.
            save()
        number = int(retry) if retry else len(state['incomplete'])
        return False, info + f'; see reactions.py list and use --retry {number} when ready'

    if failed and failed.get('attempts', 0) >= MAX_ATTEMPTS:
        return defer(failed, 'model retry limit reached')
    items = messages(start, end, cfg, home)
    if seen:
        assessed = set(seen)
        items = [item for item in items if _message_key(item) not in assessed]
    if window and window.get('digest') != _digest(items):
        return defer(window, 'missing or changed messages, check the transcripts')
    if not items:
        if not (dry_run or no_write):
            _advance(state, retry, end, None)
            save()
        return True, 'no new user messages' + waiting
    if not window:
        window = {'start': start.isoformat(), 'end': end.isoformat(), 'seen': seen,
                  'messages': len(items), 'digest': _digest(items)}
    omitted: list[str] = []
    sources: set[str] = set()
    evidence_start = _instant(window.get('evidence_start', window['start']))
    # A failed read in one section must not erase the other section's fingerprints.
    try:
        commit_text = commits(evidence_start, cfg, omitted=omitted, sources=sources)
    except (OSError, subprocess.SubprocessError) as exc:
        commit_text = None
        omitted.append(f'commit history unavailable ({type(exc).__name__})')
    try:
        receipt_text = receipts(evidence_start, cfg, omitted=omitted, sources=sources)
    except OSError as exc:
        receipt_text = None
        omitted.append(f'receipts unavailable ({type(exc).__name__})')
    # A retry can reveal new evidence while earlier evidence is still missing.
    window['sources'] = sorted(sources.union(previous_sources))
    if commit_text is None or receipt_text is None:
        return defer(window, ', '.join(omitted))
    if not sources.issuperset(previous_sources):
        return defer(window, 'previously observed evidence unavailable')
    chosen = _prompt_lines(items)
    if omitted and (not dry_run or not chosen):
        return defer(window, ', '.join(omitted))
    resume = f'--retry {int(retry)}' if retry else 'the next run'
    if not chosen:
        # Separate only the leading messages that cannot fit individually. The
        # rest retain their own digest and the same retry number or nightly batch.
        count = next((i for i, item in enumerate(items) if _prompt_lines([item])), len(items))
        reason = 'message exceeds the message budget'
        if count == len(items) or dry_run or no_write:
            return defer(window, reason)
        boundary = _instant(items[count - 1][0])
        tied = [_message_key(item) for item in items[count:] if _instant(item[0]) == boundary]
        blocked = dict(window, end=boundary.isoformat(), messages=count, seen=seen + tied,
                       digest=_digest(items[:count]), reason=reason)
        remaining = _remainder(window, items, count)
        if retry:
            pending[retry - 1] = remaining
        else:
            state['batch'] = remaining
        state.setdefault('incomplete', []).append(blocked)
        save()
        return False, (f'incomplete coverage: {count} oversized message(s) set aside, no new debt; '
                       f'{len(items) - count} message(s) wait for {resume}; see reactions.py list')
    left = len(items) - len(chosen)
    covered = items[:len(chosen)]
    open_items = state.get('open', [])
    instruction = prompt([line for _, line in chosen], commit_text, receipt_text, open_items, cfg)
    rest = f', {left} message(s) wait for {resume}' if left else ''
    if dry_run:
        print(instruction)
        if omitted:
            return defer(window, ', '.join(omitted))
        return True, f'dry run: {len(covered)} message(s){rest}, prompt {len(instruction)} characters'
    try:
        proposals = stage.ask_json(instruction, cfg, job='reactions')
    except (RuntimeError, ValueError, OSError, subprocess.TimeoutExpired) as exc:
        if not (retry or no_write):
            window['attempts'] = window.get('attempts', 0) + 1
            stage.atomic_write(failure, json.dumps(window) + '\n')
        elif retry and not no_write and window['sources'] != previous_sources:
            save()
        action = f'use {resume} again' if retry else 'the messages are scanned again next run'
        if not retry and window.get('attempts', 0) >= MAX_ATTEMPTS:
            action = 'the next run will set this window aside for explicit retry'
        return False, f'model call failed: {exc}; {action}'
    known = {item.get('id') for item in open_items} | set(state.get('closed', {}))
    new = verified(proposals, [(stamp, text) for stamp, _, text in covered], known)
    handled = [item for item in proposals if isinstance(item, dict) and item.get('handled') is True]
    summary = (f'{len(covered)} message(s){rest}; {len(proposals)} reaction(s), {len(handled)} handled, '
               f'{len(new)} new debt')
    if no_write:
        for item in handled:
            print(f'  handled [{item.get("kind")}] "{item.get("quote")}" <- {item.get("evidence")}')
        for item in new:
            print(f'- [{item["kind"]}] {item["id"]} {item["day"]} "{item["quote"]}" -> {item["where"]}: {item["lesson"]}')
        return True, summary + ' (not recorded)'
    state['open'] = open_items + new
    remaining = _remainder(window, items, len(chosen)) if left else None
    new_last = _instant(remaining['start']) if remaining else end
    _advance(state, retry, new_last, remaining)
    save()
    waiting = f'; {len(pending)} incomplete window(s), use --retry' if pending else ''
    return True, f"{summary}; open {len(state['open'])}" + waiting


def list_open(cfg: dict) -> int:
    try:
        state = read_state(cfg)
    except StateError as exc:
        print(exc, file=sys.stderr)
        return 1
    for number, window in enumerate(state.get('incomplete', []), 1):
        print(f"{number}. incomplete {window['start']} to {window['end']}: {window['messages']} message(s), "
              f"{window.get('reason', '')}; use reactions.py --retry {number}")
    open_items = state.get('open', [])
    if not open_items:
        print('no open reaction debt')
    for item in open_items:
        print(f"{item.get('id')}  {item.get('day')}  [{item.get('kind')}] \"{item.get('quote')}\"\n"
              f"          lesson: {item.get('lesson')}\n          suggested place: {item.get('where')}")
    return 0


def close(item_id: str, where: str, cfg: dict) -> int:
    try:
        state = read_state(cfg)
    except StateError as exc:
        print(exc, file=sys.stderr)
        return 1
    open_items = state.get('open', [])
    left = [item for item in open_items if item.get('id') != item_id]
    if len(left) == len(open_items):
        print(f'not in the open debt: {item_id}', file=sys.stderr)
        return 1
    state['open'] = left
    state.setdefault('closed', {})[item_id] = f'{dt.date.today().isoformat()} -> {where}'
    write_state(cfg, state)
    print(f'closed: {item_id} -> {where}; open {len(left)}')
    return 0


def main(argv: list[str] | None = None) -> int:
    config.force_utf8()
    argv = sys.argv[1:] if argv is None else argv
    try:
        cfg = config.load()
    except config.ConfigError as exc:
        print(f'reaction audit failed: {exc}', file=sys.stderr)
        return 1
    if argv[:1] == ['list']:
        return list_open(cfg)
    if argv[:1] == ['close']:
        if len(argv) != 3 or not argv[2].strip():
            print('usage: reactions.py close <id> "<where it went>"', file=sys.stderr)
            return 2
        return close(argv[1], argv[2].strip(), cfg)
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--dry-run', action='store_true', help='print the prompt, no model call')
    parser.add_argument('--no-write', action='store_true', help='call the model, record nothing')
    parser.add_argument('--retry', nargs='?', type=int, const=1, default=False, metavar='N',
                        help='retry incomplete window N from list (default 1)')
    parser.add_argument('--since', type=dt.date.fromisoformat,
                        help='trial start day (only with --dry-run or --no-write)')
    args = parser.parse_args(argv)
    if args.retry is not False and args.retry < 1:
        parser.error('--retry requires a positive window number')
    if args.since and not (args.dry_run or args.no_write):
        parser.error('--since only with --dry-run or --no-write')
    if args.since and args.retry:
        parser.error('--since and --retry choose different windows')
    since = dt.datetime.combine(args.since, dt.time()).astimezone() if args.since else None
    ok, message = run(cfg, dry_run=args.dry_run, no_write=args.no_write, since=since, retry=args.retry)
    print(message, file=sys.stdout if ok else sys.stderr)
    return 0 if ok else 1


if __name__ == '__main__':
    raise SystemExit(main())
