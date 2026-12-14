"""DOCX extractor with style-aware markdown conversion."""
from __future__ import annotations

import re
from io import BytesIO
from typing import List, Set

from app.core.logging import get_logger
from app.services.extraction_limits import ExtractedText, ExtractionLimitError
from app.services.extractors.base import BaseExtractor, ExtractResult

logger = get_logger(__name__)


class DocxExtractor(BaseExtractor):
    """Extracts text from DOCX files preserving headings, lists, and tables."""

    @property
    def extensions(self) -> Set[str]:
        return {"docx"}

    @property
    def kind(self) -> str:
        return "docx"

    def extract(self, data: bytes, filename: str) -> ExtractResult:
        warnings: List[str] = []
        text = ""
        try:
            from docx import Document  # type: ignore

            doc = Document(BytesIO(data))
            output = ExtractedText()

            # Process paragraphs with style awareness
            for p in doc.paragraphs:
                if not p.text:
                    continue

                style_name = p.style.name if p.style else ""
                p_text = p.text.strip()

                # Map styles to Markdown
                if style_name.startswith("Heading 1"):
                    output.write(f"\n# {p_text}\n\n")
                elif style_name.startswith("Heading 2"):
                    output.write(f"\n## {p_text}\n\n")
                elif style_name.startswith("Heading 3"):
                    output.write(f"\n### {p_text}\n\n")
                elif style_name.startswith("List"):
                    output.write(f"- {p_text}\n")
                else:
                    output.write(p_text + "\n")

            # Process tables (simple conversion to text/tabs)
            for t in doc.tables:
                output.write("\n\n")
                for row in t.rows:
                    cells = [c.text.strip().replace("\n", " ") for c in row.cells]
                    if any(cells):
                        output.write("| " + " | ".join(cells) + " |\n")
                output.write("\n\n")

            text = output.getvalue().strip()
            text = re.sub(r"\n{3,}", "\n\n", text)

            if not text:
                warnings.append("DOCX parsed but no visible text was found.")
        except ExtractionLimitError:
            raise
        except Exception as e:
            logger.error("DOCX extraction failed for %s: %s", filename, e, exc_info=True)
            warnings.append(f"DOCX extraction failed: {e!r}")
            text = ""

        return ExtractResult(text=text, kind="docx", meta={}, warnings=warnings)
