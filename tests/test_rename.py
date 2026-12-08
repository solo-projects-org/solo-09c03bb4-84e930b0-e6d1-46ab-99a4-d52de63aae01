"""Tests for unified column renaming, historical header matching and the
old-form compatibility guarantees."""

import io
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from roadkey.app import create_app
from roadkey import db as dbmod


@pytest.fixture()
def app(tmp_path):
    database = str(tmp_path / "rename.sqlite3")
    application = create_app({
        "TESTING": True,
        "DATABASE": database,
        "SECRET_KEY": "test",
        "SEED_DEMO": False,
    })
    yield application


@pytest.fixture()
def client(app):
    return app.test_client()


@pytest.fixture()
def ctx(app):
    with app.app_context():
        yield


def make_station(ctx, headers=None, name="改名测试站"):
    headers = headers or ["线路", "桩号", "日期", "单位"]
    return dbmod.create_station(name, headers)


def activate_simple_key(ctx, station_id, columns=None):
    columns = columns or ["线路", "桩号", "日期"]
    dbmod.propose_key(station_id, columns, "测试键")
    result = dbmod.activate_proposal(station_id)
    assert result["ok"] is True, result
    return dbmod.active_keyset(station_id)


def csv_upload(client, station_id, content, filename="t.csv", batch_id=None):
    data = {"file": (io.BytesIO(content.encode("utf-8-sig")), filename)}
    if batch_id:
        data["batch_id"] = batch_id
    return client.post(
        "/station/%d/import" % station_id, data=data,
        content_type="multipart/form-data", follow_redirects=True,
    )


# ------------------------------------------------------------- registry/rules

def test_create_station_records_initial_header_version(ctx):
    sid = make_station(ctx)
    station = dbmod.get_station(sid)
    assert station["headers"] == ["线路", "桩号", "日期", "单位"]
    versions = dbmod.list_header_versions(sid)
    assert [(v["version_no"], v["kind"], v["headers"]) for v in versions] == [
        (1, "initial", ["线路", "桩号", "日期", "单位"])]
    layout = dbmod.column_layout(sid)
    assert [c["current"] for c in layout["columns"]] == station["headers"]
    assert layout["name_to_id"]["日期"] == layout["columns"][2]["id"]


def test_rename_one_column_publishes_version_and_keeps_position(ctx):
    sid = make_station(ctx)
    result = dbmod.rename_column(sid, "日期", "验收日期")
    assert result["version_no"] == 2
    assert result["old_name"] == "日期"
    assert result["new_name"] == "验收日期"
    station = dbmod.get_station(sid)
    assert station["headers"] == ["线路", "桩号", "验收日期", "单位"]
    versions = dbmod.list_header_versions(sid)
    assert [v["version_no"] for v in versions] == [2, 1]
    assert versions[0]["headers"] == station["headers"]
    # Position / stable identity unchanged.
    layout = dbmod.column_layout(sid)
    assert [c["position"] for c in layout["columns"]] == [0, 1, 2, 3]
    assert layout["columns"][2]["current"] == "验收日期"
    assert layout["columns"][2]["aliases"] == ["日期", "验收日期"]
    assert layout["name_to_id"]["日期"] == layout["name_to_id"]["验收日期"]


def test_column_can_revert_to_its_own_former_name(ctx):
    sid = make_station(ctx)
    dbmod.rename_column(sid, "日期", "验收日期")
    back = dbmod.rename_column(sid, "验收日期", "日期")
    assert back["reverted"] is True
    assert dbmod.get_station(sid)["headers"] == \
        ["线路", "桩号", "日期", "单位"]
    versions = dbmod.list_header_versions(sid)
    assert [v["version_no"] for v in versions] == [3, 2, 1]
    # The v3 list equals v1 and still matches as an effective header.
    assert dbmod.match_header_version(sid, ["线路", "桩号", "日期", "单位"])[
        "version_no"] in (1, 3)


