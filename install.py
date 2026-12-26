#!/usr/bin/env python3
"""Install NeoMyelin into a vault folder: an empty one, or one that already holds notes.

    python install.py --vault <dir> --config <your.json> [--home <dir>] [--scope user|project]
                      [--skills|--no-skills] [--instructions|--no-instructions]
                      [--statusline|--no-statusline] [--python <path>] [--adopt-skills]

Updating is running a newer release's install.py with only --vault: it repeats this vault's
recorded choices (Choices below), removes what the new release no longer ships, runs the data
steps the new version needs, and writes .brain/VERSION last.

--config holds who you are: user_name, assistant_name, language and harnesses (copy
templates/config.example.json and put your own names in; the example names are refused). It is
needed once: later runs reuse <vault>/.brain/config.json. A first install without it writes a
neutral identity ("the assistant", "the user", "the user's language", every harness) and says
so on each run, so no made-up name is ever injected into a session as fact.

1. Refuses a <vault>/.brain/ that NeoMyelin did not write (no valid .brain/config.json), and a
   <vault>/brain.py that is not NeoMyelin's engine.
2. Writes <vault>/.brain/config.json; `vault` is always this vault.
3. Copies brain/ into <vault>/.brain/, skills/ into the skills hub <vault>/.brain/skills/, and the
   engine (engine/brain.py: receipts, tasks, the daily view) to <vault>/brain.py, only files whose
   bytes differ. In a skill's SKILL.md, `{script:<name>.py}` becomes the command that runs
   <vault>/.brain/scripts/<name>.py by absolute path with the platform's launcher, so the skill
   runs from any working folder.
4. Lays out the vault (`plan_layout`): config.FOLDERS, each with its note from templates/folders/;
   the companion files (COMPANION_FILES) in the companion folder and .brain/patterns.md, each
   only when absent, never overwritten; our block (the route table) between NeoMyelin's markers
   in the vault's AGENTS.md, the rest of that file untouched. Nothing else in the vault is moved
   or removed; the report names the files it kept.
5. Registers the hooks (render_hooks.HOOKS) of every harness in the config whose command (claude, codex,
   agy) is on PATH; a missing one is skipped with one line saying so, and so is a harness that
   cannot run from this vault (Windows: Codex and agy need a vault path without spaces).
6. Writes the instructions (templates/instructions.md: receipt rule, recall, friction,
   principles 1-4, one AGENTS.md per project) to <vault>/.brain/instructions/<harness>.md and a
   block between NeoMyelin's markers into the user-level instruction file of every harness in the
   config whose command is on PATH (render_instructions.FILES): Claude's block imports the file,
   Codex's and agy's are a copy of it. The rest of each file is kept. --no-instructions skips it,
   and so does --scope project, which writes no user-level file; either takes this vault's block
   back out (Choices below).
7. Links every skill in the hub into the user skill folder of Claude Code and Codex when configured
   (skills_hub: a junction on Windows, a symlink elsewhere, a copy where neither can be made); a
   link elsewhere or a folder of the user's own under the same name is kept. agy reads the hub
   itself: one entry naming <vault>/.brain/skills goes into agy's skills.json (every other key and
   entry kept; another NeoMyelin vault's entry is replaced, as its links are), and NeoMyelin's old
   links in ~/.gemini/antigravity/skills/, a folder agy does not read, are removed. The report
   names the user's own skills; --adopt-skills moves them into the hub and links them back (backup
   in .brain/.backup/, origins in .brain/skills.json, uninstall.py puts them back). --no-skills and
   --scope project link nothing there and take this vault's links and agy entry back (Choices
   below); everything else in those folders and in agy's skills.json stays.
8. Removes what the new release dropped: .brain/install-record.json (RECORD) holds every file
   install wrote with the SHA-256 of the bytes it wrote (all of .brain/ it copies, rendered
   SKILL.md files included, brain.py, the instruction copies and the hook shims; not the config,
   the companion files, folder notes, patterns.md or the AGENTS.md block). A recorded file this
   release no longer ships is removed while its bytes match the record, kept and named when the
   user changed it (and no longer tracked). A dropped skill goes whole, with this vault's links
   and copies of it in the harness skill folders, or, when the user changed or added a file in
   it, stays whole with its links. A path that differs from a shipped one only by letter case
   is the same file on a case-insensitive disk and is never removed. This runs after the hooks
   are registered, so no live hook points at a removed script. A vault with no record removes
   nothing; its record starts now.
9. Runs the per-version data steps (brain/migrations/runner.py) the move from the recorded
   version to this one needs, in version order, each once (recorded in RECORD). A failing step
   stops the run and is retried by the next one.
10. Writes the release's version (the VERSION file release.py puts in the ZIP) to
   <vault>/.brain/VERSION last, after every other write, which the update notice (updates.py)
   compares with the latest release: a run that fails anywhere leaves the old version, so a
   half-done update never claims the new one. A copy without a valid VERSION (a dev checkout)
   records none and removes an older record, so its vault never hears of updates.

Choices: scope, skills, instructions, status line and the Python the hooks run with are recorded
in .brain/config.json under "install"; a run without a flag repeats the recorded choice, a flag
(each can be turned either way) wins and is recorded. The recorded Python is kept while it
exists, so the hook files do not change because an update ran from another interpreter; when it
is gone, this one is used and the report says so. A vault installed before choices were
recorded gets them inferred from its own files (hooks naming its path, links into its hub, an
instruction block naming it, a status line running its script); when they cannot tell, install
writes nothing and names the flag to pass. A choice turned off takes back what this vault put
there, nothing else: switching scope removes this vault's hooks from the other scope's files, so
every hook runs once; skills off (or project scope) removes its skill links and copies and its
entry in agy's skills.json, putting adopted skills back; instructions off (or project scope)
removes its instruction blocks; --no-statusline removes its status line. Each file is backed up
first.

Idempotent: a second run with the same inputs writes nothing. A harness hook or instruction file
is backed up before it is changed. --home replaces the user's home for every harness file (tests
never touch the real one); --scope project writes the vault's own harness files. Everything is
checked before the first write, so a bad input leaves the vault as it was. A failure after the
first write prints what was done, then the reason on stderr, and exits 1.
"""
from __future__ import annotations

import argparse
import codecs
from dataclasses import dataclass, field
import hashlib
import importlib.util
import json
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import shutil
import sys
import time

sys.dont_write_bytecode = True  # importing brain/scripts must not leave caches in the repo
ROOT = Path(__file__).resolve().parent
BRAIN = ROOT / 'brain'
ENGINE = ROOT / 'engine' / 'brain.py'  # installed as <vault>/brain.py
ENGINE_MARK = b'NeoMyelin engine:'     # first docstring line: a brain.py holding it is ours
TEMPLATES = ROOT / 'templates'
SKILLS = ROOT / 'skills'  # installed into <vault>/.brain/skills/, the hub
sys.path.insert(0, str(BRAIN / 'scripts'))

import config  # noqa: E402
import render_hooks  # noqa: E402
import render_instructions  # noqa: E402
import skills_hub  # noqa: E402
import updates  # noqa: E402


