"""Locations within the canonical text used by RAG source references."""
import re
from bisect import bisect_right
from operator import itemgetter


_TABLE_SEPARATOR = re.compile(r"\s*\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)*\|?\s*")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")


def markdown_tables(text: str) -> list[dict]:
    tables = []
    offset = 0
    previous = None
    active = None
    fence = None
    for line in text.splitlines(keepends=True):
        marker = _FENCE.match(line)
        in_code = fence is not None or marker is not None
        if marker:
            token = marker[1]
            if fence is None:
                fence = token
            elif token[0] == fence[0] and len(token) >= len(fence) and not line[marker.end():].strip():
                fence = None
        is_row = not in_code and "|" in line and bool(line.strip())
        if active is not None and is_row:
            active["end"] = offset + len(line.rstrip("\n"))
        else:
            active = None
            if is_row and previous is not None and _TABLE_SEPARATOR.fullmatch(line):
                active = {"kind": "table", "number": len(tables) + 1,
                          "start": previous, "end": offset + len(line.rstrip("\n"))}
                tables.append(active)
        previous = offset if is_row else None
        offset += len(line)
    return tables


def chunk_locations(locations_by_kind: dict[str, list[dict]], start: int, end: int) -> list[dict]:
    matches = []
    for locations in locations_by_kind.values():
        # Each kind is emitted in increasing, non-overlapping source order.
        index = bisect_right(locations, start, key=itemgetter("end"))
        while index < len(locations) and locations[index]["start"] < end:
            matches.append(locations[index])
            index += 1
    return matches
