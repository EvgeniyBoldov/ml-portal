"""
Worker helpers and utilities
"""
import re
from collections.abc import Iterator
from itertools import islice
from app.core.logging import get_logger
from typing import List, Dict, Any, Optional
from datetime import datetime, timezone
from uuid import UUID

from app.schemas.common import ChunkProfile

logger = get_logger(__name__)


def _token_windows(text: str, chunk_size: int, overlap: int):
    if chunk_size < 1:
        raise ValueError("chunk_size must be positive")
    if overlap < 0 or overlap >= chunk_size:
        raise ValueError("overlap must be non-negative and smaller than chunk_size")
    tokens = re.finditer(r"\S+", text)
    window = list(islice(tokens, chunk_size))
    stride = chunk_size - overlap
    offset = 0
    while window:
        yield offset, window
        window = window[stride:]
        window.extend(islice(tokens, chunk_size - len(window)))
        offset += stride


def _chunk(text: str, word_count: int, start: int = 0) -> dict[str, Any]:
    return {"text": text, "start_pos": start, "end_pos": start + word_count,
            "word_count": word_count, "char_count": len(text)}


def _iter_token_chunks(text: str, chunk_size: int, overlap: int) -> Iterator[dict[str, Any]]:
    for offset, window in _token_windows(text, chunk_size, overlap):
        yield _chunk(" ".join(token.group() for token in window), len(window), offset)


def _iter_sections(text: str, separator: str) -> Iterator[str]:
    start = 0
    for match in re.finditer(separator, text):
        yield text[start:match.start()]
        start = match.end()
    yield text[start:]


def _iter_sentence_chunks(text: str, max_chunk_size: int) -> Iterator[dict[str, Any]]:
    current_chunk = []
    current_size = 0
    for sentence in _iter_sections(text, r"[.!?]+"):
        sentence = sentence.strip()
        if not sentence:
            continue
        size = len(sentence.split())
        if current_chunk and current_size + size > max_chunk_size:
            yield _chunk(" ".join(current_chunk), current_size)
            current_chunk = []
            current_size = 0
        current_chunk.append(sentence)
        current_size += size
    if current_chunk:
        yield _chunk(" ".join(current_chunk), current_size)


def _iter_paragraph_chunks(text: str, max_chunk_size: int) -> Iterator[dict[str, Any]]:
    for paragraph in _iter_sections(text, r"\n\n"):
        paragraph = paragraph.strip()
        if not paragraph:
            continue
        size = len(paragraph.split())
        if size > max_chunk_size:
            yield from _iter_token_chunks(paragraph, max_chunk_size, overlap=0)
        else:
            yield _chunk(paragraph, size)


def _iter_markdown_chunks(text: str, max_chunk_size: int) -> Iterator[dict[str, Any]]:
    for part in _iter_sections(text, r"(?=\n#{1,3} )"):
        part = part.strip()
        if not part:
            continue
        size = len(part.split())
        if size > max_chunk_size:
            yield from _iter_paragraph_chunks(part, max_chunk_size)
        else:
            yield _chunk(part, size)


def chunk_text_by_tokens(text: str, chunk_size: int = 512, overlap: int = 50) -> List[Dict[str, Any]]:
    return list(_iter_token_chunks(text, chunk_size, overlap))


def chunk_text_by_sentences(text: str, max_chunk_size: int = 512) -> List[Dict[str, Any]]:
    return list(_iter_sentence_chunks(text, max_chunk_size))


def chunk_text_by_paragraphs(text: str, max_chunk_size: int = 512) -> List[Dict[str, Any]]:
    return list(_iter_paragraph_chunks(text, max_chunk_size))


def chunk_text_by_markdown(text: str, max_chunk_size: int = 512) -> List[Dict[str, Any]]:
    return list(_iter_markdown_chunks(text, max_chunk_size))


_LINE_MARKER = re.compile(r"[ \t]*(?:#{1,6}|[-*+>]+)[ \t]*")


def _line_start_with_marker(text: str, start: int) -> int:
    line_start = text.rfind("\n", 0, start) + 1
    if _LINE_MARKER.fullmatch(text, line_start, start):
        return line_start
    return start


