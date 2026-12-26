#!/usr/bin/env python3
"""Update this vault to the latest NeoMyelin release: one command, the same steps every time.

    py -3 .brain/scripts/update.py              # python3 off Windows; run in the vault
    py -3 .brain/scripts/update.py --check      # only say whether a newer release is out
    py -3 .brain/scripts/update.py --zip <neomyelin-vX.Y.Z.zip>   # a release ZIP on disk, offline

The assistant runs it when the user asks to update NeoMyelin and reads its output to them.

1. Reads the version this vault runs (.brain/VERSION) and the latest release of
   config.RELEASE_REPO from GitHub's latest-release API (updates.fetch_latest), or the version in
   the --zip file's name. The same version: says so and stops. An older one: refused, never a
   downgrade. --check stops here and says whether a newer release is out. Nothing is written.
2. Downloads the release's `<zip>.sha256` and ZIP (only from ASSET_HOSTS over HTTPS, redirects
   included, with size caps and a deadline), or reads them from disk for --zip (the checksum
   file beside the ZIP), and checks the ZIP's SHA-256 against that file. Then, in memory, every
   entry: no absolute path, `..`, link, encrypted entry or name Windows cannot hold, all of it
   under one top folder `neomyelin-v<version>/`, a VERSION file there holding that version, at
   most MAX_ENTRIES entries and MAX_UNPACKED bytes unpacked, each entry read whole (its CRC).
   A failure stops the command with the reason before anything is unpacked; the vault is as it
   was, and importing the vault's scripts leaves no __pycache__ in it.
3. Unpacks the release into a new temporary folder outside the vault and runs its install.py as
   a separate process: `--vault <this vault>`, `--home` when given, nothing else (the installer
   repeats the first install's choices), UTF-8 forced. Never imported: this process has the
   vault's old modules loaded, and it imported everything it needs before the installer runs.
4. Prints the installer's report, the CHANGELOG.md sections after the old version up to the new
   one (newest first) and, when Codex is in the config's harnesses and a Codex hook file (the
   user-level one under the home, or the vault's own .codex/hooks.json) changed, that Codex skips
   a changed hook until the user approves it in /hooks. The temporary folder is removed.

An installer that fails (non-zero exit, a timeout, or a VERSION it did not record) is reported
with its exit code and error output; .brain/VERSION is put back to the old version, so the vault
is still offered the update, and the command exits 1. Every stop prints one line starting with
`update.py: stopped:` on stderr and exits 1.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True  # importing the vault's scripts must leave no __pycache__ in it

import argparse  # noqa: E402
import hashlib  # noqa: E402
import http.client  # noqa: E402
import io  # noqa: E402
import os  # noqa: E402
from pathlib import Path, PureWindowsPath  # noqa: E402
import re  # noqa: E402
import shutil  # noqa: E402
import stat  # noqa: E402
import subprocess  # noqa: E402
import tempfile  # noqa: E402
import time  # noqa: E402
import urllib.error  # noqa: E402
import urllib.parse  # noqa: E402
import urllib.request  # noqa: E402
import zipfile  # noqa: E402

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

# Everything this process needs from the vault, imported before the installer replaces it.
import config  # noqa: E402
import render_hooks  # noqa: E402
import updates  # noqa: E402

DOWNLOAD = f'https://github.com/{config.RELEASE_REPO}/releases/download/'
# The hosts a release asset download may touch, HTTPS only. Checked 2026-11-29: an asset URL
# github.com/<repo>/releases/download/<tag>/<name> answers 302 to
# release-assets.githubusercontent.com; objects.githubusercontent.com served assets before that.
# updates._GitHubOnly allows only the API host, which serves no asset bytes.
ASSET_HOSTS = frozenset({'github.com', 'release-assets.githubusercontent.com',
                         'objects.githubusercontent.com'})
ASSET_RE = re.compile(r'neomyelin-v(\d{1,9}\.\d{1,9}\.\d{1,9})\.zip', re.ASCII)
CHECKSUM_RE = re.compile(r'([0-9a-fA-F]{64}) [ *](.+)', re.ASCII)
SECTION_RE = re.compile(r'## \[(\d{1,9}\.\d{1,9}\.\d{1,9})\]', re.ASCII)
LINK_RE = re.compile(r'\[[^\]]+\]:\s*\S')  # a Markdown link definition under the last section
MAX_ZIP = 64 * 1024 * 1024        # bytes; the 1.5.0 ZIP is 1.9 MB
MAX_UNPACKED = 256 * 1024 * 1024  # bytes, all entries unpacked
MAX_ENTRIES = 20_000
MAX_CHECKSUM = 1024               # bytes; a sha256sum line is about 90
MAX_VERSION = 64                  # bytes of the release's VERSION file
CHUNK = 64 * 1024
TIMEOUT = 30                      # seconds per network operation
DEADLINE = 300                    # seconds for one download, all of it
INSTALL_LIMIT = 600               # seconds the installer may run
TEMP_PREFIX = 'neomyelin-update-'  # the temporary folder, in the system's temp folder
# Names Windows opens as a device, whatever the case or extension: the ports take 0-9 and the
# superscripts 1-3 (Microsoft, "Naming Files, Paths, and Namespaces").
WINDOWS_RESERVED = {'CON', 'PRN', 'AUX', 'NUL', 'CONIN$', 'CONOUT$',
                    *(f'{port}{digit}' for port in ('COM', 'LPT')
                      for digit in '0123456789\N{SUPERSCRIPT ONE}\N{SUPERSCRIPT TWO}\N{SUPERSCRIPT THREE}')}
WINDOWS_FORBIDDEN = set('<>:"|?*')


class Stop(Exception):
    """The update stops before the installer runs; the message is the reason, in plain words."""


def launcher() -> str:
    return 'py -3' if os.name == 'nt' else 'python3'


def asset_name(version: str) -> str:
    """The release ZIP's name, as release.py's build_zip writes it."""
    return f'neomyelin-v{version}.zip'


def top_folder(version: str) -> str:
    """The one folder every entry of the release ZIP sits under."""
    return f'neomyelin-v{version}'


# ---------------------------------------------------------------------------------------------
# GitHub: the latest release and its two assets.

def latest_release() -> tuple[str, str]:
    """(version, tag) of config.RELEASE_REPO's latest release; Stop when GitHub gives none."""
    try:
        release, _etag = updates.fetch_latest(None)
    except updates.CheckError as exc:
        raise Stop(_no_release(exc.code)) from None
    if release is None:  # a 304, which only a request with an ETag can get
        raise Stop('GitHub answered without a release')
    return release['version'], release['url'][len(updates.PAGE):]


