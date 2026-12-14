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
            from docx.table import Table

            doc = Document(BytesIO(data))
            output = ExtractedText()

            for block in doc.iter_inner_content():
                if isinstance(block, Table):
                    output.write("\n\n")
                    header_written = False
                    for row in block.rows:
                        cells = [cell.text.strip().replace("\n", " ").replace("|", r"\|") for cell in row.cells]
                        if any(cells):
                            output.write("| " + " | ".join(cells) + " |\n")
                            if not header_written:
                                output.write("| " + " | ".join(["---"] * len(cells)) + " |\n")
                                header_written = True
                    output.write("\n\n")
                    continue

                if not block.text:
                    continue
                style_name = block.style.name if block.style else ""
                paragraph = block.text.strip()
                if style_name.startswith("Heading 1"):
                    output.write(f"\n# {paragraph}\n\n")
                elif style_name.startswith("Heading 2"):
                    output.write(f"\n## {paragraph}\n\n")
                elif style_name.startswith("Heading 3"):
                    output.write(f"\n### {paragraph}\n\n")
                elif style_name.startswith("List"):
                    output.write(f"- {paragraph}\n")
                else:
                    output.write(paragraph + "\n")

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
