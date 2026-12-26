"""Undo history and item restoration helpers for WebPyMoney."""

from __future__ import annotations

import json
import sqlite3
from typing import Any


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def record_undo_action(
    conn: sqlite3.Connection,
    *,
    action_type: str,
    entity_type: str,
    summary: str,
    payload: dict[str, Any],
    keep_last: int = 40,
) -> int:
    """Persist an undoable action snapshot and trim older history entries."""
    cur = conn.execute(
        """
        INSERT INTO action_history (action_type, entity_type, summary, payload_json, is_undone)
        VALUES (?, ?, ?, ?, 0)
        """,
        (action_type, entity_type, summary, json.dumps(payload, default=str)),
    )
    log_id = int(cur.lastrowid)
    conn.execute(
        """
        DELETE FROM action_history
        WHERE id NOT IN (
            SELECT id FROM action_history ORDER BY id DESC LIMIT ?
        )
        """,
        (max(10, int(keep_last)),),
    )
    return log_id


def list_undo_actions(conn: sqlite3.Connection, limit: int = 25) -> list[dict[str, Any]]:
    """Return recent non-undone actions ordered newest first."""
    try:
        rows = conn.execute(
            """
            SELECT id, action_type, entity_type, summary, created_at
            FROM action_history
            WHERE is_undone = 0
            ORDER BY id DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]
    except sqlite3.OperationalError:
        return []


def _restore_transaction_row(conn: sqlite3.Connection, row_data: dict[str, Any]) -> None:
    valid_cols = _table_columns(conn, "transactions")
    clean = {k: v for k, v in row_data.items() if k in valid_cols}
    acc_id = clean.get("account_id")
    if not acc_id or not conn.execute("SELECT 1 FROM accounts WHERE id = ?", (acc_id,)).fetchone():
        raise ValueError("Le compte associé à cette opération n'existe plus.")
    if clean.get("category_id") is not None:
        if not conn.execute("SELECT 1 FROM categories WHERE id = ?", (clean["category_id"],)).fetchone():
            clean["category_id"] = None
    if clean.get("recurring_id") is not None:
        if not conn.execute("SELECT 1 FROM recurring_transactions WHERE id = ?", (clean["recurring_id"],)).fetchone():
            clean["recurring_id"] = None
    if clean.get("pending_recurring_id") is not None:
        if not conn.execute("SELECT 1 FROM recurring_transactions WHERE id = ?", (clean["pending_recurring_id"],)).fetchone():
            clean["pending_recurring_id"] = None

    cols = list(clean.keys())
    placeholders = ", ".join("?" for _ in cols)
    col_sql = ", ".join(cols)
    conn.execute(
        f"INSERT OR REPLACE INTO transactions ({col_sql}) VALUES ({placeholders})",
        [clean[c] for c in cols],
    )


def _restore_recurring_row(conn: sqlite3.Connection, row_data: dict[str, Any]) -> None:
    valid_cols = _table_columns(conn, "recurring_transactions")
    clean = {k: v for k, v in row_data.items() if k in valid_cols}
    acc_id = clean.get("account_id")
    if not acc_id or not conn.execute("SELECT 1 FROM accounts WHERE id = ?", (acc_id,)).fetchone():
        raise ValueError("Le compte associé à cette mensualité n'existe plus.")
    if clean.get("category_id") is not None:
        if not conn.execute("SELECT 1 FROM categories WHERE id = ?", (clean["category_id"],)).fetchone():
            clean["category_id"] = None

    cols = list(clean.keys())
    placeholders = ", ".join("?" for _ in cols)
    col_sql = ", ".join(cols)
    conn.execute(
        f"INSERT OR REPLACE INTO recurring_transactions ({col_sql}) VALUES ({placeholders})",
        [clean[c] for c in cols],
    )


def execute_undo(conn: sqlite3.Connection, log_id: int) -> tuple[bool, str]:
    """Revert a recorded action and mark its log row as undone."""
    entry = conn.execute(
        "SELECT * FROM action_history WHERE id = ?",
        (log_id,),
    ).fetchone()
    if not entry:
        return False, "Action introuvable dans l'historique."
    if int(entry["is_undone"] or 0) == 1:
        return False, "Cette action a déjà été annulée."

    action_type = str(entry["action_type"])
    summary = str(entry["summary"])
    payload = json.loads(entry["payload_json"] or "{}")

    if action_type == "delete_transactions":
        rows = payload.get("rows") or []
        if not rows:
            return False, "Aucune donnée à restaurer."
        for r in rows:
            _restore_transaction_row(conn, r)

    elif action_type == "update_transaction":
        row = payload.get("row")
        if not row:
            return False, "Aucune donnée antérieure disponible."
        _restore_transaction_row(conn, row)

    elif action_type == "delete_recurring":
        rows = payload.get("rows") or []
        if not rows:
            return False, "Aucune mensualité à restaurer."
        for r in rows:
            _restore_recurring_row(conn, r)

    elif action_type == "update_recurring":
        row = payload.get("row")
        if not row:
            return False, "Aucune donnée antérieure disponible."
        _restore_recurring_row(conn, row)

    elif action_type == "skip_recurring":
        rows = payload.get("rows") or []
        if not rows:
            return False, "Aucune échéance à restaurer."
        for r in rows:
            conn.execute(
                """
                UPDATE recurring_transactions
                SET next_due_date = ?, is_active = ?
                WHERE id = ?
                """,
                (r["next_due_date"], int(r.get("is_active", 1)), int(r["id"])),
            )

    elif action_type == "trigger_recurring":
        tx_ids = [int(x) for x in (payload.get("created_tx_ids") or [])]
        if tx_ids:
            ph = ", ".join("?" for _ in tx_ids)
            conn.execute(f"DELETE FROM transactions WHERE id IN ({ph})", tx_ids)
        for r in payload.get("rules") or []:
            conn.execute(
                """
                UPDATE recurring_transactions
                SET next_due_date = ?, last_generated_date = ?, is_active = ?
                WHERE id = ?
                """,
                (
                    r["next_due_date"],
                    r.get("last_generated_date"),
                    int(r.get("is_active", 1)),
                    int(r["id"]),
                ),
            )
    else:
        return False, f"Type d'action non pris en charge : {action_type}"

    conn.execute("UPDATE action_history SET is_undone = 1 WHERE id = ?", (log_id,))
    return True, f"Action annulée : {summary}"