def test_rename_to_another_columns_current_name_rejected(ctx):
    sid = make_station(ctx)
    before = dbmod.get_station(sid)["headers"]
    with pytest.raises(ValueError, match="占用"):
        dbmod.rename_column(sid, "线路", "桩号")
    assert dbmod.get_station(sid)["headers"] == before
    assert [v["version_no"] for v in dbmod.list_header_versions(sid)] == [1]


def test_rename_to_another_columns_former_name_rejected(ctx):
    sid = make_station(ctx)
    dbmod.rename_column(sid, "桩号", "起点桩号")  # position 1 owns that history
    # Position 0 wants to take the other column's old name.
    with pytest.raises(ValueError, match="曾用名"):
        dbmod.rename_column(sid, "线路", "桩号")
    headers = dbmod.get_station(sid)["headers"]
    assert headers == ["线路", "起点桩号", "日期", "单位"]
    # Only the original column may revert to 桩号.
    result = dbmod.rename_column(sid, "起点桩号", "桩号")
    assert result["reverted"] is True
    assert dbmod.get_station(sid)["headers"][1] == "桩号"


@pytest.mark.parametrize("column,new_name,match", [
    ("不存在的列", "x", "不在当前表头"),
    ("日期", "   ", "不能为空"),
    ("日期", "日期", "相同"),
])
def test_rename_validation_failures_leave_header_untouched(
        ctx, column, new_name, match):
    sid = make_station(ctx)
    with pytest.raises(ValueError, match=match):
        dbmod.rename_column(sid, column, new_name)
    assert dbmod.get_station(sid)["headers"] == \
        ["线路", "桩号", "日期", "单位"]
    assert len(dbmod.list_header_versions(sid)) == 1


def test_rename_route_flashes_and_redirects(client, ctx):
    sid = make_station(ctx)
    response = client.post(
        "/station/%d/columns/rename" % sid,
        data={"column": "日期", "new_name": "验收日期"},
        follow_redirects=True,
    )
    assert response.status_code == 200
    text = response.get_data(as_text=True)
    assert "已由「日期」改名为「验收日期」" in text
    assert "验收日期" in text
    assert 'id="rename"' in text
    assert "v2" in text
    # The alternate URL alias and field aliases also work.
    response2 = client.post(
        "/station/%d/rename-column" % sid,
        data={"old_name": "单位", "new": "施工单位"},
        follow_redirects=True,
    )
    assert response2.status_code == 200
    assert "施工单位" in response2.get_data(as_text=True)


def test_rename_json_client(client, ctx):
    sid = make_station(ctx)
    ok = client.post("/station/%d/columns/rename" % sid,
                      json={"column": "日期", "new_name": "验收日期"})
    assert ok.status_code == 200
    body = ok.get_json()
    assert body["ok"] is True and body["version_no"] == 2
    bad = client.post("/station/%d/columns/rename" % sid,
                      json={"column": "线路", "new_name": "验收日期"})
    assert bad.status_code == 400
    assert bad.get_json()["ok"] is False
    assert dbmod.get_station(sid)["headers"][2] == "验收日期"


def test_failed_rename_route_keeps_original_header(client, ctx):
    sid = make_station(ctx)
    response = client.post(
        "/station/%d/columns/rename" % sid,
        data={"column": "线路", "new_name": "桩号"},
        follow_redirects=True,
    )
    text = response.get_data(as_text=True)
    assert "正被其他列占用" in text
    assert dbmod.get_station(sid)["headers"] == \
        ["线路", "桩号", "日期", "单位"]
    # Committed intake after the failed rename still works; with no active
    # key the batch is accepted and held pending (not rejected).
    result = dbmod.import_batch(
        sid, "ok.csv", "AFTER-FAIL",
        [["G1", "K0", "2026-01-01", "一标"]])
    assert result["status"] == "pending"
    assert "尚无生效键" in result["reasons"][0]


# ------------------------------------------------------------- upload matching

