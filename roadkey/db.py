"""SQLite persistence and key-governance rules for the road-key app."""

import json
import os
import sqlite3
import uuid
from datetime import datetime, timezone

from flask import current_app, g

from . import keys

MAX_KEY_COLUMNS = 8

SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS stations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    headers TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS batches (
    id TEXT PRIMARY KEY,
    station_id INTEGER NOT NULL REFERENCES stations(id) ON DELETE CASCADE,
    filename TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL CHECK (status IN ('released', 'pending')),
    received_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS rows (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id TEXT NOT NULL REFERENCES batches(id) ON DELETE CASCADE,
    line_no INTEGER NOT NULL,
    data TEXT NOT NULL,
    UNIQUE (batch_id, line_no)
);

CREATE TABLE IF NOT EXISTS keysets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    station_id INTEGER NOT NULL REFERENCES stations(id) ON DELETE CASCADE,
    columns TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('active', 'proposed', 'retired')),
    note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    activated_at TEXT,
    retired_at TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS keysets_one_active
    ON keysets(station_id) WHERE status = 'active';
CREATE UNIQUE INDEX IF NOT EXISTS keysets_one_proposed
    ON keysets(station_id) WHERE status = 'proposed';

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    station_id INTEGER NOT NULL REFERENCES stations(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    message TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

-- Header versions that have actually taken effect for a station.  Every
-- successful column rename appends one ordered name list; CSV uploads must
-- match one of these lists exactly (names *and* order).
CREATE TABLE IF NOT EXISTS header_versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    station_id INTEGER NOT NULL REFERENCES stations(id) ON DELETE CASCADE,
    version_no INTEGER NOT NULL,
    headers TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'rename',
    note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    UNIQUE (station_id, version_no)
);

-- Stable logical columns.  Renaming never inserts/deletes/reorders columns,
-- so a column identity survives every rename and every old template.
CREATE TABLE IF NOT EXISTS station_columns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    station_id INTEGER NOT NULL REFERENCES stations(id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (station_id, position)
);