def _load_runner():
    """The per-version step runner of THIS copy (brain/migrations/runner.py): an update runs the
    steps the new release ships."""
    path = BRAIN / 'migrations' / 'runner.py'
    spec = importlib.util.spec_from_file_location('neomyelin_migrations_runner', path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses resolve the module by name
    spec.loader.exec_module(module)
    return module


migrations = _load_runner()

# What a first install does when no flag says otherwise; `python` is the interpreter running it.
DEFAULTS = {'scope': 'user', 'skills': True, 'instructions': True, 'statusline': False}
FLAGS = {'scope': '--scope user or --scope project', 'skills': '--skills or --no-skills',
         'instructions': '--instructions or --no-instructions',
         'statusline': '--statusline or --no-statusline'}
# In .brain/: the files install wrote with the SHA-256 of what it wrote, and the steps that ran.
RECORD = 'install-record.json'

# A first install without --config: wording that asserts nothing about who anyone is.
NEUTRAL = {'user_name': 'the user', 'assistant_name': 'the assistant', 'language': "the user's language"}
# The companion files: the session hook prints Rules, Core and Personality; the nightly jobs
# write into Personality, Evolution and Decisions. Placed from templates/ when absent.
COMPANION_FILES = ('Core.md', 'Rules.md', 'Personality.md', 'Evolution.md', 'Decisions.md')
FOLDER_NOTE = 'index.md'
BLOCK_START, BLOCK_END = '<!-- neomyelin:start -->', '<!-- neomyelin:end -->'
EVIDENCE = 'patterns.md'  # in .brain/
# Never removed through the record, whatever it says: the user's data and install's own state.
UNTRACKED = {'.brain/config.json', f'.brain/{updates.VERSION_FILE}', f'.brain/{RECORD}',
             f'.brain/{skills_hub.INDEX}', f'.brain/{EVIDENCE}'}


def _check_engine(vault: Path) -> None:
    """Never replace a brain.py at the vault root that is not NeoMyelin's engine."""
    if not ENGINE.is_file():
        raise ValueError(f'{ENGINE} is missing from this NeoMyelin copy; nothing was written')
    target = vault / 'brain.py'
    if target.is_symlink() or (target.exists() and not target.is_file()):
        raise ValueError(f'{target} is a link or a folder, not NeoMyelin\'s engine; nothing was written. '
                         'Move it, then run install.py again.')
    try:
        if ENGINE_MARK not in target.read_bytes():
            raise ValueError(f'{target} exists and is not NeoMyelin\'s engine; nothing was written. '
                             'Move or rename it, then run install.py again.')
    except FileNotFoundError:
        pass


def _load_json(path: Path) -> object:
    try:
        return json.loads(path.read_text(encoding='utf-8-sig'))
    except (OSError, UnicodeError, ValueError) as exc:
        raise ValueError(f'cannot read {path}: {exc}') from None


def _check_brain_folder(vault: Path) -> None:
    """Never write into a .brain/ someone else made (another brain layer lives there)."""
    brain = vault / '.brain'
    if not brain.exists() and not brain.is_symlink():
        return
    if not brain.is_dir():
        raise ValueError(f'{brain} exists and is not a folder; nothing was written')
    if not any(brain.iterdir()):
        return
    try:
        config.validate(json.loads((brain / 'config.json').read_text(encoding='utf-8-sig')))
        return
    except (OSError, UnicodeError, ValueError):
        pass
    raise ValueError(f'{brain} exists and is not a NeoMyelin install (it has no valid .brain/config.json), '
                     'so install.py will not write into it. Nothing was written. Move or rename that '
                     'folder, then run install.py again.')


@dataclass
class Installed:
    """What the vault says about an earlier install, read before any write."""
    exists: bool                 # .brain/config.json is there: not a first install
    choices: dict | None = None  # the recorded "install" choices, when readable
    note: str = ''               # why recorded choices could not be used


def _config(vault: Path, given: Path | None) -> tuple[dict, Installed]:
    """The config to write (without the install choices) and what the vault recorded before."""
    installed = vault / '.brain' / 'config.json'
    stored = _load_json(installed) if installed.exists() else None
    if given is not None:
        source, data = str(given), _load_json(given)
    elif stored is not None:
        source, data = str(installed), stored
    else:
        source, data = 'the neutral default', {**NEUTRAL, 'harnesses': list(config.HARNESSES)}
    if not isinstance(data, dict):
        raise ValueError(f'{source} must hold a JSON object')
    # The choices are this vault's record; a --config file never sets them (flags do).
    data = {key: value for key, value in data.items() if key != config.INSTALL_KEY}
    cfg = config.validate({**data, 'vault': str(vault)})
    before = Installed(stored is not None)
    recorded = stored.get(config.INSTALL_KEY) if isinstance(stored, dict) else None
    if recorded is not None:
        try:
            before.choices = config.check_install(recorded)
        except config.ConfigError as exc:
            before.note = f'the recorded choices in {installed} are unreadable ({exc})'
    example = _load_json(TEMPLATES / 'config.example.json')
    if isinstance(example, dict) and (cfg['user_name'], cfg['assistant_name']) == (
            example.get('user_name'), example.get('assistant_name')):
        raise ValueError(f'{source} still has the example names from templates/config.example.json '
                         f'("{cfg["user_name"]}", "{cfg["assistant_name"]}"); put your own names in it '
                         'and pass it with --config. Nothing was written.')
    return cfg, before


def preview_version(value: str) -> bool:
    number = r'(?:0|[1-9][0-9]{0,8})'
    return re.fullmatch(rf'{number}\.{number}\.{number}-(alpha|beta|rc)\.{number}', value) is not None


def release_version() -> tuple[str | None, str]:
    """(version, why none): the x.y.z in this copy's VERSION file, which release.py writes into the
    release ZIP. A dev checkout has none."""
    try:
        text = (ROOT / 'VERSION').read_text(encoding='utf-8-sig').strip()
    except FileNotFoundError:
        return None, 'this copy has no VERSION file'
    except (OSError, UnicodeError) as exc:
        return None, f'VERSION unreadable: {exc}'
    if updates.parse_version(text) is None and not preview_version(text):
        return None, f'VERSION does not hold x.y.z: {text[:40]!r}'
    return text, ''


def _record_version(vault: Path, version: str | None, why: str) -> str:
    record = updates.version_path(vault)
    if version is not None:
        changed = _write_if_changed(record, f'{version}\n'.encode('utf-8'))
        return f"  version: {version} {'recorded' if changed else 'unchanged'} in .brain/{record.name}"
    removed = record.is_file()
    if removed:
        record.unlink()
    return (f'  version: none recorded ({why}), so this vault gets no update notices'
            + (f'; the old .brain/{record.name} was removed' if removed else ''))


def script_command(vault: Path, name: str) -> str:
    """The command that runs <vault>/.brain/scripts/<name> from any folder: the platform's launcher
    and the script's absolute path, quoted (it runs the same from bash, cmd and PowerShell)."""
    path = (vault / '.brain' / 'scripts' / name).as_posix()
    quoted = f'"{path}"' if os.name == 'nt' else shlex.quote(path)
    return f'{launcher()} {quoted}'


def render_skill(data: bytes, vault: Path) -> bytes:
    """A shipped SKILL.md with each `{script:<name>.py}` replaced by script_command."""
    text = re.sub(r'\{script:([\w.-]+\.py)\}', lambda match: script_command(vault, match.group(1)),
                  data.decode('utf-8'))
    return text.encode('utf-8')


def _brain_files(vault: Path) -> dict[Path, bytes]:
    files = {}
    for path in sorted(BRAIN.rglob('*')):
        relative = path.relative_to(BRAIN)
        if path.is_file() and '__pycache__' not in relative.parts and '.state' not in relative.parts \
                and path.suffix != '.pyc':
            files[relative] = path.read_bytes()
    # render_instructions.py, run from the vault, reads its template here.
    template = Path('templates') / render_instructions.TEMPLATE
    files[template] = (TEMPLATES / render_instructions.TEMPLATE).read_bytes()
    # The skills NeoMyelin ships, into the hub every harness links to.
    for path in sorted(SKILLS.rglob('*')):
        if path.is_file() and '__pycache__' not in path.parts:
            data = path.read_bytes()
            files[Path('skills') / path.relative_to(SKILLS)] = (render_skill(data, vault)
                                                                 if path.name == 'SKILL.md' else data)
    return files


def skill_targets(home: Path) -> dict[str, Path]:
    """Each harness's user skill folder, where install links the hub's skills (uninstall.py and
    doctor.py read the same folders). agy has none: it reads the hub through its skills.json."""
    return skills_hub.skill_dirs(home)


def _write_if_changed(path: Path, data: bytes) -> bool:
    try:
        if path.read_bytes() == data:
            return False
    except FileNotFoundError:
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f'.{path.name}.neomyelin-tmp')
    temporary.write_bytes(data)
    temporary.replace(path)
    return True


