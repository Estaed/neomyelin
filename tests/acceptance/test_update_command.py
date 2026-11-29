"""Acceptance tests for update.py (Task-33), written by an independent test author, not the code's author.

The update command replaces a vault's NeoMyelin with the next release and runs that release's
installer, a path that can lose data, so these tests are kept apart from the code (AGENTS.md ->
Constraints). They run what a user's assistant runs in the vault,
`<python> .brain/scripts/update.py [--check] --zip <neomyelin-vX.Y.Z.zip> --home <H>`, on a
throwaway vault installed from an "old" copy of the product (VERSION 1.5.0), and judge only by
the command's output, its exit code and the files it leaves.

The release ZIPs are built here in release.py's build_zip shape (one top folder
neomyelin-v<x.y.z>/, a VERSION file in it, `<zip>.sha256` beside it in sha256sum form);
release.py is never imported (it does not ship). No test reaches the network: the command gets a
local ZIP, and the network cases run the vault's own update.main in a driver process whose urllib
opener refuses every request. As guards, every subprocess also gets a dead proxy, a stand-in home
and a temp folder of its own, which must hold no `neomyelin-update-*` folder afterwards.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

from test_install import ROOT, fake_cli

OLD, NEW = "1.5.0", "1.6.0"
NAMES = {"user_name": "Sam", "assistant_name": "Echo", "language": "English"}
PRODUCT_DIRS = ("brain", "engine", "templates", "skills")
PRODUCT_FILES = ("install.py", "uninstall.py")
TEMP_PREFIX = "neomyelin-update-"
STOPPED = "update.py: stopped:"
UNCHANGED = "Nothing in the vault was changed."
DEAD_PROXY = "http://127.0.0.1:9"

CHANGELOG = """# Changelog

Every release, newest first.

## [Unreleased]

- marker-unreleased: not released yet.

## [1.6.0] - 2026-11-30

### Added

- marker-1.6.0: the update command.

## [1.5.1] - 2026-11-20

### Fixed

- marker-1.5.1: a fix between the two releases.

## [1.5.0] - 2026-11-10

- marker-1.5.0: the release the vault runs.

## [1.4.0] - 2026-10-01

- marker-1.4.0: an older release.

