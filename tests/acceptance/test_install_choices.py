"""Acceptance: re-running the installer keeps the first install's choices (Task-32).

Written by an independent test author, not the code's author (AGENTS.md -> Constraints): an update
runs a newer release's `install.py --vault <vault>` with no other flag, and it writes into the
user's harness files. The judge is the user whose vault was installed months ago: after the
update every hook of this vault runs once, nothing is written to a place the first install left
alone, and the report says what was inferred and from what.

Every test uses a throwaway vault and `--home`; stand-in `claude`, `codex` and `agy` commands
(a Python script that exits 0) come first on PATH, so no real CLI is reached. On Windows, Codex
and agy need a vault path without spaces; when the temp folder has one, only Claude is configured.

A vault "laid out as the 1.5.0 installer leaves it" is made by installing with this code and
then deleting what 1.5.0 never wrote: the `install` key of `.brain/config.json` and
`.brain/install-record.json` (`legacy` below).

The shared fixtures here (Sandbox, release_tree, state) are imported by
test_install_owned_files.py and test_install_migrations.py.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from test_install import ENV, ROOT, fake_cli

NAMES = {"user_name": "Sam", "assistant_name": "Echo", "language": "English"}
START = "<!-- neomyelin-instructions:start -->"
HOOK_FILES = {
    "user": {"claude": ".claude/settings.json", "codex": ".codex/hooks.json", "agy": ".gemini/config/hooks.json"},
    "project": {"claude": ".claude/settings.json", "codex": ".codex/hooks.json", "agy": ".agents/hooks.json"},
}
SKILL_DIRS = {"claude": ".claude/skills", "codex": ".codex/skills"}
AGY_SKILLS_JSON = ".gemini/config/skills.json"
INSTRUCTION_FILES = {"claude": ".claude/CLAUDE.md", "codex": ".codex/AGENTS.md", "agy": ".gemini/GEMINI.md"}
OWN_TEXT = "# My own rules\n\nAlways answer briefly.\n"
FOREIGN = "echo user-own-hook"


def norm(text: str) -> str:
    """A path or command in one comparable form: forward slashes, and on Windows one case."""
    text = text.replace("\\", "/")
    return text.lower() if os.name == "nt" else text


def state(*dirs: Path) -> tuple[dict[str, str], list[str]]:
    """Every file's SHA-256 plus every folder and link, so a created or removed one shows too."""
    files, folders = {}, []
    for base in dirs:
        if not base.exists():
            continue
        for p in sorted(base.rglob("*")):
            if "__pycache__" in p.parts or ".state" in p.parts:
                continue
            if is_link(p):
                folders.append("link " + str(p))
            elif p.is_dir():
                folders.append(str(p))
            elif p.is_file():
                files[str(p)] = hashlib.sha256(p.read_bytes()).hexdigest()
    return files, folders


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


def entries(data: dict, harness: str) -> list[tuple[str, str]]:
    """(event, command) of every hook in a harness's hook file."""
    out = []
    if harness == "agy":  # {"<name>": {"<event>": [{"type", "command"}]}}
        for groups in data.values():
            if isinstance(groups, dict):
                for event, hooks in groups.items():
                    for hook in hooks if isinstance(hooks, list) else []:
                        if isinstance(hook, dict):
                            out.append((event, hook.get("command", "")))
        return out
    for event, groups in (data.get("hooks") or {}).items():
        for group in groups:
            for hook in group.get("hooks", []):
                out.append((event, hook.get("command", "")))
    return out


def release_tree(base: Path, name: str, version: str | None, extra: dict[str, str] | None = None) -> Path:
    """A release copy as release.py builds the ZIP: the product folders, the two scripts and VERSION."""
    release = base / name
    release.mkdir()
    for folder in ("brain", "engine", "templates", "skills"):
        shutil.copytree(ROOT / folder, release / folder,
                        ignore=shutil.ignore_patterns("__pycache__", ".state"))
    for script in ("install.py", "uninstall.py"):
        shutil.copy2(ROOT / script, release / script)
    if version is not None:
        (release / "VERSION").write_text(version + "\n", encoding="utf-8")
    for rel, text in (extra or {}).items():
        path = release / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return release