def _no_release(code: str) -> str:
    if code in ('network', 'timeout'):
        return 'could not reach GitHub to find the latest release (no network, or it timed out)'
    if code == 'http_404':
        return f'GitHub has no published release of {config.RELEASE_REPO}'
    if code in ('http_403', 'http_429'):
        return (f'GitHub refused the request ({code[5:]}), usually its hourly limit for requests '
                'without a login; try again in an hour')
    if code == 'redirect_off_github':
        return "GitHub's answer pointed away from GitHub"
    return f"GitHub's latest-release answer was not usable ({code})"


def check_asset_url(url: str) -> None:
    """Stop unless `url` is HTTPS on one of ASSET_HOSTS, with no login part and the usual port."""
    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port
    except ValueError:
        raise Stop('a download was sent to a malformed address') from None
    if (parts.scheme != 'https' or parts.hostname not in ASSET_HOSTS or parts.username
            or parts.password or port not in (None, 443)):
        raise Stop(f'a download was sent to {parts.scheme}://{parts.hostname}, which is not one of '
                   f"GitHub's release hosts over HTTPS ({', '.join(sorted(ASSET_HOSTS))})")


class _GitHubAssetsOnly(urllib.request.HTTPRedirectHandler):
    """Follows a redirect only to ASSET_HOSTS over HTTPS; anywhere else stops the download."""
    max_redirections = 5

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        check_asset_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _network_reason(exc: BaseException) -> str:
    reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
    if isinstance(reason, TimeoutError):
        return 'it timed out'
    return str(reason) or type(reason).__name__