def test_upload_accepts_every_historical_version_exact_order(client, ctx):
    sid = make_station(ctx)
    dbmod.rename_column(sid, "日期", "验收日期")
    old_header = "线路,桩号,日期,单位\nG1,K0,2026-01-01,一标\n"
    new_header = "线路,桩号,验收日期,单位\nG2,K1,2026-02-02,二标\n"

    old_resp = csv_upload(client, sid, old_header, "old.csv", "OLD-TPL")
    assert old_resp.status_code == 200
    assert "OLD-TPL" in old_resp.get_data(as_text=True)
    new_resp = csv_upload(client, sid, new_header, "new.csv", "NEW-TPL")
    assert new_resp.status_code == 200
    assert "NEW-TPL" in new_resp.get_data(as_text=True)

    batches = {b["id"]: b for b in dbmod.list_batches(sid)}
    assert set(batches) == {"OLD-TPL", "NEW-TPL"}
    # No active key yet -> both batches are pending with the no-key reason,
    # but both were accepted (not rejected for header mismatch).
    assert batches["OLD-TPL"]["status"] == "pending"
    assert "尚无生效键" in batches["OLD-TPL"]["note"]


def test_upload_rejects_unknown_name_and_swapped_order(client, ctx):
    sid = make_station(ctx)
    dbmod.rename_column(sid, "日期", "验收日期")
    swapped = "线路,验收日期,桩号,单位\nG1,K0,2026-01-01,一标\n"
    unknown = "线路,桩号,日期时间,单位\nG1,K0,2026-01-01,一标\n"

    resp1 = csv_upload(client, sid, swapped, "swap.csv", "SWAP")
    text1 = resp1.get_data(as_text=True)
    assert "须完整匹配本站曾生效的某一版表头" in text1
    assert "SWAP" not in {b["id"] for b in dbmod.list_batches(sid)}

    resp2 = csv_upload(client, sid, unknown, "unk.csv", "UNK")
    assert "须完整匹配" in resp2.get_data(as_text=True)
    assert "UNK" not in {b["id"] for b in dbmod.list_batches(sid)}


# ------------------------------------------------- shared fields / collisions

def test_old_and_new_templates_share_fields_cross_template_collision(ctx):
    sid = make_station(ctx)
    active = activate_simple_key(ctx, sid)
    # In-stock batch under the v1 (old) template.
    base = dbmod.import_batch(
        sid, "base.csv", "BASE-1",
        [["G1", "K0+000", "2026-01-01", "一标"]])
    assert base["status"] == "released"

    dbmod.rename_column(sid, "日期", "验收日期")

    # Old-template upload that collides with BASE-1 under the same key fields.
    old_collision = dbmod.import_batch(
        sid, "old-collide.csv", "OLD-COLLIDE",
        [["G1", "K0+000", "2026-01-01", "二标"]],
        matched_headers=["线路", "桩号", "日期", "单位"])
    assert old_collision["status"] == "pending"
    assert any("跨批撞键" in r and "BASE-1" in r for r in old_collision["reasons"]), \
        old_collision["reasons"]

    # New-template upload with the renamed column, same logical key -> the
    # collision is detected across templates and the whole batch is held.
    new_collision = dbmod.import_batch(
        sid, "new-collide.csv", "NEW-COLLIDE",
        [["G1", "K0+000", "2026-01-01", "三标"]],
        matched_headers=["线路", "桩号", "验收日期", "单位"])
    assert new_collision["status"] == "pending"
    assert any("跨批撞键" in r and "BASE-1" in r for r in new_collision["reasons"]), \
        new_collision["reasons"]

    # A genuinely new key value under the new template is released.
    fresh = dbmod.import_batch(
        sid, "new-fresh.csv", "NEW-FRESH",
        [["G9", "K9+000", "2026-09-09", "四标"]],
        matched_headers=["线路", "桩号", "验收日期", "单位"])
    assert fresh["status"] == "released", fresh["reasons"]

    # All details remain stored and the active keyset is still the same row
    # with its original snapshot names; it resolves across the rename.
    assert dbmod.active_keyset(sid)["id"] == active["id"]
    records = dbmod.collect_rows(sid)
    assert len(records) == 4
    found, ks = dbmod.find_rows_by_key(
        sid, active["id"],
        {"线路": "G1", "桩号": "K0+000", "日期": "2026-01-01"},
        include_pending=True)
    assert {r["batch_id"] for r in found} == \
        {"BASE-1", "OLD-COLLIDE", "NEW-COLLIDE"}


