"""Revolut CSV statement importer supporting French, English, and legacy Revolut CSV exports."""

from __future__ import annotations

import csv
import hashlib
import io
import os
import re
import sqlite3
import unicodedata
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import chardet

from database import detect_cross_account_transfers
from services.reconciliation import process_imported_bank_transaction

_COMPLETED_STATES = {
    "",
    "completed",
    "termine",
    "terminee",
    "valide",
    "validee",
    "effectue",
    "effectuee",
    "settled",
}
_PENDING_STATES = {
    "pending",
    "en attente",
    "attente",
}
_IGNORED_STATES = {
    "reverted",
    "declined",
    "failed",
    "cancelled",
    "canceled",
    "annule",
    "annulee",
    "refuse",
    "refusee",
    "echoue",
    "echouee",
    "rejete",
    "rejetee",
}


@dataclass
class RevolutCsvImportResult:
    """Summary of a Revolut CSV statement import operation."""

    account_id: int
    account_name: str
    account_created: bool
    encoding_detected: str
    delimiter_used: str
    currency_used: str
    imported_count: int = 0
    skipped_count: int = 0
    reconciled_existing_count: int = 0
    advanced_recurring_count: int = 0
    ignored_state_count: int = 0
    ignored_currency_count: int = 0
    opening_balance: float | None = None
    statement_balance: float | None = None


def _norm_token(text: str) -> str:
    """Lowercase, strip accents, and normalize spaces for flexible header/state matching."""
    decomposed = unicodedata.normalize("NFD", str(text or ""))
    stripped = "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")
    return re.sub(r"\s+", " ", stripped).strip().lower()


def _decode_csv_bytes(raw_bytes: bytes) -> tuple[str, str]:
    """Decode uploaded CSV bytes cleanly supporting UTF-8 BOM, UTF-8, and French CP1252."""
    if raw_bytes.startswith(b"\xef\xbb\xbf"):
        return raw_bytes.decode("utf-8-sig"), "utf-8-sig"
    for enc in ("utf-8", "cp1252", "iso-8859-1"):
        try:
            return raw_bytes.decode(enc), enc
        except UnicodeDecodeError:
            continue
    guess = chardet.detect(raw_bytes) or {}
    enc = guess.get("encoding") or "cp1252"
    return raw_bytes.decode(enc, errors="replace"), enc


def _detect_delimiter(sample: str) -> str:
    """Detect whether a Revolut CSV uses comma, semicolon, or tab separation."""
    first_lines = "\n".join(sample.splitlines()[:5])
    try:
        dialect = csv.Sniffer().sniff(first_lines, delimiters=",;\t")
        if dialect.delimiter in (",", ";", "\t"):
            return dialect.delimiter
    except csv.Error:
        pass
    first_line = first_lines.splitlines()[0] if first_lines.splitlines() else ""
    if first_line.count(";") > first_line.count(","):
        return ";"
    if first_line.count("\t") > first_line.count(","):
        return "\t"
    return ","


def _parse_csv_number(raw: Any) -> float | None:
    """Parse decimal numbers from Revolut EN/FR formats (e.g. '-42.50', '-42,50', '1 234,56 €')."""
    text = str(raw or "").strip()
    if not text or text in ("-", "--", "N/A"):
        return None
    text = text.replace("\xa0", "").replace("\u202f", "").replace(" ", "")
    text = re.sub(r"[^\d,.\-+]", "", text)
    if not text or text in ("-", "+"):
        return None
    if "," in text and "." in text:
        if text.rfind(",") > text.rfind("."):
            text = text.replace(".", "").replace(",", ".")
        else:
            text = text.replace(",", "")
    elif "," in text:
        after = text.split(",", 1)[1]
        if len(after) in (1, 2) or text.count(",") == 1:
            text = text.replace(",", ".")
        else:
            text = text.replace(",", "")
    try:
        return round(float(text), 2)
    except ValueError:
        return None


