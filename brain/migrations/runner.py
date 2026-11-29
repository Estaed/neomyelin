#!/usr/bin/env python3
"""Per-version steps on a vault's data, run by install.py when a vault moves to a newer release.

A release that changes the format of something in the vault (1.8.0: recall's JSON index to
SQLite) ships one step file in this folder, named for the version that needs it:

    v<major>_<minor>_<patch>_<what>.py      e.g. v1_8_0_recall_sqlite.py

and defining

    def run(vault: Path, cfg: dict) -> str

which does the work and returns one plain line saying what it did (the install report shows it).
`cfg` is the vault's config as install.py just wrote it. A step raises to fail; install.py then
stops, names the step and its error, and leaves `.brain/VERSION` as it was, so the next run of
install.py tries it again.

When it runs: a step for version X runs when the vault moves from a version below X to X or
above, in version order (steps of one version by name), once. install.py records each step that
finished in the vault's install record and never runs it again. A vault with no recorded version
counts as 0.0.0, so a fresh vault runs every step too: a step must be safe on a vault that never
had the old format and safe to run twice. A copy without a release version (a dev checkout) runs
every step above the vault's version that has not run.

Any other .py file here besides this runner is refused, so a misnamed step never goes unrun.
"""
from __future__ import annotations

from dataclasses import dataclass
import importlib.util
from pathlib import Path
import re

FOLDER = Path(__file__).resolve().parent
RUNNER = Path(__file__).name
STEP_NAME = re.compile(r'v(\d{1,9})_(\d{1,9})_(\d{1,9})_([a-z0-9][a-z0-9_]*)\.py', re.ASCII)


@dataclass(frozen=True)
class Step:
    version: tuple[int, int, int]
    id: str      # the file name without .py; what the install record keeps
    path: Path

    @property
    def label(self) -> str:
        return f"{'.'.join(map(str, self.version))} {self.id}"


class StepFailed(Exception):
    """A step raised or returned no line; install.py stops and reports it."""

    def __init__(self, step: Step, error: str):
        super().__init__(f'step {step.label} failed: {error}')
        self.step, self.error = step, error


def steps(folder: Path = FOLDER) -> list[Step]:
    """Every step in `folder`, in the order they run. Raises ValueError on a .py file that is not
    a step and not this runner."""
    found = []
    for path in sorted(folder.glob('*.py')) if folder.is_dir() else []:
        if path.name in (RUNNER, '__init__.py'):
            continue
        match = STEP_NAME.fullmatch(path.name)
        if match is None:
            raise ValueError(f'{path} is not named like a step (v<major>_<minor>_<patch>_<what>.py); '
                             'rename it or remove it, nothing was written')
        found.append(Step((int(match[1]), int(match[2]), int(match[3])), path.stem, path))
    return sorted(found, key=lambda step: (step.version, step.id))


def pending(all_steps: list[Step], old: tuple[int, int, int], new: tuple[int, int, int] | None,
            done: set[str]) -> list[Step]:
    """The steps a move from `old` to `new` needs (new None: no release version, every step above
    `old`), minus those already done, in run order."""
    return [step for step in all_steps
            if old < step.version and (new is None or step.version <= new) and step.id not in done]


def run(step: Step, vault: Path, cfg: dict) -> str:
    """Run one step; its report line. Raises StepFailed."""
    try:
        spec = importlib.util.spec_from_file_location(f'neomyelin_step_{step.id}', step.path)
        if spec is None or spec.loader is None:
            raise ImportError(f'cannot load {step.path}')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        function = getattr(module, 'run', None)
        if not callable(function):
            raise AttributeError(f'{step.path.name} defines no run(vault, cfg)')
        line = function(vault, dict(cfg))
    except (Exception, SystemExit) as exc:  # noqa: BLE001 - a step's error is reported, never raised raw
        raise StepFailed(step, f'{type(exc).__name__}: {exc}') from exc
    if not isinstance(line, str) or not line.strip():
        raise StepFailed(step, 'it returned no report line (run must return a str saying what it did)')
    return ' '.join(line.split())
