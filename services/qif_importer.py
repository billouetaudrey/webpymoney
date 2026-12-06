"""Microsoft Money QIF (Quicken Interchange Format) importer."""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

import chardet

from database import (
    detect_cross_account_transfers,
    is_internal_transfer_label,
    is_transfer_category,
    match_category_by_text,
)

_QIF_ACCOUNT_TYPE_MAP = {
    "bank": "checking",
    "checking": "checking",
    "cash": "cash",
    "ccard": "credit",
    "credit": "credit",
    "credit card": "credit",
    "oth l": "credit",
    "liability": "credit",
    "oth a": "savings",
    "asset": "savings",
    "invst": "investment",
    "investment": "investment",
    "port": "investment",
}

_CATEGORY_PALETTE = [
    "#0d6efd",
    "#6610f2",
    "#6f42c1",
    "#d63384",
    "#dc3545",
    "#fd7e14",
    "#ffc107",
    "#198754",
    "#20c997",
    "#0dcaf0",
]

_ISO_DATE_RE = re.compile(r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})$")
_SLASH_DATE_RE = re.compile(r"^(\d{1,2})[-/.'](\d{1,2})[-/.'](\d{2,4})$")


_OPENING_BALANCE_PAYEES = {
    "opening balance",
    "solde initial",
    "solde d'ouverture",
    "solde initial d'ouverture",
    "solde de départ",
}


@dataclass
class QifImportResult:
    """Summary of a QIF import operation."""

    accounts_created: list[str] = field(default_factory=list)
    accounts_used: list[str] = field(default_factory=list)
    categories_created: int = 0
    imported_count: int = 0
    skipped_count: int = 0
    opening_balance: float | None = None
    encoding_detected: str = "utf-8"
    date_order_used: str = "dmy"
    primary_account_id: int | None = None


def _decode_qif_bytes(raw_bytes: bytes) -> tuple[str, str]:
    """Decode QIF bytes supporting UTF-8, Windows-1252 (Microsoft Money FR), and ISO-8859-1/15."""
    if not raw_bytes:
        return "", "utf-8"

    if raw_bytes.startswith(b"\xef\xbb\xbf"):
        return raw_bytes.decode("utf-8-sig"), "utf-8-sig"
    if raw_bytes.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw_bytes.decode("utf-16"), "utf-16"

    if any(b >= 0x80 for b in raw_bytes):
        try:
            return raw_bytes.decode("utf-8"), "utf-8"
        except UnicodeDecodeError:
            pass

    detected = chardet.detect(raw_bytes)
    enc = (detected.get("encoding") or "").lower()
    candidates: list[str] = []
    if enc and (detected.get("confidence") or 0.0) >= 0.70:
        if enc in ("iso-8859-1", "latin-1", "ascii"):
            enc = "cp1252"
        candidates.append(enc)

    candidates.extend(["cp1252", "iso-8859-15", "iso-8859-1", "utf-8"])
    seen: set[str] = set()
    for candidate in candidates:
        if candidate in seen:
            continue
        seen.add(candidate)
        try:
            return raw_bytes.decode(candidate), candidate
        except (UnicodeDecodeError, LookupError):
            continue

    return raw_bytes.decode("cp1252", errors="replace"), "cp1252-lossy"


def _parse_qif_amount(raw: str) -> float | None:
    """Parse French/US QIF numeric strings such as '-1 234,56', '-1,234.56', or '(45.00)'."""
    text = (raw or "").strip()
    if not text:
        return None

    negative = False
    if text.startswith("(") and text.endswith(")"):
        negative = True
        text = text[1:-1].strip()

    text = re.sub(r"[^\d,.\-+]", "", text)
    if not text or text in ("-", "+"):
        return None

    if "," in text and "." in text:
        # Whichever appears last is the decimal separator
        if text.rfind(",") > text.rfind("."):
            text = text.replace(".", "").replace(",", ".")
        else:
            text = text.replace(",", "")
    elif "," in text:
        # If multiple commas, remove thousands commas except possibly last decimal
        if text.count(",") > 1:
            parts = text.split(",")
            if len(parts[-1]) in (1, 2):
                text = "".join(parts[:-1]) + "." + parts[-1]
            else:
                text = "".join(parts)
        else:
            after = text.split(",", 1)[1]
            if len(after) in (1, 2):
                text = text.replace(",", ".")
            else:
                text = text.replace(",", "")
    elif "." in text and text.count(".") > 1:
        parts = text.split(".")
        if len(parts[-1]) in (1, 2):
            text = "".join(parts[:-1]) + "." + parts[-1]
        else:
            text = "".join(parts)

    try:
        val = round(float(text), 2)
        return -abs(val) if negative else val
    except ValueError:
        return None


