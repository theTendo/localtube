"""Read downloaded metadata and derive catalog fields."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from index_cache import DirectoryListing, IndexScanCache
from video_filters import normalize_language

from . import common, config, media as media_files


def guess_collection_title(
    data: Dict[str, Any],
    row: Dict[str, Any],
    source_kind: str,
    is_meta: bool,
) -> Optional[str]:
    if is_meta:
        for k in ("title", "playlist_title", "playlist", "channel", "uploader"):
            if data.get(k):
                return common.clean_text(data.get(k), 500)

    if source_kind == "playlists":
        for k in ("playlist_title", "playlist"):
            if data.get(k):
                return common.clean_text(data.get(k), 500)

    if source_kind == "channels":
        for k in ("channel", "uploader", "channel_id", "uploader_id"):
            if data.get(k):
                return common.clean_text(data.get(k), 500)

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

    stems_by_directory: Dict[Path, set[str]] = {info_file.parent: {media_files.info_stem(info_file)}}
    if media_file:
        stems_by_directory.setdefault(media_file.parent, set()).add(media_file.stem)
    has_subtitles = False
    for parent, stems in stems_by_directory.items():
        names = media_files.dir_names(parent, cache, strict=True)
        candidates = (
            (name for stem in stems for name in names.matching_prefix(stem + "."))
            if isinstance(names, DirectoryListing) else iter(names)
        )
        for name in candidates:
            if not config.INCLUDE_CONFLICTS and media_files.is_conflict_name(name):
                continue
            if Path(name).suffix.lower() not in {".srt", ".vtt", ".ass", ".ssa"}:
                continue
            if not any(name.startswith(stem + ".") for stem in stems):
                continue
            path = (parent / name).resolve()
            if path.is_relative_to(config.ROOT) and path.is_file():
                has_subtitles = True
                break
        if has_subtitles:
            break
    return {"language": language, "has_subtitles": int(has_subtitles)}


def metadata_is_paywalled(data: Dict[str, Any]) -> bool:
    availability = str(data.get("availability") or "").strip().lower()
    return (
        availability in {"premium_only", "subscriber_only"}
        or data.get("is_paid") is True
        # Older Originals metadata can say public while retaining this payment notice.
        or bool(config.PAID_YOUTUBE_NOTICE.search(str(data.get("description") or "")))
    )


def backfill_paywall_metadata(con: sqlite3.Connection) -> None:
    """Upgrade existing missing entries without rescanning the media library."""
    updates = []
    for row in con.execute(
        "SELECT id, info_rel, media_rel, description, is_collection_meta "
        "FROM videos WHERE is_paywalled IS NULL"
    ):
        data = {"description": row["description"]}
        if row["media_rel"] is None and not row["is_collection_meta"]:
            try:
                info_file = (config.ROOT / row["info_rel"]).resolve()
                if info_file.is_relative_to(config.ROOT):
                    with info_file.open("r", encoding="utf-8", errors="replace") as stream:
                        metadata = json.load(stream)
                    if isinstance(metadata, dict):
                        data.update(metadata)
            except (OSError, ValueError):
                pass
        updates.append((int(metadata_is_paywalled(data)), row["id"]))
    with con:
        con.executemany(
            "UPDATE videos SET is_paywalled = ? WHERE id = ? AND is_paywalled IS NULL", updates,
        )


def build_video_row(
    info_file: Path,
    source_kind: str,
    collection_dir: Path,
    collection_name: str,
    cache: Dict[str, List[str]],
) -> Tuple[Dict[str, Any], Optional[str]]:
    stem = media_files.info_stem(info_file)
    id_from_stem = media_files.youtube_id_from_stem(stem)
    names = media_files.dir_names(info_file.parent, cache, strict=True)

    with info_file.open("r", encoding="utf-8", errors="replace") as f:
        data = json.load(f)

    if not isinstance(data, dict):
        raise ValueError("Metadata must be a JSON object")

    video_id = common.clean_text(data.get("id") or id_from_stem, 200)
    media_file = media_files.find_media_file(info_file.parent, stem, names, video_id)
    if media_file is None and info_file.parent != collection_dir:
        media_file = media_files.find_media_file(
            collection_dir, stem, media_files.dir_names(collection_dir, cache, strict=True), video_id,
        )
    thumb_file = media_files.find_thumbnail(info_file.parent, stem, names)

    info_stat = info_file.stat()
    if media_file and isinstance(cache, IndexScanCache):
        cache.file_stamp(media_file)
    media_stat = media_file.stat() if media_file else None

    duration = common.as_int(data.get("duration"))
    timestamp = common.as_int(
        data.get("timestamp")
        or data.get("release_timestamp")
        or data.get("modified_timestamp")
    )

    webpage_url = common.clean_text(
        data.get("webpage_url")
        or data.get("original_url")
        or data.get("url"),
        2000,
    )

    youtube_id = common.clean_text(data.get("id") or id_from_stem, 200)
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
        filesize = common.as_int(data.get("filesize") or data.get("filesize_approx"))

    mtime = int(info_stat.st_mtime)
    if media_stat:
        mtime = int(max(mtime, media_stat.st_mtime))

    title = common.clean_text(data.get("title") or data.get("fulltitle") or stem, 1000)
    uploader = common.clean_text(data.get("uploader"), 500)
    channel = common.clean_text(data.get("channel") or data.get("uploader"), 500)

    row: Dict[str, Any] = {
        "source_kind": source_kind,
        "collection_name": collection_name,
        "collection_rel": media_files.relpath(collection_dir),
        "info_rel": media_files.relpath(info_file),
        "media_rel": media_files.relpath(media_file) if media_file else None,
        "thumb_rel": media_files.relpath(thumb_file) if thumb_file else None,
        "title": title,
        "uploader": uploader,
        "channel": channel,
        "channel_id": common.clean_text(data.get("channel_id") or data.get("uploader_id"), 300),
        "youtube_id": youtube_id,
        "duration": duration,
        "upload_date": common.clean_text(data.get("upload_date"), 32),
        "timestamp": timestamp,
        "view_count": common.as_int(data.get("view_count")),
        "description": common.clean_text(data.get("description"), 50000),
        "webpage_url": webpage_url,
        "filename": media_file.name if media_file else info_file.name,
        "basename": stem,
        "ext": common.clean_text(
            media_file.suffix.lstrip(".") if media_file else data.get("ext"),
            32,
        ),
        "width": common.as_int(data.get("width")),
        "height": common.as_int(data.get("height")),
        "filesize": filesize,
        "mtime": mtime,
        "is_collection_meta": is_collection_meta,
        "is_conflict": 1 if (
            media_files.is_conflict_name(info_file.name)
            or (media_file is not None and media_files.is_conflict_name(media_file.name))
        ) else 0,
        "tags": common.compact_json(data.get("tags")),
        "categories": common.compact_json(data.get("categories")),
        "is_paywalled": int(metadata_is_paywalled(data)),
        **media_filter_metadata(data, info_file, media_file, cache),
    }

    collection_title = guess_collection_title(
        data=data,
        row=row,
        source_kind=source_kind,
        is_meta=bool(is_collection_meta),
    )

    return row, collection_title
