import contextlib
import json
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlsplit

from localtube import catalog, config, database
from localtube.routes import pages as page_routes
from tests.helpers import CatalogTestCase


class AssetParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.assets = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "script" and attrs.get("src"):
            self.assets.append(attrs["src"])
        if tag == "link" and attrs.get("rel") in {"stylesheet", "icon"}:
            self.assets.append(attrs["href"])


class SearchTests(CatalogTestCase):
    def test_statistics_and_lists_exclude_collection_metadata(self):
        with contextlib.closing(database.connect_db()) as con:
            self.assertEqual(catalog.get_stats(con), {
                "videos": 5, "media": 3, "channels": 2, "playlists": 1,
            })
        rows, total, _, _ = self.fetch(items="all")
        self.assertEqual(total, 5)
        self.assertTrue(all(not row["is_collection_meta"] for row in rows))

    def test_search_finds_titles_descriptions_uploaders_channels_filenames_and_ids(self):
        for query, expected in (
            ("ALPHA", {"alpha"}), ("nebulae", {"alpha"}),
            ("Northern", {"alpha"}), ("Stargazers", {"alpha"}),
            ("alpha__", {"alpha"}), ("ccccccccccc", {"gamma"}),
            ("Shared", {"alpha", "beta", "delta", "epsilon"}),
        ):
            with self.subTest(query=query):
                rows, total, _, _ = self.fetch(q=query, items="all")
                self.assertEqual(set(self.names(rows)), expected)
                self.assertEqual(total, len(expected))

    def test_every_search_term_must_match_even_across_different_fields(self):
        rows, total, _, _ = self.fetch(q="  orbit \n Northern\t", items="all")
        self.assertEqual(self.names(rows), ["alpha"])
        self.assertEqual(total, 1)
        self.assertEqual(self.fetch(q="orbit garden")[1], 0)

    def test_source_collection_and_media_filters_work_together(self):
        for filters, expected in (
            ({"source_kind": "channels", "collection_name": "Shared", "media": "missing"}, {"beta"}),
            ({"source_kind": "playlists", "collection_name": "Shared", "media": "available"}, {"epsilon"}),
            ({"q": "orbit", "media": "available"}, {"alpha", "gamma"}),
        ):
            with self.subTest(filters=filters):
                rows, total, _, _ = self.fetch(items="all", **filters)
                self.assertEqual(set(self.names(rows)), expected)
                self.assertEqual(total, len(expected))

    def test_search_and_collection_names_cannot_change_the_query(self):
        for filters in ({"q": "x' OR 1=1 --"}, {"collection_name": "Shared' OR 1=1 --"}):
            with self.subTest(filters=filters):
                self.assertEqual(self.fetch(**filters)[1], 0)
        self.assertEqual(self.fetch(items="all")[1], 5)

    def test_all_sort_orders_match_the_indexed_metadata(self):
        expected = {
            "downloaded": ["epsilon", "delta", "gamma", "beta", "alpha"],
            "uploaded": ["epsilon", "beta", "delta", "gamma", "alpha"],
            "title": ["alpha", "beta", "delta", "epsilon", "gamma"],
            "duration": ["delta", "gamma", "alpha", "epsilon", "beta"],
            "views": ["beta", "delta", "epsilon", "alpha", "gamma"],
            "size": ["delta", "gamma", "beta", "epsilon", "alpha"],
        }
        for sort, names in expected.items():
            with self.subTest(sort=sort):
                self.assertEqual(self.names(self.fetch(sort=sort, items="all")[0]), names)

    def test_pagination_has_no_gaps_or_repeated_videos(self):
        seen = []
        for number, expected_size in ((1, 2), (2, 2), (3, 1)):
            rows, total, page, pages = self.fetch(page=number, sort="title")
            self.assertEqual((total, page, pages), (5, number, 3))
            self.assertEqual(len(rows), expected_size)
            seen.extend(self.names(rows))
        self.assertEqual(seen, ["alpha", "beta", "delta", "epsilon", "gamma"])

    def test_page_numbers_are_clamped_and_empty_searches_have_one_empty_page(self):
        self.assertEqual(self.fetch(page=-10)[2:], (1, 3))
        self.assertEqual(self.fetch(page=999)[2:], (3, 3))
        self.assertEqual(self.fetch(q="no-such-video", page=999), ([], 0, 1, 1))

    def test_all_items_mode_returns_every_match_without_pagination(self):
        rows, total, page, pages = self.fetch(items="all", page=999)
        self.assertEqual((len(rows), total, page, pages), (5, 5, 1, 1))

    def test_counts_and_bulk_selection_agree_with_filtered_results(self):
        filters = {"q": "orbit", "source_kind": "playlists", "media": "missing"}
        rows, total, _, _ = self.fetch(items="all", **filters)
        with contextlib.closing(database.connect_db()) as con:
            self.assertEqual(catalog.count_matching_videos(con, **filters), total)
            self.assertEqual(catalog.select_matching_video_ids(con, **filters), [row["id"] for row in rows])


