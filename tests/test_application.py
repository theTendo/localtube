import asyncio
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote, unquote, urlsplit

import app as entrypoint
from localtube import cli, config, database, indexing, jobs, web


async def run_bounded(coroutine):
    return await asyncio.wait_for(coroutine, timeout=15)


async def request(application, url, method="GET", headers=()):
    """Send one bounded ASGI request without requiring an HTTP client package."""
    parsed = urlsplit(url)
    messages = []
    delivered = False
    disconnected = asyncio.Event()

    async def receive():
        nonlocal delivered
        if not delivered:
            delivered = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await disconnected.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        messages.append(message)

    scope = {
        "type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1", "method": method, "scheme": "http",
        "path": unquote(parsed.path), "raw_path": parsed.path.encode(),
        "query_string": parsed.query.encode(), "root_path": "",
        "headers": [(b"host", b"localtube.test"), *headers],
        "server": ("localtube.test", 80), "client": ("127.0.0.1", 12345),
    }
    await asyncio.wait_for(application(scope, receive, send), timeout=5)
    start = next(message for message in messages if message["type"] == "http.response.start")
    response_headers = {
        name.decode().lower(): value.decode()
        for name, value in start["headers"]
    }
    body = b"".join(
        message.get("body", b"") for message in messages
        if message["type"] == "http.response.body"
    )
    return start["status"], response_headers, body


class IsolatedApplicationTestCase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="localtube-application-")
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.root = self.base / "media"
        self.root.mkdir()
        self.db_path = self.base / "database" / "catalog.sqlite3"
        contexts = contextlib.ExitStack()
        self.addCleanup(contexts.close)
        for name, value in (
            ("ROOT", self.root), ("DB_PATH", self.db_path),
            ("PAGE_SIZE", 2), ("INCLUDE_CONFLICTS", False),
        ):
            contexts.enter_context(patch.object(config, name, value))
        for name, value in (
            ("download_jobs", {}), ("reindex_jobs", {}),
            ("reindex_active_job_id", None),
        ):
            contexts.enter_context(patch.object(jobs, name, value))
        self.application = web.create_app()


class ApplicationLifecycleTests(IsolatedApplicationTestCase):
    def test_import_from_another_directory_has_no_database_or_startup_side_effects(self):
        project = Path(__file__).resolve().parents[1]
        import_database = self.base / "import-only" / "catalog.sqlite3"
        environment = {
            key: value for key, value in os.environ.items()
            if not key.startswith(("YTWEB_", "YT_DLP_")) and key != "YT_ROOT"
        }
        environment.update(YT_ROOT=str(self.root), YTWEB_DB=str(import_database))
        script = """
import json
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import app
from localtube import config
print(json.dumps({
    "database_exists": config.DB_PATH.exists(),
    "parent_exists": config.DB_PATH.parent.exists(),
    "static_url": str(app.app.url_path_for("static", path="app.css")),
    "root": str(config.ROOT),
    "database": str(config.DB_PATH),
}))
"""
        result = subprocess.run(
            [sys.executable, "-W", "error::DeprecationWarning", "-c", script, str(project)],
            cwd=self.base, env=environment, capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {
            "database_exists": False, "parent_exists": False,
            "static_url": "/static/app.css", "root": str(self.root),
            "database": str(import_database),
        })

    def test_lifespan_initializes_once_per_start_and_preserves_the_catalog(self):
        self.assertFalse(self.db_path.exists())

        async def exercise():
            async with self.application.router.lifespan_context(self.application):
                initialize.assert_called_once_with(reset=False)
                with contextlib.closing(database.connect_db()) as connection:
                    tables = {
                        row[0] for row in connection.execute(
                            "SELECT name FROM sqlite_master WHERE type = 'table'"
                        )
                    }
                    self.assertTrue({"videos", "collections", "index_file_state"} <= tables)
                    self.assertIsNotNone(connection.execute(
                        "SELECT name FROM sqlite_master WHERE name = 'idx_videos_media_preference'"
                    ).fetchone())
                    connection.execute(
                        "INSERT INTO index_settings (key, value) VALUES ('lifecycle-test', 'retained')"
                    )
                    connection.commit()
                self.assertEqual((await request(self.application, "/health"))[0], 200)

            async with self.application.router.lifespan_context(self.application):
                self.assertEqual(initialize.call_count, 2)
                with contextlib.closing(database.connect_db()) as connection:
                    value = connection.execute(
                        "SELECT value FROM index_settings WHERE key = 'lifecycle-test'"
                    ).fetchone()[0]
                    self.assertEqual(value, "retained")

        with patch.object(database, "init_db", wraps=database.init_db) as initialize:
            asyncio.run(run_bounded(exercise()))
        self.assertTrue(self.db_path.is_file())

    def test_lifespan_does_not_become_ready_when_database_initialization_fails(self):
        async def exercise():
            with self.assertRaisesRegex(OSError, "Database disk unavailable"):
                async with self.application.router.lifespan_context(self.application):
                    self.fail("The application became ready despite a failed database migration")

        with patch.object(database, "init_db", side_effect=OSError("Database disk unavailable")):
            asyncio.run(run_bounded(exercise()))
        self.assertFalse(self.db_path.exists())

    def test_serve_cli_passes_configuration_to_the_same_application_without_initializing_twice(self):
        media = self.base / "other-media"
        catalog = self.base / "other-database" / "index.sqlite3"
        options = [
            "app.py", "--root", str(media), "--db", str(catalog), "serve",
            "--host", "0.0.0.0", "--port", "8193", "--page-size", "17", "--include-conflicts",
        ]
        with patch.object(sys, "argv", options), patch.object(cli.uvicorn, "run") as serve:
            with patch.object(database, "init_db") as initialize, contextlib.redirect_stdout(io.StringIO()):
                entrypoint.main(self.application)
        serve.assert_called_once_with(self.application, host="0.0.0.0", port=8193)
        initialize.assert_not_called()
        self.assertEqual(config.ROOT, media)
        self.assertEqual(config.DB_PATH, catalog)
        self.assertEqual(config.PAGE_SIZE, 17)
        self.assertTrue(config.INCLUDE_CONFLICTS)
        self.assertFalse(catalog.exists())


