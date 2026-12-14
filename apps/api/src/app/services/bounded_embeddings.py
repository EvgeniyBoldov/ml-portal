"""Apply the selected encoder's input limit without losing a text's suffix."""
from __future__ import annotations

from collections.abc import Iterator
from itertools import islice
import math

from app.adapters.embeddings import validate_embedding_batch
from app.adapters.interfaces.embeddings import EmbeddingInterface
from app.core.config import get_settings

INPUT_POLICY_VERSION = "utf8-segment-mean-v1"


def split_embedding_text(text: str, max_tokens: int) -> list[str]:
    return list(_iter_embedding_segments(text, max_tokens))


def _iter_embedding_segments(text: str, max_tokens: int) -> Iterator[str]:
    reserve = get_settings().EMB_INPUT_TOKEN_RESERVE
    if max_tokens <= reserve:
        raise ValueError("Embedding input limit is too small for the reserved special tokens")
    # A byte bound is conservative for the supported text tokenizers. Do not
    # confuse whitespace words or characters with actual model tokens.
    budget = max_tokens - reserve
    start = 0
    used = 0
    for position, character in enumerate(text):
        size = len(character.encode("utf-8"))
        if size > budget:
            raise ValueError("Embedding input limit is too small for one Unicode character")
        if used + size > budget:
            yield text[start:position]
            start, used = position, 0
        used += size
    yield text[start:]


def embed_texts_bounded(service: EmbeddingInterface, texts: list[str]) -> list[list[float]]:
    if not texts:
        return []
    info = service.get_model_info()
    segments = ((index, segment) for index, text in enumerate(texts)
                for segment in _iter_embedding_segments(text, info.max_tokens))
    sums: list[list[float]] = [[] for _ in texts]
    counts = [0] * len(texts)
    batch_size = get_settings().EMB_REQUEST_BATCH_SIZE
    while batch := list(islice(segments, batch_size)):
        vectors = service.embed_texts([segment for _, segment in batch])
        validate_embedding_batch(vectors, len(batch), info.dimensions)
        for (index, _), vector in zip(batch, vectors):
            if counts[index] == 0:
                sums[index] = list(vector)
            else:
                totals = sums[index]
                for column, value in enumerate(vector):
                    totals[column] += value
            counts[index] += 1

    for index, count in enumerate(counts):
        if count > 1:
            mean = [value / count for value in sums[index]]
            norm = math.sqrt(sum(value * value for value in mean))
            sums[index] = [value / norm for value in mean] if norm else mean
    return sums