def test_http_old_and_new_template_collision_end_to_end(client, ctx):
    """Drive the real multipart upload endpoint after a UI rename."""
    sid = make_station(ctx)
    activate_simple_key(ctx, sid)
    dbmod.import_batch(sid, "base.csv", "BASE-1",
                       [["G1", "K0+000", "2026-01-01", "一标"]])
    rename = client.post("/station/%d/columns/rename" % sid,
                         data={"column": "日期", "new_name": "验收日期"})
    assert rename.status_code == 302

    old_csv = "线路,桩号,日期,单位\nG1,K0+000,2026-01-01,旧模板单位\n"
    resp_old = csv_upload(client, sid, old_csv, "old.csv", "HTTP-OLD")
    assert "HTTP-OLD" in resp_old.get_data(as_text=True)
    batches = {b["id"]: b for b in dbmod.list_batches(sid)}
    assert batches["HTTP-OLD"]["status"] == "pending"
    assert "跨批撞键" in batches["HTTP-OLD"]["note"] and "BASE-1" in batches["HTTP-OLD"]["note"]

    new_csv = "线路,桩号,验收日期,单位\nG1,K0+000,2026-01-01,新模板单位\n"
    resp_new = csv_upload(client, sid, new_csv, "new.csv", "HTTP-NEW")
    batches = {b["id"]: b for b in dbmod.list_batches(sid)}
    assert batches["HTTP-NEW"]["status"] == "pending"
    assert "跨批撞键" in batches["HTTP-NEW"]["note"] and "BASE-1" in batches["HTTP-NEW"]["note"]
    assert "HTTP-NEW" in resp_new.get_data(as_text=True)


# ------------------------------------------------- stale forms keep working

def test_stale_query_form_with_old_field_names_still_queries(client, ctx):
    sid = make_station(ctx)
    active = activate_simple_key(ctx, sid)
    dbmod.import_batch(sid, "base.csv", "BASE-1",
                       [["G1", "K0+000", "2026-01-01", "一标"]])
    # The form was opened before the rename: its inputs use the old labels.
    opened = client.get("/station/%d/query" % sid)
    assert opened.status_code == 200
    client.post("/station/%d/columns/rename" % sid,
                data={"column": "日期", "new_name": "验收日期"})

    stale = client.post("/station/%d/query" % sid, data={
        "keyset_id": str(active["id"]),
        "k_线路": "G1", "k_桩号": "K0+000", "k_日期": "2026-01-01",
        "include_pending": "1",
    })
    assert stale.status_code == 200
    stale_text = stale.get_data(as_text=True)
    assert "BASE-1" in stale_text
    # The re-rendered new form uses the current column name.
    assert 'name="k_验收日期"' in stale_text
    assert "验收日期" in stale_text

    # A fresh page / new-form submission with current names works too.
    fresh_page = client.get("/station/%d/query?keyset_id=%d" % (sid, active["id"]))
    assert 'name="k_验收日期"' in fresh_page.get_data(as_text=True)
    fresh_post = client.post("/station/%d/query" % sid, data={
        "keyset_id": str(active["id"]),
        "k_线路": "G1", "k_桩号": "K0+000", "k_验收日期": "2026-01-01",
    })
    assert fresh_post.status_code == 200
    assert "BASE-1" in fresh_post.get_data(as_text=True)


