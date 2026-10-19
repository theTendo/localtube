import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode

from fastapi import HTTPException
from starlette.requests import Request

import app
from localtube import catalog, config, database, downloads, indexing, jobs


class CatalogTestCase(unittest.TestCase):
    """Exercise real indexing and queries against a small, isolated library."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="localtube-regression-")
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name)
        self.root = self.base / "media"
        self.root.mkdir()
        self.db_path = self.base / "catalog.sqlite3"
        contexts = contextlib.ExitStack()
        self.addCleanup(contexts.close)
        for name, value in (
            ("ROOT", self.root), ("DB_PATH", self.db_path), ("PAGE_SIZE", 2),
            ("INCLUDE_CONFLICTS", False), ("download_jobs", {}),
            ("reindex_jobs", {}), ("reindex_active_job_id", None),
        ):
            contexts.enter_context(patch.object(config if name.isupper() else jobs, name, value))
        contexts.enter_context(patch.object(
            downloads.subprocess, "run", side_effect=AssertionError("Unexpected external command in a test")
        ))
        contexts.enter_context(patch.object(
            jobs.threading, "Thread", side_effect=AssertionError("Unexpected background worker in a test")
        ))

        self.infos = {}
        self.write_video("alpha", "channels", "Shared", "a" * 11,
                         "Alpha orbit — Observación", media_size=30, duration=60,
                         timestamp=100, view_count=20, mtime=1000,
                         channel="Stargazers", uploader="Northern team",
                         description="A lesson about nebulae.")
        self.write_video("beta", "channels", "Shared", "b" * 11,
                         "beta garden", duration=20, timestamp=400,
                         view_count=50, filesize_approx=80, mtime=2000)
        self.write_video("gamma", "channels", "Other", "c" * 11,
                         "Gamma orbit", media_size=90, duration=90,
                         timestamp=200, view_count=10, mtime=3000)
        self.write_video("delta", "playlists", "Shared", "d" * 11,
                         "Delta orbit", duration=120, timestamp=300,
                         view_count=40, filesize_approx=120, mtime=4000)
        self.write_video("epsilon", "playlists", "Shared", "e" * 11,
                         "Epsilon ocean", media_size=60, duration=30,
                         timestamp=500, view_count=30, mtime=5000)
        metadata = self.root / "channels/Shared/000_collection.info.json"
        metadata.write_text(json.dumps({
            "_type": "channel", "id": "channel-metadata", "title": "Shared archive",
        }), encoding="utf-8")
        self.reindex()

    def write_video(self, name, source, collection, video_id, title,
                    media_size=0, mtime=1000, **metadata):
        folder = self.root / source / collection
        folder.mkdir(parents=True, exist_ok=True)
        stem = f"{name}__{video_id}"
        info = folder / f"{stem}.info.json"
        info.write_text(json.dumps({
            "id": video_id, "title": title, "channel": collection,
            "duration": 10, "upload_date": "20200101", "ext": "mp4",
            "webpage_url": f"https://www.youtube.com/watch?v={video_id}",
            **metadata,
        }, ensure_ascii=False), encoding="utf-8")
        os.utime(info, (mtime, mtime))
        if media_size:
            media = folder / f"{stem}.mp4"
            media.write_bytes(b"v" * media_size)
            os.utime(media, (mtime, mtime))
        self.infos[name] = info
        return info

    def reindex(self):
        with contextlib.redirect_stderr(io.StringIO()):
            return indexing.reindex(emit_output=False)

    def request(self, path="/", **query):
        return Request({
            "type": "http", "method": "GET", "scheme": "http", "path": path,
            "query_string": urlencode(query).encode(), "root_path": "",
            "headers": [(b"host", b"localtube.test")], "server": ("localtube.test", 80),
            "app": app.app, "router": app.app.router,
        })

    def video(self, name):
        with contextlib.closing(database.connect_db()) as con:
            row = con.execute("SELECT * FROM videos WHERE info_rel = ?", (
                self.infos[name].relative_to(self.root).as_posix(),
            )).fetchone()
            return dict(row)

    def fetch(self, **filters):
        with contextlib.closing(database.connect_db()) as con:
            return catalog.fetch_video_page(con, **filters)

    def names(self, rows):
        return [row["basename"].split("__", 1)[0] for row in rows]

    def assert_http_error(self, status, action, *args, **kwargs):
        with self.assertRaises(HTTPException) as raised:
            action(*args, **kwargs)
        self.assertEqual(raised.exception.status_code, status)