_MONTH_MAP: dict[str, int] = {
    "jan": 1, "janv": 1, "janvier": 1, "january": 1,
    "feb": 2, "fev": 2, "fevr": 2, "fevrier": 2, "february": 2,
    "mar": 3, "mars": 3, "march": 3,
    "apr": 4, "avr": 4, "avril": 4, "april": 4,
    "may": 5, "mai": 5,
    "jun": 6, "juin": 6, "june": 6,
    "jul": 7, "juil": 7, "juill": 7, "juillet": 7, "july": 7,
    "aug": 8, "aou": 8, "aout": 8, "august": 8,
    "sep": 9, "sept": 9, "septembre": 9, "september": 9,
    "oct": 10, "octobre": 10, "october": 10,
    "nov": 11, "novembre": 11, "november": 11,
    "dec": 12, "decembre": 12, "december": 12,
}


def _parse_revolut_datetime(raw: Any) -> tuple[str | None, str]:
    """Parse Revolut date/timestamp into (YYYY-MM-DD, sortable timestamp string)."""
    text = str(raw or "").strip()
    if not text:
        return None, ""

    # Standard ISO date/datetime: 2026-11-30 14:22:10 or 2026-11-30T14:22:10Z
    iso_m = re.match(r"^(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}:\d{2}:\d{2}))?", text)
    if iso_m:
        d_str = f"{iso_m.group(1)}-{iso_m.group(2)}-{iso_m.group(3)}"
        t_str = iso_m.group(4) or "00:00:00"
        return d_str, f"{d_str} {t_str}"

    # French/English textual month dates: "21 avr. 2025", "1 déc. 2026", "21 Apr 2025 14:10:00"
    norm_text = _norm_token(text).replace(".", "")
    fr_m = re.match(r"^(\d{1,2})\s+([a-z]+)\s+(\d{4})(?:\s+(\d{2}:\d{2}(?::\d{2})?))?$", norm_text)
    if fr_m:
        day_i = int(fr_m.group(1))
        mon_i = _MONTH_MAP.get(fr_m.group(2))
        yr_i = int(fr_m.group(3))
        if mon_i:
            try:
                d_str = datetime(yr_i, mon_i, day_i).strftime("%Y-%m-%d")
                t_raw = fr_m.group(4) or "00:00:00"
                t_str = f"{t_raw}:00" if len(t_raw) == 5 else t_raw
                return d_str, f"{d_str} {t_str}"
            except ValueError:
                pass

    formats = (
        "%d/%m/%Y %H:%M:%S",
        "%d/%m/%Y %H:%M",
        "%d/%m/%Y",
        "%d-%m-%Y %H:%M:%S",
        "%d-%m-%Y",
        "%d %b %Y %H:%M:%S",
        "%d %b %Y",
        "%b %d, %Y %H:%M:%S",
        "%b %d, %Y",
    )
    for fmt in formats:
        try:
            dt = datetime.strptime(text[:25], fmt)
            return dt.strftime("%Y-%m-%d"), dt.strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
    return None, text


