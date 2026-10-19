"""Local templates, formatting and page context helpers."""

from __future__ import annotations

import re
import sqlite3
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlencode

from fastapi import HTTPException, Request
from fastapi.templating import Jinja2Templates

from video_filters import FILTER_RANGES, LANGUAGE_NAMES, VideoFilters, language_label

from . import catalog, common, config, media as media_files


templates = Jinja2Templates(directory=str(config.APP_DIR / "templates"))


def collection_preview_thumb_rel(
    collection: Dict[str, Any],
    cache: Dict[str, List[str]],
) -> Optional[str]:
    source_kind = str(collection.get("source_kind") or "")

    if source_kind != "channels":
        return collection.get("thumb_rel")

    rel = collection.get("rel_path")
    if not rel:
        return collection.get("thumb_rel")

    try:
        collection_dir = (config.ROOT / str(rel)).resolve()
    except Exception:
        return collection.get("thumb_rel")

    try:
        collection_dir.relative_to(config.ROOT)
    except Exception:
        return collection.get("thumb_rel")

    names = media_files.dir_names(collection_dir, cache)
    avatar_file = media_files.find_channel_avatar(collection_dir, names)
    if avatar_file:
        try:
            return media_files.relpath(avatar_file)
        except Exception:
            pass

    return collection.get("thumb_rel")


def enrich_collection_previews(
    collections: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    cache: Dict[str, List[str]] = {}
    result: List[Dict[str, Any]] = []

    for c in collections:
        row = dict(c)
        row["preview_thumb_rel"] = collection_preview_thumb_rel(row, cache)
        result.append(row)

    return result


def fmt_duration(value: Any) -> str:
    if value is None or value == "":
        return ""
    try:
        seconds = int(float(value))
    except Exception:
        return ""

    h = seconds // 3600
    m = (seconds % 3600) // 60
    s = seconds % 60

    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


def fmt_date(value: Any) -> str:
    if value is None or value == "":
        return ""

    if isinstance(value, int):
        try:
            return datetime.fromtimestamp(value).strftime("%Y-%m-%d")
        except Exception:
            return ""

    s = str(value)

    if re.fullmatch(r"\d{8}", s):
        return f"{s[0:4]}-{s[4:6]}-{s[6:8]}"

    try:
        n = int(float(s))
        if n > 100000000:
            return datetime.fromtimestamp(n).strftime("%Y-%m-%d")
    except Exception:
        pass

    return s[:10]


def fmt_num(value: Any) -> str:
    if value is None or value == "":
        return "0"
    try:
        return f"{int(value):,}"
    except Exception:
        return str(value)


def fmt_views(value: Any) -> str:
    if value is None or value == "":
        return ""
    return f"{fmt_num(value)} views"


def fmt_size(value: Any) -> str:
    if value is None or value == "":
        return ""
    try:
        n = float(value)
    except Exception:
        return ""

    units = ["B", "KB", "MB", "GB", "TB"]
    i = 0
    while n >= 1024 and i < len(units) - 1:
        n /= 1024
        i += 1

    if i == 0:
        return f"{int(n)} {units[i]}"
    return f"{n:.1f} {units[i]}"


templates.env.filters["duration"] = fmt_duration
templates.env.filters["datefmt"] = fmt_date
templates.env.filters["num"] = fmt_num
templates.env.filters["views"] = fmt_views
templates.env.filters["size"] = fmt_size


def stable_hash(value: str) -> int:
    h = 2166136261
    for b in value.encode("utf-8", errors="replace"):
        h ^= b
        h = (h * 16777619) & 0xFFFFFFFF
    return h


def playlist_thumb_style(name: Any) -> str:
    text = common.clean_text(name, 500) or "Playlist"
    h = stable_hash(text)

    hue_a = h % 360
    hue_b = (hue_a + 28 + ((h >> 7) % 86)) % 360
    sat_a = 52 + ((h >> 16) % 26)
    sat_b = 42 + ((h >> 22) % 24)
    light_a = 30 + ((h >> 3) % 14)
    light_b = 18 + ((h >> 10) % 12)
    pattern_angle = 14 + (h % 152)
    pattern_alpha = 0.10 + (((h >> 26) % 13) / 100)
    text_light = 90 + ((h >> 18) % 8)
    accent_hue = (hue_b + 140) % 360

    return "".join(
        [
            f"--pt-bg1:hsl({hue_a} {sat_a}% {light_a}%);",
            f"--pt-bg2:hsl({hue_b} {sat_b}% {light_b}%);",
            f"--pt-overlay:hsla({accent_hue} 92% 92% / {pattern_alpha:.2f});",
            f"--pt-angle:{pattern_angle}deg;",
            f"--pt-text:hsl(0 0% {text_light}%);",
        ]
    )


templates.env.globals["playlist_thumb_style"] = playlist_thumb_style


def page_links(request: Request, page: int, pages: int) -> Tuple[Optional[str], Optional[str]]:
    prev_url = str(request.url.include_query_params(page=page - 1)) if page > 1 else None
    next_url = str(request.url.include_query_params(page=page + 1)) if page < pages else None
    return prev_url, next_url


def request_video_filters(request: Request) -> VideoFilters:
    try:
        return VideoFilters.from_query(request.query_params)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def common_context(request: Request, con: sqlite3.Connection, **extra: Any) -> Dict[str, Any]:
    ctx = {
        "request": request,
        "root": str(config.ROOT),
        "stats": catalog.get_stats(con),
    }
    ctx.update(extra)
    filters = extra.get("filters")
    if filters is not None:
        values = filters.query_values()
        languages = set(LANGUAGE_NAMES)
        languages.update(
            row[0] for row in con.execute("SELECT DISTINCT language FROM videos WHERE language IS NOT NULL AND language != ''")
            if row[0] != "und"
        )
        if filters.language and filters.language != "und":
            languages.add(filters.language)
        ctx.update(
            filter_values=values,
            filter_query=urlencode(values),
            filter_ranges=FILTER_RANGES,
            filter_languages=sorted(((code, language_label(code)) for code in languages), key=lambda item: item[1]),
            filter_metadata_pending=bool(con.execute(
                "SELECT 1 FROM videos WHERE is_collection_meta = 0 AND has_subtitles IS NULL LIMIT 1"
            ).fetchone()),
            clear_filters_url=str(request.url.remove_query_params([*VideoFilters.__dataclass_fields__, "page"])),
            source_filter_urls={kind: str(
                request.url.remove_query_params(["page", "source"]).include_query_params(**({"source": kind} if kind else {}))
            ) for kind in ("", "playlists", "channels")},
            filter_form_values={
                key: extra.get(context_key, "") for key, context_key in (
                    ("q", "q"), ("source", "source"), ("media", "media"),
                    ("sort", "sort"), ("view", "view_mode"), ("items", "items_mode"),
                    ("collection_name", "collection_name"),
                ) if context_key in extra
            },
        )
    return ctx
