"""Tests for the changes that keep list requests fast on a large catalog.

Two things must hold no matter how the queries are phrased:

* the facet count tables (tag_counts, media_counts) always equal a recount
  from the base tables, whatever writes happened;
* a filter returns the same rows whichever id list the query starts from,
  or when it walks the sort index instead, for the list count, the list
  page and the export.
"""
import itertools
import uuid

import pytest

from keepstack import ingest, search
from keepstack.db import get_conn, init_db, rebuild_facet_counts

TAGS = ["common", "half", "rare", "internal", "unused"]
MEDIA = ["image", "video", None]


def _wipe_catalog() -> None:
    conn = get_conn()
    for table in ("collection_assets", "asset_tags", "asset_custom_values", "asset_metadata",
                  "asset_versions", "assets", "collections", "tags", "asset_fts"):
        conn.execute(f"DELETE FROM {table}")
    conn.commit()


def _add_asset(conn, i: int, *, status="active", media="image", tags=()) -> int:
    # created_at runs against id order and repeats, so sort order is not id order.
    created = f"2026-01-{28 - (i % 7):02d}T00:00:00+00:00"
    cur = conn.execute(
        """INSERT INTO assets (uuid, sha256, filename, media_type, size, title, status,
                               storage_key, created_at, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (str(uuid.uuid4()), f"{i:064x}", f"f{i}.jpg", media, (i * 37) % 11,
         f"title {i % 5}" + (" harbor" if i % 4 == 1 else ""),
         status, f"k{i}", created, created))
    for name in tags:
        tid = conn.execute("SELECT id FROM tags WHERE name = ?", (name,)).fetchone()["id"]
        conn.execute("INSERT OR IGNORE INTO asset_tags (asset_id, tag_id) VALUES (?,?)",
                     (cur.lastrowid, tid))
    return cur.lastrowid


@pytest.fixture(scope="module")
def catalog():
    """60 assets: 'common' on most, 'half' on every other, 'rare' on three;
    a third of them in collection "big", two in "tiny"; a quarter say harbor."""
    init_db()
    _wipe_catalog()
    conn = get_conn()
    conn.executemany("INSERT INTO tags (name) VALUES (?)", [(t,) for t in TAGS])
    for i in range(1, 61):
        tags = [t for t, on in (("common", i % 10 != 0), ("half", i % 2 == 0),
                                ("rare", i in (7, 20, 41)), ("internal", i % 6 == 0)) if on]
        _add_asset(conn, i, status="deleted" if i % 13 == 0 else "active",
                   media=MEDIA[i % 3], tags=tags)
    for cid, name, members in ((1, "big", range(3, 61, 3)), (2, "tiny", (5, 9))):
        conn.execute("INSERT INTO collections (id, uuid, name, created_at) VALUES (?,?,?,?)",
                     (cid, str(uuid.uuid4()), name, "2026-01-01"))
        conn.executemany("INSERT INTO collection_assets (collection_id, asset_id) VALUES (?,?)",
                         [(cid, m) for m in members])
    conn.commit()
    for i in range(1, 61):
        ingest.reindex_fts(i)
    return conn


# --------------------------------------------------------------------------
# Facet count tables
# --------------------------------------------------------------------------
def _recount(conn) -> tuple[dict, dict]:
    tags = {(r[0], r[1]): r[2] for r in conn.execute(
        """SELECT a.status, at.tag_id, COUNT(*) FROM asset_tags at
           JOIN assets a ON a.id = at.asset_id GROUP BY a.status, at.tag_id""")}
    media = {(r[0], r[1]): r[2] for r in conn.execute(
        "SELECT status, media_type, COUNT(*) FROM assets GROUP BY status, media_type")}
    return tags, media


def _stored(conn) -> tuple[dict, dict]:
    tags = {(r[0], r[1]): r[2] for r in conn.execute(
        "SELECT status, tag_id, n FROM tag_counts WHERE n != 0")}
    media_rows = conn.execute("SELECT status, media_type, n FROM media_counts WHERE n != 0").fetchall()
    media = {(r[0], r[1]): r[2] for r in media_rows}
    assert len(media) == len(media_rows), "duplicate (status, media_type) row in media_counts"
    return tags, media


def _tag_id(conn, name: str) -> int:
    return conn.execute("SELECT id FROM tags WHERE name = ?", (name,)).fetchone()["id"]


def test_counts_match_after_bulk_load(catalog):
    assert _stored(catalog) == _recount(catalog)


WRITES = {
    "tag added": lambda c: c.execute(
        "INSERT OR IGNORE INTO asset_tags (asset_id, tag_id) VALUES (?,?)", (1, _tag_id(c, "rare"))),
    "same tag added again is ignored": lambda c: c.execute(
        "INSERT OR IGNORE INTO asset_tags (asset_id, tag_id) VALUES (?,?)", (1, _tag_id(c, "rare"))),
    "tag removed": lambda c: c.execute(
        "DELETE FROM asset_tags WHERE asset_id = ? AND tag_id = ?", (2, _tag_id(c, "half"))),
    "asset soft-deleted": lambda c: c.execute("UPDATE assets SET status = 'deleted' WHERE id = 4"),
    "asset restored": lambda c: c.execute("UPDATE assets SET status = 'active' WHERE id = 13"),
    "status rewritten to the same value": lambda c: c.execute(
        "UPDATE assets SET status = 'active' WHERE id = 5"),
    "media type changed": lambda c: c.execute("UPDATE assets SET media_type = 'audio' WHERE id = 6"),
    "media type cleared": lambda c: c.execute("UPDATE assets SET media_type = NULL WHERE id = 8"),
    "media type set from NULL": lambda c: c.execute("UPDATE assets SET media_type = 'image' WHERE id = 3"),
    "link re-pointed to another tag": lambda c: c.execute(
        "UPDATE asset_tags SET tag_id = ? WHERE asset_id = ? AND tag_id = ?",
        (_tag_id(c, "unused"), 9, _tag_id(c, "common"))),
    "active asset hard-deleted": lambda c: c.execute("DELETE FROM assets WHERE id = 12"),
    "deleted asset hard-deleted": lambda c: c.execute("DELETE FROM assets WHERE id = 26"),
    "tag deleted": lambda c: c.execute("DELETE FROM tags WHERE name = 'internal'"),
    "asset added with tags": lambda c: _add_asset(c, 200, media=None, tags=["rare", "half"]),
}


@pytest.mark.parametrize("name", list(WRITES))
def test_counts_follow_every_kind_of_write(catalog, name):
    # Runs in declaration order on purpose: each write lands on the state the
    # previous ones left, and the counts must match the recount every time.
    WRITES[name](catalog)
    catalog.commit()
    assert _stored(catalog) == _recount(catalog)


def test_counts_never_go_negative(catalog):
    assert catalog.execute("SELECT COUNT(*) FROM tag_counts WHERE n < 0").fetchone()[0] == 0
    assert catalog.execute("SELECT COUNT(*) FROM media_counts WHERE n < 0").fetchone()[0] == 0


def test_rolled_back_write_leaves_counts_unchanged(catalog):
    before = _stored(catalog)
    catalog.execute("UPDATE assets SET status = 'deleted' WHERE status = 'active'")
    catalog.rollback()
    assert _stored(catalog) == before == _recount(catalog)


def test_facets_report_the_recounted_numbers(catalog):
    tags, media = _recount(catalog)
    names = {r["id"]: r["name"] for r in catalog.execute("SELECT id, name FROM tags")}
    facets = search._facets("active")
    assert {f["value"]: f["count"] for f in facets["tags"]} == {
        names[tid]: n for (status, tid), n in tags.items() if status == "active"}
    assert {f["value"]: f["count"] for f in facets["media_types"]} == {
        mt: n for (status, mt), n in media.items() if status == "active"}
    counts = [f["count"] for f in facets["tags"]]
    assert counts == sorted(counts, reverse=True)


def test_existing_database_gets_its_counts_built_once(catalog):
    """A database from before the count tables existed has neither counts
    nor the marker; init_db() must build them."""
    expected = _recount(catalog)
    catalog.execute("DELETE FROM tag_counts")
    catalog.execute("DELETE FROM media_counts")
    catalog.execute("DELETE FROM schema_meta WHERE key = 'facet_counts_built'")
    catalog.commit()
    init_db()
    assert _stored(catalog) == expected


def test_rebuild_repairs_wrong_counts(catalog):
    catalog.execute("UPDATE tag_counts SET n = n + 5")
    catalog.execute("UPDATE media_counts SET n = 0")
    rebuild_facet_counts(catalog)
    catalog.commit()
    assert _stored(catalog) == _recount(catalog)


# --------------------------------------------------------------------------
# Tag filters: every phrasing returns the same rows
# --------------------------------------------------------------------------
def _brute_force(conn, *, q="", tags=(), exclude_tags=(), media_type=None,
                 collection_id=None, sort="newest"):
    """The expected ids, computed in Python from the raw tables."""
    tag_sets: dict[int, set] = {}
    for r in conn.execute("SELECT at.asset_id, t.name FROM asset_tags at JOIN tags t ON t.id = at.tag_id"):
        tag_sets.setdefault(r["asset_id"], set()).add(r["name"])
    rows = [dict(r) for r in conn.execute("SELECT * FROM assets WHERE status = 'active'")]
    members = {r["asset_id"] for r in conn.execute(
        "SELECT asset_id FROM collection_assets WHERE collection_id = ?", (collection_id,))}
    rows = [r for r in rows
            if q in r["title"]
            and (collection_id is None or r["id"] in members)
            and set(tags) <= tag_sets.get(r["id"], set())
            and not set(exclude_tags) & tag_sets.get(r["id"], set())
            and (media_type is None or r["media_type"] == media_type)]
    key, reverse = {
        "newest": (lambda r: (r["created_at"], r["id"]), True),
        "oldest": (lambda r: (r["created_at"], r["id"]), False),
        "name": (lambda r: (r["title"], r["id"]), False),
        "largest": (lambda r: (r["size"], r["id"]), True),
    }[sort]
    return [r["id"] for r in sorted(rows, key=key, reverse=reverse)]


FILTERS = [
    dict(tags=["rare"]),
    dict(tags=["common"]),
    dict(tags=["common", "half"]),
    dict(tags=["half", "rare"]),
    dict(tags=["unused"]),
    dict(tags=["no-such-tag"]),
    dict(tags=["common", "no-such-tag"]),
    dict(exclude_tags=["half"]),
    dict(exclude_tags=["no-such-tag"]),
    dict(tags=["common"], exclude_tags=["half"]),
    dict(tags=["rare"], exclude_tags=["half", "no-such-tag"]),
    dict(tags=["common"], media_type="video"),
    dict(tags=["half"], exclude_tags=["rare"], media_type="image"),
    dict(q="harbor"),
    dict(q="harbor", tags=["common"]),
    dict(q="harbor", tags=["rare"]),
    dict(q="harbor", tags=["common"], exclude_tags=["half"], media_type="image"),
    dict(collection_id=1),
    dict(collection_id=2, tags=["common"]),
    dict(collection_id=1, tags=["rare"]),
    dict(collection_id=1, exclude_tags=["half"]),
    dict(collection_id=999),
    dict(q="harbor", collection_id=1, tags=["common", "half"], exclude_tags=["rare"]),
    dict(q="harbor", collection_id=2),
]

# What counts as "few" decides whether a page walks the sort index and whether
# keyword hits are counted before choosing the starting list. -1: nothing is
# few, so every page walks. 5: only the 3-asset tag and the 2-asset collection
# are few. Huge: everything is few, so no page walks.
THRESHOLDS = [-1, 5, 10 ** 9]


@pytest.mark.parametrize("threshold", THRESHOLDS)
@pytest.mark.parametrize("filters, sort", [
    (f, s) for f, s in itertools.product(FILTERS, ["newest", "name"])
] + [(FILTERS[2], "oldest"), (FILTERS[2], "largest")])
def test_tag_filter_phrasings_agree_with_brute_force(catalog, monkeypatch, threshold, filters, sort):
    monkeypatch.setattr(search, "_FEW_MATCHES", threshold)
    expected = _brute_force(catalog, sort=sort, **filters)

    listed, offset = [], 0
    while True:
        page = search.search(sort=sort, limit=7, offset=offset, **filters)
        assert page["total"] == len(expected)
        listed += [i["id"] for i in page["items"]]
        offset += 7
        if not page["items"]:
            break
    assert listed == expected
    assert [r["id"] for r in search.export_rows(sort=sort, **filters)] == expected


TAG_LIST = "a.id IN (SELECT x.asset_id FROM asset_tags"
COLLECTION_LIST = "a.id IN (SELECT ca.asset_id FROM collection_assets"
KEYWORD_LEADS = " a.id IN (SELECT rowid FROM asset_fts"


def test_query_starts_from_the_smallest_known_list(catalog, monkeypatch):
    monkeypatch.setattr(search, "_FEW_MATCHES", 5)
    where = lambda **kw: " " + search.build_where(**kw)[0]  # noqa: E731

    # Rarest tag leads; the other tag is probed.
    sql = where(tags=["common", "rare"])
    assert sql.count(TAG_LIST) == 1 and sql.count("EXISTS") == 1
    # Collection "tiny" (2) is smaller than tag "common"; "big" is larger than "rare".
    assert COLLECTION_LIST in where(tags=["common"], collection_id=2)
    assert TAG_LIST in where(tags=["rare"], collection_id=1)
    assert COLLECTION_LIST not in where(tags=["rare"], collection_id=1)
    # With a keyword, a known-small list leads without counting the hits...
    sql = where(q="harbor", tags=["rare"])
    assert TAG_LIST in sql and "+a.id IN (SELECT rowid FROM asset_fts" in sql
    # ...otherwise the hits are counted and the smallest of all lists leads:
    # 15 assets say harbor, "big" holds about 20, "common" is on most.
    sql = where(q="harbor", tags=["common"], collection_id=1)
    assert KEYWORD_LEADS in sql and TAG_LIST not in sql and COLLECTION_LIST not in sql
    monkeypatch.setattr(search, "_FEW_MATCHES", 1)
    sql = where(q="harbor", collection_id=2)
    assert COLLECTION_LIST in sql and "+a.id IN (SELECT rowid FROM asset_fts" in sql
    # A lead list keeps status and media type out of index selection.
    assert "+a.status" in where(tags=["rare"], media_type="image")
    assert "+a.media_type" in where(tags=["rare"], media_type="image")
    # No list at all: status stays usable.
    assert where(media_type="image").strip().startswith("a.status = ?")


def _plan(conn, where, params, sort) -> str:
    return " | ".join(r[3] for r in conn.execute(
        f"EXPLAIN QUERY PLAN SELECT a.* FROM assets a WHERE {where} "
        f"ORDER BY {search.SORTS[sort]} LIMIT 24", params))


@pytest.mark.parametrize("sort, index", [("newest", "idx_assets_created"), ("oldest", "idx_assets_created"),
                                         ("name", "idx_assets_title"), ("largest", "idx_assets_size")])
def test_per_row_page_walks_the_sort_index_without_sorting(catalog, sort, index):
    where, params = search.build_where(q="harbor", tags=["rare", "common"], exclude_tags=["half"],
                                       media_type="image", collection_id=1, per_row=True)
    assert where.startswith("+a.status = ?")
    assert TAG_LIST not in where and COLLECTION_LIST not in where and "NOT IN" not in where
    assert "+a.id IN (SELECT rowid FROM asset_fts" in where
    plan = _plan(catalog, where, params, sort)
    assert f"SCAN a USING INDEX {index}" in plan and "ORDER BY" not in plan, plan


def test_rare_tag_page_reads_only_that_tags_assets(catalog):
    """The point of starting from the tag: the plan must not go through
    every asset of the status."""
    where, params = search.build_where(tags=["rare"])
    plan = [r[3] for r in catalog.execute(
        f"EXPLAIN QUERY PLAN SELECT a.* FROM assets a WHERE {where} "
        f"ORDER BY {search.SORTS['newest']} LIMIT 24", params)]
    on_assets = [line for line in plan if " a " in f" {line} " and "asset_tags" not in line]
    assert on_assets and all("PRIMARY KEY" in line for line in on_assets), plan
    assert any("idx_asset_tags_tag" in line for line in plan), plan
