#!/usr/bin/env python3
from __future__ import annotations

import argparse
import functools
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urlencode

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
import uvicorn

from video_filters import FILTER_RANGES, LANGUAGE_NAMES, VideoFilters, language_label, normalize_language
from video_groups import catalog_cte, grouped_catalog_cte, video_group_key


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
REINDEX_ISSUE_HISTORY = 400
DOWNLOAD_OUTPUT_PREFIX = "LOCALTUBE_MEDIA:"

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
    "language",
    "has_subtitles",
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


def connect_db(db_path: Optional[Path] = None) -> sqlite3.Connection:
    con = sqlite3.connect(str(db_path if db_path is not None else DB_PATH))
    con.row_factory = sqlite3.Row
    return con


def init_db(reset: bool = False, db_path: Optional[Path] = None) -> None:
    path = db_path if db_path is not None else DB_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    con = connect_db(path)
    try:
        if reset:
            con.executescript(
                """
                DROP TABLE IF EXISTS videos;
                DROP TABLE IF EXISTS collections;
                DROP TABLE IF EXISTS video_identities;
                DROP TABLE IF EXISTS index_issues;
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
                categories TEXT,
                language TEXT,
                has_subtitles INTEGER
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

            CREATE INDEX IF NOT EXISTS idx_videos_youtube_id
                ON videos(youtube_id) WHERE is_collection_meta = 0;

            CREATE INDEX IF NOT EXISTS idx_collections_kind_name
                ON collections(source_kind, name);

            CREATE TABLE IF NOT EXISTS video_identities (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                info_rel TEXT NOT NULL,
                collection_rel TEXT NOT NULL,
                youtube_id TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_identity_path
                ON video_identities(info_rel, youtube_id);
            CREATE INDEX IF NOT EXISTS idx_identity_video
                ON video_identities(collection_rel, youtube_id);

            CREATE TABLE IF NOT EXISTS index_issues (
                path TEXT PRIMARY KEY,
                message TEXT NOT NULL,
                action TEXT NOT NULL,
                retained INTEGER NOT NULL DEFAULT 0
            );
            """
        )
        # Older catalogs stay usable; reindexing fills the new metadata fields.
        columns = {row["name"] for row in con.execute("PRAGMA table_info(videos)")}
        for name, column_type in (("language", "TEXT"), ("has_subtitles", "INTEGER")):
            if name not in columns:
                con.execute(f"ALTER TABLE videos ADD COLUMN {name} {column_type}")
        # Seed existing links before the first reindex with stable identities.
        con.execute(
            """
            INSERT OR IGNORE INTO video_identities (id, info_rel, collection_rel, youtube_id)
            SELECT id, info_rel, collection_rel, youtube_id FROM videos
            """
        )
        con.execute(
            """
            UPDATE sqlite_sequence SET seq = MAX(seq, COALESCE(
                (SELECT seq FROM sqlite_sequence WHERE name = 'videos'), 0))
            WHERE name = 'video_identities'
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
    def on_error(error: OSError) -> None:
        raise error

    for parent, _, names in os.walk(collection_dir, onerror=on_error):
        for name in names:
            if name.endswith(".info.json"):
                if INCLUDE_CONFLICTS or not is_conflict_name(name):
                    yield Path(parent) / name
            elif INCLUDE_CONFLICTS and ".info.json.CONFLICT" in name:
                yield Path(parent) / name


def dir_names(
    dir_path: Path,
    cache: Dict[str, List[str]],
    strict: bool = False,
) -> List[str]:
    key = str(dir_path)
    if key not in cache:
        try:
            cache[key] = list(os.listdir(dir_path))
        except OSError:
            if strict:
                raise
            cache[key] = []
    return cache[key]


def find_media_file(
    parent: Path, stem: str, names: List[str], video_id: Optional[str] = None,
) -> Optional[Path]:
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

    if video_id:
        for ext in MEDIA_EXTS:
            for name in sorted(names):
                if (
                    name.lower().endswith("." + ext)
                    and not re.search(r"\.f\d+$", Path(name).stem)
                    and youtube_id_from_stem(Path(name).stem) == video_id
                ):
                    candidate = parent / name
                    if candidate.is_file() and candidate.stat().st_size > 0:
                        return candidate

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


def media_filter_metadata(
    data: Dict[str, Any], info_file: Path, media_file: Optional[Path],
    cache: Dict[str, List[str]],
) -> Dict[str, Any]:
    language = normalize_language(data.get("language"))
    if not language:
        requested = data.get("requested_formats")
        if isinstance(requested, list):
            for track in requested:
                if isinstance(track, dict) and track.get("acodec") and track.get("acodec") != "none":
                    language = normalize_language(track.get("language"))
                    if language:
                        break

    stems_by_directory: Dict[Path, set[str]] = {info_file.parent: {info_stem(info_file)}}
    if media_file:
        stems_by_directory.setdefault(media_file.parent, set()).add(media_file.stem)
    has_subtitles = False
    for parent, stems in stems_by_directory.items():
        for name in dir_names(parent, cache, strict=True):
            if not INCLUDE_CONFLICTS and is_conflict_name(name):
                continue
            if Path(name).suffix.lower() not in {".srt", ".vtt", ".ass", ".ssa"}:
                continue
            if not any(name.startswith(stem + ".") for stem in stems):
                continue
            path = (parent / name).resolve()
            if path.is_relative_to(ROOT) and path.is_file():
                has_subtitles = True
                break
        if has_subtitles:
            break
    return {"language": language, "has_subtitles": int(has_subtitles)}


def build_video_row(
    info_file: Path,
    source_kind: str,
    collection_dir: Path,
    collection_name: str,
    cache: Dict[str, List[str]],
) -> Tuple[Dict[str, Any], Optional[str]]:
    stem = info_stem(info_file)
    id_from_stem = youtube_id_from_stem(stem)
    names = dir_names(info_file.parent, cache, strict=True)

    with info_file.open("r", encoding="utf-8", errors="replace") as f:
        data = json.load(f)

    if not isinstance(data, dict):
        raise ValueError("Metadata must be a JSON object")

    video_id = clean_text(data.get("id") or id_from_stem, 200)
    media_file = find_media_file(info_file.parent, stem, names, video_id)
    if media_file is None and info_file.parent != collection_dir:
        media_file = find_media_file(
            collection_dir, stem, dir_names(collection_dir, cache, strict=True), video_id,
        )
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
        **media_filter_metadata(data, info_file, media_file, cache),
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


def stable_video_id(con: sqlite3.Connection, row: Dict[str, Any]) -> int:
    identity = con.execute(
        """
        SELECT id FROM main.video_identities
        WHERE info_rel = ? AND collection_rel = ?
          AND (youtube_id IS ? OR youtube_id IS NULL OR ? IS NULL)
        ORDER BY id DESC LIMIT 1
        """,
        (row["info_rel"], row["collection_rel"], row["youtube_id"], row["youtube_id"]),
    ).fetchone()
    if identity:
        con.execute(
            "UPDATE main.video_identities SET youtube_id = COALESCE(?, youtube_id) WHERE id = ?",
            (row["youtube_id"], identity["id"]),
        )
        return int(identity["id"])

    if row["youtube_id"]:
        candidates = con.execute(
            """
            SELECT id, info_rel FROM main.video_identities
            WHERE collection_rel = ? AND youtube_id = ?
              AND id NOT IN (SELECT id FROM main.videos)
            """,
            (row["collection_rel"], row["youtube_id"]),
        ).fetchall()
        # A renamed entry may reclaim its link only when the old path is gone
        # and the match is unambiguous. Copies in other collections stay distinct.
        candidates = [r for r in candidates if not (ROOT / r["info_rel"]).exists()]
        if len(candidates) == 1:
            video_id = int(candidates[0]["id"])
            con.execute(
                "UPDATE main.video_identities SET info_rel = ? WHERE id = ?",
                (row["info_rel"], video_id),
            )
            return video_id

    cursor = con.execute(
        "INSERT INTO main.video_identities (info_rel, collection_rel, youtube_id) VALUES (?, ?, ?)",
        (row["info_rel"], row["collection_rel"], row["youtube_id"]),
    )
    return int(cursor.lastrowid)


def scan_collection(
    con: sqlite3.Connection,
    source_kind: str,
    collection_dir: Path,
    cache: Dict[str, List[str]],
    on_issue: Optional[Callable[[Path, Exception], Optional[Dict[str, Any]]]] = None,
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
        names = dir_names(collection_dir, cache, strict=True)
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
        except OSError as exc:
            if on_issue:
                on_issue(info_file, exc)
            raise
        except Exception as exc:
            if on_issue:
                row = on_issue(info_file, exc)
                if row is None:
                    continue
                title_guess = None
            else:
                print(f"[WARN] failed reading {info_file}: {exc}", file=sys.stderr)
                continue

        try:
            insert_video(con, row)
        except sqlite3.IntegrityError as exc:
            if on_issue:
                on_issue(info_file, exc)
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


def reindex_directory_identity(path: Path) -> Tuple[int, int]:
    info = path.stat()
    if not stat.S_ISDIR(info.st_mode):
        raise RuntimeError(f"Media path is not a directory: {path}")
    return info.st_dev, info.st_ino


def validate_reindex_sources(
    con: sqlite3.Connection,
    available_sources: set[str],
    directory_identities: Dict[Path, Tuple[int, int]],
) -> None:
    for path, identity in directory_identities.items():
        try:
            current_identity = reindex_directory_identity(path)
        except (OSError, RuntimeError) as exc:
            raise RuntimeError(
                f"Media directory is unavailable: {path}. Existing catalog unchanged."
            ) from exc
        if current_identity != identity:
            raise RuntimeError(
                f"Media directory changed during reindex: {path}. Existing catalog unchanged."
            )

    indexed_sources = {
        str(row["source_kind"])
        for row in con.execute("SELECT DISTINCT source_kind FROM collections")
    }
    missing_sources = indexed_sources - available_sources
    if missing_sources:
        names = ", ".join(sorted(missing_sources))
        raise RuntimeError(
            f"Previously indexed media folders are missing: {names}. "
            "Check that the media disk is mounted. Existing catalog unchanged."
        )


def publish_reindex(
    staged_path: Path,
    available_sources: set[str],
    directory_identities: Dict[Path, Tuple[int, int]],
) -> None:
    con = connect_db()
    try:
        con.execute("ATTACH DATABASE ? AS next_catalog", (str(staged_path),))
        with con:
            con.execute("BEGIN IMMEDIATE")
            validate_reindex_sources(con, available_sources, directory_identities)
            has_current_items = con.execute("SELECT 1 FROM main.videos LIMIT 1").fetchone()
            has_next_items = con.execute("SELECT 1 FROM next_catalog.videos LIMIT 1").fetchone()
            if has_current_items and not has_next_items:
                raise RuntimeError(
                    "The scan found no readable metadata files. Check the media folders and disk. "
                    "Existing catalog unchanged."
                )

            # Keep readers on the previous catalog until both tables are ready.
            con.execute("DELETE FROM main.videos")
            con.execute("DELETE FROM main.collections")
            video_columns = ",".join(["id"] + VIDEO_COLS)
            placeholders = ",".join(["?"] * (len(VIDEO_COLS) + 1))
            for staged_row in con.execute("SELECT * FROM next_catalog.videos ORDER BY id"):
                row = dict(staged_row)
                video_id = stable_video_id(con, row)
                con.execute(
                    f"INSERT INTO main.videos ({video_columns}) VALUES ({placeholders})",
                    [video_id] + [row[col] for col in VIDEO_COLS],
                )
            collection_columns = (
                "id,source_kind,name,rel_path,title,thumb_rel,item_count,"
                "media_count,latest_mtime,updated_at"
            )
            con.execute(
                f"INSERT INTO main.collections ({collection_columns}) "
                f"SELECT {collection_columns} FROM next_catalog.collections"
            )
            con.execute("DELETE FROM main.index_issues")
            con.execute("INSERT INTO main.index_issues SELECT * FROM next_catalog.index_issues")
    finally:
        con.close()


def reindex(
    on_progress: Optional[Callable[[Dict[str, Any]], None]] = None,
    emit_output: bool = True,
) -> Dict[str, Any]:
    directory_identities = {ROOT: reindex_directory_identity(ROOT)}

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
    available_sources: set[str] = set()
    collections_total = 0
    for source_kind in ("playlists", "channels"):
        source_dir = ROOT / source_kind
        try:
            identity = reindex_directory_identity(source_dir)
        except FileNotFoundError:
            dirs = []
        else:
            available_sources.add(source_kind)
            directory_identities[source_dir] = identity
            with os.scandir(source_dir) as entries:
                dirs = sorted(Path(entry.path) for entry in entries if entry.is_dir())
            for path in dirs:
                directory_identities[path] = reindex_directory_identity(path)
        collections_by_source[source_kind] = dirs
        collections_total += len(dirs)

    if not available_sources:
        raise RuntimeError(
            f"No channels/ or playlists/ folder found in {ROOT}. "
            "Check that the media disk is mounted. Existing catalog unchanged."
        )

    init_db(reset=False)
    con = connect_db()
    try:
        validate_reindex_sources(con, available_sources, directory_identities)
    finally:
        con.close()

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

    cache: Dict[str, List[str]] = {}

    started = time.time()
    total_items = 0
    total_media = 0
    total_info = 0
    done_collections = 0
    issue_count = 0
    issues: List[Dict[str, Any]] = []

    with tempfile.TemporaryDirectory(prefix=".localtube-reindex-", dir=DB_PATH.parent) as work_dir:
        staged_path = Path(work_dir) / "catalog.sqlite3"
        init_db(db_path=staged_path)
        con = connect_db(staged_path)
        previous = connect_db()

        def report_issue(info_file: Path, exc: Exception) -> Optional[Dict[str, Any]]:
            nonlocal issue_count
            path = info_file.relative_to(ROOT).as_posix()
            old_row = previous.execute(
                "SELECT * FROM videos WHERE info_rel = ?", (path,)
            ).fetchone()
            retained = old_row is not None and not isinstance(exc, (OSError, sqlite3.IntegrityError))
            action = (
                "Check the media disk and file permissions, then run reindexing again."
                if isinstance(exc, OSError)
                else "Fix this metadata file, then run reindexing again."
            )
            issue = {"path": path, "message": str(exc), "action": action, "retained": retained}
            issue_count += 1
            issues.append(issue)
            if len(issues) > REINDEX_ISSUE_HISTORY:
                del issues[0]
            con.execute(
                "INSERT OR REPLACE INTO index_issues (path, message, action, retained) VALUES (?, ?, ?, ?)",
                (path, str(exc), action, int(retained)),
            )
            log(f"[WARN] {path}: {exc}", stderr=True)
            publish(issue_count=issue_count, issues=list(issues))
            return dict(old_row) if retained else None

        try:
            for source_kind in ("playlists", "channels"):
                if source_kind not in available_sources:
                    continue

                for collection_dir in collections_by_source[source_kind]:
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
                        on_issue=report_issue,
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
        finally:
            con.close()
            previous.close()

        publish(
            status="running",
            phase="publishing",
            current_source="",
            current_collection="",
            collections_done=done_collections,
            collections_total=collections_total,
            total_items=total_items,
            total_media=total_media,
            total_info=total_info,
        )
        publish_reindex(staged_path, available_sources, directory_identities)

    elapsed = time.time() - started
    result = {
        "total_items": total_items,
        "total_media": total_media,
        "total_info": total_info,
        "collections_total": collections_total,
        "collections_done": done_collections,
        "elapsed": elapsed,
        "issue_count": issue_count,
        "issues": issues,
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
        f"""
        WITH unique_videos AS (
            SELECT {video_group_key('entry')} AS group_key,
                MAX(media_rel IS NOT NULL) AS available
            FROM videos AS entry WHERE is_collection_meta = 0
            GROUP BY group_key
        )
        SELECT
            COUNT(*) AS videos,
            COALESCE(SUM(available), 0) AS media
        FROM unique_videos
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


def enrich_collection_counts(
    con: sqlite3.Connection, collections: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    if not collections:
        return []
    placeholders = ",".join("?" for _ in collections)
    counts = {
        row["collection_rel"]: dict(row) for row in con.execute(
            catalog_cte(VIDEO_COLS) + f""",
            collection_videos AS (
                SELECT collection_rel, video_group_key,
                    MAX(media_rel IS NOT NULL) AS available
                FROM resolved_videos
                WHERE is_collection_meta = 0 AND collection_rel IN ({placeholders})
                GROUP BY collection_rel, video_group_key
            )
            SELECT collection_rel, COUNT(*) AS item_count,
                SUM(available) AS media_count
            FROM collection_videos GROUP BY collection_rel
            """,
            [collection["rel_path"] for collection in collections],
        )
    }
    result = []
    for collection in collections:
        count = counts.get(collection["rel_path"], {})
        result.append(dict(collection, item_count=count.get("item_count", 0),
                           media_count=count.get("media_count", 0)))
    return result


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
    filters: Optional[VideoFilters] = None,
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

    if filters is not None:
        clauses, filter_params = filters.sql()
        where.extend(clauses)
        params.extend(filter_params)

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
    filters: Optional[VideoFilters] = None,
) -> Tuple[List[Dict[str, Any]], int, int, int]:
    where_sql, params = video_where(q, source_kind, collection_name, media, filters)
    order_sql = SORTS.get(sort, SORTS["downloaded"])
    items_mode = normalize_items_mode(items)
    page_size = PAGE_SIZE if items_mode == "paged" else 0
    grouped_sql = grouped_catalog_cte(VIDEO_COLS, where_sql)

    total = int(
        con.execute(
            catalog_cte(VIDEO_COLS) + f"SELECT COUNT(DISTINCT video_group_key) FROM resolved_videos WHERE {where_sql}",
            params,
        ).fetchone()[0]
    )

    page, pages, offset = page_bounds(total, page, page_size)

    query = grouped_sql + f"""
        SELECT *
        FROM grouped_videos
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
    filters: Optional[VideoFilters] = None,
) -> int:
    where_sql, params = video_where(q, source_kind, collection_name, media, filters)
    return int(
        con.execute(
            catalog_cte(VIDEO_COLS) + f"SELECT COUNT(DISTINCT video_group_key) FROM resolved_videos WHERE {where_sql}",
            params,
        ).fetchone()[0]
    )


def select_matching_video_ids(
    con: sqlite3.Connection,
    q: str = "",
    source_kind: str = "",
    collection_name: str = "",
    media: str = "all",
    filters: Optional[VideoFilters] = None,
) -> List[int]:
    where_sql, params = video_where(q, source_kind, collection_name, media, filters)
    rows = con.execute(
        grouped_catalog_cte(VIDEO_COLS, where_sql) + """
        SELECT id
        FROM grouped_videos
        ORDER BY COALESCE(timestamp, 0) DESC, id DESC
        """,
        params,
    ).fetchall()
    return [int(r["id"]) for r in rows]


def request_video_filters(request: Request) -> VideoFilters:
    try:
        return VideoFilters.from_query(request.query_params)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def common_context(request: Request, con: sqlite3.Connection, **extra: Any) -> Dict[str, Any]:
    ctx = {
        "request": request,
        "root": str(ROOT),
        "stats": get_stats(con),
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


def build_retry_download_cmd(url: str, output_template: Optional[str] = None) -> List[str]:
    yt_bin = resolve_yt_dlp_bin()
    if not yt_bin:
        raise RuntimeError(
            "yt-dlp binary not found. Set YT_DLP_BIN or install yt-dlp in PATH."
        )

    cmd = [
        yt_bin,
        "-i",
        "--no-playlist",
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
        "--no-simulate",
        "--print",
        'after_move:' + DOWNLOAD_OUTPUT_PREFIX + '{"id":%(id)j,"filepath":%(filepath)j}',
        "--output",
        output_template or "%(title)s__%(id)s.%(ext)s",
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


def verified_media_path(path: Path, collection_dir: Path) -> Optional[Path]:
    try:
        resolved = path.resolve()
        resolved.relative_to(ROOT)
        resolved.relative_to(collection_dir)
        if (
            resolved.suffix.lower().lstrip(".") in MEDIA_EXTS
            and not re.search(r"\.f\d+$", resolved.stem)
            and resolved.is_file()
            and resolved.stat().st_size > 0
        ):
            return resolved
    except (OSError, ValueError):
        pass
    return None


def downloaded_media_path(
    output: str, video: Dict[str, Any], collection_dir: Path,
) -> Optional[Path]:
    reported = False
    for line in reversed(output.splitlines()):
        if not line.startswith(DOWNLOAD_OUTPUT_PREFIX):
            continue
        reported = True
        try:
            result = json.loads(line[len(DOWNLOAD_OUTPUT_PREFIX):])
            if not isinstance(result, dict) or not isinstance(result.get("filepath"), str):
                continue
            if video.get("youtube_id") and str(result.get("id")) != video["youtube_id"]:
                continue
            path = Path(result["filepath"])
            candidate = verified_media_path(collection_dir / path, collection_dir)
            if candidate:
                return candidate
        except (ValueError, TypeError):
            continue
    if reported:
        return None

    info_file = ROOT / video["info_rel"]
    for parent in dict.fromkeys([info_file.parent, collection_dir]):
        candidate = find_media_file(
            parent, info_stem(info_file), dir_names(parent, {}), video.get("youtube_id"),
        )
        if candidate and (verified := verified_media_path(candidate, collection_dir)):
            return verified
    return None


def refresh_video_state(
    con: sqlite3.Connection, video: Dict[str, Any], media_file: Optional[Path] = None,
) -> None:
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
    collection_dir = safe_collection_path(video["collection_rel"])
    if media_file is None:
        media_file = downloaded_media_path("", video, collection_dir)
    if media_file is None or verified_media_path(media_file, collection_dir) is None:
        raise RuntimeError("No complete local media file was found. Retry the download.")
    thumb_file = find_thumbnail(info_file.parent, stem, names)
    if thumb_file is None:
        thumb_file = find_thumbnail(media_file.parent, media_file.stem, dir_names(media_file.parent, {}))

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

    with info_file.open("r", encoding="utf-8") as stream:
        metadata = json.load(stream)
    filter_metadata = media_filter_metadata(metadata, info_file, media_file, {})

    con.execute(
        """
        UPDATE videos
        SET
            media_rel = ?,
            thumb_rel = ?,
            ext = ?,
            filesize = ?,
            mtime = ?,
            filename = ?,
            language = ?,
            has_subtitles = ?
        WHERE id = ?
        """,
        (
            relpath(media_file) if media_file else None,
            relpath(thumb_file) if thumb_file else None,
            ext,
            filesize,
            mtime,
            media_file.name if media_file else video.get("filename"),
            filter_metadata["language"],
            filter_metadata["has_subtitles"],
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
    out["issues"] = [dict(item) for item in (job.get("issues") or [])]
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
            "issues": [],
            "issue_count": 0,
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
        out["failures"] = list(job.get("failures") or [])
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
        "failures": [],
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
                catalog_cte(VIDEO_COLS) + """
                SELECT *
                FROM resolved_videos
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
            elif row["media_rel"] and verified_media_path(ROOT / row["media_rel"], ROOT):
                result = {
                    "video_id": video_id,
                    "title": row["title"] or row["basename"],
                    "ok": True,
                    "detail": "Local media is already available. No download needed.",
                }
            else:
                video = dict(row)
                title = str(video.get("title") or video.get("basename") or video_id)
                try:
                    media_file, detail = try_download_video(video)
                    ok = media_file is not None
                    if ok:
                        refresh_video_state(con, video, media_file)
                        indexed = con.execute(
                            "SELECT media_rel FROM videos WHERE id = ?", (video_id,)
                        ).fetchone()
                        if not indexed or indexed["media_rel"] != relpath(media_file):
                            raise RuntimeError("The downloaded file could not be linked to the catalog. Retry the download.")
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
                    failures = list(job.get("failures") or [])
                    failures.append(result)
                    job["failures"] = failures[-max(1, DOWNLOAD_RESULT_HISTORY):]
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


def try_download_video(video: Dict[str, Any]) -> Tuple[Optional[Path], str]:
    target_url = retry_target_url(video)
    if not target_url:
        return None, "Missing YouTube URL in metadata. Check the info.json file and retry."

    collection_rel = str(video.get("collection_rel") or "").strip()
    if not collection_rel:
        return None, "Missing collection path. Run reindexing and retry."

    collection_dir = safe_collection_path(collection_rel)
    info_file = (ROOT / video["info_rel"]).resolve()
    try:
        output_stem = (info_file.parent / info_stem(info_file)).relative_to(collection_dir)
    except ValueError as exc:
        raise RuntimeError("Metadata path is outside its collection") from exc
    output_template = output_stem.as_posix().replace("%", "%%") + ".%(ext)s"
    cmd = build_retry_download_cmd(target_url, output_template=output_template)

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
        proc = proc_retry
        full_out = proc.stdout or ""
        elapsed = time.time() - started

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
            return None, f"yt-dlp exit {proc.returncode}: {detail}{hint_text}"
        return None, f"yt-dlp exit {proc.returncode}{hint_text}"

    media_file = downloaded_media_path(full_out, video, collection_dir)
    if media_file is None:
        return None, (
            "yt-dlp finished, but no complete matching media file was found. "
            "Check the download output, disk space and permissions, then retry."
        )
    return media_file, f"Verified local media ({elapsed:.1f}s)"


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
    filters = request_video_filters(request)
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
            filters=filters,
        )
        missing_total = count_matching_videos(
            con=con,
            q=q,
            source_kind=source_kind,
            collection_name="",
            media="missing",
            filters=filters,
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
        latest_collections = enrich_collection_previews(enrich_collection_counts(con, latest_collections))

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
            filters=filters,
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
        collections = enrich_collection_previews(enrich_collection_counts(con, collections))
        if sort not in {"title", "latest"}:
            collections.sort(key=lambda row: (
                -row["item_count"], str(row["title"] or row["name"]).casefold(),
            ))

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
    filters = request_video_filters(request)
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
            filters=filters,
        )
        prev_url, next_url = page_links(request, page, pages)

        all_missing = count_matching_videos(
            con=con,
            q=q,
            source_kind="",
            collection_name=collection_name,
            media="missing",
            filters=filters,
        )
        playlists_missing = count_matching_videos(
            con=con,
            q=q,
            source_kind="playlists",
            collection_name=collection_name,
            media="missing",
            filters=filters,
        )
        channels_missing = count_matching_videos(
            con=con,
            q=q,
            source_kind="channels",
            collection_name=collection_name,
            media="missing",
            filters=filters,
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
            filters=filters,
            active_nav="missing",
            empty_title="No metadata-only videos found",
            empty_message="No metadata-only videos match these filters. Try changing or clearing the filters.",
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
            index_issue_count=con.execute("SELECT COUNT(*) FROM index_issues").fetchone()[0],
            index_issues=rows_to_dicts(con.execute(
                "SELECT * FROM index_issues ORDER BY path LIMIT ?", (REINDEX_ISSUE_HISTORY,)
            ).fetchall()),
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

    filters = request_video_filters(request)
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

        collection_dict = enrich_collection_counts(con, [dict(collection)])[0]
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
            filters=filters,
        )
        missing_total = count_matching_videos(
            con=con,
            q=q,
            source_kind=source_kind,
            collection_name=collection_name,
            media="missing",
            filters=filters,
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
            filters=filters,
            source=source_kind,
            active_nav=source_kind,
        )
    finally:
        con.close()

    return templates.TemplateResponse(request=request, name="collection.html", context=ctx)


