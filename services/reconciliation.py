"""Shared transaction reconciliation, recurring-rule matching, and manual merge helpers."""

from __future__ import annotations

import calendar
import difflib
import sqlite3
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

from database import (
    get_accounts_with_balances,
    get_app_setting,
    is_internal_transfer_label,
    is_transfer_category,
    match_category_by_text,
)
from services.scheduler import advance_due_date, parse_iso_date, previous_due_date

DEFAULT_RECURRING_DEVIATION_PCT = 25.0
DEFAULT_RECURRING_DEVIATION_ABS = 20.0


def get_recurring_deviation_thresholds(conn: sqlite3.Connection) -> tuple[float, float]:
    """Return configurable (pct_threshold, abs_threshold) for recurring amount deviation guards."""
    raw_pct = get_app_setting(conn, "recurring_deviation_pct", DEFAULT_RECURRING_DEVIATION_PCT)
    raw_abs = get_app_setting(conn, "recurring_deviation_abs", DEFAULT_RECURRING_DEVIATION_ABS)
    try:
        pct = max(0.0, float(raw_pct))
    except (TypeError, ValueError):
        pct = DEFAULT_RECURRING_DEVIATION_PCT
    try:
        abs_val = max(0.0, float(raw_abs))
    except (TypeError, ValueError):
        abs_val = DEFAULT_RECURRING_DEVIATION_ABS
    return pct, abs_val


def evaluate_recurring_amount_deviation(
    tx_amount: float,
    rule_amount: float,
    pct_threshold: float = DEFAULT_RECURRING_DEVIATION_PCT,
    abs_threshold: float = DEFAULT_RECURRING_DEVIATION_ABS,
) -> dict[str, Any]:
    """Evaluate amount deviation between a transaction and a recurring rule."""
    tx_val = float(tx_amount)
    rule_val = float(rule_amount)
    abs_tx = abs(tx_val)
    abs_rule = abs(rule_val)
    sign_mismatch = (tx_val >= 0) != (rule_val >= 0)
    abs_diff = abs(abs_tx - abs_rule)
    if abs_rule > 0.005:
        pct_diff = (abs_diff / abs_rule) * 100.0
    else:
        pct_diff = 100.0 if abs_diff > 0.005 else 0.0

    if sign_mismatch:
        has_deviation = True
    elif abs_threshold <= 0.0 and pct_threshold <= 0.0:
        has_deviation = abs_diff > 0.005
    else:
        has_deviation = abs_diff > abs_threshold and pct_diff > pct_threshold

    return {
        "has_deviation": has_deviation,
        "sign_mismatch": sign_mismatch,
        "tx_amount": round(tx_val, 2),
        "rule_amount": round(rule_val, 2),
        "diff_amount": round(abs_tx - abs_rule, 2),
        "abs_diff": round(abs_diff, 2),
        "pct_diff": round(pct_diff, 1),
    }


def find_candidate_recurring_for_pending(
    conn: sqlite3.Connection,
    account_id: int,
    tx_date_str: str,
    amount: float,
    payee: str = "",
    memo: str = "",
    pending_recurring_id: int | None = None,
) -> tuple[sqlite3.Row | None, dict[str, Any] | None]:
    """Find a pre-linked or candidate recurring rule for a pending/upcoming transaction and its deviation."""
    pct_thresh, abs_thresh = get_recurring_deviation_thresholds(conn)

    if pending_recurring_id is not None:
        rule = conn.execute(
            """
            SELECT id, category_id, payee, memo, amount, frequency, day_of_month,
                   start_date, end_date, next_due_date
            FROM recurring_transactions
            WHERE id = ?
            """,
            (pending_recurring_id,),
        ).fetchone()
        if rule is not None:
            dev = evaluate_recurring_amount_deviation(
                amount, float(rule["amount"]), pct_thresh, abs_thresh
            )
            return rule, dev

    sign_clause = "amount >= 0" if float(amount) >= 0 else "amount < 0"
    rows = conn.execute(
        f"""
        SELECT id, category_id, payee, memo, amount, frequency, day_of_month,
               start_date, end_date, next_due_date,
               ABS(julianday(next_due_date) - julianday(?)) AS day_gap
        FROM recurring_transactions
        WHERE account_id = ?
          AND is_active = 1
          AND {sign_clause}
        ORDER BY day_gap ASC, id ASC
        """,
        (tx_date_str, account_id),
    ).fetchall()

    best_score = -1.0
    best_rule: sqlite3.Row | None = None
    for r in rows:
        sim = _payee_similarity(payee, memo, r["payee"])
        if sim < 0.72:
            continue
        day_gap = float(r["day_gap"] or 0.0)
        if day_gap > 35.0:
            continue
        score = sim * 2.0 - day_gap * 0.02
        if score > best_score:
            best_score = score
            best_rule = r

    if best_rule is None:
        return None, None

    dev = evaluate_recurring_amount_deviation(
        amount, float(best_rule["amount"]), pct_thresh, abs_thresh
    )
    return best_rule, dev


