"""Build and verify a stable or numbered preview ZIP locally. Never publish."""
from __future__ import annotations

import argparse
from dataclasses import dataclass, field
import datetime as dt
import hashlib
import re
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import gate  # noqa: E402

# Shipped: the product, its tests and the tools that check it. Everything else stays private.
PRODUCT = ('brain/', 'engine/', 'templates/', 'skills/', 'tests/', 'install.py', 'uninstall.py', 'INSTALL.md', 'README.md',
           'CHANGELOG.md', 'LICENSE', '.gitignore', '.gitattributes', 'docs/harnesses.md', 'docs/img/',
           'scripts/gate.py', 'scripts/make_test_vault.py', 'scripts/smoke_harness.py',
           'scripts/check_staged.py', 'scripts/hooks/')
# Release tooling and its tests stay outside the install ZIP.
PRIVATE = ('tests/unit/test_release_notes.py',)
NOTES = ROOT / 'docs' / 'releases'  # v<version>.md, the release body; the gate greps it
REQUIRED = ('install.py', 'INSTALL.md', 'README.md', 'CHANGELOG.md', 'LICENSE')
NUMBER = r'(?:0|[1-9][0-9]{0,8})'
VERSION_RE = re.compile(rf'{NUMBER}\.{NUMBER}\.{NUMBER}(?:-(?:alpha|beta|rc)\.{NUMBER})?')

CHANGELOG = ROOT / 'CHANGELOG.md'  # every release, newest first; it ships and gates the release
# Keep a Changelog's groups and the bump each one needs at least (SemVer: deprecating is a MINOR).
GROUPS = {'Added': 'MINOR', 'Changed': 'MINOR', 'Deprecated': 'MINOR', 'Removed': 'MINOR',
          'Fixed': 'PATCH', 'Security': 'PATCH'}
UNRELEASED = '## [Unreleased]'
SECTION_RE = re.compile(r'## \[(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)\] - (\d{4}-\d{2}-\d{2})')
BOLD_RE = re.compile(r'\*\*(.+?)\*\*')
BREAKING = '**BREAKING**'  # marks the line that breaks the vault format; only then MAJOR
LINK_RE = re.compile(r'\[[^\]]+\]:\s*\S')  # a Markdown link definition, `[1.2.0]: https://...`
NOTES_LABEL_RE = re.compile(r'\s*(?:[-*+]\s+)?\*\*(.+?)\*\*')
WHATS_NEW_RE = re.compile(r"##\s+what['\u2019]?s new", re.IGNORECASE)


def git(*args: str, cwd: Path = ROOT) -> str:
    return subprocess.run(['git', *args], cwd=cwd, capture_output=True, text=True, encoding='utf-8',
                          check=True).stdout


def product_files() -> list[str]:
    tracked = [name for name in git('ls-files').splitlines() if name]
    return sorted(name for name in tracked
                  if (name in PRODUCT or any(name.startswith(d) for d in PRODUCT if d.endswith('/'))) and name not in PRIVATE)


def notes_problem(notes: Path) -> str | None:
    """Why `notes` cannot be the release body, or None. Non-UTF-8 counts: the gate's personal-data
    grep skips a file it cannot decode, so such notes would be published unchecked."""
    try:
        text = notes.read_bytes().decode('utf-8')
    except FileNotFoundError:
        return 'missing'
    except OSError as exc:
        return f'unreadable ({exc.strerror})'
    except UnicodeDecodeError:
        return 'not UTF-8'
    return None if text.strip() else 'empty'


@dataclass
class Item:
    """One change line (`- **Label:** what changed`, wrapped lines joined) under its group."""
    group: str
    text: str
    line: int

    @property
    def label(self) -> str | None:
        """The bold label the line starts with; a leading **BREAKING** mark is not the label."""
        match = BOLD_RE.match(self.text)
        if match and match.group(0) == BREAKING:
            match = BOLD_RE.match(self.text[match.end():].lstrip())
        return (bare(match.group(1)) or None) if match else None


@dataclass
class Section:
    line: int
    heading: str
    version: tuple[int, int, int] | None = None  # None: [Unreleased], or a heading that does not parse
    date: str = ''
    groups: list[list] = field(default_factory=list)  # [name, line, number of change lines]
    items: list[Item] = field(default_factory=list)
    loose: list[int] = field(default_factory=list)  # lines that are neither a group nor a change

    @property
    def name(self) -> str:
        return dotted(self.version) if self.version else self.heading[3:]


