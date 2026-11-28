"""db.py — SQLite-хранилище учебного проекта «Клевер Маркет».

Одна база держит: импортированные дела/заказы/историю, прогоны анализа,
диалог, решения менеджера, учебные разрешения и журнал.
Секреты в базу не пишутся нигде.
"""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timezone

DEFAULT_DB_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "data", "runtime", "returns_dispatcher.db"
)

# Статусы дела (машина состояний описана в agent-spec.md)
STATUSES = {
    "OPEN": "поступило, ждёт анализа",
    "ANALYZED": "карточка готова, ждёт решения менеджера",
    "WAIT_CLIENT": "клиенту отправлены вопросы, ждём ответ",
    "CLOSED_APPROVED": "возврат подтверждён менеджером",
    "CLOSED_DENIED": "в возврате отказано менеджером",
    "CLOSED_DUPLICATE": "закрыто как повторное обращение",
}

ROUTES = (
    "RECOMMEND_APPROVE",
    "RECOMMEND_DENY",
    "NEED_MORE_INFORMATION",
    "MANUAL_REVIEW",
    "DUPLICATE_OR_PROCESSED",
)


def db_path() -> str:
    return os.getenv("RETURNS_DB_PATH", DEFAULT_DB_PATH)


def connect() -> sqlite3.Connection:
    path = db_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS cases (
            case_id      TEXT PRIMARY KEY,
            status       TEXT NOT NULL DEFAULT 'OPEN',
            opened_at    TEXT NOT NULL,
            channel      TEXT,
            sender_name  TEXT,
            order_number TEXT,
            subject      TEXT,
            letter       TEXT,
            created_at   TEXT NOT NULL,
            updated_at   TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS orders (
            order_number TEXT PRIMARY KEY,
            customer_name TEXT,
            created_at   TEXT,
            delivered_at TEXT,
            status       TEXT,
            delivery_city TEXT,
            items_json   TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS history (
            record_id    TEXT PRIMARY KEY,
            order_number TEXT,
            opened_at    TEXT,
            closed_at    TEXT,
            status       TEXT,
            reason_code  TEXT,
            summary      TEXT,
            authorization_reference TEXT
        );

        CREATE TABLE IF NOT EXISTS analysis_runs (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            case_id        TEXT NOT NULL REFERENCES cases(case_id),
            run_no         INTEGER NOT NULL,
            created_at     TEXT NOT NULL,
            route_proposed TEXT,
            route_validated TEXT,
            card_json      TEXT NOT NULL,
            model_name     TEXT,
            latency_ms     INTEGER,
            fallback       INTEGER NOT NULL DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS messages (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            case_id    TEXT NOT NULL REFERENCES cases(case_id),
            role       TEXT NOT NULL,  -- client_letter | question_sent | client_reply | outcome | manager_note
            visibility TEXT NOT NULL DEFAULT 'both',  -- both | client | manager
            body       TEXT NOT NULL,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS decisions (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            case_id     TEXT NOT NULL REFERENCES cases(case_id),
            manager     TEXT NOT NULL DEFAULT 'manager',
            action      TEXT NOT NULL,      -- confirm | override
            chosen_route TEXT NOT NULL,
            note        TEXT,
            draft_sent  TEXT,
            ra_reference TEXT,
            created_at  TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS authorizations (
            ra_reference TEXT PRIMARY KEY,
            case_id      TEXT NOT NULL REFERENCES cases(case_id),
            order_number TEXT NOT NULL,
            created_by   TEXT NOT NULL DEFAULT 'manager',
            created_at   TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS journal (
            id      INTEGER PRIMARY KEY AUTOINCREMENT,
            ts      TEXT NOT NULL,
            event   TEXT NOT NULL,
            case_id TEXT,
            details TEXT NOT NULL
        );
        """
    )
    conn.commit()


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# --------------------------------------------------------------------------
# Импорт и сброс стартовых данных
# --------------------------------------------------------------------------

def import_starter(conn: sqlite3.Connection, starter_dir: str) -> dict:
    """Полный сброс runtime-таблиц и повторный импорт стартовых JSON."""
    with open(os.path.join(starter_dir, "data", "orders.json"), encoding="utf-8") as f:
        orders = json.load(f)["orders"]
    with open(os.path.join(starter_dir, "data", "open-cases.json"), encoding="utf-8") as f:
        cases = json.load(f)["cases"]
    with open(os.path.join(starter_dir, "data", "return-history.json"), encoding="utf-8") as f:
        history = json.load(f)["history"]

    cur = conn.cursor()
    cur.executescript(
        """
        DELETE FROM authorizations; DELETE FROM decisions; DELETE FROM messages;
        DELETE FROM analysis_runs; DELETE FROM journal;
        DELETE FROM cases; DELETE FROM orders; DELETE FROM history;
        """
    )
    for o in orders:
        cur.execute(
            "INSERT INTO orders VALUES (?,?,?,?,?,?,?)",
            (
                o["order_number"], o["customer_name"], o["created_at"], o["delivered_at"],
                o["status"], o["delivery_city"], json.dumps(o["items"], ensure_ascii=False),
            ),
        )
    for h in history:
        cur.execute(
            "INSERT INTO history VALUES (?,?,?,?,?,?,?,?)",
            (
                h["record_id"], h["order_number"], h["opened_at"], h["closed_at"],
                h["status"], h["reason_code"], h["summary"], h.get("authorization_reference"),
            ),
        )
    now = utcnow()
    for c in cases:
        cur.execute(
            "INSERT INTO cases VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                c["case_id"], "OPEN", c["opened_at"], c["channel"], c["sender_name"],
                c["order_number"], c["subject"], c["letter"], now, now,
            ),
        )
    conn.commit()
    return {"cases": len(cases), "orders": len(orders), "history": len(history)}


# --------------------------------------------------------------------------
# Чтение
# --------------------------------------------------------------------------

def get_case(conn: sqlite3.Connection, case_id: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM cases WHERE case_id = ?", (case_id,)).fetchone()


def get_order(conn: sqlite3.Connection, order_number: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM orders WHERE order_number = ?", (order_number,)).fetchone()


def get_history_for_order(conn: sqlite3.Connection, order_number: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM history WHERE order_number = ? ORDER BY opened_at", (order_number,)
    ).fetchall()


def list_cases(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM cases ORDER BY case_id").fetchall()


def latest_analysis(conn: sqlite3.Connection, case_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM analysis_runs WHERE case_id = ? ORDER BY run_no DESC LIMIT 1", (case_id,)
    ).fetchone()


def list_messages(conn: sqlite3.Connection, case_id: str, contour: str) -> list[sqlite3.Row]:
    """Клиентский контур видит только сообщения с видимостью both/client."""
    if contour == "client":
        return conn.execute(
            "SELECT * FROM messages WHERE case_id = ? AND visibility IN ('both','client')"
            " ORDER BY id",
            (case_id,),
        ).fetchall()
    return conn.execute(
        "SELECT * FROM messages WHERE case_id = ? ORDER BY id", (case_id,)
    ).fetchall()


def last_decision(conn: sqlite3.Connection, case_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM decisions WHERE case_id = ? ORDER BY id DESC LIMIT 1", (case_id,)
    ).fetchone()


def add_message(
    conn: sqlite3.Connection, case_id: str, role: str, body: str, visibility: str = "both"
) -> None:
    conn.execute(
        "INSERT INTO messages (case_id, role, visibility, body, created_at) VALUES (?,?,?,?,?)",
        (case_id, role, visibility, body, utcnow()),
    )
    conn.commit()


def journal_add(conn: sqlite3.Connection, event: str, case_id: str | None, details: dict) -> None:
    conn.execute(
        "INSERT INTO journal (ts, event, case_id, details) VALUES (?,?,?,?)",
        (utcnow(), event, case_id, json.dumps(details, ensure_ascii=False)),
    )
    conn.commit()