def _detect_date_order(raw_dates: list[str], preference: str = "auto") -> str:
    """Determine 'dmy' or 'mdy' from QIF date strings, defaulting to French 'dmy'."""
    if preference in ("dmy", "mdy"):
        return preference

    for raw in raw_dates:
        cleaned = raw.strip().replace("'", "/")
        m = _SLASH_DATE_RE.match(cleaned)
        if not m:
            continue
        p1, p2 = int(m.group(1)), int(m.group(2))
        if p1 > 12:
            return "dmy"
        if p2 > 12:
            return "mdy"
    return "dmy"


def _parse_qif_date(raw: str, order: str = "dmy") -> str | None:
    """Parse a QIF date string into YYYY-MM-DD."""
    text = (raw or "").strip()
    if not text:
        return None

    iso_m = _ISO_DATE_RE.match(text)
    if iso_m:
        y, m, d = int(iso_m.group(1)), int(iso_m.group(2)), int(iso_m.group(3))
        try:
            return date(y, m, d).isoformat()
        except ValueError:
            return None

    cleaned = re.sub(r"\s+", "", text).replace("'", "/")
    slash_m = _SLASH_DATE_RE.match(cleaned)
    if not slash_m:
        return None

    p1, p2, p3 = int(slash_m.group(1)), int(slash_m.group(2)), int(slash_m.group(3))
    if p3 < 100:
        year = 1900 + p3 if p3 >= 70 else 2000 + p3
    else:
        year = p3

    day, month = (p1, p2) if order == "dmy" else (p2, p1)
    try:
        return date(year, month, day).isoformat()
    except ValueError:
        # Fallback: try swapped order if one value is invalid
        try:
            return date(year, day, month).isoformat()
        except ValueError:
            return None


def _parse_qif_sections(text: str) -> list[dict[str, Any]]:
    """Parse QIF text into a list of account sections, each containing metadata and raw records."""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").splitlines()

    sections: list[dict[str, Any]] = []
    current_section: dict[str, Any] | None = None
    mode: str | None = None  # 'account' | 'transactions'
    pending_account: dict[str, str] | None = None
    record: dict[str, Any] = {}
    splits: list[dict[str, str]] = []
    current_split: dict[str, str] | None = None

    def _ensure_tx_section(header_type: str = "bank") -> dict[str, Any]:
        nonlocal current_section, pending_account
        meta = pending_account or {}
        pending_account = None
        mapped_type = _QIF_ACCOUNT_TYPE_MAP.get(
            (meta.get("type") or header_type or "bank").strip().lower(),
            "checking",
        )
        sec = {
            "account_name": meta.get("name", "").strip(),
            "account_description": meta.get("description", "").strip(),
            "account_type": mapped_type,
            "records": [],
        }
        sections.append(sec)
        current_section = sec
        return sec

    def _flush_record() -> None:
        nonlocal record, splits, current_split
        if current_split:
            splits.append(current_split)
            current_split = None
        if not record:
            splits = []
            return
        if mode == "account":
            nonlocal pending_account
            pending_account = {
                "name": record.get("N", ""),
                "type": record.get("T", ""),
                "description": record.get("D", ""),
            }
        elif mode == "transactions":
            if current_section is None:
                _ensure_tx_section("bank")
            record["splits"] = splits
            current_section["records"].append(record)
        record = {}
        splits = []

    for raw_line in lines:
        line = raw_line.rstrip("\n")
        stripped = line.strip()
        if not stripped:
            continue

        if stripped.startswith("!"):
            _flush_record()
            directive = stripped[1:].strip()
            low = directive.lower()
            if low == "account":
                mode = "account"
                pending_account = None
            elif low.startswith("type:"):
                qif_type = directive.split(":", 1)[1].strip()
                mode = "transactions"
                _ensure_tx_section(qif_type)
            elif low in ("option:autoswitch", "clear:autoswitch"):
                continue
            continue

        if stripped == "^":
            _flush_record()
            continue

        code = stripped[0]
        value = stripped[1:].strip()

        if mode is None:
            mode = "transactions"
            _ensure_tx_section("bank")

        if mode == "transactions":
            if code == "S":
                if current_split:
                    splits.append(current_split)
                current_split = {"category": value, "memo": "", "amount": ""}
            elif code == "E" and current_split is not None:
                current_split["memo"] = value
            elif code == "$" and current_split is not None:
                current_split["amount"] = value
            elif code in ("D", "T", "U", "P", "M", "N", "C", "L"):
                # Keep first value for T/U if duplicate, concatenate M if multiline
                if code == "M" and "M" in record:
                    record["M"] = f"{record['M']} {value}".strip()
                else:
                    record[code] = value
        elif mode == "account":
            if code in ("N", "T", "D", "$", "B"):
                record[code] = value

    _flush_record()

    # If a file had only an !Account block with no transactions, preserve it as an empty account section
    if pending_account and not any(s["account_name"] == pending_account["name"] for s in sections):
        _ensure_tx_section(pending_account.get("type", "bank"))

    return [s for s in sections if s["records"] or s["account_name"]]


