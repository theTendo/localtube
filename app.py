#!/usr/bin/env python3
from __future__ import annotations

import argparse
import functools
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
import uvicorn


APP_DIR = Path(__file__).resolve().parent

ROOT = Path(
    os.environ.get("YT_ROOT", "/media/tendo/22TB_HDD_1/scraps/youtube")
).expanduser().resolve()

DB_PATH = Path(
    os.environ.get("YTWEB_DB", str(APP_DIR / "ytweb.sqlite3"))
).expanduser().resolve()

PAGE_SIZE = int(os.environ.get("YTWEB_PAGE_SIZE", "60"))
INCLUDE_CONFLICTS = os.environ.get("YTWEB_INCLUDE_CONFLICTS", "0").lower() in {
    "1", "true", "yes", "on"
}
MAX_THUMB_BYTES = int(os.environ.get("YTWEB_MAX_THUMB_BYTES", "900000"))
YT_DLP_BIN = os.environ.get("YT_DLP_BIN", "yt-dlp")
YT_DLP_JS_RUNTIMES = os.environ.get("YT_DLP_JS_RUNTIMES", "node,deno")
YT_DLP_COOKIES_FROM_BROWSER = os.environ.get("YT_DLP_COOKIES_FROM_BROWSER", "")
YT_DLP_COOKIES_FILE = os.environ.get("YT_DLP_COOKIES_FILE", "")
YT_DLP_EXTRACTOR_ARGS = os.environ.get("YT_DLP_EXTRACTOR_ARGS", "")
DOWNLOAD_JOB_HISTORY = int(os.environ.get("YTWEB_DOWNLOAD_JOB_HISTORY", "120"))
DOWNLOAD_RESULT_HISTORY = int(os.environ.get("YTWEB_DOWNLOAD_RESULT_HISTORY", "50"))
REINDEX_JOB_HISTORY = int(os.environ.get("YTWEB_REINDEX_JOB_HISTORY", "12"))
REINDEX_LOG_HISTORY = int(os.environ.get("YTWEB_REINDEX_LOG_HISTORY", "400"))

VIDEO_EXTS = [
    "mkv", "mp4", "webm", "mov", "avi", "m4v", "flv", "ts", "m2ts", "mpg", "mpeg"
]
AUDIO_EXTS = ["m4a", "mp3", "opus", "ogg", "wav", "flac"]
MEDIA_EXTS = VIDEO_EXTS + AUDIO_EXTS
IMAGE_EXTS = ["jpg", "jpeg", "png", "webp", "avif"]
TEXT_EXTS = ["srt", "vtt", "ass", "ssa", "json", "txt"]

VIDEO_COLS = [
    "source_kind",
    "collection_name",
    "collection_rel",
    "info_rel",
    "media_rel",
    "thumb_rel",
    "title",
    "uploader",
    "channel",
    "channel_id",
    "youtube_id",
    "duration",
    "upload_date",
    "timestamp",
    "view_count",
    "description",
    "webpage_url",
    "filename",
    "basename",
    "ext",
    "width",
    "height",
    "filesize",
    "mtime",
    "is_collection_meta",
    "is_conflict",
    "tags",
    "categories",
]


app = FastAPI(title="LocalTube")
app.mount("/static", StaticFiles(directory=str(APP_DIR / "static")), name="static")
templates = Jinja2Templates(directory=str(APP_DIR / "templates"))
download_jobs_lock = threading.Lock()
download_jobs: Dict[str, Dict[str, Any]] = {}
reindex_jobs_lock = threading.Lock()
reindex_jobs: Dict[str, Dict[str, Any]] = {}
reindex_active_job_id: Optional[str] = None
DEFAULT_EXEC_PATH_PARTS = [
    str(Path.home() / ".local" / "bin"),
    str(Path.home() / ".local" / "pipx" / "venvs" / "yt-dlp" / "bin"),
    "/home/tendo/.local/bin",
    "/home/tendo/.local/pipx/venvs/yt-dlp/bin",
    "/usr/local/sbin",
    "/usr/local/bin",
    "/usr/sbin",
    "/usr/bin",
    "/sbin",
    "/bin",
]


def connect_db() -> sqlite3.Connection:
    con = sqlite3.connect(str(DB_PATH))
    con.row_factory = sqlite3.Row
    return con


def init_db(reset: bool = False) -> None:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    con = connect_db()
    try:
        if reset:
            con.executescript(
                """
                DROP TABLE IF EXISTS videos;
                DROP TABLE IF EXISTS collections;
                """
            )

        con.executescript(
            """
            PRAGMA journal_mode=WAL;
            PRAGMA synchronous=NORMAL;

            CREATE TABLE IF NOT EXISTS videos (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_kind TEXT NOT NULL,
                collection_name TEXT NOT NULL,
                collection_rel TEXT NOT NULL,
                info_rel TEXT NOT NULL UNIQUE,
                media_rel TEXT,
                thumb_rel TEXT,
                title TEXT,
                uploader TEXT,
                channel TEXT,
                channel_id TEXT,
                youtube_id TEXT,
                duration INTEGER,
                upload_date TEXT,
                timestamp INTEGER,
                view_count INTEGER,
                description TEXT,
                webpage_url TEXT,
                filename TEXT,
                basename TEXT,
                ext TEXT,
                width INTEGER,
                height INTEGER,
                filesize INTEGER,
                mtime INTEGER,
                is_collection_meta INTEGER DEFAULT 0,
                is_conflict INTEGER DEFAULT 0,
                tags TEXT,
                categories TEXT
            );

            CREATE TABLE IF NOT EXISTS collections (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_kind TEXT NOT NULL,
                name TEXT NOT NULL,
                rel_path TEXT NOT NULL UNIQUE,
                title TEXT,
                thumb_rel TEXT,
                item_count INTEGER DEFAULT 0,
                media_count INTEGER DEFAULT 0,
                latest_mtime INTEGER,
                updated_at INTEGER
            );

            CREATE INDEX IF NOT EXISTS idx_videos_source_collection
                ON videos(source_kind, collection_name);

            CREATE INDEX IF NOT EXISTS idx_videos_mtime
                ON videos(mtime DESC);

            CREATE INDEX IF NOT EXISTS idx_videos_timestamp
                ON videos(timestamp DESC);

            CREATE INDEX IF NOT EXISTS idx_videos_title
                ON videos(title COLLATE NOCASE);

            CREATE INDEX IF NOT EXISTS idx_collections_kind_name
                ON collections(source_kind, name);
            """
        )
        con.commit()
    finally:
        con.close()


@app.on_event("startup")
def _startup() -> None:
    init_db(reset=False)


def is_conflict_name(name: str) -> bool:
    return ".CONFLICT_" in name or "CONFLICT_from_" in name


YOUTUBE_VIDEO_ID_RE = re.compile(r"__([A-Za-z0-9_-]{11})(?:$|[._-])")


def youtube_id_from_stem(stem: str) -> Optional[str]:
    """
    Supports new scraper naming:

        %(title)s__%(id)s.%(ext)s

    Example:

        Some_Video_Title__dQw4w9WgXcQ.info.json
    """
    m = YOUTUBE_VIDEO_ID_RE.search(stem)
    if m:
        return m.group(1)
    return None


def as_int(value: Any) -> Optional[int]:
    if value is None or value == "":
        return None
    try:
        return int(float(value))
    except Exception:
        return None


def clean_text(value: Any, max_len: int = 20000) -> Optional[str]:
    if value is None:
        return None
    s = str(value).replace("\x00", "")
    if len(s) > max_len:
        s = s[:max_len]
    return s


def compact_json(value: Any, max_len: int = 20000) -> Optional[str]:
    if value is None:
        return None
    try:
        s = json.dumps(value, ensure_ascii=False)
    except Exception:
        return None
    return s[:max_len]


def relpath(path: Path) -> str:
    return path.resolve().relative_to(ROOT).as_posix()


def info_stem(info_file: Path) -> str:
    name = info_file.name
    idx = name.find(".info.json")
    if idx == -1:
        return info_file.stem
    return name[:idx]


def iter_info_files(collection_dir: Path) -> Iterable[Path]:
    for p in collection_dir.rglob("*.info.json"):
        if not INCLUDE_CONFLICTS and is_conflict_name(p.name):
            continue
        yield p

    if INCLUDE_CONFLICTS:
        for p in collection_dir.rglob("*.info.json.CONFLICT*"):
            yield p


