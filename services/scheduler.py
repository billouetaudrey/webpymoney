"""Recurring income and expense scheduler and cashflow projection service."""

from __future__ import annotations

import calendar
import re
import sqlite3
from datetime import date, datetime, timedelta
from typing import Any

from database import is_internal_transfer_label, is_transfer_category

FREQUENCY_LABELS: dict[str, str] = {
    "weekly": "Hebdomadaire",
    "biweekly": "Bimensuel (14 j)",
    "monthly": "Mensuel",
    "bimonthly": "Bimestriel (2 mois)",
    "quarterly": "Trimestriel",
    "fourmonthly": "Quadrimestriel (4 mois)",
    "semiannual": "Semestriel (6 mois)",
    "yearly": "Annuel",
    "biennial": "Tous les 2 ans",
}

MAX_CATCHUP_OCCURRENCES = 120


_PRESET_TO_SPEC: dict[str, tuple[int, str]] = {
    "daily": (1, "day"),
    "weekly": (1, "week"),
    "biweekly": (2, "week"),
    "monthly": (1, "month"),
    "bimonthly": (2, "month"),
    "quarterly": (3, "month"),
    "fourmonthly": (4, "month"),
    "semiannual": (6, "month"),
    "yearly": (1, "year"),
    "biennial": (2, "year"),
}

_SPEC_TO_PRESET: dict[tuple[int, str], str] = {
    (1, "week"): "weekly",
    (2, "week"): "biweekly",
    (1, "month"): "monthly",
    (2, "month"): "bimonthly",
    (3, "month"): "quarterly",
    (4, "month"): "fourmonthly",
    (6, "month"): "semiannual",
    (1, "year"): "yearly",
    (2, "year"): "biennial",
}

_UNIT_ALIASES: dict[str, str] = {
    "day": "day", "days": "day", "d": "day", "j": "day", "jour": "day", "jours": "day",
    "week": "week", "weeks": "week", "w": "week", "s": "week", "sem": "week", "semaine": "week", "semaines": "week",
    "month": "month", "months": "month", "m": "month", "mois": "month",
    "year": "year", "years": "year", "y": "year", "a": "year", "an": "year", "ans": "year",
    "annee": "year", "annees": "year", "année": "year", "années": "year",
}

_CUSTOM_FREQ_RE = re.compile(r"^every:([1-9]\d{0,3}):(day|week|month|year)$")


def parse_frequency_spec(frequency: str) -> tuple[int, str]:
    """Return (interval, unit) with unit in (day, week, month, year)."""
    code = (frequency or "").strip()
    if code in _PRESET_TO_SPEC:
        return _PRESET_TO_SPEC[code]
    m = _CUSTOM_FREQ_RE.match(code)
    if m:
        return int(m.group(1)), m.group(2)
    raise ValueError(f"Fréquence inconnue : {frequency}")


def is_valid_frequency(frequency: str) -> bool:
    """Return True if frequency is a supported preset or every:N:unit code."""
    try:
        parse_frequency_spec(frequency)
        return True
    except ValueError:
        return False


def encode_frequency_spec(interval: int | str, unit: str) -> str:
    """Normalize a free (interval, unit) pair into a canonical frequency code."""
    try:
        n = int(str(interval).strip())
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Intervalle invalide : {interval}") from exc
    if n < 1 or n > 9999:
        raise ValueError(f"Intervalle hors limites (1-9999) : {n}")
    norm_unit = _UNIT_ALIASES.get((unit or "").strip().lower(), "")
    if not norm_unit:
        raise ValueError(f"Unité invalide : {unit}")
    return _SPEC_TO_PRESET.get((n, norm_unit), f"every:{n}:{norm_unit}")


def format_frequency_label(frequency: str) -> str:
    """Return a readable French label for preset or custom every:N:unit frequencies."""
    code = (frequency or "").strip()
    if code in FREQUENCY_LABELS:
        return FREQUENCY_LABELS[code]
    try:
        n, unit = parse_frequency_spec(code)
    except ValueError:
        return code
    if unit == "day":
        return "Quotidien" if n == 1 else f"Tous les {n} jours"
    if unit == "week":
        return "Hebdomadaire" if n == 1 else f"Toutes les {n} semaines"
    if unit == "month":
        return "Mensuel" if n == 1 else f"Tous les {n} mois"
    return "Annuel" if n == 1 else f"Tous les {n} ans"


def monthly_equivalent_factor(frequency: str) -> float:
    """Convert a recurring amount into its monthly equivalent."""
    try:
        n, unit = parse_frequency_spec(frequency)
    except ValueError:
        return 1.0
    if unit == "day":
        return (365.25 / 12.0) / n
    if unit == "week":
        return (52.0 / 12.0) / n
    if unit == "month":
        return 1.0 / n
    return 1.0 / (12.0 * n)


def previous_due_date(current: date, frequency: str, anchor_day: int | None = None) -> date:
    """Compute the previous due date given a frequency and optional monthly anchor day."""
    n, unit = parse_frequency_spec(frequency)
    if unit == "day":
        return current - timedelta(days=n)
    if unit == "week":
        return current - timedelta(days=7 * n)
    if unit == "month":
        return _add_months(current, -n, anchor_day)
    return _add_months(current, -12 * n, anchor_day)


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
    """Compute the next due date given a preset or every:N:unit frequency."""
    n, unit = parse_frequency_spec(frequency)
    if unit == "day":
        return current + timedelta(days=n)
    if unit == "week":
        return current + timedelta(days=7 * n)
    if unit == "month":
        return _add_months(current, n, anchor_day)
    return _add_months(current, 12 * n, anchor_day)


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
                or f"Mensualité ({format_frequency_label(rule['frequency'])})"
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
                        "frequency_label": format_frequency_label(rule["frequency"]),
                        "auto_create": bool(rule["auto_create"]),
                    }
                )
            due = advance_due_date(due, rule["frequency"], anchor_day)
            steps += 1

    occurrences.sort(key=lambda item: (item["date"], item["payee"].lower()))
    return occurrences
