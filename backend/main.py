import asyncio
import glob
import json
import os
import queue
import sys
import threading
import time
import uuid


class _SafeStream:
    """Wrap a stream so operations on a closed/None stream never raise.

    yt-dlp prints progress and warnings to ``sys.stderr`` via
    ``yt_dlp.utils.write_string`` (``out = out or sys.stderr`` ... ``out.flush()``).
    When the server's stderr has been closed or redirected away -- which is
    exactly what uvicorn's ``--reload`` worker does when it reassigns
    ``sys.stderr`` -- every progress line raises
    ``ValueError: I/O operation on closed file``. The download runs in a
    worker thread that shares these streams, so the exception escapes the
    download function and surfaces in the SSE stream as
    ``{"status": "error", "error": "I/O operation on closed file"``, aborting
    the download before any file is written.

    Wrapping ``sys.stdout``/``sys.stderr`` (and their ``__`` aliases) here,
    before anything else runs, makes yt-dlp's writes silently no-op instead
    of crashing, so a closed stderr no longer breaks downloads.

    ``__getattr__`` returns safe defaults for attribute lookups rather than
    raising: yt-dlp probes streams with ``getattr(out, 'mode', None)`` and
    ``getattr(out, 'encoding', None)``, which must keep working even when the
    underlying stream is closed. Only the I/O methods (``write``/``flush``)
    are made no-ops.
    """

    # Attributes yt-dlp reads off the stream object via getattr().
    _ATTR_DEFAULTS = {
        "mode": None,
        "encoding": None,
        "name": "<closed>",
        "closed": True,
        "buffer": None,
    }

    def __init__(self, real):
        self._real = real

    def _closed(self):
        real = self._real
        return real is None or getattr(real, "closed", False)

    def isatty(self):
        return False

    def write(self, data):
        if self._closed():
            return 0
        if isinstance(data, bytes):
            # yt-dlp writes encoded bytes to the buffer; when we stand in as
            # the buffer ourselves, a text-mode real stream rejects bytes.
            # Decode defensively so a missing/incompatible stream never raises.
            try:
                return self._real.write(data)
            except TypeError:
                data = data.decode(getattr(self._real, "encoding", None) or "utf-8", "ignore")
        return self._real.write(data)

    def flush(self):
        if not self._closed():
            self._real.flush()

    def __getattr__(self, name):
        if name == "buffer":
            # yt-dlp does ``hasattr(out, 'buffer')`` then ``out.buffer.write(...)``.
            # Returning None (like the other probed attrs) makes hasattr() true
            # while out.buffer is None, ending in ``None.write(...)``. Report it
            # as absent so yt-dlp falls back to writing through ``out`` itself.
            real = self._real
            if real is None or getattr(real, "closed", False):
                raise AttributeError("buffer")
            return getattr(real, "buffer")
        if name in self._ATTR_DEFAULTS:
            return self._ATTR_DEFAULTS[name]
        real = self._real
        if real is None or getattr(real, "closed", False):
            return None
        return getattr(real, name)


def _protect_streams() -> None:
    # ALWAYS wrap, even when the stream is currently open. The wrapper checks
    # ``closed`` on every write/flush, so a stream that is open at import time
    # but closed later (uvicorn's reload reassigns then closes stderr, the
    # shell redirects a pipe away, etc.) is still handled gracefully. The old
    # "only wrap if already closed" guard left the raw stream in place and the
    # wrapper never got installed — that is exactly why the error survived.
    for attr in ("stdout", "stderr", "__stdout__", "__stderr__"):
        stream = getattr(sys, attr, None)
        if not isinstance(stream, _SafeStream):
            setattr(sys, attr, _SafeStream(stream))


_protect_streams()

import httpx  # noqa: E402
from fastapi import Body, FastAPI, Request, Response  # noqa: E402
from fastapi.middleware.cors import CORSMiddleware  # noqa: E402
from fastapi.responses import StreamingResponse, FileResponse  # noqa: E402

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core.scrapers import dispatch, dispatch_download  # noqa: E402

app = FastAPI()
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173"],
    allow_methods=["*"],
    allow_headers=["*"],
)

jobs: dict[str, dict] = {}