[1.6.0]: https://example.invalid/releases/tag/v1.6.0
"""

# The network cases: the vault's update.main with `latest` and `fetch` as the interface allows, and
# urllib's opener replaced so any request ends as a refused or timed-out connection, never a call.
DRIVER = '''import json
import sys
import urllib.error
import urllib.request

sys.dont_write_bytecode = True
scripts, latest, fetch_mode, failure = sys.argv[1:5]
args = sys.argv[5:]
sys.path.insert(0, scripts)
requests = []


def no_network(self, request, *rest, **options):
    requests.append(getattr(request, "full_url", str(request)))
    if failure == "timeout":
        raise urllib.error.URLError(TimeoutError("timed out"))
    raise urllib.error.URLError(ConnectionRefusedError("connection refused"))


urllib.request.OpenerDirector.open = no_network
import update  # noqa: E402

if latest == "caps":
    print(json.dumps({"zip": update.MAX_ZIP, "unpacked": update.MAX_UNPACKED}))
    sys.exit(0)
options = {}
if latest != "-":
    options["latest"] = lambda: (latest, "v" + latest)
if fetch_mode == "refuse":
    def fetch(url, limit):
        requests.append(url)
        raise AssertionError("fetched " + url)
    options["fetch"] = fetch
try:
    code = update.main(args, **options)
except SystemExit as stop:
    code = stop.code
sys.stderr.write("DRIVER-REQUESTS " + json.dumps(requests) + chr(10))
sys.exit(code if isinstance(code, int) else 1)
'''

# A stand-in install.py inside a release ZIP: the pieces below are joined into its source.
PROBE_HEAD = '''import json
import os
import sys
from pathlib import Path

args = sys.argv[1:]
vault = Path(args[args.index("--vault") + 1])
home = Path(args[args.index("--home") + 1]) if "--home" in args else None
'''
RECORD = '''(home / "probe-record.json").write_text(json.dumps({
    "argv": sys.argv, "executable": sys.executable, "name": __name__, "pid": os.getpid(),
    "utf8_mode": sys.flags.utf8_mode, "stdout": sys.stdout.encoding,
    "update_loaded": "update" in sys.modules,
}), encoding="utf-8")
'''
REPORT = 'print("probe installer: report line")\n'
WRITE_VERSION = '(vault / ".brain" / "VERSION").write_text("1.6.0" + chr(10), encoding="utf-8")\n'
BREAK_VAULT_SCRIPTS = '''for script in (vault / ".brain" / "scripts").glob("*.py"):
    script.write_text('raise SystemExit("imported after the installer ran")' + chr(10), encoding="utf-8")
'''
CODEX_HOOKS = {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "echo changed-by-the-new-release"}]}]}}
CHANGE_HOME_CODEX = f'''codex = home / ".codex" / "hooks.json"
codex.parent.mkdir(parents=True, exist_ok=True)
codex.write_text({json.dumps(json.dumps(CODEX_HOOKS))}, encoding="utf-8")
'''
CHANGE_VAULT_CODEX = f'''codex = vault / ".codex" / "hooks.json"
codex.parent.mkdir(parents=True, exist_ok=True)
codex.write_text({json.dumps(json.dumps(CODEX_HOOKS))}, encoding="utf-8")
'''
FAIL = 'print("probe-boom: the new installer broke", file=sys.stderr)\nsys.exit(3)\n'


def probe(*pieces: str) -> str:
    return PROBE_HEAD + "".join(pieces)


BASE: Path
TMP: Path
ENV: dict[str, str]
OLD_TREE: Path
CAPS: dict[str, int]
SHIMMED_OK: bool
_HOLDER: tempfile.TemporaryDirectory


def setUpModule():
    global BASE, TMP, ENV, OLD_TREE, CAPS, SHIMMED_OK, _HOLDER
    _HOLDER = tempfile.TemporaryDirectory(prefix="nm-update-accept-")
    BASE = Path(_HOLDER.name).resolve()
    TMP = BASE / "tmp"
    TMP.mkdir()
    not_home = BASE / "not-the-home"
    not_home.mkdir()

    # Stand-in harness commands: install registers Codex hooks only when `codex` is on PATH.
    stand_in = BASE / "stand_in_cli.py"
    stand_in.write_text("import sys\nsys.exit(0)\n", encoding="utf-8")
    bin_dir = BASE / "bin"
    for name in ("claude", "codex"):
        fake_cli(bin_dir, name, stand_in)
    # Windows: Codex hooks need a vault path without whitespace (render_hooks.Unsupported).
    SHIMMED_OK = not (os.name == "nt" and re.search(r"\s", str(BASE)))

    # Inherited bytecode or config settings would hide what the command does on its own.
    env = {k: v for k, v in os.environ.items()
           if k.upper() not in ("PYTHONDONTWRITEBYTECODE", "NEOMYELIN_CONFIG", "NO_PROXY")}
    env.update(PYTHONUTF8="1", PYTHONIOENCODING="utf-8", PATH=str(bin_dir) + os.pathsep + env.get("PATH", ""),
               TMP=str(TMP), TEMP=str(TMP), TMPDIR=str(TMP), HOME=str(not_home), USERPROFILE=str(not_home),
               HTTP_PROXY=DEAD_PROXY, HTTPS_PROXY=DEAD_PROXY)
    if os.name != "nt":
        env.update(http_proxy=DEAD_PROXY, https_proxy=DEAD_PROXY)
        env.pop("no_proxy", None)
    ENV = env

    # The "old" release: today's product files with VERSION 1.5.0, as a 1.5.0 ZIP unpacks.
    OLD_TREE = BASE / "old" / f"neomyelin-v{OLD}"
    for folder in PRODUCT_DIRS:
        shutil.copytree(ROOT / folder, OLD_TREE / folder, ignore=shutil.ignore_patterns("__pycache__", ".state"))
    for name in PRODUCT_FILES:
        shutil.copy2(ROOT / name, OLD_TREE / name)
    (OLD_TREE / "CHANGELOG.md").write_text(CHANGELOG, encoding="utf-8")
    (OLD_TREE / "VERSION").write_text(OLD + "\n", encoding="utf-8")

    (BASE / "driver.py").write_text(DRIVER, encoding="utf-8")
    caps = py(BASE / "driver.py", OLD_TREE / "brain" / "scripts", "caps", "-", "-")
    if caps.returncode != 0:
        raise AssertionError(f"reading update.py's caps failed:\n{caps.stdout}\n{caps.stderr}")
    CAPS = json.loads(caps.stdout)


def tearDownModule():
    _HOLDER.cleanup()


def py(*args, cwd: Path = ROOT, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, *map(str, args)], cwd=cwd, env=env or ENV, capture_output=True,
                          text=True, encoding="utf-8", errors="replace", timeout=900)


def installed_vault(name: str, harnesses: tuple[str, ...] = ("claude", "codex")) -> tuple[Path, Path]:
    """A new vault and home with the old release installed, as the user has them before updating."""
    root = BASE / name
    vault, home = root / "vault", root / "home"
    made = py(ROOT / "scripts" / "make_test_vault.py", vault)
    if made.returncode != 0:
        raise AssertionError(f"make_test_vault failed:\n{made.stdout}\n{made.stderr}")
    home.mkdir(parents=True)
    config = root / "config.json"
    config.write_text(json.dumps({**NAMES, "harnesses": list(harnesses)}), encoding="utf-8")
    res = py(OLD_TREE / "install.py", "--vault", vault, "--config", config, "--home", home)
    if res.returncode != 0:
        raise AssertionError(f"installing the old release failed:\n{res.stdout}\n{res.stderr}")
    if version_of(vault) != OLD:
        raise AssertionError(f"the old install recorded {version_of(vault)!r}, not {OLD}")
    return vault, home


def version_of(vault: Path) -> str | None:
    record = vault / ".brain" / "VERSION"
    return record.read_text(encoding="utf-8").strip() if record.is_file() else None


def product_entries() -> list[tuple[str, Path]]:
    entries = []
    for folder in PRODUCT_DIRS:
        for path in sorted((ROOT / folder).rglob("*")):
            rel = path.relative_to(ROOT)
            if path.is_file() and "__pycache__" not in rel.parts and ".state" not in rel.parts:
                entries.append((rel.as_posix(), path))
    entries += [(name, ROOT / name) for name in PRODUCT_FILES]
    return entries


def checksum_line(archive: Path, star: bool = False, upper: bool = False) -> str:
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    return f"{digest.upper() if upper else digest} {'*' if star else ' '}{archive.name}\n"


def release_zip(folder: Path, version: str = NEW, *, product: bool = False, install: str | None = None,
                top: str | None = None, version_text: str | None = "", changelog: str = CHANGELOG,
                extra: tuple = (), checksum: str | bool = True) -> Path:
    """A release ZIP in build_zip's shape, with one deliberate defect when a test asks for one.

    product: today's product files (a real installer); install: a stand-in install.py instead.
    version_text "" writes `<version>\\n`, None writes no VERSION. extra: (ZipInfo or name, bytes).
    checksum: True writes the right sha256sum line, False none, a str that text.
    """
    folder.mkdir(parents=True, exist_ok=True)
    archive = folder / f"neomyelin-v{version}.zip"
    top = top or f"neomyelin-v{version}"
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as bundle:
        if product:
            for rel, path in product_entries():
                bundle.write(path, f"{top}/{rel}")
        if install is not None:
            bundle.writestr(f"{top}/install.py", install)
        bundle.writestr(f"{top}/CHANGELOG.md", changelog)
        for info, data in extra:
            bundle.writestr(info, data)
        if version_text is not None:
            bundle.writestr(f"{top}/VERSION", version_text or version + "\n")
    if checksum is True:
        checksum = checksum_line(archive)
    if checksum:
        archive.with_name(archive.name + ".sha256").write_text(checksum, encoding="utf-8", newline="\n")
    return archive


def update(vault: Path, home: Path, *args, env: dict | None = None) -> subprocess.CompletedProcess:
    """The command as the user's assistant runs it: from the vault, the vault's own copy."""
    return py(vault / ".brain" / "scripts" / "update.py", *args, "--home", home, cwd=vault, env=env)


def driver(vault: Path, home: Path, latest: str, fetch: str, failure: str, *args) -> subprocess.CompletedProcess:
    return py(BASE / "driver.py", vault / ".brain" / "scripts", latest, fetch, failure, *args, "--home", home,
              cwd=vault)


def driver_requests(res: subprocess.CompletedProcess) -> list[str]:
    for line in res.stderr.splitlines():
        if line.startswith("DRIVER-REQUESTS "):
            return json.loads(line[len("DRIVER-REQUESTS "):])
    raise AssertionError(f"the driver did not finish:\n{res.stdout}\n{res.stderr}")


def state(*dirs: Path) -> dict[str, str]:
    """Every file's bytes and every folder and link under `dirs`, nothing left out (__pycache__ shows)."""
    out = {}
    for base in dirs:
        if not base.exists():
            continue
        for path in sorted(base.rglob("*")):
            if path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction()):
                out[str(path)] = "link:" + os.readlink(path)
            elif path.is_dir():
                out[str(path)] = "dir"
            else:
                out[str(path)] = hashlib.sha256(path.read_bytes()).hexdigest()
    return out


