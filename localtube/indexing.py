"""Incremental collection scans and atomic catalog publication."""

from __future__ import annotations

import os
import sqlite3
import stat
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from index_cache import IndexScanCache

from . import common, config, database, media as media_files, metadata as video_metadata


def scan_collection(
    con: sqlite3.Connection,
    source_kind: str,
    collection_dir: Path,
    cache: Dict[str, List[str]],
    on_issue: Optional[Callable[[Path, Exception], Optional[Dict[str, Any]]]] = None,
) -> Tuple[int, int, int]:
    collection_name = collection_dir.name
    collection_rel = media_files.relpath(collection_dir)

    inserted = 0
    item_count = 0
    media_count = 0
    latest_mtime = 0
    collection_title: Optional[str] = None
    collection_thumb: Optional[str] = None

    previous_rows = {}
    if isinstance(cache, IndexScanCache):
        previous_rows = {
            row["info_rel"]: dict(row) for row in cache.previous.execute(
                "SELECT videos.*, state.fingerprint, state.collection_title AS cached_title "
                "FROM videos LEFT JOIN index_file_state AS state USING (info_rel) "
                "WHERE source_kind = ? AND collection_name = ? AND collection_rel = ?",
                (source_kind, collection_name, collection_rel),
            )
        }

    def fingerprint(info_file: Path, video_id: Optional[str], fresh: bool = False) -> str:
        return cache.fingerprint(
            info_file, collection_dir, media_files.info_stem(info_file), video_id,
            lambda parent: media_files.dir_names(parent, cache, strict=True),
            fresh=fresh,
        )

    if source_kind == "channels":
        names = media_files.dir_names(collection_dir, cache, strict=True)
        avatar_file = media_files.find_channel_avatar(collection_dir, names)
        if avatar_file:
            collection_thumb = media_files.relpath(avatar_file)

    for info_file in sorted(media_files.iter_info_files(collection_dir)):
        state_fingerprint = None
        try:
            old = previous_rows.get(media_files.relpath(info_file))
            if isinstance(cache, IndexScanCache):
                state_fingerprint = fingerprint(
                    info_file, old["youtube_id"] if old else media_files.youtube_id_from_stem(media_files.info_stem(info_file)),
                )
            if (old and isinstance(cache, IndexScanCache) and not cache.force
                    and state_fingerprint == old["fingerprint"]):
                row, title_guess = old, old["cached_title"]
                cache.files_reused += 1
            else:
                if isinstance(cache, IndexScanCache):
                    cache.files_read += 1
                row, title_guess = video_metadata.build_video_row(
                    info_file=info_file,
                    source_kind=source_kind,
                    collection_dir=collection_dir,
                    collection_name=collection_name,
                    cache=cache,
                )
                if isinstance(cache, IndexScanCache):
                    state_fingerprint = fingerprint(info_file, row["youtube_id"])
                    if state_fingerprint != fingerprint(info_file, row["youtube_id"], fresh=True):
                        raise OSError("Files changed while reading metadata. Run reindexing again.")
        except OSError as exc:
            if on_issue:
                on_issue(info_file, exc)
            raise
        except Exception as exc:
            state_fingerprint = None
            if on_issue:
                row = on_issue(info_file, exc)
                if row is None:
                    continue
                title_guess = None
            else:
                print(f"[WARN] failed reading {info_file}: {exc}", file=sys.stderr)
                continue

        try:
            database.insert_video(con, row)
            if state_fingerprint is not None:
                con.execute(
                    "INSERT INTO index_file_state (info_rel, fingerprint, collection_title) VALUES (?, ?, ?)",
                    (row["info_rel"], state_fingerprint, title_guess),
                )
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