-- Every name a logical column has ever used.  UNIQUE(station_id, name)
-- binds a name to exactly one column for all time: a column may revert to
-- its own former name, but another column can never occupy that name.
CREATE TABLE IF NOT EXISTS column_names (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    column_id INTEGER NOT NULL REFERENCES station_columns(id) ON DELETE CASCADE,
    station_id INTEGER NOT NULL REFERENCES stations(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    is_current INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    UNIQUE (station_id, name)
);

-- Each logical column has at most one current name.  Current names are
-- already unique per station via UNIQUE(station_id, name) above.
CREATE UNIQUE INDEX IF NOT EXISTS column_names_one_current
    ON column_names(column_id) WHERE is_current = 1;
"""


def now():
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def get_db():
    if "db" not in g:
        path = current_app.config["DATABASE"]
        directory = os.path.dirname(os.path.abspath(path))
        os.makedirs(directory, exist_ok=True)
        g.db = sqlite3.connect(path, timeout=10)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
        # A short busy wait keeps short metadata transactions (e.g. a column
        # rename) from surfacing "database is locked" while batches land.
        g.db.execute("PRAGMA busy_timeout = 5000")
    return g.db


def close_db(_exception=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db(seed=True):
    db = get_db()
    db.executescript(SCHEMA)
    # WAL lets intake/edit readers coexist with the brief rename write.
    db.execute("PRAGMA journal_mode = WAL")
    db.commit()
    ensure_column_registry(db)
    if seed and db.execute("SELECT COUNT(*) FROM stations").fetchone()[0] == 0:
        seed_demo(db)
        db.commit()


def ensure_column_registry(db):
    """Backfill stable column identities and v1 header versions.

    New stations get their registry rows inside ``create_station``; this only
    repairs databases created by older versions (whose row JSON is still
    name-keyed and is canonicalized at read time).
    """
    for row in db.execute("SELECT id, headers FROM stations").fetchall():
        station_id = row["id"]
        headers = json.loads(row["headers"])
        columns = db.execute(
            "SELECT id, position FROM station_columns WHERE station_id = ? "
            "ORDER BY position", (station_id,),
        ).fetchall()
        if not columns:
            for position, name in enumerate(headers):
                cur = db.execute(
                    "INSERT INTO station_columns (station_id, position, created_at) "
                    "VALUES (?, ?, ?)", (station_id, position, now()),
                )
                db.execute(
                    "INSERT INTO column_names (column_id, station_id, name, "
                    "is_current, created_at) VALUES (?, ?, ?, 1, ?)",
                    (cur.lastrowid, station_id, name, now()),
                )
        else:
            # Defensive: make sure every current header name is registered as
            # the current alias of the column at its position.
            for position, name in enumerate(headers):
                col = columns[position] if position < len(columns) else None
                if col is None:
                    continue
                exists = db.execute(
                    "SELECT 1 FROM column_names WHERE station_id = ? AND name = ?",
                    (station_id, name),
                ).fetchone()
                if not exists:
                    db.execute(
                        "INSERT INTO column_names (column_id, station_id, name, "
                        "is_current, created_at) VALUES (?, ?, ?, 1, ?)",
                        (col["id"], station_id, name, now()),
                    )
                db.execute(
                    "UPDATE column_names SET is_current = 1 "
                    "WHERE column_id = ? AND name = ?", (col["id"], name),
                )
        version = db.execute(
            "SELECT 1 FROM header_versions WHERE station_id = ? AND version_no = 1",
            (station_id,),
        ).fetchone()
        if version is None:
            db.execute(
                "INSERT INTO header_versions (station_id, version_no, headers, "
                "kind, note, created_at) VALUES (?, 1, ?, 'initial', ?, ?)",
                (station_id, json.dumps(headers, ensure_ascii=False),
                 "建站表头", now()),
            )
    db.commit()


def _register_initial_headers(db, station_id, headers):
    """Create the stable column registry and the v1 header version."""
    for position, name in enumerate(headers):
        cur = db.execute(
            "INSERT INTO station_columns (station_id, position, created_at) "
            "VALUES (?, ?, ?)", (station_id, position, now()),
        )
        db.execute(
            "INSERT INTO column_names (column_id, station_id, name, "
            "is_current, created_at) VALUES (?, ?, ?, 1, ?)",
            (cur.lastrowid, station_id, name, now()),
        )
    db.execute(
        "INSERT INTO header_versions (station_id, version_no, headers, kind, "
        "note, created_at) VALUES (?, 1, ?, 'initial', ?, ?)",
        (station_id, json.dumps(headers, ensure_ascii=False), "建站表头", now()),
    )


def column_layout(station_id):
    """Stable columns plus every name each column has ever used.

    Returns ``columns`` ordered by position with ``id/current/aliases``,
    a ``name_to_id`` map over all historical names and an ``id_to_current``
    map.  Returns None when the station does not exist.
    """
    db = get_db()
    station = get_station(station_id)
    if station is None:
        return None
    columns = []
    name_to_id = {}
    for col in db.execute(
        "SELECT id, position FROM station_columns WHERE station_id = ? "
        "ORDER BY position", (station_id,),
    ).fetchall():
        names = [
            row["name"] for row in db.execute(
                "SELECT name FROM column_names WHERE column_id = ? ORDER BY id",
                (col["id"],),
            ).fetchall()
        ]
        current_row = db.execute(
            "SELECT name FROM column_names WHERE column_id = ? AND is_current = 1",
            (col["id"],),
        ).fetchone()
        current = (current_row["name"] if current_row is not None
                   else station["headers"][col["position"]])
        columns.append({
            "id": col["id"], "position": col["position"],
            "current": current, "aliases": names,
        })
        for name in names:
            name_to_id[name] = col["id"]
    return {
        "station_id": station_id,
        "headers": station["headers"],
        "columns": columns,
        "name_to_id": name_to_id,
        "id_to_current": {c["id"]: c["current"] for c in columns},
    }


def canonical_data(layout, data):
    """Map a stored row mapping onto stable ``str(column_id)`` keys.

    Handles both canonical rows (already keyed by column id) and legacy rows
    keyed by a header name from some template version.
    """
    if not data:
        return {}
    out = {}
    for key, value in data.items():
        column_id = layout["name_to_id"].get(key) if layout else None
        out[str(column_id if column_id is not None else key)] = value
    return out


def resolve_columns(layout, names):
    """Resolve header names (current or any former name) to canonical keys."""
    canonical = []
    for name in names:
        column_id = layout["name_to_id"].get(name)
        if column_id is None:
            raise ValueError("列名不属于本站任一版表头：" + str(name))
        canonical.append(str(column_id))
    return canonical


def present_problems(layout, problems):
    """Replace canonical column ids in missing-value problems with current names."""
    for problem in problems:
        if problem.get("kind") == "missing":
            problem["columns"] = [
                layout["id_to_current"].get(int(column), column)
                for column in problem["columns"]
            ]
    return problems


def display_names(station_id, names):
    """Map a list of key-snapshot names to the station's current column names."""
    layout = column_layout(station_id)
    if layout is None:
        return list(names or [])
    result = []
    for name in names or []:
        column_id = layout["name_to_id"].get(name)
        result.append(layout["id_to_current"].get(column_id, name)
                      if column_id is not None else name)
    return result


def keyset_fields(station_id, keyset):
    """Field specs for a key form, tolerant of names changed after the form
    was opened: each snapshot name resolves to one stable column and exposes
    every alias the browser form might submit."""
    if keyset is None:
        return []
    layout = column_layout(station_id)
    specs = []
    for snapshot in keyset["columns"]:
        column_id = layout["name_to_id"].get(snapshot) if layout else None
        column = next((c for c in layout["columns"] if c["id"] == column_id), None) \
            if layout else None
        if column is None:
            specs.append({"snapshot": snapshot, "column_id": None,
                          "current": snapshot, "aliases": [snapshot]})
        else:
            specs.append({"snapshot": snapshot, "column_id": column["id"],
                          "current": column["current"], "aliases": column["aliases"]})
    return specs


def list_header_versions(station_id):
    db = get_db()
    versions = []
    for row in db.execute(
        "SELECT * FROM header_versions WHERE station_id = ? ORDER BY version_no DESC",
        (station_id,),
    ).fetchall():
        version = dict(row)
        version["headers"] = json.loads(version["headers"])
        versions.append(version)
    return versions


def match_header_version(station_id, headers):
    """Return the effective header version whose names *and* order match."""
    wanted = [h.strip() for h in headers]
    for version in list_header_versions(station_id):
        if version["headers"] == wanted:
            return version
    return None


def rename_column(station_id, column, new_name, note=""):
    """Rename exactly one logical column and publish a new header version.

    The metadata change is one short transaction: row details are keyed by
    stable column ids and are never rewritten, so a station with tens of
    thousands of rows keeps accepting batches and edits during the rename.
    Any failure rolls the metadata back to the current header; batches and
    edits committed independently stay untouched.
    """
    db = get_db()
    station = get_station(station_id)
    if station is None:
        raise ValueError("站点不存在")
    old_name = (column or "").strip()
    new_name = (new_name or "").strip()
    headers = station["headers"]
    if old_name not in headers:
        raise ValueError("要改名的列不在当前表头中：" + old_name)
    position = headers.index(old_name)
    if not new_name:
        raise ValueError("新列名不能为空")
    if len(new_name) > 64:
        raise ValueError("列名最长 64 个字符")
    if any(ch in new_name for ch in "\r\n"):
        raise ValueError("列名不能包含换行符")
    if new_name == old_name:
        raise ValueError("新列名与现用列名相同，无需改名")
    if new_name in headers:
        raise ValueError("列名「%s」正被其他列占用；一次只能改一列，且不能占用他列现用名"
                         % new_name)
    layout = column_layout(station_id)
    target = next(c for c in layout["columns"] if c["position"] == position)
    bound_id = layout["name_to_id"].get(new_name)
    if bound_id is not None and bound_id != target["id"]:
        other_current = layout["id_to_current"].get(bound_id, new_name)
        raise ValueError(
            "「%s」是其他列（现用名「%s」）的曾用名；同一列只能改回自己的曾用名，"
            "其他列不能占用这个名字" % (new_name, other_current))

    new_headers = list(headers)
    new_headers[position] = new_name
    next_no = db.execute(
        "SELECT COALESCE(MAX(version_no), 0) + 1 FROM header_versions "
        "WHERE station_id = ?", (station_id,),
    ).fetchone()[0]
    reverted = bound_id == target["id"]
    try:
        db.execute(
            "UPDATE column_names SET is_current = 0 "
            "WHERE column_id = ? AND is_current = 1", (target["id"],),
        )
        alias_row = db.execute(
            "SELECT id FROM column_names WHERE station_id = ? AND name = ?",
            (station_id, new_name),
        ).fetchone()
        if alias_row is not None:
            # Reverting to a former name of this same column.
            db.execute("UPDATE column_names SET is_current = 1 WHERE id = ?",
                       (alias_row["id"],))
        else:
            db.execute(
                "INSERT INTO column_names (column_id, station_id, name, "
                "is_current, created_at) VALUES (?, ?, ?, 1, ?)",
                (target["id"], station_id, new_name, now()),
            )
        db.execute("UPDATE stations SET headers = ? WHERE id = ?",
                   (json.dumps(new_headers, ensure_ascii=False), station_id))
        db.execute(
            "INSERT INTO header_versions (station_id, version_no, headers, kind, "
            "note, created_at) VALUES (?, ?, ?, 'rename', ?, ?)",
            (station_id, next_no, json.dumps(new_headers, ensure_ascii=False),
             (note or "").strip() or ("列改名：%s → %s" % (old_name, new_name)), now()),
        )
        log(db, station_id, "rename_column",
            "第 %d 列改名：「%s」→「%s」，发布表头版本 v%d：%s" % (
                position + 1, old_name, new_name, next_no, "、".join(new_headers)),
            {"position": position, "column_id": target["id"],
             "old_name": old_name, "new_name": new_name,
             "reverted": reverted, "version_no": next_no, "headers": new_headers},
        )
        db.commit()
    except sqlite3.IntegrityError as exc:
        db.rollback()
        raise ValueError("改名冲突，已沿用原表头，请重试（%s）" % exc) from exc
    except sqlite3.Error as exc:
        db.rollback()
        raise ValueError("改名失败，已沿用原表头：%s" % exc) from exc
    return {"version_no": next_no, "old_name": old_name, "new_name": new_name,
            "headers": new_headers, "reverted": reverted}


def log(db, station_id, kind, message, detail=None):
    db.execute(
        "INSERT INTO events (station_id, kind, message, detail, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (station_id, kind, message,
         json.dumps(detail or {}, ensure_ascii=False), now()),
    )