def pycache(vault: Path) -> list[str]:
    return sorted(str(p) for p in vault.rglob("__pycache__"))


def temp_left() -> list[str]:
    return sorted(p.name for p in TMP.iterdir() if p.name.startswith(TEMP_PREFIX))


def hooks_lines(res: subprocess.CompletedProcess) -> list[str]:
    return [line for line in (res.stdout + res.stderr).splitlines() if "/hooks" in line]


def names(text: str, path: Path) -> bool:
    """`text` names `path`, written with the platform's separators or with forward slashes."""
    return any(form in text for form in (str(path), path.as_posix()))


def note_lines(res: subprocess.CompletedProcess) -> list[str]:
    return [line for line in (res.stdout + res.stderr).splitlines() if line.startswith("note:")]


def output(res: subprocess.CompletedProcess) -> str:
    return f"exit {res.returncode}\n--- stdout\n{res.stdout}\n--- stderr\n{res.stderr}"


class NothingWrittenCase(unittest.TestCase):
    """One vault on the old release shared by tests that must leave it, its home and temp as they were."""

    harnesses: tuple[str, ...] = ("claude", "codex")

    @classmethod
    def setUpClass(cls):
        cls.vault, cls.home = installed_vault(cls.__name__, cls.harnesses)

    def setUp(self):
        self.before = state(self.vault, self.home)
        self.pycache_before = pycache(self.vault)
        self.zips = BASE / "zips" / self.id().rsplit(".", 1)[-1]

    def assert_nothing_written(self, res: subprocess.CompletedProcess) -> None:
        self.assertEqual(pycache(self.vault), self.pycache_before,
                         "running the vault's scripts left __pycache__ in the vault\n" + output(res))
        self.assertEqual(state(self.vault, self.home), self.before,
                         "the vault or the home changed\n" + output(res))
        self.assertEqual(version_of(self.vault), OLD, output(res))
        self.assertEqual(temp_left(), [], "a temporary folder was left behind\n" + output(res))
        self.assertNotIn("updated:", res.stdout, output(res))

    def assert_stopped(self, res: subprocess.CompletedProcess, reason: str) -> None:
        self.assertEqual(res.returncode, 1, output(res))
        self.assertIn(STOPPED, res.stderr, output(res))
        self.assertIn(reason, res.stderr, output(res))
        self.assertIn(UNCHANGED, res.stderr, output(res))
        self.assertNotIn("Installer report:", res.stdout, output(res))
        self.assert_nothing_written(res)


