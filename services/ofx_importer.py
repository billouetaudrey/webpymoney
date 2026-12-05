"""OFX bank statement importer with encoding pre-processing for French banks."""

from __future__ import annotations

import hashlib
import io
import re
import sqlite3
import unicodedata
import warnings
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

import chardet
from bs4 import XMLParsedAsHTMLWarning
from ofxparse import OfxParser

from database import match_category_by_text
from services.scheduler import advance_due_date, parse_iso_date

_STOPWORDS = {
    "PREL", "PRLV", "PRELEVEMENT", "PRELEVMNT", "VIREMENT", "VIR", "INST",
    "WEB", "CHEQUE", "CARTE", "PAIEMENT", "REGLEMENT", "FRANCE", "NORD",
    "CREDIT", "AGRICOLE", "MONSIEUR", "MADAME", "AUTO", "ESTIMATION",
    "PAR", "AVEC", "POUR", "LES", "DES", "UNE", "LIMITED", "EMIS",
}

_ENTITY_RE = re.compile(r"&(?!(?:amp|lt|gt|apos|quot|#\d+|#x[0-9a-fA-F]+);)")
_XML_ENCODING_RE = re.compile(
    r'(<\?xml[^>]*encoding=["\'])([^"\']+)(["\'][^>]*\?>)',
    re.IGNORECASE,
)
_OFX_ENCODING_RE = re.compile(r"^ENCODING\s*:.*$", re.IGNORECASE | re.MULTILINE)
_OFX_CHARSET_RE = re.compile(r"^CHARSET\s*:.*$", re.IGNORECASE | re.MULTILINE)


@dataclass
class OfxImportResult:
    """Summary of an OFX import operation."""

    imported_count: int
    skipped_count: int
    encoding_detected: str
    ofx_account_id: str
    statement_balance: float | None
    statement_date: str | None
    reconciled_existing_count: int = 0
    advanced_recurring_count: int = 0


def _extract_declared_encoding(header_text: str) -> str | None:
    """Extract declared encoding/charset from XML declaration or OFX SGML header."""
    xml_match = _XML_ENCODING_RE.search(header_text)
    if xml_match:
        return xml_match.group(2).strip().lower()

    charset_match = re.search(r"^CHARSET\s*:\s*([^\r\n]+)", header_text, re.IGNORECASE | re.MULTILINE)
    encoding_match = re.search(r"^ENCODING\s*:\s*([^\r\n]+)", header_text, re.IGNORECASE | re.MULTILINE)

    charset = charset_match.group(1).strip().lower() if charset_match else ""
    encoding = encoding_match.group(1).strip().lower() if encoding_match else ""

    if "utf-8" in encoding or "utf8" in encoding or "utf-8" in charset or "utf8" in charset:
        return "utf-8"
    if "8859-15" in charset or "latin-9" in charset or "latin9" in charset:
        return "iso-8859-15"
    if "1252" in charset or "windows-1252" in charset:
        return "cp1252"
    if "8859-1" in charset or "iso-8859-1" in charset or "latin-1" in charset:
        # Many French banks declare 8859-1 while actually emitting Windows-1252 bytes (e.g. €)
        return "cp1252"
    if "usascii" in encoding and charset in ("", "none"):
        return "cp1252"
    return None


def _decode_ofx_bytes(raw_bytes: bytes) -> tuple[str, str]:
    """Decode raw OFX bytes into Unicode text, returning (decoded_text, encoding_name)."""
    if not raw_bytes:
        return "", "utf-8"

    if raw_bytes.startswith(b"\xef\xbb\xbf"):
        return raw_bytes.decode("utf-8-sig"), "utf-8-sig"
    if raw_bytes.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw_bytes.decode("utf-16"), "utf-16"

    header_preview = raw_bytes[:1024].decode("latin-1", errors="replace")
    declared = _extract_declared_encoding(header_preview)
    has_non_ascii = any(b >= 0x80 for b in raw_bytes)

    # If the file contains non-ASCII bytes that strictly validate as UTF-8,
    # prefer UTF-8 unless the header explicitly asks for ISO-8859-15 and fails UTF-8.
    if has_non_ascii:
        try:
            text_utf8 = raw_bytes.decode("utf-8")
            if declared in (None, "utf-8") or "\ufffd" not in text_utf8:
                # Valid multi-byte UTF-8 sequences almost never occur by accident in French CP1252
                return text_utf8, "utf-8"
        except UnicodeDecodeError:
            pass

    candidates: list[str] = []
    if declared:
        candidates.append(declared)

    detected = chardet.detect(raw_bytes)
    chardet_enc = (detected.get("encoding") or "").lower()
    if chardet_enc and (detected.get("confidence") or 0.0) >= 0.65:
        if chardet_enc in ("iso-8859-1", "latin-1", "ascii"):
            chardet_enc = "cp1252"
        candidates.append(chardet_enc)

    candidates.extend(["utf-8", "cp1252", "iso-8859-15", "iso-8859-1"])

    seen: set[str] = set()
    for enc in candidates:
        if enc in seen:
            continue
        seen.add(enc)
        try:
            return raw_bytes.decode(enc), enc
        except (UnicodeDecodeError, LookupError):
            continue

    return raw_bytes.decode("cp1252", errors="replace"), "cp1252-lossy"


