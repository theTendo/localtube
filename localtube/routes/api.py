"""HTTP endpoints for starting and inspecting background jobs."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request

from video_filters import VideoFilters
from video_groups import catalog_cte

from .. import catalog, config, database, jobs, presentation

router = APIRouter()


@router.post("/api/reindex/start")
def reindex_start(source: str = "", collection_name: str = "", full: bool = False):
    try:
        job, started = jobs.start_reindex_job(force=full, source_kind=source, collection_name=collection_name)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {
        "job_id": job["id"],
        "status": job["status"],
        "already_running": not started,
        "job": job,
    }


@router.get("/api/reindex/jobs/{job_id}")
def reindex_job_status(job_id: str):
    job = jobs.snapshot_reindex_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Reindex job not found")
    return job


@router.post("/api/download/missing/all")
def download_missing_all(
    request: Request = None,
    q: str = "",
    source: str = "",
    collection_name: str = "",
):
    filters = presentation.request_video_filters(request) if request is not None else VideoFilters()
    source_kind = source if source in {"channels", "playlists"} else ""

    con = database.connect_db()
    try:
        video_ids = catalog.select_matching_video_ids(
            con=con,
            q=q,
            source_kind=source_kind,
            collection_name=collection_name,
            media="missing",
            filters=filters,
            exclude_paywalled=True,
        )
    finally:
        con.close()

    if not video_ids:
        raise HTTPException(
            status_code=404,
            detail="No metadata-only videos match the current filters",
        )

    job = jobs.start_download_job(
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


@router.post("/api/download/missing/{video_id}")
def download_missing_one(video_id: int):
    con = database.connect_db()
    try:
        row = con.execute(
            catalog_cte(config.VIDEO_COLS) + """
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

    job = jobs.start_download_job(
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


@router.get("/api/download/jobs/{job_id}")
def download_job_status(job_id: str):
    job = jobs.snapshot_download_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Download job not found")
    return job
