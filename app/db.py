"""业务库（演示用 SQLite 替代生产 PostgreSQL）。

关键点：
- 所有查询都带 tenant_id 条件，做多租户隔离。
- 线程、事件、待办通知、幂等提交记录都落盘，跨进程可查。
"""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from app.security import hash_password
from app.utils import now_iso

SCHEMA = """
CREATE TABLE IF NOT EXISTS tenants (
    tenant_id TEXT PRIMARY KEY,
    name TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS users (
    username TEXT PRIMARY KEY,
    password_hash TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    display_name TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'tax_accountant'
);
CREATE TABLE IF NOT EXISTS enterprises (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    name TEXT NOT NULL,
    alias TEXT,
    taxpayer_id TEXT NOT NULL,
    industry TEXT NOT NULL,
    vat_type TEXT NOT NULL,
    small_low_profit INTEGER NOT NULL,
    employees INTEGER NOT NULL,
    total_assets REAL NOT NULL,
    tax_period TEXT NOT NULL,
    vat_burden_warn REAL NOT NULL,
    address_region TEXT NOT NULL DEFAULT '市区'
);
CREATE TABLE IF NOT EXISTS taxpayer_profiles (
    enterprise_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    tags_json TEXT NOT NULL,
    notes TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS historical_filings (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    enterprise_id TEXT NOT NULL,
    period TEXT NOT NULL,
    revenue REAL NOT NULL,
    vat_payable REAL NOT NULL,
    vat_burden REAL NOT NULL,
    cit_payable REAL NOT NULL,
    filed_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS upstream_cache (
    tenant_id TEXT NOT NULL,
    enterprise_id TEXT NOT NULL,
    period TEXT NOT NULL,
    source TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    cached_at TEXT NOT NULL,
    PRIMARY KEY (tenant_id, enterprise_id, period, source)
);
CREATE TABLE IF NOT EXISTS threads (
    thread_id TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    enterprise_id TEXT,
    title TEXT,
    status TEXT NOT NULL,
    message TEXT NOT NULL,
    result_json TEXT,
    approval_payload_json TEXT,
    approval_json TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (tenant_id, thread_id)
);
CREATE INDEX IF NOT EXISTS idx_threads_tenant ON threads(tenant_id, created_at DESC);
CREATE TABLE IF NOT EXISTS run_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tenant_id TEXT NOT NULL,
    thread_id TEXT,
    type TEXT NOT NULL,
    node TEXT,
    subgraph TEXT,
    phase TEXT,
    label TEXT,
    message TEXT,
    data_json TEXT,
    ts TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_thread ON run_events(tenant_id, thread_id, id);
CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tenant_id TEXT NOT NULL,
    thread_id TEXT,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    body_json TEXT,
    status TEXT NOT NULL DEFAULT 'unread',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS submissions (
    idempotency_key TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    thread_id TEXT,
    enterprise_id TEXT NOT NULL,
    tax_period TEXT NOT NULL,
    package_checksum TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    receipt_no TEXT NOT NULL,
    status TEXT NOT NULL,
    response_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS invoice_uploads (
    batch_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    enterprise_id TEXT NOT NULL,
    period TEXT NOT NULL,
    filename TEXT,
    uploaded_by TEXT NOT NULL,
    uploaded_at TEXT NOT NULL,
    received_count INTEGER NOT NULL,
    inserted_count INTEGER NOT NULL,
    duplicate_count INTEGER NOT NULL,
    summary_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_invoice_uploads_scope ON invoice_uploads(tenant_id, enterprise_id, period);
CREATE TABLE IF NOT EXISTS uploaded_invoices (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tenant_id TEXT NOT NULL,
    enterprise_id TEXT NOT NULL,
    period TEXT NOT NULL,
    batch_id TEXT NOT NULL,
    invoice_no TEXT NOT NULL,
    direction TEXT NOT NULL,
    invoice_type TEXT,
    invoice_date TEXT,
    counterparty TEXT,
    item TEXT,
    category TEXT NOT NULL DEFAULT 'other',
    amount REAL NOT NULL,
    rate REAL NOT NULL,
    tax REAL NOT NULL,
    deductible INTEGER NOT NULL DEFAULT 1,
    source_file TEXT,
    uploaded_by TEXT NOT NULL,
    uploaded_at TEXT NOT NULL,
    raw_json TEXT,
    UNIQUE (tenant_id, enterprise_id, period, invoice_no, direction)
);
CREATE INDEX IF NOT EXISTS idx_uploaded_invoices_scope ON uploaded_invoices(tenant_id, enterprise_id, period);
"""

