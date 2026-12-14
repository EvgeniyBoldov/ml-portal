"""Budgets shared by document extraction and its local parsers."""
from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass
from io import StringIO

from app.core.config import Settings


class ExtractionLimitError(ValueError):
    """The document cannot be extracted in full within the configured budget."""


@dataclass(frozen=True)
class ExtractionLimits:
    max_chars: int
    max_pages: int
    max_archive_entries: int
    max_expanded_bytes: int
    max_response_bytes: int

    @classmethod
    def from_settings(cls, settings: Settings) -> ExtractionLimits:
        return cls(
            max_chars=settings.DOCUMENT_EXTRACT_MAX_CHARS,
            max_pages=settings.DOCUMENT_EXTRACT_MAX_PAGES,
            max_archive_entries=settings.DOCUMENT_EXTRACT_MAX_ARCHIVE_ENTRIES,
            max_expanded_bytes=settings.DOCUMENT_EXTRACT_MAX_EXPANDED_BYTES,
            max_response_bytes=settings.DOCLING_MAX_RESPONSE_BYTES,
        )


# Registry extensions retain their existing extract(data, filename) signature.
# The service sets this budget for the current local call, including fallbacks.
local_text_limit: ContextVar[int | None] = ContextVar("local_text_limit", default=None)


def check_text_length(size: int, limit: int | None) -> None:
    if limit is not None and size > limit:
        raise ExtractionLimitError(f"Extracted document exceeds the limit of {limit} characters")


class ExtractedText(StringIO):
    def write(self, text: str) -> int:
        check_text_length(self.tell() + len(text), local_text_limit.get())
        return super().write(text)