# ---------------------------------------------------------------- stations

def create_station(name, headers):
    name = (name or "").strip()
    headers = [h.strip() for h in headers if h and h.strip()]
    if not name:
        raise ValueError("站名不能为空")
    if not headers:
        raise ValueError("表头不能为空")
    if len(headers) != len(set(headers)):
        raise ValueError("表头列名不能重复")
    db = get_db()
    cur = db.execute(
        "INSERT INTO stations (name, headers, created_at) VALUES (?, ?, ?)",
        (name, json.dumps(headers, ensure_ascii=False), now()),
    )
    station_id = cur.lastrowid
    _register_initial_headers(db, station_id, headers)
    log(db, station_id, "station", "创建站点表头：" + "、".join(headers))
    db.commit()
    return station_id


def get_station(station_id):
    db = get_db()
    row = db.execute("SELECT * FROM stations WHERE id = ?", (station_id,)).fetchone()
    if row is None:
        return None
    station = dict(row)
    station["headers"] = json.loads(station["headers"])
    return station


def list_stations():
    db = get_db()
    stations = []
    for row in db.execute("SELECT * FROM stations ORDER BY id").fetchall():
        station = dict(row)
        station["headers"] = json.loads(station["headers"])
        station["released"] = db.execute(
            "SELECT COUNT(*) FROM rows r JOIN batches b ON b.id = r.batch_id "
            "WHERE b.station_id = ? AND b.status = 'released'", (station["id"],)
        ).fetchone()[0]
        station["pending"] = db.execute(
            "SELECT COUNT(*) FROM rows r JOIN batches b ON b.id = r.batch_id "
            "WHERE b.station_id = ? AND b.status = 'pending'", (station["id"],)
        ).fetchone()[0]
        station["active"] = active_keyset(station["id"])
        stations.append(station)
    return stations


