from app.services.document_locations import chunk_locations, markdown_tables
from app.workers.tasks_rag_ingest.normalize import normalize_with_pages, smart_normalize


def test_locations_follow_canonical_offsets_and_real_page_numbers():
    first = "\r\nTitle with\x00 formatting\r\n"
    third = "\r\n| name | value |\r\n| --- | --- |\r\n| A | 1 |\r\n"
    total = len(first) + len(third)
    text, pages = normalize_with_pages(first + third, [
        {"kind": "page", "number": 1, "start": 0, "end": len(first)},
        {"kind": "page", "number": 2, "start": len(first), "end": len(first)},
        {"kind": "page", "number": 3, "start": len(first), "end": total},
    ])
    assert text == smart_normalize(first + third)
    assert [page["number"] for page in pages] == [1, 3]
    tables = markdown_tables(text)
    assert len(tables) == 1
    assert text[tables[0]["start"]:tables[0]["end"]].endswith("| A | 1 |")
    locations = {"page": pages, "table": tables}
    start = text.index("| A")
    assert chunk_locations(locations, start, start + 3) == [pages[1], tables[0]]
    assert chunk_locations(locations, 0, pages[0]["end"]) == [pages[0]]


def test_markdown_ignores_tables_inside_code_fences():
    lines = "| A | B |\n| --- | --- |\n| a | b |"
    text = f"```text\n{lines}\n```\n\n{lines}"
    table, = markdown_tables(text)
    assert text[table["start"]:table["end"]] == lines
    assert table["start"] == text.rindex("| A | B |")


def test_local_docx_preserves_table_position_between_paragraphs():
    from io import BytesIO

    from docx import Document
    from app.services.extractors.docx import DocxExtractor

    document = Document()
    document.add_paragraph("Before")
    table = document.add_table(rows=2, cols=1)
    table.cell(0, 0).text = "Name"
    table.cell(1, 0).text = "Value"
    document.add_paragraph("After")
    payload = BytesIO()
    document.save(payload)
    text = DocxExtractor().extract(payload.getvalue(), "test.docx").text
    location, = markdown_tables(text)
    assert text[:location["start"]].strip() == "Before"
    assert text[location["start"]:location["end"]] == "| Name |\n| --- |\n| Value |"
    assert text[location["end"]:].strip() == "After"
