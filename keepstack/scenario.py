"""Reproducible dataset for the "harbor campaign" export scenario.

The demo seed has no harbor assets and none of the tags the scenario needs
(approved / campaign / internal), so this module builds a small fixed
catalog that exercises every rule of the combined filter:

  * 7 assets match: keyword "harbor", collection "Harbor Campaign", tags
    approved AND campaign, not internal, active.
  * every other asset misses exactly one condition, so a wrong rule shows
    up as one extra or one missing row.
  * four matches share the same created_at to exercise paging ties.
  * one match carries Chinese text, commas, quotes and a newline for CSV.

Used by ``python -m keepstack seed-scenario`` and by the test suite, so the
data a reviewer clicks through is the data the tests assert on.
"""
from __future__ import annotations

import io
import uuid as uuidlib

from PIL import Image

from . import ingest
from .audit import now_iso
from .db import get_conn

TARGET_COLLECTION = "Harbor Campaign"
OTHER_COLLECTION = "Other Projects"

TIE = "2026-03-02T08:00:00+00:00"

# (key, title, description, tags, collection, created_at, status, file ext)
ASSETS = [
    # --- expected matches -------------------------------------------------
    ("m1", "Harbor sunrise", "Morning light over the docks",
     ["approved", "campaign"], TARGET_COLLECTION, "2026-03-01T08:00:00+00:00", "active", "jpg"),
    ("m2", "Harbor crane at dusk", "Container cranes",
     ["approved", "campaign", "skyline"], TARGET_COLLECTION, TIE, "active", "jpg"),
    ("m3", "Harbor ferry terminal", "Commuter ferries",
     ["approved", "campaign"], TARGET_COLLECTION, TIE, "active", "jpg"),
    ("m4", "Harbor fish market", "Early trading",
     ["approved", "campaign", "food"], TARGET_COLLECTION, TIE, "active", "jpg"),
    ("m5", '港口夜景 Harbor night, "blue hour"', '第一行，含逗号, 和引号 "quoted"\n第二行',
     ["approved", "campaign"], TARGET_COLLECTION, TIE, "active", "jpg"),
    ("m6", "Old lighthouse", "Seen from the outer harbor wall",
     ["approved", "campaign"], TARGET_COLLECTION, "2026-03-03T08:00:00+00:00", "active", "jpg"),
    ("m7", "Harbor campaign brief", "Copy deck for the launch",
     ["approved", "campaign"], TARGET_COLLECTION, "2026-03-04T08:00:00+00:00", "active", "txt"),
    # --- near misses: each fails exactly one condition ---------------------
    ("x_internal", "Harbor staff roster", "Internal only",
     ["approved", "campaign", "internal"], TARGET_COLLECTION, "2026-03-05T08:00:00+00:00", "active", "jpg"),
    ("x_unapproved", "Harbor pier draft", "Awaiting sign-off",
     ["campaign"], TARGET_COLLECTION, "2026-03-05T08:00:00+00:00", "active", "jpg"),
    ("x_tag_prefix", "Harbor promo 2025", "Last year's campaign",
     ["approved", "campaign-2025"], TARGET_COLLECTION, "2026-03-05T08:00:00+00:00", "active", "jpg"),
    ("x_deleted", "Harbor archive", "Removed from the catalog",
     ["approved", "campaign"], TARGET_COLLECTION, "2026-03-05T08:00:00+00:00", "deleted", "jpg"),
    ("x_other_collection", "Harbor bridge", "Belongs to another project",
     ["approved", "campaign"], OTHER_COLLECTION, "2026-03-05T08:00:00+00:00", "active", "jpg"),
    ("x_no_collection", "Harbor tugboat", "Not filed in any collection",
     ["approved", "campaign"], None, "2026-03-05T08:00:00+00:00", "active", "jpg"),
    ("x_no_keyword", "City skyline", "Downtown towers",
     ["approved", "campaign"], TARGET_COLLECTION, "2026-03-05T08:00:00+00:00", "active", "jpg"),
]

EXPECTED_MATCHES = ["m1", "m2", "m3", "m4", "m5", "m6", "m7"]


def _file_bytes(index: int, ext: str, title: str) -> bytes:
    if ext == "txt":
        return f"{title}\n".encode("utf-8")
    # Distinct colours keep every file unique, so dedup never merges two assets.
    buf = io.BytesIO()
    Image.new("RGB", (64, 48), (20 + index * 15, 120, 200 - index * 10)).save(buf, format="JPEG")
    return buf.getvalue()


def _tag_id(conn, name: str) -> int:
    conn.execute("INSERT OR IGNORE INTO tags (name) VALUES (?)", (name,))
    return conn.execute("SELECT id FROM tags WHERE name = ?", (name,)).fetchone()["id"]


def _collection_id(conn, name: str) -> int:
    row = conn.execute("SELECT id FROM collections WHERE name = ?", (name,)).fetchone()
    if row:
        return row["id"]
    cur = conn.execute(
        "INSERT INTO collections (uuid, name, description, kind, created_at) VALUES (?,?,?, 'folder', ?)",
        (str(uuidlib.uuid4()), name, "Search and export scenario", now_iso()))
    return cur.lastrowid


def scenario_present() -> bool:
    return get_conn().execute(
        "SELECT 1 FROM collections WHERE name = ?", (TARGET_COLLECTION,)).fetchone() is not None


def load_scenario() -> dict[str, dict]:
    """Ingest the scenario and return ``{key: {"id", "uuid", "title"}}``."""
    conn = get_conn()
    out: dict[str, dict] = {}
    for index, (key, title, desc, tags, collection, created_at, status, ext) in enumerate(ASSETS):
        asset = ingest.ingest_stream(io.BytesIO(_file_bytes(index, ext, title)),
                                     f"{key}.{ext}", run_ai=False, title=title)
        aid = asset["id"]
        conn.execute(
            "UPDATE assets SET description = ?, created_at = ?, updated_at = ?, status = ? WHERE id = ?",
            (desc, created_at, created_at, status, aid))
        for name in tags:
            conn.execute("INSERT OR IGNORE INTO asset_tags (asset_id, tag_id, source) VALUES (?,?, 'manual')",
                         (aid, _tag_id(conn, name)))
        if collection:
            conn.execute(
                "INSERT OR IGNORE INTO collection_assets (collection_id, asset_id, added_at) VALUES (?,?,?)",
                (_collection_id(conn, collection), aid, now_iso()))
        conn.commit()
        ingest.reindex_fts(aid)
        out[key] = {"id": aid, "uuid": asset["uuid"], "title": title}
    return out


def run_scenario_seed() -> None:
    from .db import init_db
    init_db()
    if scenario_present():
        print(f"Scenario already loaded (collection '{TARGET_COLLECTION}' exists); nothing to do.")
        return
    created = load_scenario()
    print(f"Loaded {len(created)} scenario assets into '{TARGET_COLLECTION}' and '{OTHER_COLLECTION}'.")
    print(f"Expected result for the quiz scenario: {len(EXPECTED_MATCHES)} assets.")
