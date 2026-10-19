"""Local media discovery, directory lookups and subtitle paths."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from index_cache import DirectoryListing, IndexScanCache

from . import config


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


def relpath(path: Path) -> str:
    return path.resolve().relative_to(config.ROOT).as_posix()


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
                if config.INCLUDE_CONFLICTS or not is_conflict_name(name):
                    yield Path(parent) / name
            elif config.INCLUDE_CONFLICTS and ".info.json.CONFLICT" in name:
                yield Path(parent) / name


def dir_names(
    dir_path: Path,
    cache: Dict[str, List[str]],
    strict: bool = False,
) -> List[str]:
    key = str(dir_path)
    if key not in cache:
        try:
            cache[key] = (
                cache.list_directory(dir_path) if isinstance(cache, IndexScanCache)
                else DirectoryListing(os.listdir(dir_path))
            )
        except OSError:
            if strict:
                raise
            cache[key] = DirectoryListing([])
    return cache[key]


def find_media_file(
    parent: Path, stem: str, names: List[str], video_id: Optional[str] = None,
) -> Optional[Path]:
    lower_to_name = names.lower_names if isinstance(names, DirectoryListing) else {n.lower(): n for n in names}

    for ext in config.MEDIA_EXTS:
        exact = f"{stem}.{ext}"
        hit = lower_to_name.get(exact.lower())
        if hit:
            return parent / hit

    if config.INCLUDE_CONFLICTS:
        for ext in config.MEDIA_EXTS:
            prefix = f"{stem}.{ext}.conflict".lower()
            for n in names:
                if n.lower().startswith(prefix):
                    return parent / n

    if video_id:
        candidates = names.by_video_id.get(video_id, []) if isinstance(names, DirectoryListing) else sorted(names)
        for ext in config.MEDIA_EXTS:
            for name in candidates:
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
    for ext in config.IMAGE_EXTS:
        if lower.endswith("." + ext) or f".{ext}.conflict" in lower:
            return True
    return False


def find_thumbnail(parent: Path, stem: str, names: List[str]) -> Optional[Path]:
    candidates: List[Tuple[Tuple[int, int, int], Path]] = []
    prefix = stem + "."

    candidates_by_prefix = names.matching_prefix(prefix) if isinstance(names, DirectoryListing) else names
    for n in candidates_by_prefix:
        if not n.startswith(prefix):
            continue
        if not config.INCLUDE_CONFLICTS and is_conflict_name(n):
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

        under_limit = 1 if size <= config.MAX_THUMB_BYTES else 0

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
        if not config.INCLUDE_CONFLICTS and is_conflict_name(n):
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

        under_limit = 1 if size <= config.MAX_THUMB_BYTES else 0
        size_score = size if under_limit else -size
        score = (match_score, under_limit, size_score)
        candidates.append((score, p))

    if not candidates:
        return None

    candidates.sort(key=lambda x: x[0], reverse=True)
    return candidates[0][1]


def safe_collection_path(rel_path: str) -> Path:
    p = (config.ROOT / rel_path).resolve()
    try:
        p.relative_to(config.ROOT)
    except ValueError as exc:
        raise RuntimeError("Invalid collection path") from exc
    if not p.is_dir():
        raise RuntimeError(f"Collection folder not found: {rel_path}")
    return p


def sibling_subtitles(video: Dict[str, Any]) -> List[Dict[str, str]]:
    if not video.get("info_rel") or not video.get("basename"):
        return []

    info_file = config.ROOT / (video.get("media_info_rel") or video["info_rel"])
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
        if not config.INCLUDE_CONFLICTS and is_conflict_name(n):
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