def test_stale_rows_edit_form_with_old_column_name_updates_field(client, ctx):
    sid = make_station(ctx)
    activate_simple_key(ctx, sid)
    result = dbmod.import_batch(sid, "base.csv", "BASE-1",
                                [["G1", "K0+000", "2026-01-01", "一标"]])
    row_id = dbmod.collect_rows(sid)[0]["id"]
    # Rows page opened before rename carries the old option value.
    opened = client.get("/station/%d/rows" % sid)
    assert "日期" in opened.get_data(as_text=True)
    client.post("/station/%d/columns/rename" % sid,
                data={"column": "日期", "new_name": "验收日期"})

    # Stale form submits the old column name.
    resp = client.post("/station/%d/row/%d/edit" % (sid, row_id),
                       data={"column": "日期", "value": "2026-05-05"})
    assert resp.status_code == 302
    records = dbmod.collect_rows(sid)
    data = records[0]["data"]
    layout = dbmod.column_layout(sid)
    date_id = layout["name_to_id"]["验收日期"]
    assert data[str(date_id)] == "2026-05-05"

    # The new rows page shows the changed value under the current header.
    page = client.get("/station/%d/rows" % sid).get_data(as_text=True)
    assert "验收日期" in page
    assert "2026-05-05" in page

    # Editing with the current name also works.
    resp2 = client.post("/station/%d/row/%d/edit" % (sid, row_id),
                        data={"column": "验收日期", "value": "2026-06-06"})
    assert resp2.status_code == 302
    assert dbmod.collect_rows(sid)[0]["data"][str(date_id)] == "2026-06-06"


def test_pages_after_rename_show_current_names(client, ctx):
    sid = make_station(ctx)
    activate_simple_key(ctx, sid)
    dbmod.import_batch(sid, "base.csv", "BASE-1",
                       [["G1", "K0+000", "2026-01-01", "一标"]])
    client.post("/station/%d/columns/rename" % sid,
                data={"column": "日期", "new_name": "验收日期"})
    for path in ["/station/%d" % sid, "/station/%d/keys" % sid,
                 "/station/%d/query" % sid, "/station/%d/rows" % sid, "/"]:
        text = client.get(path).get_data(as_text=True)
        assert "验收日期" in text, path
    rows_text = client.get("/station/%d/rows" % sid).get_data(as_text=True)
    # The rows edit dropdown offers current names.
    assert "<option>验收日期</option>" in rows_text
    query_text = client.get("/station/%d/query" % sid).get_data(as_text=True)
    assert 'name="k_验收日期"' in query_text


# ------------------------------------------------------------- demo data E2E

def test_demo_station_old_and_renamed_template_collision(client, ctx):
    # This app fixture disables auto-seeding, so build the demo shape.
    sid = dbmod.create_station(
        "示例站·道路验收",
        ["路线名称", "起点桩号", "终点桩号", "验收日期",
         "施工单位", "检查人", "备注"])
    dbmod.propose_key(sid, ["路线名称", "起点桩号", "验收日期"])
    assert dbmod.activate_proposal(sid)["ok"] is True
    demo_rows = [
        ["京港澳", "K0+000", "K1+500", "2026-03-01", "一标", "张", ""],
        ["京港澳", "K1+000", "K1+500", "2026-03-02", "一标", "张", ""],
    ]
    dbmod.import_batch(sid, "demo_已入库.csv", "DEMO-A", demo_rows)

    # Rename the active-key date column to the unified name.
    client.post("/station/%d/columns/rename" % sid,
                data={"column": "验收日期", "new_name": "验收时间"})

    sample_dir = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "samples")
    with open(os.path.join(sample_dir, "demo_跨批撞键.csv"), encoding="utf-8") as h:
        old_sample = h.read()
    resp_old = csv_upload(client, sid, old_sample, "demo_跨批撞键.csv", "E2E-OLD")
    batches = {b["id"]: b for b in dbmod.list_batches(sid)}
    assert batches["E2E-OLD"]["status"] == "pending"
    assert "跨批撞键" in batches["E2E-OLD"]["note"]
    assert "DEMO-A" in batches["E2E-OLD"]["note"]

    new_sample = old_sample.replace("验收日期", "验收时间", 1)
    resp_new = csv_upload(client, sid, new_sample, "demo_新模板撞键.csv", "E2E-NEW")
    batches = {b["id"]: b for b in dbmod.list_batches(sid)}
    assert batches["E2E-NEW"]["status"] == "pending"
    assert "跨批撞键" in batches["E2E-NEW"]["note"]
    assert "DEMO-A" in batches["E2E-NEW"]["note"]
    assert "E2E-NEW" in resp_new.get_data(as_text=True)

    # Stale query using the pre-rename field names finds the shared key rows.
    active = dbmod.active_keyset(sid)
    stale = client.post("/station/%d/query" % sid, data={
        "keyset_id": str(active["id"]),
        "k_路线名称": "京港澳", "k_起点桩号": "K0+000",
        "k_验收日期": "2026-03-01", "include_pending": "1"})
    text = stale.get_data(as_text=True)
    assert "DEMO-A" in text and "E2E-OLD" in text and "E2E-NEW" in text


