"""Acceptance: the installer's file record, and removing what a newer release dropped (Task-32).

Written by an independent test author, not the code's author (AGENTS.md -> Constraints): removal
deletes files in the user's vault and links in their harness skill folders, a path that can lose
data. A file an older release installed and the new one no longer ships is gone, unless the user
edited it, in which case it is kept and the report names it; the user's own files are never
touched. Two release copies (A ships an extra script, an extra script the user will edit, and an
extra skill; B lacks all three) stand in for two releases. Throwaway vault, `--home`, stand-in
CLIs; see test_install_choices.py.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path

from test_install_choices import SKILL_DIRS, Sandbox, read_json, release_tree, state

DROPPED = ".brain/scripts/dropped_tool.py"
EDITED = ".brain/scripts/edited_tool.py"
SKILL = "dropped-skill"
EXTRA = {
    "brain/scripts/dropped_tool.py": "print('a tool release A ships and B drops')\n",
    "brain/scripts/edited_tool.py": "print('a tool the user will edit')\n",
    f"skills/{SKILL}/SKILL.md": f"---\nname: {SKILL}\ndescription: A skill release A ships and B drops.\n---\n\nBody.\n",
}
RECORD = ".brain/install-record.json"
NOT_RECORDED = (".brain/config.json", ".brain/VERSION", ".brain/patterns.md", ".brain/skills.json",
                RECORD, "AGENTS.md")


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class OwnedFiles(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cls.box = Sandbox(Path(cls.tmp.name).resolve())
        cls.a = release_tree(cls.box.base, "release-a", "1.6.0", EXTRA)
        cls.b = release_tree(cls.box.base, "release-b", "1.7.0")

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def ok(self, res):
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        return res

    def files(self, vault: Path) -> dict[str, str]:
        record = read_json(vault / RECORD)
        self.assertIsInstance(record.get("files"), dict, record)
        return record["files"]

    def test_1_record_holds_what_install_wrote_with_its_hashes(self):
        vault, home = self.box.vault(), self.box.home()
        self.ok(self.box.install(vault, home, first=True, release=self.a))
        files = self.files(vault)

        # Everything copied from brain/ into .brain/, the rendered SKILL.md files, the engine,
        # the instruction copies and (Windows, Codex/agy) the hook shims.
        shipped = [p.relative_to(self.a / "brain").as_posix() for p in (self.a / "brain").rglob("*")
                   if p.is_file() and "__pycache__" not in p.parts]
        for rel in shipped:
            self.assertIn(".brain/" + rel, files)
        for rel in ("brain.py", ".brain/skills/limit/SKILL.md", f".brain/skills/{SKILL}/SKILL.md",
                    ".brain/instructions/claude.md"):
            self.assertIn(rel, files)
        # The hook shims: on Windows Codex and agy run a generated .cmd in .brain/hooks/, which
        # brain/ does not ship, so only the record can say it is install's. Elsewhere none is written.
        shims = sorted(p.relative_to(vault).as_posix() for p in (vault / ".brain" / "hooks").glob("*.cmd"))
        if os.name == "nt" and {"codex", "agy"} <= set(self.box.harnesses):
            self.assertTrue(shims, "no hook shim was written for Codex or agy")
            for rel in shims:
                self.assertIn(rel, files, "a hook shim is missing from the record")
        else:
            self.assertEqual([k for k in files if k.endswith(".cmd")], [], "a .cmd shim recorded off Windows")

        # Hashes as written, and nothing that is the user's once placed.
        for rel, digest in files.items():
            self.assertTrue((vault / rel).is_file(), rel)
            self.assertEqual(sha(vault / rel), digest, rel)
            self.assertTrue(rel == "brain.py" or rel.startswith(".brain/"), f"recorded outside .brain/: {rel}")
        for rel in NOT_RECORDED:
            self.assertNotIn(rel, files)

        before = state(vault, home)
        self.ok(self.box.install(vault, home, release=self.a))
        self.assertEqual(before, state(vault, home), "a second run from the same release wrote something")

    def test_2_update_removes_the_dropped_keeps_the_edited_and_the_users_own(self):
        vault, home = self.box.vault(), self.box.home()
        codex_own = home / SKILL_DIRS["codex"] / SKILL / "SKILL.md"  # the user's folder under that name
        if "codex" in self.box.harnesses:
            codex_own.parent.mkdir(parents=True)
            codex_own.write_text("---\nname: dropped-skill\ndescription: mine\n---\n\nMine.\n", encoding="utf-8")
        self.ok(self.box.install(vault, home, first=True, release=self.a))
        claude_link = home / SKILL_DIRS["claude"] / SKILL
        self.assertTrue(os.path.lexists(claude_link), "release A did not link its extra skill")

        edited = vault / EDITED
        edited.write_text(edited.read_text(encoding="utf-8") + "print('my change')\n", encoding="utf-8")
        edited_bytes = edited.read_bytes()
        own = {vault / ".brain/scripts/my_own.py": b"print('mine')\n",
               vault / ".brain/skills/my-skill/SKILL.md": b"---\nname: my-skill\ndescription: mine\n---\n\nMine.\n"}
        for path, data in own.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        codex_bytes = codex_own.read_bytes() if codex_own.is_file() else None

        res = self.ok(self.box.install(vault, home, release=self.b))
        self.assertFalse((vault / DROPPED).exists(), "a dropped file the user never changed is still there")
        self.assertFalse((vault / f".brain/skills/{SKILL}/SKILL.md").exists(), "the dropped skill is still in the hub")
        self.assertFalse(os.path.lexists(claude_link), "the dropped skill's link in Claude's skill folder is left")
        self.assertEqual(edited.read_bytes(), edited_bytes, "the user's edit of a dropped file was lost")
        for path, data in own.items():
            self.assertEqual(path.read_bytes(), data, f"the user's own file changed: {path}")
        if codex_bytes is not None:
            self.assertEqual(codex_own.read_bytes(), codex_bytes, "the user's own skill folder was touched")
        self.assertTrue((vault / ".brain/skills/limit/SKILL.md").is_file())
        self.assertTrue((home / SKILL_DIRS["claude"] / "limit" / "SKILL.md").is_file())
        self.assertIn("dropped_tool.py", res.stdout, "the report does not name the removed file")
        kept = [line for line in res.stdout.splitlines() if "edited_tool.py" in line]
        self.assertTrue(kept, "the report does not name the kept, edited file:\n" + res.stdout)
        self.assertNotIn(DROPPED, self.files(vault))

        before = state(vault, home)
        self.ok(self.box.install(vault, home, release=self.b))
        self.assertEqual(before, state(vault, home), "a second run from the new release wrote something")
        self.assertEqual(edited.read_bytes(), edited_bytes)

    def test_3_a_vault_without_a_record_removes_nothing_and_its_record_starts(self):
        vault, home = self.box.vault(), self.box.home()
        self.ok(self.box.install(vault, home, first=True, release=self.a))
        (vault / RECORD).unlink()  # as a vault installed before this release has none

        res = self.ok(self.box.install(vault, home, release=self.b))
        self.assertTrue((vault / DROPPED).is_file(), "a vault with no record lost a file")
        self.assertTrue((vault / f".brain/skills/{SKILL}/SKILL.md").is_file())
        self.assertTrue(any("record" in line.lower() and "start" in line.lower()
                            for line in res.stdout.splitlines()),
                        "the report does not say the record starts now:\n" + res.stdout)
        files = self.files(vault)
        self.assertIn(".brain/scripts/config.py", files)
        for rel, digest in files.items():
            self.assertEqual(sha(vault / rel), digest, rel)

        # What the record never held stays the user's: a later update does not remove it.
        self.ok(self.box.install(vault, home, release=self.b))
        self.assertTrue((vault / DROPPED).is_file())


if __name__ == "__main__":
    unittest.main()
