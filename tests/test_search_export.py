"""API tests for combined filters, paging and CSV export.

Every test runs against the fixed dataset in keepstack/scenario.py, loaded
into an emptied catalog, so totals and orderings are exact.
"""
import csv
import io

import pytest
from fastapi.testclient import TestClient

from keepstack import scenario
from keepstack.app import app
from keepstack.db import get_conn, init_db
from keepstack.export import COLUMNS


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


# --------------------------------------------------------------------------
# Sorting and paging
# --------------------------------------------------------------------------
def _all_pages(client, auth, params, page_size):
    seen, offset, totals = [], 0, set()
    while True:
        body = client.get("/api/assets", headers=auth,
                          params={**params, "limit": page_size, "offset": offset}).json()
        totals.add(body["total"])
        if not body["items"]:
            break
        seen.extend(i["uuid"] for i in body["items"])
        offset += page_size
    return seen, totals


def _expected_order(data, sort):
    rows = [a for a in scenario.ASSETS if a[0] in scenario.EXPECTED_MATCHES]
    rows.sort(key=lambda a: (a[5], data[a[0]]["id"]), reverse=(sort == "newest"))
    return [data[a[0]]["uuid"] for a in rows]


@pytest.mark.parametrize("sort", ["newest", "oldest"])
def test_keyword_search_respects_sort(client, auth, data, target_id, sort):
    body = client.get("/api/assets", params=scenario_params(target_id, sort=sort), headers=auth).json()
    assert [i["uuid"] for i in body["items"]] == _expected_order(data, sort)
    stamps = [i["created_at"] for i in body["items"]]
    assert stamps == sorted(stamps, reverse=(sort == "newest"))


@pytest.mark.parametrize("sort", ["newest", "oldest"])
@pytest.mark.parametrize("page_size", [1, 2, 3])
def test_paging_with_equal_created_at_has_no_gaps_or_repeats(client, auth, data, target_id,
                                                              sort, page_size):
    # m2..m5 share one created_at; every page size must still walk all 7 once.
    seen, totals = _all_pages(client, auth, scenario_params(target_id, sort=sort), page_size)
    assert totals == {len(scenario.EXPECTED_MATCHES)}
    assert len(seen) == len(set(seen))
    assert seen == _expected_order(data, sort)


def test_paging_is_repeatable(client, auth, data, target_id):
    params = scenario_params(target_id, limit=3, offset=3)
    first = client.get("/api/assets", params=params, headers=auth).json()["items"]
    second = client.get("/api/assets", params=params, headers=auth).json()["items"]
    assert [i["uuid"] for i in first] == [i["uuid"] for i in second]


def test_offset_past_the_end_returns_empty_page_with_total(client, auth, data, target_id):
    body = client.get("/api/assets", params=scenario_params(target_id, offset=50), headers=auth).json()
    assert body["items"] == [] and body["total"] == len(scenario.EXPECTED_MATCHES)


# --------------------------------------------------------------------------
# Input handling
# --------------------------------------------------------------------------
@pytest.mark.parametrize("params", [
    {"limit": -1}, {"limit": 0}, {"limit": 201}, {"limit": "abc"},
    {"offset": -1}, {"offset": "x"}, {"sort": "bogus"}, {"mode": "bogus"},
])
def test_invalid_paging_params_are_rejected(client, auth, data, params):
    r = client.get("/api/assets", params=params, headers=auth)
    assert r.status_code == 422, (params, r.status_code)


@pytest.mark.parametrize("q", ["!!!", '"', "*", "()", "-", "'", "%_", "   !  "])
def test_punctuation_only_query_returns_nothing_not_500(client, auth, data, q):
    r = client.get("/api/assets", params={"q": q}, headers=auth)
    assert r.status_code == 200
    assert r.json()["total"] == 0


@pytest.mark.parametrize("q", ['harbor"', '"harbor"', "harbor*", "(harbor)", "harbor:", "HARBOR"])
def test_fts_syntax_characters_are_treated_as_text(client, auth, data, target_id, q):
    base = client.get("/api/assets", params=scenario_params(target_id), headers=auth).json()
    body = client.get("/api/assets", params=scenario_params(target_id, q=q), headers=auth).json()
    assert [i["uuid"] for i in body["items"]] == [i["uuid"] for i in base["items"]]


def test_blank_query_means_no_keyword_filter(client, auth, data):
    a = client.get("/api/assets", params={"q": "   "}, headers=auth).json()["total"]
    b = client.get("/api/assets", headers=auth).json()["total"]
    assert a == b == len(scenario.ASSETS) - 1


def test_cjk_keyword(client, auth, data):
    keys = keys_of(data, client.get("/api/assets", params={"q": "港口"}, headers=auth).json()["items"])
    assert keys == ["m5"]


def test_only_active_assets(client, auth, data):
    for params in ({"q": "archive"}, {"status": "deleted"}, {"limit": 200}):
        keys = keys_of(data, client.get("/api/assets", params=params, headers=auth).json()["items"])
        assert "x_deleted" not in keys


def test_list_requires_login(client, data):
    assert client.get("/api/assets").status_code == 401


# --------------------------------------------------------------------------
# CSV export
# --------------------------------------------------------------------------
def export_csv(client, auth, params):
    r = client.get("/api/assets/export", params=params, headers=auth)
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("text/csv")
    assert r.content.startswith(b"\xef\xbb\xbf")  # BOM for Excel
    return list(csv.DictReader(io.StringIO(r.content.decode("utf-8-sig"), newline="")))


