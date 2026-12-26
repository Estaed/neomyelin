"""Local hook evidence. Only the modification times of eight fixed, empty files matter."""
from __future__ import annotations

from pathlib import Path
import stat
import time

EVENTS = {"PreToolUse": "Git", "Stop": "receipt", "UserPromptSubmit": "receipt", "PostToolUse": "receipt"}
STATE = Path(".state") / "hook_health"
RECENT = 7 * 24 * 3600
DAMAGED = "Check .brain/.state/hook_health for damaged markers or missing permissions."


def record(event: str, failed: bool = False) -> None:
    """Keep the latest failure even if the next call succeeds. No logs or shared counters."""
    if event not in EVENTS:
        return
    folder = Path(__file__).resolve().parent.parent / STATE
    folder.mkdir(parents=True, exist_ok=True)
    if not stat.S_ISDIR(folder.lstat().st_mode):
        return
    marker = folder / (event + (".failed" if failed else ".ok"))
    try:
        info = marker.lstat()
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISREG(info.st_mode) or info.st_size:
            return
    marker.touch()


def evidence(root: Path) -> tuple[bool, str]:
    """Return (warn, detail). Never copy state contents or filesystem errors into doctor."""
    folder = root / ".brain" / STATE
    try:
        if not stat.S_ISDIR(folder.lstat().st_mode):
            return True, DAMAGED
    except FileNotFoundError:
        return False, "No hook calls recorded yet."
    except OSError:
        return True, DAMAGED
    cutoff = time.time() - RECENT
    fired, failures = [], []
    damaged = False
    for event, hook in EVENTS.items():
        latest = 0
        for suffix in (".failed", ".ok"):
            try:
                info = (folder / (event + suffix)).lstat()
            except FileNotFoundError:
                continue
            except OSError:
                damaged = True
                continue
            if not stat.S_ISREG(info.st_mode) or info.st_size:
                damaged = True
                continue
            latest = max(latest, info.st_mtime)
            if suffix == ".failed" and info.st_mtime >= cutoff:
                failures.append(f"{hook} {event} {time.strftime('%m-%d %H:%M', time.localtime(info.st_mtime))}")
        if latest:
            fired.append(f"{event} {time.strftime('%m-%d %H:%M', time.localtime(latest))}")
    if failures:
        return True, ("Hook failures (7 days): " + ", ".join(failures)
                      + ". Check config and state permissions. Restore scripts with install.py.")
    if damaged:
        return True, DAMAGED
    return False, "Last hook calls: " + (", ".join(fired) or "none recorded yet")