def dir_names(dir_path: Path, cache: Dict[str, List[str]]) -> List[str]:
    key = str(dir_path)
    if key not in cache:
        try:
            cache[key] = list(os.listdir(dir_path))
        except OSError:
            cache[key] = []
    return cache[key]


def find_media_file(parent: Path, stem: str, names: List[str]) -> Optional[Path]:
    lower_to_name = {n.lower(): n for n in names}

    for ext in MEDIA_EXTS:
        exact = f"{stem}.{ext}"
        hit = lower_to_name.get(exact.lower())
        if hit:
            return parent / hit

    if INCLUDE_CONFLICTS:
        for ext in MEDIA_EXTS:
            prefix = f"{stem}.{ext}.conflict".lower()
            for n in names:
                if n.lower().startswith(prefix):
                    return parent / n

    return None


def image_like_name(name: str) -> bool:
    lower = name.lower()
    for ext in IMAGE_EXTS:
        if lower.endswith("." + ext) or f".{ext}.conflict" in lower:
            return True
    return False


def find_thumbnail(parent: Path, stem: str, names: List[str]) -> Optional[Path]:
    candidates: List[Tuple[Tuple[int, int, int], Path]] = []
    prefix = stem + "."

    for n in names:
        if not n.startswith(prefix):
            continue
        if not INCLUDE_CONFLICTS and is_conflict_name(n):
            continue
        if not image_like_name(n):
            continue

        p = parent / n
        try:
            size = p.stat().st_size
        except OSError:
            continue

        lower = n.lower()
        numbered = 1 if re.search(
            r"\.\d+\.(jpg|jpeg|png|webp|avif)(\.|$)", lower
        ) else 0

        under_limit = 1 if size <= MAX_THUMB_BYTES else 0

        # Prefer numbered YouTube thumbs.
        # Then prefer largest thumb under MAX_THUMB_BYTES.
        # If all are too large, prefer the smallest too-large one.
        size_score = size if under_limit else -size
        score = (numbered, under_limit, size_score)
        candidates.append((score, p))

    if not candidates:
        return None

    candidates.sort(key=lambda x: x[0], reverse=True)
    return candidates[0][1]


def find_channel_avatar(parent: Path, names: List[str]) -> Optional[Path]:
    candidates: List[Tuple[Tuple[int, int, int], Path]] = []

    for n in names:
        if not INCLUDE_CONFLICTS and is_conflict_name(n):
            continue
        if not image_like_name(n):
            continue

        lower = n.lower()
        if "banner" in lower:
            continue
        if "avatar" not in lower and "profile" not in lower:
            continue

        p = parent / n
        try:
            size = p.stat().st_size
        except OSError:
            continue

        match_score = 0
        if "avatar_uncropped" in lower:
            match_score = 4
        elif ".avatar." in lower or lower.endswith(".avatar"):
            match_score = 3
        elif "avatar" in lower:
            match_score = 2
        elif "profile" in lower:
            match_score = 1

        under_limit = 1 if size <= MAX_THUMB_BYTES else 0
        size_score = size if under_limit else -size
        score = (match_score, under_limit, size_score)
        candidates.append((score, p))

    if not candidates:
        return None

    candidates.sort(key=lambda x: x[0], reverse=True)
    return candidates[0][1]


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
        collection_dir = (ROOT / str(rel)).resolve()
    except Exception:
        return collection.get("thumb_rel")

    try:
        collection_dir.relative_to(ROOT)
    except Exception:
        return collection.get("thumb_rel")

    names = dir_names(collection_dir, cache)
    avatar_file = find_channel_avatar(collection_dir, names)
    if avatar_file:
        try:
            return relpath(avatar_file)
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


def guess_collection_title(
    data: Dict[str, Any],
    row: Dict[str, Any],
    source_kind: str,
    is_meta: bool,
) -> Optional[str]:
    if is_meta:
        for k in ("title", "playlist_title", "playlist", "channel", "uploader"):
            if data.get(k):
                return clean_text(data.get(k), 500)

    if source_kind == "playlists":
        for k in ("playlist_title", "playlist"):
            if data.get(k):
                return clean_text(data.get(k), 500)

    if source_kind == "channels":
        for k in ("channel", "uploader", "channel_id", "uploader_id"):
            if data.get(k):
                return clean_text(data.get(k), 500)

    return None


def build_video_row(
    info_file: Path,
    source_kind: str,
    collection_dir: Path,
    collection_name: str,
    cache: Dict[str, List[str]],
) -> Tuple[Dict[str, Any], Optional[str]]:
    stem = info_stem(info_file)
    id_from_stem = youtube_id_from_stem(stem)
    names = dir_names(info_file.parent, cache)

    with info_file.open("r", encoding="utf-8", errors="replace") as f:
        data = json.load(f)

    media_file = find_media_file(info_file.parent, stem, names)
    thumb_file = find_thumbnail(info_file.parent, stem, names)

    info_stat = info_file.stat()
    media_stat = media_file.stat() if media_file else None

    duration = as_int(data.get("duration"))
    timestamp = as_int(
        data.get("timestamp")
        or data.get("release_timestamp")
        or data.get("modified_timestamp")
    )

    webpage_url = clean_text(
        data.get("webpage_url")
        or data.get("original_url")
        or data.get("url"),
        2000,
    )

    youtube_id = clean_text(data.get("id") or id_from_stem, 200)
    item_type = str(data.get("_type") or "").lower()

    looks_video = bool(media_file) or duration is not None

    if webpage_url and ("watch?v=" in webpage_url or "/shorts/" in webpage_url):
        looks_video = True

    if youtube_id and len(youtube_id) == 11 and item_type not in {
        "playlist", "multi_video", "channel"
    }:
        looks_video = True

    is_collection_meta = 0 if looks_video else 1

    filesize = None
    if media_stat:
        filesize = int(media_stat.st_size)
    else:
        filesize = as_int(data.get("filesize") or data.get("filesize_approx"))

    mtime = int(info_stat.st_mtime)
    if media_stat:
        mtime = int(max(mtime, media_stat.st_mtime))

    title = clean_text(data.get("title") or data.get("fulltitle") or stem, 1000)
    uploader = clean_text(data.get("uploader"), 500)
    channel = clean_text(data.get("channel") or data.get("uploader"), 500)

    row: Dict[str, Any] = {
        "source_kind": source_kind,
        "collection_name": collection_name,
        "collection_rel": relpath(collection_dir),
        "info_rel": relpath(info_file),
        "media_rel": relpath(media_file) if media_file else None,
        "thumb_rel": relpath(thumb_file) if thumb_file else None,
        "title": title,
        "uploader": uploader,
        "channel": channel,
        "channel_id": clean_text(data.get("channel_id") or data.get("uploader_id"), 300),
        "youtube_id": youtube_id,
        "duration": duration,
        "upload_date": clean_text(data.get("upload_date"), 32),
        "timestamp": timestamp,
        "view_count": as_int(data.get("view_count")),
        "description": clean_text(data.get("description"), 50000),
        "webpage_url": webpage_url,
        "filename": media_file.name if media_file else info_file.name,
        "basename": stem,
        "ext": clean_text(
            media_file.suffix.lstrip(".") if media_file else data.get("ext"),
            32,
        ),
        "width": as_int(data.get("width")),
        "height": as_int(data.get("height")),
        "filesize": filesize,
        "mtime": mtime,
        "is_collection_meta": is_collection_meta,
        "is_conflict": 1 if (
            is_conflict_name(info_file.name)
            or (media_file is not None and is_conflict_name(media_file.name))
        ) else 0,
        "tags": compact_json(data.get("tags")),
        "categories": compact_json(data.get("categories")),
    }

    collection_title = guess_collection_title(
        data=data,
        row=row,
        source_kind=source_kind,
        is_meta=bool(is_collection_meta),
    )

    return row, collection_title


def insert_video(con: sqlite3.Connection, row: Dict[str, Any]) -> None:
    placeholders = ",".join(["?"] * len(VIDEO_COLS))
    cols = ",".join(VIDEO_COLS)
    values = [row.get(c) for c in VIDEO_COLS]

    con.execute(
        f"""
        INSERT INTO videos ({cols})
        VALUES ({placeholders})
        """,
        values,
    )