# ---------------------------------------------------------------------------------------------
# Vault layout: the numbered folders, the companion files the brain writes into, the route table.

@dataclass
class Layout:
    """What install will write into the vault; built by plan_layout before any write."""
    folders: list[Path] = field(default_factory=list)          # to create
    files: dict[Path, bytes] = field(default_factory=dict)     # absent notes and companion files
    kept: list[Path] = field(default_factory=list)             # companion files already there
    agents: tuple[Path, bytes] | None = None                   # AGENTS.md and its new bytes
    agents_status: str = 'NeoMyelin block unchanged'


def folder_template(name: str) -> Path:
    """`200-Goals ⚔️` -> templates/folders/200-Goals.md (file names without emoji)."""
    return TEMPLATES / 'folders' / f"{name.split(' ')[0]}.md"


def launcher() -> str:
    """How the vault's instructions call Python: the launcher each platform has by default."""
    return 'py -3' if os.name == 'nt' else 'python3'


def render_block(cfg: dict, companion: Path) -> str:
    """Our AGENTS.md block, markers included, LF line endings. `{200}` .. `{900}` in the
    template become the folder names, `{companion}`, `{python}` and `{language}` their values."""
    values = {name.split('-', 1)[0]: name for name in config.FOLDERS}
    values.update(companion=companion.relative_to(config.vault_path(cfg)).as_posix(),
                  python=launcher(), language=cfg['language'])
    text = (TEMPLATES / 'agents-block.md').read_text(encoding='utf-8')
    text = re.sub(r'\{(\w+)\}', lambda match: values.get(match.group(1), match.group(0)), text)
    return f'{BLOCK_START}\n{text.strip()}\n{BLOCK_END}'


def merge_block(text: str, block: str) -> str:
    """`text` with `block` in place of our old block, or after everything else when there is
    none. Nothing outside our markers changes, and the block takes the file's own line ending.
    Raises ValueError when our markers are broken."""
    newline = '\r\n' if '\r\n' in text else '\n'
    block = block.replace('\n', newline)
    starts, ends = text.count(BLOCK_START), text.count(BLOCK_END)
    if starts != ends or starts > 1 or (starts and text.index(BLOCK_END) < text.index(BLOCK_START)):
        raise ValueError(f'its {BLOCK_START} ... {BLOCK_END} markers are broken or repeated; '
                         'fix them by hand (keep one pair, or none)')
    if starts:
        return text[:text.index(BLOCK_START)] + block + text[text.index(BLOCK_END) + len(BLOCK_END):]
    body = text.rstrip('\r\n')
    return (body + newline * 2 if body else '') + block + newline


def plan_layout(vault: Path, cfg: dict, companion: Path) -> Layout:
    """Everything the layout step will write, checked first: raises ValueError, writes nothing."""
    layout = Layout()
    for name in config.FOLDERS:
        folder = vault / name
        if folder.exists() and not folder.is_dir():
            raise ValueError(f'{folder} exists and is not a folder; nothing was written')
        if not folder.exists():
            layout.folders.append(folder)
        if not (folder / FOLDER_NOTE).exists():
            layout.files[folder / FOLDER_NOTE] = folder_template(name).read_bytes()
    for name in COMPANION_FILES:
        path = companion / name
        if path.exists():
            layout.kept.append(path)
        else:
            layout.files[path] = (TEMPLATES / name).read_bytes()
    evidence = vault / '.brain' / EVIDENCE
    if evidence.exists():
        layout.kept.append(evidence)
    else:
        layout.files[evidence] = (TEMPLATES / EVIDENCE).read_bytes()
    agents = vault / 'AGENTS.md'
    if agents.is_symlink():
        layout.agents_status = 'skipped, it is a link (add the route table by hand)'
        return layout
    try:
        current = agents.read_bytes() if agents.exists() else b''
        text = current.decode('utf-8')
        merged = merge_block(text, render_block(cfg, companion)).encode('utf-8')
    except (OSError, UnicodeError, ValueError) as exc:
        raise ValueError(f'{agents}: {exc}; nothing was written') from None
    if merged != current:
        layout.agents = (agents, merged)
        layout.agents_status = f"NeoMyelin block {'updated' if BLOCK_START in text else 'added'}"
    return layout


def apply_layout(layout: Layout, vault: Path) -> list[str]:
    def names(paths: list[Path]) -> str:
        return ', '.join(path.relative_to(vault).as_posix() for path in paths)

    for folder in layout.folders:
        folder.mkdir(parents=True, exist_ok=True)
    created = [path for path, data in layout.files.items()
               if not path.exists() and _write_if_changed(path, data)]
    report = [f'  folders: created {names(layout.folders)}' if layout.folders
              else f'  folders: all {len(config.FOLDERS)} present']
    report.append(f'  files created: {names(created)}' if created else '  files created: none')
    if layout.kept:
        report.append(f'  files kept as they are: {names(layout.kept)}')
    if layout.agents is not None:
        _write_if_changed(*layout.agents)
    report.append(f'  AGENTS.md: {layout.agents_status}')
    return report


# ---------------------------------------------------------------------------------------------
# Choices: how this vault was installed; a run without flags repeats them.

SHIM_PYTHON = re.compile(r'^if exist "(.+)" goto run\r?$', re.MULTILINE)  # render_hooks' shim line
PATH_START = render_hooks.PATH_START  # where this vault's path may start in a command or a block


def _on(value: bool) -> str:
    return 'on' if value else 'off'


def describe(choices: dict) -> str:
    return (f"scope {choices['scope']}, skills {_on(choices['skills'])}, instructions "
            f"{_on(choices['instructions'])}, status line {_on(choices['statusline'])}")


def _flag(key: str, value: object) -> str:
    return f'--scope {value}' if key == 'scope' else f"--{'' if value else 'no-'}{key}"