def is_link(path: Path) -> bool:
    return path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction())


def remove_link(path: Path) -> None:
    """Remove a skill link install made (a junction on Windows, a symlink elsewhere), never its target."""
    if path.is_symlink():
        os.unlink(path)
    else:
        os.rmdir(path)  # a junction: removes the link, the hub folder stays


class Sandbox:
    """A temp folder with stand-in harness commands on PATH and a config naming who the user is."""

    def __init__(self, base: Path):
        self.base = base
        stand_in = base / "stand_in_cli.py"
        stand_in.write_text("import sys\nsys.exit(0)\n", encoding="utf-8")
        self.bin = base / "bin"
        for name in ("claude", "codex", "agy"):
            fake_cli(self.bin, name, stand_in)
        self.env = {**ENV, "PATH": str(self.bin) + os.pathsep + ENV.get("PATH", "")}
        shimmed_ok = not (os.name == "nt" and re.search(r"\s", str(base)))
        self.harnesses = ["claude", "codex", "agy"] if shimmed_ok else ["claude"]
        self.config = base / "config.json"
        self.config.write_text(json.dumps({**NAMES, "harnesses": self.harnesses}), encoding="utf-8")
        self.made = 0

    def py(self, *args: str, python: str | Path = sys.executable) -> subprocess.CompletedProcess:
        return subprocess.run([str(python), *args], cwd=ROOT, env=self.env, capture_output=True,
                              text=True, encoding="utf-8", timeout=600)

    def vault(self, name: str | None = None) -> Path:
        self.made += 1
        path = self.base / (name or f"vault{self.made}")
        made = self.py(str(ROOT / "scripts" / "make_test_vault.py"), str(path))
        if made.returncode != 0:
            raise AssertionError(f"make_test_vault failed:\n{made.stdout}\n{made.stderr}")
        return path

    def home(self, name: str | None = None) -> Path:
        self.made += 1
        path = self.base / (name or f"home{self.made}")
        path.mkdir()
        return path

    def install(self, vault: Path, home: Path, *flags: str, first: bool = False,
                release: Path = ROOT, python: str | Path = sys.executable) -> subprocess.CompletedProcess:
        """`first` passes --config (a first install); an update is --vault and --home only."""
        args = [str(release / "install.py"), "--vault", str(vault), "--home", str(home)]
        if first:
            args += ["--config", str(self.config)]
        return self.py(*args, *flags, python=python)


def choices(vault: Path) -> dict:
    return read_json(vault / ".brain" / "config.json").get("install") or {}


def legacy(vault: Path) -> None:
    """Make an installed vault look as 1.5.0 left it: no recorded choices, no file record."""
    path = vault / ".brain" / "config.json"
    cfg = json.loads(path.read_text(encoding="utf-8"))
    cfg.pop("install", None)
    path.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    record = vault / ".brain" / "install-record.json"
    if record.exists():
        record.unlink()


def same_file(a: str | Path, b: str | Path) -> bool:
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


class ChoicesTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cls.box = Sandbox(Path(cls.tmp.name).resolve())

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def ok(self, res: subprocess.CompletedProcess) -> subprocess.CompletedProcess:
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        return res

    def hooks(self, vault: Path, home: Path) -> dict[tuple[str, str], list[tuple[str, str]]]:
        """This vault's hook entries in each scope's hook file (other vaults' never count)."""
        key = norm(str(vault)) + "/"
        out = {}
        for scope, root in (("user", home), ("project", vault)):
            for harness, rel in HOOK_FILES[scope].items():
                out[(scope, harness)] = [e for e in entries(read_json(root / rel), harness)
                                         if key in norm(e[1])]
        return out

    def assert_hooks_once(self, vault: Path, home: Path, scope: str) -> None:
        other = "project" if scope == "user" else "user"
        found = self.hooks(vault, home)
        for harness in self.box.harnesses:
            mine = found[(scope, harness)]
            self.assertTrue(mine, f"{harness}: no hook of this vault in its {scope} file")
            self.assertEqual(len(mine), len(set(mine)), f"{harness}: a hook registered twice: {mine}")
            self.assertEqual(found[(other, harness)], [],
                             f"{harness}: this vault's hooks also sit in the {other} file, so they run twice")

    def assert_choices(self, vault: Path, **expected) -> None:
        got = choices(vault)
        self.assertEqual({k: got.get(k) for k in expected}, expected, got)

    def assert_refused(self, res, before, *flags: str) -> None:
        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        for flag in flags:
            self.assertIn(flag, res.stderr)
        self.assertEqual(before[1], state(*before[0]), "a refused run wrote something")

    def our_status_line(self, home: Path, vault: Path) -> bool:
        line = read_json(home / ".claude" / "settings.json").get("statusLine") or {}
        command = norm(line.get("command", "")) if isinstance(line, dict) else ""
        return "statusline.py" in command and norm(str(vault)) in command