THREAD_JSON_FIELDS = ("result_json", "approval_payload_json", "approval_json")


class BusinessDB:
    def __init__(self, path: str | Path):
        self.path = str(path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=15)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self.connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(SCHEMA)

    # ------------------------------------------------------------------ seeding
    def is_seeded(self) -> bool:
        with self.connect() as conn:
            row = conn.execute("SELECT COUNT(*) AS c FROM users").fetchone()
            return bool(row and row["c"] > 0)

    def seed(self, fixtures: dict[str, Any], reset: bool = False) -> None:
        with self.connect() as conn:
            if reset:
                for table in (
                    "tenants", "users", "enterprises", "taxpayer_profiles", "historical_filings", "upstream_cache",
                    "invoice_uploads", "uploaded_invoices",
                ):
                    conn.execute(f"DELETE FROM {table}")
            elif conn.execute("SELECT COUNT(*) AS c FROM users").fetchone()["c"] > 0:
                return
            for t in fixtures["tenants"]:
                conn.execute("INSERT OR REPLACE INTO tenants(tenant_id, name) VALUES (?, ?)", (t["tenant_id"], t["name"]))
            for u in fixtures["users"]:
                conn.execute(
                    "INSERT OR REPLACE INTO users(username, password_hash, tenant_id, display_name, role) VALUES (?, ?, ?, ?, ?)",
                    (u["username"], hash_password(u["password"]), u["tenant_id"], u["display_name"], u.get("role", "tax_accountant")),
                )
            for e in fixtures["enterprises"]:
                conn.execute(
                    """INSERT OR REPLACE INTO enterprises
                    (id, tenant_id, name, alias, taxpayer_id, industry, vat_type, small_low_profit, employees, total_assets, tax_period, vat_burden_warn, address_region)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        e["id"], e["tenant_id"], e["name"], e.get("alias", ""), e["taxpayer_id"], e["industry"],
                        e["vat_type"], 1 if e["small_low_profit"] else 0, e["employees"], e["total_assets"],
                        e["tax_period"], e["vat_burden_warn"], e.get("address_region", "市区"),
                    ),
                )
            ts = now_iso()
            for p in fixtures.get("taxpayer_profiles", []):
                conn.execute(
                    "INSERT OR REPLACE INTO taxpayer_profiles(enterprise_id, tenant_id, tags_json, notes, updated_at) VALUES (?, ?, ?, ?, ?)",
                    (p["enterprise_id"], p["tenant_id"], json.dumps(p.get("tags", []), ensure_ascii=False), p.get("notes", ""), ts),
                )
            for h in fixtures.get("historical_filings", []):
                conn.execute(
                    "INSERT OR REPLACE INTO historical_filings(id, tenant_id, enterprise_id, period, revenue, vat_payable, vat_burden, cit_payable, filed_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (h["id"], h["tenant_id"], h["enterprise_id"], h["period"], h["revenue"], h["vat_payable"], h["vat_burden"], h["cit_payable"], h["filed_at"]),
                )
            for c in fixtures.get("upstream_cache", []):
                conn.execute(
                    "INSERT OR REPLACE INTO upstream_cache(tenant_id, enterprise_id, period, source, payload_json, cached_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (c["tenant_id"], c["enterprise_id"], c["period"], c["source"], json.dumps(c["payload"], ensure_ascii=False), c["cached_at"]),
                )

    def ensure_fixture_users(self, users: list[dict[str, Any]]) -> list[str]:
        """把 fixtures 里的账号同步进已有库：新账号补密码，已有账号只同步角色/姓名/租户，不重置密码。"""
        added: list[str] = []
        with self.connect() as conn:
            for u in users:
                row = conn.execute("SELECT username FROM users WHERE username = ?", (u["username"],)).fetchone()
                if row:
                    conn.execute(
                        "UPDATE users SET tenant_id = ?, display_name = ?, role = ? WHERE username = ?",
                        (u["tenant_id"], u["display_name"], u.get("role", "tax_accountant"), u["username"]),
                    )
                else:
                    conn.execute(
                        "INSERT INTO users(username, password_hash, tenant_id, display_name, role) VALUES (?, ?, ?, ?, ?)",
                        (u["username"], hash_password(u["password"]), u["tenant_id"], u["display_name"], u.get("role", "tax_accountant")),
                    )
                    added.append(u["username"])
        return added

    # ------------------------------------------------------------------ auth & tenants
    def get_user(self, username: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                """SELECT u.username, u.password_hash, u.tenant_id, u.display_name, u.role, t.name AS tenant_name
                   FROM users u JOIN tenants t ON t.tenant_id = u.tenant_id WHERE u.username = ?""",
                (username,),
            ).fetchone()
            return dict(row) if row else None

    def list_enterprises(self, tenant_id: str) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM enterprises WHERE tenant_id = ? ORDER BY id", (tenant_id,)
            ).fetchall()
            return [self._enterprise_row(r) for r in rows]

    def get_enterprise(self, tenant_id: str, enterprise_id: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM enterprises WHERE tenant_id = ? AND id = ?", (tenant_id, enterprise_id)
            ).fetchone()
            return self._enterprise_row(row) if row else None

    def list_all_enterprise_identifiers(self) -> list[dict[str, Any]]:
        """仅用于识别用户提到的企业名称是否属于其他租户（不返回任何经营数据）。"""
        with self.connect() as conn:
            rows = conn.execute("SELECT id, tenant_id, name, alias, taxpayer_id FROM enterprises").fetchall()
            return [dict(r) for r in rows]

    @staticmethod
    def _enterprise_row(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["small_low_profit"] = bool(d["small_low_profit"])
        return d

    def get_taxpayer_profile(self, tenant_id: str, enterprise_id: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM taxpayer_profiles WHERE tenant_id = ? AND enterprise_id = ?", (tenant_id, enterprise_id)
            ).fetchone()
            if not row:
                return None
            d = dict(row)
            d["tags"] = json.loads(d.pop("tags_json") or "[]")
            return d

    def get_historical_filings(self, tenant_id: str, enterprise_id: str) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM historical_filings WHERE tenant_id = ? AND enterprise_id = ? ORDER BY period",
                (tenant_id, enterprise_id),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_upstream_cache(self, tenant_id: str, enterprise_id: str, period: str, source: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM upstream_cache WHERE tenant_id = ? AND enterprise_id = ? AND period = ? AND source = ?",
                (tenant_id, enterprise_id, period, source),
            ).fetchone()
            if not row:
                return None
            d = dict(row)
            d["payload"] = json.loads(d.pop("payload_json"))
            return d

    # ------------------------------------------------------------------ threads
    def create_thread(self, *, thread_id: str, tenant_id: str, user_id: str, enterprise_id: str | None, title: str, message: str) -> None:
        ts = now_iso()
        with self.connect() as conn:
            conn.execute(
                """INSERT INTO threads(thread_id, tenant_id, user_id, enterprise_id, title, status, message, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, 'running', ?, ?, ?)""",
                (thread_id, tenant_id, user_id, enterprise_id, title, message, ts, ts),
            )

    def thread_exists(self, tenant_id: str, thread_id: str) -> bool:
        with self.connect() as conn:
            row = conn.execute("SELECT 1 FROM threads WHERE tenant_id = ? AND thread_id = ?", (tenant_id, thread_id)).fetchone()
            return row is not None

    def update_thread(self, tenant_id: str, thread_id: str, **fields: Any) -> None:
        allowed = {"enterprise_id", "title", "status", "result_json", "approval_payload_json", "approval_json"}
        sets, vals = [], []
        for k, v in fields.items():
            if k not in allowed:
                continue
            sets.append(f"{k} = ?")
            if k in THREAD_JSON_FIELDS and v is not None and not isinstance(v, str):
                v = json.dumps(v, ensure_ascii=False)
            vals.append(v)
        if not sets:
            return
        sets.append("updated_at = ?")
        vals.append(now_iso())
        vals.extend([tenant_id, thread_id])
        with self.connect() as conn:
            conn.execute(f"UPDATE threads SET {', '.join(sets)} WHERE tenant_id = ? AND thread_id = ?", vals)

    def get_thread(self, tenant_id: str, thread_id: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM threads WHERE tenant_id = ? AND thread_id = ?", (tenant_id, thread_id)).fetchone()
            return self._thread_row(row) if row else None

    def list_threads(self, tenant_id: str, limit: int = 20) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM threads WHERE tenant_id = ? ORDER BY created_at DESC LIMIT ?", (tenant_id, limit)
            ).fetchall()
            return [self._thread_row(r, slim=True) for r in rows]

    @staticmethod
    def _thread_row(row: sqlite3.Row, slim: bool = False) -> dict[str, Any]:
        d = dict(row)
        for k in THREAD_JSON_FIELDS:
            if d.get(k):
                try:
                    d[k] = json.loads(d[k])
                except Exception:
                    pass
        if slim:
            result = d.get("result_json") or {}
            d["summary"] = result.get("summary") if isinstance(result, dict) else None
            d["result_type"] = result.get("type") if isinstance(result, dict) else None
            for k in ("result_json", "approval_payload_json", "approval_json", "message"):
                d.pop(k, None)
        return d

    # ------------------------------------------------------------------ events & notifications
    def add_event(self, tenant_id: str, event: dict[str, Any]) -> int:
        with self.connect() as conn:
            cur = conn.execute(
                """INSERT INTO run_events(tenant_id, thread_id, type, node, subgraph, phase, label, message, data_json, ts)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    tenant_id, event.get("thread_id"), event.get("type", "info"), event.get("node"), event.get("subgraph"),
                    event.get("phase"), event.get("label"), event.get("message"),
                    json.dumps(event.get("data") or {}, ensure_ascii=False), event.get("ts") or now_iso(),
                ),
            )
            return int(cur.lastrowid)

    def list_events(self, tenant_id: str, thread_id: str, limit: int = 2000) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM run_events WHERE tenant_id = ? AND thread_id = ? ORDER BY id LIMIT ?", (tenant_id, thread_id, limit)
            ).fetchall()
            result = []
            for r in rows:
                d = dict(r)
                d["data"] = json.loads(d.pop("data_json") or "{}")
                d.pop("tenant_id", None)
                result.append(d)
            return result

    def add_notification(self, tenant_id: str, thread_id: str | None, kind: str, title: str, body: dict[str, Any] | None = None) -> int:
        with self.connect() as conn:
            cur = conn.execute(
                "INSERT INTO notifications(tenant_id, thread_id, kind, title, body_json, status, created_at) VALUES (?, ?, ?, ?, ?, 'unread', ?)",
                (tenant_id, thread_id, kind, title, json.dumps(body or {}, ensure_ascii=False), now_iso()),
            )
            return int(cur.lastrowid)

    def list_notifications(self, tenant_id: str, limit: int = 50) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM notifications WHERE tenant_id = ? ORDER BY id DESC LIMIT ?", (tenant_id, limit)
            ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["body"] = json.loads(d.pop("body_json") or "{}")
                out.append(d)
            return out

    # ------------------------------------------------------------------ submissions (idempotent writes)
    def get_submission(self, idempotency_key: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM submissions WHERE idempotency_key = ?", (idempotency_key,)).fetchone()
            if not row:
                return None
            d = dict(row)
            d["response"] = json.loads(d.pop("response_json"))
            return d

    def insert_submission(self, record: dict[str, Any]) -> None:
        with self.connect() as conn:
            conn.execute(
                """INSERT INTO submissions(idempotency_key, tenant_id, thread_id, enterprise_id, tax_period, package_checksum, request_hash, receipt_no, status, response_json, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    record["idempotency_key"], record["tenant_id"], record.get("thread_id"), record["enterprise_id"],
                    record["tax_period"], record["package_checksum"], record["request_hash"], record["receipt_no"],
                    record["status"], json.dumps(record["response"], ensure_ascii=False), record["created_at"],
                ),
            )

    # ------------------------------------------------------------------ uploaded invoices
    def save_uploaded_invoices(
        self,
        *,
        tenant_id: str,
        enterprise_id: str,
        period: str,
        batch_id: str,
        filename: str,
        uploaded_by: str,
        invoices: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """写入上传发票。同一 (租户, 企业, 期间, 发票号码, 方向) 视为同一张发票，重复上传自动跳过。"""
        ts = now_iso()
        inserted = 0
        duplicate = 0
        with self.connect() as conn:
            for inv in invoices:
                cur = conn.execute(
                    """INSERT OR IGNORE INTO uploaded_invoices
                    (tenant_id, enterprise_id, period, batch_id, invoice_no, direction, invoice_type, invoice_date,
                     counterparty, item, category, amount, rate, tax, deductible, source_file, uploaded_by, uploaded_at, raw_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        tenant_id, enterprise_id, period, batch_id, inv["invoice_no"], inv["direction"],
                        inv.get("invoice_type", ""), inv.get("invoice_date", ""), inv.get("counterparty", ""),
                        inv.get("item", ""), inv.get("category", "other"), inv["amount"], inv["rate"], inv["tax"],
                        1 if inv.get("deductible", True) else 0, filename, uploaded_by, ts,
                        json.dumps(inv.get("raw") or {}, ensure_ascii=False),
                    ),
                )
                if cur.rowcount == 1:
                    inserted += 1
                else:
                    duplicate += 1
            conn.execute(
                """INSERT INTO invoice_uploads
                (batch_id, tenant_id, enterprise_id, period, filename, uploaded_by, uploaded_at,
                 received_count, inserted_count, duplicate_count, summary_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    batch_id, tenant_id, enterprise_id, period, filename, uploaded_by, ts,
                    len(invoices), inserted, duplicate,
                    json.dumps({"note": "上传批次记录，重复发票按 (发票号码, 方向) 去重"}, ensure_ascii=False),
                ),
            )
        return {
            "batch_id": batch_id,
            "uploaded_at": ts,
            "received_count": len(invoices),
            "inserted_count": inserted,
            "duplicate_count": duplicate,
        }

    def list_invoice_uploads(self, tenant_id: str, enterprise_id: str, period: str) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                """SELECT batch_id, filename, uploaded_by, uploaded_at, received_count, inserted_count, duplicate_count
                   FROM invoice_uploads WHERE tenant_id = ? AND enterprise_id = ? AND period = ?
                   ORDER BY uploaded_at DESC, batch_id DESC""",
                (tenant_id, enterprise_id, period),
            ).fetchall()
            return [dict(r) for r in rows]

    def list_uploaded_invoices(self, tenant_id: str, enterprise_id: str, period: str) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                """SELECT invoice_no, direction, invoice_type, invoice_date, counterparty, item, category,
                          amount, rate, tax, deductible, source_file, uploaded_by, uploaded_at, batch_id
                   FROM uploaded_invoices
                   WHERE tenant_id = ? AND enterprise_id = ? AND period = ?
                   ORDER BY direction DESC, id ASC""",
                (tenant_id, enterprise_id, period),
            ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["deductible"] = bool(d["deductible"])
                out.append(d)
            return out

    def delete_uploaded_invoices(self, tenant_id: str, enterprise_id: str, period: str) -> dict[str, int]:
        with self.connect() as conn:
            cur = conn.execute(
                "DELETE FROM uploaded_invoices WHERE tenant_id = ? AND enterprise_id = ? AND period = ?",
                (tenant_id, enterprise_id, period),
            )
            deleted = int(cur.rowcount or 0)
            conn.execute(
                "DELETE FROM invoice_uploads WHERE tenant_id = ? AND enterprise_id = ? AND period = ?",
                (tenant_id, enterprise_id, period),
            )
        return {"deleted_invoices": deleted}

    @staticmethod
    def uploaded_invoices_to_data(rows: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
        """把上传发票转换成算税引擎使用的发票结构（与上游 output_invoices / input_invoices 同构）。"""
        outputs: list[dict[str, Any]] = []
        inputs: list[dict[str, Any]] = []
        for r in rows:
            base = {
                "id": r["invoice_no"],
                "invoice_no": r["invoice_no"],
                "invoice_type": r.get("invoice_type") or "",
                "invoice_date": r.get("invoice_date") or "",
                "item": r.get("item") or "",
                "category": r.get("category") or "other",
                "amount": float(r["amount"]),
                "rate": float(r["rate"]),
                "tax": float(r["tax"]),
                "source": "uploaded",
            }
            if r["direction"] == "output":
                outputs.append({**base, "counterparty": r.get("counterparty") or "未注明购买方"})
            else:
                inputs.append({**base, "seller": r.get("counterparty") or "未注明销售方", "deductible": bool(r.get("deductible", True))})
        return {"output_invoices": outputs, "input_invoices": inputs}
