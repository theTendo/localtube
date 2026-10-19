"""Per-directory file lookups and persistent metadata dependency fingerprints."""

from __future__ import annotations

import bisect
import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any, Optional


VIDEO_ID = re.compile(r"__([A-Za-z0-9_-]{11})(?:$|[._-])")
CACHE_VERSION = 1


class DirectoryListing(list):
    """Build filename indexes once instead of searching a directory for each video."""

    def __init__(self, names):
        super().__init__(names)
        self.lower_names = {name.lower(): name for name in self}
        self.sorted_names = sorted(self)
        self.by_video_id: dict[str, list[str]] = {}
        for name in self.sorted_names:
            match = VIDEO_ID.search(name)
            if match:
                self.by_video_id.setdefault(match.group(1), []).append(name)

    def matching_prefix(self, prefix: str) -> list[str]:
        start = bisect.bisect_left(self.sorted_names, prefix)
        result = []
        for index in range(start, len(self.sorted_names)):
            name = self.sorted_names[index]
            if not name.startswith(prefix):
                break
            result.append(name)
        return result


class IndexScanCache(dict):
    """Share directory listings and file stats for a single catalog refresh."""

    def __init__(self, previous, root: Path, force: bool, include_conflicts: bool,
                 max_thumb_bytes: int, media_extensions: tuple[str, ...],
                 image_extensions: tuple[str, ...]):
        super().__init__()
        self.previous = previous
        self.root = root
        self.force = force
        self.options = (CACHE_VERSION, str(root), include_conflicts, max_thumb_bytes)
        self.media_extensions = media_extensions
        self.image_extensions = image_extensions
        self.include_conflicts = include_conflicts
        self.stats: dict[Path, tuple[Any, ...]] = {}
        self.directory_stamps: dict[Path, tuple[int, ...]] = {}
        self.files_read = 0
        self.files_reused = 0

    @staticmethod
    def directory_stamp(path: Path) -> tuple[int, ...]:
        info = path.stat()
        return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns

    def list_directory(self, path: Path) -> DirectoryListing:
        before = self.directory_stamp(path)
        names = DirectoryListing(os.listdir(path))
        if self.directory_stamp(path) != before:
            raise OSError("Directory changed while listing files. Run reindexing again.")
        self.directory_stamps[path] = before
        return names

    def file_stamp(self, path: Path, required: bool = False,
                   fresh: bool = False) -> tuple[Any, ...]:
        if fresh or path not in self.stats:
            try:
                stat = path.stat()
            except FileNotFoundError:
                if required:
                    raise
                # Missing optional targets (such as dangling subtitle symlinks)
                # are ignored by the metadata reader, but still need a stable stamp.
                try:
                    link = path.lstat()
                except FileNotFoundError:
                    stamp = (str(path), "missing")
                else:
                    stamp = (str(path.resolve()), "missing-target", link.st_ino,
                             link.st_mtime_ns, link.st_ctime_ns)
            else:
                stamp = (
                    str(path.resolve()), stat.st_dev, stat.st_ino, stat.st_size,
                    stat.st_mtime_ns, stat.st_ctime_ns, stat.st_mode,
                )
            if fresh:
                return stamp
            self.stats[path] = stamp
        return self.stats[path]

    def fingerprint(self, info_file: Path, collection_dir: Path, stem: str,
                    video_id: Optional[str], listings, fresh: bool = False) -> str:
        dependencies = {info_file}
        for parent in {info_file.parent, collection_dir}:
            names = listings(parent)
            if fresh and self.directory_stamp(parent) != self.directory_stamps[parent]:
                # Refresh only directories that changed during parsing, so a full
                # read still builds each unchanged directory's lookups just once.
                names = DirectoryListing(os.listdir(parent))
            matches = names.matching_prefix(stem + ".")
            matches.extend(names.by_video_id.get(video_id, []) if video_id else [])
            # Exact media lookup is case-insensitive even for filenames without IDs.
            for extension in self.media_extensions:
                exact = names.lower_names.get(f"{stem}.{extension}".lower())
                if exact:
                    matches.append(exact)
            for name in matches:
                lower = name.lower()
                if (not self.include_conflicts
                        and (".CONFLICT_" in name or "CONFLICT_from_" in name)):
                    continue
                if (Path(name).suffix.lower().lstrip(".") in (
                    *self.media_extensions, *self.image_extensions, "srt", "vtt", "ass", "ssa",
                ) or (self.include_conflicts and any(
                    f".{extension}.conflict" in lower
                    for extension in (*self.media_extensions, *self.image_extensions)
                ))):
                    dependencies.add(parent / name)
        payload = [self.options, [
            (str(path.relative_to(self.root)), self.file_stamp(
                path, required=path == info_file, fresh=fresh,
            ))
            for path in sorted(dependencies)
        ]]
        return hashlib.sha256(json.dumps(payload, ensure_ascii=True).encode()).hexdigest()