class RecordedChoices(ChoicesTestCase):
    def test_1_project_install_repeated_by_a_bare_rerun_leaves_home_alone(self):
        vault, home = self.box.vault(), self.box.home()
        # The user's own harness files, which a project-scope install must never touch.
        own = {".claude/settings.json": json.dumps({"model": "keep-me", "hooks": {"SessionStart": [
                   {"hooks": [{"type": "command", "command": FOREIGN}]}]}}, indent=2),
               ".claude/CLAUDE.md": OWN_TEXT,
               ".codex/hooks.json": json.dumps({"hooks": {}}, indent=2)}
        for rel, text in own.items():
            (home / rel).parent.mkdir(parents=True, exist_ok=True)
            (home / rel).write_text(text, encoding="utf-8")
        home_before = state(home)

        self.ok(self.box.install(vault, home, "--scope", "project", "--no-skills", "--no-instructions",
                                 first=True))
        self.assertEqual(home_before, state(home), "a project-scope install wrote under --home")
        self.assert_choices(vault, scope="project", skills=False, instructions=False, statusline=False)
        self.assertTrue(same_file(choices(vault).get("python", ""), sys.executable), choices(vault))
        self.assert_hooks_once(vault, home, "project")

        vault_before = state(vault)
        self.ok(self.box.install(vault, home))  # the update: --vault only
        self.assertEqual(home_before, state(home), "the bare rerun wrote under --home")
        self.assertEqual(vault_before, state(vault), "the bare rerun was not idempotent")
        self.assert_hooks_once(vault, home, "project")
        self.assert_choices(vault, scope="project", skills=False, instructions=False, statusline=False)

    def test_2_every_choice_turns_either_way_and_the_flag_is_recorded(self):
        vault, home = self.box.vault(), self.box.home()
        skill = home / ".claude" / "skills" / "limit"
        claude_md = home / ".claude" / "CLAUDE.md"

        self.ok(self.box.install(vault, home, "--no-skills", "--no-instructions", first=True))
        self.assert_choices(vault, scope="user", skills=False, instructions=False, statusline=False)
        self.ok(self.box.install(vault, home))
        self.assert_choices(vault, scope="user", skills=False, instructions=False, statusline=False)
        self.assertFalse(os.path.lexists(skill), "a bare rerun linked skills the first install left out")
        self.assertFalse(claude_md.is_file() and START in claude_md.read_text(encoding="utf-8"),
                         "a bare rerun wrote instructions the first install left out")

        self.ok(self.box.install(vault, home, "--skills", "--instructions"))
        self.assert_choices(vault, skills=True, instructions=True)
        self.assertTrue((skill / "SKILL.md").is_file())
        self.assertIn(START, claude_md.read_text(encoding="utf-8"))
        before = state(vault, home)
        self.ok(self.box.install(vault, home))
        self.assertEqual(before, state(vault, home))
        self.assert_choices(vault, skills=True, instructions=True)

        self.ok(self.box.install(vault, home, "--statusline"))
        self.assert_choices(vault, statusline=True)
        self.assertTrue(self.our_status_line(home, vault))
        self.ok(self.box.install(vault, home))
        self.assert_choices(vault, statusline=True)
        self.assertTrue(self.our_status_line(home, vault))
        self.ok(self.box.install(vault, home, "--no-statusline"))
        self.assert_choices(vault, statusline=False)
        self.assertFalse(self.our_status_line(home, vault), "--no-statusline left this vault's status line")
        self.ok(self.box.install(vault, home))
        self.assertFalse(self.our_status_line(home, vault))

        self.assert_hooks_once(vault, home, "user")
        self.ok(self.box.install(vault, home, "--scope", "project"))
        self.assert_choices(vault, scope="project")
        self.assert_hooks_once(vault, home, "project")
        before = state(vault, home)
        self.ok(self.box.install(vault, home))
        self.assertEqual(before, state(vault, home))
        self.ok(self.box.install(vault, home, "--scope", "user"))
        self.assert_choices(vault, scope="user")
        self.assert_hooks_once(vault, home, "user")

        self.ok(self.box.install(vault, home, "--no-skills", "--no-instructions"))
        self.assert_choices(vault, scope="user", skills=False, instructions=False, statusline=False)

    def test_3_adopt_skills_checks_the_merged_choices(self):
        vault, home = self.box.vault(), self.box.home()
        mine = home / ".claude" / "skills" / "my-own" / "SKILL.md"
        mine.parent.mkdir(parents=True)
        mine.write_text("---\nname: my-own\ndescription: a skill the user wrote\n---\n\nMine.\n", encoding="utf-8")
        self.ok(self.box.install(vault, home, "--no-skills", first=True))

        before = (vault, home), state(vault, home)
        res = self.box.install(vault, home, "--adopt-skills")  # skills are recorded off
        self.assert_refused(res, before, "--adopt-skills")
        res = self.box.install(vault, home, "--adopt-skills", "--no-skills")
        self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
        self.assertEqual(before[1], state(vault, home))

        # The flag wins over the record, so the merged choice is "skills on" and adopting works.
        self.ok(self.box.install(vault, home, "--adopt-skills", "--skills"))
        self.assertTrue((vault / ".brain" / "skills" / "my-own" / "SKILL.md").is_file())
        self.assert_choices(vault, skills=True)

        project, home2 = self.box.vault(), self.box.home()
        self.ok(self.box.install(project, home2, "--scope", "project", first=True))
        before = (project, home2), state(project, home2)
        self.assert_refused(self.box.install(project, home2, "--adopt-skills"), before, "--adopt-skills")

    def test_4_recorded_python_kept_while_it_exists_then_replaced(self):
        venv = self.box.base / "venv-recorded"
        made = subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(venv)],
                              capture_output=True, text=True, timeout=300)
        other = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        if made.returncode != 0 or not other.is_file():
            self.skipTest(f"cannot make a second interpreter here: {made.stdout} {made.stderr}")

        # An update run by another interpreter keeps the hooks' Python: no hook file changes.
        vault, home = self.box.vault(), self.box.home()
        self.ok(self.box.install(vault, home, first=True))
        before = state(vault, home)
        self.ok(self.box.install(vault, home, python=other))
        self.assertEqual(before, state(vault, home), "a rerun from another Python changed files")
        self.assertTrue(same_file(choices(vault).get("python", ""), sys.executable), choices(vault))

        # Installed by the venv's Python; the venv is deleted; the update uses the running one.
        vault, home = self.box.vault(), self.box.home()
        self.ok(self.box.install(vault, home, first=True, python=other))
        self.assertTrue(same_file(choices(vault).get("python", ""), other), choices(vault))

        def hook_texts() -> str:
            files = [home / rel for rel in HOOK_FILES["user"].values()]
            files += sorted((vault / ".brain" / "hooks").glob("*")) if (vault / ".brain" / "hooks").is_dir() else []
            return "\n".join(norm(p.read_text(encoding="utf-8", errors="replace")) for p in files if p.is_file())

        self.assertIn("venv-recorded", hook_texts(), "the hooks do not run with the recorded Python")
        shutil.rmtree(venv)
        res = self.ok(self.box.install(vault, home))
        self.assertTrue(same_file(choices(vault).get("python", ""), sys.executable), choices(vault))
        self.assertNotIn("venv-recorded", hook_texts(), "a hook still runs the Python that is gone")
        self.assertTrue(any("venv-recorded" in norm(line) for line in res.stdout.splitlines()),
                        "the report does not say the recorded Python is gone:\n" + res.stdout)
        self.assert_hooks_once(vault, home, "user")