def iter_chunks(text: str, profile: ChunkProfile = ChunkProfile.BY_TOKENS, **kwargs) -> Iterator[dict[str, Any]]:
    """Generate the existing chunk profiles with canonical source offsets."""
    if profile == ChunkProfile.BY_TOKENS:
        for _, window in _token_windows(text, kwargs.get("chunk_size", 512), kwargs.get("overlap", 50)):
            chunk = _chunk(" ".join(token.group() for token in window), len(window))
            chunk.update(start_pos=_line_start_with_marker(text, window[0].start()), end_pos=window[-1].end())
            yield chunk
        return

    size = kwargs.get("chunk_size", kwargs.get("max_chunk_size", 512))
    if profile == ChunkProfile.BY_SENTENCES:
        chunks = _iter_sentence_chunks(text, size)
    elif profile == ChunkProfile.BY_PARAGRAPHS:
        chunks = _iter_paragraph_chunks(text, size)
    elif profile == ChunkProfile.BY_MARKDOWN:
        chunks = _iter_markdown_chunks(text, size)
    elif profile == ChunkProfile.BY_PAGES:
        raise ValueError("by_pages requires page spans and is not supported by text canonical documents")
    else:
        raise ValueError(f"Unknown chunking profile: {profile}")

    # Chunk profiles normalize whitespace and sentence splitting can remove
    # punctuation. Match their word sequence back to source spans instead of
    # searching for the formatted chunk string as a literal substring.
    source_tokens = [
        (match.group(), match.start(), match.end())
        for match in re.finditer(r"\w+", text)
    ]
    token_cursor = 0
    char_cursor = 0
    for chunk in chunks:
        value = str(chunk.get("text", ""))
        words = [match.group() for match in re.finditer(r"\w+", value)]
        if not words:
            literal_start = text.find(value, char_cursor)
            if literal_start < 0:
                raise ValueError("Chunk text cannot be mapped to canonical source offsets")
            chunk["start_pos"] = literal_start
            chunk["end_pos"] = literal_start + len(value)
            token_cursor = next(
                (index for index, token in enumerate(source_tokens) if token[1] >= literal_start + len(value)),
                len(source_tokens),
            )
            char_cursor = literal_start + 1
            yield chunk
            continue
        token_start = next(
            (index for index in range(token_cursor, len(source_tokens) - len(words) + 1)
             if [token[0] for token in source_tokens[index : index + len(words)]] == words),
            None,
        )
        if token_start is None:
            raise ValueError("Chunk text cannot be mapped to canonical source offsets")

        start = source_tokens[token_start][1]
        last_token = source_tokens[token_start + len(words) - 1]
        end = last_token[2]
        while end < len(text) and text[end] in ".!?;:,)]}\"'":
            end += 1

        start = _line_start_with_marker(text, start)
        chunk["start_pos"] = start
        chunk["end_pos"] = end
        token_cursor = token_start + len(words)
        char_cursor = start + 1
        yield chunk


def chunker(text: str, profile: ChunkProfile = ChunkProfile.BY_TOKENS, **kwargs) -> List[Dict[str, Any]]:
    """Materialize chunks for callers that need a list."""
    return list(iter_chunks(text, profile, **kwargs))


def generate_chunk_id(document_id: UUID, start_pos: int, end_pos: int) -> str:
    """Generate deterministic chunk ID"""
    return f"{document_id}:{start_pos}-{end_pos}"


def create_chunk_payload(
    tenant_id: UUID,
    document_id: UUID,
    chunk_id: str,
    text: str,
    start_pos: int,
    end_pos: int,
    page: Optional[int] = None,
    metadata: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    """Create chunk payload for Qdrant"""
    return {
        "tenant_id": str(tenant_id),
        "document_id": str(document_id),
        "chunk_id": chunk_id,
        "text": text,
        "start_pos": start_pos,
        "end_pos": end_pos,
        "page": page,
        "language": metadata.get("language", "en") if metadata else "en",
        "mime_type": metadata.get("mime_type", "text/plain") if metadata else "text/plain",
        "version": metadata.get("version", "v1") if metadata else "v1",
        "embed_model_alias": metadata.get("embed_model_alias", "all-MiniLM-L6-v2") if metadata else "all-MiniLM-L6-v2",
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "tags": metadata.get("tags", []) if metadata else []
    }