@dataclass
class BankTxOutcome:
    """Result of processing a single imported bank transaction."""

    action: str  # 'imported' | 'reconciled' | 'skipped'
    advanced_recurring: bool = False
    is_reconciled: bool = False
    recurring_id: int | None = None
    recurring_payee: str | None = None


def _build_merged_memo(
    primary_memo: str,
    secondary_memo: str,
    extra_label: str = "",
    chosen_payee: str = "",
) -> str:
    """Combine distinct non-empty memo strings cleanly without duplicating the payee."""
    parts: list[str] = []
    seen_lower: set[str] = set()
    chosen_norm = (chosen_payee or "").strip().lower()

    for raw in (primary_memo, secondary_memo, extra_label):
        text = (raw or "").strip()
        if not text:
            continue
        norm = text.lower()
        if norm == chosen_norm:
            continue
        if norm in seen_lower:
            continue
        # Skip if strictly equal or already contained verbatim inside an existing part
        if any(norm in existing for existing in seen_lower):
            continue
        seen_lower.add(norm)
        parts.append(text)

    return " | ".join(parts)


def _advance_recurring_rule(
    conn: sqlite3.Connection,
    rule: sqlite3.Row,
    settled_date_str: str,
) -> None:
    """Advance an active recurring rule to its next scheduled occurrence."""
    due_dt = parse_iso_date(rule["next_due_date"])
    anchor_day = rule["day_of_month"] or parse_iso_date(rule["start_date"]).day
    next_due = advance_due_date(due_dt, rule["frequency"], anchor_day)
    end_dt = parse_iso_date(rule["end_date"]) if rule["end_date"] else None
    still_active = 0 if (end_dt is not None and next_due > end_dt) else 1
    conn.execute(
        """
        UPDATE recurring_transactions
        SET next_due_date = ?, last_generated_date = ?, is_active = ?
        WHERE id = ?
        """,
        (next_due.isoformat(), settled_date_str, still_active, rule["id"]),
    )


def rewind_recurring_rule_if_last(
    conn: sqlite3.Connection,
    recurring_id: int | None,
    tx_date_str: str,
) -> None:
    """Rewind a recurring rule by one period if tx_date_str was its last reconciled occurrence."""
    if not recurring_id:
        return
    rule = conn.execute(
        """
        SELECT id, frequency, day_of_month, start_date, next_due_date, last_generated_date
        FROM recurring_transactions
        WHERE id = ?
        """,
        (recurring_id,),
    ).fetchone()
    if not rule:
        return
    if str(rule["last_generated_date"] or "") != str(tx_date_str or "")[:10]:
        return

    due_dt = parse_iso_date(rule["next_due_date"])
    freq = rule["frequency"]
    anchor = rule["day_of_month"] or parse_iso_date(rule["start_date"]).day
    prev_due = previous_due_date(due_dt, freq, anchor)

    prev_tx = conn.execute(
        """
        SELECT MAX(date) AS max_d
        FROM transactions
        WHERE recurring_id = ? AND date < ?
        """,
        (recurring_id, str(tx_date_str)[:10]),
    ).fetchone()
    prev_gen = prev_tx["max_d"] if (prev_tx and prev_tx["max_d"]) else None

    conn.execute(
        """
        UPDATE recurring_transactions
        SET next_due_date = ?, last_generated_date = ?, is_active = 1
        WHERE id = ?
        """,
        (prev_due.isoformat(), prev_gen, recurring_id),
    )