# ---------------------------------------------------------------- batches

def _row_records(db, station_id, released_only=False):
    sql = (
        "SELECT r.id, r.batch_id, r.line_no, r.data, b.status, b.filename "
        "FROM rows r JOIN batches b ON b.id = r.batch_id WHERE b.station_id = ?"
    )
    if released_only:
        sql += " AND b.status = 'released'"
    sql += " ORDER BY r.batch_id, r.line_no"
    layout = column_layout(station_id)
    records = []
    for row in db.execute(sql, (station_id,)).fetchall():
        record = dict(row)
        record["data"] = canonical_data(layout, json.loads(record["data"]))
        records.append(record)
    return records


def collect_rows(station_id, released_only=False):
    return _row_records(get_db(), station_id, released_only=released_only)


def _problems(records, columns):
    """Counterexamples with batch id and line number, ready for display."""
    problems = []
    for record in records:
        data = record["data"]
        missing = [c for c in columns if data.get(c) is None]
        if missing:
            problems.append({
                "kind": "missing",
                "scope": "row",
                "columns": missing,
                "key": None,
                "rows": [{
                    "batch_id": record["batch_id"],
                    "line_no": record["line_no"],
                    "row_id": record["id"],
                }],
            })
    groups = {}
    for record in records:
        if not keys.has_all_values(record["data"], columns):
            continue
        value = keys.key_value(record["data"], columns)
        groups.setdefault(value, []).append(record)
    for value, group in groups.items():
        if len(group) < 2:
            continue
        scope = "batch" if len({r["batch_id"] for r in group}) == 1 else "cross"
        problems.append({
            "kind": "collision",
            "scope": scope,
            "columns": [],
            "key": list(value),
            "rows": [{
                "batch_id": r["batch_id"],
                "line_no": r["line_no"],
                "row_id": r["id"],
            } for r in group],
        })
    return problems


def key_problems(station_id, columns, released_only=False):
    records = collect_rows(station_id, released_only=released_only)
    layout = column_layout(station_id)
    canonical = resolve_columns(layout, columns)
    problems = _problems(records, canonical)
    return present_problems(layout, problems)


