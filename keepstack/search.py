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

# Up to this many rows is "few": cheap to fetch and sort in full.
#
# A page whose total is larger is read by walking the sort index and testing
# each row, because the page fills after a short walk. With fewer matches
# that walk could cross the whole catalog, so the page starts from an id
# list instead, as the count does.
#
# Measured on 200k assets: for a tag on 86 assets, starting from the tag
# took 0.1 ms and walking the sort index 14 to 130 ms; for a tag on 20k
# assets, 45 ms and 0.1 ms. The two meet at a few thousand rows.
_FEW_MATCHES = 2_000

# One primary-key probe on asset_tags for the row at hand.
_HAS_TAG = "EXISTS (SELECT 1 FROM asset_tags x WHERE x.asset_id = a.id AND x.tag_id = ?)"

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

    filters = dict(q=q, media_type=media_type, tags=[tag, *tags], exclude_tags=exclude_tags,
                   collection_id=collection_id, status=status)
    # The chosen sort applies with or without a keyword (no relevance ranking).
    order = SORTS.get(sort, SORTS["newest"])

    where_sql, params = build_where(**filters)
    total = conn.execute(
        f"SELECT COUNT(*) AS c FROM assets a WHERE {where_sql}", params
    ).fetchone()["c"]

    if total > _FEW_MATCHES:
        # Same conditions, phrased for walking the sort index (see build_where).
        where_sql, params = build_where(**filters, per_row=True)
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
                collection_id: Optional[int] = None, status: str = "active",
                per_row: bool = False) -> tuple[str, list]:
    """Build the WHERE clause for keyword/filter search over ``assets a``.

    Every condition is a predicate on ``a`` (EXISTS / IN subqueries rather
    than joins), so a row can never be duplicated by a one-to-many join.
    The list count, the list page and the CSV export all get their
    conditions here, which is what keeps them consistent.

    Tags are matched on their full name through the tags table, never via
    FTS: the FTS tokenizer splits ``campaign-2025`` into ``campaign`` and
    ``2025`` and would match a search for ``campaign``. Names are resolved
    to ids here, so the predicates only touch asset_tags.

    The same conditions can be phrased two ways. Which rows match is
    identical; what differs is where SQLite starts reading:

    * default: start from the smallest id list (the assets of a tag, of a
      collection, or the keyword hits) and test the other conditions on
      those rows.
      Right for anything that visits every match: a count, an export, or a
      page over few matches.
    * ``per_row``: walk assets in the caller's sort order and test every
      condition on each row. Right for a page over many matches, which
      fills after a short walk.

    SQLite cannot make this choice well by itself: the application never
    runs ANALYZE, so the planner has no idea that one tag covers half the
    catalog and another fifty rows. The unary ``+`` below is SQLite's way
    to keep a term out of index selection; it pins the starting point
    without changing the result.
    """
    include = normalize_tags(tags)
    exclude = normalize_tags(exclude_tags)
    if set(include) & set(exclude):
        return _NO_MATCH

    fts = None
    if q.strip():
        fts = _fts_query(q)
        if not fts:
            # Non-blank input with nothing searchable ("!!!", "()") would
            # produce an empty MATCH, which is an FTS5 syntax error.
            return _NO_MATCH

    known = _resolve_tags([*include, *exclude], status) if include or exclude else {}
    if any(name not in known for name in include):
        return _NO_MATCH  # no asset can carry a tag that does not exist
    # Rarest first. The sizes gathered below only choose the starting list;
    # whether a row matches is always decided against the base tables.
    wanted = sorted((known[name] for name in include), key=lambda t: t[1])
    unwanted = [known[name][0] for name in exclude if name in known]

    lead = None  # the id list to start from: "tag", "collection" or "fts"
    if not per_row:
        sized = []
        if wanted:
            sized.append((wanted[0][1], "tag"))
        if collection_id is not None:
            sized.append((_collection_size(collection_id), "collection"))
        if fts and not sized:
            lead = "fts"
        elif fts and min(sized)[0] > _FEW_MATCHES:
            # Counting keyword hits costs a pass over the FTS index, so it is
            # only done when no tag or collection is known to be small.
            sized.append((_keyword_hits(fts), "fts"))
        if sized:
            lead = min(sized)[1]
    # With a lead list, or when walking the sort index, status and media type
    # must not pull SQLite onto one of their indexes; otherwise they are what
    # it should use.
    plus = "+" if lead or per_row else ""

    where = [f"{plus}a.status = ?"]
    params: list = [status]
    if fts:
        # Evaluated once either way; as the lead it is looked up by rowid,
        # otherwise ("+a.id") it is only a membership test.
        col = "a.id" if lead == "fts" else "+a.id"
        where.append(f"{col} IN (SELECT rowid FROM asset_fts WHERE asset_fts MATCH ?)")
        params.append(fts)
    if media_type:
        where.append(f"{plus}a.media_type = ?")
        params.append(media_type)
    for i, (tag_id, _used) in enumerate(wanted):
        if lead == "tag" and i == 0:
            where.append("a.id IN (SELECT x.asset_id FROM asset_tags x WHERE x.tag_id = ?)")
        else:
            where.append(_HAS_TAG)
        params.append(tag_id)
    if unwanted:
        marks = ",".join("?" * len(unwanted))
        if lead or per_row:
            where.append(f"NOT EXISTS (SELECT 1 FROM asset_tags x "
                         f"WHERE x.asset_id = a.id AND x.tag_id IN ({marks}))")
        else:
            # No lead list: every asset of the status is tested, in whatever
            # order the index SQLite picks yields them. One id list built up
            # front costs the same in any order, where per-row probes in
            # random order were ten times slower. asset_id is NOT NULL, so
            # NOT IN is safe.
            where.append(f"a.id NOT IN (SELECT x.asset_id FROM asset_tags x "
                         f"WHERE x.tag_id IN ({marks}))")
        params.extend(unwanted)
    if collection_id is not None:
        if lead == "collection":
            where.append("a.id IN (SELECT ca.asset_id FROM collection_assets ca "
                         "WHERE ca.collection_id = ?)")
        else:
            where.append("EXISTS (SELECT 1 FROM collection_assets ca "
                         "WHERE ca.asset_id = a.id AND ca.collection_id = ?)")
        params.append(collection_id)
    return " AND ".join(where), params


def _keyword_hits(fts: str) -> int:
    return get_conn().execute(
        "SELECT COUNT(*) FROM asset_fts WHERE asset_fts MATCH ?", (fts,)).fetchone()[0]


def _collection_size(collection_id: int) -> int:
    return get_conn().execute(
        "SELECT COUNT(*) FROM collection_assets WHERE collection_id = ?", (collection_id,)
    ).fetchone()[0]


def _resolve_tags(names: list[str], status: str) -> dict[str, tuple[int, int]]:
    """Map each existing tag name to (id, number of ``status`` assets using it)."""
    marks = ",".join("?" * len(names))
    rows = get_conn().execute(
        f"""SELECT t.name, t.id, COALESCE(c.n, 0) AS used FROM tags t
            LEFT JOIN tag_counts c ON c.tag_id = t.id AND c.status = ?
            WHERE t.name IN ({marks})""",
        [status, *names],
    )
    return {r["name"]: (r["id"], r["used"]) for r in rows}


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