def reindex_scope(source_kind: str, collection_name: str) -> str:
    if not source_kind and not collection_name:
        return ""
    if (source_kind not in {"channels", "playlists"} or not collection_name
            or collection_name in {".", ".."} or Path(collection_name).name != collection_name):
        raise ValueError("Select a valid source and a single collection name together.")
    return f"{source_kind}/{collection_name}"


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
    con = database.connect_db()
    try:
        con.execute("ATTACH DATABASE ? AS next_catalog", (str(staged_path),))
        with con:
            con.execute("BEGIN IMMEDIATE")
            validate_reindex_sources(con, available_sources, directory_identities)
            current_generation = con.execute(
                "SELECT value FROM main.index_settings WHERE key = 'generation'"
            ).fetchone()
            base_generation = con.execute(
                "SELECT value FROM next_catalog.index_settings WHERE key = 'base_generation'"
            ).fetchone()
            if base_generation and base_generation[0] != (current_generation[0] if current_generation else ""):
                raise RuntimeError("The catalog changed while scanning. Run reindexing again.")
            has_current_items = con.execute("SELECT 1 FROM main.videos LIMIT 1").fetchone()
            has_next_items = con.execute("SELECT 1 FROM next_catalog.videos LIMIT 1").fetchone()
            if has_current_items and not has_next_items:
                raise RuntimeError(
                    "The scan found no readable metadata files. Check the media folders and disk. "
                    "Existing catalog unchanged."
                )

            # Publish only changed records, keeping readers on the previous snapshot.
            con.execute("""
                DELETE FROM main.videos WHERE NOT EXISTS (
                    SELECT 1 FROM next_catalog.videos AS next
                    WHERE next.info_rel = videos.info_rel
                        AND (next.youtube_id IS videos.youtube_id
                            OR next.youtube_id IS NULL OR videos.youtube_id IS NULL)
                )
            """)
            video_columns = ",".join(["id"] + config.VIDEO_COLS)
            placeholders = ",".join(["?"] * (len(config.VIDEO_COLS) + 1))
            differences = " OR ".join(f"old.{col} IS NOT next.{col}" for col in config.VIDEO_COLS)
            changed_rows = con.execute(
                "SELECT next.* FROM next_catalog.videos AS next "
                "LEFT JOIN main.videos AS old ON old.info_rel = next.info_rel "
                f"WHERE old.id IS NULL OR {differences} ORDER BY next.id"
            ).fetchall()
            assignments = ",".join(f"{col}=excluded.{col}" for col in config.VIDEO_COLS)
            for staged_row in changed_rows:
                row = dict(staged_row)
                video_id = database.stable_video_id(con, row)
                con.execute(
                    f"INSERT INTO main.videos ({video_columns}) VALUES ({placeholders}) "
                    f"ON CONFLICT(id) DO UPDATE SET {assignments}",
                    [video_id] + [row[col] for col in config.VIDEO_COLS],
                )
            con.execute("DELETE FROM main.collections WHERE rel_path NOT IN (SELECT rel_path FROM next_catalog.collections)")
            collection_fields = [
                "source_kind", "name", "rel_path", "title", "thumb_rel", "item_count",
                "media_count", "latest_mtime", "updated_at",
            ]
            collection_columns = ",".join(collection_fields)
            differences = " OR ".join(
                f"old.{col} IS NOT next.{col}" for col in collection_fields if col != "updated_at"
            )
            assignments = ",".join(f"{col}=excluded.{col}" for col in collection_fields)
            con.execute(
                f"INSERT INTO main.collections ({collection_columns}) "
                f"SELECT {','.join('next.' + col for col in collection_fields)} "
                "FROM next_catalog.collections AS next LEFT JOIN main.collections AS old "
                f"ON old.rel_path = next.rel_path WHERE old.id IS NULL OR {differences} "
                f"ON CONFLICT(rel_path) DO UPDATE SET {assignments}"
            )
            con.execute("DELETE FROM main.index_issues")
            con.execute("INSERT INTO main.index_issues SELECT * FROM next_catalog.index_issues")
            con.execute("DELETE FROM main.index_file_state WHERE info_rel NOT IN (SELECT info_rel FROM next_catalog.index_file_state)")
            con.execute("""
                INSERT OR REPLACE INTO main.index_file_state
                SELECT next.* FROM next_catalog.index_file_state AS next
                LEFT JOIN main.index_file_state AS old USING (info_rel)
                WHERE old.info_rel IS NULL OR old.fingerprint IS NOT next.fingerprint
                    OR old.collection_title IS NOT next.collection_title
            """)
            con.execute(
                "INSERT OR REPLACE INTO main.index_settings (key, value) VALUES ('generation', ?)",
                (uuid.uuid4().hex,),
            )
    finally:
        con.close()


