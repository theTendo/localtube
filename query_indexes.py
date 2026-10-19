"""Indexes for the resolved and grouped catalog queries."""

import sqlite3

from video_groups import VALID_VIDEO_ID, video_group_key


# SQLite expression indexes must match the query expression exactly. Reuse the
# grouping rules and remove the table qualifier, which index definitions forbid.
_VALID_YOUTUBE_ID = VALID_VIDEO_ID.format(alias="entry").replace("entry.", "")
_VIDEO_GROUP_KEY = video_group_key("entry").replace("entry.", "")

QUERY_INDEXES = {
    # Resolve playable copies in their existing preference order without sorting
    # all available entries for every page, count and watch request.
    "idx_videos_media_preference": f"""
        CREATE INDEX IF NOT EXISTS idx_videos_media_preference ON videos (
            youtube_id, COALESCE(is_conflict, 0), thumb_rel IS NULL,
            COALESCE(mtime, 0) DESC, id
        ) WHERE is_collection_meta = 0 AND media_rel IS NOT NULL
            AND {_VALID_YOUTUBE_ID}
    """,
    "idx_videos_paywalled": f"""
        CREATE INDEX IF NOT EXISTS idx_videos_paywalled ON videos (youtube_id)
        WHERE is_collection_meta = 0 AND is_paywalled = 1
            AND {_VALID_YOUTUBE_ID}
    """,
    # Collection counts group by both path and identity. Keep those expressions
    # together to avoid sorting the matching entries before counting each video.
    # The leading path also serves metadata and related-video lookups.
    "idx_videos_collection_groups": f"""
        CREATE INDEX IF NOT EXISTS idx_videos_collection_groups ON videos (
            collection_rel, {_VIDEO_GROUP_KEY}
        )
        WHERE is_collection_meta = 0
    """,
    # Preserve the identity expression, including distinct invalid/missing IDs,
    # while accelerating grouped counts and collection membership lookups.
    "idx_videos_group_key": f"""
        CREATE INDEX IF NOT EXISTS idx_videos_group_key ON videos ({_VIDEO_GROUP_KEY})
        WHERE is_collection_meta = 0
    """,
}


def ensure_query_indexes(con: sqlite3.Connection) -> None:
    """Add query indexes after schema migrations without committing caller work."""
    for statement in QUERY_INDEXES.values():
        con.execute(statement)