def _gate_problems(batch_id, batch_rows, existing_records, columns):
    """Counterexamples for a batch about to enter under ``columns``.

    ``batch_rows`` is a list of ``(line_no, data)``; ``existing_records`` are
    every other row already stored for this station (in-stock and pending).
    Each row reference carries batch id and line number (and row id when it
    already exists).
    """
    problems = []
    complete = []
    for line_no, data in batch_rows:
        missing = [column for column in columns if data.get(column) is None]
        if missing:
            problems.append({
                "kind": "missing", "scope": "batch", "batch_id": batch_id,
                "columns": missing, "key": None,
                "rows": [{"batch_id": batch_id, "line_no": line_no}],
            })
        else:
            complete.append((line_no, data))

    groups = {}
    for line_no, data in complete:
        groups.setdefault(keys.key_value(data, columns), []).append(line_no)
    for value, lines in groups.items():
        if len(lines) > 1:
            problems.append({
                "kind": "collision", "scope": "batch", "batch_id": batch_id,
                "columns": [], "key": list(value),
                "rows": [{"batch_id": batch_id, "line_no": n} for n in lines],
            })

    existing = {}
    for record in existing_records:
        if keys.has_all_values(record["data"], columns):
            existing.setdefault(
                keys.key_value(record["data"], columns), []
            ).append(record)
    for value, lines in groups.items():
        if value in existing:
            problems.append({
                "kind": "collision", "scope": "cross", "batch_id": batch_id,
                "columns": [], "key": list(value),
                "rows": [{"batch_id": batch_id, "line_no": n} for n in lines] + [
                    {"batch_id": r["batch_id"], "line_no": r["line_no"],
                     "row_id": r["id"]} for r in existing[value]
                ],
            })
    return problems


def describe_problems(problems):
    """Human-readable counterexample lines with batch id and line number."""
    reasons = []
    for problem in problems:
        places = "；".join(
            "批 %s 第 %d 行" % (r["batch_id"], r["line_no"]) for r in problem["rows"]
        )
        if problem["kind"] == "missing":
            reasons.append("缺键值（%s）：%s" % (
                "、".join(problem["columns"]), places))
        else:
            label = "批内撞键" if problem["scope"] == "batch" else "跨批撞键"
            reasons.append("%s（%s）：%s" % (
                label, " | ".join(str(v) for v in problem["key"]), places))
    return reasons


def gate_batch_reasons(db, station_id, batch_id, columns=None):
    """Recompute the gate reasons for an existing batch (used by the demo)."""
    layout = column_layout(station_id)
    if columns is None:
        active = active_keyset(station_id)
        columns = active["columns"] if active else []
    if not columns:
        return ["尚无生效键，整批待核"]
    canonical_columns = resolve_columns(layout, columns)
    batch_rows = [
        (r["line_no"], canonical_data(layout, json.loads(r["data"])))
        for r in db.execute(
            "SELECT line_no, data FROM rows WHERE batch_id = ? ORDER BY line_no",
            (batch_id,),).fetchall()
    ]
    existing = [
        record for record in collect_rows(station_id)
        if record["batch_id"] != batch_id
    ]
    problems = _gate_problems(batch_id, batch_rows, existing, canonical_columns)
    present_problems(layout, problems)
    return describe_problems(problems)


def import_batch(station_id, filename, batch_id, cells, note="",
                 matched_headers=None):
    """Store one CSV batch and gate it as a whole under the active key.

    ``matched_headers`` is the exact header list of the effective header
    version the upload matched (old or current template).  Cells are read
    positionally against that version and then canonicalized onto stable
    column ids, so old and new templates feed the same fields.
    """
    db = get_db()
    station = get_station(station_id)
    if station is None:
        raise ValueError("站点不存在")
    batch_id = (batch_id or "").strip() or "B-" + uuid.uuid4().hex[:10]
    if db.execute("SELECT 1 FROM batches WHERE id = ?", (batch_id,)).fetchone():
        raise ValueError("批号已存在：" + batch_id)
    if not cells:
        raise ValueError("CSV 没有数据行")

    layout = column_layout(station_id)
    template_headers = matched_headers or station["headers"]
    name_rows = [keys.normalize_row(template_headers, raw) for raw in cells]
    normalized = [canonical_data(layout, row) for row in name_rows]
    active = active_keyset(station_id)
    if active is None:
        problems = []
        reasons = ["尚无生效键，整批待核"]
    else:
        canonical_columns = resolve_columns(layout, active["columns"])
        batch_rows = [(2 + i, row) for i, row in enumerate(normalized)]
        # Compare with every existing row (in-stock and pending): a duplicate
        # of a pending row must not be released while its twin is on hold.
        existing = collect_rows(station_id)
        problems = _gate_problems(batch_id, batch_rows, existing, canonical_columns)
        present_problems(layout, problems)
        reasons = describe_problems(problems)
    status = "pending" if reasons else "released"

    db.execute(
        "INSERT INTO batches (id, station_id, filename, note, status, received_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (batch_id, station_id, filename, "；".join(reasons), status, now()),
    )
    for index, row in enumerate(normalized):
        db.execute(
            "INSERT INTO rows (batch_id, line_no, data) VALUES (?, ?, ?)",
            (batch_id, 2 + index, json.dumps(row, ensure_ascii=False)),
        )
    log(db, station_id, "import",
        "导入批 %s（%s），%s" % (batch_id, filename,
                                "已入仓" if status == "released" else "整批待核"),
        {"batch_id": batch_id, "status": status, "reasons": reasons,
         "problems": problems})
    db.commit()
    return {"batch_id": batch_id, "status": status, "reasons": reasons,
            "problems": problems, "rows": len(normalized)}


