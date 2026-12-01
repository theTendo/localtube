# LocalTube

LocalTube gives you a local website for your `yt-dlp` downloads. Search your library, browse channels and playlists, and play videos from disk.

![LocalTube home page with recently updated collections and a grid of videos](docs/screenshots/home.png)

<details>
<summary>See the Collections and Playlists screens</summary>

![Collections page showing channel and playlist cards](docs/screenshots/collections.png)

![Playlists page showing playlists with colorful striped thumbnails](docs/screenshots/playlists.png)

</details>

## Quick start

You’ll need Python 3.10 or later. Replace `/path/to/your/library` with the folder that contains `channels/` or `playlists/` and their `yt-dlp` metadata (`*.info.json`). See the [example folder layout](docs/guide.md#library-layout).

```bash
git clone https://github.com/theTendo/localtube.git
cd localtube
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt

python app.py --root /path/to/your/library reindex
python app.py --root /path/to/your/library serve
```

Open <http://127.0.0.1:8090>. When you add files to your library, use **Reindex** in the sidebar to pick them up.

The [LocalTube guide](docs/guide.md) covers filters, missing downloads, configuration, and tests.