class InferredChoices(ChoicesTestCase):
    def assert_inferred_report(self, res) -> None:
        text = res.stdout.lower()
        self.assertIn("inferred", text, res.stdout)
        after = text[text.index("inferred"):]
        for choice in ("scope", "skills", "instructions", "status line"):
            self.assertIn(choice, text, res.stdout)
        self.assertTrue(any(name in after for name in ("settings.json", "hooks.json")),
                        "the report does not say what the scope was inferred from:\n" + res.stdout)

    def test_1_default_install_with_status_line_inferred_recorded_and_unchanged(self):
        vault, home = self.box.vault(), self.box.home()
        self.ok(self.box.install(vault, home, "--statusline", first=True))
        legacy(vault)
        home_before = state(home)
        res = self.ok(self.box.install(vault, home))
        self.assert_choices(vault, scope="user", skills=True, instructions=True, statusline=True)
        self.assert_inferred_report(res)
        self.assertEqual(home_before, state(home), "repeating the inferred choices changed the harness files")
        self.assert_hooks_once(vault, home, "user")
        again = self.ok(self.box.install(vault, home))
        self.assertNotIn("inferred", again.stdout.lower(), "the inferred choices were not recorded")

    def test_2_default_install_infers_status_line_off_and_updates_cleanly(self):
        # The common 1.5.0 vault: installed with no flag. Its update must neither refuse nor change.
        vault, home = self.box.vault(), self.box.home()
        self.ok(self.box.install(vault, home, first=True))
        legacy(vault)
        home_before = state(home)
        res = self.ok(self.box.install(vault, home))
        self.assert_choices(vault, scope="user", skills=True, instructions=True, statusline=False)
        self.assert_inferred_report(res)
        self.assertEqual(home_before, state(home))
        self.assertFalse(self.our_status_line(home, vault))

    def test_3_project_scope_inferred_from_its_own_hook_file_another_vault_ignored(self):
        home = self.box.home()
        other = self.box.vault()
        self.ok(self.box.install(other, home, first=True))  # another NeoMyelin vault at user level
        vault = self.box.vault()
        self.ok(self.box.install(vault, home, "--scope", "project", "--no-skills", "--no-instructions",
                                 first=True))
        legacy(vault)
        home_before = state(home)
        res = self.ok(self.box.install(vault, home))
        self.assert_choices(vault, scope="project")
        self.assert_inferred_report(res)
        self.assertEqual(home_before, state(home), "the update wrote under --home for a project-scope vault")
        self.assert_hooks_once(vault, home, "project")

    def test_4_skills_inferred_from_a_copy_or_from_agy_hub_entry(self):
        # A copy of a hub skill (install's fallback where no link can be made) is evidence.
        vault, home = self.box.vault(), self.box.home()
        self.ok(self.box.install(vault, home, first=True))
        legacy(vault)
        hub = vault / ".brain" / "skills"
        for rel in SKILL_DIRS.values():
            for link in sorted((home / rel).iterdir()) if (home / rel).is_dir() else []:
                if is_link(link):
                    remove_link(link)
                    shutil.copytree(hub / link.name, link)
                    # As 1.5.0's skills_hub copies: the copy names its vault in COPY_MARK.
                    (link / ".neomyelin-copy").write_text(f"{vault}\n", encoding="utf-8")
        (home / AGY_SKILLS_JSON).unlink(missing_ok=True)
        self.assertTrue((hub / "limit").is_dir())
        self.ok(self.box.install(vault, home))
        self.assert_choices(vault, skills=True)

        if "agy" not in self.box.harnesses:
            self.skipTest("agy cannot be configured for a vault path with whitespace on Windows")
        # Only agy's skills.json names the hub: still evidence.
        vault, home = self.box.vault(), self.box.home()
        self.ok(self.box.install(vault, home, first=True))
        legacy(vault)
        self.assertIn(norm(str(vault)), norm((home / AGY_SKILLS_JSON).read_text(encoding="utf-8")))
        for rel in SKILL_DIRS.values():
            for link in sorted((home / rel).iterdir()) if (home / rel).is_dir() else []:
                if is_link(link):
                    remove_link(link)
                else:
                    shutil.rmtree(link)
        self.ok(self.box.install(vault, home))
        self.assert_choices(vault, skills=True)


