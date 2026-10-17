import contextlib
from unittest.mock import patch

import app
from tests.helpers import CatalogTestCase


class DownloadApiTests(CatalogTestCase):
    def test_bulk_retry_queues_only_missing_videos_matching_every_filter(self):
        with patch.object(app, "start_download_job", return_value={
            "id": "bulk-job", "status": "queued", "total": 1,
        }) as start:
            response = app.download_missing_all(self.request(), q="orbit", source="playlists", collection_name="Shared")
        self.assertEqual(response, {
            "job_id": "bulk-job", "status": "queued", "scope": "bulk", "total": 1,
        })
        self.assertEqual(start.call_args.kwargs["video_ids"], [self.video("delta")["id"]])
        self.assertEqual(start.call_args.kwargs["collection_name"], "Shared")
        self.assertEqual(start.call_args.kwargs["q"], "orbit")

    def test_empty_bulk_selection_does_not_start_a_job(self):
        with patch.object(app, "start_download_job") as start:
            self.assert_http_error(404, app.download_missing_all, self.request(), q="absent-video")
        start.assert_not_called()

    def test_single_retry_only_accepts_missing_video_entries(self):
        with contextlib.closing(app.connect_db()) as con:
            metadata_id = con.execute("SELECT id FROM videos WHERE is_collection_meta=1").fetchone()[0]
        with patch.object(app, "start_download_job") as start:
            for video_id in (self.video("alpha")["id"], metadata_id, 999999):
                with self.subTest(video_id=video_id):
                    self.assert_http_error(404, app.download_missing_one, video_id)
        start.assert_not_called()

    def test_single_retry_preserves_the_video_collection_scope(self):
        with patch.object(app, "start_download_job", return_value={
            "id": "single-job", "status": "queued", "total": 1,
        }) as start:
            response = app.download_missing_one(self.video("beta")["id"])
        self.assertEqual(response["scope"], "single")
        self.assertEqual(response["job_id"], "single-job")
        self.assertEqual(start.call_args.kwargs, {
            "video_ids": [self.video("beta")["id"]], "scope": "single", "q": "",
            "source_kind": "channels", "collection_name": "Shared",
        })

    def test_unknown_job_status_returns_not_found(self):
        self.assert_http_error(404, app.download_job_status, "missing-job")
        self.assert_http_error(404, app.reindex_job_status, "missing-job")

    def test_starting_reindex_twice_returns_the_same_active_job(self):
        with patch.object(app.threading, "Thread") as thread:
            first = app.reindex_start()
            second = app.reindex_start()
        self.assertFalse(first["already_running"])
        self.assertTrue(second["already_running"])
        self.assertEqual(first["job_id"], second["job_id"])
        thread.assert_called_once()
        thread.return_value.start.assert_called_once()
        self.assertEqual(app.reindex_job_status(first["job_id"])["status"], "queued")


class DownloadWorkerTests(CatalogTestCase):
    def queued_job(self, ids):
        with patch.object(app.threading, "Thread"):
            return app.start_download_job(ids, scope="bulk")["id"]

    def downloaded_file(self, name):
        info = self.infos[name]
        media = info.with_name(info.name.removesuffix(".info.json") + ".mp4")
        media.write_bytes(b"downloaded media")
        return media

    def test_mixed_batch_updates_the_catalog_and_reports_every_result(self):
        beta_id = self.video("beta")["id"]
        delta_id = self.video("delta")["id"]
        ids = [beta_id, delta_id, 999999]
        job_id = self.queued_job(ids)
        media = self.downloaded_file("beta")

        def download(video):
            if video["id"] == beta_id:
                return media, "Verified"
            return None, "Video is unavailable"

        with patch.object(app, "try_download_video", side_effect=download):
            app.run_download_job(job_id, ids)

        job = app.download_job_status(job_id)
        self.assertEqual((job["status"], job["done"], job["ok"], job["failed"]), ("completed", 3, 1, 2))
        self.assertEqual([row["video_id"] for row in job["results"]], ids)
        self.assertIn("unavailable", job["results"][1]["detail"])
        self.assertIn("not found", job["results"][2]["detail"])
        self.assertEqual(self.video("beta")["media_rel"], media.relative_to(self.root).as_posix())
        self.assertIsNone(self.video("delta")["media_rel"])
        with contextlib.closing(app.connect_db()) as con:
            self.assertEqual(app.get_stats(con)["media"], 4)
            counts = con.execute("SELECT item_count, media_count FROM collections "
                                 "WHERE source_kind='channels' AND name='Shared'").fetchone()
            self.assertEqual(tuple(counts), (2, 2))
        self.assertIsNotNone(job["started_at"])
        self.assertIsNotNone(job["finished_at"])

    def test_one_download_exception_does_not_stop_the_rest_of_a_batch(self):
        ids = [self.video("beta")["id"], self.video("delta")["id"]]
        job_id = self.queued_job(ids)
        media = self.downloaded_file("delta")
        with patch.object(app, "try_download_video", side_effect=[OSError("Disk full"), (media, "Verified")]):
            app.run_download_job(job_id, ids)
        job = app.download_job_status(job_id)
        self.assertEqual((job["status"], job["ok"], job["failed"], job["done"]), ("completed", 1, 1, 2))
        self.assertIn("Disk full", job["results"][0]["detail"])
        self.assertIsNone(self.video("beta")["media_rel"])
        self.assertIsNotNone(self.video("delta")["media_rel"])

    def test_failed_catalog_update_rolls_back_before_reporting_failure(self):
        video_id = self.video("beta")["id"]
        job_id = self.queued_job([video_id])
        media = self.downloaded_file("beta")
        refresh = app.refresh_video_state

        def interrupted_update(*args, **kwargs):
            refresh(*args, **kwargs)
            raise OSError("Catalog write interrupted")

        with patch.object(app, "try_download_video", return_value=(media, "Verified")), patch.object(
            app, "refresh_video_state", side_effect=interrupted_update,
        ):
            app.run_download_job(job_id, [video_id])
        job = app.download_job_status(job_id)
        self.assertEqual((job["ok"], job["failed"]), (0, 1))
        self.assertIsNone(self.video("beta")["media_rel"])
        self.assertTrue(media.is_file())

    def test_finalization_errors_mark_the_job_failed_and_keep_verified_downloads(self):
        video_id = self.video("beta")["id"]
        job_id = self.queued_job([video_id])
        media = self.downloaded_file("beta")
        with patch.object(app, "try_download_video", return_value=(media, "Verified")), patch.object(
            app, "recalc_collection_counts", side_effect=RuntimeError("Counts unavailable"),
        ):
            app.run_download_job(job_id, [video_id])
        job = app.download_job_status(job_id)
        self.assertEqual(job["status"], "failed")
        self.assertIn("Counts unavailable", job["error"])
        self.assertIsNotNone(job["finished_at"])
        self.assertIsNotNone(self.video("beta")["media_rel"])

    def test_history_cleanup_keeps_queued_and_running_jobs(self):
        app.download_jobs.update({
            "old": {"id": "old", "status": "completed", "updated_at": 1},
            "queued": {"id": "queued", "status": "queued", "updated_at": 2},
            "running": {"id": "running", "status": "running", "updated_at": 3},
        })
        with patch.object(app, "DOWNLOAD_JOB_HISTORY", 1):
            app.trim_download_jobs_locked()
        self.assertEqual(set(app.download_jobs), {"queued", "running"})
