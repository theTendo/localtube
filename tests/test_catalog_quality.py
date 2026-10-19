import contextlib
import io
import json
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException
from starlette.requests import Request

import app
from localtube import config, database, downloads, indexing, jobs, metadata
from localtube.routes import pages as page_routes


class CatalogQualityTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="localtube-quality-")
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name)
        self.root = self.base / "media"
        self.folder = self.root / "channels" / "Demo"
        self.folder.mkdir(parents=True)
        for name, value in (("ROOT", self.root), ("DB_PATH", self.base / "catalog.sqlite3"),
                            ("INCLUDE_CONFLICTS", False), ("reindex_jobs", {}), ("download_jobs", {})):
            setting = patch.object(config if name.isupper() else jobs, name, value)
            setting.start()
            self.addCleanup(setting.stop)
        self.info = self.write_video("B__bbbbbbbbbbb", "bbbbbbbbbbb")
        self.reindex()
        self.original_id = self.video()["id"]

    def write_video(self, stem, video_id, folder=None, media=False):
        folder = folder or self.folder
        folder.mkdir(parents=True, exist_ok=True)
        info = folder / (stem + ".info.json")
        info.write_text(json.dumps({"id": video_id, "title": stem, "duration": 120}), encoding="utf-8")
        if media:
            (folder / (stem + ".mp4")).write_bytes(b"local media")
        return info

    def reindex(self, **kwargs):
        with contextlib.redirect_stderr(io.StringIO()):
            return indexing.reindex(emit_output=False, **kwargs)

    def video(self, info=None):
        path = (info or self.info).relative_to(self.root).as_posix()
        with contextlib.closing(database.connect_db()) as con:
            row = con.execute("SELECT * FROM videos WHERE info_rel = ?", (path,)).fetchone()
        return dict(row) if row else None

    def request(self):
        return Request({"type": "http", "method": "GET", "scheme": "http", "path": "/reindex",
                        "query_string": b"", "root_path": "", "headers": [(b"host", b"test")],
                        "server": ("test", 80), "app": app.app, "router": app.app.router})

    def output(self, path, video_id="bbbbbbbbbbb"):
        return config.DOWNLOAD_OUTPUT_PREFIX + json.dumps({"id": video_id, "filepath": str(path)})

    def run_fake_download(self, output, returncode=0):
        video = self.video()
        completed = subprocess.CompletedProcess(["fake"], returncode, stdout=output)
        with patch.object(downloads, "build_retry_download_cmd", return_value=["fake"]), patch.object(
            downloads.subprocess, "run", return_value=completed
        ):
            return downloads.try_download_video(video)

    def test_adding_an_earlier_file_preserves_watch_links(self):
        self.write_video("A__aaaaaaaaaaa", "aaaaaaaaaaa")
        self.reindex()
        self.assertEqual(self.video()["id"], self.original_id)
        response = page_routes.watch(self.request(), self.original_id)
        self.assertEqual(response.context["video"]["youtube_id"], "bbbbbbbbbbb")

    def test_legacy_numeric_ids_are_migrated_without_changes(self):
        with contextlib.closing(database.connect_db()) as con:
            con.execute("DROP TABLE video_identities")
            con.execute("UPDATE videos SET id = 301")
            con.commit()
        self.write_video("A__aaaaaaaaaaa", "aaaaaaaaaaa")
        self.reindex()
        self.assertEqual(self.video()["id"], 301)
        with contextlib.closing(database.connect_db()) as con:
            new_id = con.execute("SELECT id FROM videos WHERE youtube_id='aaaaaaaaaaa'").fetchone()[0]
        self.assertGreater(new_id, 301)

    def test_removed_links_are_not_reused_and_returning_files_reclaim_them(self):
        text = self.info.read_text()
        self.info.unlink()
        other = self.write_video("A__aaaaaaaaaaa", "aaaaaaaaaaa")
        self.reindex()
        self.assertNotEqual(self.video(other)["id"], self.original_id)
        with self.assertRaises(HTTPException) as raised:
            page_routes.watch(self.request(), self.original_id)
        self.assertEqual(raised.exception.status_code, 404)
        self.info.write_text(text)
        self.reindex()
        self.assertEqual(self.video()["id"], self.original_id)

    def test_renamed_metadata_keeps_the_same_link(self):
        renamed = self.info.with_name("Changed_title__bbbbbbbbbbb.info.json")
        self.info.rename(renamed)
        self.reindex()
        self.assertEqual(self.video(renamed)["id"], self.original_id)

    def test_copies_in_the_same_and_different_collections_stay_distinct(self):
        same = self.write_video("A_copy__bbbbbbbbbbb", "bbbbbbbbbbb")
        other = self.write_video("B__bbbbbbbbbbb", "bbbbbbbbbbb", self.root / "playlists" / "Demo")
        self.reindex()
        ids = {self.video()["id"], self.video(same)["id"], self.video(other)["id"]}
        self.assertEqual(len(ids), 3)
        self.reindex()
        self.assertEqual(ids, {self.video()["id"], self.video(same)["id"], self.video(other)["id"]})

    def test_replacing_metadata_with_a_different_video_does_not_reuse_a_link(self):
        self.info.write_text(json.dumps({"id": "aaaaaaaaaaa", "duration": 2}))
        self.reindex()
        self.assertNotEqual(self.video()["id"], self.original_id)

    def test_ambiguous_rename_does_not_claim_another_copy_link(self):
        copy = self.write_video("Copy__bbbbbbbbbbb", "bbbbbbbbbbb")
        self.reindex()
        previous = {self.video()["id"], self.video(copy)["id"]}
        self.info.unlink()
        copy.unlink()
        renamed = self.write_video("Renamed__bbbbbbbbbbb", "bbbbbbbbbbb")
        self.reindex()
        self.assertNotIn(self.video(renamed)["id"], previous)

    def test_metadata_enrichment_keeps_an_existing_link(self):
        info = self.folder / "Unknown.info.json"
        info.write_text(json.dumps({"title": "Unknown", "duration": 3}))
        self.reindex()
        video_id = self.video(info)["id"]
        info.write_text(json.dumps({"id": "ccccccccccc", "title": "Known", "duration": 3}))
        self.reindex()
        self.assertEqual(self.video(info)["id"], video_id)

    def test_renamed_download_is_verified_linked_and_found_on_reindex(self):
        media = self.folder / "Changed_title__bbbbbbbbbbb.mkv"
        media.write_bytes(b"downloaded media")
        path, detail = self.run_fake_download(self.output(media))
        self.assertEqual(path, media)
        self.assertIn("Verified", detail)
        with contextlib.closing(database.connect_db()) as con:
            downloads.refresh_video_state(con, self.video(), path)
            con.commit()
        video = self.video()
        self.assertEqual(video["filename"], media.name)
        self.assertEqual(video["filesize"], media.stat().st_size)
        self.assertEqual(video["media_rel"], media.relative_to(self.root).as_posix())
        self.reindex()
        self.assertEqual(self.video()["media_rel"], video["media_rel"])
        self.assertEqual(self.video()["id"], self.original_id)

    def test_nested_metadata_can_match_downloads_in_the_collection_root(self):
        self.info.unlink()
        nested = self.write_video("Old__bbbbbbbbbbb", "bbbbbbbbbbb", self.folder / "nested")
        media = self.folder / "New__bbbbbbbbbbb.mp4"
        media.write_bytes(b"media")
        self.reindex()
        self.assertEqual(self.video(nested)["media_rel"], media.relative_to(self.root).as_posix())

    def test_zero_exit_without_a_media_file_is_a_failure(self):
        path, detail = self.run_fake_download("Download skipped")
        self.assertIsNone(path)
        self.assertIn("no complete matching media", detail)

    def test_wrong_identity_and_unsafe_or_incomplete_outputs_are_rejected(self):
        valid = self.folder / "New__bbbbbbbbbbb.mp4"
        valid.write_bytes(b"video")
        empty = self.folder / "empty.mp4"
        empty.touch()
        partial = self.folder / "New__bbbbbbbbbbb.mp4.part"
        partial.write_bytes(b"part")
        fragment = self.folder / "New__bbbbbbbbbbb.f137.mp4"
        fragment.write_bytes(b"video-only fragment")
        outside = self.base / "outside.mp4"
        outside.write_bytes(b"outside")
        other = self.root / "playlists" / "Other" / "New.mp4"
        other.parent.mkdir(parents=True)
        other.write_bytes(b"other collection")
        for output in (self.output(valid, "aaaaaaaaaaa"), self.output(empty), self.output(partial),
                       self.output(fragment), self.output(outside), self.output(other),
                       config.DOWNLOAD_OUTPUT_PREFIX + "{invalid"):
            with self.subTest(output=output):
                self.assertIsNone(self.run_fake_download(output)[0])

    def test_fallback_finds_matching_id_but_rejects_format_fragments(self):
        fragment = self.folder / "New__bbbbbbbbbbb.f137.mp4"
        fragment.write_bytes(b"fragment")
        self.assertIsNone(self.run_fake_download("no output")[0])
        media = self.folder / "New__bbbbbbbbbbb.mkv"
        media.write_bytes(b"media")
        self.assertEqual(self.run_fake_download("already downloaded")[0], media)

    def test_download_retry_also_requires_a_verified_file(self):
        with patch.object(downloads, "build_retry_download_cmd", return_value=["fake", "--extractor-args", "test"]), patch.object(
            downloads.subprocess, "run", side_effect=[
                subprocess.CompletedProcess([], 1, stdout="Only images are available for download"),
                subprocess.CompletedProcess([], 0, stdout="skipped"),
            ]
        ):
            self.assertIsNone(downloads.try_download_video(self.video())[0])

    def test_download_preserves_nested_output_name_and_escapes_percent(self):
        info = self.write_video("100%__ccccccccccc", "ccccccccccc", self.folder / "nested")
        self.reindex()
        with patch.object(downloads, "build_retry_download_cmd", return_value=["fake"]) as build, patch.object(
            downloads.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, stdout="skipped")
        ):
            downloads.try_download_video(self.video(info))
        self.assertEqual(build.call_args.kwargs["output_template"], "nested/100%%__ccccccccccc.%(ext)s")

    def test_job_success_counts_only_files_linked_into_the_catalog(self):
        media = self.folder / "New__bbbbbbbbbbb.mp4"
        media.write_bytes(b"download")
        job = {"id": "download", "status": "queued", "results": [], "total": 1}
        jobs.download_jobs[job["id"]] = job
        with patch.object(downloads, "try_download_video", return_value=(media, "Verified")):
            jobs.run_download_job(job["id"], [self.original_id])
        self.assertEqual(job["ok"], 1)
        self.assertTrue(self.video()["media_rel"])
        with contextlib.closing(database.connect_db()) as con:
            self.assertEqual(con.execute("SELECT media_count FROM collections").fetchone()[0], 1)

    def test_job_does_not_report_success_if_catalog_linking_fails(self):
        media = self.folder / "New__bbbbbbbbbbb.mp4"
        media.write_bytes(b"download")
        job = {"id": "download", "status": "queued", "results": [], "total": 1}
        jobs.download_jobs[job["id"]] = job
        with patch.object(downloads, "try_download_video", return_value=(media, "Verified")), patch.object(
            downloads, "refresh_video_state", return_value=None
        ):
            jobs.run_download_job(job["id"], [self.original_id])
        self.assertEqual(job["failed"], 1)
        self.assertEqual(job.get("ok", 0), 0)
        self.assertIn("could not be linked", job["results"][0]["detail"])

    def test_successful_results_do_not_evict_failure_details(self):
        other = self.write_video("Other__aaaaaaaaaaa", "aaaaaaaaaaa", media=True)
        self.reindex()
        job = {"id": "batch", "status": "queued", "results": [], "total": 2}
        jobs.download_jobs[job["id"]] = job
        with patch.object(config, "DOWNLOAD_RESULT_HISTORY", 1), patch.object(
            downloads, "try_download_video", side_effect=[(None, "First download failed"),
                                                   (other.with_name("Other__aaaaaaaaaaa.mp4"), "Verified")]
        ):
            jobs.run_download_job(job["id"], [self.original_id, self.video(other)["id"]])
        snapshot = jobs.snapshot_download_job(job["id"])
        self.assertTrue(snapshot["results"][0]["ok"])
        self.assertEqual(snapshot["failures"][0]["detail"], "First download failed")

    def test_invalid_metadata_retains_previous_entry_and_persists_an_actionable_report(self):
        self.info.write_text("{broken")
        progress = []
        result = self.reindex(on_progress=progress.append)
        self.assertEqual(result["issue_count"], 1)
        self.assertEqual(self.video()["id"], self.original_id)
        self.assertTrue(result["issues"][0]["retained"])
        self.assertIn("run reindexing again", result["issues"][0]["action"])
        self.assertTrue(any(e.get("issue_count") == 1 for e in progress))
        page = page_routes.reindex_page(self.request())
        self.assertEqual(page.context["index_issue_count"], 1)
        self.assertIn(b"Previous catalog entry kept", page.body)
        self.assertIn(self.info.name.encode(), page.body)

    def test_new_invalid_metadata_is_reported_and_a_fixed_file_clears_the_report(self):
        broken = self.folder / "bad.info.json"
        broken.write_text("[]")
        result = self.reindex()
        self.assertEqual(result["issue_count"], 1)
        self.assertFalse(result["issues"][0]["retained"])
        self.assertIn("JSON object", result["issues"][0]["message"])
        broken.write_text(json.dumps({"id": "aaaaaaaaaaa", "duration": 10}))
        self.assertEqual(self.reindex()["issue_count"], 0)
        self.assertEqual(page_routes.reindex_page(self.request()).context["index_issue_count"], 0)

    def test_permission_failure_is_included_in_the_web_job_report(self):
        original = metadata.build_video_row
        def unreadable(*args, **kwargs):
            if kwargs["info_file"] == self.info:
                raise PermissionError("Read permission denied")
            return original(*args, **kwargs)
        job = {"id": "reindex", "status": "queued", "logs": [], "force": True}
        jobs.reindex_jobs[job["id"]] = job
        with patch.object(metadata, "build_video_row", side_effect=unreadable):
            jobs.run_reindex_job(job["id"])
        self.assertEqual(job["status"], "failed")
        self.assertEqual(job["issue_count"], 1)
        self.assertIn("permissions", job["issues"][0]["action"])

    def test_issue_names_are_escaped_when_rendered(self):
        (self.folder / "<script>.info.json").write_text("bad")
        self.reindex()
        page = page_routes.reindex_page(self.request())
        self.assertIn(b"&lt;script&gt;.info.json", page.body)
        self.assertNotIn(b"<script>.info.json", page.body)

    def test_registry_updates_roll_back_when_publication_fails(self):
        with contextlib.closing(database.connect_db()) as con:
            before = [tuple(r) for r in con.execute("SELECT * FROM video_identities")]
            con.execute("CREATE TRIGGER reject_catalog BEFORE INSERT ON collections BEGIN SELECT RAISE(ABORT, 'fail'); END")
            con.commit()
        self.write_video("A__aaaaaaaaaaa", "aaaaaaaaaaa")
        with self.assertRaises(sqlite3.IntegrityError):
            self.reindex()
        with contextlib.closing(database.connect_db()) as con:
            self.assertEqual(before, [tuple(r) for r in con.execute("SELECT * FROM video_identities")])


if __name__ == "__main__":
    unittest.main()
