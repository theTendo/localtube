"""Small value conversion helpers shared across catalog services."""

from __future__ import annotations

import json
import sqlite3
from typing import Any, Dict, Iterable, List, Optional


def as_int(value: Any) -> Optional[int]:
    if value is None or value == "":
        return None
    try:
        return int(float(value))
    except Exception:
        return None


def clean_text(value: Any, max_len: int = 20000) -> Optional[str]:
    if value is None:
        return None
    s = str(value).replace("\x00", "")
    if len(s) > max_len:
        s = s[:max_len]
    return s


def compact_json(value: Any, max_len: int = 20000) -> Optional[str]:
    if value is None:
        return None
    try:
        s = json.dumps(value, ensure_ascii=False)
    except Exception:
        return None
    return s[:max_len]


def rows_to_dicts(rows: Iterable[sqlite3.Row]) -> List[Dict[str, Any]]:
    return [dict(r) for r in rows]
