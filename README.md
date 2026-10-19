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

The Missing media manager hides undownloaded videos marked as paid, premium-only or members-only, including older YouTube Originals descriptions that explicitly say “Available with YouTube Premium” or “Available with YouTube Red”. Its counts and bulk retries exclude these videos across all copies in the catalog. A title or a general mention of Originals or Premium does not hide a video. Downloaded copies remain browsable and playable, and individual retries remain available from watch pages. Existing catalogs are upgraded automatically using the saved metadata; no full reindex is needed for this exclusion. Reindex after changing payment details in metadata outside LocalTube.

## Repeated videos and collection membership

Browsing and search show one result per YouTube video ID, preferring an entry with local media. Repeated metadata files stay in the catalog so their existing links and collection membership remain intact. A video still appears in each collection that contains it; if its media is stored in another collection, LocalTube uses that existing copy for playback and subtitles. The watch page links to all of the video's collections.

Counts and pagination refer to grouped videos. **Missing media** and download retries include only videos with no indexed media copy anywhere in the library. Unknown or invalid video IDs stay separate, and matching titles alone never cause entries to be grouped. No media or metadata files are deleted. Grouping applies to the existing catalog immediately when the updated server starts; reindexing is not required.

Startup also adds SQLite indexes for preferred media copies, paid-video lookups, grouped identities and collection counts. These match the queries used by browsing and playback and reduce repeated scans and sorting without changing results. Grouped result pages still sort their final selection; the indexes do not remove every sort. Existing databases receive these indexes automatically without a full reindex.

Retries preserve the original metadata basename and subdirectory. LocalTube reads the final output path reported by `yt-dlp`, checks its video identifier and verifies that a non-empty media file exists inside the collection before reporting success. It can also match renamed local media by the video ID in its filename. Failed downloads stay visible with their error details and links to retry individual videos; mixed batches keep their report on screen until you choose to refresh.

## Stable links and indexing issues

Existing numeric `/watch/` links are preserved when the index is refreshed. A persistent identity registry keeps removed IDs reserved, so an old link cannot open an unrelated video. An unambiguous metadata rename within the same collection keeps its ID; copies in different collections retain separate IDs. Ambiguous renames receive a new ID rather than claiming another copy's link. These identities belong to the SQLite database, so keep that database when moving the installation.

The **Reindex** page lists invalid metadata files, error details and suggested recovery steps. An entry already in the catalog is retained if its metadata becomes invalid. Correct the file and run reindexing again to update the entry and clear its issue. File access and disk errors stop the refresh and preserve the previous catalog. The last published issue report is stored in SQLite and remains available after a server restart; active job history is still kept in memory. Download and reindex buttons remain available for retrying after a request or connection error.

Reindexing is incremental by default. It still checks file statistics for changes to metadata, media, thumbnails and local subtitles, but reuses parsed metadata when the files are unchanged. The first run builds the cache; later scans report metadata files read, reused and removed. Files are matched using a directory lookup so the scan does not repeatedly search the same directory for each video.

On **Reindex**, choose **All collections** or one indexed channel or playlist. Use **All collections** to discover newly added collection folders; the command line can also refresh a new collection directly. Select **Force full metadata read** to read every metadata file in that scope, including files whose statistics have not changed. The command-line equivalents are:

```bash
python app.py --root /path/to/your/collection reindex --full
python app.py --root /path/to/your/collection reindex --source channels --collection ChannelName
```

A collection refresh keeps all other collections and their indexing issues. Incremental and full scans retain the missing-source protections and publish the completed catalog atomically.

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

- `app.py`: compatible command-line and ASGI entry point (`app:app`).
- `localtube/config.py` and `localtube/cli.py`: shared settings and command-line configuration.
- `localtube/database.py`: SQLite connections, schema migrations and startup indexes.
- `localtube/media.py` and `localtube/metadata.py`: local file discovery and imported metadata parsing.
- `localtube/indexing.py`: incremental scans, stable identities and atomic catalog publication.
- `localtube/catalog.py`: browsing, grouping, filtering and collection queries.
- `localtube/downloads.py` and `localtube/jobs.py`: download execution and background job management.
- `localtube/presentation.py`: template setup, formatting and shared page context.
- `localtube/routes/`: page, API and file-serving routers.
- `localtube/web.py`: application composition and lifespan startup.
- `video_filters.py`: range validation, language normalization, and shared filter queries.
- `video_groups.py` and `query_indexes.py`: shared video resolution, grouping, and matching SQLite indexes.
- `index_cache.py`: per-directory filename lookups and incremental file fingerprints.
- `templates/` and `static/`: interface pages, styles, and JavaScript.
- `localtube.service`: an example systemd service with paths from the original installation; adjust them before use.

Importing `app` creates the application without opening or modifying the catalog. The application's lifespan initializes and upgrades the database before the server becomes ready, running database setup outside the event loop. The `serve` command uses that same startup path; `reindex` initializes the database when its scan starts. Each operation manages its own SQLite connections, and completed startup or shutdown does not delete catalog data. Background job history and worker behavior remain process-local.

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

The suite covers indexing and rollback, stable watch links, search, combined filters, sorting, pagination, page rendering, subtitles, file access boundaries, and download selection and failure recovery. Application checks exercise lifespan initialization and failures, command-line configuration, and real ASGI requests for pages, local assets, file downloads, byte ranges and API errors. Query-index checks compare real grouped browsing results, query plans and SQLite instruction counts rather than elapsed time. It uses temporary SQLite databases and sample libraries. Downloads and background workers are simulated; the tests do not access your media, cookies, or external services. The tests use the standard-library `unittest` runner and need only the application's dependencies.

With Node.js 22 or later, run the interface checks:

```bash
node --test tests/*.cjs
```

These checks cover keyboard navigation, request handling, download progress, retry feedback, and incremental reindex controls using a simulated page and server. They require no npm packages or browser installation. They do not verify real browser playback or codec compatibility.

GitHub Actions runs both suites on pushes and pull requests, and supports manual runs. The workflow checks Python 3.10 and 3.14, and Node.js 22 and 24.
