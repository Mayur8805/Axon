"""Best-effort yt-dlp version check + update before any YouTube download.

Follows the same pattern used by ani-cli in video/ani_cli.py: read the
installed version, run a pip upgrade (never raises on failure), and log the
result. This keeps yt-dlp current so YouTube page/player changes don't break
downloads with ``The page needs to be reloaded`` or similar extractor errors.

Notes:
- pip is invoked as ``sys.executable -m pip`` so the upgrade targets the
  interpreter the server actually runs on, not whatever ``pip`` happens to be
  first on PATH (e.g. a different virtualenv).
- On PEP 668 "externally managed" systems (Ubuntu/Debian system Python) a
  plain ``pip install`` is refused, so a failed attempt is retried with
  ``--user --break-system-packages``.
- The check runs at most once per hour per process: spawning pip on every
  download is slow, and the running process keeps its already-imported
  yt_dlp regardless — an on-disk upgrade only takes effect after a restart
  (uvicorn --reload does not watch site-packages).
"""

from __future__ import annotations

import subprocess
import sys
import time

_CHECK_INTERVAL_SECONDS = 3600
_last_check_ts: float = 0.0


def _yt_dlp_version() -> str:
    """Return the installed yt-dlp version string, or ``""`` on failure."""
    try:
        import yt_dlp
        return getattr(yt_dlp.version, "__version__", "") or ""
    except Exception:
        return ""


def _yt_dlp_version_on_disk() -> str:
    """Return the yt-dlp version visible to a fresh interpreter.

    The running process keeps the yt_dlp module it imported at startup, so
    re-reading ``yt_dlp.version`` in-process would never show an upgrade.
    """
    try:
        result = subprocess.run(
            [sys.executable, "-c", "import yt_dlp; print(yt_dlp.version.__version__)"],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (subprocess.SubprocessError, OSError):
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


def _update_yt_dlp() -> bool:
    """Run ``pip install -U yt-dlp``. Best-effort: never raises."""
    base = [sys.executable, "-m", "pip", "install", "-U", "yt-dlp"]
    attempts = [base, base + ["--user", "--break-system-packages"]]
    for cmd in attempts:
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        except (subprocess.SubprocessError, OSError) as exc:
            print(f"[yt-dlp] update skipped ({type(exc).__name__})")
            continue
        if result.returncode == 0:
            return True
        print(
            f"[yt-dlp] update attempt failed: "
            f"{(result.stderr or result.stdout).strip()[:200]}"
        )
    return False


def ensure_yt_dlp_updated() -> None:
    """Check for a yt-dlp update before a YouTube download (throttled).

    A failed update never blocks the download — the download still runs with
    whatever version is installed.
    """
    global _last_check_ts
    now = time.monotonic()
    if now - _last_check_ts < _CHECK_INTERVAL_SECONDS:
        return
    _last_check_ts = now

    before = _yt_dlp_version()
    if not _update_yt_dlp():
        return
    after = _yt_dlp_version_on_disk()
    if before and after and before != after:
        print(f"[yt-dlp] updated {before} -> {after} (effective after restart)")
    elif after:
        print(f"[yt-dlp] up to date ({after})")