def list_batches(station_id):
    db = get_db()
    batches = []
    for row in db.execute(
        "SELECT * FROM batches WHERE station_id = ? ORDER BY received_at, id",
        (station_id,),
    ).fetchall():
        batch = dict(row)
        batch["row_count"] = db.execute(
            "SELECT COUNT(*) FROM rows WHERE batch_id = ?", (batch["id"],)
        ).fetchone()[0]
        batches.append(batch)
    return batches


# ---------------------------------------------------------------- keysets

def _keyset(row):
    if row is None:
        return None
    keyset = dict(row)
    keyset["columns"] = json.loads(keyset["columns"])
    return keyset


def list_keysets(station_id):
    db = get_db()
    return [
        _keyset(row) for row in db.execute(
            "SELECT * FROM keysets WHERE station_id = ? ORDER BY id DESC",
            (station_id,),
        ).fetchall()
    ]


def get_keyset(keyset_id):
    db = get_db()
    return _keyset(db.execute(
        "SELECT * FROM keysets WHERE id = ?", (keyset_id,)
    ).fetchone())


def active_keyset(station_id):
    db = get_db()
    return _keyset(db.execute(
        "SELECT * FROM keysets WHERE station_id = ? AND status = 'active'",
        (station_id,),
    ).fetchone())


def proposed_keyset(station_id):
    db = get_db()
    return _keyset(db.execute(
        "SELECT * FROM keysets WHERE station_id = ? AND status = 'proposed'",
        (station_id,),
    ).fetchone())


def propose_key(station_id, columns, note=""):
    db = get_db()
    station = get_station(station_id)
    if station is None:
        raise ValueError("站点不存在")
    columns = keys.candidate_columns(station["headers"], columns)
    if not columns:
        raise ValueError("至少选择一列")
    if len(columns) > MAX_KEY_COLUMNS:
        raise ValueError("最多选择 %d 列" % MAX_KEY_COLUMNS)
    if len(columns) != len(set(columns)):
        raise ValueError("所选列不能重复")
    old = proposed_keyset(station_id)
    if old is not None:
        db.execute("DELETE FROM keysets WHERE id = ?", (old["id"],))
    cur = db.execute(
        "INSERT INTO keysets (station_id, columns, status, note, created_at) "
        "VALUES (?, ?, 'proposed', ?, ?)",
        (station_id, json.dumps(columns, ensure_ascii=False), note, now()),
    )
    log(db, station_id, "propose",
        "提出候选键：" + "、".join(columns),
        {"keyset_id": cur.lastrowid, "columns": columns})
    db.commit()
    return cur.lastrowid


def cancel_proposal(station_id):
    db = get_db()
    proposed = proposed_keyset(station_id)
    if proposed is None:
        raise ValueError("没有待切换的候选键")
    db.execute("DELETE FROM keysets WHERE id = ?", (proposed["id"],))
    log(db, station_id, "cancel",
        "撤销候选键：" + "、".join(proposed["columns"]),
        {"keyset_id": proposed["id"]})
    db.commit()
    return proposed


def activate_proposal(station_id):
    """Validate the proposal over in-stock + pending rows, then switch.

    The whole validation and switch is one transaction: on any failure the
    old key and the released supply scope stay exactly as they were.
    """
    db = get_db()
    proposed = proposed_keyset(station_id)
    if proposed is None:
        raise ValueError("没有待切换的候选键")
    columns = proposed["columns"]
    layout = column_layout(station_id)
    canonical_columns = resolve_columns(layout, columns)
    all_records = collect_rows(station_id)
    problems = _problems(all_records, canonical_columns)
    present_problems(layout, problems)
    if problems:
        detail = {"keyset_id": proposed["id"], "columns": columns,
                  "problems": problems}
        log(db, station_id, "activate_failed",
            "候选键验数未通过，沿用原键与供数范围：" + "、".join(columns), detail)
        db.commit()
        return {"ok": False, "columns": columns, "problems": problems,
                "pending_released": 0}

    active = active_keyset(station_id)
    pending_batches = [b for b in list_batches(station_id) if b["status"] == "pending"]
    if active is not None:
        db.execute(
            "UPDATE keysets SET status = 'retired', retired_at = ? WHERE id = ?",
            (now(), active["id"]),
        )
    db.execute(
        "UPDATE keysets SET status = 'active', activated_at = ? WHERE id = ?",
        (now(), proposed["id"]),
    )
    for batch in pending_batches:
        db.execute("UPDATE batches SET status = 'released' WHERE id = ?", (batch["id"],))
    detail = {
        "keyset_id": proposed["id"],
        "columns": columns,
        "old_keyset_id": active["id"] if active else None,
        "old_columns": active["columns"] if active else [],
        "released_batches": [b["id"] for b in pending_batches],
    }
    log(db, station_id, "activate",
        "切换生效键为 %s，放行 %d 个待核批" % (
            "、".join(columns), len(pending_batches)), detail)
    db.commit()
    return {"ok": True, "columns": columns, "problems": [],
            "pending_released": len(pending_batches),
            "old_columns": active["columns"] if active else []}


