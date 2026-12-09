"""Settings -> Updates: get the latest Loose Cut from GitHub without a terminal.

Uses the folder's own git checkout (the `.git` folder that came with the copy). `git pull
--ff-only` never overwrites your data: studio_data/ and Campaigns/ aren't part of the code.
New Python packages are installed when the requirements file changed. Loose Cut then restarts
itself (exit code 3; `python -m studio app` relaunches it).
"""
from __future__ import annotations

import logging
import shutil
import subprocess
import sys
from pathlib import Path

log = logging.getLogger("updater")
ROOT = Path(__file__).resolve().parent.parent
NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0    # no flashing console windows


class UpdateError(RuntimeError):
    pass


def _git(*args: str, timeout: int = 120) -> str:
    git = shutil.which("git")
    if not git:
        raise UpdateError("Git isn't installed. Install it once (in PowerShell: winget install -e --id Git.Git), "
                          "then restart Loose Cut.")
    if not (ROOT / ".git").exists():
        raise UpdateError("This folder isn't a git copy of Loose Cut, so it can't update itself. "
                          "Copy the whole folder including the hidden .git folder.")
    r = subprocess.run([git, *args], cwd=ROOT, capture_output=True, text=True, timeout=timeout, creationflags=NO_WINDOW)
    if r.returncode != 0:
        raise UpdateError((r.stderr or r.stdout).strip()[-400:] or f"git {args[0]} failed")
    return r.stdout.strip()


def branch() -> str:
    return _git("rev-parse", "--abbrev-ref", "HEAD")


def check() -> dict:
    """{"behind": n, "changes": [commit titles], "current": short id}"""
    b = branch()
    try:
        _git("fetch", "--quiet", "origin", b, timeout=180)
    except UpdateError as e:
        raise UpdateError(f"Couldn't reach GitHub: {e}") from None
    behind = int(_git("rev-list", "--count", f"HEAD..origin/{b}") or 0)
    changes = _git("log", "--format=%s", f"HEAD..origin/{b}").splitlines() if behind else []
    return {"behind": behind, "changes": changes[:30], "current": _git("rev-parse", "--short", "HEAD"), "branch": b}


def apply() -> dict:
    """Pull the update and install new packages. The caller restarts Loose Cut afterwards."""
    b = branch()
    before = _git("rev-parse", "HEAD")
    try:
        _git("pull", "--ff-only", "--quiet", "origin", b, timeout=300)
    except UpdateError as e:
        msg = str(e)
        if "local changes" in msg or "overwritten" in msg:
            raise UpdateError("Some code files were changed on this PC, so the update would overwrite them. "
                              "Ask Claude to update it once.") from None
        raise
    after = _git("rev-parse", "HEAD")
    changed = _git("diff", "--name-only", before, after).splitlines() if before != after else []
    installed = False
    if any(f.startswith("requirements") for f in changed):
        r = subprocess.run([sys.executable, "-m", "pip", "install", "--quiet", "--disable-pip-version-check", "--retries", "10",
                            "--timeout", "90", "-r", str(ROOT / "requirements-studio.txt")],
                           capture_output=True, text=True, timeout=1800, creationflags=NO_WINDOW)
        if r.returncode != 0:
            raise UpdateError("The update is in, but new packages didn't install: " + (r.stderr or r.stdout)[-300:]
                              + " Run windows\\setup.bat once.")
        installed = True
    return {"updated": before != after, "files": len(changed), "packages": installed, "current": after[:7]}
