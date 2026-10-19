from html.parser import HTMLParser

from localtube import media as media_files
from localtube.routes import files as file_routes
from localtube.routes import pages as page_routes
from tests.helpers import CatalogTestCase


class TrackParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tracks = []

    def handle_starttag(self, tag, attrs):
        if tag == "track":
            self.tracks.append(dict(attrs))


class FileAccessTests(CatalogTestCase):
    def test_supported_media_images_metadata_and_subtitles_can_be_opened(self):
        for extension in ("mp4", "mkv", "opus", "jpg", "webp", "info.json", "vtt", "srt"):
            with self.subTest(extension=extension):
                path = self.root / f"sample.{extension}"
                path.write_bytes(b"local file")
                response = file_routes.media_file(path.name)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.path, str(path))
                self.assertNotIn("content-disposition", response.headers)

    def test_download_response_includes_the_original_filename(self):
        video = self.video("alpha")
        response = file_routes.media_file(video["media_rel"], download=1)
        self.assertEqual(response.filename, video["filename"])
        self.assertIn("attachment;", response.headers["content-disposition"])
        self.assertIn(video["filename"], response.headers["content-disposition"])

    def test_unsupported_files_are_not_served(self):
        for extension in ("py", "sh", "sqlite3", "html"):
            with self.subTest(extension=extension):
                path = self.root / f"private.{extension}"
                path.write_bytes(b"private file")
                self.assert_http_error(403, file_routes.media_file, path.name)

    def test_missing_files_and_directories_return_not_found(self):
        self.assert_http_error(404, file_routes.media_file, "missing.mp4")
        self.assert_http_error(404, file_routes.media_file, "channels/Shared")

    def test_parent_traversal_and_absolute_paths_cannot_escape_the_media_root(self):
        outside = self.base / "outside.mp4"
        outside.write_bytes(b"outside media")
        for path in ("../outside.mp4", str(outside)):
            with self.subTest(path=path):
                self.assert_http_error(404, file_routes.media_file, path)

    def test_file_and_directory_symlinks_cannot_escape_the_media_root(self):
        outside = self.base / "outside.mp4"
        outside.write_bytes(b"outside media")
        (self.root / "linked.mp4").symlink_to(outside)
        (self.root / "external").symlink_to(self.base, target_is_directory=True)
        self.assert_http_error(404, file_routes.media_file, "linked.mp4")
        self.assert_http_error(404, file_routes.media_file, "external/outside.mp4")

    def test_symlinks_to_media_inside_the_library_remain_usable(self):
        target = self.root / self.video("alpha")["media_rel"]
        (self.root / "linked.mp4").symlink_to(target)
        self.assertEqual(file_routes.media_file("linked.mp4").path, str(target))

    def test_a_deleted_media_file_returns_not_found_without_serving_something_else(self):
        video = self.video("alpha")
        (self.root / video["media_rel"]).unlink()
        self.assert_http_error(404, file_routes.media_file, video["media_rel"])

    def test_download_destinations_must_be_existing_directories_inside_the_library(self):
        outside = self.base / "outside"
        outside.mkdir()
        (self.root / "linked").symlink_to(outside, target_is_directory=True)
        for path in ("../outside", "linked", "missing", self.video("alpha")["info_rel"]):
            with self.subTest(path=path), self.assertRaises(RuntimeError):
                media_files.safe_collection_path(path)
        self.assertEqual(media_files.safe_collection_path("channels/Shared"), self.root / "channels/Shared")

    def test_watch_page_attaches_vtt_tracks_and_keeps_srt_files_downloadable(self):
        info = self.infos["alpha"]
        stem = info.name.removesuffix(".info.json")
        vtt = info.with_name(stem + ".es.vtt")
        srt = info.with_name(stem + ".en.srt")
        vtt.write_text("WEBVTT\n\n00:00.000 --> 00:01.000\nHola\n", encoding="utf-8")
        srt.write_text("1\n00:00:00,000 --> 00:00:01,000\nHello\n", encoding="utf-8")
        info.with_name(stem + ".fr.CONFLICT_copy.vtt").write_text("WEBVTT", encoding="utf-8")
        info.with_name("unrelated.de.vtt").write_text("WEBVTT", encoding="utf-8")
        outside = self.base / "outside.vtt"
        outside.write_text("WEBVTT", encoding="utf-8")
        info.with_name(stem + ".de.vtt").symlink_to(outside)

        page = page_routes.watch(self.request(), self.video("alpha")["id"])
        self.assertEqual({(row["lang"], row["kind"]) for row in page.context["subtitles"]},
                         {("es", "vtt"), ("en", "srt")})
        parser = TrackParser()
        parser.feed(page.body.decode())
        self.assertEqual(len(parser.tracks), 1)
        self.assertEqual(parser.tracks[0]["srclang"], "es")
        self.assertTrue(parser.tracks[0]["src"].endswith(vtt.name))
        self.assertIn(srt.name.encode(), page.body)