def _socket(response):
    """The socket under an http.client response (its file's raw SocketIO), or None."""
    connection = getattr(getattr(getattr(response, 'fp', None), 'raw', None), '_sock', None)
    return connection if callable(getattr(connection, 'settimeout', None)) else None


def download(url: str, limit: int) -> bytes:
    """The bytes at `url`, at most `limit` of them, within DEADLINE seconds; Stop otherwise."""
    check_asset_url(url)
    name = url.rsplit('/', 1)[-1]
    request = urllib.request.Request(url, headers={'User-Agent': 'neomyelin-update',
                                                   'Accept': 'application/octet-stream'})
    deadline = time.monotonic() + DEADLINE
    late = Stop(f'downloading {name} took longer than {DEADLINE} seconds')
    chunks, total = [], 0
    try:
        with urllib.request.build_opener(_GitHubAssetsOnly()).open(
                request, timeout=max(0.1, min(TIMEOUT, DEADLINE))) as response:
            declared = (response.headers.get('Content-Length') or '').strip()
            if declared.isdigit() and int(declared) > limit:
                raise Stop(f'{name} is {int(declared)} bytes, more than the {limit} a release may have')
            # A trickle of a byte at a time never lets a socket timeout fire, and read(CHUNK) waits
            # for the whole chunk: read1 returns what has arrived, the socket waits at most the
            # time left, and the deadline is checked between reads.
            read = getattr(response, 'read1', response.read)
            connection = _socket(response)
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise late
                capped = False  # the socket waits only the time left, so its timeout is the deadline
                if connection is not None:
                    # The end of the body closes the socket (http.client): nothing left to wait on.
                    try:
                        if getattr(response, 'isclosed', lambda: False)():
                            connection = None
                        else:
                            connection.settimeout(min(TIMEOUT, left))
                            capped = left < TIMEOUT
                    except OSError:
                        connection = None
                try:
                    chunk = read(CHUNK)
                except TimeoutError:
                    # A timer can fire a few ms before the clock reads the deadline (Windows, under
                    # load: the gate saw "it timed out" once, 2026-11-29), so a capped wait counts.
                    if capped or time.monotonic() >= deadline:
                        raise late from None
                    raise
                if not chunk:
                    break
                total += len(chunk)
                if total > limit:
                    raise Stop(f'{name} is more than the {limit} bytes a release may have')
                chunks.append(chunk)
            if time.monotonic() > deadline:
                raise late
    except Stop:
        raise
    except urllib.error.HTTPError as exc:
        try:
            if exc.code == 404:
                raise Stop(f'the release has no {name} (GitHub answered 404 Not Found)') from None
            raise Stop(f'GitHub answered HTTP {exc.code} for {name}') from None
        finally:
            exc.close()
    except (OSError, ValueError, http.client.HTTPException) as exc:
        raise Stop(f'could not download {name}: {_network_reason(exc)}') from None
    return b''.join(chunks)


def read_local(path: Path, limit: int, missing: str) -> bytes:
    """A release file from disk, at most `limit` bytes; Stop with `missing` when it is absent."""
    try:
        size = path.stat().st_size
        if not path.is_file():
            raise Stop(f'{path} is not a file')
        if size > limit:
            raise Stop(f'{path.name} is {size} bytes, more than the {limit} a release may have')
        with path.open('rb') as handle:
            data = handle.read(limit + 1)
    except FileNotFoundError:
        raise Stop(missing) from None
    except OSError as exc:
        raise Stop(f'cannot read {path}: {exc.strerror or exc}') from None
    if len(data) > limit:
        raise Stop(f'{path.name} is more than the {limit} bytes a release may have')
    return data


# ---------------------------------------------------------------------------------------------
# The checks: checksum first, then every entry of the archive, all before anything is unpacked.

def expected_digest(checksum: bytes, name: str) -> str:
    """The SHA-256 a `sha256sum` line names for `name`; Stop when the file is anything else."""
    try:
        lines = checksum.decode('ascii').strip().splitlines()
    except UnicodeDecodeError:
        lines = []
    match = CHECKSUM_RE.fullmatch(lines[0].strip()) if len(lines) == 1 else None
    if not match:
        raise Stop(f'{name}.sha256 is not a checksum line ("<64 hex digits>  {name}")')
    if match[2] != name:
        raise Stop(f'{name}.sha256 is the checksum of {match[2][:80]!r}, not of {name}')
    return match[1].lower()