def _map_headers(headers: list[str]) -> dict[str, int]:
    """Map normalized Revolut EN/FR/legacy column names to column indices."""
    col_map: dict[str, int] = {}
    aliases = {
        "type": {"type"},
        "product": {"product", "produit", "compte", "pocket"},
        "started_date": {"started date", "date de debut", "date debut"},
        "completed_date": {
            "completed date",
            "date de fin",
            "date fin",
            "date d'execution",
            "date d execution",
            "date de realisation",
            "date",
        },
        "description": {"description", "libelle", "reference", "details", "tiers"},
        "amount": {"amount", "montant"},
        "fee": {"fee", "frais"},
        "currency": {"currency", "devise"},
        "state": {"state", "etat", "statut"},
        "balance": {"balance", "solde"},
        "paid_in": {"argent entrant", "money in", "entree", "credit"},
        "paid_out": {"argent sortant", "money out", "sortie", "debit"},
        "interest_rate": {
            "taux d'interet brut",
            "taux d interet brut",
            "taux d'interet",
            "taux d interet",
            "gross interest rate",
            "interest rate",
        },
    }
    for idx, raw_h in enumerate(headers):
        norm = _norm_token(raw_h)
        if not norm:
            continue
        # Strip trailing "(EUR)" / "(USD)" on legacy headers like "Balance (EUR)"
        base_norm = re.sub(r"\s*\([a-z]{3}\)\s*$", "", norm).strip()
        for key, names in aliases.items():
            if (norm in names or base_norm in names) and key not in col_map:
                col_map[key] = idx
        if base_norm.startswith("paid out") and "paid_out" not in col_map:
            col_map["paid_out"] = idx
        elif base_norm.startswith("paid in") and "paid_in" not in col_map:
            col_map["paid_in"] = idx

    has_date = "completed_date" in col_map or "started_date" in col_map
    has_amount = "amount" in col_map or ("paid_out" in col_map and "paid_in" in col_map)
    if not (has_date and has_amount and "description" in col_map):
        raise ValueError(
            "Colonnes Revolut CSV non reconnues. Exportez le relevé CSV depuis Revolut "
            "(courant ou épargne : Date, Description, Montant / Argent entrant / Argent sortant, Solde)."
        )
    return col_map


def _infer_currency_from_cells(*cells: str, fallback: str = "EUR") -> str:
    joined = " ".join(c for c in cells if c)
    if "€" in joined:
        return "EUR"
    if "£" in joined:
        return "GBP"
    if "$" in joined:
        return "USD"
    return fallback


def _resolve_revolut_account(
    conn: sqlite3.Connection,
    *,
    import_mode: str,
    target_account_id: int | None,
    custom_account_name: str | None,
    currency: str,
    filename: str,
    is_savings: bool = False,
) -> tuple[int, str, bool]:
    """Return (account_id, account_name, was_created) for a Revolut CSV import."""
    if import_mode == "existing" and target_account_id:
        row = conn.execute(
            "SELECT id, name FROM accounts WHERE id = ? AND is_archived = 0",
            (target_account_id,),
        ).fetchone()
        if not row:
            raise ValueError("Compte de destination introuvable.")
        return int(row["id"]), str(row["name"]), False

    clean_custom = (custom_account_name or "").strip()
    if clean_custom:
        wanted_name = clean_custom
    elif is_savings:
        wanted_name = f"Revolut Épargne ({currency})" if currency and currency != "EUR" else "Revolut Épargne"
    else:
        wanted_name = f"Revolut ({currency})" if currency and currency != "EUR" else "Revolut"

    existing = conn.execute(
        "SELECT id, name FROM accounts WHERE LOWER(name) = LOWER(?) AND is_archived = 0 LIMIT 1",
        (wanted_name,),
    ).fetchone()
    if existing:
        return int(existing["id"]), str(existing["name"]), False

    acc_type = "savings" if is_savings else "checking"
    acc_color = "#198754" if is_savings else "#0075eb"
    cursor = conn.execute(
        """
        INSERT INTO accounts (name, bank_name, account_number, account_type, currency, initial_balance, color)
        VALUES (?, 'Revolut', '', ?, ?, 0.0, ?)
        """,
        (wanted_name, acc_type, currency or "EUR", acc_color),
    )
    return int(cursor.lastrowid), wanted_name, True


