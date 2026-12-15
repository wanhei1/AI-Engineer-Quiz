"""Search and discovery.

Three complementary modes over one catalog:

  * keyword  - FTS5 full-text across title, description, tags, metadata
  * filter   - faceted structured filters (media type, tag, status, dates)
  * semantic - embedding cosine ranking ("natural language" / more-like-this)

Facet counts are returned alongside results so the UI can render a live,
drill-down sidebar.
"""
from __future__ import annotations

from typing import Iterable, Optional

from . import ai
from .db import get_conn

# Predicate that matches nothing, used when the filters contradict each other.
_NO_MATCH = ("0", [])

# Every ordering ends on the primary key so the order is total: rows with the
# same created_at (bulk imports, seeds) keep a fixed position and LIMIT/OFFSET
# pages can neither repeat nor skip them.
SORTS = {
    "newest": "a.created_at DESC, a.id DESC",
    "oldest": "a.created_at ASC, a.id ASC",
    "name": "a.title ASC, a.id ASC",
    "largest": "a.size DESC, a.id DESC",
}


def _fts_query(q: str) -> str:
    """Turn user text into a safe FTS5 prefix query."""
    terms = [t for t in "".join(c if c.isalnum() or c.isspace() else " " for c in q).split() if t]
    return " ".join(f'"{t}"*' for t in terms)


def normalize_tags(names: Iterable[Optional[str]]) -> list[str]:
    """Apply the same normalisation tags get on write (strip + lower),
    drop blanks and duplicates, keep first-seen order."""
    out: list[str] = []
    for name in names:
        n = (name or "").strip().lower()
        if n and n not in out:
            out.append(n)
    return out


def search(
    *,
    q: str = "",
    media_type: Optional[str] = None,
    tag: Optional[str] = None,
    tags: Iterable[str] = (),
    exclude_tags: Iterable[str] = (),
    collection_id: Optional[int] = None,
    status: str = "active",
    sort: str = "newest",
    mode: str = "keyword",
    limit: int = 60,
    offset: int = 0,
) -> dict:
    conn = get_conn()

    # Semantic mode ranks the candidate pool by embedding similarity.
    if mode == "semantic" and q.strip():
        return _semantic_search(q, media_type, status, limit, offset)

    where_sql, params = build_where(q=q, media_type=media_type, tags=[tag, *tags],
                                    exclude_tags=exclude_tags,
                                    collection_id=collection_id, status=status)
    # The chosen sort applies with or without a keyword (no relevance ranking).
    order = SORTS.get(sort, SORTS["newest"])

    total = conn.execute(
        f"SELECT COUNT(*) AS c FROM assets a WHERE {where_sql}", params
    ).fetchone()["c"]

    rows = conn.execute(
        f"""SELECT a.* FROM assets a WHERE {where_sql}
            ORDER BY {order} LIMIT ? OFFSET ?""",
        [*params, limit, offset],
    ).fetchall()

    return {
        "total": total,
        "items": [_card(dict(r)) for r in rows],
        "facets": _facets(status),
        "mode": mode,
    }


def build_where(*, q: str = "", media_type: Optional[str] = None,
                tags: Iterable[Optional[str]] = (), exclude_tags: Iterable[Optional[str]] = (),
                collection_id: Optional[int] = None, status: str = "active") -> tuple[str, list]:
    """Build the WHERE clause for keyword/filter search over ``assets a``.

    Every condition is a predicate on ``a`` (EXISTS / IN subqueries rather
    than joins), so the count query and the page query share it verbatim
    and a row can never be duplicated by a one-to-many join. The CSV export
    uses the same function, which is what keeps list and export consistent.

    Tags are matched on their full name through the tags table, never via
    FTS: the FTS tokenizer splits ``campaign-2025`` into ``campaign`` and
    ``2025`` and would match a search for ``campaign``.
    """
    include = normalize_tags(tags)
    exclude = normalize_tags(exclude_tags)
    if set(include) & set(exclude):
        return _NO_MATCH

    where = ["a.status = ?"]
    params: list = [status]
    if q.strip():
        fts = _fts_query(q)
        if not fts:
            # Non-blank input with nothing searchable ("!!!", "()") would
            # produce an empty MATCH, which is an FTS5 syntax error.
            return _NO_MATCH
        where.append("a.id IN (SELECT rowid FROM asset_fts WHERE asset_fts MATCH ?)")
        params.append(fts)
    if media_type:
        where.append("a.media_type = ?")
        params.append(media_type)
    if include:
        marks = ",".join("?" * len(include))
        where.append(f"(SELECT COUNT(*) FROM asset_tags at JOIN tags t ON t.id = at.tag_id "
                     f"WHERE at.asset_id = a.id AND t.name IN ({marks})) = ?")
        params.extend([*include, len(include)])
    if exclude:
        marks = ",".join("?" * len(exclude))
        where.append(f"NOT EXISTS (SELECT 1 FROM asset_tags at JOIN tags t ON t.id = at.tag_id "
                     f"WHERE at.asset_id = a.id AND t.name IN ({marks}))")
        params.extend(exclude)
    if collection_id is not None:
        where.append("EXISTS (SELECT 1 FROM collection_assets ca "
                     "WHERE ca.asset_id = a.id AND ca.collection_id = ?)")
        params.append(collection_id)
    return " AND ".join(where), params


