"""Validated, shareable filters used by browsing and bulk downloads."""

from dataclasses import dataclass, fields
import math
import re
from typing import Any, Mapping, Optional


# Query values use the units shown in the interface, rather than storage units.
FILTER_RANGES = (
    {"key": "duration", "label": "Duration (minutes)", "min": 0, "max": 1000000, "step": "any"},
    {"key": "year", "label": "Upload year", "min": 1900, "max": 9999, "step": "1"},
    {"key": "resolution", "label": "Resolution (short edge, px)", "min": 1, "max": 100000, "step": "1"},
    {"key": "size", "label": "File size (MiB)", "min": 0, "max": 1000000000, "step": "any"},
)

LANGUAGE_NAMES = {
    "ar": "Arabic", "zh": "Chinese", "nl": "Dutch", "en": "English",
    "fr": "French", "de": "German", "hi": "Hindi", "it": "Italian",
    "ja": "Japanese", "ko": "Korean", "pl": "Polish", "pt": "Portuguese",
    "ru": "Russian", "es": "Spanish", "uk": "Ukrainian",
}


def normalize_language(value: Any) -> Optional[str]:
    if not isinstance(value, str):
        return None
    code = value.strip().lower().replace("_", "-")
    return code if re.fullmatch(r"[a-z]{2,3}(?:-[a-z0-9]{2,8})*", code) else None


def language_label(code: str) -> str:
    base = code.split("-", 1)[0]
    name = LANGUAGE_NAMES.get(base, code)
    return f"{name} ({code})" if code != base else name


@dataclass(frozen=True)
class VideoFilters:
    duration_min: Optional[float] = None
    duration_max: Optional[float] = None
    year_min: Optional[int] = None
    year_max: Optional[int] = None
    resolution_min: Optional[int] = None
    resolution_max: Optional[int] = None
    size_min: Optional[float] = None
    size_max: Optional[float] = None
    language: str = ""
    subtitles: str = ""

    @classmethod
    def from_query(cls, query: Mapping[str, str]) -> "VideoFilters":
        values: dict[str, Any] = {}
        for spec in FILTER_RANGES:
            for bound in ("min", "max"):
                key = f"{spec['key']}_{bound}"
                raw = query.get(key, "").strip()
                if not raw:
                    continue
                try:
                    number = float(raw)
                except ValueError:
                    raise ValueError(f"{spec['label']} must be a number.") from None
                if not math.isfinite(number) or not spec["min"] <= number <= spec["max"]:
                    raise ValueError(f"{spec['label']} must be between {spec['min']} and {spec['max']}.")
                if spec["step"] == "1":
                    if not number.is_integer():
                        raise ValueError(f"{spec['label']} must be a whole number.")
                    number = int(number)
                values[key] = number
            low, high = values.get(f"{spec['key']}_min"), values.get(f"{spec['key']}_max")
            if low is not None and high is not None and low > high:
                raise ValueError(f"{spec['label']}: the minimum must not exceed the maximum.")

        raw_language = query.get("language", "").strip()
        if raw_language:
            language = normalize_language(raw_language)
            if language is None:
                raise ValueError("Choose a valid audio language code, such as en or es.")
            values["language"] = language
        subtitles = query.get("subtitles", "").strip()
        if subtitles not in {"", "yes", "no"}:
            raise ValueError("Subtitles must be any, with local files, or without local files.")
        values["subtitles"] = subtitles
        return cls(**values)

    def query_values(self) -> dict[str, str]:
        values = {}
        for field in fields(self):
            value = getattr(self, field.name)
            if value is not None and value != "":
                values[field.name] = format(value, ".15g") if isinstance(value, float) else str(value)
        return values

    @property
    def active_count(self) -> int:
        return sum(
            getattr(self, f"{spec['key']}_min") is not None
            or getattr(self, f"{spec['key']}_max") is not None
            for spec in FILTER_RANGES
        ) + bool(self.language) + bool(self.subtitles)

    def sql(self) -> tuple[list[str], list[Any]]:
        clauses, params = [], []
        expressions = {
            "duration": ("duration", 60),
            "year": ("""CASE WHEN upload_date GLOB '[0-9][0-9][0-9][0-9]*'
                THEN CAST(substr(upload_date, 1, 4) AS INTEGER)
                ELSE CAST(strftime('%Y', timestamp, 'unixepoch') AS INTEGER) END""", 1),
            "resolution": ("CASE WHEN width > 0 AND height > 0 THEN MIN(width, height) ELSE NULLIF(height, 0) END", 1),
            "size": ("filesize", 1024 * 1024),
        }
        for key, (expression, multiplier) in expressions.items():
            for bound, operator in (("min", ">="), ("max", "<=")):
                value = getattr(self, f"{key}_{bound}")
                if value is not None:
                    clauses.append(f"({expression}) {operator} ?")
                    params.append(value * multiplier)
        if self.language == "und":
            clauses.append("(language IS NULL OR language = '' OR language = 'und')")
        elif self.language:
            clauses.append("(language = ? OR language LIKE ?)")
            params.extend([self.language, self.language + "-%"])
        if self.subtitles:
            clauses.append("has_subtitles = ?")
            params.append(1 if self.subtitles == "yes" else 0)
        return clauses, params
