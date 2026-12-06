"""Recurring income and expense scheduler and cashflow projection service."""

from __future__ import annotations

import calendar
import sqlite3
from datetime import date, datetime, timedelta
from typing import Any

from database import is_internal_transfer_label, is_transfer_category

FREQUENCY_LABELS: dict[str, str] = {
    "weekly": "Hebdomadaire",
    "biweekly": "Bimensuel (14 j)",
    "monthly": "Mensuel",
    "quarterly": "Trimestriel",
    "yearly": "Annuel",
    "biennial": "Tous les 2 ans",
}

MAX_CATCHUP_OCCURRENCES = 120


def parse_iso_date(value: str | date) -> date:
    """Parse a YYYY-MM-DD string or return a date instance directly."""
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if isinstance(value, datetime):
        return value.date()
    return datetime.strptime(str(value).strip(), "%Y-%m-%d").date()


def _add_months(base: date, months: int, anchor_day: int | None = None) -> date:
    """Advance a date by `months` months while preserving anchor_day clamped to month length."""
    target_day = anchor_day if anchor_day and anchor_day >= 1 else base.day
    total_months = (base.year * 12 + (base.month - 1)) + months
    year = total_months // 12
    month = (total_months % 12) + 1
    max_day = calendar.monthrange(year, month)[1]
    return date(year, month, min(target_day, max_day))


def advance_due_date(current: date, frequency: str, anchor_day: int | None = None) -> date:
    """Compute the next due date given a frequency and optional monthly anchor day."""
    if frequency == "weekly":
        return current + timedelta(days=7)
    if frequency == "biweekly":
        return current + timedelta(days=14)
    if frequency == "monthly":
        return _add_months(current, 1, anchor_day)
    if frequency == "quarterly":
        return _add_months(current, 3, anchor_day)
    if frequency == "yearly":
        return _add_months(current, 12, anchor_day)
    if frequency == "biennial":
        return _add_months(current, 24, anchor_day)
    raise ValueError(f"Fréquence inconnue : {frequency}")


def process_due_recurring(
    conn: sqlite3.Connection,
    as_of: date | None = None,
    only_auto: bool = True,
    recurring_id: int | None = None,
) -> list[dict[str, Any]]:
    """Generate real transactions for all due recurring schedules up to `as_of`."""
    cutoff = as_of or date.today()
    clauses = ["r.is_active = 1", "r.next_due_date <= ?"]
    params: list[Any] = [cutoff.isoformat()]

    if only_auto:
        clauses.append("r.auto_create = 1")
    if recurring_id is not None:
        clauses.append("r.id = ?")
        params.append(recurring_id)

    sql = f"""
        SELECT r.*
        FROM recurring_transactions r
        JOIN accounts a ON a.id = r.account_id
        WHERE {' AND '.join(clauses)} AND a.is_archived = 0
        ORDER BY r.next_due_date ASC, r.id ASC
    """
    rules = conn.execute(sql, params).fetchall()

    created: list[dict[str, Any]] = []
    for rule in rules:
        due = parse_iso_date(rule["next_due_date"])
        end_dt = parse_iso_date(rule["end_date"]) if rule["end_date"] else None
        anchor_day = rule["day_of_month"] or parse_iso_date(rule["start_date"]).day
        last_generated = rule["last_generated_date"]
        steps = 0

        while due <= cutoff and steps < MAX_CATCHUP_OCCURRENCES:
            if end_dt is not None and due > end_dt:
                break

            due_str = due.isoformat()
            resolved_memo = (
                rule["memo"]
                or f"Mensualité ({FREQUENCY_LABELS.get(rule['frequency'], rule['frequency'])})"
            )
            rec_transfer_group = rule["transfer_group_id"] if "transfer_group_id" in rule.keys() else None
            if rec_transfer_group:
                tx_source = "transfer"
                tx_transfer_group_id = f"rec_{rec_transfer_group}_{due_str}"
                tx_is_transfer = 1
            else:
                tx_source = "recurring"
                tx_transfer_group_id = None
                tx_is_transfer = 1 if (
                    is_transfer_category(conn, rule["category_id"], payee=rule["payee"], memo=resolved_memo)
                    or is_internal_transfer_label(rule["payee"], resolved_memo)
                ) else 0
            cursor = conn.execute(
                """
                INSERT OR IGNORE INTO transactions (
                    account_id, category_id, recurring_id, transfer_group_id, date, payee, memo, amount, source, is_reconciled, is_transfer
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
                """,
                (
                    rule["account_id"],
                    rule["category_id"],
                    rule["id"],
                    tx_transfer_group_id,
                    due_str,
                    rule["payee"],
                    resolved_memo,
                    round(float(rule["amount"]), 2),
                    tx_source,
                    tx_is_transfer,
                ),
            )
            if cursor.rowcount > 0:
                created.append(
                    {
                        "recurring_id": rule["id"],
                        "account_id": rule["account_id"],
                        "date": due_str,
                        "payee": rule["payee"],
                        "amount": round(float(rule["amount"]), 2),
                    }
                )
            last_generated = due_str
            due = advance_due_date(due, rule["frequency"], anchor_day)
            steps += 1

        still_active = 1
        if end_dt is not None and due > end_dt:
            still_active = 0

        conn.execute(
            """
            UPDATE recurring_transactions
            SET next_due_date = ?, last_generated_date = ?, is_active = ?
            WHERE id = ?
            """,
            (due.isoformat(), last_generated, still_active, rule["id"]),
        )

    return created