class ApplicationRequestTests(IsolatedApplicationTestCase):
    def setUp(self):
        super().setUp()
        collection = self.root / "channels" / "Archive"
        collection.mkdir(parents=True)
        self.media = collection / "Original_title__abcdefghijk.mp4"
        self.media.write_bytes(b"0123456789")
        self.media.with_suffix(".info.json").write_text(json.dumps({
            "id": "abcdefghijk", "title": "Original title — Observación",
            "duration": 70, "channel": "Archive", "ext": "mp4",
            "webpage_url": "https://www.youtube.com/watch?v=abcdefghijk",
        }, ensure_ascii=False), encoding="utf-8")
        self.media.with_suffix(".es.vtt").write_text("WEBVTT\n\n", encoding="utf-8")
        indexing.reindex(emit_output=False)
        with contextlib.closing(database.connect_db()) as connection:
            self.video_id = connection.execute("SELECT id FROM videos").fetchone()[0]

    def test_registered_page_routes_render_with_their_named_links_and_local_assets(self):
        expected_urls = {
            "home": "/", "collections_page": "/collections",
            "missing_media_page": "/missing-media", "reindex_page": "/reindex",
        }
        for name, url in expected_urls.items():
            self.assertEqual(str(self.application.url_path_for(name)), url)
        self.assertEqual(str(self.application.url_path_for(
            "collection_view", source_kind="channels", collection_name="Archive",
        )), "/c/channels/Archive")
        self.assertEqual(str(self.application.url_path_for("watch", video_id=self.video_id)),
                         f"/watch/{self.video_id}")

        async def exercise():
            async with self.application.router.lifespan_context(self.application):
                for url in (*expected_urls.values(), "/c/channels/Archive", f"/watch/{self.video_id}"):
                    with self.subTest(url=url):
                        status, headers, body = await request(self.application, url)
                        self.assertEqual(status, 200)
                        self.assertIn("text/html", headers["content-type"])
                        self.assertIn(b"/static/app.css", body)
                status, _, body = await request(self.application, f"/watch/{self.video_id}")
                self.assertIn("Original title — Observación".encode(), body)
                self.assertIn(b"/c/channels/Archive", body)
                self.assertIn(b".es.vtt", body)

        asyncio.run(run_bounded(exercise()))

    def test_static_media_download_and_byte_range_responses_use_the_registered_routes(self):
        relative = self.media.relative_to(self.root).as_posix()
        file_url = "/file/" + quote(relative)
        self.assertEqual(str(self.application.url_path_for("media_file", rel_path=relative)), file_url)

        async def exercise():
            async with self.application.router.lifespan_context(self.application):
                status, headers, body = await request(self.application, "/static/app.css")
                self.assertEqual(status, 200)
                self.assertIn("text/css", headers["content-type"])
                self.assertEqual(body, (config.APP_DIR / "static" / "app.css").read_bytes())

                status, _, body = await request(self.application, file_url)
                self.assertEqual((status, body), (200, b"0123456789"))
                status, headers, body = await request(self.application, file_url + "?download=1")
                self.assertEqual((status, body), (200, b"0123456789"))
                self.assertIn("attachment;", headers["content-disposition"])
                self.assertIn(self.media.name, headers["content-disposition"])
                status, headers, body = await request(
                    self.application, file_url, headers=[(b"range", b"bytes=2-5")],
                )
                self.assertEqual((status, body), (206, b"2345"))
                self.assertEqual(headers["content-range"], "bytes 2-5/10")

        asyncio.run(run_bounded(exercise()))

    def test_api_and_validation_errors_keep_their_http_status_and_json_details(self):
        async def exercise():
            async with self.application.router.lifespan_context(self.application):
                checks = (
                    ("GET", "/api/reindex/jobs/unknown", 404, "Reindex job not found"),
                    ("GET", "/api/download/jobs/unknown", 404, "Download job not found"),
                    ("POST", "/api/download/missing/999999", 404, "Metadata-only video not found"),
                    ("POST", "/api/reindex/start?source=invalid&collection_name=Archive", 400, None),
                    ("GET", "/?duration_min=invalid", 400, None),
                    ("GET", "/file/../outside.mp4", 404, "Invalid path"),
                )
                for method, url, expected_status, detail in checks:
                    with self.subTest(method=method, url=url):
                        status, headers, body = await request(self.application, url, method=method)
                        self.assertEqual(status, expected_status)
                        self.assertIn("application/json", headers["content-type"])
                        payload = json.loads(body)
                        self.assertIn("detail", payload)
                        if detail is not None:
                            self.assertEqual(payload["detail"], detail)
                self.assertEqual(await request(self.application, "/health"), (
                    200, {"content-length": "2", "content-type": "text/plain; charset=utf-8"}, b"ok",
                ))

        with patch.object(jobs, "threading") as worker_threads:
            worker_threads.Thread.side_effect = AssertionError("Unexpected background job")
            asyncio.run(run_bounded(exercise()))
