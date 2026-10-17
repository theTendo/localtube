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

## Repeated videos and collection membership

Browsing and search show one result per YouTube video ID, preferring an entry with local media. Repeated metadata files stay in the catalog so their existing links and collection membership remain intact. A video still appears in each collection that contains it; if its media is stored in another collection, LocalTube uses that existing copy for playback and subtitles. The watch page links to all of the video's collections.

Counts and pagination refer to grouped videos. **Missing media** and download retries include only videos with no indexed media copy anywhere in the library. Unknown or invalid video IDs stay separate, and matching titles alone never cause entries to be grouped. No media or metadata files are deleted. Grouping applies to the existing catalog immediately when the updated server starts; reindexing is not required.

Retries preserve the original metadata basename and subdirectory. LocalTube reads the final output path reported by `yt-dlp`, checks its video identifier and verifies that a non-empty media file exists inside the collection before reporting success. It can also match renamed local media by the video ID in its filename. Failed downloads stay visible with their error details and links to retry individual videos; mixed batches keep their report on screen until you choose to refresh.

## Stable links and indexing issues

Existing numeric `/watch/` links are preserved when the index is refreshed. A persistent identity registry keeps removed IDs reserved, so an old link cannot open an unrelated video. An unambiguous metadata rename within the same collection keeps its ID; copies in different collections retain separate IDs. Ambiguous renames receive a new ID rather than claiming another copy's link. These identities belong to the SQLite database, so keep that database when moving the installation.

The **Reindex** page lists invalid metadata files, error details and suggested recovery steps. An entry already in the catalog is retained if its metadata becomes invalid. Correct the file and run reindexing again to update the entry and clear its issue. File access and disk errors stop the refresh and preserve the previous catalog. The last published issue report is stored in SQLite and remains available after a server restart; active job history is still kept in memory. Download and reindex buttons remain available for retrying after a request or connection error.

## Video filters

Open **Filters** on Home, a collection, or Missing media to combine duration (minutes), upload year, resolution (the shorter video edge in pixels), file size (MiB), audio language and local subtitle availability. Ranges include both limits; leave either end empty for an open range. For example, use 20–60 minutes, 2020 or later, and a minimum resolution of 1080 to find longer recent videos in Full HD or above, including portrait videos.

Filters stay in the URL and are preserved when searching, sorting, changing display mode, paging or switching between channels and playlists. **Clear filters** removes the advanced filters while preserving the search and the current collection. Bulk download retries use the same active filters and counts.

Existing catalogs are upgraded automatically on server startup. Run **Reindex** once to populate audio language and subtitle availability for older entries. Language comes from the metadata or the selected audio format; choosing a base language also includes regional variants. Unknown values do not match numeric ranges or subtitle availability filters. Select **Unknown language** to find entries without a known audio language.

Subtitle availability checks local SRT, VTT, ASS and SSA files next to metadata or matched media, including renamed media. Remote subtitle listings and embedded subtitle tracks are not counted. Size uses the actual local media file when available, otherwise the metadata estimate. Reindex after changing metadata or subtitle files outside LocalTube.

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
- `video_filters.py`: range validation, language normalization, and shared filter queries.
- `templates/` and `static/`: interface pages, styles, and JavaScript.
- `localtube.service`: an example systemd service with paths from the original installation; adjust them before use.

Reindexing prepares a temporary catalog next to the database and replaces the active index in a single transaction after the scan succeeds. Browsing stays available during the scan, and failures leave the previous catalog unchanged. This needs enough free space for the temporary catalog and SQLite transaction files; it does not delete media. Reindexing also refuses to replace an existing catalog with an empty scan, or when a previously indexed `channels/` or `playlists/` folder is missing. Check that the media disk is mounted before retrying.

Run the reindexing regression tests with `python -m unittest discover -s tests -v` in the activated virtual environment.

The interface has no authentication, so keep it bound to `127.0.0.1` or protect access if you expose it on a network.

## Interface and project language

The Parchment theme uses solid paper backgrounds, burgundy accents, subtle brass details, and serif headings. It keeps the thumbnail grid, collection strip, filters, and playback controls. Playlist thumbnails retain their original generated colors and patterns. The favicon and the Cormorant Garamond and DM Sans fonts are served locally from `static/`, with the font licenses included in `static/fonts/`, so the interface does not need an external font service.

Keep interface text, documentation, code comments, and project messages in English. Imported video titles, descriptions, collection names, and subtitles retain their original language.

## Checks

Run the Python suite from the project directory with the virtual environment activated:

```bash
python -m unittest discover -s tests -v
```

The suite covers indexing and rollback, stable watch links, search, combined filters, sorting, pagination, page rendering, subtitles, file access boundaries, and download selection and failure recovery. It uses temporary SQLite databases and sample libraries. Downloads and background workers are simulated; the tests do not access your media, cookies, or external services. The tests use the standard-library `unittest` runner and need only the application's dependencies.

With Node.js 22 or later, run the interface checks:

```bash
node --test tests/*.cjs
```

These checks cover keyboard navigation, request handling, download progress and retry feedback using a simulated page and server. They require no npm packages or browser installation. They do not verify real browser playback or codec compatibility.

GitHub Actions runs both suites on pushes and pull requests, and supports manual runs. The workflow checks Python 3.10 and 3.14, and Node.js 22 and 24.