def preprocess_ofx_bytes(raw_bytes: bytes) -> tuple[bytes, str]:
    """Normalize OFX encoding headers, XML entities, and line endings into clean UTF-8 bytes."""
    text, detected_encoding = _decode_ofx_bytes(raw_bytes)

    # Normalize line endings and strip leading whitespace before XML/OFX header
    text = text.replace("\r\n", "\n").replace("\r", "\n").lstrip("\ufeff \t\n")

    # Rewrite or inject OFX header encoding/charset so ofxparse always decodes as UTF-8
    if _OFX_ENCODING_RE.search(text):
        text = _OFX_ENCODING_RE.sub("ENCODING:UTF-8", text, count=1)
        if _OFX_CHARSET_RE.search(text):
            text = _OFX_CHARSET_RE.sub("CHARSET:NONE", text, count=1)
    else:
        first_tag_idx = text.find("<")
        header_block = text[:first_tag_idx] if first_tag_idx != -1 else ""
        if "OFXHEADER" in header_block.upper():
            # Existing SGML header block missing ENCODING line
            text = (
                header_block.rstrip("\n")
                + "\nENCODING:UTF-8\nCHARSET:NONE\n\n"
                + (text[first_tag_idx:] if first_tag_idx != -1 else "")
            )
        else:
            # OFX v2 XML (or headerless OFX): prepend minimal UTF-8 header for ofxparse
            sgml_utf8_header = (
                "OFXHEADER:100\n"
                "DATA:OFXSGML\n"
                "VERSION:102\n"
                "SECURITY:NONE\n"
                "ENCODING:UTF-8\n"
                "CHARSET:NONE\n"
                "COMPRESSION:NONE\n"
                "OLDFILEUID:NONE\n"
                "NEWFILEUID:NONE\n\n"
            )
            text = sgml_utf8_header + text

    # Rewrite OFX v2 XML encoding declaration to UTF-8
    if _XML_ENCODING_RE.search(text):
        text = _XML_ENCODING_RE.sub(r"\1UTF-8\3", text, count=1)

    # Escape raw '&' characters often left unescaped by French banks in <NAME> or <MEMO>
    text = _ENTITY_RE.sub("&amp;", text)

    return text.encode("utf-8"), detected_encoding


def _normalize_tx_date(tx_date: Any) -> str:
    """Convert an ofxparse date/datetime object into YYYY-MM-DD string."""
    if isinstance(tx_date, datetime):
        return tx_date.strftime("%Y-%m-%d")
    if isinstance(tx_date, date):
        return tx_date.strftime("%Y-%m-%d")
    return datetime.now().strftime("%Y-%m-%d")


def _build_fitid(tx: Any, tx_date_str: str, amount: float, payee: str, memo: str) -> str:
    """Return transaction FITID or generate a deterministic fallback hash for deduplication."""
    raw_id = getattr(tx, "id", None)
    if raw_id and str(raw_id).strip():
        return str(raw_id).strip()
    payload = f"{tx_date_str}|{amount:.2f}|{payee}|{memo}".encode("utf-8")
    return "gen-" + hashlib.sha256(payload).hexdigest()[:24]


def _extract_tokens(text: str) -> set[str]:
    """Extract normalized alphanumeric tokens (>= 3 chars) excluding generic banking words."""
    normalized = unicodedata.normalize("NFD", (text or "").upper())
    ascii_text = "".join(ch for ch in normalized if unicodedata.category(ch) != "Mn")
    tokens = re.findall(r"[A-Z0-9]{3,}", ascii_text)
    return {t for t in tokens if t not in _STOPWORDS and not t.isdigit()}


