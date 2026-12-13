import os
import re
import tempfile

import httpx
import yt_dlp
from ytmusicapi import YTMusic

from core.yt_dlp_update import ensure_yt_dlp_updated

# get_input / load_config / save_config are only used by the TUI entry points and
# settings persistence. Import them lazily inside those functions so that
# scrape_results can be called from a backend that does not load the textual
# stack (which pulls in pyfiglet/textual/etc.).

DOWNLOAD_PATH = "./Downloads/Audio"
SETTINGS_KEY = "youtubemusic"
CODEC_OPTIONS = ["flac", "opus", "mp3"]
THUMBNAIL_OPTION = "include thumbnail"
COOKIE_FILE = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "youtube_music_cookies.txt",
)
# Do NOT pin player_client here. Pinning "android" used to work, but YouTube
# now serves android clients SABR-only streams (no direct URLs) unless a PO
# token is provided, and skips the client entirely when cookies are present —
# both cases end in "Only images are available" / "Requested format is not
# available". yt-dlp's default client set (with the cookie file below) serves
# normal https formats, so leave it unpinned.
EXTRACTOR_ARGS = {}


def _codec_config(selected_codec):
    return {codec: codec == selected_codec for codec in CODEC_OPTIONS}


# YTMusic's search API only advertises tiny thumbnails (60x60 / 120x120),
# but the underlying image is much larger — the googleusercontent URL just
# carries a "=wNN-hNN" suffix that is served on demand. Asking for the real
# size keeps the preview and the embedded cover at full quality instead of
# a blurry 120px crop.
_THUMBNAIL_SIZE_RE = re.compile(r"=w(\d+)-h(\d+)")
_THUMBNAIL_MAX_DIM = 2000


def _upscale_thumbnail_url(url):
    """Return `url` upscaled to a larger size while preserving its aspect ratio.

    The source thumbnail carries a "=wNN-hNN" suffix. We scale both dimensions
    up proportionally so a rectangle stays a rectangle and a square stays a
    square, instead of forcing every thumbnail into a square crop.
    Returns `url` unchanged if it has no suffix.
    """
    if not url:
        return url
    match = _THUMBNAIL_SIZE_RE.search(url)
    if not match:
        return url
    width, height = int(match.group(1)), int(match.group(2))
    if not width or not height:
        return url
    # Scale up proportionally: the larger side doubles, the other follows ratio.
    target = max(width, height) * 2
    factor = target / max(width, height)
    new_w = max(1, int(round(width * factor)))
    new_h = max(1, int(round(height * factor)))
    return _THUMBNAIL_SIZE_RE.sub(f"=w{new_w}-h{new_h}", url)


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


def refresh_cookies():
    """Re-export cookies from Firefox into the project cookie file.

    Run this when the 403s start again — the live browser cookies are the
    source of truth, the file is just a cached copy.
    """
    try:
        from yt_dlp.utils import cookies_from_browser
    except ImportError:
        return False

    try:
        cookies = cookies_from_browser("firefox")
        if not cookies:
            return False
        with open(COOKIE_FILE, "w") as fh:
            fh.write(
                "# Netscape HTTP Cookie File\n"
                "# This file is generated by yt-dlp.  Do not edit.\n"
            )
            for c in cookies:
                fh.write(
                    "{}\t{}\t{}\t{}\t{}\t{}\t{}\n".format(
                        c.domain,
                        "TRUE" if c._dict.get("httpOnly") else "FALSE",
                        c.path,
                        "TRUE" if c._dict.get("secure") else "FALSE",
                        int(c.expiration) if c.expiration else 0,
                        c.name,
                        c.value,
                    )
                )
        return True
    except Exception:
        return False


def youtube_music_scraper():
    from core.menu import get_input
    get_input(
        "Select an option:",
        fetch_fn=scrape_results,
        download_fn=download,
        setting_fn=settings_fn,
    )


def _ytmusic_client():
    """YTMusic client that authenticates from the project cookie file."""
    if os.path.exists(COOKIE_FILE):
        try:
            return YTMusic(COOKIE_FILE)
        except Exception:
            pass
    return YTMusic()


def scrape_results(query):
    ytmusic = _ytmusic_client()
    results = ytmusic.search(query, filter="songs")

    songs = []

    for song in results:
        songs.append({
            "title": song.get("title"),
            "videoId": song.get("videoId"),
            "thumbnail": _upscale_thumbnail_url(
                song["thumbnails"][-1]["url"] if song.get("thumbnails") else None
            ),
        })

    return songs


