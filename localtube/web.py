"""Compose the FastAPI application and initialize its catalog at startup."""

from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool

from . import config, database
from .routes import create_router


@asynccontextmanager
async def lifespan(application: FastAPI):
    await run_in_threadpool(database.init_db, reset=False)
    yield


def create_app() -> FastAPI:
    application = FastAPI(title="LocalTube", lifespan=lifespan)
    application.mount(
        "/static", StaticFiles(directory=str(config.APP_DIR / "static")), name="static",
    )
    application.include_router(create_router())
    return application