def _score_candidate(
    ofx_dt: date,
    ofx_amt: float,
    ofx_tokens: set[str],
    cand_dt: date,
    cand_amt: float,
    cand_tokens: set[str],
    day_diff: int,
    bonus: int = 0,
) -> int | None:
    """Score similarity between an OFX entry and a candidate transaction/rule; None if incompatible."""
    if (ofx_amt >= 0) != (cand_amt >= 0):
        return None

    amt_diff = abs(ofx_amt - cand_amt)
    exact_amt = amt_diff <= 0.01
    close_amt = amt_diff <= max(15.0, abs(cand_amt) * 0.25)
    overlap = len(ofx_tokens & cand_tokens)

    if not exact_amt and not (close_amt and overlap >= 1):
        return None

    score = bonus - day_diff
    if exact_amt:
        score += 20
    elif close_amt:
        score += 5
    score += overlap * 12

    # Require either exact amount or meaningful text overlap
    if score < 12:
        return None
    return score


def import_ofx_file(
    conn: sqlite3.Connection,
    raw_bytes: bytes,
    account_id: int,
    filename: str = "statement.ofx",
    smart_reconcile: bool = True,
) -> OfxImportResult:
    """Parse an OFX file and insert/reconcile transactions into the target account."""
    clean_bytes, encoding_detected = preprocess_ofx_bytes(raw_bytes)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", XMLParsedAsHTMLWarning)
        ofx = OfxParser.parse(io.BytesIO(clean_bytes))

    ofx_accounts = list(getattr(ofx, "accounts", []) or [])
    if not ofx_accounts and getattr(ofx, "account", None) is not None:
        ofx_accounts = [ofx.account]

    if not ofx_accounts:
        raise ValueError("Aucun compte bancaire trouvé dans ce fichier OFX.")

    imported_count = 0
    skipped_count = 0
    reconciled_existing_count = 0
    advanced_recurring_count = 0
    ofx_account_id = ""
    statement_balance: float | None = None
    statement_date: str | None = None

    for ofx_acc in ofx_accounts:
        if not ofx_account_id:
            ofx_account_id = str(getattr(ofx_acc, "account_id", "") or "").strip()

        statement = getattr(ofx_acc, "statement", None)
        if statement is None:
            continue

        if getattr(statement, "balance", None) is not None:
            try:
                statement_balance = float(statement.balance)
            except (TypeError, ValueError):
                statement_balance = None

        if getattr(statement, "balance_date", None) is not None:
            statement_date = _normalize_tx_date(statement.balance_date)

        for tx in getattr(statement, "transactions", []) or []:
            tx_date_str = _normalize_tx_date(getattr(tx, "date", None))
            tx_dt = parse_iso_date(tx_date_str)
            try:
                amount = round(float(tx.amount), 2)
            except (TypeError, ValueError):
                continue

            raw_payee = (getattr(tx, "payee", "") or "").strip()
            raw_memo = (getattr(tx, "memo", "") or "").strip()
            payee = raw_payee or raw_memo or "Opération bancaire"
            memo = "" if raw_memo == payee else raw_memo
            fitid = _build_fitid(tx, tx_date_str, amount, payee, memo)

            # Fast FITID deduplication check before smart matching
            already_exists = conn.execute(
                "SELECT id FROM transactions WHERE account_id = ? AND fitid = ?",
                (account_id, fitid),
            ).fetchone()
            if already_exists:
                skipped_count += 1
                continue

            category_id = match_category_by_text(conn, payee, memo, amount)
            ofx_tokens = _extract_tokens(f"{payee} {memo}")

            if smart_reconcile:
                # 1) Try matching an existing unreconciled recurring/manual transaction within +-10 days
                existing_cands = conn.execute(
                    """
                    SELECT id, date, payee, memo, amount, category_id, source
                    FROM transactions
                    WHERE account_id = ?
                      AND is_reconciled = 0
                      AND (fitid IS NULL OR fitid = '')
                      AND source IN ('recurring', 'manual')
                    """,
                    (account_id,),
                ).fetchall()

                best_tx = None
                best_tx_score = -1
                for cand in existing_cands:
                    cand_dt = parse_iso_date(cand["date"])
                    day_diff = abs((tx_dt - cand_dt).days)
                    if day_diff > 10:
                        continue
                    cand_tokens = _extract_tokens(f"{cand['payee']} {cand['memo']}")
                    score = _score_candidate(
                        tx_dt,
                        amount,
                        ofx_tokens,
                        cand_dt,
                        float(cand["amount"]),
                        cand_tokens,
                        day_diff,
                        bonus=6 if cand["source"] == "recurring" else 0,
                    )
                    if score is not None and score > best_tx_score:
                        best_tx_score = score
                        best_tx = cand

                if best_tx is not None:
                    final_cat = best_tx["category_id"] or category_id
                    final_memo = memo or best_tx["memo"] or ""
                    conn.execute(
                        """
                        UPDATE transactions
                        SET date = ?, payee = ?, memo = ?, amount = ?, category_id = ?,
                            fitid = ?, source = 'ofx', is_reconciled = 1
                        WHERE id = ?
                        """,
                        (tx_date_str, payee, final_memo, amount, final_cat, fitid, best_tx["id"]),
                    )
                    reconciled_existing_count += 1
                    continue

                # 2) Try matching an upcoming active recurring rule arriving early/late (-7 to +15 days)
                rule_cands = conn.execute(
                    """
                    SELECT id, category_id, payee, memo, amount, frequency, day_of_month,
                           start_date, end_date, next_due_date
                    FROM recurring_transactions
                    WHERE account_id = ? AND is_active = 1
                    """,
                    (account_id,),
                ).fetchall()

                best_rule = None
                best_rule_score = -1
                for rule in rule_cands:
                    due_dt = parse_iso_date(rule["next_due_date"])
                    delta_days = (due_dt - tx_dt).days  # positive = arrived early in OFX
                    if delta_days < -7 or delta_days > 15:
                        continue
                    rule_tokens = _extract_tokens(f"{rule['payee']} {rule['memo']}")
                    score = _score_candidate(
                        tx_dt,
                        amount,
                        ofx_tokens,
                        due_dt,
                        float(rule["amount"]),
                        rule_tokens,
                        abs(delta_days),
                        bonus=4,
                    )
                    if score is not None and score > best_rule_score:
                        best_rule_score = score
                        best_rule = rule

                if best_rule is not None:
                    final_cat = best_rule["category_id"] or category_id
                    conn.execute(
                        """
                        INSERT INTO transactions (
                            account_id, category_id, recurring_id, date, payee, memo,
                            amount, fitid, source, is_reconciled
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'ofx', 1)
                        """,
                        (
                            account_id,
                            final_cat,
                            best_rule["id"],
                            tx_date_str,
                            payee,
                            memo,
                            amount,
                            fitid,
                        ),
                    )
                    due_dt = parse_iso_date(best_rule["next_due_date"])
                    anchor_day = best_rule["day_of_month"] or parse_iso_date(best_rule["start_date"]).day
                    next_due = advance_due_date(due_dt, best_rule["frequency"], anchor_day)
                    end_dt = parse_iso_date(best_rule["end_date"]) if best_rule["end_date"] else None
                    still_active = 0 if (end_dt is not None and next_due > end_dt) else 1
                    conn.execute(
                        """
                        UPDATE recurring_transactions
                        SET next_due_date = ?, last_generated_date = ?, is_active = ?
                        WHERE id = ?
                        """,
                        (next_due.isoformat(), tx_date_str, still_active, best_rule["id"]),
                    )
                    imported_count += 1
                    advanced_recurring_count += 1
                    continue

            cursor = conn.execute(
                """
                INSERT OR IGNORE INTO transactions (
                    account_id, category_id, date, payee, memo, amount, fitid, source, is_reconciled
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, 'ofx', 0)
                """,
                (account_id, category_id, tx_date_str, payee, memo, amount, fitid),
            )
            if cursor.rowcount > 0:
                imported_count += 1
            else:
                skipped_count += 1

    # Save OFX account number on the account if it was empty
    if ofx_account_id:
        conn.execute(
            """
            UPDATE accounts
            SET account_number = ?
            WHERE id = ? AND (account_number IS NULL OR account_number = '')
            """,
            (ofx_account_id, account_id),
        )

    conn.execute(
        """
        INSERT INTO ofx_imports (
            account_id, filename, encoding_detected, imported_count, skipped_count, statement_balance
        )
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (account_id, filename, encoding_detected, imported_count, skipped_count, statement_balance),
    )

    return OfxImportResult(
        imported_count=imported_count,
        skipped_count=skipped_count,
        encoding_detected=encoding_detected,
        ofx_account_id=ofx_account_id,
        statement_balance=statement_balance,
        statement_date=statement_date,
        reconciled_existing_count=reconciled_existing_count,
        advanced_recurring_count=advanced_recurring_count,
    )
