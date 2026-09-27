# LocalTube

LocalTube is a local web interface for browsing videos downloaded with `yt-dlp`. It reads `*.info.json` files, builds a SQLite index, and lets you search, filter, play, and open locally stored media. It also shows videos that have metadata but no media file and lets you retry those downloads.

## Quick start

You need Python 3.10 or later and a media directory with the layout shown below. `yt-dlp` is only required if you want to download missing media from the interface.

```bash
git clone git@github.com:theTendo/localtube.git
cd localtube
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

python app.py --root /path/to/your/collection reindex
python app.py --root /path/to/your/collection serve
```

Open <http://127.0.0.1:8090>. The first command creates the index. Later, you can refresh it from **Reindex** in the web interface or by running `reindex` again.

## Media directory

The path passed to `--root` must contain `channels/`, `playlists/`, or both. Each subdirectory is a collection. LocalTube searches them recursively for `*.info.json` files and matches media files and thumbnails that share the same base name.

```text
collection/
├── channels/
│   └── ChannelName/
│       ├── A_video__dQw4w9WgXcQ.info.json
│       ├── A_video__dQw4w9WgXcQ.mkv
│       └── A_video__dQw4w9WgXcQ.jpg
└── playlists/
    └── PlaylistName/
        └── Another_video__abcdefghijk.info.json
```

Videos without local media appear under **Missing media**. From there, you can retry one download or all downloads that match the current filters. LocalTube runs `yt-dlp` in each collection's directory; depending on the video, this may require `ffmpeg`, a JavaScript runtime, or cookies.

## Common options

| Option | Purpose |
| --- | --- |
| `--root PATH` | Directory containing `channels/` and `playlists/`. |
| `--db PATH` | SQLite index path; defaults to `ytweb.sqlite3` next to `app.py`. |
| `--host HOST` and `--port PORT` | Server address and port; defaults to `127.0.0.1:8090`. |
| `--page-size N` | Results per page; defaults to 60. |
| `--include-conflicts` | Include files marked as conflicts. |

You can also set `YT_ROOT`, `YTWEB_DB`, and `YTWEB_PAGE_SIZE` for the paths and pagination. The main download settings are `YT_DLP_BIN`, `YT_DLP_JS_RUNTIMES`, `YT_DLP_COOKIES_FROM_BROWSER`, `YT_DLP_COOKIES_FILE`, and `YT_DLP_EXTRACTOR_ARGS`. Do not commit cookies or the database to Git.

## Project files

- `app.py`: indexing, database, web server, and download jobs.
- `templates/` and `static/`: interface pages, styles, and JavaScript.
- `localtube.service`: an example systemd service with paths from the original installation; adjust them before use.

Reindexing rebuilds the SQLite index tables from the files in your collection; it does not delete media. The interface has no authentication, so keep it bound to `127.0.0.1` or protect access if you expose it on a network.
