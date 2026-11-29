"""Acceptance: regressions for eight data-loss defects found in Task-32's installer (second round).

Written by an independent test author, not the code's author (AGENTS.md -> Constraints). Each test
pins what the user must see: a nested vault's files never count as this vault's evidence, a
case-only rename never deletes a file, turning skills or instructions off takes them back, another
vault whose path ends with this one's is never touched, a dropped skill the user edited stays
whole, a removal cut short is finished by the next run, hooks are fixed before anything is
removed, and a broken `install` key in the config stops neither the runtime scripts nor an update.

Throwaway vaults, `--home`, stand-in CLIs and release copies with a VERSION file; the fixtures
are in test_install_choices.py.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from test_install import ROOT
from test_install_choices import (AGY_SKILLS_JSON, INSTRUCTION_FILES, SKILL_DIRS, START, ChoicesTestCase,
                                  is_link, legacy, norm, read_json, release_tree, remove_link, state)

SKILL_MD = "---\nname: extra\ndescription: A skill release 1.6.0 ships and 1.6.1 drops.\n---\n\nBody.\n"
STEPS_MD = "# Steps\n\n1. Do the thing.\n"


def case_sensitive(folder: Path) -> bool:
    """Whether this file system tells `Probe` from `probe` (Windows and macOS usually do not)."""
    probe = folder / "Case-Probe.tmp"
    probe.write_text("x", encoding="utf-8")
    try:
        return not (folder / "case-probe.tmp").exists()
    finally:
        probe.unlink()


def removed_lines(stdout: str) -> list[str]:
    return [line for line in stdout.splitlines() if "removed" in line.lower()]


class InstallFixes(ChoicesTestCase):
    def releases(self, extra_a: dict[str, str], extra_b: dict[str, str] | None = None) -> tuple[Path, Path]:
        self.box.made += 1
        n = self.box.made
        return (release_tree(self.box.base, f"rel{n}-1.6.0", "1.6.0", extra_a),
                release_tree(self.box.base, f"rel{n}-1.6.1", "1.6.1", extra_b))

    @staticmethod
    def version(vault: Path) -> str | None:
        path = vault / ".brain" / "VERSION"
        return path.read_text(encoding="utf-8").strip() if path.is_file() else None

    def test_1_a_vault_nested_inside_this_one_is_not_its_evidence(self):
        home = self.box.home()
        vault = self.box.vault()
        self.ok(self.box.install(vault, home, "--no-instructions", first=True))
        legacy(vault)
        sub = vault / "sub"  # another vault whose path starts with this one's
        made = self.box.py(str(ROOT / "scripts" / "make_test_vault.py"), str(sub))
        self.assertEqual(made.returncode, 0, made.stdout + made.stderr)
        self.ok(self.box.install(sub, home, first=True))
        files = [home / INSTRUCTION_FILES[h] for h in self.box.harnesses]
        written = {p: p.read_bytes() for p in files}
        self.assertTrue(all(START in data.decode("utf-8") for data in written.values()), written)

        before = (vault, home), state(vault, home)
        res = self.box.install(vault, home)
        self.assert_refused(res, before, "--instructions or --no-instructions")
        for path, data in written.items():
            self.assertEqual(path.read_bytes(), data, f"the nested vault's instruction file changed: {path}")

    def test_2_a_case_only_rename_never_deletes_the_file(self):
        # Case-insensitive (Windows, macOS): Note.md and note.md are one file, so nothing may be
        # removed and the file stays with its bytes. Case-sensitive (Linux): they are two files;
        # the dropped Note.md is removed as any dropped file is and note.md stays.
        data = "# A note shipped in hooks/\n"
        a, b = self.releases({"brain/hooks/Note.md": data}, {"brain/hooks/note.md": data})
        vault, home = self.box.vault(), self.box.home()
        self.ok(self.box.install(vault, home, first=True, release=a))
        res = self.ok(self.box.install(vault, home, release=b))
        hooks = vault / ".brain" / "hooks"
        names = [p.name for p in hooks.iterdir() if p.name.casefold() == "note.md"]
        self.assertTrue(names, "the renamed file is gone:\n" + res.stdout)
        if case_sensitive(hooks):
            self.assertEqual((hooks / "note.md").read_text(encoding="utf-8"), data)
            self.assertEqual(names, ["note.md"], names)
        else:
            self.assertEqual(len(names), 1, names)
            self.assertEqual((hooks / names[0]).read_text(encoding="utf-8"), data)
            self.assertFalse([line for line in removed_lines(res.stdout) if "Note.md" in line],
                             "the report names the renamed file as removed:\n" + res.stdout)

    def assert_taken_back(self, vault: Path, home: Path, own: bytes) -> None:
        self.assertEqual((home / INSTRUCTION_FILES["claude"]).read_bytes(), own,
                         "CLAUDE.md is not the user's own text byte for byte")
        for harness in self.box.harnesses:
            path = home / INSTRUCTION_FILES[harness]
            if path.is_file():
                self.assertNotIn(START, path.read_text(encoding="utf-8"), f"{harness} still holds our block")
        for rel in SKILL_DIRS.values():
            self.assertFalse(os.path.lexists(home / rel / "limit"), f"{rel}/limit is still linked")
        agy = home / AGY_SKILLS_JSON
        if agy.is_file():
            self.assertNotIn(norm(str(vault)), norm(agy.read_text(encoding="utf-8")),
                             "agy's skills.json still names the hub")

    def test_3_turning_skills_and_instructions_off_takes_them_back(self):
        vault, home = self.box.vault(), self.box.home()
        own = b"my own line\n"
        claude_md = home / INSTRUCTION_FILES["claude"]
        claude_md.parent.mkdir(parents=True)
        claude_md.write_bytes(own)
        self.ok(self.box.install(vault, home, first=True))
        self.assertIn(START, claude_md.read_text(encoding="utf-8"))
        self.assertTrue(os.path.lexists(home / SKILL_DIRS["claude"] / "limit"))

        self.ok(self.box.install(vault, home, "--no-skills", "--no-instructions"))
        self.assert_taken_back(vault, home, own)
        before = state(vault, home)
        self.ok(self.box.install(vault, home))
        self.assertEqual(before, state(vault, home), "a bare rerun after turning them off wrote something")

        self.ok(self.box.install(vault, home, "--skills", "--instructions"))
        for harness in self.box.harnesses:
            self.assertIn(START, (home / INSTRUCTION_FILES[harness]).read_text(encoding="utf-8"), harness)
        self.assertIn(own, claude_md.read_bytes(), "the user's own line was lost")
        for harness, rel in SKILL_DIRS.items():
            if harness in self.box.harnesses:
                self.assertTrue((home / rel / "limit" / "SKILL.md").is_file(), rel)
        if "agy" in self.box.harnesses:
            self.assertIn(norm(str(vault)), norm((home / AGY_SKILLS_JSON).read_text(encoding="utf-8")))

        self.ok(self.box.install(vault, home, "--scope", "project"))
        self.assert_taken_back(vault, home, own)
        self.assert_hooks_once(vault, home, "project")

    def test_4_a_vault_whose_path_ends_with_this_ones_is_never_ours(self):
        spec = importlib.util.spec_from_file_location("neomyelin_install_under_test", ROOT / "install.py")
        install = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = install  # its dataclasses look their module up there
        try:
            spec.loader.exec_module(install)
        except BaseException:
            sys.modules.pop(spec.name, None)
            raise
        here, there = Path("/vault"), "/mnt/backup/vault"
        theirs = f"/usr/bin/python3 {there}/.brain/scripts/memory_context.py --session-start"
        mine = "/usr/bin/python3 /vault/.brain/scripts/memory_context.py --session-start"
        self.assertFalse(install._ours_here({"type": "command", "command": theirs}, here))
        self.assertTrue(install._ours_here({"type": "command", "command": mine}, here))

        status = {"type": "command", "command": f"/usr/bin/python3 {there}/.brain/scripts/statusline.py"}
        settings = {"statusLine": status, "hooks": {"SessionStart": [
            {"hooks": [{"type": "command", "command": theirs}]},
            {"hooks": [{"type": "command", "command": mine}]},
        ]}}
        self.assertFalse(install._runs_our_statusline(settings, here))
        after = install._unregister_here("claude", json.loads(json.dumps(settings)), here)
        commands = [h.get("command") for groups in (after.get("hooks") or {}).values()
                    for g in groups for h in g.get("hooks", [])]
        self.assertIn(theirs, commands, "the other vault's hook was removed")
        self.assertNotIn(mine, commands, "this vault's hook was kept")
        self.assertEqual(after.get("statusLine"), status, "the other vault's status line was removed")

    def test_5_a_dropped_skill_with_an_edited_file_stays_whole(self):
        a, b = self.releases({"skills/extra/SKILL.md": SKILL_MD, "skills/extra/references/steps.md": STEPS_MD})
        vault, home = self.box.vault(), self.box.home()
        self.ok(self.box.install(vault, home, first=True, release=a))
        hub = vault / ".brain" / "skills" / "extra"
        skill = hub / "SKILL.md"
        skill.write_text(skill.read_text(encoding="utf-8") + "\nMy own note.\n", encoding="utf-8")
        edited, steps = skill.read_bytes(), (hub / "references" / "steps.md").read_bytes()

        res = self.ok(self.box.install(vault, home, release=b))
        self.assertEqual(skill.read_bytes(), edited, "the edited SKILL.md was lost")
        self.assertEqual((hub / "references" / "steps.md").read_bytes(), steps,
                         "the unedited file of an edited skill was removed, leaving it half")
        link = home / SKILL_DIRS["claude"] / "extra"
        self.assertTrue(is_link(link) and (link / "SKILL.md").is_file(), "the kept skill lost its link")
        self.assertTrue([line for line in res.stdout.splitlines() if "extra" in line and "kept" in line.lower()],
                        "the report does not name extra as kept:\n" + res.stdout)

    def test_6_a_removal_cut_short_is_finished_by_the_next_run(self):
        a, b = self.releases({"skills/extra/SKILL.md": SKILL_MD})
        vault, home = self.box.vault(), self.box.home()
        self.ok(self.box.install(vault, home, first=True, release=a))
        hub = vault / ".brain" / "skills" / "extra"
        copy = home / SKILL_DIRS["claude"] / "extra"
        self.assertTrue(is_link(copy))
        remove_link(copy)
        shutil.copytree(hub, copy)  # as 1.5.0 copies where no link can be made: marked with the vault
        (copy / ".neomyelin-copy").write_text(f"{vault}\n", encoding="utf-8")
        shutil.rmtree(hub)  # the earlier run removed the hub's copy and stopped

        res = self.ok(self.box.install(vault, home, release=b))
        self.assertFalse(os.path.lexists(copy), "the marked copy of the dropped skill is left")
        if "codex" in self.box.harnesses:
            self.assertFalse(os.path.lexists(home / SKILL_DIRS["codex"] / "extra"),
                             "Codex's link to the dropped skill is left")
        self.assertTrue([line for line in removed_lines(res.stdout) if "claude extra" in line],
                        "the report does not name claude extra as removed:\n" + res.stdout)

    def test_7_hooks_are_fixed_before_anything_is_removed(self):
        if os.name != "nt" and hasattr(os, "geteuid") and os.geteuid() == 0:
            self.skipTest("root writes through a read-only file, so the hook file cannot be made unwritable")
        a, b = self.releases({"brain/scripts/zz_old.py": "print('dropped in 1.6.1')\n"})
        vault, home = self.box.vault(), self.box.home()
        self.ok(self.box.install(vault, home, first=True, release=a))
        settings = home / ".claude" / "settings.json"
        data = read_json(settings)
        self.assertIn("SessionStart", data.get("hooks", {}))
        del data["hooks"]["SessionStart"]
        settings.write_text(json.dumps(data, indent=2), encoding="utf-8")
        mode = settings.stat().st_mode
        os.chmod(settings, stat.S_IREAD)
        try:
            res = self.box.install(vault, home, release=b)
        finally:
            os.chmod(settings, mode | stat.S_IWRITE)
        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        self.assertTrue((vault / ".brain" / "scripts" / "zz_old.py").is_file(),
                        "a file was removed before the hooks were fixed")
        self.assertEqual(self.version(vault), "1.6.0")

        self.ok(self.box.install(vault, home, release=b))
        self.assertFalse((vault / ".brain" / "scripts" / "zz_old.py").exists())
        self.assertEqual(self.version(vault), "1.6.1")
        self.assertIn("SessionStart", read_json(settings).get("hooks", {}))

    def test_8_a_broken_install_key_stops_neither_runtime_scripts_nor_an_update(self):
        vault, home = self.box.vault(), self.box.home()
        self.ok(self.box.install(vault, home, first=True))
        path = vault / ".brain" / "config.json"
        cfg = json.loads(path.read_text(encoding="utf-8"))
        cfg["install"] = "oops"
        path.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

        probe = ("import sys\nsys.path.insert(0, sys.argv[1])\nimport config\n"
                 "cfg = config.load()\nprint('loaded', cfg['vault'])\n"
                 "try:\n    config.check_install('oops')\nexcept config.ConfigError as e:\n"
                 "    print('refused', e)\nelse:\n    print('accepted')\n")
        res = subprocess.run([sys.executable, "-c", probe, str(vault / ".brain" / "scripts")],
                             env={**self.box.env, "NEOMYELIN_CONFIG": str(path)}, capture_output=True,
                             text=True, encoding="utf-8", timeout=120)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("loaded", res.stdout)
        self.assertIn("refused", res.stdout, "check_install accepted a broken install key")

        res = self.ok(self.box.install(vault, home))
        self.assertIn("inferred", res.stdout.lower(), "the report does not say the choices were inferred")
        self.assert_choices(vault, scope="user", skills=True, instructions=True, statusline=False)

    def test_9_a_legacy_project_vault_keeps_skills_and_instructions_off_when_it_moves_to_user(self):
        # 1.5.0 vault installed with --scope project --no-skills --no-instructions: nothing at
        # user level says skills or instructions were ever on, so they are recorded off.
        vault, home = self.box.vault(), self.box.home()
        self.ok(self.box.install(vault, home, "--scope", "project", "--no-skills", "--no-instructions",
                                 first=True))
        legacy(vault)
        res = self.ok(self.box.install(vault, home))
        line = next((l for l in res.stdout.splitlines() if "choices:" in l), "")
        self.assertIn("skills off", line, res.stdout)
        self.assertIn("instructions off", line, res.stdout)
        self.assert_choices(vault, scope="project", skills=False, instructions=False)

        self.ok(self.box.install(vault, home, "--scope", "user"))
        for harness in self.box.harnesses:
            path = home / INSTRUCTION_FILES[harness]
            self.assertFalse(path.is_file() and START in path.read_text(encoding="utf-8"),
                             f"--scope user wrote an instruction block the first install left out: {path}")
        for rel in SKILL_DIRS.values():
            self.assertFalse(os.path.lexists(home / rel / "limit"), f"--scope user linked skills into {rel}")
        agy = home / AGY_SKILLS_JSON
        self.assertFalse(agy.is_file() and norm(str(vault)) in norm(agy.read_text(encoding="utf-8")),
                         "--scope user named the hub in agy's skills.json")
        self.assert_hooks_once(vault, home, "user")

    def test_10_the_pythons_spelling_in_a_hook_does_not_rewrite_the_shims(self):
        if os.name != "nt":
            self.skipTest("shims (.cmd files) and backslash paths are Windows-only")
        if not {"codex", "agy"} <= set(self.box.harnesses):
            self.skipTest("Codex and agy (the shimmed harnesses) need a vault path without spaces")
        # Claude's settings name the interpreter with forward slashes, the shims with backslashes
        # (as 1.5.0 wrote them); with no record the Python is read back from those files.
        vault, home = self.box.vault(), self.box.home()
        self.ok(self.box.install(vault, home, first=True))
        first = read_json(home / ".claude" / "settings.json")["hooks"]["SessionStart"][0]["hooks"][0]["command"]
        self.assertTrue(first.startswith('"') and "/" in first.split('"')[1] and "\\" not in first.split('"')[1],
                        f"the fixture's Claude command does not name Python with forward slashes: {first}")
        shims = sorted((vault / ".brain" / "hooks").glob("*.cmd"))
        self.assertTrue(shims, "no shim to check")
        self.assertTrue(all('if exist "' in p.read_text(encoding="utf-8") and "\\" in p.read_text(encoding="utf-8")
                            for p in shims), "the fixture's shims do not name Python with backslashes")
        legacy(vault)
        before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in shims}
        self.ok(self.box.install(vault, home))
        after = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in shims}
        self.assertEqual(before, after, "a shim was rewritten because the Python was spelled differently")

        spec = importlib.util.spec_from_file_location("neomyelin_install_python_of", ROOT / "install.py")
        install = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = install  # its dataclasses look their module up there
        spec.loader.exec_module(install)
        self.assertEqual(install._python_of('"C:/Tools/Python313/python.exe" "C:/v/.brain/scripts/x.py"'),
                         os.path.normpath("C:/Tools/Python313/python.exe"))

    def test_11_an_edit_to_a_file_the_release_still_ships_is_copied_before_it_is_replaced(self):
        vault, home = self.box.vault(), self.box.home()
        self.ok(self.box.install(vault, home, first=True))
        target = vault / ".brain" / "scripts" / "limit.py"
        shipped = target.read_bytes()
        target.write_bytes(shipped + b"print('my own line')\n")
        edited = target.read_bytes()

        res = self.ok(self.box.install(vault, home))
        self.assertEqual(target.read_bytes(), shipped, "the release's bytes were not put back")
        copies = list((vault / ".brain" / ".backup").glob("edited-*/.brain/scripts/limit.py"))
        self.assertTrue(any(p.read_bytes() == edited for p in copies),
                        "the user's edit was replaced without a copy under .brain/.backup/edited-*/")
        named = [l for l in res.stdout.splitlines()
                 if ".brain/scripts/limit.py" in norm(l) and "copied" in l.lower()]
        self.assertTrue(named, "the report does not say limit.py was copied first:\n" + res.stdout)

        # Without a record nothing proves the bytes on disk were an edit (the designed limit):
        # the release's bytes go back and no copy is made or reported.
        (vault / ".brain" / "install-record.json").unlink()
        target.write_bytes(shipped + b"print('another line')\n")
        copies_before = set((vault / ".brain" / ".backup").rglob("limit.py"))
        res = self.ok(self.box.install(vault, home))
        self.assertEqual(target.read_bytes(), shipped)
        self.assertEqual(set((vault / ".brain" / ".backup").rglob("limit.py")), copies_before)
        self.assertFalse([l for l in res.stdout.splitlines() if "limit.py" in l and "copied" in l.lower()],
                         res.stdout)


if __name__ == "__main__":
    unittest.main()