def get_upcoming_occurrences(
    conn: sqlite3.Connection,
    start_date: date,
    end_date: date,
    account_id: int | None = None,
) -> list[dict[str, Any]]:
    """Project upcoming scheduled occurrences between `start_date` and `end_date` inclusive."""
    clauses = ["r.is_active = 1", "a.is_archived = 0"]
    params: list[Any] = []
    if account_id is not None:
        clauses.append("r.account_id = ?")
        params.append(account_id)

    rows = conn.execute(
        f"""
        SELECT
            r.*,
            a.name AS account_name,
            a.currency AS account_currency,
            c.name AS category_name,
            c.color AS category_color,
            c.icon AS category_icon
        FROM recurring_transactions r
        JOIN accounts a ON a.id = r.account_id
        LEFT JOIN categories c ON c.id = r.category_id
        WHERE {' AND '.join(clauses)}
        ORDER BY r.next_due_date ASC
        """,
        params,
    ).fetchall()

    occurrences: list[dict[str, Any]] = []
    for rule in rows:
        due = parse_iso_date(rule["next_due_date"])
        end_dt = parse_iso_date(rule["end_date"]) if rule["end_date"] else None
        anchor_day = rule["day_of_month"] or parse_iso_date(rule["start_date"]).day
        steps = 0

        while due <= end_date and steps < 2000:
            if end_dt is not None and due > end_dt:
                break
            if due >= start_date:
                occurrences.append(
                    {
                        "recurring_id": rule["id"],
                        "account_id": rule["account_id"],
                        "account_name": rule["account_name"],
                        "currency": rule["account_currency"],
                        "category_id": rule["category_id"],
                        "category_name": rule["category_name"] or "Non catégorisé",
                        "category_color": rule["category_color"] or "#6c757d",
                        "category_icon": rule["category_icon"] or "bi-tag",
                        "date": due.isoformat(),
                        "payee": rule["payee"],
                        "memo": rule["memo"],
                        "amount": round(float(rule["amount"]), 2),
                        "frequency": rule["frequency"],
                        "frequency_label": FREQUENCY_LABELS.get(rule["frequency"], rule["frequency"]),
                        "auto_create": bool(rule["auto_create"]),
                    }
                )
            due = advance_due_date(due, rule["frequency"], anchor_day)
            steps += 1

    occurrences.sort(key=lambda item: (item["date"], item["payee"].lower()))
    return occurrences