def verify_checksum(data: bytes, checksum: bytes, name: str) -> str:
    """The ZIP's SHA-256 when it is the one its checksum file names; Stop otherwise."""
    expected = expected_digest(checksum, name)
    actual = hashlib.sha256(data).hexdigest()
    if actual != expected:
        raise Stop(f'the SHA-256 of {name} is {actual}, but {name}.sha256 says {expected}: '
                   'the file is damaged or is not the release')
    return actual


def windows_device(part: str) -> bool:
    """True when Windows would open a device for this name: the text before the first dot,
    trailing spaces (a no-break space too) dropped, is a reserved name in any case."""
    return part.split('.', 1)[0].rstrip().upper() in WINDOWS_RESERVED


def entry_parts(name: str) -> tuple[str, ...]:
    """The path parts of one archive entry name; Stop when it could land outside its folder or
    cannot be written on Windows."""
    shown = repr(name[:120])
    if not name or '\x00' in name:
        raise Stop('an entry of the archive has no usable name')
    if '\\' in name:
        raise Stop(f'the entry {shown} uses a backslash; a release names its paths with /')
    windows = PureWindowsPath(name)
    if name.startswith('/') or windows.drive or windows.is_absolute():
        raise Stop(f'the entry {shown} has an absolute path')
    parts = tuple((name[:-1] if name.endswith('/') else name).split('/'))
    if '..' in parts:
        raise Stop(f'the entry {shown} climbs out of its folder with ..')
    if any(part in ('', '.') for part in parts):
        raise Stop(f'the entry {shown} has an empty or "." path part')
    for part in parts:
        if (any(char in WINDOWS_FORBIDDEN or ord(char) < 32 for char in part)
                or part != part.rstrip(' .') or windows_device(part)):
            raise Stop(f'the entry {shown} has a name Windows cannot hold ({part[:40]!r})')
    return parts


def _read_whole(bundle: zipfile.ZipFile, info: zipfile.ZipInfo) -> int:
    """Reads one entry to its end, which checks its size and CRC; Stop when it is damaged."""
    total = 0
    try:
        with bundle.open(info) as source:
            while True:
                chunk = source.read(CHUNK)
                if not chunk:
                    break
                total += len(chunk)
    except (zipfile.BadZipFile, NotImplementedError, RuntimeError, EOFError, OSError, ValueError) as exc:
        raise Stop(f'the entry {info.filename[:120]!r} is damaged ({exc})') from None
    except Exception as exc:  # noqa: BLE001 - zlib.error and kin: a damaged entry, whatever its kind
        raise Stop(f'the entry {info.filename[:120]!r} is damaged ({exc})') from None
    return total


def open_archive(data: bytes) -> zipfile.ZipFile:
    try:
        return zipfile.ZipFile(io.BytesIO(data))
    except (zipfile.BadZipFile, zipfile.LargeZipFile, ValueError, OSError) as exc:
        raise Stop(f'the release file is not a usable ZIP ({exc})') from None


