"""In-memory download and reindex jobs with background workers."""

from __future__ import annotations

import threading
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple

from video_groups import catalog_cte

from . import catalog, config, database, downloads, indexing, media as media_files


download_jobs_lock = threading.Lock()
download_jobs: Dict[str, Dict[str, Any]] = {}
reindex_jobs_lock = threading.Lock()
reindex_jobs: Dict[str, Dict[str, Any]] = {}
reindex_active_job_id: Optional[str] = None


def snapshot_reindex_job_locked(job: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(job)
    out["logs"] = [dict(item) for item in (job.get("logs") or [])]
    out["issues"] = [dict(item) for item in (job.get("issues") or [])]
    return out


def append_reindex_log_locked(job: Dict[str, Any], message: str) -> None:
    logs = list(job.get("logs") or [])
    logs.append(
        {
            "ts": int(time.time()),
            "message": str(message),
        }
    )
    if len(logs) > config.REINDEX_LOG_HISTORY:
        logs = logs[-config.REINDEX_LOG_HISTORY:]
    job["logs"] = logs


def trim_reindex_jobs_locked() -> None:
    if len(reindex_jobs) <= config.REINDEX_JOB_HISTORY:
        return

    candidates = sorted(
        (
            (int(job.get("updated_at") or 0), job_id)
            for job_id, job in reindex_jobs.items()
            if job_id != reindex_active_job_id and job.get("status") in {"completed", "failed"}
        ),
        key=lambda x: x[0],
    )
    for _, job_id in candidates:
        if len(reindex_jobs) <= config.REINDEX_JOB_HISTORY:
            break
        reindex_jobs.pop(job_id, None)


def snapshot_reindex_job(job_id: str) -> Optional[Dict[str, Any]]:
    with reindex_jobs_lock:
        job = reindex_jobs.get(job_id)
        if not job:
            return None
        return snapshot_reindex_job_locked(job)


def latest_reindex_job() -> Optional[Dict[str, Any]]:
    with reindex_jobs_lock:
        if reindex_active_job_id:
            active = reindex_jobs.get(reindex_active_job_id)
            if active:
                return snapshot_reindex_job_locked(active)

        if not reindex_jobs:
            return None

        latest_id = max(
            reindex_jobs.keys(),
            key=lambda job_id: int(reindex_jobs[job_id].get("updated_at") or 0),
        )
        return snapshot_reindex_job_locked(reindex_jobs[latest_id])


def update_reindex_job(job_id: str, **changes: Any) -> None:
    with reindex_jobs_lock:
        job = reindex_jobs.get(job_id)
        if not job:
            return

        message = changes.pop("message", None)
        for key, value in changes.items():
            job[key] = value

        if message:
            append_reindex_log_locked(job, str(message))

        job["updated_at"] = int(time.time())


def run_reindex_job(job_id: str) -> None:
    global reindex_active_job_id

    with reindex_jobs_lock:
        job = reindex_jobs.get(job_id)
        if not job:
            return
        job["status"] = "running"
        job["phase"] = "scanning"
        job["started_at"] = int(time.time())
        job["updated_at"] = int(time.time())
        append_reindex_log_locked(job, "Reindex started")

    def on_progress(payload: Dict[str, Any]) -> None:
        update_reindex_job(job_id, **payload)

    try:
        result = indexing.reindex(
            on_progress=on_progress, emit_output=False,
            force=bool(job.get("force", False)),
            source_kind=str(job.get("source_kind", "")),
            collection_name=str(job.get("collection_name", "")),
        )
        with reindex_jobs_lock:
            job = reindex_jobs.get(job_id)
            if job:
                job.update(result)
                job["status"] = "completed"
                job["phase"] = "done"
                job["current_source"] = ""
                job["current_collection"] = ""
                job["finished_at"] = int(time.time())
                job["updated_at"] = int(time.time())
                append_reindex_log_locked(
                    job,
                    f"Reindex completed in {float(result.get('elapsed') or 0):.1f}s",
                )

            if reindex_active_job_id == job_id:
                reindex_active_job_id = None
            trim_reindex_jobs_locked()
    except Exception as exc:
        with reindex_jobs_lock:
            job = reindex_jobs.get(job_id)
            if job:
                job["status"] = "failed"
                job["phase"] = "failed"
                job["error"] = str(exc)
                job["current_source"] = ""
                job["current_collection"] = ""
                job["finished_at"] = int(time.time())
                job["updated_at"] = int(time.time())
                append_reindex_log_locked(job, f"[ERROR] {exc}")

            if reindex_active_job_id == job_id:
                reindex_active_job_id = None
            trim_reindex_jobs_locked()


def start_reindex_job(
    force: bool = False, source_kind: str = "", collection_name: str = "",
) -> Tuple[Dict[str, Any], bool]:
    global reindex_active_job_id
    target = indexing.reindex_scope(source_kind, collection_name)
    if target and not (config.ROOT / target).is_dir():
        raise ValueError("The selected collection folder does not exist.")
    now = int(time.time())

    with reindex_jobs_lock:
        if reindex_active_job_id:
            active_job = reindex_jobs.get(reindex_active_job_id)
            if active_job and str(active_job.get("status") or "") in {"queued", "running"}:
                return snapshot_reindex_job_locked(active_job), False
            reindex_active_job_id = None

        job_id = uuid.uuid4().hex
        job: Dict[str, Any] = {
            "id": job_id,
            "status": "queued",
            "phase": "queued",
            "created_at": now,
            "updated_at": now,
            "started_at": None,
            "finished_at": None,
            "root": str(config.ROOT),
            "db_path": str(config.DB_PATH),
            "collections_total": 0,
            "collections_done": 0,
            "total_items": 0,
            "total_media": 0,
            "total_info": 0,
            "current_source": "",
            "current_collection": "",
            "last_collection": "",
            "logs": [],
            "issues": [],
            "issue_count": 0,
            "force": force,
            "source_kind": source_kind,
            "collection_name": collection_name,
            "files_read": 0,
            "files_reused": 0,
            "files_removed": 0,
        }
        append_reindex_log_locked(job, "Queued reindex job")

        reindex_jobs[job_id] = job
        reindex_active_job_id = job_id
        trim_reindex_jobs_locked()
        out = snapshot_reindex_job_locked(job)

    worker = threading.Thread(
        target=run_reindex_job,
        args=(job_id,),
        daemon=True,
    )
    worker.start()

    return out, True


def trim_download_jobs_locked() -> None:
    if len(download_jobs) <= config.DOWNLOAD_JOB_HISTORY:
        return

    completed: List[Tuple[int, str]] = []
    for job_id, job in download_jobs.items():
        if job.get("status") in {"completed", "failed"}:
            completed.append((int(job.get("updated_at") or 0), job_id))
    completed.sort()

    for _, job_id in completed:
        if len(download_jobs) <= config.DOWNLOAD_JOB_HISTORY:
            break
        download_jobs.pop(job_id, None)

    if len(download_jobs) > config.DOWNLOAD_JOB_HISTORY:
        all_jobs = sorted(
            (
                (int(job.get("updated_at") or 0), job_id, str(job.get("status") or ""))
                for job_id, job in download_jobs.items()
            ),
            key=lambda x: x[0],
        )
        for _, job_id, status in all_jobs:
            if len(download_jobs) <= config.DOWNLOAD_JOB_HISTORY:
                break
            if status in {"queued", "running"}:
                continue
            download_jobs.pop(job_id, None)


def snapshot_download_job(job_id: str) -> Optional[Dict[str, Any]]:
    with download_jobs_lock:
        job = download_jobs.get(job_id)
        if not job:
            return None
        out = dict(job)
        out["results"] = list(job.get("results") or [])
        out["failures"] = list(job.get("failures") or [])
        return out


def start_download_job(
    video_ids: List[int],
    scope: str,
    q: str = "",
    source_kind: str = "",
    collection_name: str = "",
) -> Dict[str, Any]:
    now = int(time.time())
    job_id = uuid.uuid4().hex
    job: Dict[str, Any] = {
        "id": job_id,
        "scope": scope,
        "status": "queued",
        "total": len(video_ids),
        "done": 0,
        "ok": 0,
        "failed": 0,
        "created_at": now,
        "updated_at": now,
        "started_at": None,
        "finished_at": None,
        "q": q,
        "source_kind": source_kind,
        "collection_name": collection_name,
        "results": [],
        "failures": [],
    }

    with download_jobs_lock:
        download_jobs[job_id] = job
        trim_download_jobs_locked()

    worker = threading.Thread(
        target=run_download_job,
        args=(job_id, list(video_ids)),
        daemon=True,
    )
    worker.start()
    return dict(job)


def run_download_job(job_id: str, video_ids: List[int]) -> None:
    with download_jobs_lock:
        job = download_jobs.get(job_id)
        if not job:
            return
        job["status"] = "running"
        job["started_at"] = int(time.time())
        job["updated_at"] = int(time.time())

    con = database.connect_db()
    touched_collections: set[Tuple[str, str]] = set()

    try:
        for video_id in video_ids:
            row = con.execute(
                catalog_cte(config.VIDEO_COLS) + """
                SELECT *
                FROM resolved_videos
                WHERE id = ? AND is_collection_meta = 0
                """,
                (video_id,),
            ).fetchone()

            if not row:
                result = {
                    "video_id": video_id,
                    "title": "",
                    "ok": False,
                    "detail": "Video not found in index",
                }
            elif row["media_rel"] and downloads.verified_media_path(config.ROOT / row["media_rel"], config.ROOT):
                result = {
                    "video_id": video_id,
                    "title": row["title"] or row["basename"],
                    "ok": True,
                    "detail": "Local media is already available. No download needed.",
                }
            else:
                video = dict(row)
                title = str(video.get("title") or video.get("basename") or video_id)
                try:
                    media_file, detail = downloads.try_download_video(video)
                    ok = media_file is not None
                    if ok:
                        downloads.refresh_video_state(con, video, media_file)
                        indexed = con.execute(
                            "SELECT media_rel FROM videos WHERE id = ?", (video_id,)
                        ).fetchone()
                        if not indexed or indexed["media_rel"] != media_files.relpath(media_file):
                            raise RuntimeError("The downloaded file could not be linked to the catalog. Retry the download.")
                        source_kind = str(video.get("source_kind") or "")
                        collection_name = str(video.get("collection_name") or "")
                        if source_kind and collection_name:
                            touched_collections.add((source_kind, collection_name))
                        con.commit()
                    result = {
                        "video_id": video_id,
                        "title": title,
                        "ok": bool(ok),
                        "detail": str(detail),
                    }
                except Exception as exc:
                    con.rollback()
                    result = {
                        "video_id": video_id,
                        "title": title,
                        "ok": False,
                        "detail": f"Error: {exc}",
                    }

            with download_jobs_lock:
                job = download_jobs.get(job_id)
                if not job:
                    break
                job["done"] = int(job.get("done") or 0) + 1
                if result["ok"]:
                    job["ok"] = int(job.get("ok") or 0) + 1
                else:
                    job["failed"] = int(job.get("failed") or 0) + 1
                    failures = list(job.get("failures") or [])
                    failures.append(result)
                    job["failures"] = failures[-max(1, config.DOWNLOAD_RESULT_HISTORY):]
                results = list(job.get("results") or [])
                results.append(result)
                if len(results) > config.DOWNLOAD_RESULT_HISTORY:
                    results = results[-config.DOWNLOAD_RESULT_HISTORY:]
                job["results"] = results
                job["updated_at"] = int(time.time())

        for source_kind, collection_name in touched_collections:
            catalog.recalc_collection_counts(con, source_kind, collection_name)
        con.commit()

        with download_jobs_lock:
            job = download_jobs.get(job_id)
            if job:
                job["status"] = "completed"
                job["finished_at"] = int(time.time())
                job["updated_at"] = int(time.time())
    except Exception as exc:
        with download_jobs_lock:
            job = download_jobs.get(job_id)
            if job:
                job["status"] = "failed"
                job["error"] = str(exc)
                job["finished_at"] = int(time.time())
                job["updated_at"] = int(time.time())
    finally:
        con.close()
