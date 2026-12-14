"""Inspect an upload in bounded blocks and reuse its spooled file for S3."""
import asyncio
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
from typing import BinaryIO

from fastapi import HTTPException, UploadFile

from app.adapters.s3_client import s3_manager
from app.core.logging import get_logger

logger = get_logger(__name__)


@dataclass(frozen=True)
class DocumentUploadInput:
    file: BinaryIO
    size: int
    digest: str

    @classmethod
    def from_bytes(cls, content: bytes) -> "DocumentUploadInput":
        return cls(BytesIO(content), len(content), sha256(content).hexdigest())


async def read_document_upload(upload: UploadFile, max_bytes: int) -> DocumentUploadInput:
    digest = sha256()
    size = 0
    while chunk := await upload.read(min(1024 * 1024, max_bytes + 1 - size)):
        size += len(chunk)
        if size > max_bytes:
            raise HTTPException(413, f"Uploaded file exceeds max size of {max_bytes} bytes")
        digest.update(chunk)
    await upload.seek(0)
    return DocumentUploadInput(upload.file, size, digest.hexdigest())


async def upload_document_original(upload: DocumentUploadInput, key: str, bucket: str) -> bool:
    def ensure_bucket() -> None:
        client = s3_manager._get_client()
        try:
            client.head_bucket(Bucket=bucket)
        except Exception:
            try:
                client.create_bucket(Bucket=bucket)
            except Exception:
                logger.warning("Could not create document bucket %s", bucket, exc_info=True)

    await asyncio.to_thread(ensure_bucket)
    return await s3_manager.upload_fileobj(bucket=bucket, key=key, file_obj=upload.file)