def _payee_similarity(bank_payee: str, bank_memo: str, rule_payee: str) -> float:
    """Compute normalized similarity [0..1] between bank labels and a recurring rule payee."""
    rp = (rule_payee or "").strip().lower()
    if not rp:
        return 0.0
    bp = (bank_payee or "").strip().lower()
    bm = (bank_memo or "").strip().lower()
    haystack = f"{bp} {bm}".strip()
    if len(rp) >= 3 and rp in haystack:
        return 0.92
    sim_p = difflib.SequenceMatcher(None, bp, rp).ratio() if bp else 0.0
    sim_m = difflib.SequenceMatcher(None, bm, rp).ratio() if bm else 0.0
    return max(sim_p, sim_m)


def _find_matching_recurring_rule(
    conn: sqlite3.Connection,
    account_id: int,
    tx_date_str: str,
    amount: float,
    payee: str = "",
    memo: str = "",
) -> sqlite3.Row | None:
    """Find the best coherent active recurring rule (exact amount +/-10d, or strong payee + close amount +/-8d)."""
    exact_rows = conn.execute(
        """
        SELECT id, category_id, payee, memo, amount, frequency, day_of_month,
               start_date, end_date, next_due_date,
               ABS(julianday(next_due_date) - julianday(?)) AS day_gap
        FROM recurring_transactions
        WHERE account_id = ?
          AND is_active = 1
          AND ABS(amount - ?) < 0.005
          AND ABS(julianday(next_due_date) - julianday(?)) <= 10
        ORDER BY day_gap ASC, id ASC
        """,
        (tx_date_str, account_id, amount, tx_date_str),
    ).fetchall()

    if exact_rows:
        best_row = max(
            exact_rows,
            key=lambda r: (
                _payee_similarity(payee, memo, r["payee"]) * 2.0 - float(r["day_gap"]) * 0.1,
                -int(r["id"]),
            ),
        )
        return best_row

    # Fallback: coherent payee match with close amount (e.g. variable utility/telecom direct debit)
    sign_clause = "amount >= 0" if amount >= 0 else "amount < 0"
    approx_rows = conn.execute(
        f"""
        SELECT id, category_id, payee, memo, amount, frequency, day_of_month,
               start_date, end_date, next_due_date,
               ABS(julianday(next_due_date) - julianday(?)) AS day_gap
        FROM recurring_transactions
        WHERE account_id = ?
          AND is_active = 1
          AND {sign_clause}
          AND ABS(julianday(next_due_date) - julianday(?)) <= 8
        ORDER BY day_gap ASC, id ASC
        """,
        (tx_date_str, account_id, tx_date_str),
    ).fetchall()

    coherent: list[tuple[float, sqlite3.Row]] = []
    for r in approx_rows:
        r_amt = float(r["amount"])
        tolerance = max(5.0, abs(r_amt) * 0.15)
        if abs(r_amt - amount) > tolerance:
            continue
        sim = _payee_similarity(payee, memo, r["payee"])
        if sim >= 0.72:
            coherent.append((sim - float(r["day_gap"]) * 0.05, r))

    if len(coherent) == 1:
        return coherent[0][1]
    return None


def _is_bank_tx_transfer(
    conn: sqlite3.Connection,
    category_id: int | None,
    payee: str,
    memo: str,
    source: str = "",
) -> int:
    """Return 1 when a transaction belongs to internal transfer/savings rules or labels."""
    if source == "transfer":
        return 1
    if is_transfer_category(conn, category_id, payee=payee, memo=memo):
        return 1
    if is_internal_transfer_label(payee, memo):
        return 1
    return 0


