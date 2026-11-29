"""Acceptance: per-version data steps, and .brain/VERSION written last (Task-32).

Written by an independent test author, not the code's author (AGENTS.md -> Constraints). A step
for version X runs once when a vault moves from below X to X or above, in version order, and
never again; a vault with no recorded version counts as 0.0.0. A failing step stops the run,
leaves the vault readable and the old VERSION, and the next run retries it. A failure late in the
run on any other path (here a hook file that cannot be written) also leaves the old VERSION.

Steps live in a copied release tree with a VERSION file, as brain/migrations/runner.py
describes them (`v<maj>_<min>_<pat>_<name>.py` defining `run(vault, cfg) -> str`); each test
step appends its name to a log outside the vault, so the order and the count of runs show.
Throwaway vault, `--home`, stand-in CLIs; see test_install_choices.py.
"""

from __future__ import annotations

import json
import os
import stat
import tempfile
import unittest
from pathlib import Path

from test_install_choices import Sandbox, read_json, release_tree, state

STEP = '''from pathlib import Path

LOG = Path({log!r})


def run(vault, cfg):
    ready = (Path(vault) / ".brain" / "config.json").is_file()
    with LOG.open("a", encoding="utf-8") as out:
        out.write("{name} " + str(ready) + "\\n")
    {fail}
    return "{name}: converted the test data"
'''
FAIL_UNLESS = '''if not Path({allow!r}).exists():
        raise RuntimeError("disk on fire")'''


