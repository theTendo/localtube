"""SQLite connections, schema upgrades and stable entry identities."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any, Dict, Optional

from query_indexes import ensure_query_indexes

from . import config, metadata as video_metadata


def connect_db(db_path: Optional[Path] = None) -> sqlite3.Connection:
    con = sqlite3.connect(str(db_path if db_path is not None else config.DB_PATH))
    con.row_factory = sqlite3.Row
    return con


def init_db(reset: bool = False, db_path: Optional[Path] = None) -> None:
    path = db_path if db_path is not None else config.DB_PATH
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
                DROP TABLE IF EXISTS index_file_state;
                DROP TABLE IF EXISTS index_settings;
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
                has_subtitles INTEGER,
                is_paywalled INTEGER NOT NULL DEFAULT 0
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

            CREATE TABLE IF NOT EXISTS index_file_state (
                info_rel TEXT PRIMARY KEY,
                fingerprint TEXT NOT NULL,
                collection_title TEXT
            );

            CREATE TABLE IF NOT EXISTS index_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            """
        )
        # Older catalogs stay usable; reindexing fills the new metadata fields.
        columns = {row["name"] for row in con.execute("PRAGMA table_info(videos)")}
        for name, column_type in (("language", "TEXT"), ("has_subtitles", "INTEGER")):
            if name not in columns:
                con.execute(f"ALTER TABLE videos ADD COLUMN {name} {column_type}")
        if "is_paywalled" not in columns:
            con.execute("ALTER TABLE videos ADD COLUMN is_paywalled INTEGER")
        if not {"language", "has_subtitles", "is_paywalled"}.issubset(columns):
            con.execute("DELETE FROM index_file_state")
        ensure_query_indexes(con)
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
        if con.execute("SELECT 1 FROM videos WHERE is_paywalled IS NULL LIMIT 1").fetchone():
            video_metadata.backfill_paywall_metadata(con)
    finally:
        con.close()


def insert_video(con: sqlite3.Connection, row: Dict[str, Any]) -> None:
    placeholders = ",".join(["?"] * len(config.VIDEO_COLS))
    cols = ",".join(config.VIDEO_COLS)
    values = [row.get(c) for c in config.VIDEO_COLS]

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
        candidates = [r for r in candidates if not (config.ROOT / r["info_rel"]).exists()]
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