def process_imported_bank_transaction(
    conn: sqlite3.Connection,
    *,
    account_id: int,
    tx_date_str: str,
    amount: float,
    payee: str,
    memo: str,
    fitid: str,
    source: str,
    is_coming: bool = False,
    smart_reconcile: bool = True,
    default_reconciled: int = 1,
) -> BankTxOutcome:
    """Import a bank transaction with pending reconciliation and recurring-rule matching."""
    clean_payee = (payee or "").strip() or "Opération bancaire"
    clean_memo = (memo or "").strip()
    clean_fitid = (fitid or "").strip()

    if is_coming:
        pending_fitid = (
            clean_fitid if clean_fitid.startswith("pending_") else f"pending_{clean_fitid}"
        )
        settled_fitid = (
            clean_fitid[len("pending_"):]
            if clean_fitid.startswith("pending_")
            else clean_fitid
        )
        existing_fitid = conn.execute(
            """
            SELECT id FROM transactions
            WHERE account_id = ? AND fitid IN (?, ?)
            LIMIT 1
            """,
            (account_id, pending_fitid, settled_fitid),
        ).fetchone()
        if existing_fitid:
            return BankTxOutcome("skipped")

        if smart_reconcile:
            pending_cands = conn.execute(
                """
                SELECT id, payee, memo, category_id, recurring_id
                FROM transactions
                WHERE account_id = ?
                  AND is_reconciled = 0
                  AND (fitid IS NULL OR fitid = '')
                  AND ABS(amount - ?) < 0.005
                  AND ABS(julianday(date) - julianday(?)) <= 10
                """,
                (account_id, amount, tx_date_str),
            ).fetchall()
            if len(pending_cands) == 1:
                cand = pending_cands[0]
                kept_payee = (cand["payee"] or "").strip() or clean_payee
                fallback_cat = match_category_by_text(conn, kept_payee, clean_memo or clean_payee, amount)
                final_cat = cand["category_id"] if cand["category_id"] is not None else fallback_cat
                final_memo = clean_memo or (clean_payee if clean_payee != kept_payee else (cand["memo"] or ""))
                conn.execute(
                    """
                    UPDATE transactions
                    SET fitid = ?, date = ?, memo = ?, payee = ?, category_id = ?, is_reconciled = 0
                    WHERE id = ?
                    """,
                    (pending_fitid, tx_date_str, final_memo, kept_payee, final_cat, cand["id"]),
                )
                return BankTxOutcome("skipped")

        category_id = match_category_by_text(conn, clean_payee, clean_memo, amount)
        tx_is_transfer = _is_bank_tx_transfer(conn, category_id, clean_payee, clean_memo, source=source)
        cursor = conn.execute(
            """
            INSERT OR IGNORE INTO transactions (
                account_id, category_id, date, payee, memo, amount, fitid, source, is_reconciled, is_transfer
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
            """,
            (account_id, category_id, tx_date_str, clean_payee, clean_memo, amount, pending_fitid, source, tx_is_transfer),
        )
        return BankTxOutcome("imported" if cursor.rowcount > 0 else "skipped")

    # Settled bank transaction
    already_exists = conn.execute(
        "SELECT id FROM transactions WHERE account_id = ? AND fitid = ? LIMIT 1",
        (account_id, clean_fitid),
    ).fetchone()
    if already_exists:
        return BankTxOutcome("skipped")

    if smart_reconcile:
        # 1) Match an existing unreconciled pending transaction (manual, recurring, or Woob pending_)
        candidates = conn.execute(
            """
            SELECT id, date, payee, memo, amount, category_id, fitid, source, recurring_id, pending_recurring_id
            FROM transactions
            WHERE account_id = ?
              AND is_reconciled = 0
              AND (fitid IS NULL OR fitid = '' OR fitid LIKE 'pending_%')
              AND ABS(amount - ?) < 0.005
              AND ABS(julianday(date) - julianday(?)) <= 10
            """,
            (account_id, amount, tx_date_str),
        ).fetchall()

        if len(candidates) == 1:
            cand = candidates[0]
            cand_fitid = str(cand["fitid"] or "")
            is_woob_pending = cand_fitid.startswith("pending_")
            cand_payee = (cand["payee"] or "").strip()
            final_payee = cand_payee or clean_payee
            final_cat = cand["category_id"]
            cand_rec_id = cand["recurring_id"]
            cand_pending_rec_id = cand["pending_recurring_id"]
            advanced_recurring = False
            matched_rule_payee: str | None = None

            if cand_rec_id is not None:
                rec_row = conn.execute(
                    "SELECT payee FROM recurring_transactions WHERE id = ?",
                    (cand_rec_id,),
                ).fetchone()
                if rec_row:
                    matched_rule_payee = str(rec_row["payee"] or "").strip() or final_payee

            # If a pending row has a pre-linked recurring_id, promote it only if within deviation tolerance
            if cand_rec_id is None and cand_pending_rec_id is not None:
                pre_rule = conn.execute(
                    """
                    SELECT id, category_id, payee, memo, amount, frequency, day_of_month,
                           start_date, end_date, next_due_date
                    FROM recurring_transactions
                    WHERE id = ? AND is_active = 1
                    """,
                    (cand_pending_rec_id,),
                ).fetchone()
                if pre_rule is not None:
                    pct_thresh, abs_thresh = get_recurring_deviation_thresholds(conn)
                    dev = evaluate_recurring_amount_deviation(
                        amount, float(pre_rule["amount"]), pct_thresh, abs_thresh
                    )
                    if not dev["has_deviation"]:
                        final_payee = (pre_rule["payee"] or "").strip() or final_payee
                        matched_rule_payee = (pre_rule["payee"] or "").strip() or final_payee
                        if final_cat is None:
                            final_cat = pre_rule["category_id"]
                        conflict = conn.execute(
                            "SELECT 1 FROM transactions WHERE recurring_id = ? AND date = ? AND id != ? LIMIT 1",
                            (pre_rule["id"], tx_date_str, cand["id"]),
                        ).fetchone()
                        if not conflict:
                            cand_rec_id = pre_rule["id"]
                        cand_pending_rec_id = None
                        _advance_recurring_rule(conn, pre_rule, tx_date_str)
                        advanced_recurring = True

            # If a pending row still has no recurring_id (and wasn't held by a pre-link deviation), check coherent active recurring rule
            if cand_rec_id is None and cand_pending_rec_id is None:
                rule = _find_matching_recurring_rule(
                    conn, account_id, tx_date_str, amount, payee=clean_payee, memo=clean_memo
                )
                if rule is not None:
                    final_payee = (rule["payee"] or "").strip() or final_payee
                    matched_rule_payee = (rule["payee"] or "").strip() or final_payee
                    if final_cat is None:
                        final_cat = rule["category_id"]
                    conflict = conn.execute(
                        "SELECT 1 FROM transactions WHERE recurring_id = ? AND date = ? AND id != ? LIMIT 1",
                        (rule["id"], tx_date_str, cand["id"]),
                    ).fetchone()
                    if not conflict:
                        cand_rec_id = rule["id"]
                    _advance_recurring_rule(conn, rule, tx_date_str)
                    advanced_recurring = True

            if final_cat is None:
                final_cat = match_category_by_text(conn, final_payee, clean_memo or clean_payee, amount)

            final_memo = clean_memo or (
                clean_payee if clean_payee != final_payee else (cand["memo"] or "")
            )
            tx_is_transfer = _is_bank_tx_transfer(
                conn,
                final_cat,
                final_payee,
                f"{final_memo} {clean_memo} {clean_payee}",
                source=str(cand["source"] or ""),
            )
            conn.execute(
                """
                UPDATE transactions
                SET fitid = ?, date = ?, memo = ?, payee = ?, category_id = ?,
                    recurring_id = ?, pending_recurring_id = ?, is_reconciled = 1, is_transfer = ?, is_unseen = 1
                WHERE id = ?
                """,
                (
                    clean_fitid,
                    tx_date_str,
                    final_memo,
                    final_payee,
                    final_cat,
                    cand_rec_id,
                    None if cand_rec_id is not None else cand_pending_rec_id,
                    tx_is_transfer,
                    cand["id"],
                ),
            )
            return BankTxOutcome(
                "reconciled",
                advanced_recurring=advanced_recurring,
                is_reconciled=True,
                recurring_id=int(cand_rec_id) if cand_rec_id is not None else None,
                recurring_payee=matched_rule_payee or (final_payee if not is_woob_pending else None),
            )

        # 2) No pending transaction matched: check coherent active recurring schedule
        rule = _find_matching_recurring_rule(
            conn, account_id, tx_date_str, amount, payee=clean_payee, memo=clean_memo
        )
        if rule is not None:
            final_payee = (rule["payee"] or "").strip() or clean_payee
            auto_cat = match_category_by_text(conn, final_payee, clean_memo or clean_payee, amount)
            final_cat = rule["category_id"] if rule["category_id"] is not None else auto_cat
            final_memo = clean_memo or (
                clean_payee if clean_payee != final_payee else (rule["memo"] or "")
            )
            conflict = conn.execute(
                "SELECT 1 FROM transactions WHERE recurring_id = ? AND date = ? LIMIT 1",
                (rule["id"], tx_date_str),
            ).fetchone()
            link_rec_id = None if conflict else rule["id"]

            tx_is_transfer = _is_bank_tx_transfer(conn, final_cat, final_payee, final_memo, source=source)
            cursor = conn.execute(
                """
                INSERT OR IGNORE INTO transactions (
                    account_id, category_id, recurring_id, date, payee, memo,
                    amount, fitid, source, is_reconciled, is_transfer, is_unseen
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, 1)
                """,
                (
                    account_id,
                    final_cat,
                    link_rec_id,
                    tx_date_str,
                    final_payee,
                    final_memo,
                    amount,
                    clean_fitid,
                    source,
                    tx_is_transfer,
                ),
            )
            if cursor.rowcount > 0:
                _advance_recurring_rule(conn, rule, tx_date_str)
                return BankTxOutcome(
                    "imported",
                    advanced_recurring=True,
                    is_reconciled=True,
                    recurring_id=int(rule["id"]),
                    recurring_payee=final_payee,
                )
            return BankTxOutcome("skipped")

    category_id = match_category_by_text(conn, clean_payee, clean_memo, amount)
    tx_is_transfer = _is_bank_tx_transfer(conn, category_id, clean_payee, clean_memo, source=source)
    cursor = conn.execute(
        """
        INSERT OR IGNORE INTO transactions (
            account_id, category_id, date, payee, memo, amount, fitid, source, is_reconciled, is_transfer, is_unseen
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
        """,
        (
            account_id,
            category_id,
            tx_date_str,
            clean_payee,
            clean_memo,
            amount,
            clean_fitid,
            source,
            default_reconciled,
            tx_is_transfer,
        ),
    )
    return BankTxOutcome(
        "imported" if cursor.rowcount > 0 else "skipped",
        is_reconciled=bool(default_reconciled),
    )