def _settings(path: Path) -> dict | None:
    """A harness JSON file's data, for evidence only: None when absent or unreadable."""
    try:
        data, raw = render_hooks.read_settings(path)
    except (OSError, ValueError):
        return None
    return data if raw is not None and isinstance(data, dict) else None


def _ours_here(entry: object, vault: Path) -> bool:
    """One of our hook entries for exactly this vault (render_hooks anchors the path)."""
    return render_hooks._ours(entry, vault)


def _unregister_here(harness: str, settings: object, vault: Path) -> dict:
    """This vault's hook entries (and its status line) out of a parsed hook file, everything else as
    it was (render_hooks.unregister, path anchored). Raises ValueError on a bad shape."""
    return render_hooks.unregister(harness, settings, vault)


def _our_handlers(harness: str, data: dict, vault: Path) -> list[dict]:
    """This vault's hook entries in a parsed hook file (another vault's never count)."""
    hooks = data.get(render_hooks.AGY_KEY if harness == 'agy' else 'hooks')
    found = []
    for groups in hooks.values() if isinstance(hooks, dict) else []:
        for group in groups if isinstance(groups, list) else []:
            if harness == 'agy':
                handlers = [group]
            else:
                handlers = group.get('hooks') if isinstance(group, dict) else None
            found += [entry for entry in handlers if _ours_here(entry, vault)] \
                if isinstance(handlers, list) else []
    return found


def _hook_files(vault: Path, home: Path) -> tuple[dict[str, list[tuple[str, Path, dict]]], list[Path]]:
    """scope -> (harness, path, data) of each hook file running this vault's hooks; every file looked at."""
    found: dict[str, list[tuple[str, Path, dict]]] = {scope: [] for scope in render_hooks.SCOPES}
    looked = []
    for scope in render_hooks.SCOPES:
        for harness in render_hooks.TARGETS:
            try:
                path = render_hooks.settings_path(harness, scope, home, vault)
            except render_hooks.Unsupported:
                continue
            looked.append(path)
            data = _settings(path)
            if data is not None and _our_handlers(harness, data, vault):
                found[scope].append((harness, path, data))
    return found, looked


def _runs_our_statusline(data: object, vault: Path) -> bool:
    return render_hooks.runs_our_statusline(data, vault)


def _status_files(vault: Path, home: Path) -> list[tuple[Path, dict]]:
    """Claude settings (both scopes) whose status line runs this vault's statusline.py."""
    found = []
    for scope in render_hooks.SCOPES:
        path = render_hooks.settings_path('claude', scope, home, vault)
        data = _settings(path)
        if data is not None and _runs_our_statusline(data, vault):
            found.append((path, data))
    return found


def _python_of(command: str) -> str | None:
    """The interpreter one of our hook commands runs: its first word, or the Python in its shim."""
    command = command.strip()
    if command.casefold().endswith('.cmd'):
        try:
            match = SHIM_PYTHON.search(Path(command).read_text(encoding='utf-8', errors='replace'))
        except OSError:
            return None
        return match[1].replace('%%', '%') if match else None
    try:
        words = shlex.split(command)
    except ValueError:
        return None
    # Claude's commands carry forward slashes; the interpreter as install recorded it (and wrote it
    # into the shims) is the platform's own form, so a shim does not change for nothing.
    return os.path.normpath(words[0]) if words else None


def _skill_evidence(vault: Path, home: Path) -> tuple[str | None, list[Path]]:
    """Where a harness reads this vault's skills: a link or copy into its hub, or agy's skills.json
    naming the hub; the places looked at."""
    looked = []
    for root in skills_hub.skill_dirs(home).values():
        looked.append(root)
        if skills_hub.is_link(root) or not root.is_dir():
            continue
        for entry in sorted(root.iterdir()):
            what = skills_hub.kind(entry, vault)
            if what in ('linked', 'copy'):
                return f"{entry} is {'a link to' if what == 'linked' else 'a copy of'} this vault's skill", looked
    index = skills_hub.agy_index(home)
    looked.append(index)
    data = _settings(index)
    entries = data.get('entries') if data is not None else None
    if isinstance(entries, list) and any(skills_hub._names_hub(entry, vault, home) for entry in entries):
        return f"{index} names this vault's skills hub", looked
    return None, looked


def _instruction_file(harness: str, home: Path) -> Path:
    return (config.agy_dir(home, config.agy_snap()) / 'GEMINI.md' if harness == 'agy'
            else home / render_instructions.FILES[harness])


def _block_names(text: str, vault: Path) -> bool:
    """Our instruction block in `text` was written for this vault: it names `<vault>/.brain/`
    (Claude's import line, each space escaped, or the copied text) with the path anchored, so a
    vault nested in this one or ending with its path never counts."""
    start = text.find(render_instructions.BLOCK_START)
    end = text.find(render_instructions.BLOCK_END, start + 1) if start >= 0 else -1
    if end < 0:
        return False
    block = text[start:end].replace('\\ ', ' ').replace('\\', '/').casefold()
    return re.search(PATH_START + re.escape(f'{vault.as_posix()}/.brain/'.casefold()), block) is not None


def _instruction_evidence(vault: Path, home: Path) -> tuple[str | None, list[Path]]:
    """A user-level instruction file whose NeoMyelin block names this vault; the files looked at."""
    looked = []
    for harness in render_instructions.FILES:
        path = _instruction_file(harness, home)
        looked.append(path)
        try:
            text = path.read_text(encoding='utf-8-sig')
        except (OSError, UnicodeError):
            continue
        if _block_names(text, vault):
            return f"{path} holds this vault's instruction block", looked
    return None, looked


def plan_block_removal(vault: Path, home: Path) -> tuple[list[tuple[str, Path, bytes, bytes | None]], list[str]]:
    """This vault's instruction block out of each user-level instruction file (instructions off, or
    project scope): (harness, file, its bytes, the bytes left or None when nothing else is left),
    and report lines for a file left alone. Another vault's block and the user's text stay.
    Writes nothing."""
    planned, notes = [], []
    for harness in render_instructions.FILES:
        path = _instruction_file(harness, home)
        if not path.is_file():
            continue
        raw = path.read_bytes()
        bom = codecs.BOM_UTF8 if raw.startswith(codecs.BOM_UTF8) else b''
        try:
            text = raw[len(bom):].decode('utf-8')
        except UnicodeError:
            continue  # install never writes into such a file, so it holds no block of ours
        if not _block_names(text, vault):
            continue
        if skills_hub.is_link(path):
            notes.append(f"  {harness} instructions: this vault's block left in {path}, it is a link "
                         '(remove the block by hand)')
            continue
        try:
            left = render_instructions.remove(text)
        except ValueError as exc:
            notes.append(f"  {harness} instructions: this vault's block left in {path}: {exc}")
            continue
        planned.append((harness, path, raw, bom + left.encode('utf-8') if left.strip() else None))
    return planned, notes


def _paths(paths: list[Path]) -> str:
    return ', '.join(str(path) for path in paths)