class PageTests(CatalogTestCase):
    def test_main_pages_render_with_real_catalog_data(self):
        for name, render in (
            ("home", lambda: page_routes.home(self.request())),
            ("collections", lambda: page_routes.collections_page(self.request("/collections"))),
            ("collection", lambda: page_routes.collection_view(self.request(), "channels", "Shared")),
            ("missing", lambda: page_routes.missing_media_page(self.request("/missing-media"))),
            ("reindex", lambda: page_routes.reindex_page(self.request("/reindex"))),
            ("available video", lambda: page_routes.watch(self.request(), self.video("alpha")["id"])),
            ("missing video", lambda: page_routes.watch(self.request(), self.video("beta")["id"])),
        ):
            with self.subTest(page=name):
                response = render()
                self.assertEqual(response.status_code, 200)
                self.assertIn(b"<!doctype html>", response.body)
                self.assertIn(b"LocalTube", response.body)

    def test_page_links_preserve_search_filters_sort_and_display_mode(self):
        query = {"q": "orbit", "sort": "title", "view": "list", "media": "all"}
        page = page_routes.home(self.request(**query), **query)
        self.assertEqual(page.context["total"], 3)
        self.assertIsNone(page.context["prev_url"])
        params = parse_qs(urlsplit(page.context["next_url"]).query)
        self.assertEqual(params, {**{key: [value] for key, value in query.items()}, "page": ["2"]})
        self.assertIn(b'class="video-list"', page.body)

    def test_invalid_display_and_filter_values_fall_back_to_supported_modes(self):
        page = page_routes.home(self.request(), source="bad", media="bad", sort="bad", view="bad", items="bad")
        for key, expected in (("source", ""), ("media", "all"), ("sort", "uploaded"),
                              ("view_mode", "grid"), ("items_mode", "paged")):
            self.assertEqual(page.context[key], expected)
        self.assertEqual(len(page.context["videos"]), 2)

    def test_collections_are_filtered_by_kind_and_search(self):
        page = page_routes.collections_page(self.request(), kind="channels", q="Shared")
        self.assertEqual([(row["source_kind"], row["name"]) for row in page.context["collections"]],
                         [("channels", "Shared")])

    def test_collections_with_the_same_name_keep_separate_contents(self):
        for kind, expected in (("channels", {"alpha", "beta"}), ("playlists", {"delta", "epsilon"})):
            with self.subTest(kind=kind):
                page = page_routes.collection_view(self.request(), kind, "Shared", items="all")
                self.assertEqual(set(self.names(page.context["videos"])), expected)

    def test_unknown_collections_and_videos_return_not_found(self):
        self.assert_http_error(404, page_routes.collection_view, self.request(), "unknown", "Shared")
        self.assert_http_error(404, page_routes.collection_view, self.request(), "channels", "Unknown")
        self.assert_http_error(404, page_routes.watch, self.request(), 999999)

    def test_missing_media_counts_respect_search_and_collection_filters(self):
        page = page_routes.missing_media_page(self.request(), q="garden", collection_name=" Shared ")
        self.assertEqual(self.names(page.context["videos"]), ["beta"])
        self.assertEqual((page.context["all_missing"], page.context["channels_missing"],
                          page.context["playlists_missing"]), (1, 1, 0))

    def test_watch_page_uses_local_media_or_offers_retry_for_missing_media(self):
        available = page_routes.watch(self.request(), self.video("alpha")["id"])
        missing = page_routes.watch(self.request(), self.video("beta")["id"])
        self.assertIn(b"<video", available.body)
        self.assertIn(self.video("alpha")["media_rel"].encode(), available.body)
        self.assertNotIn(b"<video", missing.body)
        self.assertIn(b"data-download-missing-one", missing.body)

    def test_related_videos_prefer_the_current_collection_and_exclude_metadata(self):
        page = page_routes.watch(self.request(), self.video("alpha")["id"])
        self.assertEqual(self.names(page.context["related"]), ["beta"])

    def test_related_videos_fall_back_to_other_collections(self):
        page = page_routes.watch(self.request(), self.video("gamma")["id"])
        self.assertEqual(set(self.names(page.context["related"])), {"alpha", "beta", "delta", "epsilon"})

    def test_imported_metadata_keeps_its_language_and_is_escaped_in_pages(self):
        title = '<script>alert("test")</script> Observación'
        data = json.loads(self.infos["alpha"].read_text(encoding="utf-8"))
        data.update(title=title, description="<img src=x onerror=alert(1)>")
        self.infos["alpha"].write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        self.reindex()
        self.assertEqual(self.video("alpha")["title"], title)
        for page in (page_routes.home(self.request(), view="list", items="all"),
                     page_routes.watch(self.request(), self.video("alpha")["id"])):
            self.assertIn("Observación".encode(), page.body)
            self.assertIn(b"&lt;script&gt;", page.body)
            self.assertNotIn(b'<script>alert("test")</script>', page.body)
            self.assertNotIn(b"<img src=x onerror=alert(1)>", page.body)

    def test_scripts_styles_and_favicon_are_served_locally(self):
        parser = AssetParser()
        parser.feed(page_routes.home(self.request()).body.decode())
        self.assertTrue(any(urlsplit(url).path.endswith(".css") for url in parser.assets))
        self.assertTrue(any(urlsplit(url).path.endswith(".js") for url in parser.assets))
        for url in parser.assets:
            parsed = urlsplit(url)
            self.assertIn(parsed.hostname, (None, "localtube.test"))
            self.assertTrue(parsed.path.startswith("/static/"))
            self.assertTrue((config.APP_DIR / parsed.path.lstrip("/")).is_file())

    def test_empty_search_and_missing_media_views_show_their_empty_states(self):
        self.assertIn(b"No videos found", page_routes.home(self.request(), q="absent-video").body)
        self.assertIn(b"No metadata-only videos found",
                      page_routes.missing_media_page(self.request(), q="absent-video").body)