def _tx_priority_key(tx: sqlite3.Row) -> tuple[int, int, str, int]:
    """Rank transactions to keep during manual merge (bank FITID first, then newest)."""
    fitid = str(tx["fitid"] or "").strip()
    has_settled_fitid = 1 if (fitid and not fitid.startswith("pending_")) else 0
    has_any_fitid = 1 if fitid else 0
    return (has_settled_fitid, has_any_fitid, str(tx["date"]), int(tx["id"]))


def merge_transactions_pair(
    conn: sqlite3.Connection,
    id_1: int,
    id_2: int,
) -> dict[str, Any]:
    """Merge two duplicate transactions from the same account into a single reconciled row."""
    if id_1 == id_2:
        raise ValueError("Sélectionnez deux opérations distinctes à fusionner.")

    tx_1 = conn.execute("SELECT * FROM transactions WHERE id = ?", (id_1,)).fetchone()
    tx_2 = conn.execute("SELECT * FROM transactions WHERE id = ?", (id_2,)).fetchone()
    if not tx_1 or not tx_2:
        raise ValueError("Une des opérations sélectionnées est introuvable.")

    if int(tx_1["account_id"]) != int(tx_2["account_id"]):
        raise ValueError("Les deux opérations doivent appartenir au même compte.")

    if tx_1["transfer_group_id"] or tx_2["transfer_group_id"] or tx_1["source"] == "transfer" or tx_2["source"] == "transfer":
        raise ValueError("Impossible de fusionner un virement interne lié à un autre compte.")

    if _tx_priority_key(tx_1) >= _tx_priority_key(tx_2):
        primary, secondary = tx_1, tx_2
    else:
        primary, secondary = tx_2, tx_1

    account_id = int(primary["account_id"])
    final_fitid = (
        str(primary["fitid"] or "").strip()
        or str(secondary["fitid"] or "").strip()
        or None
    )
    final_date = str(primary["date"])

    primary_payee = (primary["payee"] or "").strip()
    secondary_payee = (secondary["payee"] or "").strip()
    primary_is_bank = primary["source"] in ("woob", "ofx", "csv") or bool(primary["fitid"])
    secondary_is_manual = secondary["source"] in ("manual", "recurring") and not secondary["fitid"]

    extra_label = ""
    if primary_is_bank and secondary_is_manual and secondary_payee:
        # Preserve readable manual/recurring payee while keeping bank label in memo
        final_payee = secondary_payee
        extra_label = primary_payee
    else:
        final_payee = primary_payee or secondary_payee or "Opération bancaire"
        other_payee = secondary_payee if final_payee == primary_payee else primary_payee
        if other_payee and other_payee.lower() != final_payee.lower():
            extra_label = other_payee

    if secondary_is_manual and secondary["category_id"] is not None and primary_is_bank:
        final_category_id = secondary["category_id"]
    else:
        final_category_id = (
            primary["category_id"]
            if primary["category_id"] is not None
            else secondary["category_id"]
        )

    final_memo = _build_merged_memo(
        primary["memo"] or "",
        secondary["memo"] or "",
        extra_label=extra_label,
        chosen_payee=final_payee,
    )

    candidate_rec_id = (
        primary["recurring_id"]
        if primary["recurring_id"] is not None
        else secondary["recurring_id"]
    )
    candidate_pending_rec_id = (
        primary["pending_recurring_id"]
        if primary["pending_recurring_id"] is not None
        else secondary["pending_recurring_id"]
    )
    if candidate_rec_id is not None:
        candidate_pending_rec_id = None

    # Delete the duplicate row first so unique indexes on (account_id, fitid) and (recurring_id, date) never conflict
    conn.execute("DELETE FROM transactions WHERE id = ?", (secondary["id"],))

    if candidate_rec_id is not None:
        conflict = conn.execute(
            "SELECT 1 FROM transactions WHERE recurring_id = ? AND date = ? AND id != ? LIMIT 1",
            (candidate_rec_id, final_date, primary["id"]),
        ).fetchone()
        if conflict:
            candidate_rec_id = None

    conn.execute(
        """
        UPDATE transactions
        SET date = ?, payee = ?, memo = ?, category_id = ?, recurring_id = ?,
            pending_recurring_id = ?, fitid = ?, is_reconciled = 1
        WHERE id = ?
        """,
        (
            final_date,
            final_payee,
            final_memo,
            final_category_id,
            candidate_rec_id,
            candidate_pending_rec_id,
            final_fitid,
            primary["id"],
        ),
    )

    accounts = get_accounts_with_balances(conn, include_archived=True)
    acc_info = next((a for a in accounts if int(a["id"]) == account_id), None)

    return {
        "kept_id": int(primary["id"]),
        "deleted_id": int(secondary["id"]),
        "account_id": account_id,
        "account_name": acc_info["name"] if acc_info else "",
        "payee": final_payee,
        "amount": float(primary["amount"]),
        "date": final_date,
        "current_balance": float(acc_info["current_balance"]) if acc_info else 0.0,
        "reconciled_balance": float(acc_info["reconciled_balance"]) if acc_info else 0.0,
    }
