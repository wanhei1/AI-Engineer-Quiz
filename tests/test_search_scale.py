"""Tests for what keeps list requests fast on a large catalog.

Two things must hold however the queries are phrased:

* the facet count tables always equal a recount from the base tables,
  whatever writes happened;
* a filter returns the same rows whichever id list the query starts from,
  or when it walks the sort index instead, for count, page and export.
"""
import itertools
import sqlite3
import uuid

import pytest

from keepstack import ingest, search
from keepstack.db import bulk_load, get_conn, init_db, rebuild_facet_counts


def _add_asset(conn, i: int, *, status="active", media="image", tags=()) -> None:
    # created_at runs against id order and repeats, so sort order is not id order.
    created = f"2026-01-{28 - (i % 7):02d}T00:00:00+00:00"
    conn.execute(
        """INSERT INTO assets (id, uuid, sha256, filename, media_type, size, title, status,
                               storage_key, created_at, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        (i, str(uuid.uuid4()), f"{i:064x}", f"f{i}.jpg", media, (i * 37) % 11,
         f"title {i % 5}" + (" harbor" if i % 4 == 1 else ""), status, f"k{i}", created, created))
    conn.executemany(
        "INSERT INTO asset_tags (asset_id, tag_id) SELECT ?, id FROM tags WHERE name = ?",
        [(i, name) for name in tags])


@pytest.fixture(scope="module")
def catalog():
    """60 assets: 'common' on most, 'half' on every other, 'rare' on three;
    a third of them in collection 1, two in collection 2; a quarter say harbor."""
    init_db()
    conn = get_conn()
    for table in ("collection_assets", "asset_tags", "asset_custom_values", "asset_metadata",
                  "asset_versions", "assets", "collections", "tags", "asset_fts"):
        conn.execute(f"DELETE FROM {table}")
    conn.executemany("INSERT INTO tags (name) VALUES (?)",
                     [(t,) for t in ("common", "half", "rare", "internal", "unused")])
    for i in range(1, 61):
        tags = [t for t, on in (("common", i % 10 != 0), ("half", i % 2 == 0),
                                ("rare", i in (7, 20, 41)), ("internal", i % 6 == 0)) if on]
        _add_asset(conn, i, status="deleted" if i % 13 == 0 else "active",
                   media=("image", "video", None)[i % 3], tags=tags)
    for cid, members in ((1, range(3, 61, 3)), (2, (5, 9))):
        conn.execute("INSERT INTO collections (id, uuid, name, created_at) VALUES (?,?,?,?)",
                     (cid, str(uuid.uuid4()), f"c{cid}", "2026-01-01"))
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
    media = {(r[0], r[1] or None): r[2] for r in conn.execute(
        "SELECT status, media_type, n FROM media_counts WHERE n != 0")}
    return tags, media


WRITES = {
    "tag added": "INSERT OR IGNORE INTO asset_tags (asset_id, tag_id) SELECT 1, id FROM tags WHERE name = 'rare'",
    "same tag added again": "INSERT OR IGNORE INTO asset_tags (asset_id, tag_id) SELECT 1, id FROM tags WHERE name = 'rare'",
    "tag removed": "DELETE FROM asset_tags WHERE asset_id = 2 AND tag_id = (SELECT id FROM tags WHERE name = 'half')",
    "asset soft-deleted": "UPDATE assets SET status = 'deleted' WHERE id = 4",
    "asset restored": "UPDATE assets SET status = 'active' WHERE id = 13",
    "status rewritten unchanged": "UPDATE assets SET status = 'active' WHERE id = 5",
    "media type changed": "UPDATE assets SET media_type = 'audio' WHERE id = 6",
    "media type cleared": "UPDATE assets SET media_type = NULL WHERE id = 8",
    "media type set from NULL": "UPDATE assets SET media_type = 'image' WHERE id = 3",
    "status and media type together": "UPDATE assets SET status = 'deleted', media_type = NULL WHERE id = 10",
    "active asset hard-deleted": "DELETE FROM assets WHERE id = 12",
    "deleted asset hard-deleted": "DELETE FROM assets WHERE id = 26",
    "tag deleted": "DELETE FROM tags WHERE name = 'internal'",
}


@pytest.mark.parametrize("name", ["initial load", *WRITES])
def test_counts_equal_a_recount_after_every_kind_of_write(catalog, name):
    # Runs in declaration order on purpose: each write lands on the state the
    # previous ones left.
    if name in WRITES:
        catalog.execute(WRITES[name])
        catalog.commit()
    assert _stored(catalog) == _recount(catalog)
    assert catalog.execute("SELECT COUNT(*) FROM tag_counts WHERE n < 0").fetchone()[0] == 0


def test_tag_links_cannot_be_edited_in_place(catalog):
    with pytest.raises(sqlite3.IntegrityError):
        catalog.execute("UPDATE asset_tags SET tag_id = tag_id + 1 WHERE asset_id = 9")


def test_rolled_back_write_leaves_counts_unchanged(catalog):
    before = _stored(catalog)
    catalog.execute("UPDATE assets SET status = 'deleted' WHERE status = 'active'")
    catalog.rollback()
    assert _stored(catalog) == before == _recount(catalog)


def test_facets_report_the_recounted_numbers(catalog):
    tags, media = _recount(catalog)
    names = dict(catalog.execute("SELECT id, name FROM tags").fetchall())
    facets = search._facets("active")
    assert {f["value"]: f["count"] for f in facets["tags"]} == {
        names[tid]: n for (status, tid), n in tags.items() if status == "active"}
    assert {f["value"]: f["count"] for f in facets["media_types"]} == {
        mt: n for (status, mt), n in media.items() if status == "active"}
    counts = [f["count"] for f in facets["tags"]]
    assert counts == sorted(counts, reverse=True)


def _derived_objects(conn) -> set:
    return {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE name LIKE 'trg_count_%' OR name IN "
        "('idx_assets_title', 'idx_assets_size', 'idx_assets_media_status', 'idx_asset_tags_tag')")}


def test_counts_are_built_for_a_database_that_has_none(catalog):
    """A database from before the count tables existed, or one whose counts
    went wrong: no marker means init_db() builds them."""
    expected = _recount(catalog)
    catalog.execute("UPDATE tag_counts SET n = n + 5")
    catalog.execute("DELETE FROM media_counts")
    catalog.execute("DELETE FROM schema_meta WHERE key = 'facet_counts_built'")
    catalog.commit()
    init_db()
    assert _stored(catalog) == expected


def test_bulk_load_skips_the_triggers_and_rebuilds_once(catalog):
    everything = _derived_objects(catalog)
    assert len(everything) == 10
    with bulk_load() as conn:
        assert _derived_objects(conn) == set()
        for i in range(200, 210):
            _add_asset(conn, i, media=None, tags=["rare", "half"])
    for i in range(200, 210):
        ingest.reindex_fts(i)  # the filter tests below search these by keyword too
    assert _derived_objects(catalog) == everything
    assert _stored(catalog) == _recount(catalog)
    assert catalog.execute("SELECT COUNT(*) FROM assets WHERE id >= 200").fetchone()[0] == 10


def test_failed_bulk_load_rolls_back_and_restores_everything(catalog):
    before = _stored(catalog)
    with pytest.raises(RuntimeError):
        with bulk_load() as conn:
            _add_asset(conn, 300, tags=["rare"])
            raise RuntimeError("source file was corrupt")
    assert len(_derived_objects(catalog)) == 10
    assert _stored(catalog) == before == _recount(catalog)
    rebuild_facet_counts(catalog)  # and a rebuild from scratch agrees
    assert _stored(catalog) == before


# --------------------------------------------------------------------------
# Filters: every phrasing returns the same rows
# --------------------------------------------------------------------------
def _brute_force(conn, *, q="", tags=(), exclude_tags=(), media_type=None,
                 collection_id=None, sort="newest"):
    """The expected ids, computed in Python from the raw tables."""
    tag_sets: dict[int, set] = {}
    for r in conn.execute("SELECT at.asset_id, t.name FROM asset_tags at JOIN tags t ON t.id = at.tag_id"):
        tag_sets.setdefault(r["asset_id"], set()).add(r["name"])
    members = {r["asset_id"] for r in conn.execute(
        "SELECT asset_id FROM collection_assets WHERE collection_id = ?", (collection_id,))}
    rows = [r for r in conn.execute("SELECT * FROM assets WHERE status = 'active'")
            if q in r["title"]
            and (collection_id is None or r["id"] in members)
            and set(tags) <= tag_sets.get(r["id"], set())
            and not set(exclude_tags) & tag_sets.get(r["id"], set())
            and (media_type is None or r["media_type"] == media_type)]
    column, reverse = {"newest": ("created_at", True), "oldest": ("created_at", False),
                       "name": ("title", False), "largest": ("size", True)}[sort]
    return [r["id"] for r in sorted(rows, key=lambda r: (r[column], r["id"]), reverse=reverse)]


FILTERS = [
    dict(),
    dict(tags=["rare"]),
    dict(tags=["common", "half"]),
    dict(tags=["half", "rare"]),
    dict(tags=["unused"]),
    dict(tags=["common", "no-such-tag"]),
    dict(exclude_tags=["half", "no-such-tag"]),
    dict(tags=["common"], exclude_tags=["half"], media_type="video"),
    dict(media_type="image"),
    dict(q="harbor"),
    dict(q="harbor", tags=["rare"]),
    dict(q="harbor", tags=["common"], exclude_tags=["half"], media_type="image"),
    dict(collection_id=1, exclude_tags=["half"]),
    dict(collection_id=2, tags=["common"]),
    dict(collection_id=999),
    dict(q="harbor", collection_id=1, tags=["common", "half"], exclude_tags=["rare"]),
]


# What counts as "few" decides whether a page walks the sort index.
# -1: every page walks. 5: only tiny results do not. Huge: none walks.
@pytest.mark.parametrize("few", [-1, 5, 10 ** 9])
@pytest.mark.parametrize("filters, sort", [
    *itertools.product(FILTERS, ["newest", "name"]), (FILTERS[2], "oldest"), (FILTERS[2], "largest")])
def test_every_phrasing_agrees_with_brute_force(catalog, monkeypatch, few, filters, sort):
    monkeypatch.setattr(search, "_FEW_MATCHES", few)
    expected = _brute_force(catalog, sort=sort, **filters)
    listed = []
    for offset in range(0, len(expected) + 7, 7):
        page = search.search(sort=sort, limit=7, offset=offset, **filters)
        assert page["total"] == len(expected)
        listed += [i["id"] for i in page["items"]]
    assert listed == expected
    assert [r["id"] for r in search.export_rows(sort=sort, **filters)] == expected


TAG_LIST = "a.id IN (SELECT x.asset_id FROM asset_tags"
COLLECTION_LIST = "a.id IN (SELECT ca.asset_id FROM collection_assets"
KEYWORD_LIST = "a.id IN (SELECT rowid FROM asset_fts"


def test_query_starts_from_the_smallest_list(catalog):
    where = lambda **kw: " " + search.build_where(**kw)[0]  # noqa: E731
    # Rarest tag leads; the other tag is probed.
    sql = where(tags=["common", "rare"])
    assert sql.count(TAG_LIST) == 1 and sql.count("EXISTS") == 1
    # Collection 2 (2 assets) is smaller than "common"; collection 1 is larger than "rare".
    assert COLLECTION_LIST in where(tags=["common"], collection_id=2)
    assert TAG_LIST in where(tags=["rare"], collection_id=1)
    # About 15 assets say harbor: fewer than "common" or collection 1, more than "rare".
    sql = where(q="harbor", tags=["common"], collection_id=1)
    assert " " + KEYWORD_LIST in sql and TAG_LIST not in sql and COLLECTION_LIST not in sql
    sql = where(q="harbor", tags=["rare"])
    assert TAG_LIST in sql and "+" + KEYWORD_LIST in sql
    # A starting list keeps status and media type out of index selection...
    assert "+a.status = ? AND +a.media_type = ?" in where(tags=["rare"], media_type="image")
    # ...and with none, they stay usable.
    assert where(media_type="image") == " a.status = ? AND a.media_type = ?"


def _plan(conn, where, params, sort) -> str:
    return " | ".join(r[3] for r in conn.execute(
        f"EXPLAIN QUERY PLAN SELECT a.* FROM assets a WHERE {where} "
        f"ORDER BY {search.SORTS[sort]} LIMIT 24", params))


def test_rare_tag_page_reads_only_that_tags_assets(catalog):
    plan = _plan(catalog, *search.build_where(tags=["rare"]), "newest")
    assert "SEARCH a USING INTEGER PRIMARY KEY" in plan and "idx_asset_tags_tag" in plan, plan


@pytest.mark.parametrize("sort, index", [("newest", "idx_assets_created"), ("oldest", "idx_assets_created"),
                                         ("name", "idx_assets_title"), ("largest", "idx_assets_size")])
def test_per_row_page_walks_the_sort_index_without_sorting(catalog, sort, index):
    where, params = search.build_where(q="harbor", tags=["common"], exclude_tags=["half"],
                                       media_type="image", collection_id=1, per_row=True)
    assert TAG_LIST not in where and COLLECTION_LIST not in where and "+" + KEYWORD_LIST in where
    plan = _plan(catalog, where, params, sort)
    assert f"SCAN a USING INDEX {index}" in plan and "ORDER BY" not in plan, plan
