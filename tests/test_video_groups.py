import contextlib
from unittest.mock import patch

from localtube import catalog, database, downloads, jobs
from localtube.routes import api
from localtube.routes import pages as page_routes
from tests.helpers import CatalogTestCase
from video_filters import VideoFilters


class VideoGroupingTests(CatalogTestCase):
    def setUp(self):
        super().setUp()
        self.write_video("alpha_copy", "channels", "Shared", "a" * 11,
                         "Older alpha title", mtime=9000, description="Old metadata wording")
        self.write_video("alpha_playlist", "playlists", "Archive", "a" * 11,
                         "Playlist alpha title", mtime=8000)
        self.write_video("delta_copy", "playlists", "Shared", "d" * 11,
                         "Delta metadata copy", mtime=7000)
        self.reindex()
        # Existing catalogs may still mark renamed or cross-collection copies missing.
        with contextlib.closing(database.connect_db()) as con:
            con.execute("UPDATE videos SET media_rel=NULL, filesize=999999, width=640, height=360, "
                        "has_subtitles=0, language='es' WHERE info_rel IN (?, ?)", (
                            self.relative_info("alpha_copy"), self.relative_info("alpha_playlist"),
                        ))
            con.execute("UPDATE videos SET width=1920, height=1080, language='en', has_subtitles=1 "
                        "WHERE info_rel=?", (self.relative_info("alpha"),))
            con.commit()

    def relative_info(self, name):
        return self.infos[name].relative_to(self.root).as_posix()

    def test_same_collection_shows_one_copy_and_prefers_its_own_media(self):
        rows, total, _, _ = self.fetch(source_kind="channels", collection_name="Shared", items="all")
        self.assertEqual(total, 2)
        alpha = next(row for row in rows if row["youtube_id"] == "a" * 11)
        self.assertEqual(alpha["id"], self.video("alpha")["id"])
        self.assertEqual(alpha["media_rel"], self.video("alpha")["media_rel"])

    def test_home_groups_across_collections_but_keeps_membership_in_each(self):
        rows, total, _, _ = self.fetch(items="all")
        self.assertEqual(total, 5)
        self.assertEqual(len({row["youtube_id"] for row in rows}), total)
        rows, total, _, _ = self.fetch(source_kind="playlists", collection_name="Archive", items="all")
        self.assertEqual(total, 1)
        self.assertEqual(rows[0]["collection_name"], "Archive")
        self.assertEqual(rows[0]["media_rel"], self.video("alpha")["media_rel"])

    def test_search_can_find_older_metadata_and_still_play_the_existing_file(self):
        rows, total, _, _ = self.fetch(q="Old metadata wording", items="all")
        self.assertEqual(total, 1)
        self.assertEqual(rows[0]["id"], self.video("alpha_copy")["id"])
        self.assertEqual(rows[0]["media_rel"], self.video("alpha")["media_rel"])

    def test_missing_results_and_bulk_selection_exclude_available_copies_everywhere(self):
        with contextlib.closing(database.connect_db()) as con:
            for filters in ({}, {"source_kind": "playlists"}, {"collection_name": "Archive"}):
                with self.subTest(filters=filters):
                    rows, total, _, _ = catalog.fetch_video_page(con, media="missing", items="all", **filters)
                    ids = catalog.select_matching_video_ids(con, media="missing", **filters)
                    self.assertEqual(catalog.count_matching_videos(con, media="missing", **filters), total)
                    self.assertEqual(set(ids), {row["id"] for row in rows})
                    self.assertTrue(all(row["youtube_id"] != "a" * 11 for row in rows))
                    self.assertEqual(len({row["youtube_id"] for row in rows}), total)
            rows, total, _, _ = catalog.fetch_video_page(con, media="missing", items="all")
            self.assertEqual(total, 2)
            self.assertEqual({row["youtube_id"] for row in rows}, {"b" * 11, "d" * 11})

    def test_collection_headers_counts_and_collection_cards_use_grouped_totals(self):
        page = page_routes.collection_view(self.request(), "channels", "Shared", items="all")
        self.assertEqual((page.context["collection"]["item_count"],
                          page.context["collection"]["media_count"]), (2, 1))
        page = page_routes.collection_view(self.request(), "playlists", "Archive", items="all")
        self.assertEqual((page.context["total"], page.context["missing_total"]), (1, 0))
        self.assertEqual(page.context["collection"]["media_count"], 1)
        cards = page_routes.collections_page(self.request()).context["collections"]
        shared = next(row for row in cards if row["source_kind"] == "playlists" and row["name"] == "Shared")
        self.assertEqual((shared["item_count"], shared["media_count"]), (2, 1))

    def test_library_statistics_count_distinct_videos(self):
        with contextlib.closing(database.connect_db()) as con:
            self.assertEqual(catalog.get_stats(con), {"videos": 5, "media": 3, "channels": 2, "playlists": 2})

    def test_old_watch_links_keep_metadata_and_use_the_available_media(self):
        original = self.video("alpha")
        copy = self.video("alpha_playlist")
        page = page_routes.watch(self.request(), copy["id"])
        self.assertEqual(page.context["video"]["id"], copy["id"])
        self.assertEqual(page.context["video"]["info_rel"], copy["info_rel"])
        self.assertEqual(page.context["video"]["media_rel"], original["media_rel"])
        self.assertEqual({(row["source_kind"], row["collection_name"]) for row in page.context["video_collections"]},
                         {("channels", "Shared"), ("playlists", "Archive")})
        self.assertNotIn(b"Try download media", page.body)
        self.assertIn(b"In collections:", page.body)

    def test_borrowed_media_uses_subtitles_from_the_playable_copy(self):
        original = self.video("alpha")
        subtitle = self.infos["alpha"].with_name(original["basename"] + ".en.vtt")
        subtitle.write_text("WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nHello\n", encoding="utf-8")
        page = page_routes.watch(self.request(), self.video("alpha_playlist")["id"])
        self.assertEqual([row["rel"] for row in page.context["subtitles"]],
                         [subtitle.relative_to(self.root).as_posix()])
        self.assertIn(b'<track', page.body)

    def test_related_results_do_not_repeat_the_current_video_or_other_duplicates(self):
        page = page_routes.watch(self.request(), self.video("alpha_copy")["id"])
        self.assertEqual({row["youtube_id"] for row in page.context["related"]}, {"b" * 11})
        page = page_routes.watch(self.request(), self.video("epsilon")["id"])
        ids = [row["youtube_id"] for row in page.context["related"]]
        self.assertEqual(ids, ["d" * 11])

    def test_pagination_groups_before_limiting_and_has_consistent_totals(self):
        collected = []
        for page in (1, 2, 3):
            rows, total, current, pages = self.fetch(page=page, sort="title")
            self.assertEqual((total, current, pages), (5, page, 3))
            collected.extend(row["youtube_id"] for row in rows)
        self.assertEqual(len(collected), 5)
        self.assertEqual(len(set(collected)), 5)

    def test_media_filters_use_the_actual_copy_size_resolution_language_and_subtitles(self):
        rows, total, _, _ = self.fetch(
            source_kind="playlists", collection_name="Archive", media="available",
            filters=VideoFilters(resolution_min=1080, size_max=1, language="en", subtitles="yes"),
        )
        self.assertEqual(total, 1)
        self.assertEqual(rows[0]["filesize"], 30)
        self.assertEqual((rows[0]["width"], rows[0]["height"]), (1920, 1080))

    def test_single_retry_does_not_download_an_existing_copy(self):
        with patch.object(jobs, "start_download_job") as start:
            self.assert_http_error(404, api.download_missing_one, self.video("alpha_playlist")["id"])
        start.assert_not_called()

    def test_bulk_retry_queues_each_truly_missing_video_once(self):
        with patch.object(jobs, "start_download_job", return_value={"id": "job", "status": "queued", "total": 2}) as start:
            api.download_missing_all(self.request())
        ids = start.call_args.kwargs["video_ids"]
        with contextlib.closing(database.connect_db()) as con:
            selected = [con.execute("SELECT youtube_id FROM videos WHERE id=?", (video_id,)).fetchone()[0]
                        for video_id in ids]
        self.assertEqual(set(selected), {"b" * 11, "d" * 11})
        self.assertEqual(len(selected), 2)

    def test_worker_rechecks_availability_before_downloading_a_queued_copy(self):
        video_id = self.video("alpha_playlist")["id"]
        with patch.object(jobs.threading, "Thread"):
            job = jobs.start_download_job([video_id], "single")
        with patch.object(downloads, "try_download_video") as download:
            jobs.run_download_job(job["id"], [video_id])
        download.assert_not_called()
        self.assertEqual(api.download_job_status(job["id"])["ok"], 1)

    def test_grouping_preserves_all_catalog_rows_and_existing_numeric_ids(self):
        before = {name: self.video(name)["id"] for name in self.infos}
        self.fetch(items="all")
        page_routes.watch(self.request(), before["alpha_copy"])
        self.assertEqual({name: self.video(name)["id"] for name in self.infos}, before)
        self.reindex()
        self.assertEqual({name: self.video(name)["id"] for name in self.infos}, before)

    def test_equal_titles_with_different_ids_are_not_merged(self):
        self.write_video("different", "channels", "Shared", "f" * 11,
                         "Older alpha title", media_size=5)
        self.reindex()
        rows, total, _, _ = self.fetch(q="Older alpha title", items="all")
        self.assertEqual(total, 2)
        self.assertEqual({row["youtube_id"] for row in rows}, {"a" * 11, "f" * 11})

    def test_missing_or_invalid_identifiers_never_merge_unrelated_entries(self):
        for value in (None, "", "unknown", "invalid&123"):
            with self.subTest(value=value), contextlib.closing(database.connect_db()) as con:
                con.execute("UPDATE videos SET youtube_id=? WHERE info_rel IN (?, ?)",
                            (value, self.relative_info("alpha_copy"), self.relative_info("alpha_playlist")))
                con.commit()
                rows, total, _, _ = catalog.fetch_video_page(con, items="all")
                self.assertEqual(total, 7)
                copies = [row for row in rows if row["id"] in
                          {self.video("alpha_copy")["id"], self.video("alpha_playlist")["id"]}]
                self.assertEqual(len(copies), 2)
                self.assertTrue(all(row["media_rel"] is None for row in copies))

    def test_youtube_identifiers_remain_case_sensitive(self):
        self.write_video("different_case", "channels", "Shared", "A" * 11,
                         "Uppercase identity", media_size=5)
        self.reindex()
        rows, total, _, _ = self.fetch(items="all")
        self.assertEqual(total, 6)
        self.assertIn("A" * 11, {row["youtube_id"] for row in rows})