def infer_choices(vault: Path, home: Path, cfg: dict, given: dict) -> tuple[dict, dict, str | None]:
    """The choices of a vault installed before they were recorded, from its own files only, for
    every choice not given as a flag: (choices, evidence by choice, the Python its hooks ran with).
    Raises ValueError, naming what was found and the flag to pass, when the files cannot tell."""
    choices, evidence, problems = {}, {}, []
    files, looked = _hook_files(vault, home)
    scope = given.get('scope')
    if scope is None:
        user, project = (', '.join(str(path) for _, path, _ in files[name]) for name in render_hooks.SCOPES)
        if user and project:
            problems.append(f"both user-level hook files ({user}) and this vault's own ({project}) run "
                            "this vault's hooks, so each hook runs twice; pass --scope user or --scope "
                            "project (install then removes this vault's entries from the other files)")
        elif user or project:
            scope = 'user' if user else 'project'
            evidence['scope'] = f"{user or project} runs this vault's hooks"
        else:
            problems.append(f"no hook file runs this vault's hooks (looked in {_paths(looked)}); "
                            'pass --scope user or --scope project')
    if scope is not None:
        choices['scope'] = scope
    on_path = [name for name in cfg['harnesses'] if shutil.which(render_hooks.CLIS[name])]
    for key, find, what, absent in (
            ('skills', _skill_evidence, 'skill folder', "no harness skill folder links or copies this "
             "vault's skills and agy's skills.json does not name its hub"),
            ('instructions', _instruction_evidence, 'instruction file', "no user-level instruction file "
             "holds this vault's block")):
        if key in given or scope is None:
            continue
        found, places = find(vault, home)
        if scope == 'project':
            # Project scope wrote no user-level file, so the files cannot say what the first install
            # chose; recording what is there (usually nothing) means a later --scope user writes no
            # skill or instruction file the user never asked for (fresh-eye review, 2026-11-29).
            choices[key] = bool(found)
            evidence[key] = found or (f"no user-level {what} holds this vault's (--scope project writes "
                                      f"none), so recorded off; pass {FLAGS[key].split(' or ')[0]} to turn it on")
            continue
        if found:
            choices[key], evidence[key] = True, found
            continue
        # 1.5.0 wrote no instruction block for a harness whose command was missing then.
        later = (f"; {', '.join(f'`{render_hooks.CLIS[name]}`' for name in on_path)} "
                 f"{'is' if len(on_path) == 1 else 'are'} on PATH now, so it may have been installed "
                 'after NeoMyelin was' if on_path and key == 'instructions' else '')
        problems.append(f'{absent} (looked in {_paths(places)}){later}; pass {FLAGS[key]}')
    if 'statusline' not in given:
        status = _status_files(vault, home)
        choices['statusline'] = bool(status)
        evidence['statusline'] = (f"{status[0][0]} runs this vault's statusline.py" if status
                                  else "no Claude settings run this vault's statusline.py")
    if problems:
        raise ValueError('this vault was installed before NeoMyelin recorded its install choices, and '
                         'its files cannot tell how: ' + '; '.join(problems) + '. Nothing was written.')
    python = None
    for harness, _path, data in [*files.get(scope or 'user', []), *files['user'], *files['project']]:
        for entry in _our_handlers(harness, data, vault):
            python = python or _python_of(str(entry.get('command', '')))
    for _path, data in _status_files(vault, home):
        python = python or _python_of(str(data['statusLine'].get('command', '')))
    return choices, evidence, python


def resolve_choices(vault: Path, home: Path, cfg: dict, before: Installed, given: dict,
                    python_flag: Path | None) -> tuple[dict, list[str]]:
    """The choices this run installs with (config.INSTALL_KEY's value) and their report lines.
    Raises ValueError before any write."""
    evidence, earlier_python = {}, None
    if before.choices is not None:
        base = {key: before.choices[key] for key in DEFAULTS}
        earlier_python = before.choices['python']
        origin = 'repeated from .brain/config.json'
    elif not before.exists:
        base, origin = dict(DEFAULTS), 'first install, recorded in .brain/config.json'
    else:
        base, evidence, earlier_python = infer_choices(vault, home, cfg, given)
        base = {**DEFAULTS, **base}
        origin = (f'{before.note}, so ' if before.note else '') + (
            "inferred from this vault's files (installed before NeoMyelin recorded its choices) "
            'and recorded in .brain/config.json')
    choices = {**base, **given}
    changed = [_flag(key, value) for key, value in given.items() if value != base[key]]
    if changed and before.choices is not None:
        origin += f"; {', '.join(changed)} given, recorded"
    lines = [f'  choices: {describe(choices)} ({origin})']
    lines += [f'    {key}: {why}' for key, why in evidence.items() if key not in given]
    if python_flag is not None:
        python = os.path.abspath(python_flag.expanduser())  # a venv's python is a link: not resolved
        if not Path(python).is_file():
            raise ValueError(f'--python {python_flag}: no such file; nothing was written')
        lines.append(f'  python: hooks run with {python} (--python, recorded)')
    elif earlier_python and Path(earlier_python).is_file():
        python = earlier_python
        if not skills_hub.same_path(Path(python), Path(sys.executable)):
            lines.append(f'  python: hooks keep running with {python}, the one they were installed with '
                         f'(this run is {sys.executable}; --python <path> changes it)')
    else:
        python = sys.executable
        if earlier_python:
            lines.append(f'  python: the Python the hooks ran with, {earlier_python}, is gone; they now '
                         f'run with {python}')
    choices['python'] = python
    return choices, lines


# ---------------------------------------------------------------------------------------------
# The file record: what install wrote, so a later release can remove what it no longer ships.

def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def record_path(vault: Path) -> Path:
    return vault / '.brain' / RECORD


def read_record(vault: Path) -> tuple[dict | None, str]:
    """({"files": {vault-relative path: sha256}, "steps": [step id]}, '') or (None, why not)."""
    path = record_path(vault)
    try:
        data = json.loads(path.read_text(encoding='utf-8-sig'))
    except FileNotFoundError:
        return None, ''
    except (OSError, UnicodeError, ValueError) as exc:
        return None, f'{path} is unreadable ({exc})'
    files = data.get('files') if isinstance(data, dict) else None
    steps = data.get('steps') if isinstance(data, dict) else None
    if (not isinstance(files, dict) or not isinstance(steps, list)
            or any(not isinstance(digest, str) or not re.fullmatch(r'[0-9a-f]{64}', digest)
                   for digest in files.values())
            or any(not isinstance(step, str) for step in steps)):
        return None, f'{path} does not hold a file record'
    return {'files': dict(files), 'steps': list(steps)}, ''


def _back_up_edits(vault: Path, record: dict | None, new: dict[str, bytes]) -> list[str]:
    """Copy each shipped file the user changed since the last install (its bytes match neither
    the record nor this release) into .brain/.backup/edited-<time>/ before it is replaced, and name
    them. Without a record an edit cannot be told from an older release's file, so nothing is
    copied (verifier, 2026-11-29: an edited limit.py was replaced without a word)."""
    if not record:
        return []
    edited = []
    for rel, data in new.items():
        recorded = record['files'].get(rel)
        try:
            current = (vault / rel).read_bytes()
        except OSError:
            continue
        if recorded and current != data and hashlib.sha256(current).hexdigest() != recorded:
            edited.append((rel, current))
    if not edited:
        return []
    folder = vault / '.brain' / '.backup' / f"edited-{time.strftime('%Y%m%d-%H%M%S')}"
    for rel, current in edited:
        target = folder / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(current)
    return [f"  files you changed that this release replaces, copied first to {_relative(vault, folder)}/: "
            + ', '.join(rel for rel, _ in edited)]


