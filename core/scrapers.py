from __future__ import annotations

import importlib
import os
from urllib.parse import quote


def _normalize_youtube(item: dict) -> dict:
    return {
        "title": item.get("title") or "",
        "duration": item.get("duration") or "",
        "thumbnail": item.get("thumbnail") or "",
        "id": item.get("video_id") or "",
        "source": "YouTube",
    }


def _normalize_ytmusic(item: dict) -> dict:
    return {
        "title": item.get("title") or "",
        "duration": "",
        "thumbnail": item.get("thumbnail") or "",
        "id": item.get("videoId") or "",
        "source": "YouTube Music",
    }


def _download_item_youtube(item: dict) -> dict:
    """Build the item dict audio.youtube.download_audio expects."""
    return {
        "video_id": item["id"],
        "thumbnail": item.get("thumbnail") or "",
    }


def _download_item_ytmusic(item: dict) -> dict:
    """Build the item dict audio.youtube_music.download expects."""
    return {
        "videoId": item["id"],
        "thumbnail": item.get("thumbnail") or "",
    }


def _normalize_video_youtube(item: dict) -> dict:
    return {
        "title": item.get("title") or "",
        "duration": item.get("duration") or "",
        "thumbnail": item.get("thumbnail") or "",
        "id": item.get("video_id") or "",
        "source": "YouTube",
    }

def _slug(s: str) -> str:
    s = "".join(c if c.isalnum() else "_" for c in s.lower()).strip("_")
    return s or "image"

def _passthrough(item: dict) -> dict:
    return item

def _normalize_ddg(item: dict) -> dict:
    return {
        "title": item.get("title") or "",
        "thumbnail": item.get("thumbnail") or "",
        "id": _slug(item.get("title") or "image"),
        "source": "DuckDuckGo",
    }

def _normalize_google(item: dict) -> dict:
    return {
        "title": item.get("title") or "",
        "thumbnail": item.get("thumbnail") or item.get("image_url") or "",  # ← key mismatch
        "id": _slug(item.get("title") or "image"),
        "source": "GoogleImages",
        "download_url": item.get("image_url") or "",
    }

def _normalize_instagram(item: dict) -> dict:
    """Normalise an Instagram result item for the web frontend.

    Instagram fetches media to disk during the scrape (see
    image/instagram.py), so the thumbnail is a *local* file, not a remote
    URL. The web frontend cannot load local paths directly, so we expose it
    through a same-origin endpoint (/api/ig-media/<name>) the backend serves
    in backend/main.py. The raw ``_source_path`` is preserved so the download
    endpoint can copy the already-fetched file without re-scraping.
    """
    source_path = item.get("_source_path", "") or ""
    if source_path and os.path.exists(source_path):
        thumb = f"/api/ig-media/{quote(os.path.basename(source_path))}"
    else:
        thumb = item.get("thumbnail", "") or ""
    return {
        "title": item.get("title") or "",
        "url": item.get("url", "") or "",
        "thumbnail": thumb,
        "id": item.get("_media_id") or item.get("shortcode") or item.get("id") or "",
        "source": "Instagram",
        "_source_path": source_path,
        "_media_type": item.get("_media_type", "image"),
        "_download_all_items": item.get("_download_all_items", []),
        "_error": bool(item.get("_error", False)),
    }


_IMAGE_SITE_SCRAPERS = {
    "DuckDuckGo":   ("image.duckduckgo_search", "scrape_results", _normalize_ddg,   "download_image", _passthrough),
    "GoogleImages": ("image.google_image",      "scrape_results", _normalize_google, "download_image", _passthrough),
    "Instagram":    ("image.instagram",         "fetch_instagram_posts", _normalize_instagram, "download_instagram_post", _passthrough),
    # "Alphacoders":  ("image.alphacoders",       "Scrap_results",    _normalize_ac,   "Download_image", _passthrough),
    # "4kwallpapers": ("image._4kwallpapers",      "Scrap_results",    _normalize_4k,   "Download_image", _passthrough),
    # "Pinterest":    ("image.pinterest",         "Scrap_results",    _normalize_pin,  "Download_image", _passthrough),
}


def _download_item_video_youtube(item: dict) -> dict:
    """Build the item dict video.youtube.download_video expects."""
    return {
        "video_id": item["id"],
        "thumbnail": item.get("thumbnail") or "",
    }


def _normalize_jdownloader(item: dict) -> dict:
    return {
        "title": item.get("title") or "",
        "duration": item.get("duration") or "",
        "thumbnail": item.get("thumbnail") or "",
        "id": item.get("video_id") or "",
        "source": "JDownloader",
    }


def _download_item_jdownloader(item: dict) -> dict:
    """Build the item dict video.Jdownloader.download_fn expects."""
    return {
        "video_id": item["id"],
        "thumbnail": item.get("thumbnail") or "",
    }


