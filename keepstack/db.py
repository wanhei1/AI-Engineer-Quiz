"""SQLite access layer and schema.

Keepstack uses a single SQLite database with WAL mode and FTS5 full-text
search. SQLite keeps the install dependency-free and makes the whole
repository a single portable file plus a blob directory: no external
database server to provision, back up, or secure.
"""
from __future__ import annotations

import re
import sqlite3
import threading
from contextlib import contextmanager
from typing import Iterator

from .config import config

SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS schema_meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY,
    username      TEXT UNIQUE NOT NULL,
    email         TEXT,
    full_name     TEXT,
    password_hash TEXT NOT NULL,
    role          TEXT NOT NULL DEFAULT 'viewer',
    is_active     INTEGER NOT NULL DEFAULT 1,
    created_at    TEXT NOT NULL,
    last_login    TEXT
);

CREATE TABLE IF NOT EXISTS assets (
    id                INTEGER PRIMARY KEY,
    uuid              TEXT UNIQUE NOT NULL,
    sha256            TEXT NOT NULL,
    filename          TEXT NOT NULL,
    original_filename TEXT,
    mime_type         TEXT,
    media_type        TEXT,
    ext               TEXT,
    size              INTEGER,
    width             INTEGER,
    height            INTEGER,
    duration          REAL,
    title             TEXT,
    description       TEXT,
    alt_text          TEXT,
    status            TEXT NOT NULL DEFAULT 'active',
    storage_key       TEXT NOT NULL,
    thumb_key         TEXT,
    license           TEXT,
    rights_statement  TEXT,
    credit            TEXT,
    usage_expiry      TEXT,
    retention_until   TEXT,
    dc_creator        TEXT,
    dc_subject        TEXT,
    dc_publisher      TEXT,
    dc_date           TEXT,
    uploaded_by       INTEGER,
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL,
    embedding         BLOB,
    FOREIGN KEY (uploaded_by) REFERENCES users (id) ON DELETE SET NULL
);
CREATE INDEX IF NOT EXISTS idx_assets_sha    ON assets (sha256);
CREATE INDEX IF NOT EXISTS idx_assets_status ON assets (status);
CREATE INDEX IF NOT EXISTS idx_assets_media  ON assets (media_type);
CREATE INDEX IF NOT EXISTS idx_assets_created ON assets (created_at);

