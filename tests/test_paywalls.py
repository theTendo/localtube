import contextlib
import json
from unittest.mock import patch

from localtube import catalog, database, downloads, indexing, jobs
from localtube.routes import api
from localtube.routes import pages as page_routes
from tests.helpers import CatalogTestCase
from video_filters import VideoFilters


class PaywallTests(CatalogTestCase):
    def setUp(self):
        super().setUp()
        examples = (
            ("premium", {"availability": "premium_only"}),
            ("members", {"availability": "subscriber_only"}),
            ("paid", {"is_paid": True}),
            ("original", {"availability": "public", "description": (
                "An episode.\n\nAvailable with YouTube Premium - "
                "https://www.youtube.com/premium/originals."
            )}),
            ("red", {"description": "Available with YouTube Red."}),
            ("free", {"availability": "public", "description": (
                "A discussion of YouTube Originals and YouTube Premium."
            )}),
            ("auth", {"availability": "needs_auth"}),
            ("private", {"availability": "private"}),
            ("downloaded", {"availability": "premium_only", "media_size": 20}),
        )
        for number, (name, metadata) in enumerate(examples):
            self.write_video(name, "channels", "Paywalls", f"{number:011d}",
                             f"YouTube Originals {name}", duration=60, **metadata)
        self.reindex()

    def test_manager_hides_payment_notices_and_explicit_paywalls_with_matching_counts(self):
        for view in ("list", "grid"):
            with self.subTest(view=view):
                page = page_routes.missing_media_page(self.request(), collection_name="Paywalls",
                                               view=view, items="all")
                self.assertEqual(set(self.names(page.context["videos"])), {"free", "auth", "private"})
                self.assertEqual((page.context["total"], page.context["all_missing"],
                                  page.context["channels_missing"], page.context["playlists_missing"]),
                                 (3, 3, 3, 0))
                self.assertIn(b"Paid and members-only videos without local media are hidden.", page.body)

    def test_pagination_filters_counts_and_bulk_selection_use_the_same_exclusion(self):
        filters = VideoFilters(duration_min=1)
        args = {"collection_name": "Paywalls", "media": "missing", "filters": filters,
                "exclude_paywalled": True}
        seen = []
        with contextlib.closing(database.connect_db()) as con:
            for number in (1, 2):
                rows, total, page, pages = catalog.fetch_video_page(con, page=number, **args)
                self.assertEqual((total, page, pages), (3, number, 2))
                seen.extend(row["id"] for row in rows)
            self.assertEqual(catalog.count_matching_videos(con, **args), 3)
            self.assertEqual(set(catalog.select_matching_video_ids(con, **args)), set(seen))
        self.assertEqual(len(seen), len(set(seen)))
        hidden = page_routes.missing_media_page(self.request(), q=self.video("premium")["youtube_id"])
        self.assertEqual(hidden.context["total"], 0)

    def test_bulk_retries_and_collection_button_count_exclude_hidden_videos(self):
        with patch.object(jobs, "start_download_job", return_value={
            "id": "job", "status": "queued", "total": 3,
        }) as start:
            api.download_missing_all(self.request(), collection_name="Paywalls")
        self.assertEqual(set(start.call_args.kwargs["video_ids"]),
                         {self.video(name)["id"] for name in ("free", "auth", "private")})
        collection = page_routes.collection_view(self.request(), "channels", "Paywalls")
        self.assertEqual(collection.context["missing_total"], 3)
        with patch.object(jobs, "start_download_job") as start:
            self.assert_http_error(404, api.download_missing_all, self.request(),
                                   q=self.video("premium")["youtube_id"])
        start.assert_not_called()

    def test_paywall_in_another_collection_hides_unmarked_copies_before_searching(self):
        premium = self.video("premium")
        self.write_video("unmarked", "playlists", "Copies", premium["youtube_id"],
                         "Unmarked archive copy", availability="public")
        self.reindex()
        page = page_routes.missing_media_page(self.request(), source="playlists", collection_name="Copies",
                                       q="Unmarked", items="all")
        self.assertEqual((page.context["total"], page.context["all_missing"]), (0, 0))
        with patch.object(jobs, "start_download_job") as start:
            self.assert_http_error(404, api.download_missing_all, self.request(),
                                   source="playlists", collection_name="Copies")
        start.assert_not_called()

    def test_downloaded_paid_media_stays_browsable_and_playable_across_collections(self):
        downloaded = self.video("downloaded")
        self.write_video("local_copy", "playlists", "Copies", downloaded["youtube_id"],
                         "Downloaded archive copy", availability="premium_only")
        self.reindex()
        for name in ("downloaded", "local_copy"):
            with self.subTest(name=name):
                page = page_routes.watch(self.request(), self.video(name)["id"])
                self.assertEqual(page.context["video"]["media_rel"], downloaded["media_rel"])
                self.assertIn(b"<video", page.body)
        self.assertEqual(self.fetch(q="YouTube Originals", media="all", items="all")[1], 9)
        self.assertEqual(self.fetch(q="YouTube Originals", media="missing", items="all")[1], 8)

    def test_old_catalog_is_upgraded_from_saved_metadata_without_reindexing_or_changing_links(self):
        before = {name: self.video(name)["id"] for name in self.infos}
        # The catalog predates the payment flag, and one metadata file is unreadable.
        self.infos["original"].write_text("{invalid", encoding="utf-8")
        with contextlib.closing(database.connect_db()) as con:
            con.execute("DROP INDEX IF EXISTS idx_videos_paywalled")
            con.execute("ALTER TABLE videos DROP COLUMN is_paywalled")
            con.commit()
        with patch.object(indexing, "reindex", side_effect=AssertionError("Unexpected full reindex")):
            database.init_db()
            database.init_db()
        self.assertEqual({name: self.video(name)["id"] for name in self.infos}, before)
        page = page_routes.missing_media_page(self.request(), collection_name="Paywalls", items="all")
        self.assertEqual(set(self.names(page.context["videos"])), {"free", "auth", "private"})
        with contextlib.closing(database.connect_db()) as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM videos WHERE is_paywalled IS NULL").fetchone()[0], 0)

    def test_reindex_picks_up_payment_changes_and_download_refresh_keeps_the_flag(self):
        info = self.infos["free"]
        data = json.loads(info.read_text(encoding="utf-8"))
        data["availability"] = "subscriber_only"
        info.write_text(json.dumps(data), encoding="utf-8")
        self.reindex()
        self.assertEqual(self.video("free")["is_paywalled"], 1)
        page = page_routes.missing_media_page(self.request(), collection_name="Paywalls", items="all")
        self.assertEqual(set(self.names(page.context["videos"])), {"auth", "private"})
        media = info.with_name(info.name.removesuffix(".info.json") + ".mp4")
        media.write_bytes(b"downloaded media")
        with contextlib.closing(database.connect_db()) as con:
            with con:
                downloads.refresh_video_state(con, self.video("free"), media)
        self.assertEqual(self.video("free")["is_paywalled"], 1)
        self.assertIsNotNone(self.video("free")["media_rel"])