class VersionDecisions(NothingWrittenCase):
    """Criterion 1: the latest release already runs, an older one, and --check, all writing nothing."""

    def test_the_release_the_vault_runs_is_reported_up_to_date(self):
        archive = release_zip(self.zips, OLD, install=probe(WRITE_VERSION, FAIL))
        res = update(self.vault, self.home, "--zip", archive)
        self.assertEqual(res.returncode, 0, output(res))
        self.assertIn(f"up to date: this vault runs NeoMyelin {OLD}", res.stdout, output(res))
        self.assertIn("nothing was changed", res.stdout, output(res))
        self.assert_nothing_written(res)

    def test_an_older_release_is_refused(self):
        archive = release_zip(self.zips, "1.4.9", install=probe(WRITE_VERSION))
        res = update(self.vault, self.home, "--zip", archive)
        self.assert_stopped(res, "never goes back a version")

    def test_check_names_a_newer_release_and_writes_nothing(self):
        archive = release_zip(self.zips, NEW, install=probe(WRITE_VERSION))
        res = update(self.vault, self.home, "--check", "--zip", archive)
        self.assertEqual(res.returncode, 0, output(res))
        self.assertIn(f"update available: NeoMyelin {NEW} (this vault runs {OLD})", res.stdout, output(res))
        self.assertNotIn("Installer report:", res.stdout, output(res))
        self.assert_nothing_written(res)

    def test_check_names_a_follow_up_command_that_keeps_the_home(self):
        # The assistant runs the command --check names next; without --home that run would write
        # into the real home instead of the one this check was given.
        archive = release_zip(self.zips, NEW, install=probe(WRITE_VERSION))
        res = update(self.vault, self.home, "--check", "--zip", archive)
        self.assertEqual(res.returncode, 0, output(res))
        follow_up = res.stdout[res.stdout.index("update available:"):]
        self.assertIn("--home", follow_up, output(res))
        self.assertTrue(names(follow_up, self.home), "the follow-up command does not name this home\n" + output(res))
        self.assert_nothing_written(res)

    def test_check_with_no_newer_release_says_so(self):
        # The same version: up to date; an older one: no newer release. Either way no update offered.
        for version, answer in ((OLD, f"up to date: this vault runs NeoMyelin {OLD}"), ("1.4.9", "no newer release")):
            with self.subTest(version=version):
                archive = release_zip(self.zips / version, version, install=probe(WRITE_VERSION))
                res = update(self.vault, self.home, "--check", "--zip", archive)
                self.assertEqual(res.returncode, 0, output(res))
                self.assertIn(answer, res.stdout, output(res))
                self.assertNotIn("update available", res.stdout, output(res))
                self.assert_nothing_written(res)

    def test_check_against_github_downloads_nothing(self):
        res = driver(self.vault, self.home, NEW, "refuse", "refused", "--check")
        self.assertEqual(res.returncode, 0, output(res))
        self.assertIn(f"update available: NeoMyelin {NEW} (this vault runs {OLD})", res.stdout, output(res))
        self.assertEqual(driver_requests(res), [], output(res))
        self.assert_nothing_written(res)

    def test_the_latest_release_on_github_already_running_is_up_to_date(self):
        res = driver(self.vault, self.home, OLD, "refuse", "refused")
        self.assertEqual(res.returncode, 0, output(res))
        self.assertIn(f"up to date: this vault runs NeoMyelin {OLD}", res.stdout, output(res))
        self.assertEqual(driver_requests(res), [], output(res))
        self.assert_nothing_written(res)