class Migrations(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cls.box = Sandbox(Path(cls.tmp.name).resolve())
        cls.n = 0

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def ok(self, res):
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        return res

    def release(self, version: str, steps: dict[str, str] | None = None,
                extra: dict[str, str] | None = None) -> tuple[Path, Path]:
        """A release copy with these steps ({file stem: fail clause}) and a fresh log."""
        Migrations.n += 1
        log = self.box.base / f"log{self.n}.txt"
        files = dict(extra or {})
        for stem, fail in (steps or {}).items():
            name = stem.split("_", 3)[3]
            files[f"brain/migrations/{stem}.py"] = STEP.format(log=str(log), name=name, fail=fail or "pass")
        return release_tree(self.box.base, f"release{self.n}-{version}", version, files), log

    @staticmethod
    def ran(log: Path) -> list[str]:
        return log.read_text(encoding="utf-8").splitlines() if log.is_file() else []

    @staticmethod
    def version(vault: Path) -> str | None:
        path = vault / ".brain" / "VERSION"
        return path.read_text(encoding="utf-8").strip() if path.is_file() else None

    def assert_readable(self, vault: Path) -> None:
        self.assertIsInstance(read_json(vault / ".brain" / "config.json").get("vault"), str)
        self.assertTrue((vault / ".brain" / "scripts" / "memory_context.py").is_file())
        self.assertTrue((vault / "brain.py").is_file())

    def test_1_fresh_vault_runs_every_step_up_to_the_release_in_order_once(self):
        release, log = self.release("2.0.0", {"v2_0_0_gamma": None, "v1_7_0_beta": None,
                                              "v1_5_0_alpha": None, "v2_0_0_delta": None})
        vault, home = self.box.vault(), self.box.home()
        res = self.ok(self.box.install(vault, home, first=True, release=release))
        # No recorded version counts as 0.0.0; same version by name; after the config is written.
        self.assertEqual(self.ran(log), ["alpha True", "beta True", "delta True", "gamma True"])
        for name in ("alpha", "beta", "delta", "gamma"):
            self.assertIn(f"{name}: converted the test data", res.stdout, "the report does not say what the step did")
        self.assertEqual(self.version(vault), "2.0.0")

        before = state(vault, home)
        self.ok(self.box.install(vault, home, release=release))
        self.assertEqual(len(self.ran(log)), 4, "a step ran again")
        self.assertEqual(before, state(vault, home), "a second run with the same inputs wrote something")

        # Recorded, not only gated by VERSION: a run that lost VERSION (a dev checkout removes it)
        # still never runs a finished step again.
        (vault / ".brain" / "VERSION").unlink()
        self.ok(self.box.install(vault, home, release=release))
        self.assertEqual(len(self.ran(log)), 4, "a finished step ran again once VERSION was gone")
        self.assertEqual(self.version(vault), "2.0.0")

    def test_2_moving_up_runs_only_the_steps_above_the_old_version(self):
        vault, home = self.box.vault(), self.box.home()
        old, _ = self.release("1.6.0")
        self.ok(self.box.install(vault, home, first=True, release=old))
        self.assertEqual(self.version(vault), "1.6.0")
        new, log = self.release("2.0.0", {"v1_5_0_older": None, "v1_6_0_same": None,
                                          "v1_7_0_next": None, "v2_0_0_top": None})
        self.ok(self.box.install(vault, home, release=new))
        self.assertEqual(self.ran(log), ["next True", "top True"])
        self.assertEqual(self.version(vault), "2.0.0")

    def test_3_a_step_above_the_release_version_does_not_run(self):
        release, log = self.release("2.0.0", {"v2_0_0_now": None, "v2_1_0_later": None})
        vault, home = self.box.vault(), self.box.home()
        self.ok(self.box.install(vault, home, first=True, release=release))
        self.assertEqual(self.ran(log), ["now True"])
        self.assertEqual(self.version(vault), "2.0.0")

    def test_4_failing_step_stops_keeps_old_version_and_is_retried(self):
        vault, home = self.box.vault(), self.box.home()
        old, _ = self.release("1.6.0")
        self.ok(self.box.install(vault, home, first=True, release=old))
        allow = self.box.base / f"allow{self.n}"
        new, log = self.release("2.0.0", {"v1_7_0_first": None,
                                          "v1_8_0_boom": FAIL_UNLESS.format(allow=str(allow)),
                                          "v1_9_0_after": None})
        res = self.box.install(vault, home, release=new)
        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        self.assertIn("boom", res.stderr, "the error does not name the step")
        self.assertIn("disk on fire", res.stderr, "the error does not carry the step's error")
        self.assertEqual(self.ran(log), ["first True", "boom True"], "the run did not stop at the failing step")
        self.assertEqual(self.version(vault), "1.6.0", "a half-done update claims the new version")
        self.assert_readable(vault)

        allow.write_text("ok\n", encoding="utf-8")  # whatever made it fail is fixed
        self.ok(self.box.install(vault, home, release=new))
        self.assertEqual(self.ran(log), ["first True", "boom True", "boom True", "after True"],
                         "the retry did not run the failed step once more and the rest once")
        self.assertEqual(self.version(vault), "2.0.0")

    def test_5_a_late_hook_file_failure_leaves_the_old_version(self):
        if os.name != "nt" and hasattr(os, "geteuid") and os.geteuid() == 0:
            self.skipTest("root writes through a read-only file")
        vault, home = self.box.vault(), self.box.home()
        old, _ = self.release("1.6.0")
        self.ok(self.box.install(vault, home, first=True, release=old))
        # The new release changes a vault file (written first) and the update turns the status
        # line on, which must rewrite Claude's settings, which cannot be written.
        new, _ = self.release("2.0.0", extra={"brain/scripts/new_in_two.py": "print('new')\n"})
        settings = home / ".claude" / "settings.json"
        mode = settings.stat().st_mode
        os.chmod(settings, stat.S_IREAD)
        try:
            res = self.box.install(vault, home, "--statusline", release=new)
        finally:
            os.chmod(settings, mode | stat.S_IWRITE)
        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        self.assertTrue(res.stderr.strip(), "a failed update gave no reason")
        self.assertEqual(self.version(vault), "1.6.0", "a half-done update claims the new version")
        self.assert_readable(vault)

        self.ok(self.box.install(vault, home, "--statusline", release=new))
        self.assertEqual(self.version(vault), "2.0.0")
        self.assertIn("statusline.py", json.dumps(read_json(settings).get("statusLine")))

    def test_6_a_misnamed_step_file_is_refused_before_any_write(self):
        vault, home = self.box.vault(), self.box.home()
        old, _ = self.release("1.6.0")
        self.ok(self.box.install(vault, home, first=True, release=old))
        new, _ = self.release("2.0.0", extra={"brain/migrations/convert_things.py": "def run(v, c):\n    return 'x'\n"})
        before = state(vault, home)
        res = self.box.install(vault, home, release=new)
        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        self.assertIn("convert_things", res.stderr)
        self.assertEqual(before, state(vault, home), "a refused run wrote something")


if __name__ == "__main__":
    unittest.main()
