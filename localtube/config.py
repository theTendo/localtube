"""Environment-backed configuration and shared media/schema constants."""

from __future__ import annotations

import os
import re
from pathlib import Path


APP_DIR = Path(__file__).resolve().parent.parent
ROOT = Path(
    os.environ.get("YT_ROOT", "/media/tendo/22TB_HDD_1/scraps/youtube")
).expanduser().resolve()
DB_PATH = Path(
    os.environ.get("YTWEB_DB", str(APP_DIR / "ytweb.sqlite3"))
).expanduser().resolve()
PAGE_SIZE = int(os.environ.get("YTWEB_PAGE_SIZE", "60"))
INCLUDE_CONFLICTS = os.environ.get("YTWEB_INCLUDE_CONFLICTS", "0").lower() in {
    "1", "true", "yes", "on"
}
MAX_THUMB_BYTES = int(os.environ.get("YTWEB_MAX_THUMB_BYTES", "900000"))
YT_DLP_BIN = os.environ.get("YT_DLP_BIN", "yt-dlp")
YT_DLP_JS_RUNTIMES = os.environ.get("YT_DLP_JS_RUNTIMES", "node,deno")
YT_DLP_COOKIES_FROM_BROWSER = os.environ.get("YT_DLP_COOKIES_FROM_BROWSER", "")
YT_DLP_COOKIES_FILE = os.environ.get("YT_DLP_COOKIES_FILE", "")
YT_DLP_EXTRACTOR_ARGS = os.environ.get("YT_DLP_EXTRACTOR_ARGS", "")
DOWNLOAD_JOB_HISTORY = int(os.environ.get("YTWEB_DOWNLOAD_JOB_HISTORY", "120"))
DOWNLOAD_RESULT_HISTORY = int(os.environ.get("YTWEB_DOWNLOAD_RESULT_HISTORY", "50"))
REINDEX_JOB_HISTORY = int(os.environ.get("YTWEB_REINDEX_JOB_HISTORY", "12"))
REINDEX_LOG_HISTORY = int(os.environ.get("YTWEB_REINDEX_LOG_HISTORY", "400"))
REINDEX_ISSUE_HISTORY = 400
DOWNLOAD_OUTPUT_PREFIX = "LOCALTUBE_MEDIA:"
PAID_YOUTUBE_NOTICE = re.compile(
    r"^\s*Available\s+(?:only\s+)?with\s+YouTube\s+(?:Premium|Red)\b",
    re.IGNORECASE | re.MULTILINE,
)
VIDEO_EXTS = [
    "mkv", "mp4", "webm", "mov", "avi", "m4v", "flv", "ts", "m2ts", "mpg", "mpeg"
]
AUDIO_EXTS = ["m4a", "mp3", "opus", "ogg", "wav", "flac"]
MEDIA_EXTS = VIDEO_EXTS + AUDIO_EXTS
IMAGE_EXTS = ["jpg", "jpeg", "png", "webp", "avif"]
TEXT_EXTS = ["srt", "vtt", "ass", "ssa", "json", "txt"]
VIDEO_COLS = [
    "source_kind",
    "collection_name",
    "collection_rel",
    "info_rel",
    "media_rel",
    "thumb_rel",
    "title",
    "uploader",
    "channel",
    "channel_id",
    "youtube_id",
    "duration",
    "upload_date",
    "timestamp",
    "view_count",
    "description",
    "webpage_url",
    "filename",
    "basename",
    "ext",
    "width",
    "height",
    "filesize",
    "mtime",
    "is_collection_meta",
    "is_conflict",
    "tags",
    "categories",
    "language",
    "has_subtitles",
    "is_paywalled",
]
DEFAULT_EXEC_PATH_PARTS = [
    str(Path.home() / ".local" / "bin"),
    str(Path.home() / ".local" / "pipx" / "venvs" / "yt-dlp" / "bin"),
    "/home/tendo/.local/bin",
    "/home/tendo/.local/pipx/venvs/yt-dlp/bin",
    "/usr/local/sbin",
    "/usr/local/bin",
    "/usr/sbin",
    "/usr/bin",
    "/sbin",
    "/bin",
]
