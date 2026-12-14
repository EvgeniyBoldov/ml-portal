import json
from hashlib import sha256

import pytest

from app.workers.tasks_rag_ingest import jsonl


def test_writer_preserves_jsonl_and_checksum_while_batches_respect_byte_budget(tmp_path, monkeypatch):
    rows = [{"index": index, "text": "данные"} for index in range(3)]
    path = tmp_path / "chunks.jsonl"
    with path.open("wb") as file:
        writer = jsonl.JsonlWriter(file)
        for row in rows:
            writer.write(row)
    expected = "\n".join(json.dumps(row, ensure_ascii=False) for row in rows).encode()
    assert path.read_bytes() == expected
    assert writer.count == len(rows)
    assert writer.checksum == sha256(expected).hexdigest()[:16]

    monkeypatch.setattr(jsonl, "_MAX_BATCH_BYTES", len(expected) - 1)
    assert list(jsonl.iter_jsonl_batches(str(path), 10)) == [rows[:2], rows[2:]]
    assert list(jsonl.iter_jsonl_batches(str(path), 10, extra_bytes=lambda _: len(expected))) == [[row] for row in rows]


def test_reader_rejects_oversized_jsonl_record_before_decoding(tmp_path, monkeypatch):
    path = tmp_path / "embedding.jsonl"
    path.write_bytes(b"x" * 64)
    monkeypatch.setattr(jsonl, "_MAX_LINE_BYTES", 16)
    with pytest.raises(ValueError, match="record exceeds"):
        list(jsonl.iter_jsonl(str(path)))
