#!/usr/bin/env python3
"""端到端核对脚本：列名改名 / 新旧模板撞键 / 旧表单查键与改单。

用 Flask 测试客户端在一次性临时数据库上跑完整业务链路，不依赖 Docker、
不改动仓库 data/。运行：

    .venv/bin/python scripts/verify_rename.py

每一步打印实测结果；任一断言失败则以非零码退出。
"""

import io
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from roadkey.app import create_app  # noqa: E402
from roadkey import db as dbmod  # noqa: E402

CHECKS = []


def check(name, condition, detail=""):
    CHECKS.append((name, bool(condition), detail))
    mark = "PASS" if condition else "FAIL"
    print("[%s] %s%s" % (mark, name, (" — " + detail) if detail else ""))
    if not condition:
        raise AssertionError(name + " :: " + detail)


def upload_csv(client, sid, raw_bytes, filename, batch_id):
    return client.post(
        "/station/%d/import" % sid,
        data={"file": (io.BytesIO(raw_bytes), filename), "batch_id": batch_id},
        content_type="multipart/form-data", follow_redirects=True,
    )


def main():
    workdir = tempfile.mkdtemp(prefix="roadkey-verify-")
    database = os.path.join(workdir, "verify.sqlite3")
    print("临时数据库：", database)
    app = create_app({"TESTING": True, "DATABASE": database,
                      "SECRET_KEY": "verify", "SEED_DEMO": True})
    client = app.test_client()
    sample_dir = os.path.join(ROOT, "samples")

    # 0. 站点与页面可打开。
    home = client.get("/")
    check("首页 200 且列出示例站", home.status_code == 200
          and "示例站" in home.get_data(as_text=True))
    station_page = client.get("/station/1")
    check("站点页 200", station_page.status_code == 200)

    # 1. 改名前打开的两个表单（查询、行改单）——后续用原字段名提交。
    old_query_form = client.get("/station/1/query")
    old_rows_form = client.get("/station/1/rows")
    check("改名前打开查询表单", old_query_form.status_code == 200
          and 'name="k_验收日期"' in old_query_form.get_data(as_text=True))
    check("改名前打开行表改单表单", old_rows_form.status_code == 200
          and "<option>验收日期</option>" in old_rows_form.get_data(as_text=True))

    # 2. 站点页改名入口：验收日期 -> 验收时间（一次一列，发布 v2）。
    rename_resp = client.post("/station/1/columns/rename",
                              data={"column": "验收日期", "new_name": "验收时间"},
                              follow_redirects=True)
    rename_text = rename_resp.get_data(as_text=True)
    check("改名请求成功并提示 v2", rename_resp.status_code == 200
          and "已由「验收日期」改名为「验收时间」" in rename_text
          and "v2" in rename_text)
    with app.app_context():
        station = dbmod.get_station(1)
        versions = dbmod.list_header_versions(1)
    check("现用表头已更新且顺序不变",
          station["headers"] == ["路线名称", "起点桩号", "终点桩号",
                                 "验收时间", "施工单位", "检查人", "备注"],
          "、".join(station["headers"]))
    check("表头版本登记 v1/v2，v1 保留旧列名",
          [v["version_no"] for v in versions] == [2, 1]
          and versions[1]["headers"][3] == "验收日期"
          and versions[0]["headers"][3] == "验收时间")
    page_after = client.get("/station/1").get_data(as_text=True)
    check("新打开的站点页显示现用列名与版本表",
          "验收时间" in page_after and "曾生效的表头版本" in page_after
          and 'id="rename"' in page_after)

    # 3. 冲突改名被拒，原表头不动。
    conflict = client.post("/station/1/columns/rename",
                           data={"column": "路线名称", "new_name": "起点桩号"},
                           follow_redirects=True).get_data(as_text=True)
    check("不能占用其他列现用名", "正被其他列占用" in conflict)
    history_take = client.post("/station/1/columns/rename",
                               data={"column": "施工单位", "new_name": "验收日期"},
                               follow_redirects=True).get_data(as_text=True)
    check("不能占用其他列的曾用名（只能原列改回）", "曾用名" in history_take)
    with app.app_context():
        headers_now = dbmod.get_station(1)["headers"]
        version_count = len(dbmod.list_header_versions(1))
    check("改名失败后沿用原表头且未新增版本",
          headers_now[3] == "验收时间" and version_count == 2)

    # 4. 新旧模板撞键：旧模板文件原样上传。
    with open(os.path.join(sample_dir, "demo_跨批撞键.csv"), "rb") as h:
        old_sample = h.read()
    resp_old = upload_csv(client, 1, old_sample, "demo_跨批撞键.csv", "VERIFY-OLD")
    old_text = resp_old.get_data(as_text=True)
    with app.app_context():
        batches = {b["id"]: b for b in dbmod.list_batches(1)}
    check("旧模板 CSV 被接收（按 v1 匹配）", "VERIFY-OLD" in old_text)
    check("旧模板撞键批次整批待核，且指出与 DEMO-A 跨批撞键",
          batches["VERIFY-OLD"]["status"] == "pending"
          and "跨批撞键" in batches["VERIFY-OLD"]["note"]
          and "DEMO-A" in batches["VERIFY-OLD"]["note"],
          batches["VERIFY-OLD"]["note"][:160])

    # 5. 新模板：仅把表头列名换成统一名“验收时间”，数据不动。
    new_dir = tempfile.mkdtemp(prefix="roadkey-newtemplate-")
    new_sample_bytes = old_sample.decode("utf-8").replace("验收日期", "验收时间", 1).encode("utf-8")
    new_path = os.path.join(new_dir, "demo_新模板撞键.csv")
    with open(new_path, "wb") as h:
        h.write(new_sample_bytes)
    with open(new_path, "rb") as h:
        new_bytes = h.read()
    resp_new = upload_csv(client, 1, new_bytes, "demo_新模板撞键.csv", "VERIFY-NEW")
    new_text = resp_new.get_data(as_text=True)
    with app.app_context():
        batches = {b["id"]: b for b in dbmod.list_batches(1)}
    check("新模板 CSV 被接收（按 v2 匹配）", "VERIFY-NEW" in new_text)
    check("新模板与旧模板按同一套字段收批，跨模板撞键仍整批待核",
          batches["VERIFY-NEW"]["status"] == "pending"
          and "跨批撞键" in batches["VERIFY-NEW"]["note"]
          and "DEMO-A" in batches["VERIFY-NEW"]["note"],
          batches["VERIFY-NEW"]["note"][:160])

    # 6. 列名/顺序不完整匹配 -> 整文件拒收，不产生批次。
    swapped = ("路线名称,验收时间,起点桩号,终点桩号,施工单位,检查人,备注\n"
               "京港澳,K0+000,2026-03-01,K1+500,一标,张,\n").encode("utf-8")
    resp_swap = upload_csv(client, 1, swapped, "swap.csv", "VERIFY-SWAP")
    check("列顺序不符被拒收并提示可接受版本",
          "须完整匹配本站曾生效的某一版表头" in resp_swap.get_data(as_text=True))
    unknown = ("路线名称,起点桩号,终点桩号,验收日期时间,施工单位,检查人,备注\n"
               "京港澳,K0+000,K1+500,2026-03-01,一标,张,\n").encode("utf-8")
    resp_unk = upload_csv(client, 1, unknown, "unknown.csv", "VERIFY-UNK")
    check("未知列名被拒收", "须完整匹配" in resp_unk.get_data(as_text=True))
    with app.app_context():
        batch_ids = {b["id"] for b in dbmod.list_batches(1)}
    check("被拒收的文件没有落库批次",
          "VERIFY-SWAP" not in batch_ids and "VERIFY-UNK" not in batch_ids)

    # 7. 改名前打开的查询表单，用原字段名 k_验收日期 提交。
    stale_query = client.post("/station/1/query", data={
        "keyset_id": "1",
        "k_路线名称": "京港澳", "k_起点桩号": "K0+000",
        "k_验收日期": "2026-03-01", "include_pending": "1"})
    stale_text = stale_query.get_data(as_text=True)
    check("旧表单按原字段查键成功（200）", stale_query.status_code == 200
          and "没有匹配的原行" not in stale_text)
    check("旧表单查到在库 DEMO-A 与新旧模板待核批次",
          all(token in stale_text for token in
              ["DEMO-A", "DEMO-X", "VERIFY-OLD", "VERIFY-NEW"]),
          "结果页包含批：DEMO-A/DEMO-X/VERIFY-OLD/VERIFY-NEW")
    check("改名后新查询页输入框使用现用名 k_验收时间",
          'name="k_验收时间"' in client.get("/station/1/query").get_data(as_text=True))
    new_query = client.post("/station/1/query", data={
        "keyset_id": "1",
        "k_路线名称": "京港澳", "k_起点桩号": "K0+000",
        "k_验收时间": "2026-03-01", "include_pending": "1"})
    check("新表单用现用列名同样查得",
          new_query.status_code == 200 and "DEMO-A" in new_query.get_data(as_text=True))

    # 8. 改名前打开的行表改单表单，用旧列名“验收日期”改 DEMO-A 第一行。
    with app.app_context():
        target = next(r for r in dbmod.collect_rows(1) if r["batch_id"] == "DEMO-A")
        row_id = target["id"]
    edit_resp = client.post("/station/1/row/%d/edit" % row_id,
                            data={"column": "验收日期", "value": "2026-12-08"})
    check("旧改单表单提交返回 302", edit_resp.status_code == 302)
    rows_page = client.get("/station/1/rows").get_data(as_text=True)
    check("旧列名改单落到同一字段，新行页在现用列“验收时间”下显示新值",
          "2026-12-08" in rows_page and "验收时间" in rows_page)
    with app.app_context():
        layout = dbmod.column_layout(1)
        date_cid = layout["name_to_id"]["验收时间"]
        stored = dbmod.collect_rows(1)
        edited = next(r for r in stored if r["id"] == row_id)
    check("库内规范字段值已更新（稳定列 id 不变）",
          edited["data"][str(date_cid)] == "2026-12-08",
          "column_id=%s value=%s" % (date_cid, edited["data"][str(date_cid)]))

    # 9. 同一列改回曾用名（验收时间 -> 验收日期），允许且生成 v3。
    revert = client.post("/station/1/columns/rename",
                         data={"column": "验收时间", "new_name": "验收日期"},
                         follow_redirects=True).get_data(as_text=True)
    check("同一列改回曾用名被允许", "改回曾用名「验收日期」" in revert)
    with app.app_context():
        final_headers = dbmod.get_station(1)["headers"]
        final_versions = [v["version_no"] for v in dbmod.list_header_versions(1)]
    check("改回后表头与 v1 同名同序，版本链完整",
          final_headers[3] == "验收日期" and final_versions == [3, 2, 1])

    print("\n================ 核对结果 ================")
    passed = sum(1 for _, ok, _ in CHECKS if ok)
    print("通过 %d / %d 项" % (passed, len(CHECKS)))
    if passed != len(CHECKS):
        sys.exit(1)
    print("全部实测项通过。临时目录：%s" % workdir)


if __name__ == "__main__":
    main()
