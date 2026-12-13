"""
youtube_audio_scraper.py
"""

import os
import json
import re
import tempfile

import httpx
import requests
from bs4 import BeautifulSoup
import yt_dlp

# get_input / load_config / save_config are only used by the TUI entry points and
# settings persistence. Import them lazily inside those functions so that
# scrape_results can be called from a backend that does not load the textual
# stack (which pulls in pyfiglet/textual/etc.).

from core.yt_dlp_update import ensure_yt_dlp_updated

# ── Config ───────────────────────────────────────────────────────────────────
YT_SEARCH_BASE = "https://www.youtube.com/results?search_query="
YT_WATCH_BASE  = "https://www.youtube.com/watch?v="
FORMAT_STRING  = "bestaudio[ext=m4a]/bestaudio[ext=webm]/bestaudio/best"
DOWNLOAD_PATH  = "./Downloads/Audio"
os.makedirs(DOWNLOAD_PATH, exist_ok=True)
SETTINGS_KEY = "youtubeformusic"
CODEC_OPTIONS = ["flac", "opus", "mp3"]
THUMBNAIL_OPTION = "include thumbnail"
COOKIE_FILE = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "youtube_music_cookies.txt",
)
# Leave yt-dlp's default player clients: pinning "android" now yields
# SABR-only streams with no direct URLs ("Requested format is not
# available"). See audio/youtube_music.py for details.
EXTRACTOR_ARGS = {}

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/122.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}

def _codec_config(selected_codec):
    return {codec: codec == selected_codec for codec in CODEC_OPTIONS}


def _best_thumbnail(thumbnails):
    if not thumbnails:
        return None

    def _size(t):
        w = t.get("width") or 0
        h = t.get("height") or 0
        return w * h

    best = max(thumbnails, key=_size, default={})
    return best.get("url")


_THUMBNAIL_MAX_DIM = 2000


def _square_thumbnail_path(url):
    """Download `url` and return a local file path.

    The thumbnail is saved with its natural aspect ratio preserved — a square
    source stays square, a rectangle stays a rectangle. Previously every image
    was center-cropped to a square, which mangled rectangular covers.
    Returns `None` if the image cannot be fetched.
    """
    if not url:
        return None
    try:
        from PIL import Image
    except ImportError:
        return None
    try:
        with httpx.Client(timeout=20, follow_redirects=True) as client:
            resp = client.get(url)
            resp.raise_for_status()
            content = resp.content
        if not content:
            return None
        # Write the thumbnail to a temp file and close the handle explicitly
        # before returning. NamedTemporaryFile keeps its own descriptor open
        # until GC; if it is still open when ffmpeg later reads the file in
        # _embed_thumbnail_into_audio, the read fails with
        # "I/O operation on closed file" on some deployments.
        tmp_path = None
        try:
            with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as tmp:
                tmp.write(content)
                tmp_path = tmp.name
            im = Image.open(tmp_path)
            try:
                im = im.convert("RGB")
                w, h = im.size
                if not w or not h:
                    os.unlink(tmp_path)
                    return None
                # Cap the longest side so the embedded cover stays reasonable,
                # preserving aspect ratio (no square crop).
                max_dim = _THUMBNAIL_MAX_DIM
                if w > max_dim or h > max_dim:
                    im.thumbnail((max_dim, max_dim), Image.LANCZOS)
                im.save(tmp_path, "JPEG", quality=92)
            finally:
                # Explicitly close and release the image BEFORE returning. PIL
                # keeps the underlying file descriptor open until the image is
                # garbage-collected; if ffmpeg reads the temp file while that
                # descriptor is still open, it raises "I/O operation on closed
                # file" and the cover embed silently fails. Closing here
                # guarantees the handle is released before ffmpeg runs.
                im.close()
                import gc

                gc.collect()
            return tmp_path
        except Exception:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
            return None
    except Exception:
        return None


