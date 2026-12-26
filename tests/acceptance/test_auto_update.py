"""Exercise the background updater with synthetic releases and isolated vaults."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from test_install import ROOT, fake_cli, snapshot
from test_install_choices import choices, release_tree
from test_update_command import release_zip, version_of

OLD, NEW, MAJOR = "1.6.0", "1.6.1", "2.0.0"

WORKER = """
import json
import subprocess
import sys
import urllib.request
from pathlib import Path
from unittest.mock import patch

vault, version, archive, bad_checksum, mode = sys.argv[1:]
vault = Path(vault)
sys.path.insert(0, str(vault / ".brain" / "scripts"))
import config
import updates
import update

page = updates.PAGE + "v" + version
downloads = []


def download(url, limit):
    name = url.rsplit("/", 1)[-1]
    downloads.append(name)
    asset = f"neomyelin-v{version}.zip"
    if name not in (asset, asset + ".sha256") or not archive:
        raise AssertionError(f"unexpected download: {url}")
    path = Path(archive).with_name(name)
    return path.read_bytes() + (b"corrupt" if name == asset and bad_checksum == "True" else b"")


with (
    patch.object(urllib.request.OpenerDirector, "open", side_effect=AssertionError("unexpected network")),
    patch.object(updates, "fetch_latest", return_value=({"version": version, "url": page}, None)),
    patch.object(update, "download", side_effect=download),
):
    competing = None
    if mode == "manual-overlap":
        install = update.run_installer

        def install_while_auto_runs(*args):
            global competing
            process = subprocess.run(
                [sys.executable, __file__, str(vault), version, archive, "False", "--auto"],
                capture_output=True, text=True, encoding="utf-8", timeout=20, check=True,
            )
            competing = json.loads(next(line.removeprefix("RESULT ") for line in process.stdout.splitlines()
                                        if line.startswith("RESULT ")))
            if updates.installed_version(vault) != "1.6.0":
                raise AssertionError("automatic updater changed the version during the manual update")
            return install(*args)

        with patch.object(update, "run_installer", side_effect=install_while_auto_runs):
            code = update.main(["--vault", str(vault), "--zip", archive])
    else:
        code = updates.main([mode, "--vault", str(vault)])

    cfg = config.load(vault / ".brain" / "config.json")
    with patch.object(updates.subprocess, "Popen", side_effect=AssertionError("unexpected worker launch")):
        notices = [updates.session_notice(cfg), updates.session_notice(cfg)]
    print("RESULT " + json.dumps(
        {"code": code, "notices": notices, "downloads": downloads, "competing": competing},
    ))
"""


class AutoUpdateAcceptance(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temporary = tempfile.TemporaryDirectory(prefix="nm-auto-update-")
        cls.addClassCleanup(temporary.cleanup)
        cls.base = Path(temporary.name).resolve()
        cls.old = release_tree(cls.base, "old", OLD)
        cls.new = release_zip(cls.base / "new", NEW, product=True)
        cls.driver = cls.base / "worker.py"
        cls.driver.write_text(WORKER, encoding="utf-8")

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=self.base)
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name)
        self.vault, self.home, temp = base / "vault", base / "home", base / "tmp"
        for path in (self.vault, self.home, temp):
            path.mkdir()
        stand_in = base / "stand_in.py"
        stand_in.write_text("raise SystemExit(0)\n", encoding="utf-8")
        fake_cli(base / "bin", "claude", stand_in)
        self.env = {key: value for key, value in os.environ.items()
                    if not key.upper().startswith("NEOMYELIN_") and key.upper() != "NO_PROXY"}
        self.env.update(
            HOME=str(self.home), USERPROFILE=str(self.home), TMP=str(temp), TEMP=str(temp), TMPDIR=str(temp),
            PATH=str(base / "bin") + os.pathsep + self.env.get("PATH", ""),
            PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1",
            HTTP_PROXY="http://127.0.0.1:9", HTTPS_PROXY="http://127.0.0.1:9",
        )
        initial = base / "config.json"
        initial.write_text(json.dumps({
            "user_name": "Sam", "assistant_name": "Echo", "language": "English", "harnesses": ["claude"],
        }), encoding="utf-8")
        self.run_python(
            self.old / "install.py", "--vault", self.vault, "--home", self.home,
            "--config", initial, "--scope", "project", "--no-skills", "--no-instructions", "--no-statusline",
        )
        self.config = self.vault / ".brain" / "config.json"
        self.note = self.vault / "Synthetic note.md"
        self.note.write_bytes(b"# Synthetic note\n\nKeep this text.\n")
        self.assertEqual(version_of(self.vault), OLD)

    def run_python(self, *args):
        result = subprocess.run([sys.executable, *map(str, args)], cwd=ROOT, env=self.env,
                                capture_output=True, text=True, encoding="utf-8", timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout

    def worker(self, version=NEW, archive=None, *, bad_checksum=False, mode="--auto"):
        output = self.run_python(self.driver, self.vault, version, archive or "", bad_checksum, mode)
        return json.loads(next(line.removeprefix("RESULT ") for line in output.splitlines()
                               if line.startswith("RESULT ")))

    def test_same_major_updates_by_default_and_reports_success_once(self):
        before = choices(self.vault)
        note = self.note.read_bytes()
        self.assertNotIn("auto_update", json.loads(self.config.read_text(encoding="utf-8")))
        result = self.worker(archive=self.new)
        self.assertEqual(result["code"], 0, result)
        self.assertEqual(version_of(self.vault), NEW)
        self.assertEqual(choices(self.vault), before)
        self.assertEqual(self.note.read_bytes(), note)
        first, second = result["notices"]
        for message in first:
            self.assertIn(NEW, message)
            self.assertRegex(message.lower(), r"updated|installed")
        self.assertEqual(second, ["", ""])

    def assert_notice_only(self, version, *, mode="--auto"):
        before = snapshot(self.vault, self.home)
        result = self.worker(version, mode=mode)
        self.assertEqual(result["code"], 0, result)
        self.assertEqual(result["downloads"], [])
        self.assertEqual(snapshot(self.vault, self.home), before)
        for notice in result["notices"]:
            self.assertTrue(all(version in message for message in notice), notice)

    def test_opt_out_still_offers_the_release(self):
        config = json.loads(self.config.read_text(encoding="utf-8"))
        config["auto_update"] = False
        self.config.write_text(json.dumps(config), encoding="utf-8")
        self.assert_notice_only(NEW)

    def test_major_upgrade_stays_notice_only(self):
        self.assert_notice_only(MAJOR)

    def test_explicit_check_stays_notice_only(self):
        self.assert_notice_only(NEW, mode="--check")

    def test_checksum_failure_preserves_the_install_and_is_reported(self):
        before = snapshot(self.vault, self.home)
        result = self.worker(archive=self.new, bad_checksum=True)
        self.assertEqual(snapshot(self.vault, self.home), before)
        self.assertEqual(version_of(self.vault), OLD)
        self.assertIn(self.new.name, result["downloads"])
        for message in result["notices"][0]:
            self.assertIn(NEW, message)
            self.assertRegex(message.lower(), r"fail|could not|couldn't")

    def test_manual_installer_excludes_the_background_update(self):
        note = self.note.read_bytes()
        result = self.worker(archive=self.new, mode="manual-overlap")
        self.assertEqual(result["code"], 0, result)
        self.assertEqual(result["competing"]["downloads"], [])
        self.assertEqual(version_of(self.vault), NEW)
        self.assertEqual(self.note.read_bytes(), note)