def record_bytes(record: dict) -> bytes:
    data = {'schema': 1, 'files': dict(sorted(record['files'].items())), 'steps': record['steps']}
    return (json.dumps(data, indent=2, ensure_ascii=False) + '\n').encode('utf-8')


def _relative(vault: Path, path: Path) -> str:
    return path.relative_to(vault).as_posix()


def _tracked(vault: Path, relative: str) -> Path | None:
    """The file a record entry names, when it is one install writes: brain.py or a file in .brain/
    outside the user's data and install's own state."""
    pure = PurePosixPath(relative)
    if (pure.is_absolute() or '..' in pure.parts or '\\' in relative or ':' in relative
            or relative in UNTRACKED):
        return None
    if relative != 'brain.py' and not (len(pure.parts) > 1 and pure.parts[0] == '.brain'
                                       and pure.parts[1] not in ('.backup', '.state')):
        return None
    path = vault / pure
    try:
        inside = path.resolve().is_relative_to((vault / '.brain').resolve()) or relative == 'brain.py'
    except (OSError, RuntimeError):
        return None
    return path if inside else None


def _prune(folder: Path, stop: Path) -> None:
    """Remove folders a removal left empty, up to `stop` (kept); never a link."""
    while folder != stop and stop in folder.parents and not skills_hub.is_link(folder):
        try:
            folder.rmdir()
        except OSError:
            return
        folder = folder.parent


def _drop_skill_copies(vault: Path, home: Path, names: set[str], old: dict[str, str]) -> tuple[list[str], set[str]]:
    """This vault's links to and copies of skills the release dropped (their files are all gone from
    the hub), in the harness skill folders: a link goes, a copy goes while it matches the record.
    Report lines and the skills whose links could not all be removed."""
    removed, kept, failed, unfinished = [], [], [], set()
    for name in sorted(names):
        prefix = f'.brain/skills/{name}/'
        wanted = {relative[len(prefix):]: digest for relative, digest in old.items() if relative.startswith(prefix)}
        for harness, root in skills_hub.skill_dirs(home).items():
            entry = root / name
            if skills_hub.is_link(root):
                continue
            what = skills_hub.kind(entry, vault)
            try:
                if what == 'linked':
                    skills_hub.unlink(entry)
                elif what == 'copy':
                    copy = skills_hub.tree(entry)
                    copy.pop(skills_hub.COPY_MARK, None)
                    if {relative: _digest(data) for relative, data in copy.items()} != wanted:
                        kept.append(f'{harness} {name} ({entry})')
                        continue
                    skills_hub.rmtree(entry)
                else:
                    continue
                removed.append(f'{harness} {name}')
            except (OSError, ValueError) as exc:
                failed.append(f'{harness} {name}: {exc}')
                unfinished.add(name)
    report = []
    if removed:
        report.append(f"  dropped skills' links and copies removed: {', '.join(removed)}")
    if kept:
        report.append(f"  dropped skills' copies kept, you changed them: {', '.join(kept)}")
    if failed:
        report.append(f"  skills not linked: dropped skills' links could not be removed (the next run tries "
                      f"again): {'; '.join(failed)}")
    return report, unfinished


def _skill_of(relative: str) -> str | None:
    parts = PurePosixPath(relative).parts
    return parts[2] if parts[:2] == ('.brain', 'skills') and len(parts) > 3 else None


def _same_file(a: Path, b: Path) -> bool:
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def _check_dropped(vault: Path, relative: str, digest: str) -> tuple[str, Path | None]:
    """('remove', path), ('gone', None), ('edited', path) or ('refused: <why>', None)."""
    path = _tracked(vault, relative)
    if path is None:
        return 'refused: not a file install writes', None
    if not os.path.lexists(path):
        return 'gone', None
    if skills_hub.is_link(path) or not path.is_file():
        return 'refused: a link or a folder now', None
    return ('remove' if _digest(path.read_bytes()) == digest else 'edited'), path


def remove_dropped(vault: Path, home: Path, old: dict[str, str], shipped: set[str]
                   ) -> tuple[list[str], dict[str, str]]:
    """Remove each recorded file this release does not ship while its bytes match the record; a
    changed one is kept and named. A dropped skill goes whole or not at all: when the user changed
    or added a file in it, the folder and its links stay (it is theirs now). Returns report lines
    and the record entries to keep so the next run retries (a dropped skill whose links could not
    all be removed)."""
    # On a case-insensitive disk `Note.md` recorded and `note.md` shipped are one file: never removed.
    folded = {relative.casefold(): relative for relative in shipped}
    dropped = [relative for relative in sorted(set(old) - shipped)
               if not (relative.casefold() in folded
                       and _same_file(vault / relative, vault / folded[relative.casefold()]))]
    shipped_skills = {_skill_of(relative) for relative in shipped} - {None}
    plain, skills = [], {}
    for relative in dropped:
        name = _skill_of(relative)
        if name is not None and name not in shipped_skills:
            skills.setdefault(name, []).append(relative)
        else:
            plain.append(relative)
    removed, edited, refused, kept_skills, gone_skills = [], [], [], [], set()
    for relative in plain:
        status, path = _check_dropped(vault, relative, old[relative])
        if status == 'remove':
            path.unlink()
            removed.append(relative)
            _prune(path.parent, vault / '.brain')
        elif status == 'edited':
            edited.append(relative)
        elif status != 'gone':
            refused.append(f"{relative} ({status.split(': ', 1)[1]})")
    for name, relatives in sorted(skills.items()):
        checked = {relative: _check_dropped(vault, relative, old[relative]) for relative in relatives}
        folder = skills_hub.hub(vault) / name
        recorded = {relative[len(f'.brain/skills/{name}/'):] for relative in relatives}
        try:
            extra = sorted(set(skills_hub.tree(folder)) - recorded) if folder.is_dir() else []
        except (OSError, ValueError) as exc:
            extra = [f'({exc})']
        changed = [relative for relative, (status, _) in checked.items() if status != 'remove' and status != 'gone']
        if changed or extra:
            kept_skills.append(f"{name} ({', '.join([*changed, *extra])})")
            continue
        for relative, (status, path) in checked.items():
            if status == 'remove':
                path.unlink()
                removed.append(relative)
                _prune(path.parent, vault / '.brain')
        if not os.path.lexists(folder):
            gone_skills.add(name)
    report = []
    if removed:
        report.append(f"  files this release no longer ships, removed: {', '.join(removed)}")
    if edited:
        report.append('  files this release no longer ships, kept because you changed them (they are '
                      f"yours now, no longer tracked): {', '.join(edited)}")
    if kept_skills:
        report.append('  skills this release no longer ships, kept whole with their links because you '
                      f"changed or added a file (yours now, no longer tracked): {'; '.join(kept_skills)}")
    if refused:
        report.append(f"  file record entries not acted on: {', '.join(refused)}")
    lines, unfinished = _drop_skill_copies(vault, home, gone_skills, old)
    retry = {relative: old[relative] for name in unfinished for relative in skills[name]}
    return report + lines, retry


def possible_files(vault: Path, cfg: dict) -> set[str]:
    """Files this release writes only on some runs (an instruction copy per harness, a hook shim
    per hook of a shimmed harness), on any machine: a run that skips one does not drop it."""
    names = {_relative(vault, render_instructions.source_path(cfg, harness)) for harness in render_instructions.FILES}
    names |= {f'.brain/hooks/{render_hooks.shim_name(harness, hook)}'
              for harness in render_hooks.SHIMMED for hook in render_hooks.HOOKS[harness]}
    return names


