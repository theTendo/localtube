"""Shared browsing queries, grouping, filtering and collection counts."""

from __future__ import annotations

import re
import sqlite3
import time
from typing import Any, Dict, List, Optional, Tuple

from video_filters import VideoFilters
from video_groups import catalog_cte, grouped_catalog_cte, video_group_key

from . import common, config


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
            catalog_cte(config.VIDEO_COLS) + f""",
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


def video_where(
    q: str = "",
    source_kind: str = "",
    collection_name: str = "",
    media: str = "all",
    filters: Optional[VideoFilters] = None,
    exclude_paywalled: bool = False,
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
        if exclude_paywalled:
            where.append("COALESCE(is_paywalled, 0) = 0")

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
    exclude_paywalled: bool = False,
) -> Tuple[List[Dict[str, Any]], int, int, int]:
    where_sql, params = video_where(q, source_kind, collection_name, media, filters, exclude_paywalled)
    order_sql = SORTS.get(sort, SORTS["downloaded"])
    items_mode = normalize_items_mode(items)
    page_size = config.PAGE_SIZE if items_mode == "paged" else 0
    grouped_sql = grouped_catalog_cte(config.VIDEO_COLS, where_sql)

    total = int(
        con.execute(
            catalog_cte(config.VIDEO_COLS) + f"SELECT COUNT(DISTINCT video_group_key) FROM resolved_videos WHERE {where_sql}",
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

    return common.rows_to_dicts(rows), total, page, pages


def count_matching_videos(
    con: sqlite3.Connection,
    q: str = "",
    source_kind: str = "",
    collection_name: str = "",
    media: str = "all",
    filters: Optional[VideoFilters] = None,
    exclude_paywalled: bool = False,
) -> int:
    where_sql, params = video_where(q, source_kind, collection_name, media, filters, exclude_paywalled)
    return int(
        con.execute(
            catalog_cte(config.VIDEO_COLS) + f"SELECT COUNT(DISTINCT video_group_key) FROM resolved_videos WHERE {where_sql}",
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
    exclude_paywalled: bool = False,
) -> List[int]:
    where_sql, params = video_where(q, source_kind, collection_name, media, filters, exclude_paywalled)
    rows = con.execute(
        grouped_catalog_cte(config.VIDEO_COLS, where_sql) + """
        SELECT id
        FROM grouped_videos
        ORDER BY COALESCE(timestamp, 0) DESC, id DESC
        """,
        params,
    ).fetchall()
    return [int(r["id"]) for r in rows]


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
