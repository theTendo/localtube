import contextlib
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from localtube import config, database, indexing, jobs, metadata
from localtube import media as media_files


class ReindexTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="localtube-test-")
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name)
        self.root = self.base / "media"
        self.root.mkdir()
        self.db_path = self.base / "catalog.sqlite3"
        for name, value in (
            ("ROOT", self.root),
            ("DB_PATH", self.db_path),
            ("INCLUDE_CONFLICTS", False),
        ):
            setting = patch.object(config, name, value)
            setting.start()
            self.addCleanup(setting.stop)
        self.write_video("channels", "A", "original__aaaaaaaaaaa", "Original")
        self.write_video("channels", "B", "second__bbbbbbbbbbb", "Second")
        indexing.reindex(emit_output=False)
        self.original = self.catalog()

    def write_video(self, source, collection, stem, title):
        folder = self.root / source / collection
        folder.mkdir(parents=True, exist_ok=True)
        info = folder / f"{stem}.info.json"
        info.write_text(
            json.dumps({"id": stem[-11:], "title": title, "duration": 10}),
            encoding="utf-8",
        )
        info.with_name(f"{stem}.mp4").write_bytes(b"local media")
        return info

    def catalog(self, con=None):
        if con is None:
            with contextlib.closing(database.connect_db()) as connection:
                return self.catalog(connection)
        return {
            table: [tuple(row) for row in con.execute(f"SELECT * FROM {table} ORDER BY 1")]
            for table in ("videos", "collections", "sqlite_sequence")
        }

    def assert_catalog_preserved(self):
        self.assertEqual(self.catalog(), self.original)
        self.assertEqual(list(self.base.glob(".localtube-reindex-*")), [])

    def test_catalog_stays_available_until_successful_publication(self):
        self.write_video("channels", "A", "new__ccccccccccc", "New")
        observations = []
        phases = []

        def progress(event):
            phases.append(event.get("phase"))
            if event.get("status") == "running":
                observations.append(self.catalog())

        result = indexing.reindex(on_progress=progress, emit_output=False)

        self.assertTrue(observations)
        self.assertTrue(all(catalog == self.original for catalog in observations))
        self.assertIn("publishing", phases)
        self.assertEqual(phases[-1], "done")
        self.assertEqual(result["total_items"], 3)
        self.assertEqual(result["total_media"], 3)
        self.assertEqual(result["collections_done"], 2)
        with contextlib.closing(database.connect_db()) as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM videos").fetchone()[0], 3)
            self.assertEqual(
                con.execute("SELECT SUM(item_count) FROM collections").fetchone()[0], 3
            )
            self.assertEqual(con.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        self.assertEqual(list(self.base.glob(".localtube-reindex-*")), [])

    def test_scan_failure_preserves_the_whole_previous_catalog(self):
        original_scan = indexing.scan_collection
        scanned = []

        def scan(*args, **kwargs):
            scanned.append(kwargs["collection_dir"].name)
            if scanned[-1] == "B":
                raise OSError("Media disk disconnected")
            return original_scan(*args, **kwargs)

        self.write_video("channels", "A", "new__ccccccccccc", "New")
        with patch.object(indexing, "scan_collection", side_effect=scan):
            with self.assertRaisesRegex(OSError, "disconnected"):
                indexing.reindex(emit_output=False)

        self.assertEqual(scanned, ["A", "B"])
        self.assert_catalog_preserved()

    def test_publication_failure_rolls_back_both_tables_and_sequences(self):
        self.write_video("channels", "A", "new__ccccccccccc", "New")
        with contextlib.closing(database.connect_db()) as con:
            con.execute(
                "CREATE TRIGGER fail_publication BEFORE INSERT ON collections "
                "BEGIN SELECT RAISE(ABORT, 'Publication failed'); END"
            )
            con.commit()

        with self.assertRaisesRegex(sqlite3.IntegrityError, "Publication failed"):
            indexing.reindex(emit_output=False)

        self.assert_catalog_preserved()

    def test_readers_with_an_open_snapshot_can_finish_after_publication(self):
        self.write_video("channels", "A", "new__ccccccccccc", "New")
        with contextlib.closing(database.connect_db()) as reader:
            reader.execute("BEGIN")
            self.assertEqual(self.catalog(reader), self.original)

            indexing.reindex(emit_output=False)

            self.assertEqual(self.catalog(reader), self.original)
            self.assertNotEqual(self.catalog(), self.original)
            reader.commit()
            self.assertEqual(self.catalog(reader), self.catalog())

    def test_live_database_is_writable_during_the_scan(self):
        original_scan = indexing.scan_collection
        writes = []

        def scan(*args, **kwargs):
            with contextlib.closing(database.connect_db()) as con:
                with con:
                    con.execute("UPDATE videos SET view_count = 123 WHERE id = 1")
                writes.append(con.execute("SELECT view_count FROM videos WHERE id = 1").fetchone()[0])
            return original_scan(*args, **kwargs)

        with patch.object(indexing, "scan_collection", side_effect=scan):
            indexing.reindex(emit_output=False)

        self.assertEqual(writes, [123, 123])

    def test_missing_root_preserves_catalog(self):
        shutil.rmtree(self.root)

        with self.assertRaises(FileNotFoundError):
            indexing.reindex(emit_output=False)

        self.assert_catalog_preserved()

    def test_root_without_media_folders_preserves_catalog(self):
        shutil.rmtree(self.root / "channels")

        with self.assertRaisesRegex(RuntimeError, "No channels/ or playlists/"):
            indexing.reindex(emit_output=False)

        self.assert_catalog_preserved()

    def test_root_must_be_a_directory(self):
        shutil.rmtree(self.root)
        self.root.write_text("Not a media folder", encoding="utf-8")

        with self.assertRaisesRegex(RuntimeError, "not a directory"):
            indexing.reindex(emit_output=False)

        self.assert_catalog_preserved()

    def test_missing_previously_indexed_source_preserves_catalog(self):
        self.write_video("playlists", "Playlist", "third__ccccccccccc", "Third")
        indexing.reindex(emit_output=False)
        self.original = self.catalog()
        shutil.rmtree(self.root / "playlists")

        with self.assertRaisesRegex(RuntimeError, "Previously indexed media folders are missing"):
            indexing.reindex(emit_output=False)

        self.assert_catalog_preserved()

    def test_empty_scan_does_not_replace_existing_catalog(self):
        for info in self.root.rglob("*.info.json"):
            info.unlink()

        with self.assertRaisesRegex(RuntimeError, "scan found no readable metadata"):
            indexing.reindex(emit_output=False)

        self.assert_catalog_preserved()

    def test_source_disappearing_before_publication_preserves_catalog(self):
        def progress(event):
            if event.get("phase") == "publishing":
                (self.root / "channels").rename(self.base / "disconnected")

        with self.assertRaisesRegex(RuntimeError, "directory is unavailable"):
            indexing.reindex(on_progress=progress, emit_output=False)

        self.assert_catalog_preserved()

    def test_replaced_source_directory_preserves_catalog(self):
        def progress(event):
            if event.get("phase") == "publishing":
                source = self.root / "channels"
                source.rename(self.base / "disconnected")
                source.mkdir()

        with self.assertRaisesRegex(RuntimeError, "directory changed"):
            indexing.reindex(on_progress=progress, emit_output=False)

        self.assert_catalog_preserved()

    def test_unreadable_nested_directory_aborts_the_scan(self):
        blocked = self.root / "channels" / "B" / "nested"
        blocked.mkdir()
        original_scandir = os.scandir

        def scandir(path):
            if not isinstance(path, int) and Path(path) == blocked:
                raise PermissionError("Nested folder is unreadable")
            return original_scandir(path)

        with patch.object(media_files.os, "scandir", side_effect=scandir):
            with self.assertRaisesRegex(PermissionError, "unreadable"):
                indexing.reindex(emit_output=False)

        self.assert_catalog_preserved()

    def test_unreadable_metadata_aborts_the_scan(self):
        original_build = metadata.build_video_row

        def build(*args, **kwargs):
            if kwargs["collection_name"] == "B":
                raise PermissionError("Metadata is unreadable")
            return original_build(*args, **kwargs)

        with patch.object(metadata, "build_video_row", side_effect=build):
            with self.assertRaisesRegex(PermissionError, "unreadable"):
                indexing.reindex(emit_output=False, force=True)

        self.assert_catalog_preserved()

    def test_unreadable_collection_listing_aborts_the_scan(self):
        original_listdir = os.listdir

        def listdir(path):
            if Path(path) == self.root / "channels" / "B":
                raise PermissionError("Collection listing is unreadable")
            return original_listdir(path)

        with patch.object(media_files.os, "listdir", side_effect=listdir):
            with self.assertRaisesRegex(PermissionError, "unreadable"):
                indexing.reindex(emit_output=False)

        self.assert_catalog_preserved()

    def test_web_job_reports_failure_and_preserves_catalog(self):
        job = {"id": "failed-job", "status": "queued", "logs": []}
        with patch.object(jobs, "reindex_jobs", {job["id"]: job}), patch.object(
            jobs, "reindex_active_job_id", job["id"]
        ), patch.object(indexing, "scan_collection", side_effect=OSError("Disk disconnected")):
            jobs.run_reindex_job(job["id"])
            snapshot = jobs.snapshot_reindex_job(job["id"])
            self.assertEqual(snapshot["status"], "failed")
            self.assertIn("disconnected", snapshot["error"])
            self.assertIsNone(jobs.reindex_active_job_id)

        self.assert_catalog_preserved()

    def test_web_job_reports_completion_after_publication(self):
        self.write_video("channels", "A", "new__ccccccccccc", "New")
        job = {"id": "completed-job", "status": "queued", "logs": []}
        with patch.object(jobs, "reindex_jobs", {job["id"]: job}), patch.object(
            jobs, "reindex_active_job_id", job["id"]
        ):
            jobs.run_reindex_job(job["id"])
            snapshot = jobs.snapshot_reindex_job(job["id"])
            self.assertEqual(snapshot["status"], "completed")
            self.assertEqual(snapshot["total_items"], 3)
            self.assertIsNone(jobs.reindex_active_job_id)

        self.assertNotEqual(self.catalog(), self.original)
        self.assertEqual(list(self.base.glob(".localtube-reindex-*")), [])

    def test_first_index_can_be_empty_with_a_valid_source_folder(self):
        empty_root = self.base / "empty"
        (empty_root / "playlists").mkdir(parents=True)
        with patch.object(config, "ROOT", empty_root), patch.object(
            config, "DB_PATH", self.base / "new.sqlite3"
        ):
            result = indexing.reindex(emit_output=False)
            self.assertEqual(result["total_info"], 0)
            self.assertEqual(result["collections_total"], 0)

        self.assert_catalog_preserved()

    def test_nested_and_conflict_files_keep_their_existing_behavior(self):
        folder = self.root / "channels" / "A" / "nested"
        folder.mkdir()
        (folder / "normal.info.json").write_text("{}", encoding="utf-8")
        (folder / "normal.info.json.CONFLICT_copy").write_text("{}", encoding="utf-8")
        (folder / "CONFLICT_from_copy.info.json").write_text("{}", encoding="utf-8")
        normal = set(media_files.iter_info_files(folder.parent))
        self.assertIn(folder / "normal.info.json", normal)
        self.assertNotIn(folder / "CONFLICT_from_copy.info.json", normal)
        self.assertNotIn(folder / "normal.info.json.CONFLICT_copy", normal)

        with patch.object(config, "INCLUDE_CONFLICTS", True):
            conflicts = set(media_files.iter_info_files(folder.parent))
        self.assertEqual(len(conflicts - normal), 2)


if __name__ == "__main__":
    unittest.main()