def sibling_subtitles(video: Dict[str, Any]) -> List[Dict[str, str]]:
    if not video.get("info_rel") or not video.get("basename"):
        return []

    info_file = ROOT / (video.get("media_info_rel") or video["info_rel"])
    parent = info_file.parent
    stem = video.get("media_basename") or video["basename"]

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
            catalog_cte(VIDEO_COLS) + """
            SELECT *
            FROM resolved_videos
            WHERE id = ?
            """,
            (video_id,),
        ).fetchone()

        if not video_row:
            raise HTTPException(status_code=404, detail="Video not found")

        video = dict(video_row)

        related = rows_to_dicts(
            con.execute(
                grouped_catalog_cte(VIDEO_COLS, """
                    is_collection_meta = 0 AND video_group_key != ? AND collection_rel = ?
                """) + """
                SELECT *
                FROM grouped_videos
                ORDER BY
                    CASE WHEN media_rel IS NOT NULL THEN 0 ELSE 1 END,
                    COALESCE(timestamp, 0) DESC,
                    COALESCE(mtime, 0) DESC
                LIMIT 24
                """,
                (video["video_group_key"], video["collection_rel"]),
            ).fetchall()
        )

        if not related:
            related = rows_to_dicts(
                con.execute(
                    grouped_catalog_cte(VIDEO_COLS, "is_collection_meta = 0 AND video_group_key != ?") + """
                    SELECT *
                    FROM grouped_videos
                    ORDER BY
                        CASE WHEN media_rel IS NOT NULL THEN 0 ELSE 1 END,
                        COALESCE(mtime, 0) DESC
                    LIMIT 24
                    """,
                    (video["video_group_key"],),
                ).fetchall()
            )

        video_collections = rows_to_dicts(con.execute(
            catalog_cte(VIDEO_COLS) + """
            SELECT DISTINCT entry.source_kind, entry.collection_name,
                COALESCE(collection.title, entry.collection_name) AS title
            FROM resolved_videos AS entry
            LEFT JOIN collections AS collection ON collection.rel_path = entry.collection_rel
            WHERE entry.video_group_key = ? AND entry.is_collection_meta = 0
            ORDER BY entry.source_kind, title COLLATE NOCASE
            """, (video["video_group_key"],),
        ).fetchall())

        ctx = common_context(
            request,
            con,
            title=video.get("title") or "Watch",
            video=video,
            related=related,
            subtitles=sibling_subtitles(video),
            video_collections=video_collections,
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
    request: Request = None,
    q: str = "",
    source: str = "",
    collection_name: str = "",
):
    filters = request_video_filters(request) if request is not None else VideoFilters()
    source_kind = source if source in {"channels", "playlists"} else ""

    con = connect_db()
    try:
        video_ids = select_matching_video_ids(
            con=con,
            q=q,
            source_kind=source_kind,
            collection_name=collection_name,
            media="missing",
            filters=filters,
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
            catalog_cte(VIDEO_COLS) + """
            SELECT id, source_kind, collection_name
            FROM resolved_videos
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