def revalidate(station_id, include_pending=False):
    """Re-check the active key over the supply scope; failures change nothing."""
    db = get_db()
    active = active_keyset(station_id)
    if active is None:
        raise ValueError("尚无生效键")
    released_only = not include_pending
    problems = key_problems(station_id, active["columns"], released_only=released_only)
    scope = "在库行" if released_only else "在库行+待核行"
    if problems:
        log(db, station_id, "revalidate_failed",
            "复验未通过（%s），沿用原键与供数范围" % scope,
            {"keyset_id": active["id"], "columns": active["columns"],
             "problems": problems})
        db.commit()
        return {"ok": False, "columns": active["columns"], "problems": problems,
                "scope": scope}
    log(db, station_id, "revalidate_ok", "复验通过（%s）" % scope,
        {"keyset_id": active["id"], "columns": active["columns"]})
    db.commit()
    return {"ok": True, "columns": active["columns"], "problems": [], "scope": scope}


# ---------------------------------------------------------------- queries

def find_rows_by_key(station_id, keyset_id, values, include_pending=False):
    """Look up original rows with a key set (active or retired).

    ``values`` is keyed by the names stored on the keyset snapshot (the field
    labels the form was rendered with).  Those names may now be former names
    after a rename; the column registry resolves them to stable fields.
    """
    db = get_db()
    keyset = get_keyset(keyset_id)
    if keyset is None or keyset["station_id"] != station_id:
        raise ValueError("键组不属于该站点")
    layout = column_layout(station_id)
    canonical_columns = resolve_columns(layout, keyset["columns"])
    wanted = []
    for snapshot_name, canonical in zip(keyset["columns"], canonical_columns):
        value = keys.normalize_value(values.get(snapshot_name))
        if value is None:
            raise ValueError("查询键缺少列值：" + snapshot_name)
        wanted.append(value)
    records = collect_rows(station_id, released_only=not include_pending)
    matches = [
        record for record in records
        if keys.key_value(record["data"], canonical_columns) == tuple(wanted)
    ]
    return matches, keyset


def edit_row(station_id, row_id, column, value):
    """Change one cell (used to demonstrate revalidation after data changes).

    ``column`` may be the current name or any former name of the logical
    column (e.g. from a rows form opened before a rename).
    """
    db = get_db()
    record = db.execute(
        "SELECT r.*, b.station_id, b.status FROM rows r "
        "JOIN batches b ON b.id = r.batch_id WHERE r.id = ?", (row_id,)
    ).fetchone()
    if record is None or record["station_id"] != station_id:
        raise ValueError("行不存在或不属于该站点")
    layout = column_layout(record["station_id"])
    column_id = layout["name_to_id"].get(column)
    if column_id is None:
        raise ValueError("列不属于该站点任一版表头：" + str(column))
    data = canonical_data(layout, json.loads(record["data"]))
    new_value = keys.normalize_value(value)
    data[str(column_id)] = new_value
    db.execute("UPDATE rows SET data = ? WHERE id = ?",
               (json.dumps(data, ensure_ascii=False), row_id))
    current_name = layout["id_to_current"][column_id]
    log(db, record["station_id"], "edit",
        "修改行 %s 第 %d 行 %s → %s" % (
            record["batch_id"], record["line_no"], current_name,
            new_value if new_value is not None else "（空）"),
        {"row_id": row_id, "column": column, "current_column": current_name,
         "column_id": column_id, "value": new_value})
    db.commit()


