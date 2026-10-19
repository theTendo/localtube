import contextlib
from datetime import datetime, timezone
from html.parser import HTMLParser
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlsplit

from fastapi import HTTPException
from starlette.requests import Request

import app
from localtube import catalog, config, database, downloads, indexing, jobs
from localtube.routes import api
from localtube.routes import pages as page_routes
from video_filters import VideoFilters


class FormParser(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.forms = []
        self.current = None
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "form":
            self.current = {"attributes": attrs, "inputs": {}}
            self.forms.append(self.current)
        elif tag == "input" and self.current is not None:
            self.current["inputs"][attrs.get("name")] = attrs

    def handle_endtag(self, tag):
        if tag == "form":
            self.current = None


class VideoFilterTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="localtube-filters-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name) / "media"
        self.db_path = Path(directory.name) / "catalog.sqlite3"
        for name, value in (("ROOT", self.root), ("DB_PATH", self.db_path), ("PAGE_SIZE", 1)):
            setting = patch.object(config, name, value)
            setting.start()
            self.addCleanup(setting.stop)
        self.infos = {}
        self.write_video("a", duration=1200, upload_date="20200101", width=1920, height=1080,
                         language="EN_us", filesize_approx=1024 * 1024)
        self.write_video("b", source="playlists", duration=3600, upload_date="20231231",
                         width=1080, height=1920, language="es", filesize_approx=2 * 1024 * 1024)
        self.write_video("c", duration=60, upload_date="20180101", width=1280, height=720,
                         language="fr", filesize_approx=3 * 1024 * 1024, media=True)
        self.write_video("d", duration=None, upload_date=None)
        info = self.infos["a"]
        info.with_name(info.name.removesuffix(".info.json") + ".en.vtt").write_text("WEBVTT\n")
        self.reindex()

    def write_video(self, name, source="channels", media=False, **metadata):
        folder = self.root / source / "Demo"
        folder.mkdir(parents=True, exist_ok=True)
        info = folder / f"{name}__{name * 11}.info.json"
        info.write_text(json.dumps({"id": name * 11, "title": "Lesson " + name,
                                    "duration": 10, **metadata}), encoding="utf-8")
        if media:
            info.with_name(info.name.removesuffix(".info.json") + ".mp4").write_bytes(b"local media")
        self.infos[name] = info

    def reindex(self):
        with contextlib.redirect_stderr(io.StringIO()):
            indexing.reindex(emit_output=False)

    def request(self, path="/", **query):
        return Request({"type": "http", "method": "GET", "scheme": "http", "path": path,
                        "query_string": urlencode(query).encode(), "root_path": "",
                        "headers": [(b"host", b"test")], "server": ("test", 80),
                        "app": app.app, "router": app.app.router})

    def matches(self, **query):
        with contextlib.closing(database.connect_db()) as con:
            rows, *_ = catalog.fetch_video_page(con, items="all", filters=VideoFilters.from_query(query))
        return {row["youtube_id"][0] for row in rows}

    def update_metadata(self, name, **metadata):
        info = self.infos[name]
        data = json.loads(info.read_text())
        data.update(metadata)
        info.write_text(json.dumps(data))

    def test_duration_bounds_use_minutes_and_include_the_limits(self):
        self.assertEqual(self.matches(duration_min="20", duration_max="60"), {"a", "b"})
        self.assertEqual(self.matches(duration_min="0", duration_max="1"), {"c"})

    def test_year_bounds_use_upload_date_and_allow_open_ranges(self):
        self.assertEqual(self.matches(year_min="2020"), {"a", "b"})
        self.assertEqual(self.matches(year_max="2020"), {"a", "c"})

    def test_year_uses_utc_timestamp_when_upload_date_is_missing(self):
        self.update_metadata("d", timestamp=int(datetime(2021, 1, 1, tzinfo=timezone.utc).timestamp()))
        self.reindex()
        self.assertEqual(self.matches(year_min="2021", year_max="2021"), {"d"})

    def test_resolution_treats_portrait_and_landscape_consistently(self):
        self.assertEqual(self.matches(resolution_min="1080", resolution_max="1080"), {"a", "b"})
        self.assertEqual(self.matches(resolution_max="720"), {"c"})

    def test_size_uses_mib_estimates_and_actual_local_bytes(self):
        self.assertEqual(self.matches(size_min="1", size_max="2"), {"a", "b"})
        self.assertEqual(self.matches(size_max="0.5"), {"c"})

    def test_audio_language_normalization_and_regional_matches(self):
        self.assertEqual(self.matches(language="en"), {"a"})
        self.assertEqual(self.matches(language="EN_US"), {"a"})
        self.assertEqual(self.matches(language="es"), {"b"})
        self.assertEqual(self.matches(language="und"), {"d"})

    def test_audio_language_can_come_from_the_selected_audio_track(self):
        self.update_metadata("d", requested_formats=[
            {"vcodec": "av1", "acodec": "none", "language": "fr"},
            {"vcodec": "none", "acodec": "opus", "language": "pt-BR"},
        ])
        self.reindex()
        self.assertEqual(self.matches(language="pt"), {"d"})

    def test_subtitle_filters_count_local_files_instead_of_remote_listings(self):
        self.update_metadata("b", subtitles={"es": [{"url": "https://example.test/sub.vtt"}]})
        self.reindex()
        self.assertEqual(self.matches(subtitles="yes"), {"a"})
        self.assertEqual(self.matches(subtitles="no"), {"b", "c", "d"})

    def test_subtitle_detection_handles_renamed_media_and_all_supported_formats(self):
        folder = self.infos["c"].parent
        media = next(folder.glob("c__*.mp4"))
        renamed = folder / f"Renamed__{'c' * 11}.mp4"
        media.rename(renamed)
        for suffix in ("srt", "vtt", "ass", "ssa"):
            with self.subTest(suffix=suffix):
                subtitle = renamed.with_suffix(".fr." + suffix)
                subtitle.write_text("subtitle")
                self.reindex()
                self.assertEqual(self.matches(subtitles="yes"), {"a", "c"})
                subtitle.unlink()

    def test_subtitle_directories_partial_files_and_outside_symlinks_are_ignored(self):
        info = self.infos["b"]
        stem = info.name.removesuffix(".info.json")
        (info.parent / (stem + ".en.srt")).mkdir()
        (info.parent / (stem + ".en.vtt.part")).write_text("partial")
        outside = self.root.parent / "outside.srt"
        outside.write_text("outside")
        (info.parent / (stem + ".fr.srt")).symlink_to(outside)
        self.reindex()
        self.assertEqual(self.matches(subtitles="yes"), {"a"})

    def test_combined_filters_match_the_same_results_counts_and_download_ids(self):
        filters = VideoFilters.from_query({"duration_min": "20", "year_min": "2020",
                                           "resolution_min": "1080", "size_max": "2", "language": "en",
                                           "subtitles": "yes"})
        with contextlib.closing(database.connect_db()) as con:
            args = {"q": "Lesson", "source_kind": "channels", "media": "missing", "filters": filters}
            rows, total, *_ = catalog.fetch_video_page(con, **args)
            self.assertEqual(total, 1)
            self.assertEqual(catalog.count_matching_videos(con, **args), total)
            self.assertEqual(catalog.select_matching_video_ids(con, **args), [rows[0]["id"]])

    def test_unknown_values_are_excluded_from_active_range_and_subtitle_filters(self):
        with contextlib.closing(database.connect_db()) as con:
            con.execute("UPDATE videos SET has_subtitles=NULL WHERE youtube_id=?", ("d" * 11,))
            con.commit()
        self.assertNotIn("d", self.matches(duration_min="0"))
        self.assertNotIn("d", self.matches(subtitles="no"))
        self.assertIn("d", self.matches())

    def test_invalid_or_reversed_ranges_are_rejected(self):
        for query in ({"duration_min": "nan"}, {"size_max": "inf"}, {"duration_min": "-1"},
                      {"year_min": "2020.5"}, {"resolution_min": "0"}, {"size_max": "nope"},
                      {"duration_min": "2", "duration_max": "1"}, {"year_max": "10000"},
                      {"subtitles": "maybe"}, {"language": "en%' OR 1=1 --"}):
            with self.subTest(query=query), self.assertRaises(ValueError):
                VideoFilters.from_query(query)

    def test_blank_bounds_are_ignored_and_zero_is_preserved(self):
        filters = VideoFilters.from_query({"duration_min": "0", "year_min": " "})
        self.assertEqual(filters.query_values(), {"duration_min": "0"})
        self.assertEqual(filters.active_count, 1)

    def test_invalid_query_is_rejected_before_rendering_or_starting_downloads(self):
        request = self.request(duration_min="20", duration_max="10")
        for call in (lambda: page_routes.home(request), lambda: page_routes.missing_media_page(request),
                     lambda: page_routes.collection_view(request, "channels", "Demo"),
                     lambda: api.download_missing_all(request)):
            with self.subTest(call=call), patch.object(jobs, "start_download_job") as start:
                with self.assertRaises(HTTPException) as raised:
                    call()
                self.assertEqual(raised.exception.status_code, 400)
                start.assert_not_called()

    def test_browsing_pages_show_filtered_results_and_matching_bulk_counts(self):
        query = {"duration_min": "20", "language": "en", "subtitles": "yes"}
        for path, render in (("/", page_routes.home), ("/missing-media", page_routes.missing_media_page),
                             ("/c/channels/Demo", lambda r: page_routes.collection_view(r, "channels", "Demo"))):
            with self.subTest(path=path):
                response = render(self.request(path, **query))
                self.assertEqual(response.context["total"], 1)
                self.assertEqual(response.context["videos"][0]["youtube_id"], "a" * 11)
                self.assertEqual(response.context.get("missing_total", response.context["total"]), 1)
                self.assertEqual(response.context["filter_query"], "duration_min=20&language=en&subtitles=yes")
                if path != "/":
                    self.assertIn('data-filter-query="duration_min=20&amp;language=en&amp;subtitles=yes"', response.body.decode())

    def test_forms_navigation_and_clear_link_preserve_the_right_state(self):
        query = {"q": "Lesson", "source": "channels", "sort": "title", "view": "list",
                 "duration_min": "0", "year_min": "2020", "page": "2"}
        response = page_routes.home(self.request(**query), q="Lesson", source="channels", sort="title", view="list", page=2)
        for form in FormParser(response.body.decode()).forms:
            if "data-video-filters" in form["attributes"]:
                self.assertNotIn("page", form["inputs"])
                continue
            for name in ("duration_min", "year_min"):
                self.assertEqual(form["inputs"][name]["value"], query[name])
        context = response.context
        for url in (context["source_filter_urls"]["playlists"], context["prev_url"]):
            if url:
                parsed = parse_qs(urlsplit(url).query)
                self.assertEqual(parsed["year_min"], ["2020"])
                self.assertEqual(parsed["duration_min"], ["0"])
        cleared = parse_qs(urlsplit(context["clear_filters_url"]).query)
        self.assertEqual(cleared, {"q": ["Lesson"], "source": ["channels"], "sort": ["title"], "view": ["list"]})

    def test_bulk_retry_applies_all_advanced_filters(self):
        request = self.request("/api/download/missing/all", duration_min="20", language="en", subtitles="yes")
        with patch.object(jobs, "start_download_job", return_value={"id": "job", "status": "queued", "total": 1}) as start:
            response = api.download_missing_all(request, q="Lesson", collection_name="Demo")
        self.assertEqual(response["total"], 1)
        with contextlib.closing(database.connect_db()) as con:
            expected = con.execute("SELECT id FROM videos WHERE youtube_id=?", ("a" * 11,)).fetchone()[0]
        self.assertEqual(start.call_args.kwargs["video_ids"], [expected])

    def test_old_schema_is_migrated_without_changing_existing_rows_or_links(self):
        with contextlib.closing(database.connect_db()) as con:
            before = [tuple(row) for row in con.execute("SELECT id, info_rel FROM videos ORDER BY id")]
            con.execute("ALTER TABLE videos DROP COLUMN language")
            con.execute("ALTER TABLE videos DROP COLUMN has_subtitles")
            con.commit()
        database.init_db()
        database.init_db()
        with contextlib.closing(database.connect_db()) as con:
            after = [tuple(row) for row in con.execute("SELECT id, info_rel FROM videos ORDER BY id")]
            self.assertEqual(before, after)
            self.assertTrue(all(row[0] is None for row in con.execute("SELECT has_subtitles FROM videos")))
        response = page_routes.home(self.request())
        self.assertTrue(response.context["filter_metadata_pending"])
        self.assertIn(b"Reindex your library", response.body)
        self.reindex()
        self.assertFalse(page_routes.home(self.request()).context["filter_metadata_pending"])

    def test_download_refresh_updates_subtitle_availability_and_language(self):
        info = self.infos["b"]
        self.update_metadata("b", language="de")
        media = info.with_name(info.name.removesuffix(".info.json") + ".mp4")
        media.write_bytes(b"downloaded media")
        media.with_suffix(".de.srt").write_text("subtitle")
        with contextlib.closing(database.connect_db()) as con:
            video = dict(con.execute("SELECT * FROM videos WHERE youtube_id=?", ("b" * 11,)).fetchone())
            downloads.refresh_video_state(con, video, media)
            con.commit()
        self.assertEqual(self.matches(language="de", subtitles="yes"), {"b"})