def dotted(version: tuple[int, ...]) -> str:
    return '.'.join(map(str, version))


def bare(label: str) -> str:
    """A bold label without its closing colon or full stop: `Symptoms lines:` is `Symptoms lines`."""
    return ' '.join(label.split()).rstrip(':.').rstrip()


def label_key(label: str) -> str:
    """`Symptoms lines:` and `symptoms lines` are one label: case, spacing and a closing : or . aside."""
    return bare(label).casefold()


def today() -> str:
    """A release's date: today in UTC, the date part GitHub reports for a release published now, as
    the back-filled dates in CHANGELOG.md are (east of Greenwich, a morning is still yesterday in UTC)."""
    return dt.datetime.now(dt.timezone.utc).date().isoformat()


def parse_changelog(text: str) -> tuple[list[Section], list[str]]:
    """The sections of CHANGELOG.md, top to bottom, and every place the file breaks its own format,
    one line each with its line number. The title and introduction above the first `## ` are free."""
    sections: list[Section] = []
    problems: list[str] = []
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.rstrip()
        where = f'{CHANGELOG.name}:{number}'
        if line.startswith('## '):
            sections.append(Section(number, line))
            match = SECTION_RE.fullmatch(line)
            if match:
                sections[-1].version = tuple(int(part) for part in match.groups()[:3])
                sections[-1].date = match.group(4)
            elif line != UNRELEASED:
                problems.append(f'{where}: write the heading as `## [x.y.z] - YYYY-MM-DD` or `{UNRELEASED}`, '
                                f'not "{line}"')
            continue
        if not sections or not line.strip() or LINK_RE.match(line):
            continue
        section = sections[-1]
        if line.startswith('### '):
            name = line[4:].strip()
            section.groups.append([name, number, 0])
            if name not in GROUPS:
                problems.append(f'{where}: "### {name}" is not a group; use one of {", ".join(GROUPS)}')
        elif line.startswith(('- ', '* ')):
            if not section.groups:
                problems.append(f'{where}: put this line under a group (### {" / ### ".join(GROUPS)})')
            else:
                section.groups[-1][2] += 1
            section.items.append(Item(section.groups[-1][0] if section.groups else '', line[2:].strip(), number))
        elif raw[:1].isspace() and section.items:
            section.items[-1].text += ' ' + line.strip()
        else:
            section.loose.append(number)
    if not sections or sections[0].heading != UNRELEASED:
        problems.append(f'{CHANGELOG.name}: the first section must be `{UNRELEASED}`, above every release')
    for section in sections:
        where = f'{CHANGELOG.name}:{section.line}'
        if section.heading == UNRELEASED and section is not sections[0]:
            problems.append(f'{where}: a second `{UNRELEASED}`; keep one, on top')
        if section.version:
            try:
                dt.date.fromisoformat(section.date)
            except ValueError:
                problems.append(f'{where}: {section.date} is not a date; write YYYY-MM-DD')
            if not section.items:
                problems.append(f'{where}: [{section.name}] has no change lines; say what it changed, '
                                f'or in one line that it cannot be told')
        for name, line, count in section.groups:
            if not count:
                problems.append(f'{CHANGELOG.name}:{line}: "### {name}" has no lines; delete the heading')
        for item in section.items:
            if item.label is None:
                problems.append(f'{CHANGELOG.name}:{item.line}: start the line with a bold label, '
                                f'`- **Label:** what changed`')
        problems += [f'{CHANGELOG.name}:{line}: text outside a change line; make it `- **Label:** ...` '
                     f'under a group' for line in section.loose]
    released = [section for section in sections if section.version]
    for upper, lower in zip(released, released[1:]):
        if upper.version <= lower.version or upper.date < lower.date:
            problems.append(f'{CHANGELOG.name}:{upper.line}: [{upper.name}] - {upper.date} sits above '
                            f'[{lower.name}] - {lower.date}; newest first, each version once')
    return sections, problems