CREATE TABLE IF NOT EXISTS asset_metadata (
    asset_id  INTEGER PRIMARY KEY,
    exif_json TEXT,
    iptc_json TEXT,
    xmp_json  TEXT,
    raw_json  TEXT,
    FOREIGN KEY (asset_id) REFERENCES assets (id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS custom_fields (
    id          INTEGER PRIMARY KEY,
    key         TEXT UNIQUE NOT NULL,
    label       TEXT NOT NULL,
    field_type  TEXT NOT NULL DEFAULT 'text',
    options_json TEXT,
    required    INTEGER NOT NULL DEFAULT 0,
    sort_order  INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS asset_custom_values (
    asset_id INTEGER NOT NULL,
    field_id INTEGER NOT NULL,
    value    TEXT,
    PRIMARY KEY (asset_id, field_id),
    FOREIGN KEY (asset_id) REFERENCES assets (id) ON DELETE CASCADE,
    FOREIGN KEY (field_id) REFERENCES custom_fields (id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS tags (
    id       INTEGER PRIMARY KEY,
    name     TEXT UNIQUE NOT NULL,
    category TEXT
);

CREATE TABLE IF NOT EXISTS asset_tags (
    asset_id   INTEGER NOT NULL,
    tag_id     INTEGER NOT NULL,
    source     TEXT NOT NULL DEFAULT 'manual',
    confidence REAL,
    PRIMARY KEY (asset_id, tag_id),
    FOREIGN KEY (asset_id) REFERENCES assets (id) ON DELETE CASCADE,
    FOREIGN KEY (tag_id)   REFERENCES tags (id)   ON DELETE CASCADE
);

-- Facet counts per status, kept equal to a recount by the triggers in
-- DERIVED, so a list request reads two small tables instead of aggregating
-- assets and asset_tags. Rows may sit at n = 0; '' stands for a NULL media type.
CREATE TABLE IF NOT EXISTS tag_counts (
    status TEXT    NOT NULL,
    tag_id INTEGER NOT NULL REFERENCES tags (id) ON DELETE CASCADE,
    n      INTEGER NOT NULL,
    PRIMARY KEY (status, tag_id)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS media_counts (
    status     TEXT    NOT NULL,
    media_type TEXT    NOT NULL,
    n          INTEGER NOT NULL,
    PRIMARY KEY (status, media_type)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS collections (
    id          INTEGER PRIMARY KEY,
    uuid        TEXT UNIQUE NOT NULL,
    name        TEXT NOT NULL,
    description TEXT,
    parent_id   INTEGER,
    kind        TEXT NOT NULL DEFAULT 'folder',
    query_json  TEXT,
    created_by  INTEGER,
    created_at  TEXT NOT NULL,
    FOREIGN KEY (parent_id) REFERENCES collections (id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS collection_assets (
    collection_id INTEGER NOT NULL,
    asset_id      INTEGER NOT NULL,
    added_at      TEXT,
    sort_order    INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (collection_id, asset_id),
    FOREIGN KEY (collection_id) REFERENCES collections (id) ON DELETE CASCADE,
    FOREIGN KEY (asset_id)      REFERENCES assets (id)      ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS asset_versions (
    id          INTEGER PRIMARY KEY,
    asset_id    INTEGER NOT NULL,
    version_no  INTEGER NOT NULL,
    sha256      TEXT,
    storage_key TEXT,
    size        INTEGER,
    note        TEXT,
    created_by  INTEGER,
    created_at  TEXT,
    FOREIGN KEY (asset_id) REFERENCES assets (id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS share_links (
    id             INTEGER PRIMARY KEY,
    token          TEXT UNIQUE NOT NULL,
    target_type    TEXT NOT NULL,
    target_id      INTEGER NOT NULL,
    permission     TEXT NOT NULL DEFAULT 'view',
    expires_at     TEXT,
    max_downloads  INTEGER,
    download_count INTEGER NOT NULL DEFAULT 0,
    password_hash  TEXT,
    created_by     INTEGER,
    created_at     TEXT,
    revoked        INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS audit_log (
    id          INTEGER PRIMARY KEY,
    ts          TEXT NOT NULL,
    user_id     INTEGER,
    username    TEXT,
    action      TEXT NOT NULL,
    target_type TEXT,
    target_id   TEXT,
    detail      TEXT,
    ip          TEXT
);
CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit_log (ts);

CREATE TABLE IF NOT EXISTS saved_searches (
    id         INTEGER PRIMARY KEY,
    user_id    INTEGER,
    name       TEXT,
    query_json TEXT,
    created_at TEXT
);

CREATE VIRTUAL TABLE IF NOT EXISTS asset_fts USING fts5(
    title, description, alt_text, filename, tags, metadata_text, custom_text,
    tokenize = 'porter unicode61'
);
"""

# Indexes and triggers that serve search. All of it can be dropped and rebuilt
# from the tables, which is what bulk_load() does.
DERIVED = """
-- search.SORTS orders by created_at (idx_assets_created), title or size.
-- None of these starts with status, so a soft delete does not move them.
CREATE INDEX IF NOT EXISTS idx_assets_title ON assets (title);
CREATE INDEX IF NOT EXISTS idx_assets_size  ON assets (size);
-- Counts a media-type filter without reading asset rows.
CREATE INDEX IF NOT EXISTS idx_assets_media_status ON assets (media_type, status);
-- "Assets of a tag". The primary key only serves "tags of an asset".
CREATE INDEX IF NOT EXISTS idx_asset_tags_tag ON asset_tags (tag_id, asset_id);

CREATE TRIGGER IF NOT EXISTS trg_count_tag_added AFTER INSERT ON asset_tags
BEGIN
    INSERT INTO tag_counts (status, tag_id, n)
    SELECT status, NEW.tag_id, 1 FROM assets WHERE id = NEW.asset_id
    ON CONFLICT (status, tag_id) DO UPDATE SET n = n + 1;
END;
CREATE TRIGGER IF NOT EXISTS trg_count_tag_removed AFTER DELETE ON asset_tags
BEGIN
    UPDATE tag_counts SET n = n - 1
    WHERE tag_id = OLD.tag_id AND status = (SELECT status FROM assets WHERE id = OLD.asset_id);
END;
-- A link is counted when inserted and when deleted; editing it in place
-- would bypass both.
CREATE TRIGGER IF NOT EXISTS trg_count_tag_fixed BEFORE UPDATE OF asset_id, tag_id ON asset_tags
BEGIN
    SELECT RAISE(ABORT, 'asset_tags rows are replaced, not edited');
END;
CREATE TRIGGER IF NOT EXISTS trg_count_asset_added AFTER INSERT ON assets
BEGIN
    INSERT INTO media_counts (status, media_type, n)
    VALUES (NEW.status, COALESCE(NEW.media_type, ''), 1)
    ON CONFLICT (status, media_type) DO UPDATE SET n = n + 1;
END;
-- Soft delete, restore or reclassification moves the asset's contribution.
CREATE TRIGGER IF NOT EXISTS trg_count_asset_changed AFTER UPDATE OF status, media_type ON assets
WHEN OLD.status IS NOT NEW.status OR OLD.media_type IS NOT NEW.media_type
BEGIN
    UPDATE media_counts SET n = n - 1
    WHERE status = OLD.status AND media_type = COALESCE(OLD.media_type, '');
    INSERT INTO media_counts (status, media_type, n)
    VALUES (NEW.status, COALESCE(NEW.media_type, ''), 1)
    ON CONFLICT (status, media_type) DO UPDATE SET n = n + 1;
    UPDATE tag_counts SET n = n - 1
    WHERE status = OLD.status AND tag_id IN (SELECT tag_id FROM asset_tags WHERE asset_id = NEW.id);
    INSERT INTO tag_counts (status, tag_id, n)
    SELECT NEW.status, tag_id, 1 FROM asset_tags WHERE asset_id = NEW.id
    ON CONFLICT (status, tag_id) DO UPDATE SET n = n + 1;
END;
-- Hard delete: unlink the tags while the asset's status can still be read.
-- The foreign-key cascade would unlink them after the row is gone.
CREATE TRIGGER IF NOT EXISTS trg_count_asset_removed BEFORE DELETE ON assets
BEGIN
    DELETE FROM asset_tags WHERE asset_id = OLD.id;
    UPDATE media_counts SET n = n - 1
    WHERE status = OLD.status AND media_type = COALESCE(OLD.media_type, '');
END;
"""

_local = threading.local()


def get_conn() -> sqlite3.Connection:
    """One connection per thread (SQLite connections are not thread-safe)."""
    conn = getattr(_local, "conn", None)
    if conn is None:
        config.ensure_dirs()
        conn = sqlite3.connect(config.db_path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 5000")
        _local.conn = conn
    return conn


@contextmanager
def transaction() -> Iterator[sqlite3.Connection]:
    conn = get_conn()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def init_db() -> None:
    """Create the schema if it does not exist. Idempotent."""
    config.ensure_dirs()
    conn = get_conn()
    conn.executescript(SCHEMA + DERIVED)
    # Counts are built once: for a database that predates the count tables,
    # and after a bulk load. From then on the triggers keep them exact.
    if not conn.execute("SELECT 1 FROM schema_meta WHERE key = 'facet_counts_built'").fetchone():
        rebuild_facet_counts(conn)
        conn.execute("INSERT INTO schema_meta (key, value) VALUES ('facet_counts_built', '1')")
    conn.commit()


def rebuild_facet_counts(conn: sqlite3.Connection) -> None:
    """Recompute both count tables from the base tables. The caller commits."""
    conn.execute("DELETE FROM tag_counts")
    conn.execute(
        """INSERT INTO tag_counts (status, tag_id, n)
           SELECT a.status, at.tag_id, COUNT(*)
           FROM asset_tags at JOIN assets a ON a.id = at.asset_id
           GROUP BY a.status, at.tag_id""")
    conn.execute("DELETE FROM media_counts")
    conn.execute(
        """INSERT INTO media_counts (status, media_type, n)
           SELECT status, COALESCE(media_type, ''), COUNT(*) FROM assets GROUP BY 1, 2""")


@contextmanager
def bulk_load() -> Iterator[sqlite3.Connection]:
    """Insert many rows at the speed of the bare tables.

    Maintaining DERIVED row by row costs several times the insert itself
    (200k assets: 30 s against 10 s), so it is dropped for the duration and
    built once at the end. The marker goes first: if the process dies midway,
    the next init_db() rebuilds. Searches are slow until then, so this is for
    an offline import, not for a request handler.
    """
    conn = get_conn()
    conn.execute("DELETE FROM schema_meta WHERE key = 'facet_counts_built'")
    for kind, name in re.findall(r"CREATE (INDEX|TRIGGER) IF NOT EXISTS (\w+)", DERIVED):
        conn.execute(f"DROP {kind} IF EXISTS {name}")
    conn.commit()
    try:
        with transaction():
            yield conn
    finally:
        init_db()
