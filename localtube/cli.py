"""Command-line configuration, indexing and server entry point."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Optional

import uvicorn
from fastapi import FastAPI

from . import config, indexing, web


def main(application: Optional[FastAPI] = None) -> None:
    parser = argparse.ArgumentParser(description="LocalTube UI for yt-dlp scrape folders")
    parser.add_argument("command", nargs="?", choices=["serve", "reindex"], default="serve")
    parser.add_argument("--root", default=None, help="Root folder containing channels/ and playlists/")
    parser.add_argument("--db", default=None, help="SQLite DB path")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8090)
    parser.add_argument("--page-size", type=int, default=config.PAGE_SIZE)
    parser.add_argument("--include-conflicts", action="store_true")
    parser.add_argument("--full", action="store_true", help="Read all metadata instead of reusing unchanged entries")
    parser.add_argument("--source", choices=["channels", "playlists"], default="", help="Source of a single collection to refresh")
    parser.add_argument("--collection", default="", help="Refresh only this collection; requires --source")

    args = parser.parse_args()

    if args.root:
        config.ROOT = Path(args.root).expanduser().resolve()

    if args.db:
        config.DB_PATH = Path(args.db).expanduser().resolve()

    config.PAGE_SIZE = args.page_size

    if args.include_conflicts:
        config.INCLUDE_CONFLICTS = True

    if args.command == "reindex":
        try:
            indexing.reindex(force=args.full, source_kind=args.source, collection_name=args.collection)
        except ValueError as exc:
            parser.error(str(exc))
        return

    print(f"YT_ROOT: {config.ROOT}")
    print(f"DB:      {config.DB_PATH}")
    print(f"Open:    http://{args.host}:{args.port}")
    uvicorn.run(application if application is not None else web.create_app(), host=args.host, port=args.port)
