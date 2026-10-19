"""yt-dlp discovery, verified downloads and catalog refreshes."""

from __future__ import annotations

import functools
import json
import os
import re
import shutil
import sqlite3
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import common, config, media as media_files, metadata as video_metadata


def yt_exec_env() -> Dict[str, str]:
    env = dict(os.environ)
    current_parts = [p for p in env.get("PATH", "").split(":") if p]
    merged: List[str] = []
    seen: set[str] = set()

    for p in current_parts + config.DEFAULT_EXEC_PATH_PARTS:
        if p and p not in seen:
            seen.add(p)
            merged.append(p)

    env["PATH"] = ":".join(merged)
    return env


def resolve_yt_dlp_bin() -> Optional[str]:
    configured = config.YT_DLP_BIN.strip()
    configured_path = Path(configured).expanduser() if configured else None

    candidates: List[str] = []

    def add_candidate(path_like: Path | str) -> None:
        p = Path(path_like).expanduser()
        if p.is_file() and os.access(p, os.X_OK):
            s = str(p)
            if s not in candidates:
                candidates.append(s)

    if configured and configured_path and configured_path.is_absolute():
        add_candidate(configured_path)

    add_candidate(Path.home() / ".local" / "bin" / "yt-dlp")
    add_candidate("/home/tendo/.local/bin/yt-dlp")
    add_candidate(Path.home() / ".local" / "pipx" / "venvs" / "yt-dlp" / "bin" / "yt-dlp")
    add_candidate("/home/tendo/.local/pipx/venvs/yt-dlp/bin/yt-dlp")

    if configured and configured not in {"yt-dlp"}:
        found_cfg = shutil.which(configured)
        if found_cfg:
            add_candidate(found_cfg)

    found_default = shutil.which("yt-dlp")
    if found_default:
        add_candidate(found_default)

    add_candidate("/usr/local/bin/yt-dlp")

    if not candidates:
        return None

    scored: List[Tuple[int, str]] = []
    for c in candidates:
        score = 0
        if c.endswith("/.local/bin/yt-dlp"):
            score += 20
        if c == "/usr/local/bin/yt-dlp":
            score -= 10
        if configured and configured_path and str(configured_path) == c:
            score += 2

        caps = inspect_yt_dlp_capabilities(c)
        if caps.get("has_ejs"):
            score += 100
        if caps.get("has_js_runtime"):
            score += 50

        scored.append((score, c))

    scored.sort(key=lambda x: x[0], reverse=True)
    return scored[0][1]