class UndecidableRefused(ChoicesTestCase):
    def test_1_user_hooks_and_a_project_hook_file_both_present(self):
        # How a 1.5.0 update left a project-scope vault: both files hold every hook.
        vault, home = self.box.vault(), self.box.home()
        self.ok(self.box.install(vault, home, first=True))
        legacy(vault)
        for harness in self.box.harnesses:
            src = home / HOOK_FILES["user"][harness]
            dst = vault / HOOK_FILES["project"][harness]
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
        before = (vault, home), state(vault, home)
        self.assert_refused(self.box.install(vault, home), before, "--scope")

    def test_2_no_hook_of_this_vault_anywhere(self):
        vault = self.box.vault()
        self.ok(self.box.install(vault, self.box.home(), first=True))
        legacy(vault)
        home = self.box.home()  # its hooks are elsewhere; this home holds only another vault's
        self.ok(self.box.install(self.box.vault(), home, first=True))
        before = (vault, home), state(vault, home)
        self.assert_refused(self.box.install(vault, home), before, "--scope")

    def test_3_instructions_look_off_while_the_harness_is_on_path(self):
        vault, home = self.box.vault(), self.box.home()
        self.ok(self.box.install(vault, home, "--no-instructions", first=True))
        legacy(vault)
        before = (vault, home), state(vault, home)
        self.assert_refused(self.box.install(vault, home), before, "--instructions", "--no-instructions")
        home_before = state(home)
        self.ok(self.box.install(vault, home, "--no-instructions"))
        self.assert_choices(vault, scope="user", skills=True, instructions=False)
        self.assertEqual(home_before, state(home))

    def test_4_skills_look_off_while_the_harness_is_on_path(self):
        vault, home = self.box.vault(), self.box.home()
        self.ok(self.box.install(vault, home, "--no-skills", first=True))
        legacy(vault)
        before = (vault, home), state(vault, home)
        self.assert_refused(self.box.install(vault, home), before, "--skills", "--no-skills")
        home_before = state(home)
        self.ok(self.box.install(vault, home, "--no-skills"))
        self.assert_choices(vault, scope="user", skills=False, instructions=True)
        self.assertEqual(home_before, state(home))


if __name__ == "__main__":
    unittest.main()