# yt-dlp writes finished files here (matches audio/*.py DOWNLOAD_PATH).
# Resolved against PROJECT_ROOT so the path is correct regardless of the CWD
# the server was started from (backend/ vs project root).
DOWNLOAD_PATH = os.path.join(PROJECT_ROOT, "Downloads", "Audio")
os.makedirs(DOWNLOAD_PATH, exist_ok=True)

# Video downloads land in Downloads/Videos (video/youtube.py). The snapshot
# below scans both directories so a video download is picked up just like an
# audio one.
VIDEO_DOWNLOAD_PATH = os.path.join(PROJECT_ROOT, "Downloads", "Videos")
os.makedirs(VIDEO_DOWNLOAD_PATH, exist_ok=True)

# Only one download runs at a time. A second request supersedes the active
# job (its thread is allowed to finish, but its stream is closed and its
# events are dropped). This prevents concurrent yt-dlp processes from
# interfering with each other's file handles / temp files, which is the most
# common source of "I/O operation on closed file" errors.
_download_lock = threading.Lock()
_active_job_id: str | None = None

IMAGE_DOWNLOAD_PATH = os.path.join(PROJECT_ROOT, "Downloads", "Images")
os.makedirs(IMAGE_DOWNLOAD_PATH, exist_ok=True)
# Instagram fetches media to disk during the scrape (see image/instagram.py),
# so its results carry local preview paths that must be served same-origin.
# Downloads land in Downloads/Instagram.
INSTAGRAM_DOWNLOAD_PATH = os.path.join(PROJECT_ROOT, "Downloads", "Instagram")
os.makedirs(INSTAGRAM_DOWNLOAD_PATH, exist_ok=True)
# Anime downloads land in Downloads/Anime (anime/anime.py runs ani-cli -d there).
ANIME_DOWNLOAD_PATH = os.path.join(PROJECT_ROOT, "Downloads", "Anime")
os.makedirs(ANIME_DOWNLOAD_PATH, exist_ok=True)

@app.get("/api/search")
async def search(category: str, site: str, q: str):
    if not q.strip():
        return {"results": [], "error": "empty query", "count": 0}
    try:
        results = await asyncio.to_thread(dispatch, category, site, q)
        return {"results": results, "count": len(results)}
    except Exception as exc:
        return {"results": [], "error": str(exc), "count": 0}


@app.get("/api/search/stream")
async def search_stream(category: str, site: str, q: str, request: Request):
    """SSE stream of search results, emitted live as the scraper finds them.

    Instagram's scraper supports an on_result callback (same as the TUI), so
    each post is pushed to the browser the moment gallery-dl writes it instead
    of making the user wait for the whole scrape. Error items (expired
    cookies, missing cookie file, rate-limit) arrive as {"error": ...} events.
    """
    if not q.strip():
        return Response("empty query", status_code=400)
    from core.scrapers import get_normalizer, scrape_with_callback
    try:
        normalizer = get_normalizer(category, site)
    except ValueError as exc:
        return Response(str(exc), status_code=400)

    loop = asyncio.get_running_loop()
    queue: asyncio.Queue = asyncio.Queue()

    def run():
        # Fail fast with a clear message when the resolved cookie file is
        # missing, instead of letting gallery-dl hang or 401 silently.
        if site == "Instagram":
            from image.instagram import _cookie_path
            cookie_file = _cookie_path()
            if not cookie_file.exists():
                _push_event(queue, loop, {
                    "error": f"Cookie file not found: {cookie_file}. "
                             "Enter the path to your cookies.txt in Settings (🛈 next to 'Cookie file path').",
                })
                return
        try:
            scrape_with_callback(category, site, q, on_result)
            _push_event(queue, loop, {"done": True})
        except Exception as exc:
            _push_event(queue, loop, {"error": str(exc)})

    def on_result(raw: dict):
        item = normalizer(raw)
        if item.get("_error"):
            _push_event(queue, loop, {"error": item.get("title") or "Search failed"})
        else:
            _push_event(queue, loop, {"result": item})

    threading.Thread(target=run, daemon=True).start()

    async def event_stream():
        while True:
            if await request.is_disconnected():
                break
            try:
                data = await asyncio.wait_for(queue.get(), timeout=1.0)
            except asyncio.TimeoutError:
                continue
            yield f"data: {json.dumps(data)}\n\n"
            if isinstance(data, dict) and (data.get("done") or data.get("error")):
                break

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive"},
    )


