"""Process-wide extractor and input handling shared by the API and the MCP server."""

from __future__ import annotations

from functools import cache
from pathlib import Path
from typing import Literal

from docfunnel.config import Settings, build_extractor
from docfunnel.extractor import Extractor


@cache
def get_settings() -> Settings:
    return Settings.from_env()


@cache
def get_extractor() -> Extractor:
    return build_extractor(get_settings())


class InputPathError(ValueError):
    """A requested input path is not allowed (``forbidden``) or does not exist (``missing``)."""

    def __init__(self, message: str, reason: Literal["forbidden", "missing"]) -> None:
        super().__init__(message)
        self.reason = reason


def resolve_input_path(path: str, settings: Settings) -> Path:
    """A file inside ``DOCFUNNEL_INPUT_DIR``; path input is off when that is unset."""
    if settings.input_dir is None:
        raise InputPathError(
            "file input is disabled; set DOCFUNNEL_INPUT_DIR to enable it", "forbidden"
        )
    root = settings.input_dir.resolve()
    candidate = (root / path).resolve()
    if not candidate.is_relative_to(root):
        raise InputPathError("path escapes the input directory", "forbidden")
    if not candidate.is_file():
        raise InputPathError(f"file not found: {path}", "missing")
    return candidate
