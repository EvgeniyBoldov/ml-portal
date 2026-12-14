"""Read and write document artifacts without materializing their serialized contents."""
from collections.abc import Callable, Iterator
from contextlib import closing
from hashlib import sha256
import json
from typing import BinaryIO

# Canonical extraction and the supported vector dimensions fit within this
# budget. Bound a corrupt or oversized record even when it has no newline.
_MAX_LINE_BYTES = 32 * 1024 * 1024
_MAX_BATCH_BYTES = 8 * 1024 * 1024


class JsonlWriter:
    def __init__(self, file: BinaryIO) -> None:
        self.file = file
        self.count = 0
        self.digest = sha256()

    @property
    def checksum(self) -> str:
        return self.digest.hexdigest()[:16]

    def write(self, record: dict) -> None:
        data = json.dumps(record, ensure_ascii=False).encode("utf-8")
        if len(data) >= _MAX_LINE_BYTES:
            raise ValueError(f"JSONL record exceeds the limit of {_MAX_LINE_BYTES} bytes")
        if self.count:
            self.file.write(b"\n")
            self.digest.update(b"\n")
        self.file.write(data)
        self.digest.update(data)
        self.count += 1


def _iter_lines(path: str) -> Iterator[bytes]:
    with open(path, "rb") as file:
        while line := file.readline(_MAX_LINE_BYTES + 1):
            if len(line) > _MAX_LINE_BYTES:
                raise ValueError(f"JSONL record exceeds the limit of {_MAX_LINE_BYTES} bytes")
            if not line.isspace():
                yield line


def iter_jsonl(path: str) -> Iterator:
    with closing(_iter_lines(path)) as lines:
        for line in lines:
            yield json.loads(line.decode("utf-8"))


def iter_jsonl_batches(path: str, batch_size: int, *, extra_bytes: Callable[[dict], int] | None = None) -> Iterator[list]:
    batch = []
    size = 0
    with closing(_iter_lines(path)) as lines:
        for line in lines:
            record = json.loads(line.decode("utf-8"))
            weight = len(line) + (extra_bytes(record) if extra_bytes else 0)
            if batch and (len(batch) >= batch_size or size + weight > _MAX_BATCH_BYTES):
                yield batch
                batch = []
                size = 0
            batch.append(record)
            size += weight
        if batch:
            yield batch
