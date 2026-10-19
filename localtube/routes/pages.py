"""HTML browsing, collection, indexing and playback pages."""

from __future__ import annotations

from typing import Any, List

from fastapi import APIRouter, HTTPException, Request

from video_groups import catalog_cte, grouped_catalog_cte

from .. import catalog, common, config, database, jobs, media as media_files, presentation

router = APIRouter()


@router.get("/", name="home")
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
    filters = presentation.request_video_filters(request)
    con = database.connect_db()
    try:
        source_kind = source if source in {"channels", "playlists"} else ""
        media_scope = media if media in {"all", "available", "missing"} else "all"
        sort_key = sort if sort in catalog.SORTS else "uploaded"
        view_mode = catalog.normalize_view_mode(view)
        items_mode = catalog.normalize_items_mode(items)

        videos, total, page, pages = catalog.fetch_video_page(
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
        missing_total = catalog.count_matching_videos(
            con=con,
            q=q,
            source_kind=source_kind,
            collection_name="",
            media="missing",
            filters=filters,
            exclude_paywalled=True,
        )

        latest_collections = common.rows_to_dicts(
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
        latest_collections = presentation.enrich_collection_previews(catalog.enrich_collection_counts(con, latest_collections))

        prev_url, next_url = presentation.page_links(request, page, pages)

        ctx = presentation.common_context(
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

    return presentation.templates.TemplateResponse(request=request, name="index.html", context=ctx)


@router.get("/collections", name="collections_page")
def collections_page(
    request: Request,
    kind: str = "",
    q: str = "",
    sort: str = "count",
):
    con = database.connect_db()
    try:
        where: List[str] = []
        params: List[Any] = []

        if kind in {"channels", "playlists"}:
            where.append("source_kind = ?")
            params.append(kind)

        for term in catalog.search_terms(q):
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

        collections = common.rows_to_dicts(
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
        collections = presentation.enrich_collection_previews(catalog.enrich_collection_counts(con, collections))
        if sort not in {"title", "latest"}:
            collections.sort(key=lambda row: (
                -row["item_count"], str(row["title"] or row["name"]).casefold(),
            ))

        ctx = presentation.common_context(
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

    return presentation.templates.TemplateResponse(request=request, name="collections.html", context=ctx)


@router.get("/missing-media", name="missing_media_page")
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
    filters = presentation.request_video_filters(request)
    con = database.connect_db()
    try:
        source_kind = source if source in {"channels", "playlists"} else ""
        sort_key = sort if sort in catalog.SORTS else "downloaded"
        view_mode = catalog.normalize_view_mode(view)
        items_mode = catalog.normalize_items_mode(items)
        collection_name = collection_name.strip()

        videos, total, page, pages = catalog.fetch_video_page(
            con=con,
            q=q,
            source_kind=source_kind,
            collection_name=collection_name,
            media="missing",
            sort=sort_key,
            page=page,
            items=items_mode,
            filters=filters,
            exclude_paywalled=True,
        )
        prev_url, next_url = presentation.page_links(request, page, pages)

        all_missing = catalog.count_matching_videos(
            con=con,
            q=q,
            source_kind="",
            collection_name=collection_name,
            media="missing",
            filters=filters,
            exclude_paywalled=True,
        )
        playlists_missing = catalog.count_matching_videos(
            con=con,
            q=q,
            source_kind="playlists",
            collection_name=collection_name,
            media="missing",
            filters=filters,
            exclude_paywalled=True,
        )
        channels_missing = catalog.count_matching_videos(
            con=con,
            q=q,
            source_kind="channels",
            collection_name=collection_name,
            media="missing",
            filters=filters,
            exclude_paywalled=True,
        )

        ctx = presentation.common_context(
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
            paywalls_hidden=True,
            filters=filters,
            active_nav="missing",
            empty_title="No metadata-only videos found",
            empty_message="No metadata-only videos match these filters. Try changing or clearing the filters.",
        )
    finally:
        con.close()

    return presentation.templates.TemplateResponse(
        request=request,
        name="missing_media.html",
        context=ctx,
    )


@router.get("/reindex", name="reindex_page")
def reindex_page(request: Request):
    con = database.connect_db()
    try:
        ctx = presentation.common_context(
            request,
            con,
            title="Reindex",
            q="",
            source="",
            active_nav="reindex",
            reindex_job=jobs.latest_reindex_job(),
            index_issue_count=con.execute("SELECT COUNT(*) FROM index_issues").fetchone()[0],
            index_issues=common.rows_to_dicts(con.execute(
                "SELECT * FROM index_issues ORDER BY path LIMIT ?", (config.REINDEX_ISSUE_HISTORY,)
            ).fetchall()),
            reindex_collections=common.rows_to_dicts(con.execute(
                "SELECT source_kind, name, title, rel_path FROM collections "
                "ORDER BY source_kind, title COLLATE NOCASE, name"
            ).fetchall()),
        )
    finally:
        con.close()

    return presentation.templates.TemplateResponse(request=request, name="reindex.html", context=ctx)


@router.get("/c/{source_kind}/{collection_name}", name="collection_view")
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

    filters = presentation.request_video_filters(request)
    con = database.connect_db()
    try:
        media_scope = media if media in {"all", "available", "missing"} else "all"
        sort_key = sort if sort in catalog.SORTS else "downloaded"
        view_mode = catalog.normalize_view_mode(view)
        items_mode = catalog.normalize_items_mode(items)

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

        collection_dict = catalog.enrich_collection_counts(con, [dict(collection)])[0]
        collection_dict["preview_thumb_rel"] = presentation.collection_preview_thumb_rel(
            collection_dict,
            cache={},
        )

        videos, total, page, pages = catalog.fetch_video_page(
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
        missing_total = catalog.count_matching_videos(
            con=con,
            q=q,
            source_kind=source_kind,
            collection_name=collection_name,
            media="missing",
            filters=filters,
            exclude_paywalled=True,
        )

        prev_url, next_url = presentation.page_links(request, page, pages)

        ctx = presentation.common_context(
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

    return presentation.templates.TemplateResponse(request=request, name="collection.html", context=ctx)


@router.get("/watch/{video_id}", name="watch")
def watch(request: Request, video_id: int):
    con = database.connect_db()
    try:
        video_row = con.execute(
            catalog_cte(config.VIDEO_COLS) + """
            SELECT *
            FROM resolved_videos
            WHERE id = ?
            """,
            (video_id,),
        ).fetchone()

        if not video_row:
            raise HTTPException(status_code=404, detail="Video not found")

        video = dict(video_row)

        related = common.rows_to_dicts(
            con.execute(
                grouped_catalog_cte(config.VIDEO_COLS, """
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
            related = common.rows_to_dicts(
                con.execute(
                    grouped_catalog_cte(config.VIDEO_COLS, "is_collection_meta = 0 AND video_group_key != ?") + """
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

        video_collections = common.rows_to_dicts(con.execute(
            catalog_cte(config.VIDEO_COLS) + """
            SELECT DISTINCT entry.source_kind, entry.collection_name,
                COALESCE(collection.title, entry.collection_name) AS title
            FROM resolved_videos AS entry
            LEFT JOIN collections AS collection ON collection.rel_path = entry.collection_rel
            WHERE entry.video_group_key = ? AND entry.is_collection_meta = 0
            ORDER BY entry.source_kind, title COLLATE NOCASE
            """, (video["video_group_key"],),
        ).fetchall())

        ctx = presentation.common_context(
            request,
            con,
            title=video.get("title") or "Watch",
            video=video,
            related=related,
            subtitles=media_files.sibling_subtitles(video),
            video_collections=video_collections,
            source=video.get("source_kind") or "",
            q="",
            active_nav=(video.get("source_kind") or "home"),
        )
    finally:
        con.close()

    return presentation.templates.TemplateResponse(request=request, name="watch.html", context=ctx)