def _embed_thumbnail_into_audio(audio_path: str, thumbnail_path: str) -> bool:
    """Re-embed `thumbnail_path` into `audio_path` using ffmpeg.

    yt-dlp's EmbedThumbnail ignores a pinned "thumbnails" list when the
    extractor also provides its own thumbnail, so the cover ends up being
    whatever yt-dlp downloaded (often a rectangle). Copying the audio stream
    with the square thumbnail muxed in is the reliable way to force a square
    cover. Returns True on success.
    """
    import subprocess
    # Use the input file's own extension for the temp output. Hardcoding
    # ".flac" here breaks MP3/opus files: ffmpeg would try to mux a non-FLAC
    # stream into a FLAC container ("Invalid audio stream. Exactly one FLAC
    # audio stream is required.") and the thumbnail embed silently fails.
    ext = os.path.splitext(audio_path)[1] or ".flac"
    tmp = audio_path + ".tmp" + ext
    cmd = [
        "ffmpeg", "-y", "-loglevel", "error",
        "-i", audio_path,
        "-i", thumbnail_path,
        "-c", "copy",
        "-map", "0:0",
        "-map", "1:0",
        "-metadata:s:v", "title=Album cover",
        "-metadata:s:v", "comment=Cover (front)",
        "-movflags", "+faststart",
        tmp,
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        if result.returncode != 0:
            print("ffmpeg embed failed:", result.stderr[:500])
            return False
        os.replace(tmp, audio_path)
        return True
    except Exception as exc:
        print("ffmpeg embed error:", exc)
        return False


def _newest_audio_file():
    """Return the absolute path of the most recently modified audio file."""
    base = os.path.abspath(DOWNLOAD_PATH)
    best = None
    best_mtime = -1.0
    try:
        for f in os.listdir(base):
            if f.lower().endswith((".mp3", ".opus", ".flac")):
                p = os.path.join(base, f)
                mt = os.path.getmtime(p)
                if mt > best_mtime:
                    best_mtime = mt
                    best = p
    except OSError:
        pass
    return best


# ── Download function (passed into TUI) ──────────────────────────────────────
def download_audio(item: dict, progress_hook=None, settings=None) -> None:
    """Download the selected item as audio. Called from the TUI's background thread."""
    ensure_yt_dlp_updated()
    video_id = item.get("video_id", "")
    url      = f"{YT_WATCH_BASE}{video_id}"
    thumbnail_url = item.get("thumbnail") or None

    settings = settings or settings_fn("load")
    values = settings.get("values", {})
    codec = next(
        (codec for codec in CODEC_OPTIONS if values.get(codec)),
        settings.get("selected", "flac"),
    )
    include_thumbnail = bool(values.get(THUMBNAIL_OPTION, True))

    if thumbnail_url and include_thumbnail:
        # yt-dlp's EmbedThumbnail pastes whatever image it is given into the
        # audio container without reshaping it, so a rectangle source stays a
        # rectangle. We download the preview, crop it to a square (matching
        # the square preview in the THUMBNAIL box), then mux it in with ffmpeg
        # after yt-dlp finishes — that is the only reliable way to force a
        # square cover.
        thumbnail_path = _square_thumbnail_path(thumbnail_url)
        ydl_opts = build_audio_options(
            codec,
            progress_hook=progress_hook,
            include_thumbnail=False,
        )
        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                ydl.download([url])
            if thumbnail_path:
                _embed_thumbnail_into_audio(_newest_audio_file(), thumbnail_path)
            return
        except yt_dlp.utils.DownloadError:
            pass
        except Exception:
            pass

        ydl_opts_fallback = build_audio_options(codec, progress_hook=progress_hook)
        ydl_opts_fallback["writethumbnail"] = False
        ydl_opts_fallback["postprocessors"] = [
            pp for pp in ydl_opts_fallback["postprocessors"]
            if pp["key"] not in ("EmbedThumbnail", "FFmpegThumbnailsConvertor")
        ]
        with yt_dlp.YoutubeDL(ydl_opts_fallback) as ydl:
            ydl.download([url])
        return

    ydl_opts = build_audio_options(
        codec,
        progress_hook=progress_hook,
        include_thumbnail=include_thumbnail,
    )

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            ydl.download([url])
    except yt_dlp.utils.DownloadError:
        if not include_thumbnail:
            raise

        ydl_opts_fallback = build_audio_options(codec, progress_hook=progress_hook)
        ydl_opts_fallback["writethumbnail"] = False
        ydl_opts_fallback["postprocessors"] = [
            pp for pp in ydl_opts_fallback["postprocessors"]
            if pp["key"] not in ("EmbedThumbnail", "FFmpegThumbnailsConvertor")
        ]
        with yt_dlp.YoutubeDL(ydl_opts_fallback) as ydl:
            ydl.download([url])


def settings_fn(action, settings=None):
    from core.menu import load_config, save_config
    config = load_config()
    youtube_config = config.setdefault(SETTINGS_KEY, {})
    codec_config = youtube_config.setdefault(
        "preferredcodec",
        {"flac": True, "opus": False, "mp3": False},
    )
    include_thumbnail = youtube_config.setdefault("include_thumbnail", True)

    selected = next((codec for codec in CODEC_OPTIONS if codec_config.get(codec)), "flac")

    if action == "load":
        return {
            "title": "Settings",
            "label": "Download options",
            "type": "toggles",
            "options": [*CODEC_OPTIONS, THUMBNAIL_OPTION],
            "values": {
                **_codec_config(selected),
                THUMBNAIL_OPTION: bool(include_thumbnail),
            },
            "exclusive_groups": [CODEC_OPTIONS],
            "required_groups": [CODEC_OPTIONS],
            "groups": [
                {"title": "Download as", "options": CODEC_OPTIONS},
                {"title": "Cover setting", "options": [THUMBNAIL_OPTION]},
            ],
        }

    if action == "save" and settings:
        values = settings.get("values", {})
        selected = next((codec for codec in CODEC_OPTIONS if values.get(codec)), "flac")
        youtube_config["preferredcodec"] = _codec_config(selected)
        youtube_config["include_thumbnail"] = bool(values.get(THUMBNAIL_OPTION, True))
        save_config(config)


def _with_thumbnail_postprocessors(postprocessors, include_thumbnail):
    if include_thumbnail:
        postprocessors.append({"key": "EmbedThumbnail"})

    postprocessors.append({"key": "FFmpegMetadata"})
    return postprocessors


def build_audio_options(codec, progress_hook=None, include_thumbnail=True):
    ydl_opts = {
        "outtmpl": os.path.join(DOWNLOAD_PATH, "%(title)s.%(ext)s"),
        "quiet": False,
        "no_warnings": False,
        "writethumbnail": include_thumbnail,
        "extractor_args": EXTRACTOR_ARGS,
    }

    if os.path.exists(COOKIE_FILE):
        ydl_opts["cookiefile"] = COOKIE_FILE
    else:
        ydl_opts["cookiesfrombrowser"] = ("firefox",)

    if codec == "opus":
        ydl_opts.update(
            {
                "format": "bestaudio[ext=webm]/bestaudio/best",
                "postprocessors": _with_thumbnail_postprocessors([{
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "opus",
                    "preferredquality": "0",
                }], include_thumbnail),
            }
        )
    elif codec == "flac":
        ydl_opts.update(
            {
                "format": "bestaudio/best",
                "postprocessors": _with_thumbnail_postprocessors([{
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "flac",
                    "preferredquality": "0",
                }], include_thumbnail),
                "postprocessor_args": {
                    "FFmpegExtractAudio": [
                        "-compression_level", "8",
                    ]
                },
            }
        )
    else:
        ydl_opts.update(
            {
                "format": "bestaudio/best",
                "postprocessors": _with_thumbnail_postprocessors([{
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": "0",
                }], include_thumbnail),
                "postprocessor_args": {
                    "FFmpegExtractAudio": [
                        "-q:a", "0",
                        "-compression_level", "0",
                    ]
                },
            }
        )

    if progress_hook:
        ydl_opts["progress_hooks"] = [progress_hook]

    return ydl_opts
# ── Entry point ───────────────────────────────────────────────────────────────
def youtube_audio_scraper() -> None:
    from core.menu import get_input
    get_input(
        msg="Search for a song or artist",
        fetch_fn=scrape_results,
        download_fn=download_audio,
        setting_fn=settings_fn,
    )


# ── Scraper ───────────────────────────────────────────────────────────────────
def build_search_url(query: str) -> str:
    return YT_SEARCH_BASE + query.strip().replace(" ", "+")


def scrape_results(query: str, max_results: int = 10) -> list[dict]:
    url = build_search_url(query)
    try:
        resp = requests.get(url, headers=HEADERS, timeout=10)
        resp.raise_for_status()
    except requests.RequestException:
        return []

    soup     = BeautifulSoup(resp.text, "html.parser")
    raw_json = None

    for script in soup.find_all("script"):
        text = script.string or ""
        if "ytInitialData" not in text:
            continue
        m = re.search(r"var ytInitialData\s*=\s*(\{.*?\});\s*</script>",
                      text, re.DOTALL)
        if m:
            raw_json = m.group(1)
            break
        m = re.search(r"var ytInitialData\s*=\s*(\{.+)", text, re.DOTALL)
        if m:
            raw_json = m.group(1).rstrip().rstrip(";")
            break

    if not raw_json:
        return []

    try:
        data = json.loads(raw_json)
    except json.JSONDecodeError:
        return []

    try:
        section_contents = (
            data["contents"]
                ["twoColumnSearchResultsRenderer"]
                ["primaryContents"]
                ["sectionListRenderer"]
                ["contents"]
        )
    except (KeyError, TypeError):
        return []

    results: list[dict] = []
    for sec in section_contents:
        items = sec.get("itemSectionRenderer", {}).get("contents", [])
        for item in items:
            vr = item.get("videoRenderer")
            if not vr:
                continue

            video_id = vr.get("videoId", "")
            if not video_id:
                continue

            thumbnails     = vr.get("thumbnail", {}).get("thumbnails", [])
            thumbnail_url  = _best_thumbnail(thumbnails) or ""

            title = "".join(
                r.get("text", "")
                for r in vr.get("title", {}).get("runs", [])
            ).strip()

            duration = vr.get("lengthText", {}).get("simpleText", "??:??")

            results.append({
                "title":     title,
                "thumbnail": thumbnail_url,
                "video_id":  video_id,
                "duration":  duration,
            })

            if len(results) >= max_results:
                return results

    return results


if __name__ == "__main__":
    youtube_audio_scraper()