def _get_or_create_category(
    conn: sqlite3.Connection,
    raw_category: str,
    amount: float,
    create_missing: bool,
    cache: dict[str, int],
) -> tuple[int | None, bool, bool, str]:
    """Resolve a QIF 'L' category string. Returns (category_id, created_new, is_transfer, transfer_target)."""
    cat_str = (raw_category or "").strip()
    if not cat_str:
        return None, False, False, ""

    # Microsoft Money / QIF internal transfers are wrapped in brackets: [Account Name]
    if cat_str.startswith("[") and cat_str.endswith("]"):
        target = cat_str[1:-1].strip()
        transfer_cat = conn.execute(
            "SELECT id FROM categories WHERE type = 'transfer' ORDER BY id ASC LIMIT 1"
        ).fetchone()
        return (int(transfer_cat["id"]) if transfer_cat else None), False, True, target

    # Strip optional QIF class suffix (/ClassName)
    if "/" in cat_str:
        cat_str = cat_str.split("/", 1)[0].strip()

    normalized_name = cat_str.replace(":", " › ").strip()
    key = normalized_name.lower()
    if key in cache:
        return cache[key], False, False, ""

    if ":" in cat_str:
        parent_key = cat_str.split(":", 1)[0].strip().lower()
        if parent_key in cache and not create_missing:
            cache[key] = cache[parent_key]
            return cache[key], False, False, ""

    if not create_missing:
        return None, False, False, ""

    cat_type = "income" if amount >= 0 else "expense"
    color_idx = sum(ord(ch) for ch in normalized_name) % len(_CATEGORY_PALETTE)
    color = _CATEGORY_PALETTE[color_idx]

    cursor = conn.execute(
        """
        INSERT INTO categories (name, type, color, icon, monthly_budget, keywords)
        VALUES (?, ?, ?, 'bi-tag', 0.0, '')
        """,
        (normalized_name, cat_type, color),
    )
    new_id = int(cursor.lastrowid)
    cache[key] = new_id
    return new_id, True, False, ""