# site name -> (module path, scrape fn name, normalizer, download fn name, download item builder)
_AUDIO_SITE_SCRAPERS = {
    "YouTube": (
        "audio.youtube",
        "scrape_results",
        _normalize_youtube,
        "download_audio",
        _download_item_youtube,
    ),
    "YouTube Music": (
        "audio.youtube_music",
        "scrape_results",
        _normalize_ytmusic,
        "download",
        _download_item_ytmusic,
    ),
}

_VIDEO_SITE_SCRAPERS = {
    "YouTube": (
        "video.youtube",
        "scrape_results",
        _normalize_video_youtube,
        "download_video",
        _download_item_video_youtube,
    ),
    "JDownloader": (
        "video.Jdownloader",
        "scrap_result",
        _normalize_jdownloader,
        "download_fn",
        _download_item_jdownloader,
    ),
}

def _normalize_anime(item: dict) -> dict:
    return {
        "title": item.get("title") or "",
        "thumbnail": item.get("thumbnail") or "",
        "id": str(item.get("anilist_id") or item.get("title") or ""),
        "source": "AniList",
        "episodes": item.get("episodes"),
        "season": item.get("season"),
        "season_year": item.get("season_year"),
        "status": item.get("status"),
        "genres": item.get("genres") or [],
    }


def _download_item_anime(item: dict) -> dict:
    """Build the item dict anime.anime.download_anime expects."""
    return {
        "title": item.get("title") or "",
        "romaji": item.get("romaji") or item.get("title") or "",
        "query": item.get("title") or "",
    }


_ANIME_SITE_SCRAPERS = {
    "AniList": (
        "anime.anime",
        "scrape_results",
        _normalize_anime,
        "download_anime",
        _download_item_anime,
    ),
}

_REGISTRY = {
    "audio": _AUDIO_SITE_SCRAPERS,
    "video": _VIDEO_SITE_SCRAPERS,
    "images": _IMAGE_SITE_SCRAPERS,
    "anime": _ANIME_SITE_SCRAPERS,
}


def _load(module_path: str, fn_name: str):
    module = importlib.import_module(module_path)
    return getattr(module, fn_name)


def dispatch(category: str, site: str, query: str, max_results: int = 10) -> list[dict]:
    """Return a normalised list of result dicts for one category/site.

    Raises a ValueError with a helpful message if the scraper's optional
    dependencies are not installed, so the API endpoint can surface that
    instead of crashing the server on startup.
    """
    sites = _REGISTRY.get(category)
    if sites is None or site not in sites:
        raise ValueError(f"Unsupported category/site: {category}/{site}")

    module_path, scrape_name, normalizer, _dl_name, _build = sites[site]
    try:
        scrape_fn = _load(module_path, scrape_name)
    except Exception as exc:
        raise ValueError(
            f"The '{site}' scraper could not be loaded (missing optional "
            f"dependency): {exc}"
        ) from exc

    raw = scrape_fn(query)
    return [normalizer(r) for r in (raw or [])][:max_results]


def get_normalizer(category: str, site: str):
    """Return the normalizer for a category/site (used by the streaming search)."""
    sites = _REGISTRY.get(category)
    if sites is None or site not in sites:
        raise ValueError(f"Unsupported category/site: {category}/{site}")
    return sites[site][2]


def scrape_with_callback(category: str, site: str, query: str, on_result) -> list[dict]:
    """Scrape a site, invoking ``on_result(raw_item)`` for each result as soon as
    it is available. Scrapers that accept an ``on_result`` parameter (e.g.
    Instagram) stream live; others fall back to scraping all at once and then
    emitting each item, so callers get a uniform interface.
    """
    import inspect

    sites = _REGISTRY.get(category)
    if sites is None or site not in sites:
        raise ValueError(f"Unsupported category/site: {category}/{site}")

    module_path, scrape_name, _norm, _dl_name, _build = sites[site]
    scrape_fn = _load(module_path, scrape_name)
    if "on_result" in inspect.signature(scrape_fn).parameters:
        return scrape_fn(query, on_result=on_result) or []
    raw = scrape_fn(query) or []
    for item in raw:
        on_result(item)
    return raw


def dispatch_download(category: str, site: str, item: dict):
    """Return (download_fn, prepared_item) for a normalized result item.

    The download_fn signature is ``download_fn(item, progress_hook=None,
    settings=None)``.
    """
    sites = _REGISTRY.get(category)
    if sites is None or site not in sites:
        raise ValueError(f"Unsupported category/site: {category}/{site}")

    module_path, _scrape_name, _norm, dl_name, build_item = sites[site]
    download_fn = _load(module_path, dl_name)
    return download_fn, build_item(item)