def export_rows(
    *,
    q: str = "",
    media_type: Optional[str] = None,
    tag: Optional[str] = None,
    tags: Iterable[str] = (),
    exclude_tags: Iterable[str] = (),
    collection_id: Optional[int] = None,
    sort: str = "newest",
) -> list[dict]:
    """Every asset the equivalent keyword search matches, in the same order,
    with its tag names. Shares build_where() and SORTS with search(), so the
    export cannot drift from the list."""
    conn = get_conn()
    where_sql, params = build_where(q=q, media_type=media_type, tags=[tag, *tags],
                                    exclude_tags=exclude_tags, collection_id=collection_id)
    rows = [dict(r) for r in conn.execute(
        f"""SELECT a.id, a.uuid, a.title, a.description, a.filename, a.media_type, a.created_at
            FROM assets a WHERE {where_sql} ORDER BY {SORTS.get(sort, SORTS['newest'])}""",
        params,
    )]
    tag_map: dict[int, list[str]] = {}
    for r in conn.execute(
        f"""SELECT at.asset_id, t.name FROM asset_tags at JOIN tags t ON t.id = at.tag_id
            WHERE at.asset_id IN (SELECT a.id FROM assets a WHERE {where_sql})
            ORDER BY t.name""",
        params,
    ):
        tag_map.setdefault(r["asset_id"], []).append(r["name"])
    for row in rows:
        row["tags"] = tag_map.get(row["id"], [])
    return rows


def _semantic_search(q, media_type, status, limit, offset) -> dict:
    conn = get_conn()
    qvec = ai.embed(q)
    where = ["status = ?", "embedding IS NOT NULL"]
    params: list = [status]
    if media_type:
        where.append("media_type = ?")
        params.append(media_type)
    rows = conn.execute(
        f"SELECT * FROM assets WHERE {' AND '.join(where)}", params
    ).fetchall()
    scored = []
    for r in rows:
        score = ai.cosine(qvec, ai.unpack_embedding(r["embedding"]))
        scored.append((score, r))
    scored.sort(key=lambda x: x[0], reverse=True)
    page = scored[offset:offset + limit]
    items = []
    for score, r in page:
        card = _card(dict(r))
        card["score"] = round(score, 4)
        items.append(card)
    return {"total": len(scored), "items": items, "facets": _facets(status), "mode": "semantic"}


def more_like(asset_id: int, limit: int = 12) -> list[dict]:
    conn = get_conn()
    base = conn.execute("SELECT embedding FROM assets WHERE id = ?", (asset_id,)).fetchone()
    if not base or not base["embedding"]:
        return []
    bvec = ai.unpack_embedding(base["embedding"])
    rows = conn.execute(
        "SELECT * FROM assets WHERE id != ? AND status = 'active' AND embedding IS NOT NULL",
        (asset_id,),
    ).fetchall()
    scored = [(ai.cosine(bvec, ai.unpack_embedding(r["embedding"])), r) for r in rows]
    scored.sort(key=lambda x: x[0], reverse=True)
    out = []
    for score, r in scored[:limit]:
        card = _card(dict(r))
        card["score"] = round(score, 4)
        out.append(card)
    return out


def _facets(status: str) -> dict:
    # Both facets read count tables that triggers keep exact (see db.SCHEMA),
    # so a list request no longer re-aggregates assets and asset_tags.
    conn = get_conn()
    media = conn.execute(
        """SELECT media_type, n AS c FROM media_counts
           WHERE status = ? AND n > 0 ORDER BY n DESC, media_type""",
        (status,),
    ).fetchall()
    tags = conn.execute(
        """SELECT t.name, c.n AS c FROM tag_counts c
           JOIN tags t ON t.id = c.tag_id
           WHERE c.status = ? AND c.n > 0
           ORDER BY c.n DESC, t.name LIMIT 25""",
        (status,),
    ).fetchall()
    return {
        "media_types": [{"value": r["media_type"], "count": r["c"]} for r in media],
        "tags": [{"value": r["name"], "count": r["c"]} for r in tags],
    }


def _card(a: dict) -> dict:
    """Compact asset representation for grid/list views."""
    return {
        "id": a["id"],
        "uuid": a["uuid"],
        "title": a["title"],
        "filename": a["filename"],
        "media_type": a["media_type"],
        "mime_type": a["mime_type"],
        "ext": a["ext"],
        "size": a["size"],
        "width": a["width"],
        "height": a["height"],
        "alt_text": a["alt_text"],
        "status": a["status"],
        "created_at": a["created_at"],
    }