def _resolve_target_account(
    conn: sqlite3.Connection,
    section: dict[str, Any],
    fallback_name: str,
    create_account: bool,
    target_account_id: int | None,
    custom_account_name: str | None,
    section_count: int,
) -> tuple[int, str, bool]:
    """Return (account_id, account_name, was_created)."""
    if not create_account and target_account_id is not None:
        row = conn.execute("SELECT id, name FROM accounts WHERE id = ?", (target_account_id,)).fetchone()
        if not row:
            raise ValueError("Compte cible introuvable.")
        return int(row["id"]), str(row["name"]), False

    name = (
        custom_account_name.strip()
        if (custom_account_name and custom_account_name.strip() and section_count == 1)
        else (section["account_name"] or fallback_name)
    )
    name = name.strip() or "Compte importé Money"

    existing_rows = conn.execute(
        "SELECT id, name FROM accounts WHERE is_archived = 0"
    ).fetchall()
    for r in existing_rows:
        if r["name"].strip().lower() == name.lower():
            return int(r["id"]), str(r["name"]), False

    acc_type = section.get("account_type") or "checking"
    bank_name = section.get("account_description") or "Microsoft Money"
    color = _CATEGORY_PALETTE[sum(ord(c) for c in name) % len(_CATEGORY_PALETTE)]

    cursor = conn.execute(
        """
        INSERT INTO accounts (name, bank_name, account_number, account_type, currency, initial_balance, color)
        VALUES (?, ?, '', ?, 'EUR', 0.0, ?)
        """,
        (name, bank_name, acc_type, color),
    )
    return int(cursor.lastrowid), name, True


