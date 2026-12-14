"""XLSX extractor — renders spreadsheets as tab-separated text per sheet."""
from __future__ import annotations

from io import BytesIO
from typing import List, Set

from app.services.extraction_limits import ExtractedText, ExtractionLimitError
from app.services.extractors.base import BaseExtractor, ExtractResult


class XlsxExtractor(BaseExtractor):
    """Extracts text from XLSX files, rendering each sheet as tab-separated rows."""

    @property
    def extensions(self) -> Set[str]:
        return {"xlsx"}

    @property
    def kind(self) -> str:
        return "xlsx"

    def extract(self, data: bytes, filename: str) -> ExtractResult:
        warnings: List[str] = []
        text = ""
        try:
            from openpyxl import load_workbook  # type: ignore

            wb = load_workbook(BytesIO(data), data_only=True, read_only=True)
            output = ExtractedText()
            try:
                for ws in wb.worksheets:
                    output.write(f"# Sheet: {ws.title}\n")
                    # Some producers declare the entire grid as the used range.
                    # Read the cells actually present in the sheet XML.
                    ws.reset_dimensions()
                    for row in ws.iter_rows(values_only=True):
                        output.write("\t".join("" if v is None else str(v) for v in row) + "\n")
                    output.write("\n")
            finally:
                wb.close()
            text = output.getvalue().strip()
        except ExtractionLimitError:
            raise
        except Exception as e:
            warnings.append(f"XLSX extraction failed: {e!r}")
            text = ""

        return ExtractResult(text=text, kind="xlsx", meta={}, warnings=warnings)