def notes_labels(notes: str) -> tuple[set[str], list[str] | None]:
    """Every bold label that starts a line of the release notes (keys), and the labels of the bullets
    under their `## What's new` (None when the notes have no such section). Code blocks are skipped."""
    everywhere: set[str] = set()
    news: list[str] | None = None
    inside = fenced = False
    for line in notes.splitlines():
        if line.lstrip().startswith('```'):
            fenced = not fenced
            continue
        if fenced:
            continue
        if line.startswith('## '):
            inside = bool(WHATS_NEW_RE.fullmatch(line.rstrip()))
            if inside and news is None:
                news = []
            continue
        match = NOTES_LABEL_RE.match(line)
        if match:
            everywhere.add(label_key(match.group(1)))
            if inside and line.lstrip().startswith(('- ', '* ', '+ ')):
                news.append(bare(match.group(1)))
    return everywhere, news


def label_problems(section: Section, notes: str, notes_name: str) -> list[str]:
    """The changelog section and the release notes describe one release: every label of the section
    is a bold label in the notes, and every label under the notes' What's new is in the section."""
    everywhere, news = notes_labels(notes)
    if news is None:
        return [f"{notes_name} has no `## What's new` section; its bullets' bold labels must match "
                f'{CHANGELOG.name} [{section.name}]']
    ours = {label_key(item.label): item.label for item in section.items if item.label}
    problems = [f'"{label}" is in {CHANGELOG.name} [{section.name}] but not in {notes_name}: give the '
                f'notes a line with this bold label, or rename the changelog line'
                for key, label in ours.items() if key not in everywhere]
    for label in dict.fromkeys(news):
        if label_key(label) not in ours:
            problems.append(f'"{label}" is under What\'s new in {notes_name} but not in {CHANGELOG.name} '
                            f'[{section.name}]: add a change line with this bold label')
    return problems


def bump_problems(section: Section, previous: tuple[int, int, int]) -> list[str]:
    """The number after `previous` that this section's lines call for, against the one asked for."""
    a, b, c = previous
    numbers = {'PATCH': f'{a}.{b}.{c + 1}', 'MINOR': f'{a}.{b + 1}.0', 'MAJOR': f'{a + 1}.0.0'}
    version = section.name
    kind = {value: key for key, value in numbers.items()}.get(version)
    if kind is None:
        return [f'{version} is not the next number after {dotted(previous)}, the section below it: release '
                f'{numbers["PATCH"]}, {numbers["MINOR"]} or {numbers["MAJOR"]}, as its lines call for']
    breaking = [item for item in section.items if BREAKING in item.text]
    behaviour = [item for item in section.items if GROUPS.get(item.group) == 'MINOR']
    need = 'MAJOR' if breaking else 'MINOR' if behaviour else 'PATCH'
    if kind == need:
        return []
    if need == 'MAJOR':
        why = f'"{breaking[0].label}" is marked {BREAKING}, which breaks the vault format'
    elif kind == 'MAJOR':
        why = f'no line is marked {BREAKING}, and only a vault-format break is a MAJOR'
    elif need == 'MINOR':
        why = (f'"{behaviour[0].label}" is under {behaviour[0].group}, and a PATCH carries only Fixed and '
               f'Security lines')
    else:
        why = 'it has only Fixed and Security lines, which make a PATCH'
    return [f'{version} is a {kind} release, but {why}: release {numbers[need]} instead']


def release_problems(changelog: str, version: str, notes: str, notes_name: str, date: str) -> list[str]:
    """Why CHANGELOG.md does not describe release `version` on `date`, one line each naming the fix;
    empty when it does."""
    sections, problems = parse_changelog(changelog)
    if problems:
        return problems
    wanted = f'## [{version}] - {date}'
    if sections[0].items:
        problems.append(f'{UNRELEASED} still holds {len(sections[0].items)} line(s): move them under '
                        f'`{wanted}`, the section this release publishes')
    released = sections[1:]
    target = tuple(int(part) for part in version.split('.'))
    index = next((number for number, section in enumerate(released) if section.version == target), None)
    if index is None:
        return problems + [f'{CHANGELOG.name} has no `{wanted}` section: write it under {UNRELEASED} with '
                           f'what this release adds, changes and fixes']
    section = released[index]
    if section.date != date:
        problems.append(f'[{version}] is dated {section.date}, not today: make the heading `{wanted}` '
                        f'(UTC, the date GitHub shows for the release)')
    if index:
        problems.append(f'[{released[0].name}] sits above [{version}]: a release is the newest section, '
                        f'directly under {UNRELEASED}')
    elif len(released) > 1:
        problems += bump_problems(section, released[1].version)
    return problems + label_problems(section, notes, notes_name)