def search_minimal_keys(station_id):
    """Find every minimal key over in-stock + pending complete rows."""
    records = collect_rows(station_id)
    layout = column_layout(station_id)
    rows = [r["data"] for r in records]
    complete_columns = [
        column for column in layout["columns"]
        if rows and all(row.get(str(column["id"])) is not None for row in rows)
    ]
    limited = False
    if len(complete_columns) > 18:
        complete_columns = complete_columns[:18]
        limited = True
    candidate_ids = [str(column["id"]) for column in complete_columns]
    found = keys.minimal_keys(rows, candidate_ids, max_columns=MAX_KEY_COLUMNS)
    id_to_current = layout["id_to_current"]
    return {
        "results": [
            [id_to_current.get(int(column_id), column_id) for column_id in combo]
            for combo in found
        ],
        "candidates": layout["headers"],
        "complete_columns": [column["current"] for column in complete_columns],
        "limited": limited,
        "row_count": len(rows),
    }


def list_events(station_id, limit=40):
    db = get_db()
    return [
        dict(row) for row in db.execute(
            "SELECT * FROM events WHERE station_id = ? ORDER BY id DESC LIMIT ?",
            (station_id, limit),
        ).fetchall()
    ]


# ---------------------------------------------------------------- demo seed

DEMO_HEADERS = ["路线名称", "起点桩号", "终点桩号", "验收日期",
                "施工单位", "检查人", "备注"]
DEMO_ROWS = {
    # The first key (route + start + date) is minimal but the second
    # (route + start + end) collapses same route/start pairs and splits the
    # date duplicates, so it is a genuinely different minimal key.
    "A": [
        ["京港澳", "K0+000", "K1+500", "2026-03-01", "一标", "张", ""],
        ["京港澳", "K1+000", "K1+500", "2026-03-02", "一标", "张", ""],
        ["京港澳", "K0+000", "K2+000", "2026-03-03", "一标", "王", ""],
        ["京港澳", "K1+000", "K2+000", "2026-03-04", "一标", "赵", ""],
        ["沪昆", "K0+000", "K1+500", "2026-03-01", "二标", "周", ""],
    ],
    # Cross-batch collision with A line 2 under the first key; the end
    # section differs so the second key separates it.
    "X": [
        ["京港澳", "K0+000", "K3+000", "2026-03-01", "三标", "张", "复测"],
        ["京港澳", "K5+000", "K5+500", "2026-03-07", "三标", "吴", ""],
    ],
    # Intra-batch collision under the first key; the end sections differ.
    "Y": [
        ["沪昆", "K2+000", "K2+500", "2026-03-05", "二标", "冯", ""],
        ["沪昆", "K2+000", "K2+400", "2026-03-05", "二标", "冯", "复查"],
    ],
    # Missing first-key value (验收日期 blank) but the section is complete.
    "Z": [
        ["京港澳", "K4+000", "K4+500", "", "三标", "郑", "待补日期"],
    ],
}
DEMO_FIRST_KEY = ["路线名称", "起点桩号", "验收日期"]
DEMO_SECOND_KEY = ["路线名称", "起点桩号", "终点桩号"]


def seed_demo(db):
    station_id = create_station("示例站·道路验收", DEMO_HEADERS)
    layout = column_layout(station_id)
    db.execute(
        "INSERT INTO keysets (station_id, columns, status, note, created_at, activated_at) "
        "VALUES (?, ?, 'active', ?, ?, ?)",
        (station_id, json.dumps(DEMO_FIRST_KEY, ensure_ascii=False),
         "第一版生效键（示例）", now(), now()),
    )
    order = [
        ("DEMO-A", "demo_已入库.csv", "A"),
        ("DEMO-X", "demo_跨批撞键.csv", "X"),
        ("DEMO-Y", "demo_批内撞键.csv", "Y"),
        ("DEMO-Z", "demo_缺键值.csv", "Z"),
    ]
    for batch_id, filename, marker in order:
        status = "released" if marker == "A" else "pending"
        db.execute(
            "INSERT INTO batches (id, station_id, filename, note, status, received_at) "
            "VALUES (?, ?, ?, '', ?, ?)",
            (batch_id, station_id, filename, status, now()),
        )
        for index, raw in enumerate(DEMO_ROWS[marker]):
            name_row = keys.normalize_row(DEMO_HEADERS, raw)
            row = canonical_data(layout, name_row)
            db.execute(
                "INSERT INTO rows (batch_id, line_no, data) VALUES (?, ?, ?)",
                (batch_id, 2 + index, json.dumps(row, ensure_ascii=False)),
            )
    # Gate each pending demo batch through the same import rules so the
    # counterexample notes on the page match real behaviour.
    for batch_id, _filename, _marker in order[1:]:
        reasons = gate_batch_reasons(db, station_id, batch_id)
        db.execute(
            "UPDATE batches SET note = ? WHERE id = ?",
            ("；".join(reasons), batch_id),
        )
    log(db, station_id, "seed",
        "示例数据已载入：在库批 DEMO-A，跨批撞键批 DEMO-X，"
        "批内撞键批 DEMO-Y，缺键值批 DEMO-Z")