# ---------------------------------------------------------------------------------------------

class Unfinished(Exception):
    """A failure after the first write: what was done so far, and why the run stopped."""

    def __init__(self, report: list[str], reason: str):
        super().__init__(reason)
        self.report = report


FAILED_LINES = ('  skills not linked:', '  skills not adopted:')  # skills_hub reports, not raises


def install(vault: Path, given_config: Path | None, home: Path, given: dict | None = None,
            python_flag: Path | None = None, adopt: bool = False) -> list[str]:
    """Install or update; `given` holds the choices passed as flags (scope, skills, instructions,
    statusline). Raises ValueError before the first write, Unfinished after it."""
    given = dict(given or {})
    version, no_version = release_version()
    if version and preview_version(version):
        if (vault / '.brain').exists() or given.get('scope') != 'project':
            raise ValueError('Preview builds require a fresh test vault and --scope project.')
    _check_brain_folder(vault)
    _check_engine(vault)
    cfg, before = _config(vault, given_config)
    companion = config.companion_dir(cfg)
    if companion is None:
        raise ValueError('several folders could be the companion folder; '
                         'pass --config with "companion_dir" set')
    choices, choice_lines = resolve_choices(vault, home, cfg, before, given, python_flag)
    scope, skills, instructions = choices['scope'], choices['skills'], choices['instructions']
    statusline, python = choices['statusline'], choices['python']
    if adopt and (not skills or scope == 'project'):
        raise ValueError(f'--adopt-skills works on the user-level skill folders, and this vault installs '
                         f'with {describe(choices)}; pass --scope user --skills with it. Nothing was written.')
    cfg = {**cfg, config.INSTALL_KEY: choices}
    # A worker inherits the session's home. Never redirect a custom-home install there.
    cfg.pop('custom_home', None)
    if home.resolve() != Path.home().resolve():
        cfg['custom_home'] = True
    plans, skipped = [], []
    for name in cfg['harnesses']:
        cli = render_hooks.CLIS[name]
        if shutil.which(cli) is None and not (statusline and name == 'claude'):
            skipped.append(f'  {name} hooks: skipped, the `{cli}` command is not on PATH')
            continue
        try:
            plans.append(render_hooks.plan(name, vault, python, scope, home,
                                           statusline=statusline and name == 'claude'))  # raises before any write
        except render_hooks.Unsupported as exc:
            skipped.append(f'  {name} hooks: skipped, {exc}')
    # Every hook runs once: this vault's entries in the other scope's files go, and an explicit
    # --no-statusline takes this vault's status line out of Claude's settings.
    cleanups = []
    other = 'project' if scope == 'user' else 'user'
    for harness in render_hooks.TARGETS:
        try:
            path = render_hooks.settings_path(harness, other, home, vault)
            if not path.is_file():
                continue
            current, raw = render_hooks.read_settings(path)
            desired = _unregister_here(harness, current, vault)
        except render_hooks.Unsupported:
            continue
        except ValueError as exc:
            skipped.append(f"  {harness} hooks at {other} scope: not checked for this vault's entries ({exc})")
            continue
        if desired != current:
            if harness == 'codex' and os.environ.get('NEOMYELIN_AUTO_INSTALL') == '1':
                raise ValueError(updates.CODEX_APPROVAL)
            cleanups.append((path, desired, raw, f"  {harness} hooks: this vault's entries removed from "
                                                 f'{path} (its hooks are at {scope} scope)'))
    if given.get('statusline') is False:
        claude = next((planned for planned in plans if planned.harness == 'claude'), None)
        if claude is not None and _runs_our_statusline(claude.desired, vault):
            claude.desired = {key: value for key, value in claude.desired.items() if key != 'statusLine'}
            skipped.append('  Claude status line: removed (--no-statusline)')
        elif claude is None:
            path = render_hooks.settings_path('claude', scope, home, vault)
            current = _settings(path)
            if current is not None and _runs_our_statusline(current, vault):
                cleanups.append((path, {key: value for key, value in current.items() if key != 'statusLine'},
                                 path.read_bytes(), f'  Claude status line: removed from {path} (--no-statusline)'))
    # A changed SessionStart registration can also silence the notice to approve it.
    if os.environ.get('NEOMYELIN_AUTO_INSTALL') == '1' and any(
            plan.harness == 'codex' and not plan.file_unchanged() for plan in plans):
        raise ValueError(updates.CODEX_APPROVAL)
    layout = plan_layout(vault, cfg, companion)  # raises before any write
    targets, instructions_status = [], ''
    if not instructions:
        instructions_status = '  instructions: skipped (instructions off)'
    elif scope != 'user':
        instructions_status = '  instructions: skipped (--scope project writes no user-level file)'
    else:
        present = render_instructions.installed(cfg)
        targets = render_instructions.plan(cfg, present, home)  # raises before any write
        absent = [name for name in cfg['harnesses'] if name not in present]
        if absent:
            skipped.append(f"  instructions: skipped for {', '.join(absent)} (command not on PATH)")
    agy_skills = (skills_hub.plan_agy(vault, home)  # raises before any write
                  if skills and scope == 'user' and 'agy' in cfg['harnesses'] else None)
    # A choice turned off takes back what this vault put at user level.
    block_removals, block_notes = ([], []) if instructions and scope == 'user' else plan_block_removal(vault, home)
    why_off = 'instructions off' if not instructions else '--scope project writes no user-level file'
    old_version = updates.installed_version(vault)
    record, record_note = read_record(vault)
    due = migrations.pending(migrations.steps(BRAIN / 'migrations'),  # raises on a misnamed step
                             updates.parse_version(old_version) or (0, 0, 0),
                             updates.parse_version(version.partition('-')[0]) if version else None,
                             set(record['steps']) if record else set())
    brain_files = _brain_files(vault)

    report = [f'NeoMyelin -> {vault}']
    try:
        # The config goes first: it is what marks .brain/ as ours on the next run, and it holds
        # the choices a run without flags repeats.
        config_file = vault / '.brain' / 'config.json'
        changed = _write_if_changed(config_file, config.dumps(cfg).encode('utf-8'))
        report.append(f"  config: {'written' if changed else 'unchanged'} {config_file}")
        report += choice_lines
        if all(cfg[key] == value for key, value in NEUTRAL.items()):
            report.append('  identity: not set, so the session hook says "the assistant" and "the user". '
                          'Set yours: copy templates/config.example.json, put your names in, '
                          'run install.py again with --config <that file>.')
        engine = ENGINE.read_bytes()
        report += _back_up_edits(vault, record, {**{f'.brain/{rel.as_posix()}': data
                                                     for rel, data in brain_files.items()},
                                                  'brain.py': engine})
        written = [str(rel) for rel, data in brain_files.items()
                   if _write_if_changed(vault / '.brain' / rel, data)]
        report.append(f'  brain: {len(written)} files written' + (f" ({', '.join(written)})" if written else ''))
        changed = _write_if_changed(vault / 'brain.py', engine)
        report.append(f"  engine: brain.py {'written' if changed else 'unchanged'} (receipts, tasks, daily view)")
        tracked = {f'.brain/{rel.as_posix()}': data for rel, data in brain_files.items()}
        tracked['brain.py'] = engine
        tracked.update({_relative(vault, target.source): target.source_data for target in targets})
        tracked.update({_relative(vault, path): data for planned in plans for path, data in planned.shims.items()})
        report += apply_layout(layout, vault)
        for planned in plans:
            status, backup, shims = render_hooks.apply(planned)
            report.append(f'  {planned.harness} hooks: {status} {planned.path}'
                          + (f' (backup: {backup})' if backup else ''))
            report += [f'    shim written: {path}' for path in shims]
        for path, desired, raw, line in cleanups:
            backup = render_hooks.write_settings(path, desired, raw)
            report.append(line + (f' (backup: {backup})' if backup else ''))
        report += render_instructions.apply(targets) + ([instructions_status] if instructions_status else [])
        for harness, path, raw, data in block_removals:
            backup = render_hooks._backup(path, raw)
            if data is None:
                path.unlink()
                report.append(f"  {harness} instructions: {path} held only this vault's block, removed "
                              f'({why_off}; backup: {backup})')
            else:
                render_hooks._replace(path, data)
                report.append(f"  {harness} instructions: this vault's block removed from {path} "
                              f'({why_off}; backup: {backup})')
        report += block_notes
        if not skills or scope == 'project':
            # Project scope exists for a machine whose user-level files belong to another brain;
            # its skill folders are theirs too. Only this vault's links, copies and agy entry go
            # (an adopted skill goes back where it came from); everything else stays.
            report.append('  skills: not linked (skills off)' if not skills else
                          '  skills: not linked (--scope project leaves user-level skill folders alone)')
            every = set(skills_hub.skill_dirs(home)) | set(skills_hub.old_dirs(home))
            report += skills_hub.release(vault, home, every) + skills_hub.unregister_agy(vault, home)
        else:
            if adopt:
                report += skills_hub.adopt(vault, home, cfg['harnesses'])
            report += skills_hub.link(vault, home, cfg['harnesses'])
            if agy_skills is not None:
                report += skills_hub.register_agy(agy_skills, vault)
            if not adopt:
                report += skills_hub.describe_own(vault, home, cfg['harnesses'])
        if statusline:
            if any(plan.harness == 'claude' for plan in plans):
                report.append('  Claude status line: enabled')
            else:
                report.append('  Claude status line: skipped (Claude is not in configured harnesses)')
        report += skipped
        retry: dict[str, str] = {}
        if record is not None:  # after the hooks point at the new scripts; a dropped skill's links go with it
            lines, retry = remove_dropped(vault, home, record['files'], set(tracked) | possible_files(vault, cfg))
            report += lines

        # The record of what this run installed: written before the steps, so a failing step
        # leaves a record of the files that are in place.
        steps_done = list(record['steps']) if record else []
        files = {relative: _digest(data) for relative, data in tracked.items()}
        possible = possible_files(vault, cfg)
        for relative, digest in (record['files'] if record else {}).items():
            if relative not in files and relative in possible and os.path.lexists(vault / relative):
                files[relative] = digest  # written on an earlier run, skipped on this one
        files.update({relative: digest for relative, digest in retry.items() if relative not in files})
        new_record = {'files': files, 'steps': steps_done}
        changed = _write_if_changed(record_path(vault), record_bytes(new_record))
        if record is None:
            report.append(f"  file record: {record_note or 'none before this run'}, so nothing was removed; "
                          f'it starts now: {len(files)} files in .brain/{RECORD}')
        else:
            report.append(f"  file record: {len(files)} files in .brain/{RECORD}"
                          + ('' if changed else ', unchanged'))

        span = f"{old_version or 'none recorded (0.0.0)'} -> {version or 'this copy (no release version)'}"
        if not due:
            report.append(f'  data steps: none due ({span})')
        for step in due:
            line = migrations.run(step, vault, cfg)  # raises StepFailed
            steps_done.append(step.id)
            _write_if_changed(record_path(vault), record_bytes(new_record))
            report.append(f'  data step {step.label}: {line}')

        failed = [line.strip() for line in report if line.startswith(FAILED_LINES) or ': not removed (' in line]
        if failed:
            raise ValueError('; '.join(failed))
        report.append(_record_version(vault, version, no_version))  # last: the run is complete
    except (OSError, ValueError, migrations.StepFailed) as exc:
        kept = f".brain/{updates.VERSION_FILE} still says {old_version or 'nothing'}"
        raise Unfinished(report, f'{exc}. {kept}, so this update is not complete; '
                                 'fix that and run install.py again (it retries what is left)') from exc
    return report