def changelog_problems(version: str, notes: Path) -> list[str]:
    try:
        text = CHANGELOG.read_bytes().decode('utf-8')
    except FileNotFoundError:
        return [f'{CHANGELOG} is missing: restore it (it records every release) and add `## [{version}] - '
                f'{today()}` under {UNRELEASED}']
    except OSError as exc:
        return [f'{CHANGELOG} is unreadable ({exc.strerror})']
    except UnicodeDecodeError:
        return [f'{CHANGELOG} is not UTF-8: save it as UTF-8']
    try:
        notes_name = notes.relative_to(ROOT).as_posix()
    except ValueError:
        notes_name = str(notes)
    base, _, preview = version.partition('-')
    date = today()
    if preview:
        # Validate the proposed release against Unreleased without dating a stable release.
        text = text.replace(UNRELEASED, f'{UNRELEASED}\n\n## [{base}] - {date}', 1)
    return release_problems(text, base, notes.read_bytes().decode('utf-8'), notes_name, date)


def check(files: list[str]) -> list[str]:
    problems = [f'missing: {name}' for name in REQUIRED if name not in files]
    for name in files:
        try:
            text = (ROOT / name).read_text(encoding='utf-8')
        except UnicodeDecodeError:
            continue
        problems += [f'personal data: {name}: {hit}' for hit in gate.personal_data(text)]
    return problems


def build_zip(version: str, files: list[str]) -> tuple[Path, Path]:
    dist = ROOT / 'dist'
    dist.mkdir(exist_ok=True)
    archive = dist / f'neomyelin-v{version}.zip'
    folder = f'neomyelin-v{version}'
    with zipfile.ZipFile(archive, 'w', zipfile.ZIP_DEFLATED) as bundle:
        for name in files:
            bundle.write(ROOT / name, f'{folder}/{name}')
        bundle.writestr(f'{folder}/VERSION', version + '\n')
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    checksum = archive.with_name(archive.name + '.sha256')
    checksum.write_text(f'{digest}  {archive.name}\n', encoding='utf-8', newline='\n')
    return archive, checksum


def zip_gate(archive: Path) -> int:
    """Run the gate inside the unpacked ZIP: what users get, not the dev tree. Two v1.2.0 tests
    passed in the dev repo and failed in the ZIP (a test importing release.py, which does not
    ship; one assuming no VERSION file), 2026-10-12."""
    import tempfile
    with tempfile.TemporaryDirectory(prefix='neomyelin-zip-gate-') as tmp:
        with zipfile.ZipFile(archive) as bundle:
            bundle.extractall(tmp)
        folder = next(Path(tmp).iterdir())
        return subprocess.run([sys.executable, str(folder / 'scripts' / 'gate.py')], cwd=folder).returncode


def main(argv: list[str] | None = None) -> int:
    gate.force_utf8()
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('version')
    args = parser.parse_args(argv)
    if not VERSION_RE.fullmatch(args.version):
        parser.error('expected X.Y.Z or X.Y.Z-alpha.N, -beta.N or -rc.N')
    notes = NOTES / f'v{args.version}.md'
    problem = notes_problem(notes)
    if problem:
        print(f'release notes {problem}: write {notes} first, in UTF-8. It becomes the GitHub release body; '
              f'the newest file in {NOTES} shows the sections. No release.', file=sys.stderr)
        return 1
    problems = changelog_problems(args.version, notes)
    if problems:
        for problem in problems:
            print(problem, file=sys.stderr)
        print(f'{CHANGELOG.name} does not describe v{args.version} yet. No release.', file=sys.stderr)
        return 1
    if git('status', '--porcelain').strip():
        print('dev repo has uncommitted changes; commit first', file=sys.stderr)
        return 1
    if subprocess.run([sys.executable, str(ROOT / 'scripts' / 'gate.py')], cwd=ROOT).returncode:
        print('gate failed; no release', file=sys.stderr)
        return 1
    files = product_files()
    problems = check(files)
    for problem in problems:
        print(problem, file=sys.stderr)
    if problems:
        return 1
    archive, checksum = build_zip(args.version, files)
    print(f'built {archive.name} ({len(files)} files) and {checksum.name}')
    if zip_gate(archive):
        print(f'the gate inside {archive.name} failed; no release', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