def import_revolut_csv_file(
    conn: sqlite3.Connection,
    raw_bytes: bytes,
    *,
    filename: str = "revolut.csv",
    import_mode: str = "new",
    target_account_id: int | None = None,
    custom_account_name: str | None = None,
    target_currency: str = "EUR",
    include_pending: bool = True,
    smart_reconcile: bool = True,
) -> RevolutCsvImportResult:
    """Parse a Revolut CSV export (FR/EN/legacy) and import/reconcile transactions cleanly."""
    text, encoding_detected = _decode_csv_bytes(raw_bytes)
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if len(lines) < 2:
        raise ValueError("Le fichier CSV Revolut est vide ou ne contient aucune opération.")

    delimiter = _detect_delimiter(text)
    reader = csv.reader(io.StringIO("\n".join(lines)), delimiter=delimiter)
    raw_headers = next(reader, [])
    col_map = _map_headers(raw_headers)

    clean_target_currency = (target_currency or "EUR").strip().upper()

    def _cell(row: list[str], key: str) -> str:
        idx = col_map.get(key)
        if idx is None or idx >= len(row):
            return ""
        return row[idx].strip()

    parsed_rows: list[dict[str, Any]] = []
    ignored_state_count = 0
    ignored_currency_count = 0
    seen_fp_counts: dict[str, int] = {}
    is_savings_csv = "interest_rate" in col_map or "savings" in (filename or "").lower()

    for row_idx, row in enumerate(reader, start=1):
        if not any(cell.strip() for cell in row):
            continue

        row_currency = _cell(row, "currency").upper() or _infer_currency_from_cells(
            _cell(row, "amount"),
            _cell(row, "paid_in"),
            _cell(row, "paid_out"),
            _cell(row, "balance"),
            fallback=(clean_target_currency if clean_target_currency != "ALL" else "EUR"),
        )
        if clean_target_currency != "ALL" and row_currency != clean_target_currency:
            ignored_currency_count += 1
            continue

        raw_state = _norm_token(_cell(row, "state"))
        if raw_state in _IGNORED_STATES:
            ignored_state_count += 1
            continue
        if raw_state in _PENDING_STATES:
            if not include_pending:
                ignored_state_count += 1
                continue
            is_coming = True
        elif raw_state in _COMPLETED_STATES:
            is_coming = False
        else:
            # Unknown intermediate/cancelled status treated conservatively as skipped
            ignored_state_count += 1
            continue

        started_raw = _cell(row, "started_date")
        completed_raw = _cell(row, "completed_date")
        started_date, started_sort = _parse_revolut_datetime(started_raw)
        completed_date, completed_sort = _parse_revolut_datetime(completed_raw)
        tx_date_str = started_date if is_coming and started_date else (completed_date or started_date)
        sort_ts = started_sort if is_coming and started_sort else (completed_sort or started_sort)
        if not tx_date_str:
            continue

        if "amount" in col_map:
            amount_val = _parse_csv_number(_cell(row, "amount"))
            if amount_val is None:
                continue
        else:
            p_in = _parse_csv_number(_cell(row, "paid_in")) or 0.0
            p_out = _parse_csv_number(_cell(row, "paid_out")) or 0.0
            if abs(p_in) < 0.005 and abs(p_out) < 0.005:
                continue
            amount_val = round(p_in - abs(p_out), 2)

        fee_val = _parse_csv_number(_cell(row, "fee")) or 0.0
        net_amount = round(amount_val - abs(fee_val), 2) if abs(fee_val) >= 0.005 else round(amount_val, 2)

        tx_type = _cell(row, "type")
        product = _cell(row, "product")
        interest_rate = _cell(row, "interest_rate")
        description = _cell(row, "description") or tx_type or "Opération Revolut"
        balance_val = _parse_csv_number(_cell(row, "balance"))

        memo_parts = []
        if tx_type:
            memo_parts.append(f"Revolut · {tx_type}")
        elif is_savings_csv:
            memo_parts.append("Revolut Épargne")
        if product and _norm_token(product) not in ("current", "actuel"):
            memo_parts.append(product)
        if interest_rate:
            memo_parts.append(f"Taux : {interest_rate}")
        if abs(fee_val) >= 0.005:
            memo_parts.append(f"Frais : {abs(fee_val):.2f} {row_currency}")
        memo = " · ".join(memo_parts)

        base_fp = (
            f"{row_currency}|{product}|{started_raw or tx_date_str}|{completed_raw}|"
            f"{tx_type}|{net_amount:.2f}|{description}"
        )
        occ = seen_fp_counts.get(base_fp, 0) + 1
        seen_fp_counts[base_fp] = occ
        fitid_payload = base_fp if occ <= 1 else f"{base_fp}#{occ}"
        fitid = "rev_" + hashlib.sha256(fitid_payload.encode("utf-8")).hexdigest()[:24]

        parsed_rows.append(
            {
                "sort_key": (sort_ts, row_idx),
                "date": tx_date_str,
                "amount": net_amount,
                "payee": description,
                "memo": memo,
                "fitid": fitid,
                "is_coming": is_coming,
                "balance": balance_val,
                "tx_type": tx_type,
            }
        )

    if not parsed_rows and ignored_state_count == 0 and ignored_currency_count == 0:
        raise ValueError("Aucune opération valide trouvée dans ce fichier CSV Revolut.")

    # Resolve or create target account
    if import_mode == "existing" and target_account_id:
        acc_row = conn.execute(
            "SELECT currency FROM accounts WHERE id = ?",
            (target_account_id,),
        ).fetchone()
        if acc_row and acc_row["currency"] and clean_target_currency == "EUR":
            clean_target_currency = str(acc_row["currency"]).upper()

    account_id, account_name, was_created = _resolve_revolut_account(
        conn,
        import_mode=import_mode,
        target_account_id=target_account_id,
        custom_account_name=custom_account_name,
        currency=clean_target_currency if clean_target_currency != "ALL" else "EUR",
        filename=filename,
        is_savings=is_savings_csv,
    )

    # Sort chronologically ascending so initial/ending balance computation matches CSV order
    parsed_rows.sort(key=lambda item: item["sort_key"])

    opening_balance: float | None = None
    statement_balance: float | None = None
    completed_with_bal = [r for r in parsed_rows if (not r["is_coming"]) and r["balance"] is not None]
    if completed_with_bal:
        statement_balance = round(float(completed_with_bal[-1]["balance"]), 2)
        acc_meta = conn.execute(
            "SELECT initial_balance FROM accounts WHERE id = ?",
            (account_id,),
        ).fetchone()
        existing_initial = float(acc_meta["initial_balance"]) if acc_meta else 0.0
        existing_tx_count = int(
            conn.execute("SELECT COUNT(*) FROM transactions WHERE account_id = ?", (account_id,)).fetchone()[0]
        )
        if was_created or (abs(existing_initial) < 0.01 and existing_tx_count == 0):
            first_row = completed_with_bal[0]
            opening_balance = round(float(first_row["balance"]) - float(first_row["amount"]), 2)
            conn.execute(
                "UPDATE accounts SET initial_balance = ? WHERE id = ?",
                (opening_balance, account_id),
            )

    imported_count = 0
    skipped_count = 0
    reconciled_existing_count = 0
    advanced_recurring_count = 0

    for item in parsed_rows:
        outcome = process_imported_bank_transaction(
            conn,
            account_id=account_id,
            tx_date_str=item["date"],
            amount=item["amount"],
            payee=item["payee"],
            memo=item["memo"],
            fitid=item["fitid"],
            source="csv",
            is_coming=item["is_coming"],
            smart_reconcile=smart_reconcile,
            default_reconciled=1,
        )
        if outcome.action == "imported":
            imported_count += 1
        elif outcome.action == "reconciled":
            reconciled_existing_count += 1
        else:
            skipped_count += 1
        if outcome.advanced_recurring:
            advanced_recurring_count += 1

    # Flag mirror cross-account transfers (e.g. Crédit Agricole 'WEB REVOLUT' <-> Revolut Top-Up)
    detect_cross_account_transfers(conn)

    return RevolutCsvImportResult(
        account_id=account_id,
        account_name=account_name,
        account_created=was_created,
        encoding_detected=encoding_detected,
        delimiter_used=delimiter,
        currency_used=clean_target_currency,
        imported_count=imported_count,
        skipped_count=skipped_count,
        reconciled_existing_count=reconciled_existing_count,
        advanced_recurring_count=advanced_recurring_count,
        ignored_state_count=ignored_state_count,
        ignored_currency_count=ignored_currency_count,
        opening_balance=opening_balance,
        statement_balance=statement_balance,
    )