# ------------------------------------------------------------- scale / liveness

def test_rename_is_metadata_fast_with_tens_of_thousands_rows(ctx):
    sid = make_station(ctx, headers=["c1", "c2", "c3", "c4"], name="万行站")
    big_rows = [[str(i), "v%d" % (i % 97), "x", "y"] for i in range(30000)]
    started = time.monotonic()
    result = dbmod.import_batch(sid, "big.csv", "BIG-30K", big_rows)
    intake_seconds = time.monotonic() - started
    assert result["rows"] == 30000
    assert dbmod.collect_rows(sid) is not None

    started = time.monotonic()
    renamed = dbmod.rename_column(sid, "c3", "col3-unified")
    rename_seconds = time.monotonic() - started
    assert renamed["version_no"] == 2
    # Metadata-only rename must be far cheaper than rewriting 30k JSON rows.
    assert rename_seconds < 2.0, rename_seconds
    assert intake_seconds < 10.0, intake_seconds

    # Intake and editing still work immediately after the rename.
    late = dbmod.import_batch(sid, "late.csv", "LATE-AFTER-RENAME",
                              [["1", "v1", "new3", "y"]])
    assert late["status"] == "pending"  # no active key
    row_id = dbmod.collect_rows(sid, released_only=False)[0]["id"]
    dbmod.edit_row(sid, row_id, "c3", "edited-via-old-name")
    layout = dbmod.column_layout(sid)
    c3_id = layout["name_to_id"]["col3-unified"]
    assert dbmod.collect_rows(sid)[0]["data"][str(c3_id)] == "edited-via-old-name"
    assert dbmod.get_station(sid)["headers"][2] == "col3-unified"


def test_rename_failure_preserves_changes_committed_in_window(ctx):
    sid = make_station(ctx)
    dbmod.import_batch(sid, "a.csv", "WIN-A", [["G1", "K0", "d1", "u"]])
    with pytest.raises(ValueError, match="占用"):
        dbmod.rename_column(sid, "线路", "桩号")
    # A batch and an edit committed around the failed attempt are retained.
    dbmod.import_batch(sid, "b.csv", "WIN-B", [["G2", "K1", "d2", "u"]])
    row_id = dbmod.collect_rows(sid)[0]["id"]
    dbmod.edit_row(sid, row_id, "单位", "新单位值")
    batches = {b["id"]: b for b in dbmod.list_batches(sid)}
    assert set(batches) == {"WIN-A", "WIN-B"}
    layout = dbmod.column_layout(sid)
    unit_id = layout["name_to_id"]["单位"]
    assert dbmod.collect_rows(sid)[0]["data"][str(unit_id)] == "新单位值"
    assert dbmod.get_station(sid)["headers"] == ["线路", "桩号", "日期", "单位"]