class ArchiveChecks(NothingWrittenCase):
    """Criteria 2 and 5: a local ZIP goes through every check; each defect stops it, nothing written."""

    def bad_zip(self, **defect) -> Path:
        return release_zip(self.zips, NEW, install=probe(WRITE_VERSION, REPORT), **defect)

    def test_a_sha256_mismatch_stops(self):
        archive = self.bad_zip(checksum=f"{'0' * 64}  neomyelin-v{NEW}.zip\n")
        self.assert_stopped(update(self.vault, self.home, "--zip", archive), "SHA-256 of")

    def test_a_missing_checksum_file_stops(self):
        archive = self.bad_zip(checksum=False)
        self.assertFalse(archive.with_name(archive.name + ".sha256").exists())
        self.assert_stopped(update(self.vault, self.home, "--zip", archive), ".sha256 is missing")

    def test_a_download_over_the_size_cap_stops(self):
        filler = zipfile.ZipInfo(f"neomyelin-v{NEW}/brain/filler.bin")
        filler.compress_type = zipfile.ZIP_STORED  # stored: the ZIP itself is over the cap
        archive = self.bad_zip(extra=((filler, bytes(CAPS["zip"] + 1024)),))
        self.assertGreater(archive.stat().st_size, CAPS["zip"])
        self.assert_stopped(update(self.vault, self.home, "--zip", archive), "more than the")

    def test_an_unpacked_total_over_the_cap_stops(self):
        archive = self.bad_zip()
        # A small ZIP whose entries would unpack past the cap (zeros compress to almost nothing).
        with zipfile.ZipFile(archive, "a", zipfile.ZIP_DEFLATED) as bundle:
            with bundle.open(f"neomyelin-v{NEW}/brain/zeros.bin", "w", force_zip64=True) as entry:
                block = bytes(1024 * 1024)
                for _ in range(CAPS["unpacked"] // len(block) + 1):
                    entry.write(block)
        archive.with_name(archive.name + ".sha256").write_text(checksum_line(archive), encoding="utf-8", newline="\n")
        self.assertLess(archive.stat().st_size, CAPS["zip"])
        self.assert_stopped(update(self.vault, self.home, "--zip", archive), "unpacked, the archive would take more")

    def entry_defect(self, name: str, reason: str, info: zipfile.ZipInfo | None = None, data: bytes = b"x\n"):
        archive = self.bad_zip(extra=((info or name, data),))
        with zipfile.ZipFile(archive) as bundle:
            self.assertIn(name, bundle.namelist(), "the fixture did not write the entry as named")
        self.assert_stopped(update(self.vault, self.home, "--zip", archive), reason)

    def test_an_absolute_path_stops(self):
        self.entry_defect(f"/neomyelin-v{NEW}/absolute.txt", "absolute path")

    def test_a_dot_dot_entry_stops(self):
        self.entry_defect(f"neomyelin-v{NEW}/../escape.txt", "climbs out")

    def test_a_link_entry_stops(self):
        name = f"neomyelin-v{NEW}/brain/link"
        info = zipfile.ZipInfo(name)
        info.create_system = 3  # Unix: the mode in external_attr says symbolic link
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        self.entry_defect(name, "is a link", info, b"../../outside")

    def test_a_top_folder_of_another_version_stops(self):
        archive = self.bad_zip(top="neomyelin-v1.5.9")
        self.assert_stopped(update(self.vault, self.home, "--zip", archive), f"only the folder neomyelin-v{NEW}/")

    def test_a_version_file_that_differs_stops(self):
        archive = self.bad_zip(version_text="1.6.1\n")
        self.assert_stopped(update(self.vault, self.home, "--zip", archive), "VERSION file says '1.6.1'")


class NetworkFailures(NothingWrittenCase):
    """Criterion 3: no reachable GitHub ends the command with a plain reason and no write."""

    def test_the_latest_release_lookup_failing_stops(self):
        res = driver(self.vault, self.home, "-", "real", "refused")
        self.assertTrue(driver_requests(res), "the command made no request at all\n" + output(res))
        self.assert_stopped(res, "could not reach GitHub")

    def test_a_download_that_times_out_stops(self):
        res = driver(self.vault, self.home, NEW, "real", "timeout")
        requests = driver_requests(res)
        self.assertTrue(requests, "the command made no request at all\n" + output(res))
        self.assertTrue(all(url.startswith("https://") for url in requests), requests)
        self.assert_stopped(res, "could not download")
        self.assertNotIn("Traceback", res.stderr, output(res))


class InstallerRuns(unittest.TestCase):
    """Criteria 4, 7 and 8 with a stand-in installer in the ZIP; each test has its own vault."""

    def run_update(self, name: str, install: str, harnesses: tuple[str, ...] = ("claude", "codex")):
        vault, home = installed_vault(f"{type(self).__name__}-{name}", harnesses)
        archive = release_zip(BASE / "zips" / name, NEW, install=install)
        return vault, home, archive, update(vault, home, "--zip", archive)

    def assert_updated(self, vault: Path, res: subprocess.CompletedProcess) -> None:
        self.assertEqual(res.returncode, 0, output(res))
        self.assertEqual(version_of(vault), NEW, output(res))
        last = res.stdout.strip().splitlines()[-1]
        self.assertTrue(last.startswith(f"updated: this vault now runs NeoMyelin {NEW} (was {OLD})"), output(res))
        self.assertEqual(temp_left(), [], output(res))

    def test_the_installer_is_its_own_process_with_only_vault_and_home(self):
        # The user's shell may not force UTF-8; the command has to do it for the installer.
        env = {k: v for k, v in ENV.items() if k not in ("PYTHONUTF8", "PYTHONIOENCODING")}
        vault, home = installed_vault(f"{type(self).__name__}-own-process")
        archive = release_zip(BASE / "zips" / "own-process", NEW, install=probe(RECORD, REPORT, WRITE_VERSION),
                              checksum=False)
        archive.with_name(archive.name + ".sha256").write_text(  # the `*name` form, upper-case hex
            checksum_line(archive, star=True, upper=True), encoding="utf-8", newline="\n")
        res = update(vault, home, "--zip", archive, env=env)
        self.assert_updated(vault, res)
        record = json.loads((home / "probe-record.json").read_text(encoding="utf-8"))

        self.assertEqual(record["name"], "__main__", "the installer was imported, not run")
        self.assertFalse(record["update_loaded"], "the installer shares a process with update.py")
        self.assertTrue(os.path.samefile(record["executable"], sys.executable), record)
        script = Path(record["argv"][0]).resolve()
        self.assertEqual(script.name, "install.py", record)
        self.assertEqual(script.parent.name, f"neomyelin-v{NEW}", record)
        self.assertTrue(script.is_relative_to(TMP), f"not unpacked in the temporary folder: {script}")
        self.assertFalse(script.is_relative_to(vault), f"unpacked inside the vault: {script}")
        rest = record["argv"][1:]
        self.assertEqual(len(rest), 4, f"flags beyond --vault and --home: {rest}")
        self.assertEqual(rest[0], "--vault", rest)
        self.assertEqual(rest[2], "--home", rest)
        self.assertEqual(Path(rest[1]).resolve(), vault.resolve(), rest)
        self.assertEqual(Path(rest[3]).resolve(), home.resolve(), rest)
        self.assertEqual(record["utf8_mode"], 1, f"UTF-8 not forced for the installer: {record}")
        self.assertEqual(record["stdout"].lower().replace("-", ""), "utf8", record)

        report = res.stdout.index("Installer report:")
        self.assertGreater(res.stdout.find("probe installer: report line"), report, output(res))

    def test_everything_from_the_vault_is_imported_before_the_installer_runs(self):
        # The new installer replaces the vault's scripts; this one breaks them all. Whatever the
        # command still imported from the vault after it would now raise.
        vault, _home, _archive, res = self.run_update("imports", probe(WRITE_VERSION, BREAK_VAULT_SCRIPTS))
        self.assertNotIn("imported after the installer ran", res.stdout + res.stderr, output(res))
        self.assert_updated(vault, res)

    def test_a_failing_installer_is_reported_and_the_version_kept(self):
        vault, _home, _archive, res = self.run_update("fails", probe(REPORT, WRITE_VERSION, FAIL))
        self.assertNotEqual(res.returncode, 0, output(res))
        self.assertIn("exit 3", res.stderr, output(res))
        self.assertIn("probe-boom: the new installer broke", res.stderr, output(res))
        self.assertIn("Installer report:", res.stdout, output(res))
        self.assertIn("probe installer: report line", res.stdout, output(res))
        self.assertNotIn("updated:", res.stdout, output(res))
        self.assertEqual(version_of(vault), OLD, "the vault does not keep its version\n" + output(res))
        self.assertEqual(temp_left(), [], output(res))

    def test_codex_line_when_the_vaults_own_codex_hook_file_changed(self):
        vault, _home, _archive, res = self.run_update("codex-vault", probe(WRITE_VERSION, CHANGE_VAULT_CODEX))
        self.assert_updated(vault, res)
        lines = hooks_lines(res)
        self.assertEqual(len(lines), 1, output(res))
        self.assertIn("Codex", lines[0])

    def test_codex_line_when_the_user_level_codex_hook_file_changed(self):
        vault, _home, _archive, res = self.run_update("codex-home", probe(WRITE_VERSION, CHANGE_HOME_CODEX))
        self.assert_updated(vault, res)
        lines = hooks_lines(res)
        self.assertEqual(len(lines), 1, output(res))
        self.assertIn("Codex", lines[0])

    def test_no_codex_line_when_neither_codex_hook_file_changed(self):
        vault, _home, _archive, res = self.run_update("codex-same", probe(WRITE_VERSION))
        self.assert_updated(vault, res)
        self.assertEqual(hooks_lines(res), [], output(res))

    def test_no_codex_line_when_codex_is_not_configured(self):
        vault, _home, _archive, res = self.run_update(
            "no-codex", probe(WRITE_VERSION, CHANGE_HOME_CODEX, CHANGE_VAULT_CODEX), harnesses=("claude",))
        self.assert_updated(vault, res)
        self.assertEqual(hooks_lines(res), [], output(res))


class VaultFolderMoved(unittest.TestCase):
    """The vault's .brain/config.json names the folder it was installed in; a copied or moved vault
    runs its own update.py with no --vault, and the update must land in the folder it runs from."""

    def setUp(self):
        self.archive = release_zip(BASE / "zips" / self.id().rsplit(".", 1)[-1], NEW, install=probe(REPORT, WRITE_VERSION))

    def assert_this_folder_updated(self, vault: Path, res: subprocess.CompletedProcess) -> None:
        self.assertEqual(res.returncode, 0, output(res))
        self.assertEqual(version_of(vault), NEW, "the folder the command ran from was not updated\n" + output(res))
        last = res.stdout.strip().splitlines()[-1]
        self.assertTrue(last.startswith(f"updated: this vault now runs NeoMyelin {NEW} (was {OLD})"), output(res))
        self.assertEqual(temp_left(), [], output(res))

    def test_a_copied_vault_updates_itself_and_leaves_the_original_alone(self):
        original, home = installed_vault("copied")
        copy = original.parent / "copy" / "vault"  # the original's path is no substring of the copy's
        shutil.copytree(original, copy, symlinks=True)
        before = state(original)

        res = update(copy, home, "--zip", self.archive)
        self.assert_this_folder_updated(copy, res)
        self.assertEqual(state(original), before, "the original vault changed\n" + output(res))
        self.assertEqual(version_of(original), OLD, output(res))
        notes = note_lines(res)
        self.assertEqual(len(notes), 1, "no `note:` line about the two folders\n" + output(res))
        self.assertTrue(names(notes[0], copy), notes[0])
        self.assertTrue(names(notes[0].replace(str(copy), "").replace(copy.as_posix(), ""), original), notes[0])

    def test_a_moved_vault_updates_where_it_is_now(self):
        original, home = installed_vault("moved")
        moved = original.parent / "moved-vault"
        original.rename(moved)
        self.assertFalse(original.exists())

        res = update(moved, home, "--zip", self.archive)
        self.assert_this_folder_updated(moved, res)
        self.assertFalse(original.exists(), "the update wrote to the folder the vault was moved away from\n"
                         + output(res))
        self.assertEqual(len(note_lines(res)), 1, "no `note:` line about the moved vault\n" + output(res))


class SuccessPath(unittest.TestCase):
    """Criterion 6 (and 7 with the real installer): a ZIP of the real product, built like release.py's."""

    @classmethod
    def setUpClass(cls):
        cls.archive = release_zip(BASE / "zips" / "product", NEW, product=True)
        cls.digest = hashlib.sha256(cls.archive.read_bytes()).hexdigest()

    def test_the_vault_is_updated_and_the_user_is_told_what_changed(self):
        vault, home = installed_vault("success")
        res = update(vault, home, "--zip", self.archive)
        self.assertEqual(res.returncode, 0, output(res))
        self.assertEqual(version_of(vault), NEW, output(res))
        self.assertEqual(temp_left(), [], "the temporary folder is still there\n" + output(res))
        out = res.stdout
        self.assertIn(self.digest, out, "the checked SHA-256 is not named\n" + output(res))

        # The installer's own report, under its heading.
        report = out.index("Installer report:")
        changes = out.index(f"What changed since {OLD}")
        self.assertLess(report, changes, output(res))
        report_text = out[report:changes]
        self.assertRegex(report_text, r"(?m)^NeoMyelin -> ", output(res))
        self.assertRegex(report_text, r"(?m)^\s*brain: ", output(res))

        # The changelog between the two versions, newest first, and nothing outside it.
        headings = [line for line in out[changes:].splitlines() if line.startswith("## [")]
        self.assertEqual(len(headings), 2, output(res))
        self.assertTrue(headings[0].startswith("## [1.6.0]"), headings)
        self.assertTrue(headings[1].startswith("## [1.5.1]"), headings)
        for marker in ("marker-1.6.0", "marker-1.5.1"):
            self.assertIn(marker, out[changes:], output(res))
        for marker in ("marker-1.5.0", "marker-1.4.0", "marker-unreleased"):
            self.assertNotIn(marker, out, output(res))

        last = out.strip().splitlines()[-1]
        self.assertTrue(last.startswith(f"updated: this vault now runs NeoMyelin {NEW} (was {OLD})"), output(res))
        self.assertEqual(hooks_lines(res), [], "no Codex hook file changed\n" + output(res))
        self.assertEqual(pycache(vault / ".brain" / "scripts"), [], output(res))

        # The same release again: up to date, nothing written.
        before = state(vault, home)
        again = update(vault, home, "--zip", self.archive)
        self.assertEqual(again.returncode, 0, output(again))
        self.assertIn(f"up to date: this vault runs NeoMyelin {NEW}", again.stdout, output(again))
        self.assertEqual(state(vault, home), before, output(again))

    def test_codex_line_when_the_real_installer_rewrites_codex_hooks(self):
        if not SHIMMED_OK:
            self.skipTest("Windows: Codex hooks need a vault path without whitespace")
        vault, home = installed_vault("success-codex")
        codex = home / ".codex" / "hooks.json"
        self.assertTrue(codex.is_file(), "the old install registered no Codex hooks")
        codex.write_text(json.dumps({"hooks": {}}), encoding="utf-8")  # the user dropped NeoMyelin's entries
        res = update(vault, home, "--zip", self.archive)
        self.assertEqual(res.returncode, 0, output(res))
        self.assertEqual(version_of(vault), NEW, output(res))
        self.assertNotEqual(json.loads(codex.read_text(encoding="utf-8")), {"hooks": {}}, output(res))
        lines = hooks_lines(res)
        self.assertEqual(len(lines), 1, output(res))
        self.assertIn("Codex", lines[0])


if __name__ == "__main__":
    unittest.main()
