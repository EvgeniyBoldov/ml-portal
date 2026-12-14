"""Local PDF extraction, retaining page boundaries and completeness metadata."""
from __future__ import annotations

from io import BytesIO

from app.services.extraction_limits import ExtractedText, ExtractionLimitError
from app.services.extractors.base import BaseExtractor, ExtractResult


class PdfExtractor(BaseExtractor):
    @property
    def extensions(self) -> set[str]:
        return {"pdf"}

    @property
    def kind(self) -> str:
        return "pdf"

    def extract(self, data: bytes, filename: str) -> ExtractResult:
        warnings: list[str] = []
        failed_pages = 0
        pages = 0
        spans = []
        output = ExtractedText()
        try:
            from pypdf import PdfReader

            reader = PdfReader(BytesIO(data))
            for page in reader.pages:
                pages += 1
                try:
                    text = page.extract_text() or ""
                except Exception:
                    failed_pages += 1
                    continue
                if pages - failed_pages > 1:
                    output.write("\n\n")
                start = output.tell()
                output.write(text)
                spans.append({"kind": "page", "number": pages, "start": start, "end": output.tell()})
        except ExtractionLimitError:
            raise
        except Exception as exc:
            warnings.append(f"PDF extraction failed ({type(exc).__name__})")
            return ExtractResult(text="", kind=self.kind, meta={"source_complete": False}, warnings=warnings)

        if failed_pages:
            warnings.append(f"PDF extraction skipped {failed_pages} page(s)")
        if not output.getvalue().strip():
            warnings.append("PDF has no extractable text; OCR may be required")
        return ExtractResult(text=output.getvalue(), kind=self.kind,
                             meta={"pages": pages, "source_complete": failed_pages == 0, "page_spans": spans}, warnings=warnings)