@functools.lru_cache(maxsize=16)
def inspect_yt_dlp_capabilities(bin_path: str) -> Dict[str, Any]:
    try:
        proc = subprocess.run(
            [bin_path, "-v"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=12,
            env=yt_exec_env(),
        )
    except Exception:
        return {
            "has_ejs": False,
            "has_js_runtime": False,
        }

    out = (proc.stdout or "").lower()
    has_ejs = ("yt_dlp_ejs" in out) or ("yt-dlp-ejs" in out)
    has_js_runtime = False

    for line in out.splitlines():
        if "js runtime" not in line:
            continue
        if "none" in line:
            has_js_runtime = False
        else:
            has_js_runtime = True
        break

    return {
        "has_ejs": has_ejs,
        "has_js_runtime": has_js_runtime,
    }


def parse_csv_tokens(raw: str) -> List[str]:
    return [x.strip() for x in raw.split(",") if x.strip()]


def resolve_js_runtimes() -> List[str]:
    tokens = parse_csv_tokens(str(config.YT_DLP_JS_RUNTIMES or "").strip())
    if not tokens:
        tokens = ["node", "deno"]

    resolved: List[str] = []
    seen: set[str] = set()

    for token in tokens:
        runtime = token
        path = ""
        if ":" in token:
            runtime, path = token.split(":", 1)
            runtime = runtime.strip()
            path = path.strip()

        if not runtime:
            continue

        if path:
            p = Path(path).expanduser()
            if p.is_file() and os.access(p, os.X_OK):
                value = f"{runtime}:{p}"
                if value not in seen:
                    seen.add(value)
                    resolved.append(value)
            continue

        found = shutil.which(runtime)
        if found:
            value = f"{runtime}:{found}"
            if value not in seen:
                seen.add(value)
                resolved.append(value)
            continue

        # PATH may be minimal under services; check common absolute paths.
        common_candidates = [
            Path(f"/usr/bin/{runtime}"),
            Path(f"/usr/local/bin/{runtime}"),
            Path(f"/bin/{runtime}"),
        ]
        if runtime == "node":
            nvm_root = (Path.home() / ".nvm" / "versions" / "node")
            if nvm_root.is_dir():
                common_candidates.extend(sorted(nvm_root.glob("*/bin/node"), reverse=True))

        for c in common_candidates:
            if c.is_file() and os.access(c, os.X_OK):
                value = f"{runtime}:{c}"
                if value not in seen:
                    seen.add(value)
                    resolved.append(value)
                break

    return resolved


def resolve_cookies_args() -> List[str]:
    browser = str(config.YT_DLP_COOKIES_FROM_BROWSER or "").strip()
    if browser:
        return ["--cookies-from-browser", browser]

    cookie_file = str(config.YT_DLP_COOKIES_FILE or "").strip()
    if cookie_file:
        p = Path(cookie_file).expanduser()
        if p.is_file():
            return ["--cookies", str(p)]

    # Auto-detect Firefox cookies when no explicit cookie option is set.
    firefox_profiles = (Path.home() / ".mozilla" / "firefox")
    if firefox_profiles.is_dir():
        return ["--cookies-from-browser", "firefox"]

    return []


def resolve_extractor_args() -> List[str]:
    value = str(config.YT_DLP_EXTRACTOR_ARGS or "").strip()
    if not value:
        return []
    return ["--extractor-args", value]


def build_retry_download_cmd(url: str, output_template: Optional[str] = None) -> List[str]:
    yt_bin = resolve_yt_dlp_bin()
    if not yt_bin:
        raise RuntimeError(
            "yt-dlp binary not found. Set YT_DLP_BIN or install yt-dlp in PATH."
        )

    cmd = [
        yt_bin,
        "-i",
        "--no-playlist",
        "--add-metadata",
        "--embed-subs",
        "--sub-langs",
        "all,-live_chat",
        "--sub-format",
        "srt/vtt/best",
        "--format",
        "bestvideo*+bestaudio/best",
        "--merge-output-format",
        "mkv",
        "--restrict-filenames",
        "--write-all-thumbnails",
        "--write-info-json",
        "--no-simulate",
        "--print",
        'after_move:' + config.DOWNLOAD_OUTPUT_PREFIX + '{"id":%(id)j,"filepath":%(filepath)j}',
        "--output",
        output_template or "%(title)s__%(id)s.%(ext)s",
    ]

    js_runtimes = resolve_js_runtimes()
    if js_runtimes:
        cmd.extend(["--js-runtimes", ",".join(js_runtimes)])

    cmd.extend(resolve_extractor_args())
    cmd.extend(resolve_cookies_args())
    cmd.append(url)
    return cmd


def extract_video_url_from_info(info_rel: str) -> Optional[str]:
    info_file = (config.ROOT / info_rel).resolve()
    try:
        info_file.relative_to(config.ROOT)
    except ValueError:
        return None

    if not info_file.is_file():
        return None

    try:
        with info_file.open("r", encoding="utf-8", errors="replace") as f:
            data = json.load(f)
    except Exception:
        return None

    for key in ("webpage_url", "original_url"):
        value = data.get(key)
        if isinstance(value, str) and value.startswith(("http://", "https://")):
            return value

    vid = str(data.get("id") or "").strip()
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", vid):
        return f"https://www.youtube.com/watch?v={vid}"

    return None


def retry_target_url(video: Dict[str, Any]) -> Optional[str]:
    webpage_url = str(video.get("webpage_url") or "").strip()
    if webpage_url.startswith(("http://", "https://")):
        return webpage_url

    youtube_id = str(video.get("youtube_id") or "").strip()
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", youtube_id):
        return f"https://www.youtube.com/watch?v={youtube_id}"

    info_rel = str(video.get("info_rel") or "").strip()
    if info_rel:
        return extract_video_url_from_info(info_rel)

    return None


def output_tail(text: str, lines: int = 3) -> str:
    items = [line.strip() for line in text.splitlines() if line.strip()]
    if not items:
        return ""
    return " | ".join(items[-lines:])


def verified_media_path(path: Path, collection_dir: Path) -> Optional[Path]:
    try:
        resolved = path.resolve()
        resolved.relative_to(config.ROOT)
        resolved.relative_to(collection_dir)
        if (
            resolved.suffix.lower().lstrip(".") in config.MEDIA_EXTS
            and not re.search(r"\.f\d+$", resolved.stem)
            and resolved.is_file()
            and resolved.stat().st_size > 0
        ):
            return resolved
    except (OSError, ValueError):
        pass
    return None


def downloaded_media_path(
    output: str, video: Dict[str, Any], collection_dir: Path,
) -> Optional[Path]:
    reported = False
    for line in reversed(output.splitlines()):
        if not line.startswith(config.DOWNLOAD_OUTPUT_PREFIX):
            continue
        reported = True
        try:
            result = json.loads(line[len(config.DOWNLOAD_OUTPUT_PREFIX):])
            if not isinstance(result, dict) or not isinstance(result.get("filepath"), str):
                continue
            if video.get("youtube_id") and str(result.get("id")) != video["youtube_id"]:
                continue
            path = Path(result["filepath"])
            candidate = verified_media_path(collection_dir / path, collection_dir)
            if candidate:
                return candidate
        except (ValueError, TypeError):
            continue
    if reported:
        return None

    info_file = config.ROOT / video["info_rel"]
    for parent in dict.fromkeys([info_file.parent, collection_dir]):
        candidate = media_files.find_media_file(
            parent, media_files.info_stem(info_file), media_files.dir_names(parent, {}), video.get("youtube_id"),
        )
        if candidate and (verified := verified_media_path(candidate, collection_dir)):
            return verified
    return None


def refresh_video_state(
    con: sqlite3.Connection, video: Dict[str, Any], media_file: Optional[Path] = None,
) -> None:
    info_rel = str(video.get("info_rel") or "")
    if not info_rel:
        return

    info_file = (config.ROOT / info_rel).resolve()
    try:
        info_file.relative_to(config.ROOT)
    except ValueError:
        return

    if not info_file.is_file():
        return

    names = media_files.dir_names(info_file.parent, cache={})
    stem = media_files.info_stem(info_file)
    collection_dir = media_files.safe_collection_path(video["collection_rel"])
    if media_file is None:
        media_file = downloaded_media_path("", video, collection_dir)
    if media_file is None or verified_media_path(media_file, collection_dir) is None:
        raise RuntimeError("No complete local media file was found. Retry the download.")
    thumb_file = media_files.find_thumbnail(info_file.parent, stem, names)
    if thumb_file is None:
        thumb_file = media_files.find_thumbnail(media_file.parent, media_file.stem, media_files.dir_names(media_file.parent, {}))

    try:
        info_stat = info_file.stat()
    except OSError:
        return

    media_stat = None
    if media_file:
        try:
            media_stat = media_file.stat()
        except OSError:
            media_file = None

    mtime = int(info_stat.st_mtime)
    filesize = None
    ext = common.clean_text(video.get("ext"), 32)

    if media_stat:
        mtime = int(max(mtime, media_stat.st_mtime))
        filesize = int(media_stat.st_size)
        ext = common.clean_text(media_file.suffix.lstrip("."), 32) if media_file else ext

    with info_file.open("r", encoding="utf-8") as stream:
        metadata = json.load(stream)
    filter_metadata = video_metadata.media_filter_metadata(metadata, info_file, media_file, {})

    con.execute(
        """
        UPDATE videos
        SET
            media_rel = ?,
            thumb_rel = ?,
            ext = ?,
            filesize = ?,
            mtime = ?,
            filename = ?,
            language = ?,
            has_subtitles = ?,
            is_paywalled = ?
        WHERE id = ?
        """,
        (
            media_files.relpath(media_file) if media_file else None,
            media_files.relpath(thumb_file) if thumb_file else None,
            ext,
            filesize,
            mtime,
            media_file.name if media_file else video.get("filename"),
            filter_metadata["language"],
            filter_metadata["has_subtitles"],
            int(video_metadata.metadata_is_paywalled(metadata)),
            int(video["id"]),
        ),
    )
    con.execute("DELETE FROM index_file_state WHERE info_rel = ?", (info_rel,))
    con.execute(
        "INSERT OR REPLACE INTO index_settings (key, value) VALUES ('generation', ?)",
        (uuid.uuid4().hex,),
    )


def try_download_video(video: Dict[str, Any]) -> Tuple[Optional[Path], str]:
    target_url = retry_target_url(video)
    if not target_url:
        return None, "Missing YouTube URL in metadata. Check the info.json file and retry."

    collection_rel = str(video.get("collection_rel") or "").strip()
    if not collection_rel:
        return None, "Missing collection path. Run reindexing and retry."

    collection_dir = media_files.safe_collection_path(collection_rel)
    info_file = (config.ROOT / video["info_rel"]).resolve()
    try:
        output_stem = (info_file.parent / media_files.info_stem(info_file)).relative_to(collection_dir)
    except ValueError as exc:
        raise RuntimeError("Metadata path is outside its collection") from exc
    output_template = output_stem.as_posix().replace("%", "%%") + ".%(ext)s"
    cmd = build_retry_download_cmd(target_url, output_template=output_template)

    started = time.time()
    proc = subprocess.run(
        cmd,
        cwd=str(collection_dir),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        env=yt_exec_env(),
    )
    elapsed = time.time() - started

    full_out = proc.stdout or ""

    retried_without_extractor_args = False

    if (
        proc.returncode != 0
        and "Only images are available for download" in full_out
        and "--extractor-args" in cmd
    ):
        retried_without_extractor_args = True
        retry_cmd: List[str] = []
        skip_next = False
        for token in cmd:
            if skip_next:
                skip_next = False
                continue
            if token == "--extractor-args":
                skip_next = True
                continue
            retry_cmd.append(token)

        proc_retry = subprocess.run(
            retry_cmd,
            cwd=str(collection_dir),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            env=yt_exec_env(),
        )
        proc = proc_retry
        full_out = proc.stdout or ""
        elapsed = time.time() - started

    if proc.returncode != 0:
        detail = output_tail(proc.stdout or "", lines=4)
        hints: List[str] = []
        resolved_js = resolve_js_runtimes()
        hints.append(f"yt-dlp: {cmd[0]}")
        if retried_without_extractor_args:
            hints.append("retry without extractor-args was attempted")
        caps = inspect_yt_dlp_capabilities(cmd[0])
        hints.append(
            f"caps: ejs={'yes' if caps.get('has_ejs') else 'no'},js={'yes' if caps.get('has_js_runtime') else 'no'}"
        )
        if "No supported JavaScript runtime could be found" in full_out:
            hints.append(
                "install node/deno or set YT_DLP_JS_RUNTIMES to an available runtime"
            )
            hints.append(
                f"resolved JS runtimes: {','.join(resolved_js) if resolved_js else 'none'}"
            )
        if "Sign in to confirm you" in full_out and "not a bot" in full_out:
            hints.append(
                "set YT_DLP_COOKIES_FROM_BROWSER or YT_DLP_COOKIES_FILE for YouTube auth"
            )
        hint_text = ""
        if hints:
            hint_text = " | Hint: " + " ; ".join(hints)
        if detail:
            return None, f"yt-dlp exit {proc.returncode}: {detail}{hint_text}"
        return None, f"yt-dlp exit {proc.returncode}{hint_text}"

    media_file = downloaded_media_path(full_out, video, collection_dir)
    if media_file is None:
        return None, (
            "yt-dlp finished, but no complete matching media file was found. "
            "Check the download output, disk space and permissions, then retry."
        )
    return media_file, f"Verified local media ({elapsed:.1f}s)"
