"""Local media serving and health endpoints."""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse, PlainTextResponse

from .. import config

router = APIRouter()


def safe_file_path(rel_path: str) -> Path:
    p = (config.ROOT / rel_path).resolve()

    try:
        p.relative_to(config.ROOT)
    except ValueError:
        raise HTTPException(status_code=404, detail="Invalid path")

    if not p.is_file():
        raise HTTPException(status_code=404, detail="File not found")

    return p


def allowed_to_serve(p: Path) -> bool:
    lower = p.name.lower()
    for ext in config.IMAGE_EXTS + config.MEDIA_EXTS + config.TEXT_EXTS:
        if lower.endswith("." + ext) or f".{ext}." in lower:
            return True
    return False


@router.get("/file/{rel_path:path}", name="media_file")
def media_file(rel_path: str, download: int = 0):
    p = safe_file_path(rel_path)

    if not allowed_to_serve(p):
        raise HTTPException(status_code=403, detail="File type not served")

    if download:
        return FileResponse(str(p), filename=p.name)

    return FileResponse(str(p))


@router.get("/health")
def health():
    return PlainTextResponse("ok")