@app.get("/api/thumbnail")
async def thumbnail(url: str):
    """Fetch a thumbnail server-side and re-serve it same-origin.

    i.ytimg.com sets `cross-origin-resource-policy: cross-origin`, which can
    block the image in some browser configurations even though it is served
    with `access-control-allow-origin: *`. Fetching it on the server (httpx
    ignores CORP, exactly like the TUI does) and returning it with permissive
    CORS headers makes the image same-origin for the page, so it always loads.
    """
    if not url:
        return Response(status_code=404)
    try:
        async with httpx.AsyncClient(timeout=15, follow_redirects=True) as client:
            resp = await client.get(url)
    except Exception:
        return Response(status_code=502)

    if resp.status_code != 200 or not resp.content:
        return Response(status_code=502)

    content_type = resp.headers.get("content-type", "image/jpeg")
    return Response(
        content=resp.content,
        media_type=content_type,
        headers={
            "Access-Control-Allow-Origin": "*",
            "Cache-Control": "public, max-age=3600",
        },
    )


@app.get("/api/ig-media/{filename}")
async def ig_media(filename: str):
    """Serve a locally-cached Instagram preview file same-origin.

    Instagram fetches media to disk during the scrape (see image/instagram.py),
    so result thumbnails are local paths, not remote URLs. The browser cannot
    load those directly, so the normalizer in core/scrapers.py rewrites them to
    this endpoint. Serving with permissive CORS keeps the image same-origin for
    the page, exactly like /api/thumbnail does for remote thumbnails.
    """
    if not filename:
        return Response(status_code=404)
    # Only serve from the Instagram temp cache, never from arbitrary paths.
    from image.instagram import THUMB_CACHE
    candidate = THUMB_CACHE / filename
    if not candidate.exists() or not candidate.is_file():
        return Response(status_code=404)
    return FileResponse(
        str(candidate),
        headers={"Access-Control-Allow-Origin": "*"},
    )


def _settings_handler(category: str, site: str):
    """Return the TUI settings handler for a web search source, when it has one."""
    handlers = {
        ("audio", "YouTube"): ("audio.youtube", "settings_fn"),
        ("audio", "YouTube Music"): ("audio.youtube_music", "settings_fn"),
        ("anime", "AniList"): ("video.ani_cli", "settings_fn"),
        ("images", "Instagram"): ("image.instagram", "settings_fn"),
        ("instagram", "Instagram"): ("image.instagram", "settings_fn"),
        ("video", "JDownloader"): ("video.Jdownloader", "dinotube_settings_fn"),
    }
    target = handlers.get((category, site))
    if not target:
        return None
    import importlib
    return getattr(importlib.import_module(target[0]), target[1])


@app.get("/api/settings")
async def get_settings(site: str = "Instagram", category: str = "images"):
    handler = _settings_handler(category, site)
    return {"site": site, "category": category, "settings": handler("load") if handler else None}


@app.post("/api/settings")
async def save_settings(payload: dict = Body(...)):
    """Persist settings for a site into config.json (shared with the TUI)."""
    site = payload.get("site", "")
    category = payload.get("category", "")
    settings = payload.get("settings") or None
    handler = _settings_handler(category, site)
    if handler and settings:
        handler("save", settings)
        return {"status": "saved"}
    return {"status": "error", "error": "unsupported settings target"}