def check_archive(bundle: zipfile.ZipFile, version: str) -> list[tuple[zipfile.ZipInfo, tuple[str, ...]]]:
    """Every entry with its path parts, once all of them passed the checks; Stop at the first
    one that does not. Nothing is written."""
    top = top_folder(version)
    infos = bundle.infolist()
    if not infos:
        raise Stop('the archive is empty')
    if len(infos) > MAX_ENTRIES:
        raise Stop(f'the archive has {len(infos)} entries, more than the {MAX_ENTRIES} a release may have')
    plan, seen, files, folders, total = [], set(), set(), set(), 0
    for info in infos:
        parts = entry_parts(info.filename)
        shown = repr(info.filename[:120])
        if stat.S_ISLNK(info.external_attr >> 16):
            raise Stop(f'the entry {shown} is a link')
        if info.flag_bits & 0x1:
            raise Stop(f'the entry {shown} is encrypted')
        if parts[0] != top:
            raise Stop(f'the archive holds {parts[0][:60]!r}, not only the folder {top}/ that release '
                       f'{version} unpacks into')
        key = '/'.join(parts).casefold()  # Windows and macOS: names differing in case are one file
        if key in seen:
            raise Stop(f'the entry {shown} is in the archive twice')
        seen.add(key)
        if info.is_dir():
            folders.add(key)
        elif len(parts) == 1:
            raise Stop(f'{top} is a file in the archive, not the folder the release unpacks into')
        else:
            files.add(key)
            total += info.file_size
        folders.update('/'.join(parts[:depth]).casefold() for depth in range(1, len(parts)))
        if total > MAX_UNPACKED:
            raise Stop(f'unpacked, the archive would take more than the {MAX_UNPACKED} bytes a release may have')
        plan.append((info, parts))
    if files & folders:
        raise Stop(f'the archive has {sorted(files & folders)[0][:120]!r} as a file and as a folder')
    names = {info.filename: info for info, _parts in plan}
    for required in ('install.py', 'VERSION'):
        if f'{top}/{required}' not in names:
            raise Stop(f'the archive has no {top}/{required}')
    for info, _parts in plan:
        if not info.is_dir():
            _read_whole(bundle, info)
    recorded = names[f'{top}/VERSION']
    if recorded.file_size > MAX_VERSION:
        raise Stop(f'its VERSION file is {recorded.file_size} bytes, not a version number')
    text = bundle.read(recorded).decode('utf-8-sig', errors='replace').strip()
    if text != version:
        raise Stop(f'its VERSION file says {text[:40]!r}, not {version}')
    return plan


def unpack(bundle: zipfile.ZipFile, plan: list[tuple[zipfile.ZipInfo, tuple[str, ...]]], dest: Path) -> Path:
    """The checked entries written under `dest` (new files only); returns the release folder."""
    root = dest.resolve()
    root.mkdir(parents=True, exist_ok=True)
    for info, parts in plan:
        target = root.joinpath(*parts)
        if os.path.commonpath([str(root), str(target.resolve())]) != str(root):
            raise Stop(f'the entry {info.filename[:120]!r} would land outside the temporary folder')
        try:
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with bundle.open(info) as source, target.open('xb') as out:
                shutil.copyfileobj(source, out, CHUNK)
        except OSError as exc:
            raise Stop(f'cannot unpack {info.filename[:120]!r} into {root}: {exc.strerror or exc}') from None
    return root / plan[0][1][0]


# ---------------------------------------------------------------------------------------------
# Around the installer: the temporary folder, the snapshots, the run, what changed.

def make_staging(vault: Path) -> Path:
    """A new, empty temporary folder outside the vault."""
    base = Path(tempfile.gettempdir()).resolve()
    if base == vault or vault in base.parents:
        raise Stop(f'the temporary folder {base} is inside the vault; point TMP/TEMP (TMPDIR off '
                   'Windows) at a folder outside it')
    try:
        return Path(tempfile.mkdtemp(prefix=TEMP_PREFIX)).resolve()
    except OSError as exc:
        raise Stop(f'cannot create a temporary folder in {base}: {exc.strerror or exc}') from None


def remove_staging(path: Path) -> bool:
    """Removes the temporary folder; a file held a moment (an antivirus scan) gets a few retries."""
    def writable(function, name, _error) -> None:
        try:
            os.chmod(name, stat.S_IWRITE)
            function(name)
        except OSError:
            pass

    handler = {'onexc': writable} if sys.version_info >= (3, 12) else {'onerror': writable}
    for attempt in range(10):
        try:
            shutil.rmtree(path, **handler)
        except OSError:
            pass
        if not os.path.lexists(path):
            return True
        time.sleep(0.2 * (attempt + 1))
    return False


def codex_hook_files(vault: Path, home: Path) -> list[Path]:
    """The Codex hook files a vault can use: the user-level one and the vault's own."""
    return [home / render_hooks.FILES['user']['codex'], vault / render_hooks.FILES['project']['codex']]


def snapshot(paths: list[Path]) -> dict[Path, bytes | None]:
    found = {}
    for path in paths:
        try:
            found[path] = path.read_bytes()
        except OSError:
            found[path] = None
    return found


