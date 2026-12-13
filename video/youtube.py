import re
import os
import json
import requests
import yt_dlp

from bs4 import BeautifulSoup

from core.yt_dlp_update import ensure_yt_dlp_updated


YT_SEARCH_BASE = "https://www.youtube.com/results?search_query="
YT_WATCH_BASE  = "https://www.youtube.com/watch?v="
DOWNLOAD_PATH  = os.path.abspath("Downloads/Videos")
os.makedirs(DOWNLOAD_PATH, exist_ok=True)

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/122.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}

COOKIE_FILE = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "youtube_cookies.txt",
)

def youtube_scraper():
    from core.menu import get_input
    query = get_input("Search YouTube Video", fetch_fn=scrape_results, download_fn=download_video)


def build_search_url(query: str) -> str:
    return YT_SEARCH_BASE + query.strip().replace(" ", "+")

def build_format_string(resolution: dict, container: dict, codec: dict) -> str:
    base = resolution["fmt"]                    # resolution already has a base fmt

    # If codec is not "any", inject vcodec filter
    if codec["value"] != "any":
        vcodec = codec["value"]
        # Replace bestvideo with bestvideo[vcodec^=<codec>]
        base = base.replace(
            "bestvideo[height",
            f"bestvideo[vcodec^={vcodec}][height"
        ).replace(
            "bestvideo+bestaudio",
            f"bestvideo[vcodec^={vcodec}]+bestaudio"
        )

    return base

def scrape_results(query: str, max_results: int = 10) -> list:
    """Search YouTube using yt-dlp's built-in ytsearch extractor (no HTML scraping)."""
    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": True,
        "noplaylist": True,
    }
    if os.path.exists(COOKIE_FILE):
        ydl_opts["cookiefile"] = COOKIE_FILE
    else:
        ydl_opts["cookiesfrombrowser"] = ("firefox",)

    results = []
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(f"ytsearch{max_results}:{query}", download=False)
        entries = info.get("entries") or []
        for entry in entries:
            if not entry:
                continue
            video_id = entry.get("id", "")
            if not video_id:
                continue
            thumbnails = entry.get("thumbnails") or []
            best_thumb = ""
            if thumbnails:
                best = max(
                    thumbnails,
                    key=lambda t: (t.get("width", 0) or 0, t.get("height", 0) or 0),
                    default={},
                )
                best_thumb = best.get("url", "")
            results.append({
                "title": entry.get("title", ""),
                "thumbnail": best_thumb,
                "video_id": video_id,
                "duration": entry.get("duration_string", "??:??"),
                "channel": entry.get("channel", ""),
                "views": entry.get("view_count", ""),
            })
            if len(results) >= max_results:
                break
    except Exception:
        pass
    return results


def download_video(item: dict, progress_hook=None) -> None:
    """Download the selected item in best video quality.

    Raises on failure so the backend can surface the real error reason
    through the SSE progress stream instead of silently producing no file.
    """
    ensure_yt_dlp_updated()
    video_id = item.get("video_id", "")
    if not video_id:
        raise ValueError("No video id provided")
    url = f"{YT_WATCH_BASE}{video_id}"

    ydl_opts = {
        "format": "bestvideo[ext=mp4]+bestaudio[ext=m4a]/bestvideo+bestaudio/best",
        "merge_output_format": "mp4",
        "outtmpl": os.path.join(DOWNLOAD_PATH, "%(title)s.%(ext)s"),
        "noplaylist": True,
        "windowsfilenames": True,
        "retries": 10,
        "fragment_retries": 10,
        # No player_client pin: "android" now serves SABR-only streams with no
        # direct URLs ("Requested format is not available"). Default clients work.
        "extractor_args": {},
        "quiet": True,
        "no_warnings": True,
    }
    if os.path.exists(COOKIE_FILE):
        ydl_opts["cookiefile"] = COOKIE_FILE
    if progress_hook:
        ydl_opts["progress_hooks"] = [progress_hook]

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        ydl.download([url])