@pytest.mark.parametrize("sort", ["newest", "oldest"])
def test_export_matches_every_page_of_the_list(client, auth, data, target_id, sort):
    params = scenario_params(target_id, sort=sort)
    params.pop("limit")
    listed, _ = _all_pages(client, auth, params, page_size=2)
    rows = export_csv(client, auth, params)
    assert [r["uuid"] for r in rows] == listed
    assert len(rows) == len(scenario.EXPECTED_MATCHES)


def test_export_is_not_limited_to_the_current_page(client, auth, data, target_id):
    rows = export_csv(client, auth, scenario_params(target_id, limit=1, offset=3))
    assert len(rows) == len(scenario.EXPECTED_MATCHES)


def test_export_columns_and_tag_format(client, auth, data, target_id):
    r = client.get("/api/assets/export", params=scenario_params(target_id), headers=auth)
    header = r.content.decode("utf-8-sig").split("\r\n", 1)[0]
    assert header.split(",") == COLUMNS
    rows = {r["uuid"]: r for r in export_csv(client, auth, scenario_params(target_id))}
    m4 = rows[data["m4"]["uuid"]]
    assert m4["tags"] == "approved;campaign;food"
    assert m4["filename"] == "m4.jpg" and m4["media_type"] == "image"
    assert m4["created_at"] == scenario.TIE
    assert rows[data["m7"]["uuid"]]["media_type"] == "document"


def test_export_round_trips_cjk_commas_quotes_and_newlines(client, auth, data, target_id):
    rows = {r["uuid"]: r for r in export_csv(client, auth, scenario_params(target_id))}
    m5 = next(a for a in scenario.ASSETS if a[0] == "m5")
    row = rows[data["m5"]["uuid"]]
    assert row["title"] == m5[1]
    assert row["description"] == m5[2]


def test_export_with_no_matches_still_has_header(client, auth, data):
    r = client.get("/api/assets/export", params={"q": "no-such-word-anywhere"}, headers=auth)
    assert r.status_code == 200
    assert r.content.decode("utf-8-sig") == ",".join(COLUMNS) + "\r\n"


def test_export_applies_media_type(client, auth, data, target_id):
    rows = export_csv(client, auth, scenario_params(target_id, media_type="document"))
    assert [r["uuid"] for r in rows] == [data["m7"]["uuid"]]


def test_export_requires_login(client, data):
    assert client.get("/api/assets/export").status_code == 401


def test_export_route_is_not_captured_by_asset_detail(client, auth, data):
    # /api/assets/{uuid} would answer 404 "Asset not found" if registered first.
    r = client.get("/api/assets/export", headers=auth)
    assert r.status_code == 200
    assert r.headers["content-disposition"].startswith('attachment; filename="keepstack-export-')


def test_export_rejects_invalid_sort(client, auth, data):
    assert client.get("/api/assets/export", params={"sort": "bogus"}, headers=auth).status_code == 422


# --------------------------------------------------------------------------
# Edits made through the existing endpoints show up in the next query/export
# --------------------------------------------------------------------------
def _scenario_uuids(client, auth, target_id):
    listed = {i["uuid"] for i in client.get("/api/assets", params=scenario_params(target_id),
                                            headers=auth).json()["items"]}
    exported = {r["uuid"] for r in export_csv(client, auth, scenario_params(target_id))}
    assert listed == exported
    return listed


def test_edits_adding_and_removing_a_tag(client, auth, data, target_id):
    uuid = data["x_unapproved"]["uuid"]  # in the collection but lacks "approved"
    assert uuid not in _scenario_uuids(client, auth, target_id)
    try:
        r = client.post(f"/api/assets/{uuid}/tags", json={"name": " Approved "}, headers=auth)
        assert r.status_code == 200
        assert uuid in _scenario_uuids(client, auth, target_id)
    finally:
        client.delete(f"/api/assets/{uuid}/tags/approved", headers=auth)
    assert uuid not in _scenario_uuids(client, auth, target_id)


def test_edits_adding_an_excluded_tag(client, auth, data, target_id):
    uuid = data["m3"]["uuid"]
    try:
        client.post(f"/api/assets/{uuid}/tags", json={"name": "internal"}, headers=auth)
        assert uuid not in _scenario_uuids(client, auth, target_id)
    finally:
        client.delete(f"/api/assets/{uuid}/tags/internal", headers=auth)
    assert uuid in _scenario_uuids(client, auth, target_id)


def test_edits_to_title_and_description_change_keyword_hits(client, auth, data, target_id):
    uuid = data["m1"]["uuid"]  # matches "harbor" through its title only
    original = {"title": data["m1"]["title"], "description": "Morning light over the docks"}
    try:
        r = client.patch(f"/api/assets/{uuid}", json={"title": "Sunrise over the docks"}, headers=auth)
        assert r.status_code == 200
        assert uuid not in _scenario_uuids(client, auth, target_id)

        client.patch(f"/api/assets/{uuid}", json={"description": "Seen from the harbor master's office"},
                     headers=auth)
        assert uuid in _scenario_uuids(client, auth, target_id)
        row = next(r for r in export_csv(client, auth, scenario_params(target_id)) if r["uuid"] == uuid)
        assert row["title"] == "Sunrise over the docks"
        assert row["description"] == "Seen from the harbor master's office"
    finally:
        client.patch(f"/api/assets/{uuid}", json=original, headers=auth)
    assert uuid in _scenario_uuids(client, auth, target_id)


def test_edits_deleting_an_asset_removes_it(client, auth, data, target_id):
    uuid = data["m6"]["uuid"]
    try:
        assert client.delete(f"/api/assets/{uuid}", headers=auth).status_code == 200
        assert uuid not in _scenario_uuids(client, auth, target_id)
    finally:
        client.patch(f"/api/assets/{uuid}", json={"status": "active"}, headers=auth)
    assert uuid in _scenario_uuids(client, auth, target_id)