def _normalize_progress(d: dict) -> dict:
    """Translate a yt-dlp progress_hook dict into a small JSON-friendly event.

    yt-dlp fires a progress event with status="finished" as soon as the
    HTTP download reaches 100%, but the real file is written later by
    post-processors (FFmpegExtractAudio, EmbedThumbnail, ...). We therefore
    treat "finished" as a plain download event and let _run_download emit the
    real "done" event once post-processing has completed.
    """
    status = d.get("status", "downloading")
    if status == "error":
        return {
            "status": "error",
            "error": d.get("error") or d.get("filename") or "Download error",
        }
    if status == "finished":
        return {
            "status": "downloading",
            "percent": "100%",
            "percent_num": 100.0,
            "message": "Finalizing (post-processing)…",
            "human": "100%",
        }
    total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
    downloaded = d.get("downloaded_bytes", 0)
    pct_num = _parse_percent(d.get("_percent_str"))
    # Anime (ani-cli) events carry percent_num directly instead of yt-dlp's
    # _percent_str; honour it when present.
    if pct_num is None and d.get("percent_num") is not None:
        try:
            pct_num = float(d["percent_num"])
        except (TypeError, ValueError):
            pct_num = None
    if pct_num is None and total:
        pct_num = downloaded / total * 100
    if pct_num is None:
        pct_num = 0
    return {
        "status": "downloading",
        "percent": d.get("percent") or f"{pct_num:.0f}%",
        "percent_num": round(pct_num, 2),
        "downloaded_bytes": downloaded,
        "total_bytes": total,
        "speed": (d.get("_speed_str") or "").strip(),
        "eta": (d.get("_eta_str") or "").strip(),
        "filename": (d.get("display_full_path") or os.path.basename(d.get("filename", "")) or ""),
        "message": d.get("message") or "",
        "warning": d.get("warning") or "",
        "human": d.get("human") or (d.get("_percent_str") or "").strip(),
    }


def _parse_percent(s: str):
    """Pull a numeric percentage out of yt-dlp's `_percent_str` (e.g. '7.8%')."""
    if not s:
        return None
    cleaned = s.replace("%", "").strip()
    try:
        return float(cleaned)
    except ValueError:
        return None


def _push_event(queue: asyncio.Queue, loop: asyncio.AbstractEventLoop, event: dict) -> None:
    """Thread-safe push of a progress event into the job's asyncio queue.

    Safe to call even after the event loop has closed (e.g. the client
    disconnected and the SSE generator exited): it simply drops the event
    rather than crashing the download thread.
    """
    try:
        future = asyncio.run_coroutine_threadsafe(
            queue.put(event), loop
        )
        # Don't await — fire and forget; if the loop is closed this is a no-op.
        future.result(timeout=0.2)
    except Exception:
        pass


def _snapshot_dir() -> set[str]:
    """Return the set of file paths currently in both download output dirs.

    Audio downloads go to Downloads/Audio, video downloads to
    Downloads/Videos. Scanning both lets _run_download detect whichever file
    the just-finished download actually produced.
    """
    try:
        paths = set()
        for base in (DOWNLOAD_PATH, VIDEO_DOWNLOAD_PATH, IMAGE_DOWNLOAD_PATH, INSTAGRAM_DOWNLOAD_PATH, ANIME_DOWNLOAD_PATH):
            # Anime downloads land in per-anime subfolders (Downloads/Anime/<name>/),
            # so scan up to two levels deep; other categories are flat.
            for pattern in ("*", "*/*", "*/*/*"):
                paths.update(
                    os.path.abspath(p)
                    for p in glob.glob(os.path.join(base, pattern))
                    if os.path.isfile(p)
                )
        return paths
    except Exception:
        return set()


# Extensions that indicate a finished, deliverable file. Partial/temp
# artifacts (.part, .part-Frag*, .ytdl, .vtt, .temp.*) are excluded so the
# "done" event always points at the merged video/audio, not a fragment.
_FINAL_EXTS = {".mp4", ".mkv", ".webm", ".mp3", ".m4a", ".flac", ".opus", ".ogg", ".wav", ".jpg", ".jpeg", ".png", ".gif", ".webp", ".pdf"}


def _is_final_file(path: str) -> bool:
    """True if *path* looks like a completed download (not a .part/.ytdl temp)."""
    name = os.path.basename(path).lower()
    if name.endswith((".part", ".ytdl", ".vtt", ".temp")):
        return False
    if ".part-frag" in name:
        return False
    return os.path.splitext(name)[1] in _FINAL_EXTS


def _newest_file(paths: set[str], final_only: bool = True) -> str | None:
    """Pick the most recently modified (final) file from a set of paths."""
    best = None
    best_mtime = -1.0
    for p in paths:
        if final_only and not _is_final_file(p):
            continue
        try:
            mt = os.path.getmtime(p)
        except OSError:
            continue
        if mt > best_mtime:
            best_mtime = mt
            best = p
    return best