def run_installer(install_py: Path, vault: Path, home: Path | None, automatic: bool = False) -> tuple[int | None, str, str]:
    """(exit code or None when it could not finish, its report, its error output)."""
    command = [sys.executable, str(install_py), '--vault', str(vault)]
    if home is not None:
        command += ['--home', str(home)]
    env = {**os.environ, 'PYTHONUTF8': '1', 'PYTHONIOENCODING': 'utf-8', 'PYTHONDONTWRITEBYTECODE': '1'}
    try:
        if automatic:
            env['NEOMYELIN_AUTO_INSTALL'] = '1'
        result = subprocess.run(command, cwd=install_py.parent, env=env, stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, encoding='utf-8', errors='replace',
                                timeout=INSTALL_LIMIT)
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout.decode('utf-8', 'replace') if isinstance(exc.stdout, bytes) else (exc.stdout or '')
        return None, out, f'the installer did not finish within {INSTALL_LIMIT} seconds and was stopped'
    except OSError as exc:
        return None, '', f'the installer could not be started: {exc}'
    return result.returncode, result.stdout, result.stderr


def put_back(path: Path, data: bytes) -> str | None:
    """`path` holds `data` again, written atomically when it changed. None when it does, else why
    it could not be written. Never raises an OSError."""
    try:
        if path.read_bytes() == data:
            return None
    except OSError:
        pass  # absent or unreadable: write it
    temporary = path.with_name(f'.{path.name}.update-tmp')
    try:
        temporary.write_bytes(data)
        temporary.replace(path)
    except OSError as exc:
        try:
            temporary.unlink()
        except OSError:
            pass
        return str(exc.strerror or exc)
    return None


def changes_between(changelog: str, old: str, new: str) -> list[str]:
    """The CHANGELOG.md sections of the versions after `old` up to `new`, newest first."""
    low, high = updates.parse_version(old), updates.parse_version(new)
    sections, current = [], None
    for line in changelog.splitlines():
        if line.startswith('## '):
            match = SECTION_RE.match(line)
            version = updates.parse_version(match[1]) if match else None
            current = [version, [line.rstrip()]] if version and low < version <= high else None
            if current:
                sections.append(current)
        elif current is not None and not LINK_RE.match(line):
            current[1].append(line.rstrip())
    sections.sort(key=lambda section: section[0], reverse=True)
    return ['\n'.join(lines).strip() for _version, lines in sections]


def codex_lines(cfg: dict, before: dict[Path, bytes | None], after: dict[Path, bytes | None]) -> list[str]:
    changed = [str(path) for path in before if before[path] != after.get(path)]
    if 'codex' not in cfg['harnesses'] or not changed:
        return []
    return [f"Codex: NeoMyelin's hooks changed in {', '.join(changed)}. Codex skips a changed hook "
            "without a word until it is approved: run /hooks in Codex once and approve NeoMyelin's hooks."]


# ---------------------------------------------------------------------------------------------

def _own_vault() -> Path | None:
    """The vault this copy of the script is installed in (<vault>/.brain/scripts/update.py), or
    None for a copy outside a vault (the development tree)."""
    brain = SCRIPT_DIR.parent
    return brain.parent if brain.name == '.brain' and (brain / 'config.json').is_file() else None


def _vault(given: Path | None) -> tuple[Path, dict]:
    """The vault to update: --vault, else the one this script is installed in, else the config's.
    A vault that was copied or moved still names its old path in .brain/config.json (install.py
    rewrites it), so the script's own place wins over that path: a copy's script updated the
    original once, and a moved vault's pointed at a folder that was gone (verified 2026-11-29)."""
    given = given if given is not None else _own_vault()
    try:
        if given is not None:
            vault = given.expanduser().resolve()
            cfg = config.load(vault / '.brain' / 'config.json')
        else:
            cfg = config.load()
            vault = config.vault_path(cfg)
    except config.ConfigError as exc:
        raise Stop(str(exc)) from None
    if not (vault / '.brain').is_dir():
        raise Stop(f'{vault} has no .brain folder, so it is not a NeoMyelin vault; '
                   'pass --vault <the vault folder>')
    named = config.vault_path(cfg)
    if os.path.normcase(str(named)) != os.path.normcase(str(vault)):
        print(f'note: {vault} was copied or moved here (its .brain/config.json still names {named}); '
              'this folder is the one updated, and the installer writes its new path into the config.')
    return vault, cfg


