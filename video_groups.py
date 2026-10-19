"""Resolve local copies while preserving metadata entries and collection membership."""

from typing import Iterable


VALID_VIDEO_ID = """length({alias}.youtube_id) = 11
    AND {alias}.youtube_id NOT GLOB '*[^A-Za-z0-9_-]*'"""


def video_group_key(alias: str) -> str:
    return (
        f"CASE WHEN {VALID_VIDEO_ID.format(alias=alias)} THEN 'youtube:' || {alias}.youtube_id "
        f"ELSE 'entry:' || {alias}.id END"
    )


def catalog_cte(columns: Iterable[str]) -> str:
    """Keep entry IDs intact and borrow media only from an exact YouTube ID match."""
    projections = []
    media_fields = {"ext", "filesize", "width", "height", "language", "has_subtitles"}
    for column in ("id", *columns):
        if column in {"media_rel", "thumb_rel"}:
            expression = f"COALESCE(entry.{column}, media.{column})"
        elif column == "is_paywalled":
            expression = "MAX(COALESCE(entry.is_paywalled, 0), paywall.youtube_id IS NOT NULL)"
        elif column in media_fields:
            expression = (
                f"CASE WHEN entry.media_rel IS NULL AND media.id IS NOT NULL "
                f"THEN COALESCE(media.{column}, entry.{column}) ELSE entry.{column} END"
            )
        else:
            expression = f"entry.{column}"
        projections.append(f"{expression} AS {column}")
    for column, output in (("id", "media_video_id"), ("info_rel", "media_info_rel"),
                           ("basename", "media_basename")):
        projections.append(
            f"CASE WHEN entry.media_rel IS NULL AND media.id IS NOT NULL "
            f"THEN media.{column} ELSE entry.{column} END AS {output}"
        )
    valid_entry = VALID_VIDEO_ID.format(alias="entry")
    projections.append(f"{video_group_key('entry')} AS video_group_key")
    return f"""
        WITH media_candidates AS (
            SELECT id, youtube_id,
                ROW_NUMBER() OVER (
                    PARTITION BY youtube_id
                    ORDER BY COALESCE(is_conflict, 0), thumb_rel IS NULL,
                        COALESCE(mtime, 0) DESC, id
                ) AS media_rank
            FROM videos AS candidate
            WHERE is_collection_meta = 0 AND media_rel IS NOT NULL
                AND {VALID_VIDEO_ID.format(alias='candidate')}
        ), paywalled_videos AS (
            SELECT DISTINCT youtube_id FROM videos AS paid
            WHERE is_collection_meta = 0 AND is_paywalled = 1
                AND {VALID_VIDEO_ID.format(alias='paid')}
        ), resolved_videos AS (
            SELECT {', '.join(projections)}
            FROM videos AS entry
            LEFT JOIN media_candidates AS preferred
                ON {valid_entry} AND preferred.youtube_id = entry.youtube_id
                AND preferred.media_rank = 1 AND entry.is_collection_meta = 0
            LEFT JOIN videos AS media ON media.id = preferred.id
            LEFT JOIN paywalled_videos AS paywall
                ON {valid_entry} AND paywall.youtube_id = entry.youtube_id
                AND entry.is_collection_meta = 0
        )
    """


def grouped_catalog_cte(columns: Iterable[str], where_sql: str) -> str:
    """Group matching entries before counting, sorting or paginating results."""
    return catalog_cte(columns) + f""",
        ranked_videos AS (
            SELECT id, ROW_NUMBER() OVER (
                PARTITION BY video_group_key
                ORDER BY CASE WHEN id = media_video_id THEN 0 ELSE 1 END,
                    COALESCE(is_conflict, 0), thumb_rel IS NULL,
                    COALESCE(mtime, 0) DESC, id
            ) AS group_rank
            FROM resolved_videos
            WHERE {where_sql}
        ), grouped_videos AS (
            SELECT resolved_videos.*
            FROM resolved_videos
            JOIN ranked_videos USING (id)
            WHERE group_rank = 1
        )
    """
