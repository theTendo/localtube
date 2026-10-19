#!/usr/bin/env python3
"""Compatibility entry points for python app.py and uvicorn app:app."""

from localtube.cli import main
from localtube.web import create_app

app = create_app()


if __name__ == "__main__":
    main(app)
