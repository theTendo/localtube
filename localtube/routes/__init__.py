"""HTTP routers grouped by pages, background-job APIs and local files."""

from __future__ import annotations

from fastapi import APIRouter

from . import api, files, pages


def create_router() -> APIRouter:
    router = APIRouter()
    router.include_router(pages.router)
    router.include_router(api.router)
    router.include_router(files.router)
    return router
