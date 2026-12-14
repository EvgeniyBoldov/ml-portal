"""CSV extractor — renders CSV as tab-separated text."""
from __future__ import annotations

import csv
from io import StringIO
from typing import Set

from app.services.extraction_limits import ExtractedText
from app.services.extractors.base import BaseExtractor, ExtractResult
from app.services.extractors.text import _decode_best_effort


class CsvExtractor(BaseExtractor):
    """Extracts and renders CSV files as tab-separated plain text."""

    @property
    def extensions(self) -> Set[str]:
        return {"csv"}

    @property
    def kind(self) -> str:
        return "csv"

    def extract(self, data: bytes, filename: str) -> ExtractResult:
        text, enc, warn = _decode_best_effort(data)
        output = ExtractedText()
        try:
            sniffer = csv.Sniffer()
            dialect = sniffer.sniff(text[:10000])
        except Exception:
            dialect = csv.excel
        reader = csv.reader(StringIO(text, newline=""), dialect=dialect)
        for index, row in enumerate(reader):
            if index:
                output.write("\n")
            output.write("\t".join(row))
        return ExtractResult(
            text=output.getvalue(),
            kind=f"csv({enc})",
            meta={"encoding": enc},
            warnings=warn,
        )
