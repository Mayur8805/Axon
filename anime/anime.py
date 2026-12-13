"""Web-compatible anime search (AniList API) and download (ani-cli non-interactive).

The TUI hands the terminal to ani-cli's fzf menu; the web backend cannot do
that. Instead we search via the AniList GraphQL API and download with
``ani-cli -d -S 1`` (--select-nth 1) so ani-cli picks the first search hit
without any interactive menu.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import urllib.request
from pathlib import Path

# Resolve against the project root so the path is correct regardless of the
# CWD the backend server was started from (e.g. backend/ vs project root).
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
DOWNLOAD_BASE = _PROJECT_ROOT / "Downloads" / "Anime"

_ANILIST_URL = "https://graphql.anilist.co"

_ANILIST_QUERY = """
query ($search: String, $perPage: Int) {
  Page(perPage: $perPage) {
    media(search: $search, type: ANIME) {
      id
      title { romaji english native }
      coverImage { large }
      episodes
      season
      seasonYear
      status
      genres
    }
  }
}
"""


def scrape_results(query: str, per_page: int = 10) -> list[dict]:
    """Search AniList for anime matching *query*; return raw result dicts."""
    payload = json.dumps({
        "query": _ANILIST_QUERY,
        "variables": {"search": query, "perPage": per_page},
    }).encode("utf-8")
    req = urllib.request.Request(
        _ANILIST_URL,
        data=payload,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "AxonAnimeDownloader/1.0",
        },
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.loads(resp.read().decode("utf-8"))

    media = (data.get("data") or {}).get("Page", {}).get("media") or []
    results = []
    for m in media:
        title = (m.get("title") or {})
        results.append({
            "anilist_id": m.get("id"),
            "title": title.get("english") or title.get("romaji") or title.get("native") or "",
            "romaji": title.get("romaji") or "",
            "thumbnail": (m.get("coverImage") or {}).get("large") or "",
            "episodes": m.get("episodes"),
            "season": m.get("season"),
            "season_year": m.get("seasonYear"),
            "status": m.get("status"),
            "duration_min": None,
            "genres": m.get("genres") or [],
        })
    return results


def _sanitize_folder_name(name: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*]', "", name.strip())
    return cleaned or "anime"


def _quality_flag(values: dict) -> str:
    return "720" if values.get("quality") == "720p" else "1080"


def _load_anime_settings(settings: dict | None) -> dict:
    """Merge caller-supplied settings over the saved config defaults.

    Accepts the new web format ``{"values": {"quality": "1080p", "audio":
    "dub", "episode": true}, "text_values": {"episode_range": "1"}}`` as well
    as the legacy toggle format ``{"720p": bool, "1080p": bool, "dub": bool}``.
    """
    from core.menu import load_config
    config = load_config()
    saved = config.get("anime", {})
    defaults = {
        "quality": "1080p" if saved.get("1080p", True) else "720p",
        "dub": bool(saved.get("dub", True)),
        "episode": bool(saved.get("episode", False)),
        "episode_range": saved.get("episode_range", ""),
    }
    if settings:
        values = settings.get("values", {})
        text_values = settings.get("text_values", {})
        if values:
            if values.get("quality") in ("720p", "1080p"):
                defaults["quality"] = values["quality"]
            elif values.get("1080p"):
                defaults["quality"] = "1080p"
            elif values.get("720p"):
                defaults["quality"] = "720p"
            if "audio" in values:
                defaults["dub"] = values["audio"] == "dub"
            elif "dub" in values:
                defaults["dub"] = bool(values["dub"])
            if "episode" in values:
                defaults["episode"] = bool(values["episode"])
        if text_values and text_values.get("episode_range"):
            defaults["episode_range"] = text_values["episode_range"].strip()
    return defaults


def download_anime(item: dict, progress_hook=None, settings=None) -> None:
    """Download an anime episode via ani-cli in non-interactive mode.

    Uses ``-S 1`` (--select-nth 1) so ani-cli picks the first search result
    without launching fzf. Progress lines from ani-cli/yt-dlp are forwarded
    to *progress_hook* as ``{"status": "downloading", "filename": line}``
    events so the SSE stream in backend/main.py can display them.
    """
    query = (item.get("title") or item.get("romaji") or item.get("query") or "").strip()
    if not query:
        raise ValueError("Please provide an anime title")

    vals = _load_anime_settings(settings)
    use_episode = bool(vals.get("episode", False))
    episode_range = (vals.get("episode_range") or "").strip()
    if use_episode and not episode_range:
        raise ValueError("Episode range required when episode mode is on")

    ani_cli = shutil.which("ani-cli")
    if not ani_cli:
        raise FileNotFoundError("ani-cli is not installed or not on PATH")

    download_dir = DOWNLOAD_BASE / _sanitize_folder_name(query)
    download_dir.mkdir(parents=True, exist_ok=True)

    command = [ani_cli, "-d", "-S", "1", "-q", _quality_flag(vals)]
    if vals.get("dub", True):
        command.append("--dub")
    if use_episode:
        command.extend(["-e", episode_range])
    command.append(query)

    env = os.environ.copy()
    env["ANI_CLI_DOWNLOAD_DIR"] = str(download_dir.resolve())
    # Force a dumb terminal so ani-cli/yt-dlp don't emit ANSI escapes.
    env.setdefault("TERM", "dumb")

    if progress_hook is None:
        result = subprocess.run(command, env=env, cwd=str(download_dir.resolve()))
        if result.returncode != 0:
            raise RuntimeError(f"ani-cli failed with exit code {result.returncode}")
        return

    process = subprocess.Popen(
        command,
        env=env,
        cwd=str(download_dir.resolve()),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )

    percent_re = re.compile(r"(\d+(?:\.\d+)?)%")
    ansi_re = re.compile(r"\x1b\[[0-9;]*[a-zA-Z]|\x1b\][^\x07]*\x07")
    # yt-dlp warns when the requested quality is unavailable and falls back.
    quality_fallback_re = re.compile(
        r"(\d{3,4})\s*(?:p)?\s+not\s+found.*?defaulting\s+to\s+(?:best|(\d{3,4})\s*p?)",
        re.IGNORECASE,
    )
    # yt-dlp rewrites the same progress line using \r; split on \r so each
    # in-place update becomes its own event with a clean message.
    buf = ""
    for chunk in iter(lambda: process.stdout.read(4096), ""):
        if not chunk:
            break
        buf += chunk
        while "\r" in buf or "\n" in buf:
            for sep in ("\r", "\n"):
                if sep in buf:
                    line, buf = buf.split(sep, 1)
                    break
            else:
                break
            stripped = ansi_re.sub("", line).strip()
            if not stripped:
                continue
            event: dict = {"status": "downloading", "message": stripped}
            # Detect quality fallback (e.g. "1080p not found, defaulting to best")
            # so the UI can warn the user about the actual quality used.
            qm = quality_fallback_re.search(stripped)
            if qm:
                requested = qm.group(1)
                actual = qm.group(2) or "best available"
                event["warning"] = (
                    f"{requested}p not available — downloading at {actual} instead"
                )
            m = percent_re.search(stripped)
            if m:
                try:
                    pct = float(m.group(1))
                    event["percent_num"] = pct
                    event["percent"] = f"{pct:.1f}%" if pct < 10 else f"{pct:.0f}%"
                    event["human"] = event["percent"]
                except ValueError:
                    pass
            # Surface the destination filename when yt-dlp announces it.
            # Store the full path so the backend's fallback can find the file
            # even inside per-anime subfolders.
            dest_m = re.search(r"Destination:\s*(.+)", stripped)
            if dest_m:
                dest_path = dest_m.group(1).strip()
                event["filename"] = dest_path
                event["_full_path"] = os.path.abspath(os.path.join(str(download_dir.resolve()), dest_path))
            progress_hook(event)
    # Flush any remaining buffered text.
    stripped = ansi_re.sub("", buf).strip()
    if stripped:
        progress_hook({"status": "downloading", "message": stripped})

    process.wait()

    if process.returncode != 0:
        progress_hook({"status": "error", "error": f"ani-cli failed with exit code {process.returncode}"})
        raise RuntimeError(f"ani-cli failed with exit code {process.returncode}")

    # After ani-cli/yt-dlp finishes, fragments are merged into the final
    # video file. Find it and report its full path so the backend can serve
    # the merged MP4/MKV, not a .part fragment or .vtt subtitle.
    video_exts = (".mp4", ".mkv", ".webm", ".avi", ".mov")
    final_file = None
    for root, _dirs, files in os.walk(str(download_dir.resolve())):
        for f in files:
            if f.lower().endswith(video_exts) and ".part" not in f.lower():
                candidate = os.path.join(root, f)
                if final_file is None or os.path.getmtime(candidate) > os.path.getmtime(final_file):
                    final_file = candidate

    if final_file:
        progress_hook({
            "status": "finished",
            "message": "Download complete",
            "filename": final_file,
            "_full_path": final_file,
        })
    else:
        progress_hook({"status": "finished", "message": "Download complete (no video file found)"})
