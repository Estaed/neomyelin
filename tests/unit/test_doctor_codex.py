"""doctor.check_codex_approval: NeoMyelin's Codex hooks that Codex has not approved, so skips silently."""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("neomyelin_doctor_codex", ROOT / "brain/scripts/doctor.py")
doctor = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = doctor
SPEC.loader.exec_module(doctor)
import render_hooks  # noqa: E402  (doctor.py put brain/scripts on sys.path)

NAMES = {"user_name": "Alex", "assistant_name": "Nova", "language": "English"}


def toml_key(text: str) -> str:
    return "'" + text + "'"  # a TOML literal string: backslashes stay as they are


class CodexApprovalTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        if os.name == "nt" and re.search(r"\s", str(base)):
            self.skipTest("Windows: Codex hooks need a vault path without spaces")
        self.root, self.home = base / "vault", base / "home"
        (self.root / ".brain").mkdir(parents=True)
        self.write_config(["claude", "codex"])
        which = patch.object(doctor.shutil, "which", lambda name: f"/bin/{name}")
        which.start()
        self.addCleanup(which.stop)
        self.hooks_file = render_hooks.settings_path("codex", "user", self.home, self.root)
        self.hooks_file.parent.mkdir(parents=True, exist_ok=True)
        data = render_hooks.merge("codex", {}, self.root, sys.executable)
        # Another tool's hook in the same file: never ours to report.
        data["hooks"].setdefault("Stop", []).append({"hooks": [{"type": "command", "command": "other-tool stop"}]})
        self.hooks_file.write_text(json.dumps(data), encoding="utf-8")
        self.ours = [(event, g, i) for event, groups in data["hooks"].items()
                     for g, group in enumerate(groups) for i, hook in enumerate(group["hooks"])
                     if "other-tool" not in hook["command"]]
        self.assertTrue(self.ours)

    def write_config(self, harnesses: list[str]) -> None:
        (self.root / ".brain" / "config.json").write_text(json.dumps(
            {**NAMES, "vault": str(self.root), "harnesses": harnesses}), encoding="utf-8")

    def approve(self, entries) -> None:
        lines = ["[hooks.state]", ""]
        for event, g, i in entries:
            snake = re.sub(r"(?<!^)(?=[A-Z])", "_", event).lower()
            lines += [f"[hooks.state.{toml_key(f'{self.hooks_file}:{snake}:{g}:{i}')}]",
                      'trusted_hash = "sha256:00"', ""]
        config = self.home / ".codex" / "config.toml"
        config.write_text("\n".join(lines), encoding="utf-8")
        later = time.time() + 5
        os.utime(config, (later, later))

    def test_every_hook_approved_is_ok(self):
        self.approve(self.ours)
        status, detail = doctor.check_codex_approval(self.root, self.home)
        self.assertEqual(status, doctor.OK, detail)

    def test_a_hook_without_a_trust_entry_is_named(self):
        self.approve(self.ours[1:])
        status, detail = doctor.check_codex_approval(self.root, self.home)
        self.assertEqual(status, doctor.WARNING)
        self.assertIn(f"{self.ours[0][0]} (user)", detail)
        self.assertIn("/hooks", detail)

    def test_no_config_toml_means_nothing_is_approved(self):
        status, detail = doctor.check_codex_approval(self.root, self.home)
        self.assertEqual(status, doctor.WARNING)
        self.assertIn("/hooks", detail)

    def test_a_hook_file_newer_than_the_approvals_is_a_warning(self):
        self.approve(self.ours)
        later = time.time() + 60
        os.utime(self.hooks_file, (later, later))
        status, detail = doctor.check_codex_approval(self.root, self.home)
        self.assertEqual(status, doctor.WARNING)
        self.assertIn("changed after Codex last saved", detail)

    def test_codex_not_configured_or_not_installed_is_ok(self):
        self.write_config(["claude"])
        self.assertEqual(doctor.check_codex_approval(self.root, self.home)[0], doctor.OK)
        self.write_config(["claude", "codex"])
        with patch.object(doctor.shutil, "which", lambda name: None):
            self.assertEqual(doctor.check_codex_approval(self.root, self.home)[0], doctor.OK)

    def test_a_vault_with_no_codex_hooks_is_ok(self):
        self.hooks_file.unlink()
        self.assertEqual(doctor.check_codex_approval(self.root, self.home)[0], doctor.OK)


if __name__ == "__main__":
    unittest.main()