def settings_fn(action, settings=None):
    from core.menu import load_config, save_config
    config = load_config()
    youtube_music_config = config.setdefault(SETTINGS_KEY, {})
    codec_config = youtube_music_config.setdefault(
        "preferredcodec",
        {"flac": True, "opus": False, "mp3": False},
    )
    include_thumbnail = youtube_music_config.setdefault("include_thumbnail", True)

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
        youtube_music_config["preferredcodec"] = _codec_config(selected)
        youtube_music_config["include_thumbnail"] = bool(values.get(THUMBNAIL_OPTION, True))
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
        "js_runtimes": {"deno": {}},
        "writethumbnail": include_thumbnail,
        "verbose": True,
        # Prefer the cached cookie file; only fall back to reading the live
        # Firefox profile when the file is missing or unusable.
        "extractor_args": EXTRACTOR_ARGS,
    }

    if os.path.exists(COOKIE_FILE):
        ydl_opts["cookiefile"] = COOKIE_FILE
    else:
        ydl_opts["cookiesfrombrowser"] = ("firefox",)

    if codec == "opus":
        ydl_opts.update({
            "format": "bestaudio[ext=webm]/bestaudio/best",
            "postprocessors": _with_thumbnail_postprocessors([
                {
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "opus",
                },
            ], include_thumbnail),
            "postprocessor_args": {
                "FFmpegExtractAudio": ["-q:a", "0"]
            },
        })
    elif codec == "mp3":
        ydl_opts.update(
            {
                "format": "bestaudio/best",
                "postprocessors": _with_thumbnail_postprocessors([{
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": "0",
                },
                ], include_thumbnail),
                "postprocessor_args": {
                    "FFmpegExtractAudio": [
                        "-q:a", "0",
                        "-compression_level", "0",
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
                    "preferredcodec": "flac",
                    "preferredquality": "0",
                },
                ], include_thumbnail),
                "postprocessor_args": {
                    "FFmpegExtractAudio": [
                        "-compression_level", "8",
                    ]
                },
            }
        )

    if progress_hook:
        ydl_opts["progress_hooks"] = [progress_hook]

    return ydl_opts


def _strip_thumbnail_postprocessors(postprocessors):
    return [
        pp for pp in postprocessors
        if pp["key"] not in ("EmbedThumbnail", "FFmpegThumbnailsConvertor")
    ]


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


def _download_with_options(ydl_opts, url, thumbnail_path=None):
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        ydl.download([url])
        if thumbnail_path:
            audio = _newest_audio_file()
            if audio:
                _embed_thumbnail_into_audio(audio, thumbnail_path)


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


def download(item, progress_hook=None, settings=None):
    ensure_yt_dlp_updated()
    video_id = item.get("videoId", "")
    url = f"https://music.youtube.com/watch?v={video_id}"
    settings = settings or settings_fn("load")
    values = settings.get("values", {})
    codec = next(
        (codec for codec in CODEC_OPTIONS if values.get(codec)),
        settings.get("selected", "flac"),
    )
    include_thumbnail = bool(values.get(THUMBNAIL_OPTION, True))
    thumbnail_path = None
    if include_thumbnail:
        thumbnail_url = _upscale_thumbnail_url(item.get("thumbnail"))
        thumbnail_path = _square_thumbnail_path(thumbnail_url)

    ydl_opts = build_audio_options(
        codec,
        progress_hook=progress_hook,
        # Never let yt-dlp embed its own thumbnail — it ignores the pinned
        # "thumbnails" list and uses whatever it downloaded (often a
        # rectangle). We embed the square one ourselves with ffmpeg instead.
        include_thumbnail=False,
    )
    try:
        _download_with_options(ydl_opts, url, thumbnail_path=thumbnail_path)
        return
    except yt_dlp.utils.YoutubeDLError:
        if not include_thumbnail:
            raise

    # Retry once without thumbnail embedding so the song isn't lost
    ydl_opts_fallback = build_audio_options(codec, progress_hook=progress_hook)
    ydl_opts_fallback["writethumbnail"] = False
    ydl_opts_fallback["postprocessors"] = _strip_thumbnail_postprocessors(
        ydl_opts_fallback["postprocessors"]
    )
    try:
        _download_with_options(ydl_opts_fallback, url)
    except yt_dlp.utils.YoutubeDLError as exc:
        # Last resort: if the video exposes no audio-only stream, take any
        # format so the download still succeeds.
        if "Requested format is not available" not in str(exc):
            raise
        ydl_opts_fallback["format"] = "best"
        _download_with_options(ydl_opts_fallback, url)