def scan_collection(
    con: sqlite3.Connection,
    source_kind: str,
    collection_dir: Path,
    cache: Dict[str, List[str]],
) -> Tuple[int, int, int]:
    collection_name = collection_dir.name
    collection_rel = relpath(collection_dir)

    inserted = 0
    item_count = 0
    media_count = 0
    latest_mtime = 0
    collection_title: Optional[str] = None
    collection_thumb: Optional[str] = None

    if source_kind == "channels":
        names = dir_names(collection_dir, cache)
        avatar_file = find_channel_avatar(collection_dir, names)
        if avatar_file:
            collection_thumb = relpath(avatar_file)

    for info_file in sorted(iter_info_files(collection_dir)):
        try:
            row, title_guess = build_video_row(
                info_file=info_file,
                source_kind=source_kind,
                collection_dir=collection_dir,
                collection_name=collection_name,
                cache=cache,
            )
        except Exception as exc:
            print(f"[WARN] failed reading {info_file}: {exc}", file=sys.stderr)
            continue

        try:
            insert_video(con, row)
        except sqlite3.IntegrityError:
            continue

        inserted += 1

        latest_mtime = max(latest_mtime, int(row.get("mtime") or 0))

        if title_guess and not collection_title:
            collection_title = title_guess

        if not row.get("is_collection_meta"):
            item_count += 1
            if row.get("media_rel"):
                media_count += 1
            if row.get("thumb_rel") and not collection_thumb:
                collection_thumb = row.get("thumb_rel")

    if not collection_title:
        collection_title = collection_name

    con.execute(
        """
        INSERT INTO collections (
            source_kind,
            name,
            rel_path,
            title,
            thumb_rel,
            item_count,
            media_count,
            latest_mtime,
            updated_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            source_kind,
            collection_name,
            collection_rel,
            collection_title,
            collection_thumb,
            item_count,
            media_count,
            latest_mtime,
            int(time.time()),
        ),
    )

    return item_count, media_count, inserted


def reindex(
    on_progress: Optional[Callable[[Dict[str, Any]], None]] = None,
    emit_output: bool = True,
) -> Dict[str, Any]:
    if not ROOT.exists():
        raise RuntimeError(f"YT_ROOT does not exist: {ROOT}")

    def publish(**payload: Any) -> None:
        if not on_progress:
            return
        try:
            on_progress(dict(payload))
        except Exception:
            return

    def log(message: str, stderr: bool = False) -> None:
        if emit_output:
            print(message, file=sys.stderr if stderr else sys.stdout)
        publish(message=message)

    collections_by_source: Dict[str, List[Path]] = {}
    collections_total = 0
    for source_kind in ("playlists", "channels"):
        source_dir = ROOT / source_kind
        if source_dir.exists():
            dirs = sorted(p for p in source_dir.iterdir() if p.is_dir())
        else:
            dirs = []
        collections_by_source[source_kind] = dirs
        collections_total += len(dirs)

    publish(
        status="running",
        phase="scanning",
        collections_total=collections_total,
        collections_done=0,
        total_items=0,
        total_media=0,
        total_info=0,
        current_source="",
        current_collection="",
    )

    init_db(reset=False)
    con = connect_db()
    cache: Dict[str, List[str]] = {}

    started = time.time()
    total_items = 0
    total_media = 0
    total_info = 0
    done_collections = 0

    try:
        publish(
            status="running",
            phase="resetting",
            current_source="",
            current_collection="",
        )
        con.executescript(
            """
            DELETE FROM videos;
            DELETE FROM collections;
            DELETE FROM sqlite_sequence
            WHERE name IN ('videos', 'collections');
            """
        )
        con.commit()

        for source_kind in ("playlists", "channels"):
            source_dir = ROOT / source_kind
            if not source_dir.exists():
                log(f"[WARN] missing {source_dir}", stderr=True)
                continue

            for collection_dir in collections_by_source.get(source_kind, []):
                publish(
                    status="running",
                    phase="scanning",
                    current_source=source_kind,
                    current_collection=collection_dir.name,
                    collections_done=done_collections,
                    collections_total=collections_total,
                    total_items=total_items,
                    total_media=total_media,
                    total_info=total_info,
                )

                item_count, media_count, inserted = scan_collection(
                    con=con,
                    source_kind=source_kind,
                    collection_dir=collection_dir,
                    cache=cache,
                )
                con.commit()

                total_items += item_count
                total_media += media_count
                total_info += inserted
                done_collections += 1

                summary_line = (
                    f"[{source_kind}] {collection_dir.name}: "
                    f"{item_count} visible items, {media_count} media files, "
                    f"{inserted} info json"
                )
                log(summary_line)
                publish(
                    status="running",
                    phase="scanning",
                    current_source=source_kind,
                    current_collection=collection_dir.name,
                    last_collection=summary_line,
                    collections_done=done_collections,
                    collections_total=collections_total,
                    total_items=total_items,
                    total_media=total_media,
                    total_info=total_info,
                )

        publish(
            status="running",
            phase="vacuum",
            current_source="",
            current_collection="",
            collections_done=done_collections,
            collections_total=collections_total,
            total_items=total_items,
            total_media=total_media,
            total_info=total_info,
        )
        con.execute("VACUUM")
        con.commit()
    finally:
        con.close()

    elapsed = time.time() - started
    result = {
        "total_items": total_items,
        "total_media": total_media,
        "total_info": total_info,
        "collections_total": collections_total,
        "collections_done": done_collections,
        "elapsed": elapsed,
    }
    publish(
        status="completed",
        phase="done",
        current_source="",
        current_collection="",
        **result,
    )

    if emit_output:
        print()
        print(f"Indexed {total_items} visible items")
        print(f"Indexed {total_media} media files")
        print(f"Read {total_info} info JSON files")
        print(f"DB: {DB_PATH}")
        print(f"Elapsed: {elapsed:.1f}s")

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


def rows_to_dicts(rows: Iterable[sqlite3.Row]) -> List[Dict[str, Any]]:
    return [dict(r) for r in rows]


def get_stats(con: sqlite3.Connection) -> Dict[str, Any]:
    v = con.execute(
        """
        SELECT
            COUNT(*) AS videos,
            COALESCE(SUM(CASE WHEN media_rel IS NOT NULL THEN 1 ELSE 0 END), 0)
                AS media
        FROM videos
        WHERE is_collection_meta = 0
        """
    ).fetchone()

    c = con.execute(
        """
        SELECT
            COALESCE(SUM(CASE WHEN source_kind = 'channels' THEN 1 ELSE 0 END), 0)
                AS channels,
            COALESCE(SUM(CASE WHEN source_kind = 'playlists' THEN 1 ELSE 0 END), 0)
                AS playlists
        FROM collections
        """
    ).fetchone()

    return {
        "videos": int(v["videos"] or 0),
        "media": int(v["media"] or 0),
        "channels": int(c["channels"] or 0),
        "playlists": int(c["playlists"] or 0),
    }


SORTS = {
    "downloaded": "COALESCE(mtime, 0) DESC, id DESC",
    "uploaded": "COALESCE(timestamp, 0) DESC, upload_date DESC, id DESC",
    "title": "title COLLATE NOCASE ASC, id DESC",
    "duration": "COALESCE(duration, 0) DESC, id DESC",
    "views": "COALESCE(view_count, 0) DESC, id DESC",
    "size": "COALESCE(filesize, 0) DESC, id DESC",
}

VIEW_MODES = {"grid", "list"}
ITEM_MODES = {"paged", "all"}


def search_terms(q: str) -> List[str]:
    return [t for t in re.split(r"\s+", q.strip()) if t]


def normalize_view_mode(view: str) -> str:
    return view if view in VIEW_MODES else "grid"


def normalize_items_mode(items: str) -> str:
    return items if items in ITEM_MODES else "paged"


def stable_hash(value: str) -> int:
    h = 2166136261
    for b in value.encode("utf-8", errors="replace"):
        h ^= b
        h = (h * 16777619) & 0xFFFFFFFF
    return h


def playlist_thumb_style(name: Any) -> str:
    text = clean_text(name, 500) or "Playlist"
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


def video_where(
    q: str = "",
    source_kind: str = "",
    collection_name: str = "",
    media: str = "all",
) -> Tuple[str, List[Any]]:
    where = ["is_collection_meta = 0"]
    params: List[Any] = []

    if source_kind in {"channels", "playlists"}:
        where.append("source_kind = ?")
        params.append(source_kind)

    if collection_name:
        where.append("collection_name = ?")
        params.append(collection_name)

    if media == "available":
        where.append("media_rel IS NOT NULL")
    elif media == "missing":
        where.append("media_rel IS NULL")

    fields = [
        "title",
        "uploader",
        "channel",
        "collection_name",
        "filename",
        "description",
        "youtube_id",
    ]

    for term in search_terms(q):
        clause = "(" + " OR ".join(
            f"{field} LIKE ? COLLATE NOCASE" for field in fields
        ) + ")"
        where.append(clause)
        params.extend([f"%{term}%"] * len(fields))

    return " AND ".join(where), params


def page_bounds(total: int, page: int, page_size: int) -> Tuple[int, int, int]:
    if page_size <= 0:
        return 1, 1, 0

    pages = max(1, (total + page_size - 1) // page_size)
    page = max(1, min(page, pages))
    offset = (page - 1) * page_size
    return page, pages, offset


def page_links(request: Request, page: int, pages: int) -> Tuple[Optional[str], Optional[str]]:
    prev_url = str(request.url.include_query_params(page=page - 1)) if page > 1 else None
    next_url = str(request.url.include_query_params(page=page + 1)) if page < pages else None
    return prev_url, next_url


def fetch_video_page(
    con: sqlite3.Connection,
    q: str = "",
    source_kind: str = "",
    collection_name: str = "",
    media: str = "all",
    sort: str = "downloaded",
    page: int = 1,
    items: str = "paged",
) -> Tuple[List[Dict[str, Any]], int, int, int]:
    where_sql, params = video_where(q, source_kind, collection_name, media)
    order_sql = SORTS.get(sort, SORTS["downloaded"])
    items_mode = normalize_items_mode(items)
    page_size = PAGE_SIZE if items_mode == "paged" else 0

    total = int(
        con.execute(
            f"SELECT COUNT(*) FROM videos WHERE {where_sql}",
            params,
        ).fetchone()[0]
    )

    page, pages, offset = page_bounds(total, page, page_size)

    query = f"""
        SELECT *
        FROM videos
        WHERE {where_sql}
        ORDER BY {order_sql}
    """
    query_params = list(params)

    if page_size > 0:
        query += "\nLIMIT ? OFFSET ?"
        query_params.extend([page_size, offset])

    rows = con.execute(query, query_params).fetchall()

    return rows_to_dicts(rows), total, page, pages


def count_matching_videos(
    con: sqlite3.Connection,
    q: str = "",
    source_kind: str = "",
    collection_name: str = "",
    media: str = "all",
) -> int:
    where_sql, params = video_where(q, source_kind, collection_name, media)
    return int(
        con.execute(
            f"SELECT COUNT(*) FROM videos WHERE {where_sql}",
            params,
        ).fetchone()[0]
    )


def select_matching_video_ids(
    con: sqlite3.Connection,
    q: str = "",
    source_kind: str = "",
    collection_name: str = "",
    media: str = "all",
) -> List[int]:
    where_sql, params = video_where(q, source_kind, collection_name, media)
    rows = con.execute(
        f"""
        SELECT id
        FROM videos
        WHERE {where_sql}
        ORDER BY COALESCE(timestamp, 0) DESC, id DESC
        """,
        params,
    ).fetchall()
    return [int(r["id"]) for r in rows]


def common_context(request: Request, con: sqlite3.Connection, **extra: Any) -> Dict[str, Any]:
    ctx = {
        "request": request,
        "root": str(ROOT),
        "stats": get_stats(con),
    }
    ctx.update(extra)
    return ctx


def yt_exec_env() -> Dict[str, str]:
    env = dict(os.environ)
    current_parts = [p for p in env.get("PATH", "").split(":") if p]
    merged: List[str] = []
    seen: set[str] = set()

    for p in current_parts + DEFAULT_EXEC_PATH_PARTS:
        if p and p not in seen:
            seen.add(p)
            merged.append(p)

    env["PATH"] = ":".join(merged)
    return env


def resolve_yt_dlp_bin() -> Optional[str]:
    configured = YT_DLP_BIN.strip()
    configured_path = Path(configured).expanduser() if configured else None

    candidates: List[str] = []

    def add_candidate(path_like: Path | str) -> None:
        p = Path(path_like).expanduser()
        if p.is_file() and os.access(p, os.X_OK):
            s = str(p)
            if s not in candidates:
                candidates.append(s)

    if configured and configured_path and configured_path.is_absolute():
        add_candidate(configured_path)

    add_candidate(Path.home() / ".local" / "bin" / "yt-dlp")
    add_candidate("/home/tendo/.local/bin/yt-dlp")
    add_candidate(Path.home() / ".local" / "pipx" / "venvs" / "yt-dlp" / "bin" / "yt-dlp")
    add_candidate("/home/tendo/.local/pipx/venvs/yt-dlp/bin/yt-dlp")

    if configured and configured not in {"yt-dlp"}:
        found_cfg = shutil.which(configured)
        if found_cfg:
            add_candidate(found_cfg)

    found_default = shutil.which("yt-dlp")
    if found_default:
        add_candidate(found_default)

    add_candidate("/usr/local/bin/yt-dlp")

    if not candidates:
        return None

    scored: List[Tuple[int, str]] = []
    for c in candidates:
        score = 0
        if c.endswith("/.local/bin/yt-dlp"):
            score += 20
        if c == "/usr/local/bin/yt-dlp":
            score -= 10
        if configured and configured_path and str(configured_path) == c:
            score += 2

        caps = inspect_yt_dlp_capabilities(c)
        if caps.get("has_ejs"):
            score += 100
        if caps.get("has_js_runtime"):
            score += 50

        scored.append((score, c))

    scored.sort(key=lambda x: x[0], reverse=True)
    return scored[0][1]


@functools.lru_cache(maxsize=16)
def inspect_yt_dlp_capabilities(bin_path: str) -> Dict[str, Any]:
    try:
        proc = subprocess.run(
            [bin_path, "-v"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=12,
            env=yt_exec_env(),
        )
    except Exception:
        return {
            "has_ejs": False,
            "has_js_runtime": False,
        }

    out = (proc.stdout or "").lower()
    has_ejs = ("yt_dlp_ejs" in out) or ("yt-dlp-ejs" in out)
    has_js_runtime = False

    for line in out.splitlines():
        if "js runtime" not in line:
            continue
        if "none" in line:
            has_js_runtime = False
        else:
            has_js_runtime = True
        break

    return {
        "has_ejs": has_ejs,
        "has_js_runtime": has_js_runtime,
    }


def parse_csv_tokens(raw: str) -> List[str]:
    return [x.strip() for x in raw.split(",") if x.strip()]


def resolve_js_runtimes() -> List[str]:
    tokens = parse_csv_tokens(str(YT_DLP_JS_RUNTIMES or "").strip())
    if not tokens:
        tokens = ["node", "deno"]

    resolved: List[str] = []
    seen: set[str] = set()

    for token in tokens:
        runtime = token
        path = ""
        if ":" in token:
            runtime, path = token.split(":", 1)
            runtime = runtime.strip()
            path = path.strip()

        if not runtime:
            continue

        if path:
            p = Path(path).expanduser()
            if p.is_file() and os.access(p, os.X_OK):
                value = f"{runtime}:{p}"
                if value not in seen:
                    seen.add(value)
                    resolved.append(value)
            continue

        found = shutil.which(runtime)
        if found:
            value = f"{runtime}:{found}"
            if value not in seen:
                seen.add(value)
                resolved.append(value)
            continue

        # PATH may be minimal under services; check common absolute paths.
        common_candidates = [
            Path(f"/usr/bin/{runtime}"),
            Path(f"/usr/local/bin/{runtime}"),
            Path(f"/bin/{runtime}"),
        ]
        if runtime == "node":
            nvm_root = (Path.home() / ".nvm" / "versions" / "node")
            if nvm_root.is_dir():
                common_candidates.extend(sorted(nvm_root.glob("*/bin/node"), reverse=True))

        for c in common_candidates:
            if c.is_file() and os.access(c, os.X_OK):
                value = f"{runtime}:{c}"
                if value not in seen:
                    seen.add(value)
                    resolved.append(value)
                break

    return resolved


def resolve_cookies_args() -> List[str]:
    browser = str(YT_DLP_COOKIES_FROM_BROWSER or "").strip()
    if browser:
        return ["--cookies-from-browser", browser]

    cookie_file = str(YT_DLP_COOKIES_FILE or "").strip()
    if cookie_file:
        p = Path(cookie_file).expanduser()
        if p.is_file():
            return ["--cookies", str(p)]

    # Auto-detect Firefox cookies when no explicit cookie option is set.
    firefox_profiles = (Path.home() / ".mozilla" / "firefox")
    if firefox_profiles.is_dir():
        return ["--cookies-from-browser", "firefox"]

    return []


def resolve_extractor_args() -> List[str]:
    value = str(YT_DLP_EXTRACTOR_ARGS or "").strip()
    if not value:
        return []
    return ["--extractor-args", value]


def build_retry_download_cmd(url: str) -> List[str]:
    yt_bin = resolve_yt_dlp_bin()
    if not yt_bin:
        raise RuntimeError(
            "yt-dlp binary not found. Set YT_DLP_BIN or install yt-dlp in PATH."
        )

    cmd = [
        yt_bin,
        "-i",
        "--add-metadata",
        "--embed-subs",
        "--sub-langs",
        "all,-live_chat",
        "--sub-format",
        "srt/vtt/best",
        "--format",
        "bestvideo*+bestaudio/best",
        "--merge-output-format",
        "mkv",
        "--restrict-filenames",
        "--write-all-thumbnails",
        "--write-info-json",
        "--output",
        "%(title)s__%(id)s.%(ext)s",
    ]

    js_runtimes = resolve_js_runtimes()
    if js_runtimes:
        cmd.extend(["--js-runtimes", ",".join(js_runtimes)])

    cmd.extend(resolve_extractor_args())
    cmd.extend(resolve_cookies_args())
    cmd.append(url)
    return cmd


def safe_collection_path(rel_path: str) -> Path:
    p = (ROOT / rel_path).resolve()
    try:
        p.relative_to(ROOT)
    except ValueError as exc:
        raise RuntimeError("Invalid collection path") from exc
    if not p.is_dir():
        raise RuntimeError(f"Collection folder not found: {rel_path}")
    return p


def extract_video_url_from_info(info_rel: str) -> Optional[str]:
    info_file = (ROOT / info_rel).resolve()
    try:
        info_file.relative_to(ROOT)
    except ValueError:
        return None

    if not info_file.is_file():
        return None

    try:
        with info_file.open("r", encoding="utf-8", errors="replace") as f:
            data = json.load(f)
    except Exception:
        return None

    for key in ("webpage_url", "original_url"):
        value = data.get(key)
        if isinstance(value, str) and value.startswith(("http://", "https://")):
            return value

    vid = str(data.get("id") or "").strip()
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", vid):
        return f"https://www.youtube.com/watch?v={vid}"

    return None


def retry_target_url(video: Dict[str, Any]) -> Optional[str]:
    webpage_url = str(video.get("webpage_url") or "").strip()
    if webpage_url.startswith(("http://", "https://")):
        return webpage_url

    youtube_id = str(video.get("youtube_id") or "").strip()
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", youtube_id):
        return f"https://www.youtube.com/watch?v={youtube_id}"

    info_rel = str(video.get("info_rel") or "").strip()
    if info_rel:
        return extract_video_url_from_info(info_rel)

    return None


def output_tail(text: str, lines: int = 3) -> str:
    items = [line.strip() for line in text.splitlines() if line.strip()]
    if not items:
        return ""
    return " | ".join(items[-lines:])


def refresh_video_state(con: sqlite3.Connection, video: Dict[str, Any]) -> None:
    info_rel = str(video.get("info_rel") or "")
    if not info_rel:
        return

    info_file = (ROOT / info_rel).resolve()
    try:
        info_file.relative_to(ROOT)
    except ValueError:
        return

    if not info_file.is_file():
        return

    names = dir_names(info_file.parent, cache={})
    stem = info_stem(info_file)
    media_file = find_media_file(info_file.parent, stem, names)
    thumb_file = find_thumbnail(info_file.parent, stem, names)

    try:
        info_stat = info_file.stat()
    except OSError:
        return

    media_stat = None
    if media_file:
        try:
            media_stat = media_file.stat()
        except OSError:
            media_file = None

    mtime = int(info_stat.st_mtime)
    filesize = None
    ext = clean_text(video.get("ext"), 32)

    if media_stat:
        mtime = int(max(mtime, media_stat.st_mtime))
        filesize = int(media_stat.st_size)
        ext = clean_text(media_file.suffix.lstrip("."), 32) if media_file else ext

    con.execute(
        """
        UPDATE videos
        SET
            media_rel = ?,
            thumb_rel = ?,
            ext = ?,
            filesize = ?,
            mtime = ?
        WHERE id = ?
        """,
        (
            relpath(media_file) if media_file else None,
            relpath(thumb_file) if thumb_file else None,
            ext,
            filesize,
            mtime,
            int(video["id"]),
        ),
    )


def recalc_collection_counts(
    con: sqlite3.Connection,
    source_kind: str,
    collection_name: str,
) -> None:
    row = con.execute(
        """
        SELECT
            COUNT(*) AS item_count,
            COALESCE(SUM(CASE WHEN media_rel IS NOT NULL THEN 1 ELSE 0 END), 0)
                AS media_count,
            COALESCE(MAX(mtime), 0) AS latest_mtime
        FROM videos
        WHERE
            source_kind = ?
            AND collection_name = ?
            AND is_collection_meta = 0
        """,
        (source_kind, collection_name),
    ).fetchone()

    con.execute(
        """
        UPDATE collections
        SET
            item_count = ?,
            media_count = ?,
            latest_mtime = ?,
            updated_at = ?
        WHERE source_kind = ? AND name = ?
        """,
        (
            int(row["item_count"] or 0),
            int(row["media_count"] or 0),
            int(row["latest_mtime"] or 0),
            int(time.time()),
            source_kind,
            collection_name,
        ),
    )


def snapshot_reindex_job_locked(job: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(job)
    out["logs"] = [dict(item) for item in (job.get("logs") or [])]
    return out


def append_reindex_log_locked(job: Dict[str, Any], message: str) -> None:
    logs = list(job.get("logs") or [])
    logs.append(
        {
            "ts": int(time.time()),
            "message": str(message),
        }
    )
    if len(logs) > REINDEX_LOG_HISTORY:
        logs = logs[-REINDEX_LOG_HISTORY:]
    job["logs"] = logs


def trim_reindex_jobs_locked() -> None:
    if len(reindex_jobs) <= REINDEX_JOB_HISTORY:
        return

    candidates = sorted(
        (
            (int(job.get("updated_at") or 0), job_id)
            for job_id, job in reindex_jobs.items()
            if job_id != reindex_active_job_id and job.get("status") in {"completed", "failed"}
        ),
        key=lambda x: x[0],
    )
    for _, job_id in candidates:
        if len(reindex_jobs) <= REINDEX_JOB_HISTORY:
            break
        reindex_jobs.pop(job_id, None)


def snapshot_reindex_job(job_id: str) -> Optional[Dict[str, Any]]:
    with reindex_jobs_lock:
        job = reindex_jobs.get(job_id)
        if not job:
            return None
        return snapshot_reindex_job_locked(job)


def latest_reindex_job() -> Optional[Dict[str, Any]]:
    with reindex_jobs_lock:
        if reindex_active_job_id:
            active = reindex_jobs.get(reindex_active_job_id)
            if active:
                return snapshot_reindex_job_locked(active)

        if not reindex_jobs:
            return None

        latest_id = max(
            reindex_jobs.keys(),
            key=lambda job_id: int(reindex_jobs[job_id].get("updated_at") or 0),
        )
        return snapshot_reindex_job_locked(reindex_jobs[latest_id])


def update_reindex_job(job_id: str, **changes: Any) -> None:
    with reindex_jobs_lock:
        job = reindex_jobs.get(job_id)
        if not job:
            return

        message = changes.pop("message", None)
        for key, value in changes.items():
            job[key] = value

        if message:
            append_reindex_log_locked(job, str(message))

        job["updated_at"] = int(time.time())


def run_reindex_job(job_id: str) -> None:
    global reindex_active_job_id

    with reindex_jobs_lock:
        job = reindex_jobs.get(job_id)
        if not job:
            return
        job["status"] = "running"
        job["phase"] = "scanning"
        job["started_at"] = int(time.time())
        job["updated_at"] = int(time.time())
        append_reindex_log_locked(job, "Reindex started")

    def on_progress(payload: Dict[str, Any]) -> None:
        update_reindex_job(job_id, **payload)

    try:
        result = reindex(on_progress=on_progress, emit_output=False)
        with reindex_jobs_lock:
            job = reindex_jobs.get(job_id)
            if job:
                job.update(result)
                job["status"] = "completed"
                job["phase"] = "done"
                job["current_source"] = ""
                job["current_collection"] = ""
                job["finished_at"] = int(time.time())
                job["updated_at"] = int(time.time())
                append_reindex_log_locked(
                    job,
                    f"Reindex completed in {float(result.get('elapsed') or 0):.1f}s",
                )

            if reindex_active_job_id == job_id:
                reindex_active_job_id = None
            trim_reindex_jobs_locked()
    except Exception as exc:
        with reindex_jobs_lock:
            job = reindex_jobs.get(job_id)
            if job:
                job["status"] = "failed"
                job["phase"] = "failed"
                job["error"] = str(exc)
                job["current_source"] = ""
                job["current_collection"] = ""
                job["finished_at"] = int(time.time())
                job["updated_at"] = int(time.time())
                append_reindex_log_locked(job, f"[ERROR] {exc}")

            if reindex_active_job_id == job_id:
                reindex_active_job_id = None
            trim_reindex_jobs_locked()


def start_reindex_job() -> Tuple[Dict[str, Any], bool]:
    global reindex_active_job_id
    now = int(time.time())

    with reindex_jobs_lock:
        if reindex_active_job_id:
            active_job = reindex_jobs.get(reindex_active_job_id)
            if active_job and str(active_job.get("status") or "") in {"queued", "running"}:
                return snapshot_reindex_job_locked(active_job), False
            reindex_active_job_id = None

        job_id = uuid.uuid4().hex
        job: Dict[str, Any] = {
            "id": job_id,
            "status": "queued",
            "phase": "queued",
            "created_at": now,
            "updated_at": now,
            "started_at": None,
            "finished_at": None,
            "root": str(ROOT),
            "db_path": str(DB_PATH),
            "collections_total": 0,
            "collections_done": 0,
            "total_items": 0,
            "total_media": 0,
            "total_info": 0,
            "current_source": "",
            "current_collection": "",
            "last_collection": "",
            "logs": [],
        }
        append_reindex_log_locked(job, "Queued reindex job")

        reindex_jobs[job_id] = job
        reindex_active_job_id = job_id
        trim_reindex_jobs_locked()
        out = snapshot_reindex_job_locked(job)

    worker = threading.Thread(
        target=run_reindex_job,
        args=(job_id,),
        daemon=True,
    )
    worker.start()

    return out, True


def trim_download_jobs_locked() -> None:
    if len(download_jobs) <= DOWNLOAD_JOB_HISTORY:
        return

    completed: List[Tuple[int, str]] = []
    for job_id, job in download_jobs.items():
        if job.get("status") in {"completed", "failed"}:
            completed.append((int(job.get("updated_at") or 0), job_id))
    completed.sort()

    for _, job_id in completed:
        if len(download_jobs) <= DOWNLOAD_JOB_HISTORY:
            break
        download_jobs.pop(job_id, None)

    if len(download_jobs) > DOWNLOAD_JOB_HISTORY:
        all_jobs = sorted(
            (
                (int(job.get("updated_at") or 0), job_id, str(job.get("status") or ""))
                for job_id, job in download_jobs.items()
            ),
            key=lambda x: x[0],
        )
        for _, job_id, status in all_jobs:
            if len(download_jobs) <= DOWNLOAD_JOB_HISTORY:
                break
            if status in {"queued", "running"}:
                continue
            download_jobs.pop(job_id, None)


def snapshot_download_job(job_id: str) -> Optional[Dict[str, Any]]:
    with download_jobs_lock:
        job = download_jobs.get(job_id)
        if not job:
            return None
        out = dict(job)
        out["results"] = list(job.get("results") or [])
        return out


def start_download_job(
    video_ids: List[int],
    scope: str,
    q: str = "",
    source_kind: str = "",
    collection_name: str = "",
) -> Dict[str, Any]:
    now = int(time.time())
    job_id = uuid.uuid4().hex
    job: Dict[str, Any] = {
        "id": job_id,
        "scope": scope,
        "status": "queued",
        "total": len(video_ids),
        "done": 0,
        "ok": 0,
        "failed": 0,
        "created_at": now,
        "updated_at": now,
        "started_at": None,
        "finished_at": None,
        "q": q,
        "source_kind": source_kind,
        "collection_name": collection_name,
        "results": [],
    }

    with download_jobs_lock:
        download_jobs[job_id] = job
        trim_download_jobs_locked()

    worker = threading.Thread(
        target=run_download_job,
        args=(job_id, list(video_ids)),
        daemon=True,
    )
    worker.start()
    return dict(job)


def run_download_job(job_id: str, video_ids: List[int]) -> None:
    with download_jobs_lock:
        job = download_jobs.get(job_id)
        if not job:
            return
        job["status"] = "running"
        job["started_at"] = int(time.time())
        job["updated_at"] = int(time.time())

    con = connect_db()
    touched_collections: set[Tuple[str, str]] = set()

    try:
        for video_id in video_ids:
            row = con.execute(
                """
                SELECT *
                FROM videos
                WHERE id = ? AND is_collection_meta = 0
                """,
                (video_id,),
            ).fetchone()

            if not row:
                result = {
                    "video_id": video_id,
                    "title": "",
                    "ok": False,
                    "detail": "Video not found in index",
                }
            else:
                video = dict(row)
                title = str(video.get("title") or video.get("basename") or video_id)
                try:
                    ok, detail = try_download_video(video)
                    if ok:
                        refresh_video_state(con, video)
                        source_kind = str(video.get("source_kind") or "")
                        collection_name = str(video.get("collection_name") or "")
                        if source_kind and collection_name:
                            touched_collections.add((source_kind, collection_name))
                        con.commit()
                    result = {
                        "video_id": video_id,
                        "title": title,
                        "ok": bool(ok),
                        "detail": str(detail),
                    }
                except Exception as exc:
                    con.rollback()
                    result = {
                        "video_id": video_id,
                        "title": title,
                        "ok": False,
                        "detail": f"Error: {exc}",
                    }

            with download_jobs_lock:
                job = download_jobs.get(job_id)
                if not job:
                    break
                job["done"] = int(job.get("done") or 0) + 1
                if result["ok"]:
                    job["ok"] = int(job.get("ok") or 0) + 1
                else:
                    job["failed"] = int(job.get("failed") or 0) + 1
                results = list(job.get("results") or [])
                results.append(result)
                if len(results) > DOWNLOAD_RESULT_HISTORY:
                    results = results[-DOWNLOAD_RESULT_HISTORY:]
                job["results"] = results
                job["updated_at"] = int(time.time())

        for source_kind, collection_name in touched_collections:
            recalc_collection_counts(con, source_kind, collection_name)
        con.commit()

        with download_jobs_lock:
            job = download_jobs.get(job_id)
            if job:
                job["status"] = "completed"
                job["finished_at"] = int(time.time())
                job["updated_at"] = int(time.time())
    except Exception as exc:
        with download_jobs_lock:
            job = download_jobs.get(job_id)
            if job:
                job["status"] = "failed"
                job["error"] = str(exc)
                job["finished_at"] = int(time.time())
                job["updated_at"] = int(time.time())
    finally:
        con.close()


def try_download_video(video: Dict[str, Any]) -> Tuple[bool, str]:
    target_url = retry_target_url(video)
    if not target_url:
        return False, "Missing YouTube URL in metadata"

    collection_rel = str(video.get("collection_rel") or "").strip()
    if not collection_rel:
        return False, "Missing collection path"

    collection_dir = safe_collection_path(collection_rel)
    cmd = build_retry_download_cmd(target_url)

    started = time.time()
    proc = subprocess.run(
        cmd,
        cwd=str(collection_dir),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        env=yt_exec_env(),
    )
    elapsed = time.time() - started

    full_out = proc.stdout or ""

    retried_without_extractor_args = False

    if (
        proc.returncode != 0
        and "Only images are available for download" in full_out
        and "--extractor-args" in cmd
    ):
        retried_without_extractor_args = True
        retry_cmd: List[str] = []
        skip_next = False
        for token in cmd:
            if skip_next:
                skip_next = False
                continue
            if token == "--extractor-args":
                skip_next = True
                continue
            retry_cmd.append(token)

        proc_retry = subprocess.run(
            retry_cmd,
            cwd=str(collection_dir),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            env=yt_exec_env(),
        )
        if proc_retry.returncode == 0:
            elapsed = time.time() - started
            return True, f"ok ({elapsed:.1f}s)"
        proc = proc_retry
        full_out = proc.stdout or ""

    if proc.returncode != 0:
        detail = output_tail(proc.stdout or "", lines=4)
        hints: List[str] = []
        resolved_js = resolve_js_runtimes()
        hints.append(f"yt-dlp: {cmd[0]}")
        if retried_without_extractor_args:
            hints.append("retry without extractor-args was attempted")
        caps = inspect_yt_dlp_capabilities(cmd[0])
        hints.append(
            f"caps: ejs={'yes' if caps.get('has_ejs') else 'no'},js={'yes' if caps.get('has_js_runtime') else 'no'}"
        )
        if "No supported JavaScript runtime could be found" in full_out:
            hints.append(
                "install node/deno or set YT_DLP_JS_RUNTIMES to an available runtime"
            )
            hints.append(
                f"resolved JS runtimes: {','.join(resolved_js) if resolved_js else 'none'}"
            )
        if "Sign in to confirm you" in full_out and "not a bot" in full_out:
            hints.append(
                "set YT_DLP_COOKIES_FROM_BROWSER or YT_DLP_COOKIES_FILE for YouTube auth"
            )
        hint_text = ""
        if hints:
            hint_text = " | Hint: " + " ; ".join(hints)
        if detail:
            return False, f"yt-dlp exit {proc.returncode}: {detail}{hint_text}"
        return False, f"yt-dlp exit {proc.returncode}{hint_text}"

    return True, f"ok ({elapsed:.1f}s)"


@app.get("/", name="home")
def home(
    request: Request,
    q: str = "",
    source: str = "",
    media: str = "all",
    sort: str = "uploaded",
    page: int = 1,
    view: str = "grid",
    items: str = "paged",
):
    con = connect_db()
    try:
        source_kind = source if source in {"channels", "playlists"} else ""
        media_scope = media if media in {"all", "available", "missing"} else "all"
        sort_key = sort if sort in SORTS else "uploaded"
        view_mode = normalize_view_mode(view)
        items_mode = normalize_items_mode(items)

        videos, total, page, pages = fetch_video_page(
            con=con,
            q=q,
            source_kind=source_kind,
            collection_name="",
            media=media_scope,
            sort=sort_key,
            page=page,
            items=items_mode,
        )
        missing_total = count_matching_videos(
            con=con,
            q=q,
            source_kind=source_kind,
            collection_name="",
            media="missing",
        )

        latest_collections = rows_to_dicts(
            con.execute(
                """
                SELECT *
                FROM collections
                WHERE item_count > 0
                ORDER BY COALESCE(latest_mtime, 0) DESC
                LIMIT 18
                """
            ).fetchall()
        )
        latest_collections = enrich_collection_previews(latest_collections)

        prev_url, next_url = page_links(request, page, pages)

        ctx = common_context(
            request,
            con,
            title="LocalTube",
            videos=videos,
            total=total,
            page=page,
            pages=pages,
            prev_url=prev_url,
            next_url=next_url,
            q=q,
            source=source_kind,
            media=media_scope,
            sort=sort_key,
            view_mode=view_mode,
            items_mode=items_mode,
            latest_collections=latest_collections,
            missing_total=missing_total,
            active_nav=source_kind if source_kind else "home",
        )
    finally:
        con.close()

    return templates.TemplateResponse(request=request, name="index.html", context=ctx)


@app.get("/collections", name="collections_page")
def collections_page(
    request: Request,
    kind: str = "",
    q: str = "",
    sort: str = "count",
):
    con = connect_db()
    try:
        where: List[str] = []
        params: List[Any] = []

        if kind in {"channels", "playlists"}:
            where.append("source_kind = ?")
            params.append(kind)

        for term in search_terms(q):
            where.append(
                """
                (
                    name LIKE ? COLLATE NOCASE
                    OR title LIKE ? COLLATE NOCASE
                    OR rel_path LIKE ? COLLATE NOCASE
                )
                """
            )
            params.extend([f"%{term}%"] * 3)

        where_sql = "WHERE " + " AND ".join(where) if where else ""

        if sort == "title":
            order_sql = "title COLLATE NOCASE ASC, name COLLATE NOCASE ASC"
        elif sort == "latest":
            order_sql = "COALESCE(latest_mtime, 0) DESC"
        else:
            order_sql = "item_count DESC, title COLLATE NOCASE ASC"

        collections = rows_to_dicts(
            con.execute(
                f"""
                SELECT *
                FROM collections
                {where_sql}
                ORDER BY {order_sql}
                """,
                params,
            ).fetchall()
        )
        collections = enrich_collection_previews(collections)

        ctx = common_context(
            request,
            con,
            title="Collections",
            collections=collections,
            kind=kind,
            q=q,
            sort=sort,
            source="",
            active_nav=kind if kind in {"channels", "playlists"} else "collections",
        )
    finally:
        con.close()

    return templates.TemplateResponse(request=request, name="collections.html", context=ctx)


@app.get("/missing-media", name="missing_media_page")
def missing_media_page(
    request: Request,
    q: str = "",
    source: str = "",
    collection_name: str = "",
    sort: str = "downloaded",
    page: int = 1,
    view: str = "list",
    items: str = "paged",
):
    con = connect_db()
    try:
        source_kind = source if source in {"channels", "playlists"} else ""
        sort_key = sort if sort in SORTS else "downloaded"
        view_mode = normalize_view_mode(view)
        items_mode = normalize_items_mode(items)
        collection_name = collection_name.strip()

        videos, total, page, pages = fetch_video_page(
            con=con,
            q=q,
            source_kind=source_kind,
            collection_name=collection_name,
            media="missing",
            sort=sort_key,
            page=page,
            items=items_mode,
        )
        prev_url, next_url = page_links(request, page, pages)

        all_missing = count_matching_videos(
            con=con,
            q=q,
            source_kind="",
            collection_name=collection_name,
            media="missing",
        )
        playlists_missing = count_matching_videos(
            con=con,
            q=q,
            source_kind="playlists",
            collection_name=collection_name,
            media="missing",
        )
        channels_missing = count_matching_videos(
            con=con,
            q=q,
            source_kind="channels",
            collection_name=collection_name,
            media="missing",
        )

        ctx = common_context(
            request,
            con,
            title="Missing media",
            videos=videos,
            total=total,
            page=page,
            pages=pages,
            prev_url=prev_url,
            next_url=next_url,
            q=q,
            source=source_kind,
            collection_name=collection_name,
            media="missing",
            sort=sort_key,
            view_mode=view_mode,
            items_mode=items_mode,
            all_missing=all_missing,
            playlists_missing=playlists_missing,
            channels_missing=channels_missing,
            active_nav="missing",
            empty_title="No metadata-only videos found",
            empty_message="All indexed videos already have local media files for these filters.",
        )
    finally:
        con.close()

    return templates.TemplateResponse(
        request=request,
        name="missing_media.html",
        context=ctx,
    )


@app.get("/reindex", name="reindex_page")
def reindex_page(request: Request):
    con = connect_db()
    try:
        ctx = common_context(
            request,
            con,
            title="Reindex",
            q="",
            source="",
            active_nav="reindex",
            reindex_job=latest_reindex_job(),
        )
    finally:
        con.close()

    return templates.TemplateResponse(request=request, name="reindex.html", context=ctx)


@app.get("/c/{source_kind}/{collection_name}", name="collection_view")
def collection_view(
    request: Request,
    source_kind: str,
    collection_name: str,
    q: str = "",
    media: str = "all",
    sort: str = "downloaded",
    page: int = 1,
    view: str = "grid",
    items: str = "paged",
):
    if source_kind not in {"channels", "playlists"}:
        raise HTTPException(status_code=404, detail="Unknown collection type")

    con = connect_db()
    try:
        media_scope = media if media in {"all", "available", "missing"} else "all"
        sort_key = sort if sort in SORTS else "downloaded"
        view_mode = normalize_view_mode(view)
        items_mode = normalize_items_mode(items)

        collection = con.execute(
            """
            SELECT *
            FROM collections
            WHERE source_kind = ? AND name = ?
            """,
            (source_kind, collection_name),
        ).fetchone()

        if not collection:
            raise HTTPException(status_code=404, detail="Collection not found")

        collection_dict = dict(collection)
        collection_dict["preview_thumb_rel"] = collection_preview_thumb_rel(
            collection_dict,
            cache={},
        )

        videos, total, page, pages = fetch_video_page(
            con=con,
            q=q,
            source_kind=source_kind,
            collection_name=collection_name,
            media=media_scope,
            sort=sort_key,
            page=page,
            items=items_mode,
        )
        missing_total = count_matching_videos(
            con=con,
            q=q,
            source_kind=source_kind,
            collection_name=collection_name,
            media="missing",
        )

        prev_url, next_url = page_links(request, page, pages)

        ctx = common_context(
            request,
            con,
            title=collection["title"] or collection_name,
            collection=collection_dict,
            videos=videos,
            total=total,
            page=page,
            pages=pages,
            prev_url=prev_url,
            next_url=next_url,
            q=q,
            media=media_scope,
            sort=sort_key,
            view_mode=view_mode,
            items_mode=items_mode,
            missing_total=missing_total,
            source=source_kind,
            active_nav=source_kind,
        )
    finally:
        con.close()

    return templates.TemplateResponse(request=request, name="collection.html", context=ctx)


def sibling_subtitles(video: Dict[str, Any]) -> List[Dict[str, str]]:
    if not video.get("info_rel") or not video.get("basename"):
        return []

    info_file = ROOT / video["info_rel"]
    parent = info_file.parent
    stem = video["basename"]

    try:
        names = os.listdir(parent)
    except OSError:
        return []

    subs: List[Dict[str, str]] = []

    for n in names:
        if not n.startswith(stem + "."):
            continue
        if not INCLUDE_CONFLICTS and is_conflict_name(n):
            continue

        lower = n.lower()
        if not (lower.endswith(".vtt") or lower.endswith(".srt")):
            continue

        p = parent / n
        lang = n[len(stem) + 1:].rsplit(".", 1)[0] or "und"

        try:
            subs.append(
                {
                    "name": n,
                    "lang": lang,
                    "kind": "vtt" if lower.endswith(".vtt") else "srt",
                    "rel": relpath(p),
                }
            )
        except Exception:
            continue

    return subs


@app.get("/watch/{video_id}", name="watch")
def watch(request: Request, video_id: int):
    con = connect_db()
    try:
        video_row = con.execute(
            """
            SELECT *
            FROM videos
            WHERE id = ?
            """,
            (video_id,),
        ).fetchone()

        if not video_row:
            raise HTTPException(status_code=404, detail="Video not found")

        video = dict(video_row)

        related = rows_to_dicts(
            con.execute(
                """
                SELECT *
                FROM videos
                WHERE
                    is_collection_meta = 0
                    AND id != ?
                    AND collection_rel = ?
                ORDER BY
                    CASE WHEN media_rel IS NOT NULL THEN 0 ELSE 1 END,
                    COALESCE(timestamp, 0) DESC,
                    COALESCE(mtime, 0) DESC
                LIMIT 24
                """,
                (video_id, video["collection_rel"]),
            ).fetchall()
        )

        if not related:
            related = rows_to_dicts(
                con.execute(
                    """
                    SELECT *
                    FROM videos
                    WHERE is_collection_meta = 0 AND id != ?
                    ORDER BY
                        CASE WHEN media_rel IS NOT NULL THEN 0 ELSE 1 END,
                        COALESCE(mtime, 0) DESC
                    LIMIT 24
                    """,
                    (video_id,),
                ).fetchall()
            )

        ctx = common_context(
            request,
            con,
            title=video.get("title") or "Watch",
            video=video,
            related=related,
            subtitles=sibling_subtitles(video),
            source=video.get("source_kind") or "",
            q="",
            active_nav=(video.get("source_kind") or "home"),
        )
    finally:
        con.close()

    return templates.TemplateResponse(request=request, name="watch.html", context=ctx)


@app.post("/api/reindex/start")
def reindex_start():
    job, started = start_reindex_job()
    return {
        "job_id": job["id"],
        "status": job["status"],
        "already_running": not started,
        "job": job,
    }


@app.get("/api/reindex/jobs/{job_id}")
def reindex_job_status(job_id: str):
    job = snapshot_reindex_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Reindex job not found")
    return job


@app.post("/api/download/missing/all")
def download_missing_all(
    q: str = "",
    source: str = "",
    collection_name: str = "",
):
    source_kind = source if source in {"channels", "playlists"} else ""

    con = connect_db()
    try:
        video_ids = select_matching_video_ids(
            con=con,
            q=q,
            source_kind=source_kind,
            collection_name=collection_name,
            media="missing",
        )
    finally:
        con.close()

    if not video_ids:
        raise HTTPException(
            status_code=404,
            detail="No metadata-only videos match the current filters",
        )

    job = start_download_job(
        video_ids=video_ids,
        scope="bulk",
        q=q,
        source_kind=source_kind,
        collection_name=collection_name,
    )
    return {
        "job_id": job["id"],
        "status": job["status"],
        "scope": "bulk",
        "total": job["total"],
    }


@app.post("/api/download/missing/{video_id}")
def download_missing_one(video_id: int):
    con = connect_db()
    try:
        row = con.execute(
            """
            SELECT id, source_kind, collection_name
            FROM videos
            WHERE id = ? AND is_collection_meta = 0 AND media_rel IS NULL
            """,
            (video_id,),
        ).fetchone()
    finally:
        con.close()

    if not row:
        raise HTTPException(status_code=404, detail="Metadata-only video not found")

    job = start_download_job(
        video_ids=[video_id],
        scope="single",
        q="",
        source_kind=str(row["source_kind"] or ""),
        collection_name=str(row["collection_name"] or ""),
    )
    return {
        "job_id": job["id"],
        "status": job["status"],
        "scope": "single",
        "total": job["total"],
    }


@app.get("/api/download/jobs/{job_id}")
def download_job_status(job_id: str):
    job = snapshot_download_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Download job not found")
    return job


def safe_file_path(rel_path: str) -> Path:
    p = (ROOT / rel_path).resolve()

    try:
        p.relative_to(ROOT)
    except ValueError:
        raise HTTPException(status_code=404, detail="Invalid path")

    if not p.is_file():
        raise HTTPException(status_code=404, detail="File not found")

    return p


def allowed_to_serve(p: Path) -> bool:
    lower = p.name.lower()
    for ext in IMAGE_EXTS + MEDIA_EXTS + TEXT_EXTS:
        if lower.endswith("." + ext) or f".{ext}." in lower:
            return True
    return False


@app.get("/file/{rel_path:path}", name="media_file")
def media_file(rel_path: str, download: int = 0):
    p = safe_file_path(rel_path)

    if not allowed_to_serve(p):
        raise HTTPException(status_code=403, detail="File type not served")

    if download:
        return FileResponse(str(p), filename=p.name)

    return FileResponse(str(p))


@app.get("/health")
def health():
    return PlainTextResponse("ok")


def main() -> None:
    global ROOT, DB_PATH, PAGE_SIZE, INCLUDE_CONFLICTS

    parser = argparse.ArgumentParser(description="LocalTube UI for yt-dlp scrape folders")
    parser.add_argument("command", nargs="?", choices=["serve", "reindex"], default="serve")
    parser.add_argument("--root", default=None, help="Root folder containing channels/ and playlists/")
    parser.add_argument("--db", default=None, help="SQLite DB path")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8090)
    parser.add_argument("--page-size", type=int, default=PAGE_SIZE)
    parser.add_argument("--include-conflicts", action="store_true")

    args = parser.parse_args()

    if args.root:
        ROOT = Path(args.root).expanduser().resolve()

    if args.db:
        DB_PATH = Path(args.db).expanduser().resolve()

    PAGE_SIZE = args.page_size

    if args.include_conflicts:
        INCLUDE_CONFLICTS = True

    if args.command == "reindex":
        reindex()
        return

    init_db(reset=False)
    print(f"YT_ROOT: {ROOT}")
    print(f"DB:      {DB_PATH}")
    print(f"Open:    http://{args.host}:{args.port}")
    uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
