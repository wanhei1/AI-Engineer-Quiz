"""CSV rendering for search exports.

Kept separate from the route so the format (columns, tag separator,
encoding) lives in one place and can be tested without HTTP.
"""
from __future__ import annotations

import csv
import io
from typing import Iterable

COLUMNS = ["uuid", "title", "description", "filename", "media_type", "tags", "created_at"]

# Tag names are joined with this. The tags endpoint does not forbid it inside
# a name, so a tag containing ";" would be ambiguous; documented in SUBMISSION.md.
TAG_SEPARATOR = ";"


def to_csv(rows: Iterable[dict]) -> bytes:
    """Render rows as RFC 4180 CSV, UTF-8 with a BOM so Excel reads CJK text.

    The csv module quotes fields containing commas, quotes or newlines. A
    header is always written, so zero matches still yield a valid file.
    """
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerow(COLUMNS)
    for r in rows:
        writer.writerow([
            r["uuid"], r["title"] or "", r["description"] or "", r["filename"] or "",
            r["media_type"] or "", TAG_SEPARATOR.join(r["tags"]), r["created_at"],
        ])
    return ("﻿" + buf.getvalue()).encode("utf-8")
