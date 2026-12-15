"""API tests for combined filters, paging and CSV export.

Every test runs against the fixed dataset in keepstack/scenario.py, loaded
into an emptied catalog, so totals and orderings are exact.
"""
import pytest
from fastapi.testclient import TestClient

from keepstack import scenario
from keepstack.app import app
from keepstack.db import get_conn, init_db


def _wipe_catalog() -> None:
    """Remove assets left by other test modules sharing the data dir."""
    conn = get_conn()
    for table in ("collection_assets", "asset_tags", "asset_custom_values", "asset_metadata",
                  "asset_versions", "assets", "collections", "tags", "asset_fts"):
        conn.execute(f"DELETE FROM {table}")
    conn.commit()


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


@pytest.fixture(scope="module")
def auth(client):
    r = client.post("/api/auth/login", json={"username": "admin", "password": "admin"})
    assert r.status_code == 200, r.text
    return {"Authorization": "Bearer " + r.json()["token"]}


@pytest.fixture(scope="module")
def data(client):
    init_db()
    _wipe_catalog()
    return scenario.load_scenario()


@pytest.fixture(scope="module")
def target_id(data):
    return get_conn().execute("SELECT id FROM collections WHERE name = ?",
                              (scenario.TARGET_COLLECTION,)).fetchone()["id"]


def keys_of(data, items):
    by_uuid = {v["uuid"]: k for k, v in data.items()}
    return [by_uuid[i["uuid"]] for i in items]


def test_scenario_loads_every_asset(data):
    assert set(data) == {a[0] for a in scenario.ASSETS}
    active = get_conn().execute("SELECT COUNT(*) c FROM assets WHERE status = 'active'").fetchone()["c"]
    assert active == len(scenario.ASSETS) - 1  # x_deleted