def update(args: argparse.Namespace, latest, fetch) -> int:
    vault, cfg = _vault(args.vault)
    if args.check:
        return _run(args, latest, fetch, vault, cfg)
    # A crash releases the lock too. Never leave a file behind on a refused update.
    try:
        if os.name == 'nt':
            descriptor = os.open(vault / '.brain' / 'update.lock',
                                 os.O_CREAT | os.O_EXCL | os.O_TEMPORARY | os.O_WRONLY)
        else:
            import fcntl
            descriptor = os.open(vault / '.brain', os.O_RDONLY)
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                os.close(descriptor)
                raise
    except (FileExistsError, BlockingIOError):
        raise Stop('another update is already running for this vault') from None
    except OSError as exc:
        raise Stop(f'cannot lock this vault for updating: {exc}') from None
    try:
        return _run(args, latest, fetch, vault, cfg)
    finally:
        os.close(descriptor)


def _run(args: argparse.Namespace, latest, fetch, vault: Path, cfg: dict) -> int:
    home = args.home.expanduser().resolve() if args.home else None
    installed = updates.installed_version(vault)
    if installed is None:
        raise Stop(f'{updates.version_path(vault)} records no release version, so update.py cannot '
                   'tell whether a release is newer; install a release once by its INSTALL.md')
    local = args.zip.expanduser().resolve() if args.zip else None
    if local is not None:
        match = ASSET_RE.fullmatch(local.name)
        if not match:
            raise Stop(f'{local.name} is not named like a release ZIP (neomyelin-v<x.y.z>.zip)')
        if not local.is_file():
            raise Stop(f'{local} does not exist')
        version, tag, source = match[1], '', f'the release ZIP {local}'
    else:
        version, tag = latest()
        source = f'the latest release of {config.RELEASE_REPO}'
    old, new = updates.parse_version(installed), updates.parse_version(version)
    if new == old:
        print(f'up to date: this vault runs NeoMyelin {installed}, the version of {source}; nothing was changed.')
        return 0
    if new < old:
        if args.check:
            print(f'no newer release: this vault runs NeoMyelin {installed}, {source} is {version}; '
                  'nothing was changed.')
            return 0
        raise Stop(f'{source} is NeoMyelin {version}, older than the {installed} this vault runs, '
                   'and update.py never goes back a version')
    if args.check:
        again = (f' --zip "{local}"' if local is not None else '') + (f' --home "{home}"' if home else '')
        print(f'update available: NeoMyelin {version} (this vault runs {installed}). Run '
              f'`{launcher()} .brain/scripts/update.py{again}` in the vault to install it; nothing was changed.')
        return 0

    name = asset_name(version)
    if local is not None:
        checksum_path = local.with_name(name + '.sha256')
        checksum = read_local(checksum_path, MAX_CHECKSUM,
                              f'{checksum_path} is missing; a release ZIP is checked against the .sha256 '
                              'file published beside it')
        data = read_local(local, MAX_ZIP, f'{local} does not exist')
        got = f'read {local}'
    else:
        checksum = fetch(f'{DOWNLOAD}{tag}/{name}.sha256', MAX_CHECKSUM)
        data = fetch(f'{DOWNLOAD}{tag}/{name}', MAX_ZIP)
        got = f'downloaded {name} ({len(data)} bytes) from GitHub'
    digest = verify_checksum(data, checksum, name)
    with open_archive(data) as bundle:
        plan = check_archive(bundle, version)
        hook_files = codex_hook_files(vault, home or Path.home())
        record = updates.version_path(vault)
        try:
            recorded = record.read_bytes()
        except OSError as exc:
            raise Stop(f'cannot read {record}: {exc.strerror or exc}') from None
        staging = make_staging(vault)
        kept = f'the temporary folder {staging} could not be removed; delete it by hand'
        leftover = f'note: {kept}.'
        # From the installer's start until it is known to have recorded the new version, every way
        # out (it failed, Ctrl-C, an exception) puts the old .brain/VERSION back before anything
        # else, the temporary folder's removal and its retries included.
        unsettled, problem = False, None
        try:
            folder = unpack(bundle, plan, staging / 'release')
            try:
                changelog = (folder / 'CHANGELOG.md').read_text(encoding='utf-8', errors='replace')
            except OSError:
                changelog = ''
            print(f'NeoMyelin {installed} -> {version}: {got}; SHA-256 {digest} matches {name}.sha256, '
                  'and every entry passed the checks.')
            before = snapshot(hook_files)
            unsettled = True
            if args.automatic:
                code, report, errors = run_installer(folder / 'install.py', vault, home, True)
            else:
                code, report, errors = run_installer(folder / 'install.py', vault, home)
            after = snapshot(hook_files)
            now = updates.installed_version(vault)
            failed = code != 0 or now != version
            if failed:
                problem = put_back(record, recorded)
            unsettled = False  # VERSION is settled: the new one, or the old one put back (or why not)
        except Stop as exc:  # the installer never ran: the vault is as it was
            if not remove_staging(staging):
                raise Stop(f'{exc}; {kept}') from None
            raise
        except BaseException:
            if unsettled:
                problem = put_back(record, recorded)
                if problem is not None:
                    print(f'update.py: .brain/VERSION could not be put back to {installed} ({problem}); write '
                          f'{installed} into {record} so this vault is offered the update again.', file=sys.stderr)
            if not remove_staging(staging):
                print(leftover, file=sys.stderr)
            raise
    removed = remove_staging(staging)
    print('Installer report:')
    print(report.rstrip() or '(the installer printed nothing)')
    notes = [] if removed else [leftover]
    if failed:
        why = (f'exit {code}' if code not in (0, None) else 'it did not finish' if code is None
               else f'it exited 0 but .brain/VERSION reads {now or "nothing"}, not {version}')
        if problem is None:
            state = f'.brain/VERSION still says {installed}, so this vault is offered the update again'
        else:
            reads = updates.installed_version(vault)
            state = (f'.brain/VERSION could not be put back to {installed} ({problem}) and reads '
                     f'{reads or "nothing usable"}; write {installed} into {record} so this vault is offered '
                     'the update again')
        print(f'update.py: the installer failed ({why}); {state}. Files it wrote before it stopped stay; '
              'run update.py again once the error below is fixed.', file=sys.stderr)
        print('Installer error output:', file=sys.stderr)
        print(errors.rstrip() or '(none)', file=sys.stderr)
        for line in codex_lines(cfg, before, after) + notes:
            print(line, file=sys.stderr)
        return 1
    if errors.strip():
        print('Installer warnings:')
        print(errors.rstrip())
    sections = changes_between(changelog, installed, version)
    if sections:
        print(f'What changed since {installed} (CHANGELOG.md, newest first):')
        print('\n\n'.join(sections))
    else:
        print(f"What changed: the release's CHANGELOG.md has no section after {installed}.")
    for line in codex_lines(cfg, before, after) + notes:
        print(line)
    print(f'updated: this vault now runs NeoMyelin {version} (was {installed}). '
          'A new session loads the new instructions.')
    return 0


def main(argv: list[str] | None = None, *, latest=None, fetch=None, automatic=False) -> int:
    """`latest` () -> (version, tag) and `fetch` (url, limit) -> bytes replace the network (tests)."""
    config.force_utf8()
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--check', action='store_true',
                        help='Only say whether a newer release is out; write nothing.')
    parser.add_argument('--zip', type=Path, default=None,
                        help='A release ZIP on disk (neomyelin-v<x.y.z>.zip) instead of the download; '
                             'its .sha256 file must sit beside it.')
    parser.add_argument('--vault', type=Path, default=None,
                        help='The vault; default: the one in .brain/config.json.')
    parser.add_argument('--home', type=Path, default=None,
                        help="Passed to the installer: replaces the user's home for every harness file.")
    args = parser.parse_args(argv)
    args.automatic = automatic
    try:
        return update(args, latest or latest_release, fetch or download)
    except Stop as exc:
        print(f'update.py: stopped: {exc}. Nothing in the vault was changed.', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