def _run_download(
    download_fn,
    item: dict,
    progress_hook,
    job_id: str,
    queue: asyncio.Queue,
    loop: asyncio.AbstractEventLoop,
    settings: dict | None = None,
) -> None:
    """Run the download to completion, then emit a single "done" event.

    yt-dlp's progress hook fires status="finished" as soon as the HTTP
    download reaches 100%, but the final audio file is produced later by
    post-processors (FFmpegExtractAudio, EmbedThumbnail, ...). Emitting
    "done" from the hook would make the browser fetch a file that does not
    exist yet (and point at the intermediate container, not the final audio).

    Instead we snapshot the output dir before/after the download and report
    the newest file — that is the actual completed file the browser should
    receive.
    """
    before = _snapshot_dir()
    start_time = time.time()
    try:
        download_fn(item, progress_hook=progress_hook, settings=settings)
    except Exception as exc:
        _push_event(queue, loop, {"status": "error", "error": str(exc)})
        return

    after = _snapshot_dir()
    new_files = after - before
    filename = _newest_file(new_files)
    if not filename:
        # Re-downloading the same file produces no *new* path, so the snapshot
        # diff is empty. Fall back to any final file modified since the
        # download started (covers re-downloads and anime subfolder writes).
        recent = {p for p in after if _is_final_file(p)}
        for p in recent:
            try:
                if os.path.getmtime(p) >= start_time - 1:
                    candidate = _newest_file({p})
                    if candidate and (filename is None or os.path.getmtime(candidate) > os.path.getmtime(filename)):
                        filename = candidate
            except OSError:
                continue
    if not filename:
        # Anime events carry the absolute destination path — use it directly.
        full_path = jobs.get(job_id, {}).get("_last_full_path")
        if full_path and os.path.exists(full_path):
            filename = full_path
    if not filename:
        # Last resort: the progress hook's last reported filename, searched
        # recursively under every download dir (anime files live in
        # Downloads/Anime/<name>/ subfolders).
        fallback = jobs.get(job_id, {}).get("_last_filename")
        if fallback:
            base_name = os.path.basename(fallback)
            # Strip .part suffix if the hook captured a partial filename.
            if base_name.endswith(".part"):
                base_name = base_name[:-5]
            for base in (DOWNLOAD_PATH, VIDEO_DOWNLOAD_PATH, IMAGE_DOWNLOAD_PATH, INSTAGRAM_DOWNLOAD_PATH, ANIME_DOWNLOAD_PATH):
                for root, _dirs, files in os.walk(base):
                    if base_name in files:
                        candidate = os.path.join(root, base_name)
                        if _is_final_file(candidate):
                            filename = candidate
                            break
                if filename:
                    break
    if not filename:
        # Final fallback: scan the anime download tree for any recently-created
        # video file (yt-dlp merges fragments into the final .mp4/.mkv only
        # after all fragments finish, so the merged file may not have been
        # captured by the snapshot diff if it was a re-download).
        for base in (ANIME_DOWNLOAD_PATH, VIDEO_DOWNLOAD_PATH, DOWNLOAD_PATH):
            for root, _dirs, files in os.walk(base):
                for f in files:
                    candidate = os.path.join(root, f)
                    if not _is_final_file(candidate):
                        continue
                    try:
                        if os.path.getmtime(candidate) >= start_time - 5:
                            if filename is None or os.path.getmtime(candidate) > os.path.getmtime(filename):
                                filename = candidate
                    except OSError:
                        continue
    if not filename:
        # Include what was actually found, to help diagnose naming issues.
        found = sorted(
            os.path.basename(p)
            for p in after
            if os.path.getmtime(p) >= start_time - 5
        )[:10]
        detail = f" (recent files: {', '.join(found)})" if found else ""
        _push_event(
            queue,
            loop,
            {"status": "error", "error": f"Download produced no output file{detail}"},
        )
        return
    jobs.get(job_id, {})["_last_filename"] = filename
    _push_event(
        queue,
        loop,
        # Emit the basename only. The full path is not a valid download
        # filename — the browser would save it as
        # "_home_makwana_Documents_MyProject_Axon_Downloads_Audio_Song.mp3".
        {"status": "done", "message": "Download complete", "filename": os.path.basename(filename or "")},
    )


# A single worker thread processes download requests one at a time. This
# guarantees yt-dlp never runs concurrently, which avoids the
# "I/O operation on closed file" errors that come from two processes
# racing over the same temp/output files.
_download_queue: "queue.Queue[tuple]" = queue.Queue()