def import_qif_file(
    conn: sqlite3.Connection,
    raw_bytes: bytes,
    filename: str = "money_export.qif",
    create_account: bool = True,
    target_account_id: int | None = None,
    custom_account_name: str | None = None,
    create_categories: bool = True,
    date_format: str = "auto",
) -> QifImportResult:
    """Parse a Microsoft Money QIF file and import accounts, categories, and transactions."""
    text, encoding_detected = _decode_qif_bytes(raw_bytes)
    sections = _parse_qif_sections(text)

    if not sections:
        raise ValueError("Aucune donnée QIF valide trouvée dans ce fichier.")

    all_raw_dates = [
        rec.get("D", "")
        for sec in sections
        for rec in sec["records"]
        if rec.get("D")
    ]
    date_order = _detect_date_order(all_raw_dates, preference=date_format)

    base_stem = os.path.splitext(os.path.basename(filename or "Compte Money"))[0]
    fallback_name = base_stem.replace("_", " ").strip() or "Compte Money"

    result = QifImportResult(
        encoding_detected=encoding_detected,
        date_order_used=date_order,
    )
    cat_cache: dict[str, int] = {
        row["name"].strip().lower(): int(row["id"])
        for row in conn.execute("SELECT id, name FROM categories").fetchall()
    }

    for sec in sections:
        account_id, account_name, was_created = _resolve_target_account(
            conn=conn,
            section=sec,
            fallback_name=fallback_name,
            create_account=create_account,
            target_account_id=target_account_id,
            custom_account_name=custom_account_name,
            section_count=len(sections),
        )
        if result.primary_account_id is None:
            result.primary_account_id = account_id
        if was_created and account_name not in result.accounts_created:
            result.accounts_created.append(account_name)
        if account_name not in result.accounts_used:
            result.accounts_used.append(account_name)

        seen_fingerprints: dict[str, int] = {}
        acc_meta = conn.execute(
            "SELECT initial_balance FROM accounts WHERE id = ?",
            (account_id,),
        ).fetchone()
        existing_initial = float(acc_meta["initial_balance"]) if acc_meta else 0.0
        existing_tx_count = int(
            conn.execute("SELECT COUNT(*) FROM transactions WHERE account_id = ?", (account_id,)).fetchone()[0]
        )

        for rec in sec["records"]:
            tx_date = _parse_qif_date(rec.get("D", ""), order=date_order)
            raw_amt = rec.get("T") if rec.get("T") is not None else rec.get("U", "")
            amount = _parse_qif_amount(raw_amt)
            if not tx_date or amount is None:
                continue

            raw_payee = (rec.get("P") or "").strip()
            raw_memo = (rec.get("M") or "").strip()
            check_num = (rec.get("N") or "").strip()
            cleared = (rec.get("C") or "").strip().lower()
            is_reconciled = 1 if cleared in ("*", "x", "r", "c") else 0

            # Build normalized split entries if valid split lines are present
            splits = rec.get("splits") or []

            # Microsoft Money exports Opening Balance as "PSolde initial" + "L[Account Name]".
            # Store it on accounts.initial_balance (avoiding misclassification as a transfer or double-counting).
            if not splits and raw_payee.lower() in _OPENING_BALANCE_PAYEES:
                opening_amt = round(amount, 2)
                if was_created or (abs(existing_initial) < 0.01 and existing_tx_count == 0):
                    conn.execute(
                        "UPDATE accounts SET initial_balance = ? WHERE id = ?",
                        (opening_amt, account_id),
                    )
                    existing_initial = opening_amt
                    result.opening_balance = opening_amt
                    continue
                if abs(existing_initial - opening_amt) < 0.01:
                    result.skipped_count += 1
                    continue
                # Existing account with a different initial balance: import as manual non-transfer entry
                rec = {**rec, "L": ""}
            parsed_splits: list[tuple[float, str, str]] = []
            for sp in splits:
                sp_amt = _parse_qif_amount(sp.get("amount", ""))
                if sp_amt is not None:
                    parsed_splits.append((sp_amt, sp.get("category", ""), sp.get("memo", "")))

            use_splits = bool(
                parsed_splits and abs(sum(s[0] for s in parsed_splits) - amount) <= 0.02
            )

            items_to_insert: list[tuple[float, str, str, str]] = []
            if use_splits:
                for idx, (sp_amt, sp_cat, sp_memo) in enumerate(parsed_splits, start=1):
                    combined_memo = " · ".join(p for p in (sp_memo, raw_memo) if p)
                    items_to_insert.append((sp_amt, sp_cat, combined_memo, f"s{idx}"))
            else:
                items_to_insert.append((amount, rec.get("L", ""), raw_memo, ""))

            for item_amt, item_cat_raw, item_memo, split_tag in items_to_insert:
                cat_id, cat_created, is_transfer, transfer_target = _get_or_create_category(
                    conn=conn,
                    raw_category=item_cat_raw,
                    amount=item_amt,
                    create_missing=create_categories,
                    cache=cat_cache,
                )
                if cat_created:
                    result.categories_created += 1

                if is_transfer:
                    payee = raw_payee or (
                        f"Virement → {transfer_target}" if item_amt < 0 else f"Virement ← {transfer_target}"
                    )
                    source = "transfer"
                else:
                    payee = raw_payee or item_memo or "Opération Money"
                    source = "manual"

                memo_parts = []
                if check_num and check_num.lower() not in payee.lower() and check_num.lower() not in item_memo.lower():
                    memo_parts.append(f"Réf: {check_num}")
                if item_memo and item_memo != payee:
                    memo_parts.append(item_memo)
                final_memo = " · ".join(memo_parts)

                if cat_id is None and not is_transfer:
                    cat_id = match_category_by_text(conn, payee, final_memo, item_amt)

                tx_is_transfer = 1 if (
                    is_transfer
                    or is_transfer_category(conn, cat_id, payee=payee, memo=final_memo)
                    or is_internal_transfer_label(payee, final_memo)
                ) else 0

                base_fp = f"{tx_date}|{item_amt:.2f}|{payee}|{final_memo}|{check_num}|{split_tag}"
                occ_num = seen_fingerprints.get(base_fp, 0) + 1
                seen_fingerprints[base_fp] = occ_num
                fitid = "qif-" + hashlib.sha256(f"{base_fp}#{occ_num}".encode("utf-8")).hexdigest()[:24]

                cursor = conn.execute(
                    """
                    INSERT OR IGNORE INTO transactions (
                        account_id, category_id, date, payee, memo, amount, fitid, source, is_reconciled, is_transfer
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        account_id,
                        cat_id,
                        tx_date,
                        payee,
                        final_memo,
                        round(item_amt, 2),
                        fitid,
                        source,
                        is_reconciled,
                        tx_is_transfer,
                    ),
                )
                if cursor.rowcount > 0:
                    result.imported_count += 1
                else:
                    result.skipped_count += 1

    detect_cross_account_transfers(conn)
    return result
