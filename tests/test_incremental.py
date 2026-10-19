import contextlib
import io
import json
import os
import shutil
import sqlite3
from pathlib import Path
from unittest.mock import patch

from localtube import config, database, downloads, indexing, jobs, metadata
from localtube import media as media_files
from localtube.routes import api
from tests.helpers import CatalogTestCase


class IncrementalIndexTests(CatalogTestCase):
    def reindex(self, **kwargs):
        with contextlib.redirect_stderr(io.StringIO()):
            return indexing.reindex(emit_output=False, **kwargs)

    def change_metadata(self, name, **changes):
        info = self.infos[name]
        metadata = json.loads(info.read_text(encoding="utf-8"))
        metadata.update(changes)
        info.write_text(json.dumps(metadata, ensure_ascii=False), encoding="utf-8")
        return info

    def built_paths(self, build):
        return {call.kwargs["info_file"] for call in build.call_args_list}

    def collection(self, source, name):
        with contextlib.closing(database.connect_db()) as con:
            row = con.execute(
                "SELECT * FROM collections WHERE source_kind = ? AND name = ?", (source, name),
            ).fetchone()
        return dict(row) if row else None

    def issues(self):
        with contextlib.closing(database.connect_db()) as con:
            return [dict(row) for row in con.execute("SELECT * FROM index_issues ORDER BY path")]

    def test_unchanged_metadata_is_reused_with_stable_rows_and_titles(self):
        videos = {name: self.video(name) for name in self.infos}
        title = self.collection("channels", "Shared")["title"]

        with patch.object(metadata, "build_video_row", wraps=metadata.build_video_row) as build:
            result = self.reindex()

        build.assert_not_called()
        self.assertEqual(result["files_read"], 0)
        self.assertEqual(result["files_reused"], 6)
        self.assertEqual(result["files_removed"], 0)
        self.assertEqual({name: self.video(name) for name in self.infos}, videos)
        self.assertEqual(self.collection("channels", "Shared")["title"], title)

    def test_unchanged_scan_does_not_rewrite_video_rows(self):
        with contextlib.closing(database.connect_db()) as con:
            for operation in ("INSERT", "UPDATE", "DELETE"):
                con.execute(
                    f"CREATE TRIGGER reject_video_{operation.lower()} BEFORE {operation} ON videos "
                    "BEGIN SELECT RAISE(ABORT, 'Unexpected video write'); END"
                )
            con.commit()

        result = self.reindex()

        self.assertEqual(result["files_read"], 0)
        self.assertEqual(result["files_reused"], 6)

    def test_incremental_and_forced_scans_list_each_collection_directory_only_once(self):
        original_listdir = os.listdir
        expected = {
            self.root / "channels/Shared", self.root / "channels/Other",
            self.root / "playlists/Shared",
        }
        for force in (False, True):
            with self.subTest(force=force):
                with patch.object(media_files.os, "listdir", wraps=original_listdir) as listdir:
                    result = self.reindex(force=force)
                listed = [Path(call.args[0]) for call in listdir.call_args_list]
                self.assertEqual(set(listed), expected)
                self.assertEqual(len(listed), len(expected))
                self.assertEqual(result["files_reused"], 0 if force else 6)
                self.assertEqual(result["files_read"], 6 if force else 0)

    def test_unrelated_sidecars_do_not_invalidate_unchanged_metadata(self):
        folder = self.root / "channels/Shared"
        for name in ("unrelated.mp4", "unrelated.en.vtt", "unrelated.jpg", "notes.txt"):
            (folder / name).write_bytes(b"unrelated content")

        with patch.object(metadata, "build_video_row", wraps=metadata.build_video_row) as build:
            result = self.reindex()

        build.assert_not_called()
        self.assertEqual(result["files_reused"], 6)

    def test_force_rebuilds_every_metadata_file(self):
        with patch.object(metadata, "build_video_row", wraps=metadata.build_video_row) as build:
            result = self.reindex(force=True)

        self.assertEqual(build.call_count, 6)
        self.assertEqual(result["files_read"], 6)
        self.assertEqual(result["files_reused"], 0)

    def test_fresh_database_reads_all_metadata_before_reusing_it(self):
        with patch.object(config, "DB_PATH", self.base / "fresh.sqlite3"):
            with patch.object(metadata, "build_video_row", wraps=metadata.build_video_row) as build:
                result = self.reindex()
            self.assertEqual(build.call_count, 6)
            self.assertEqual(result["files_read"], 6)
            self.assertEqual(result["files_reused"], 0)
            with patch.object(metadata, "build_video_row", wraps=metadata.build_video_row) as build:
                result = self.reindex()
            build.assert_not_called()
            self.assertEqual(result["files_reused"], 6)

    def test_only_changed_and_new_metadata_are_read(self):
        self.change_metadata("alpha", title="Updated observation")
        added = self.write_video("new", "channels", "Other", "f" * 11, "New arrival")

        with patch.object(metadata, "build_video_row", wraps=metadata.build_video_row) as build:
            result = self.reindex()

        self.assertEqual(self.built_paths(build), {self.infos["alpha"], added})
        self.assertEqual(result["files_read"], 2)
        self.assertEqual(result["files_reused"], 5)
        self.assertEqual(self.video("alpha")["title"], "Updated observation")

    def test_incremental_catalog_matches_a_forced_rebuild_after_mixed_changes(self):
        self.change_metadata("beta", title="Changed entry", language="fr")
        self.write_video("new", "channels", "Other", "f" * 11, "Added entry", media_size=12)
        self.infos["gamma"].unlink()
        info = self.infos["alpha"]
        info.with_name(media_files.info_stem(info) + ".en.vtt").write_text("WEBVTT\n", encoding="utf-8")
        info.with_name(media_files.info_stem(info) + ".0.jpg").write_bytes(b"thumbnail")
        old_media = self.root / self.video("alpha")["media_rel"]
        old_media.rename(old_media.with_name("Renamed__aaaaaaaaaaa.mkv"))

        def catalog():
            with contextlib.closing(database.connect_db()) as con:
                return {
                    "videos": [dict(row) for row in con.execute("SELECT * FROM videos ORDER BY id")],
                    "collections": [dict(row) for row in con.execute(
                        "SELECT source_kind, name, rel_path, title, thumb_rel, item_count, "
                        "media_count, latest_mtime FROM collections ORDER BY rel_path"
                    )],
                }

        self.reindex()
        incremental = catalog()
        self.reindex(force=True)

        self.assertEqual(catalog(), incremental)

    def test_same_size_metadata_replacement_with_restored_mtime_is_detected(self):
        info = self.infos["beta"]
        original = info.stat()
        contents = info.read_text(encoding="utf-8")
        replacement = contents.replace("beta garden", "beta forest")
        self.assertEqual(len(contents), len(replacement))
        info.write_text(replacement, encoding="utf-8")
        os.utime(info, ns=(original.st_atime_ns, original.st_mtime_ns))

        with patch.object(metadata, "build_video_row", wraps=metadata.build_video_row) as build:
            self.reindex()

        self.assertEqual(self.built_paths(build), {info})
        self.assertEqual(self.video("beta")["title"], "beta forest")

    def test_subsecond_metadata_timestamp_changes_are_detected(self):
        info = self.infos["alpha"]
        original = info.stat()
        os.utime(info, ns=(original.st_atime_ns, original.st_mtime_ns + 1))

        with patch.object(metadata, "build_video_row", wraps=metadata.build_video_row) as build:
            self.reindex()

        self.assertEqual(self.built_paths(build), {info})

    def test_media_addition_replacement_and_removal_rebuild_only_its_entry(self):
        info = self.infos["beta"]
        media = info.with_name(media_files.info_stem(info) + ".mp4")
        for contents in (b"new media", b"replacement media", None):
            with self.subTest(contents=contents):
                if contents is None:
                    media.unlink()
                else:
                    media.write_bytes(contents)
                with patch.object(metadata, "build_video_row", wraps=metadata.build_video_row) as build:
                    self.reindex()
                self.assertEqual(self.built_paths(build), {info})
                self.assertEqual(bool(self.video("beta")["media_rel"]), contents is not None)
                if contents is not None:
                    self.assertEqual(self.video("beta")["filesize"], len(contents))

    def test_media_renamed_by_video_id_is_rediscovered(self):
        info = self.infos["alpha"]
        old_media = self.root / self.video("alpha")["media_rel"]
        renamed = old_media.with_name("New title__aaaaaaaaaaa.mkv")
        old_media.rename(renamed)

        with patch.object(metadata, "build_video_row", wraps=metadata.build_video_row) as build:
            self.reindex()

        self.assertEqual(self.built_paths(build), {info})
        self.assertEqual(self.video("alpha")["media_rel"], renamed.relative_to(self.root).as_posix())

    def test_case_insensitive_exact_media_addition_invalidates_cached_missing_entry(self):
        info = self.root / "channels/Other/lowercase.info.json"
        info.write_text(json.dumps({"title": "Case insensitive media", "duration": 10}), encoding="utf-8")
        self.infos["lowercase"] = info
        self.reindex()
        self.assertIsNone(self.video("lowercase")["media_rel"])
        media = info.with_name("LOWERCASE.MP4")
        media.write_bytes(b"downloaded media")

        with patch.object(metadata, "build_video_row", wraps=metadata.build_video_row) as build:
            self.reindex()

        self.assertEqual(self.built_paths(build), {info})
        self.assertEqual(self.video("lowercase")["media_rel"], media.relative_to(self.root).as_posix())

    def test_nested_metadata_detects_matching_media_added_to_collection_root(self):
        info = self.write_video("nested", "channels", "Other/nested", "f" * 11, "Nested")
        self.reindex()
        media = self.root / "channels/Other/New title__fffffffffff.mp4"
        media.write_bytes(b"nested media")

        with patch.object(metadata, "build_video_row", wraps=metadata.build_video_row) as build:
            self.reindex()

        self.assertEqual(self.built_paths(build), {info})
        self.assertEqual(self.video("nested")["media_rel"], media.relative_to(self.root).as_posix())

    def test_subtitle_addition_and_removal_rebuild_only_its_entry(self):
        info = self.infos["alpha"]
        subtitle = info.with_name(media_files.info_stem(info) + ".en.vtt")
        for present in (True, False):
            with self.subTest(present=present):
                if present:
                    subtitle.write_text("WEBVTT\n\n00:00.000 --> 00:01.000\nHello\n", encoding="utf-8")
                else:
                    subtitle.unlink()
                with patch.object(metadata, "build_video_row", wraps=metadata.build_video_row) as build:
                    self.reindex()
                self.assertEqual(self.built_paths(build), {info})
                self.assertEqual(bool(self.video("alpha")["has_subtitles"]), present)

    def test_dangling_subtitle_symlink_is_ignored_and_does_not_prevent_reuse(self):
        info = self.infos["alpha"]
        subtitle = info.with_name(media_files.info_stem(info) + ".en.vtt")
        subtitle.symlink_to(self.base / "missing-subtitle.vtt")

        self.reindex()
        with patch.object(metadata, "build_video_row", wraps=metadata.build_video_row) as build:
            result = self.reindex()

        build.assert_not_called()
        self.assertEqual(result["files_reused"], 6)
        self.assertFalse(self.video("alpha")["has_subtitles"])

    def test_thumbnail_replacement_updates_selection_only_for_its_entry(self):
        info = self.infos["alpha"]
        small = info.with_name(media_files.info_stem(info) + ".0.jpg")
        large = info.with_name(media_files.info_stem(info) + ".1.jpg")
        small.write_bytes(b"s" * 20)
        large.write_bytes(b"l" * 60)
        self.reindex()
        self.assertEqual(self.video("alpha")["thumb_rel"], large.relative_to(self.root).as_posix())
        small.write_bytes(b"s" * 80)

        with patch.object(metadata, "build_video_row", wraps=metadata.build_video_row) as build:
            self.reindex()

        self.assertEqual(self.built_paths(build), {info})
        self.assertEqual(self.video("alpha")["thumb_rel"], small.relative_to(self.root).as_posix())

    def test_deleted_metadata_is_removed_and_returning_file_reclaims_its_link(self):
        info = self.infos["alpha"]
        original_id = self.video("alpha")["id"]
        contents = info.read_bytes()
        info.unlink()

        with patch.object(metadata, "build_video_row", wraps=metadata.build_video_row) as build:
            result = self.reindex()

        build.assert_not_called()
        self.assertEqual(result["files_removed"], 1)
        with contextlib.closing(database.connect_db()) as con:
            self.assertIsNone(con.execute("SELECT id FROM videos WHERE id = ?", (original_id,)).fetchone())
        info.write_bytes(contents)
        self.reindex()
        self.assertEqual(self.video("alpha")["id"], original_id)

    def test_removed_collection_clears_its_rows_cache_and_issues_only(self):
        original_playlist = self.video("delta")
        self.infos["alpha"].write_text("{invalid", encoding="utf-8")
        self.reindex()
        self.assertEqual(len(self.issues()), 1)
        shutil.rmtree(self.root / "channels/Shared")

        with patch.object(metadata, "build_video_row", wraps=metadata.build_video_row) as build:
            result = self.reindex()

        build.assert_not_called()
        self.assertEqual(result["files_removed"], 3)
        self.assertIsNone(self.collection("channels", "Shared"))
        self.assertEqual(self.video("delta"), original_playlist)
        self.assertEqual(self.issues(), [])
        with contextlib.closing(database.connect_db()) as con:
            self.assertEqual(con.execute(
                "SELECT COUNT(*) FROM index_file_state WHERE info_rel LIKE 'channels/Shared/%'",
            ).fetchone()[0], 0)

    def test_invalid_metadata_is_retried_and_repair_clears_its_issue(self):
        info = self.infos["alpha"]
        contents = info.read_bytes()
        original_id = self.video("alpha")["id"]
        info.write_text("{invalid", encoding="utf-8")
        for attempt in range(2):
            with self.subTest(attempt=attempt):
                with patch.object(metadata, "build_video_row", wraps=metadata.build_video_row) as build:
                    result = self.reindex()
                self.assertEqual(self.built_paths(build), {info})
                self.assertEqual(result["issue_count"], 1)
                self.assertEqual(self.video("alpha")["id"], original_id)
                self.assertEqual(len(self.issues()), 1)
        info.write_bytes(contents)
        self.assertEqual(self.reindex()["issue_count"], 0)
        self.assertEqual(self.issues(), [])

    def test_new_invalid_metadata_is_retried_until_repaired(self):
        info = self.root / "channels/Other/invalid.info.json"
        info.write_text("[]", encoding="utf-8")
        for attempt in range(2):
            with self.subTest(attempt=attempt):
                with patch.object(metadata, "build_video_row", wraps=metadata.build_video_row) as build:
                    result = self.reindex()
                self.assertEqual(self.built_paths(build), {info})
                self.assertEqual(result["issue_count"], 1)
                self.assertFalse(self.issues()[0]["retained"])
        info.write_text(json.dumps({"id": "f" * 11, "duration": 10}), encoding="utf-8")
        self.assertEqual(self.reindex()["issue_count"], 0)
        self.assertEqual(self.issues(), [])

    def test_targeted_update_preserves_other_collections_and_their_issues(self):
        self.infos["gamma"].write_text("{invalid", encoding="utf-8")
        self.reindex()
        previous_gamma = self.video("gamma")
        other_collection = self.collection("channels", "Other")
        previous_issues = self.issues()
        previous_delta = self.video("delta")
        self.change_metadata("alpha", title="Targeted update")
        self.change_metadata("delta", title="Pending playlist change")

        with patch.object(metadata, "build_video_row", wraps=metadata.build_video_row) as build:
            self.reindex(source_kind="channels", collection_name="Shared")

        self.assertEqual(self.built_paths(build), {self.infos["alpha"]})
        self.assertEqual(self.video("alpha")["title"], "Targeted update")
        self.assertEqual(self.video("gamma"), previous_gamma)
        self.assertEqual(self.collection("channels", "Other"), other_collection)
        self.assertEqual(self.video("delta"), previous_delta)
        self.assertEqual(self.issues(), previous_issues)

    def test_forced_targeted_update_reads_only_the_selected_collection(self):
        folder = self.root / "channels/Shared"
        expected = set(folder.glob("*.info.json"))

        with patch.object(metadata, "build_video_row", wraps=metadata.build_video_row) as build:
            result = self.reindex(force=True, source_kind="channels", collection_name="Shared")

        self.assertEqual(self.built_paths(build), expected)
        self.assertEqual(result["files_read"], 3)
        self.assertEqual(self.video("gamma")["title"], "Gamma orbit")

    def test_targeted_update_does_not_walk_other_collections(self):
        original_iter = media_files.iter_info_files
        selected = self.root / "channels/Shared"

        def selected_only(collection_dir):
            self.assertEqual(collection_dir, selected)
            return original_iter(collection_dir)

        with patch.object(media_files, "iter_info_files", side_effect=selected_only) as walk:
            result = self.reindex(source_kind="channels", collection_name="Shared")

        walk.assert_called_once_with(selected)
        self.assertEqual(result["collections_total"], 1)
        self.assertEqual(result["files_reused"], 3)

    def test_playlist_target_keeps_its_source_and_updates_only_that_collection(self):
        self.change_metadata("delta", title="Updated playlist entry")
        original = self.video("alpha")

        with patch.object(metadata, "build_video_row", wraps=metadata.build_video_row) as build:
            self.reindex(source_kind="playlists", collection_name="Shared")

        self.assertEqual(self.built_paths(build), {self.infos["delta"]})
        self.assertEqual(self.video("delta")["title"], "Updated playlist entry")
        self.assertEqual(self.video("alpha"), original)

    def test_web_job_forwards_full_mode_and_collection_scope(self):
        with patch.object(jobs.threading, "Thread"):
            response = api.reindex_start(source="playlists", collection_name="Shared", full=True)
        job_id = response["job_id"]
        with patch.object(indexing, "reindex", return_value={
            "files_read": 2, "files_reused": 0, "files_removed": 1,
        }) as reindex:
            jobs.run_reindex_job(job_id)

        self.assertTrue(reindex.call_args.kwargs["force"])
        self.assertEqual(reindex.call_args.kwargs["source_kind"], "playlists")
        self.assertEqual(reindex.call_args.kwargs["collection_name"], "Shared")
        job = api.reindex_job_status(job_id)
        self.assertEqual(job["status"], "completed")
        self.assertEqual((job["files_read"], job["files_reused"], job["files_removed"]), (2, 0, 1))

    def test_web_api_rejects_unknown_collection_without_queuing_a_worker(self):
        with patch.object(jobs.threading, "Thread") as thread:
            self.assert_http_error(400, api.reindex_start, source="channels", collection_name="Missing")
            self.assert_http_error(400, api.reindex_start, source="channels", collection_name="../Other")
        thread.assert_not_called()
        self.assertEqual(jobs.reindex_jobs, {})

    def test_invalid_or_unknown_target_is_rejected_without_catalog_changes(self):
        original = {name: self.video(name) for name in self.infos}
        for source, name in (("unknown", "Shared"), ("channels", "Missing"),
                             ("channels", "../Other"), ("channels", "Shared/nested"),
                             ("channels", "/tmp"), ("channels", ".."),
                             ("channels", ""), ("", "Shared")):
            with self.subTest(source=source, name=name):
                with self.assertRaises((ValueError, RuntimeError)):
                    self.reindex(source_kind=source, collection_name=name)
                self.assertEqual({key: self.video(key) for key in self.infos}, original)

    def test_cache_is_invalidated_when_indexing_settings_change(self):
        with patch.object(config, "INCLUDE_CONFLICTS", True), patch.object(
            metadata, "build_video_row", wraps=metadata.build_video_row,
        ) as build:
            result = self.reindex()
        self.assertEqual(build.call_count, 6)
        self.assertEqual(result["files_reused"], 0)

    def test_thumbnail_limit_changes_invalidate_cached_selection(self):
        info = self.infos["alpha"]
        small = info.with_name(media_files.info_stem(info) + ".0.jpg")
        large = info.with_name(media_files.info_stem(info) + ".1.jpg")
        small.write_bytes(b"s" * 20)
        large.write_bytes(b"l" * 60)
        self.reindex()
        with patch.object(config, "MAX_THUMB_BYTES", 40), patch.object(
            metadata, "build_video_row", wraps=metadata.build_video_row,
        ) as build:
            self.reindex()
        self.assertIn(info, self.built_paths(build))
        self.assertEqual(self.video("alpha")["thumb_rel"], small.relative_to(self.root).as_posix())

    def test_root_change_does_not_reuse_the_previous_library_cache(self):
        other_root = self.base / "other-media"
        shutil.copytree(self.root, other_root, copy_function=shutil.copy2)
        with patch.object(config, "ROOT", other_root), patch.object(
            metadata, "build_video_row", wraps=metadata.build_video_row,
        ) as build:
            result = self.reindex()
        self.assertEqual(build.call_count, 6)
        self.assertEqual(result["files_reused"], 0)

    def test_failed_publication_preserves_cache_and_retries_changed_metadata(self):
        original = self.video("alpha")
        self.change_metadata("alpha", title="Retry after rollback")
        with contextlib.closing(database.connect_db()) as con:
            con.execute(
                "CREATE TRIGGER reject_incremental BEFORE UPDATE ON videos "
                "BEGIN SELECT RAISE(ABORT, 'Publication rejected'); END"
            )
            con.commit()
        with self.assertRaisesRegex(sqlite3.IntegrityError, "Publication rejected"):
            self.reindex()
        self.assertEqual(self.video("alpha"), original)
        with contextlib.closing(database.connect_db()) as con:
            con.execute("DROP TRIGGER reject_incremental")
            con.commit()

        with patch.object(metadata, "build_video_row", wraps=metadata.build_video_row) as build:
            result = self.reindex()

        self.assertEqual(self.built_paths(build), {self.infos["alpha"]})
        self.assertEqual(result["files_reused"], 5)
        self.assertEqual(self.video("alpha")["title"], "Retry after rollback")

    def test_scoped_publication_preserves_a_download_completed_during_the_scan(self):
        original = self.video("alpha")
        downloaded = self.video("delta")
        info = self.infos["delta"]
        media = info.with_name(media_files.info_stem(info) + ".mp4")
        media.write_bytes(b"download completed during indexing")
        self.change_metadata("alpha", title="Pending scoped change")
        refreshed = []

        def progress(event):
            if event.get("phase") == "publishing":
                with contextlib.closing(database.connect_db()) as con:
                    with con:
                        downloads.refresh_video_state(con, downloaded, media)
                    refreshed.append(con.execute(
                        "SELECT media_rel FROM videos WHERE id = ?", (downloaded["id"],),
                    ).fetchone()[0])

        with self.assertRaisesRegex(RuntimeError, "catalog.*changed"):
            self.reindex(source_kind="channels", collection_name="Shared", on_progress=progress)

        expected = media.relative_to(self.root).as_posix()
        self.assertEqual(refreshed, [expected])
        self.assertEqual(self.video("delta")["media_rel"], expected)
        self.assertEqual(self.video("alpha"), original)

    def test_failed_scan_preserves_cache_and_retries_changed_metadata(self):
        original = self.video("alpha")
        self.change_metadata("alpha", title="Retry after scan failure")
        original_scan = indexing.scan_collection

        def fail_other_collection(*args, **kwargs):
            if kwargs["collection_dir"].name == "Shared" and kwargs["source_kind"] == "channels":
                raise OSError("Media disconnected")
            return original_scan(*args, **kwargs)

        with patch.object(indexing, "scan_collection", side_effect=fail_other_collection):
            with self.assertRaisesRegex(OSError, "Media disconnected"):
                self.reindex()
        self.assertEqual(self.video("alpha"), original)
        with patch.object(metadata, "build_video_row", wraps=metadata.build_video_row) as build:
            self.reindex()
        self.assertEqual(self.built_paths(build), {self.infos["alpha"]})
        self.assertEqual(self.video("alpha")["title"], "Retry after scan failure")

    def test_metadata_changed_during_read_aborts_without_publishing_or_caching_it(self):
        original = self.video("alpha")
        self.change_metadata("alpha", title="Before concurrent replacement")
        original_build = metadata.build_video_row

        def replace_after_read(*args, **kwargs):
            result = original_build(*args, **kwargs)
            if kwargs["info_file"] == self.infos["alpha"]:
                self.change_metadata("alpha", title="After concurrent replacement")
            return result

        with patch.object(metadata, "build_video_row", side_effect=replace_after_read):
            with self.assertRaisesRegex(OSError, "changed while reading"):
                self.reindex()
        self.assertEqual(self.video("alpha"), original)

        with patch.object(metadata, "build_video_row", wraps=metadata.build_video_row) as build:
            self.reindex()
        self.assertEqual(self.built_paths(build), {self.infos["alpha"]})
        self.assertEqual(self.video("alpha")["title"], "After concurrent replacement")

    def test_media_changed_during_read_aborts_and_is_retried(self):
        original = self.video("alpha")
        media = self.root / original["media_rel"]
        self.change_metadata("alpha", title="Changed media dependency")
        original_build = metadata.build_video_row
        contents = b"replacement media with a different size"

        def replace_after_read(*args, **kwargs):
            result = original_build(*args, **kwargs)
            if kwargs["info_file"] == self.infos["alpha"]:
                media.write_bytes(contents)
            return result

        with patch.object(metadata, "build_video_row", side_effect=replace_after_read):
            with self.assertRaisesRegex(OSError, "changed while reading"):
                self.reindex()
        self.assertEqual(self.video("alpha"), original)

        with patch.object(metadata, "build_video_row", wraps=metadata.build_video_row) as build:
            self.reindex()
        self.assertEqual(self.built_paths(build), {self.infos["alpha"]})
        self.assertEqual(self.video("alpha")["filesize"], len(contents))

    def test_subtitle_added_during_read_aborts_and_is_retried(self):
        original = self.video("alpha")
        info = self.infos["alpha"]
        subtitle = info.with_name(media_files.info_stem(info) + ".en.vtt")
        self.change_metadata("alpha", title="New subtitle dependency")
        original_build = metadata.build_video_row

        def add_after_read(*args, **kwargs):
            result = original_build(*args, **kwargs)
            if kwargs["info_file"] == info:
                subtitle.write_text("WEBVTT\n", encoding="utf-8")
            return result

        with patch.object(metadata, "build_video_row", side_effect=add_after_read):
            with self.assertRaisesRegex(OSError, "changed while reading"):
                self.reindex()
        self.assertEqual(self.video("alpha"), original)

        with patch.object(metadata, "build_video_row", wraps=metadata.build_video_row) as build:
            self.reindex()
        self.assertEqual(self.built_paths(build), {info})
        self.assertTrue(self.video("alpha")["has_subtitles"])