def test_upgrade_legacy_name_keyed_database_keeps_data_and_keys(tmp_path):
    """A database created by the old version (name-keyed JSON, no registry)
    is backfilled on startup; details, keys and rename all keep working."""
    import json
    import sqlite3

    db_path = str(tmp_path / "legacy.sqlite3")
    legacy = sqlite3.connect(db_path)
    legacy.executescript(
        """
        CREATE TABLE stations (
            id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE,
            headers TEXT NOT NULL, created_at TEXT NOT NULL);
        CREATE TABLE batches (
            id TEXT PRIMARY KEY, station_id INTEGER NOT NULL, filename TEXT,
            note TEXT DEFAULT '', status TEXT, received_at TEXT);
        CREATE TABLE rows (
            id INTEGER PRIMARY KEY AUTOINCREMENT, batch_id TEXT NOT NULL,
            line_no INTEGER NOT NULL, data TEXT NOT NULL,
            UNIQUE (batch_id, line_no));
        CREATE TABLE keysets (
            id INTEGER PRIMARY KEY AUTOINCREMENT, station_id INTEGER NOT NULL,
            columns TEXT NOT NULL, status TEXT, note TEXT DEFAULT '',
            created_at TEXT, activated_at TEXT, retired_at TEXT);
        CREATE TABLE events (
            id INTEGER PRIMARY KEY AUTOINCREMENT, station_id INTEGER,
            kind TEXT, message TEXT, detail TEXT DEFAULT '{}', created_at TEXT);
        """
    )
    headers = ["路线名称", "起点桩号", "验收日期"]
    legacy.execute(
        "INSERT INTO stations (id, name, headers, created_at) VALUES (1, '老站', ?, 't')",
        (json.dumps(headers, ensure_ascii=False),))
    legacy.execute(
        "INSERT INTO keysets (id, station_id, columns, status, note, created_at, activated_at) "
        "VALUES (1, 1, ?, 'active', '旧键', 't', 't')",
        (json.dumps(["路线名称", "起点桩号", "验收日期"], ensure_ascii=False),))
    legacy.execute(
        "INSERT INTO batches (id, station_id, filename, note, status, received_at) "
        "VALUES ('OLD-B1', 1, 'old.csv', '', 'released', 't')")
    legacy.execute(
        "INSERT INTO rows (batch_id, line_no, data) VALUES ('OLD-B1', 2, ?)",
        (json.dumps({"路线名称": "京港澳", "起点桩号": "K0+000",
                     "验收日期": "2026-03-01"}, ensure_ascii=False),))
    legacy.commit()
    legacy.close()

    application = create_app({
        "TESTING": True, "DATABASE": db_path, "SECRET_KEY": "t",
        "SEED_DEMO": False,
    })
    with application.app_context():
        station = dbmod.get_station(1)
        assert station["headers"] == headers
        # Registry was backfilled with v1 and stable columns.
        versions = dbmod.list_header_versions(1)
        assert versions[0]["version_no"] == 1 and versions[0]["headers"] == headers
        active = dbmod.active_keyset(1)
        assert active["columns"] == ["路线名称", "起点桩号", "验收日期"]
        # Legacy name-keyed detail is still found by the old key.
        matches, _ = dbmod.find_rows_by_key(
            1, 1, {"路线名称": "京港澳", "起点桩号": "K0+000",
                   "验收日期": "2026-03-01"})
        assert [r["batch_id"] for r in matches] == ["OLD-B1"]
        # Rename after upgrade works and old data displays under new name.
        dbmod.rename_column(1, "验收日期", "验收时间")
        page_client = application.test_client()
        page = page_client.get("/station/1/rows")
        assert page.status_code == 200
        assert "验收时间" in page.get_data(as_text=True)
        query = page_client.post("/station/1/query", data={
            "keyset_id": "1", "k_路线名称": "京港澳",
            "k_起点桩号": "K0+000", "k_验收日期": "2026-03-01"})
        assert "OLD-B1" in query.get_data(as_text=True)
        # Old-template upload still matches the backfilled v1 header.
        upload = page_client.post(
            "/station/1/import",
            data={"file": (io.BytesIO(
                "路线名称,起点桩号,验收日期\n京港澳,K0+000,2026-03-01\n".encode()),
                "legacy.csv"), "batch_id": "OLD-B2"},
            content_type="multipart/form-data", follow_redirects=True)
        assert upload.status_code == 200
        batches = {b["id"]: b for b in dbmod.list_batches(1)}
        assert batches["OLD-B2"]["status"] == "pending"  # collides with OLD-B1
        assert "跨批撞键" in batches["OLD-B2"]["note"]
