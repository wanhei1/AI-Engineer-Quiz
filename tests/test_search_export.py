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


# --------------------------------------------------------------------------
# Combined filters
# --------------------------------------------------------------------------
def scenario_params(target_id, **extra):
    """The quiz scenario: keyword, collection, include and exclude tags."""
    params = {"q": "harbor", "collection_id": target_id,
              "tags": ["approved", "campaign"], "exclude_tags": ["internal"], "limit": 200}
    params.update(extra)
    return params


def test_business_scenario_combined_filters(client, auth, data, target_id):
    r = client.get("/api/assets", params=scenario_params(target_id), headers=auth)
    assert r.status_code == 200
    body = r.json()
    assert body["total"] == len(scenario.EXPECTED_MATCHES)
    assert sorted(keys_of(data, body["items"])) == sorted(scenario.EXPECTED_MATCHES)


@pytest.mark.parametrize("drop, extra_key", [
    ("exclude_tags", "x_internal"),
    ("collection_id", "x_other_collection"),
    ("q", "x_no_keyword"),
])
def test_each_condition_narrows_results(client, auth, data, target_id, drop, extra_key):
    params = scenario_params(target_id)
    params.pop(drop)
    keys = keys_of(data, client.get("/api/assets", params=params, headers=auth).json()["items"])
    assert extra_key in keys


def test_tag_match_is_whole_name_not_fts_token(client, auth, data, target_id):
    # FTS would split "campaign-2025" and match "campaign"; the tag filter must not.
    keys = keys_of(data, client.get("/api/assets", params={"tags": "campaign", "limit": 200},
                                    headers=auth).json()["items"])
    assert "x_tag_prefix" not in keys
    keys = keys_of(data, client.get("/api/assets", params={"tags": "campaign-2025"},
                                    headers=auth).json()["items"])
    assert keys == ["x_tag_prefix"]


def test_tag_case_whitespace_and_duplicates_are_normalised(client, auth, data, target_id):
    base = client.get("/api/assets", params=scenario_params(target_id), headers=auth).json()
    noisy = client.get("/api/assets", headers=auth, params=scenario_params(
        target_id, tags=[" Approved", "CAMPAIGN", "approved", ""], exclude_tags=["Internal", "internal"],
    )).json()
    assert noisy["total"] == base["total"]
    assert [i["uuid"] for i in noisy["items"]] == [i["uuid"] for i in base["items"]]


def test_tag_both_included_and_excluded_returns_nothing(client, auth, data, target_id):
    body = client.get("/api/assets", headers=auth,
                      params=scenario_params(target_id, exclude_tags=["internal", "Campaign"])).json()
    assert body["total"] == 0 and body["items"] == []


def test_unknown_tag_or_collection_returns_nothing(client, auth, data):
    assert client.get("/api/assets", params={"tags": "no-such-tag"}, headers=auth).json()["total"] == 0
    assert client.get("/api/assets", params={"collection_id": 999999}, headers=auth).json()["total"] == 0


def test_media_type_filter_combines_with_scenario(client, auth, data, target_id):
    body = client.get("/api/assets", headers=auth,
                      params=scenario_params(target_id, media_type="document")).json()
    assert keys_of(data, body["items"]) == ["m7"]


def test_legacy_single_tag_param_still_works(client, auth, data):
    keys = keys_of(data, client.get("/api/assets", params={"tag": "internal"}, headers=auth).json()["items"])
    assert keys == ["x_internal"]