def main(argv: list[str] | None = None) -> int:
    config.force_utf8()
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--vault', type=Path, required=True,
                        help='The vault folder: an empty one, or one that already holds notes.')
    parser.add_argument('--config', type=Path, default=None,
                        help='Your config JSON: user_name, assistant_name, language, harnesses. Copy '
                             'templates/config.example.json and put your own names in (the example '
                             'names are refused). Needed once; without it and without an installed '
                             'config the identity stays neutral.')
    parser.add_argument('--home', type=Path, default=None, help='Replaces the user home for every harness file.')
    parser.add_argument('--scope', choices=render_hooks.SCOPES, default=None,
                        help="user: the harnesses' user-level hook files (a first install's default); "
                             "project: the vault's own. Without it a later run repeats the recorded scope.")
    switches = (
        ('statusline', 'Enable the Claude Code status line.', "Remove this vault's Claude Code status line."),
        ('skills', "Link the hub's skills (.brain/skills/) into the harnesses (a first install's default).",
         "Do not link the hub's skills (.brain/skills/) into the harnesses."),
        ('instructions', "Write the instruction block into the harnesses' user-level instruction files "
                         "(a first install's default).",
         "Do not write the instruction block into the harnesses' user-level instruction files."),
    )
    for name, on, off in switches:
        group = parser.add_mutually_exclusive_group()
        group.add_argument(f'--{name}', dest=name, action='store_const', const=True, default=None,
                           help=on + ' Without either, a later run repeats the recorded choice.')
        group.add_argument(f'--no-{name}', dest=name, action='store_const', const=False, help=off)
    parser.add_argument('--python', type=Path, default=None,
                        help='The Python the hooks run with (default: the recorded one while it exists, '
                             'else the one running install.py).')
    parser.add_argument('--adopt-skills', action='store_true',
                        help="Move the user's own skills from each configured harness's skill folder into "
                             '.brain/skills/ and link them back (backed up first; uninstall.py puts them back).')
    args = parser.parse_args(argv)
    if args.adopt_skills and (args.skills is False or args.scope == 'project'):
        parser.error('--adopt-skills works on the user-level skill folders; '
                     'it cannot be combined with --no-skills or --scope project')
    given = {key: getattr(args, key) for key in DEFAULTS if getattr(args, key) is not None}
    vault = args.vault.expanduser().resolve()
    home = (args.home or Path.home()).expanduser().resolve()
    try:
        if not vault.is_dir():
            raise ValueError(f'{vault} is not a folder')
        report = install(vault, args.config, home, given, args.python, args.adopt_skills)
    except Unfinished as exc:
        print('\n'.join(exc.report))
        print(f'install.py: error: {exc}', file=sys.stderr)
        return 1
    except (ValueError, OSError) as exc:
        print(f'install.py: error: {exc}', file=sys.stderr)
        return 1
    print('\n'.join(report))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