def reindex(
    on_progress: Optional[Callable[[Dict[str, Any]], None]] = None,
    emit_output: bool = True,
    force: bool = False,
    source_kind: str = "",
    collection_name: str = "",
) -> Dict[str, Any]:
    target = reindex_scope(source_kind, collection_name)
    directory_identities = {config.ROOT: reindex_directory_identity(config.ROOT)}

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
    for kind in ("playlists", "channels"):
        source_dir = config.ROOT / kind
        try:
            identity = reindex_directory_identity(source_dir)
        except FileNotFoundError:
            dirs = []
        else:
            available_sources.add(kind)
            directory_identities[source_dir] = identity
            with os.scandir(source_dir) as entries:
                dirs = sorted(Path(entry.path) for entry in entries if entry.is_dir())
            for path in dirs:
                directory_identities[path] = reindex_directory_identity(path)
        collections_by_source[kind] = dirs
        collections_total += len(dirs)

    if not available_sources:
        raise RuntimeError(
            f"No channels/ or playlists/ folder found in {config.ROOT}. "
            "Check that the media disk is mounted. Existing catalog unchanged."
        )

    if target:
        target_dir = config.ROOT / target
        if target_dir not in collections_by_source.get(source_kind, []):
            raise ValueError("The selected collection folder does not exist.")
        collections_by_source = {source_kind: [target_dir]}
        collections_total = 1

    database.init_db(reset=False)
    con = database.connect_db()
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

    started = time.time()
    total_items = 0
    total_media = 0
    total_info = 0
    done_collections = 0
    issue_count = 0
    issues: List[Dict[str, Any]] = []
    files_removed = 0

    with tempfile.TemporaryDirectory(prefix=".localtube-reindex-", dir=config.DB_PATH.parent) as work_dir:
        staged_path = Path(work_dir) / "catalog.sqlite3"
        database.init_db(db_path=staged_path)
        con = database.connect_db(staged_path)
        previous = database.connect_db()
        previous.execute("BEGIN")
        cache = IndexScanCache(
            previous, config.ROOT, force, config.INCLUDE_CONFLICTS, config.MAX_THUMB_BYTES,
            tuple(config.MEDIA_EXTS), tuple(config.IMAGE_EXTS),
        )
        generation = previous.execute("SELECT value FROM index_settings WHERE key = 'generation'").fetchone()
        con.execute(
            "INSERT INTO index_settings (key, value) VALUES ('base_generation', ?)",
            (generation[0] if generation else "",),
        )
        if target:
            for table, field in (("videos", "collection_rel"), ("collections", "rel_path")):
                rows = previous.execute(f"SELECT * FROM {table} WHERE {field} != ?", (target,))
                columns = [column[0] for column in rows.description]
                con.executemany(
                    f"INSERT INTO {table} ({','.join(columns)}) VALUES ({','.join('?' for _ in columns)})",
                    rows,
                )
            con.executemany(
                "INSERT INTO index_file_state SELECT ?, ?, ?",
                previous.execute(
                    "SELECT state.* FROM index_file_state AS state JOIN videos USING (info_rel) "
                    "WHERE collection_rel != ?", (target,),
                ),
            )
            con.executemany(
                "INSERT INTO index_issues VALUES (?, ?, ?, ?)",
                previous.execute(
                    "SELECT * FROM index_issues WHERE substr(path, 1, ?) != ?",
                    (len(target) + 1, target + "/"),
                ),
            )
            issue_count = con.execute("SELECT COUNT(*) FROM index_issues").fetchone()[0]
            issues = common.rows_to_dicts(con.execute(
                "SELECT * FROM index_issues ORDER BY path LIMIT ?", (config.REINDEX_ISSUE_HISTORY,),
            ))

        def report_issue(info_file: Path, exc: Exception) -> Optional[Dict[str, Any]]:
            nonlocal issue_count
            path = info_file.relative_to(config.ROOT).as_posix()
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
            if len(issues) > config.REINDEX_ISSUE_HISTORY:
                del issues[0]
            con.execute(
                "INSERT OR REPLACE INTO index_issues (path, message, action, retained) VALUES (?, ?, ?, ?)",
                (path, str(exc), action, int(retained)),
            )
            log(f"[WARN] {path}: {exc}", stderr=True)
            publish(issue_count=issue_count, issues=list(issues))
            return dict(old_row) if retained else None

        try:
            for source_kind, collection_dirs in collections_by_source.items():
                for collection_dir in collection_dirs:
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
                        files_read=cache.files_read,
                        files_reused=cache.files_reused,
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
                        files_read=cache.files_read,
                        files_reused=cache.files_reused,
                    )
            staged_paths = {row[0] for row in con.execute("SELECT info_rel FROM videos")}
            files_removed = sum(
                row["info_rel"] not in staged_paths
                for row in previous.execute(
                    "SELECT info_rel FROM videos" + (" WHERE collection_rel = ?" if target else ""),
                    (target,) if target else (),
                )
            )
            con.commit()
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
        "files_read": cache.files_read,
        "files_reused": cache.files_reused,
        "files_removed": files_removed,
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
        print(f"Indexed {total_info} info JSON files")
        print(f"Metadata read: {cache.files_read}; reused: {cache.files_reused}; removed: {files_removed}")
        print(f"DB: {config.DB_PATH}")
        print(f"Elapsed: {elapsed:.1f}s")

    return result