def _download_worker() -> None:
    while True:
        work = _download_queue.get()
        if work is None:
            break
        try:
            _run_download(*work)
        except Exception:
            pass


threading.Thread(target=_download_worker, daemon=True).start()


@app.post("/api/download")
async def start_download(payload: dict = Body(...)):
    """Start an audio download. Returns {job_id, status}.

    Only one download runs at a time per server; a new request supersedes the
    previous active job.
    """
    category = payload.get("category", "")
    site = payload.get("site", "")
    result_id = payload.get("id", "")
    item = payload.get("item") or {}
    settings = payload.get("settings") or None
    if not result_id and not item:
        return {"job_id": None, "status": "error", "error": "missing item id"}

    if not result_id and item:
        result_id = item.get("id", "")

    try:
        # Pass the full result item (id + thumbnail + title) through, not just
        # the id. The scrapers' download functions need the thumbnail URL to
        # fetch and embed the square cover; passing only {"id": ...} leaves the
        # thumbnail empty and the finished file has no cover.
        full_item = dict(item)
        if result_id:
            full_item.setdefault("id", result_id)
        download_fn, prepared_item = dispatch_download(category, site, full_item)
    except Exception as exc:
        return {"job_id": None, "status": "error", "error": str(exc)}

    # Cancel any previously active job's stream by superseding it.
    global _active_job_id
    with _download_lock:
        _active_job_id = str(uuid.uuid4())
        job_id = _active_job_id
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue = asyncio.Queue()
        jobs[job_id] = {
            "id": job_id,
            "status": "running",
            "queue": queue,
            "loop": loop,
            "cancelled": False,
        }
    _push_event(queue, loop, {"status": "started", "message": "Starting download..."})

    def progress_hook(d):
        if jobs.get(job_id, {}).get("cancelled"):
            return
        event = _normalize_progress(d)
        if event.get("filename"):
            jobs[job_id]["_last_filename"] = event["filename"]
        # Anime events may carry the absolute path of the destination file.
        if d.get("_full_path"):
            jobs[job_id]["_last_full_path"] = d["_full_path"]
        _push_event(queue, loop, event)

    _download_queue.put(
        (download_fn, prepared_item, progress_hook, job_id, queue, loop, settings)
    )

    return {"job_id": job_id, "status": "started"}


@app.get("/api/download/{job_id}/stream")
async def download_stream(job_id: str, request: Request):
    """SSE stream of download progress events for a job."""
    job = jobs.get(job_id)
    if job is None:
        return Response("not found", status_code=404)

    queue: asyncio.Queue = job["queue"]

    async def event_stream():
        while True:
            if await request.is_disconnected():
                break
            try:
                data = await asyncio.wait_for(queue.get(), timeout=1.0)
            except asyncio.TimeoutError:
                continue
            if isinstance(data, dict) and data.get("stop"):
                break
            yield f"data: {json.dumps(data)}\n\n"

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive"},
    )


def _safe_header_filename(name: str) -> str:
    """Return an ASCII-only filename safe for an HTTP header value.

    HTTP headers are latin-1, so any non-ASCII character (emoji, CJK, …)
    in the song title makes FileResponse raise UnicodeEncodeError. We keep
    the extension and replace the rest with a sanitized ASCII stem.
    """
    if not name:
        return "download"
    root, ext = os.path.splitext(name)
    # Strip anything that is not printable ASCII; replace the gap with "_".
    stem = "".join(c if 32 <= ord(c) < 127 else "_" for c in root).strip("_") or "download"
    return stem + ext


@app.get("/api/download/{job_id}/file")
async def download_file(job_id: str):
    """Stream completed download file back to browser for native download."""
    job = jobs.get(job_id)
    if not job:
        return Response("not found", status_code=404)
    filename = job.get("_last_filename")
    if not filename or not os.path.exists(filename):
        return Response("file not ready", status_code=404)
    return FileResponse(
        filename,
        media_type="application/octet-stream",
        headers={"Content-Disposition": f'attachment; filename="{_safe_header_filename(os.path.basename(filename))}"'},
    )


@app.post("/api/downloads")
async def start_download_placeholder(job: dict = Body(...)):
    """Legacy placeholder; real entry point is POST /api/download."""
    return {"job_id": "pending", "status": "not_implemented",
            "detail": "use POST /api/download instead"}

