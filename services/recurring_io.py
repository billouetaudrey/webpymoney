"""CSV export, template generation, and bulk import for recurring schedules (mensualités)."""

from __future__ import annotations

import csv
import io
import re
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

import chardet

from services.scheduler import parse_iso_date, encode_frequency_spec, format_frequency_label, is_valid_frequency

CSV_HEADERS = [
    "compte",
    "type",
    "libelle",
    "montant",
    "frequence",
    "categorie",
    "date_debut",
    "date_fin",
    "prochaine_echeance",
    "auto",
    "actif",
    "memo",
]

_FREQ_EXPORT_LABELS = {
    "weekly": "hebdomadaire",
    "biweekly": "bimensuel",
    "monthly": "mensuel",
    "quarterly": "trimestriel",
    "yearly": "annuel",
    "biennial": "tous les 2 ans",
    "bimonthly": "bimestriel",
    "fourmonthly": "quadrimestriel",
    "semiannual": "semestriel",
}

_FREQ_IMPORT_MAP = {
    "weekly": "weekly",
    "hebdomadaire": "weekly",
    "hebdo": "weekly",
    "semaine": "weekly",
    "biweekly": "biweekly",
    "bimensuel": "biweekly",
    "bimensuelle": "biweekly",
    "quinzaine": "biweekly",
    "14j": "biweekly",
    "monthly": "monthly",
    "mensuel": "monthly",
    "mensuelle": "monthly",
    "mois": "monthly",
    "quarterly": "quarterly",
    "trimestriel": "quarterly",
    "trimestrielle": "quarterly",
    "trimestre": "quarterly",
    "yearly": "yearly",
    "annuel": "yearly",
    "annuelle": "yearly",
    "an": "yearly",
    "biennial": "biennial",
    "biennal": "biennial",
    "biennale": "biennial",
    "bisannuel": "biennial",
    "bisannuelle": "biennial",
    "tous les 2 ans": "biennial",
    "2 ans": "biennial",
    "2ans": "biennial",
    "bimonthly": "bimonthly",
    "bimestriel": "bimonthly",
    "bimestrielle": "bimonthly",
    "tous les 2 mois": "bimonthly",
    "2 mois": "bimonthly",
    "2mois": "bimonthly",
    "fourmonthly": "fourmonthly",
    "quadrimestriel": "fourmonthly",
    "quadrimestrielle": "fourmonthly",
    "tous les 4 mois": "fourmonthly",
    "4 mois": "fourmonthly",
    "4mois": "fourmonthly",
    "semiannual": "semiannual",
    "semestriel": "semiannual",
    "semestrielle": "semiannual",
    "tous les 6 mois": "semiannual",
    "6 mois": "semiannual",
    "6mois": "semiannual",
}

def _format_freq_export(code: str) -> str:
    clean = (code or "").strip()
    if clean in _FREQ_EXPORT_LABELS:
        return _FREQ_EXPORT_LABELS[clean]
    return format_frequency_label(clean).lower()


def _parse_freq_import(raw: str) -> str | None:
    clean = re.sub(r"\s+", " ", (raw or "").strip().lower())
    if not clean:
        return None
    if clean in _FREQ_IMPORT_MAP:
        return _FREQ_IMPORT_MAP[clean]
    if is_valid_frequency(clean):
        return clean
    m = re.match(
        r"^(?:tous les|toutes les|chaque|every)?\s*([1-9]\d{0,3})\s*"
        r"(jours?|j|semaines?|sem|mois|ans?|ann[eé]es?|days?|weeks?|months?|years?)$",
        clean,
    )
    if m:
        try:
            return encode_frequency_spec(m.group(1), m.group(2))
        except ValueError:
            return None
    return None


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


@dataclass
class RecurringImportResult:
    """Summary of a bulk recurring CSV import."""

    imported_count: int
    skipped_count: int
    categories_created: int
    materialized_count: int
    errors: list[str]


def _decode_csv_bytes(raw_bytes: bytes) -> str:
    """Decode CSV bytes supporting UTF-8 BOM, UTF-8, Windows-1252 (Excel FR), and ISO-8859-1."""
    if not raw_bytes:
        return ""
    if raw_bytes.startswith(b"\xef\xbb\xbf"):
        return raw_bytes.decode("utf-8-sig")
    if raw_bytes.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw_bytes.decode("utf-16")
    try:
        return raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        pass
    detected = chardet.detect(raw_bytes)
    enc = (detected.get("encoding") or "").lower()
    if enc in ("iso-8859-1", "latin-1", "ascii", ""):
        enc = "cp1252"
    for candidate in (enc, "cp1252", "iso-8859-15", "iso-8859-1"):
        try:
            return raw_bytes.decode(candidate)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw_bytes.decode("cp1252", errors="replace")


def _parse_bool(raw: str, default: bool = True) -> bool:
    val = (raw or "").strip().lower()
    if not val:
        return default
    if val in ("1", "oui", "o", "yes", "y", "true", "vrai", "actif", "auto"):
        return True
    if val in ("0", "non", "n", "no", "false", "faux", "inactif", "manuel"):
        return False
    return default


def _parse_amount(raw: str) -> float | None:
    text = re.sub(r"[^\d,.\-+]", "", (raw or "").strip())
    if not text or text in ("-", "+"):
        return None
    if "," in text and "." in text:
        if text.rfind(",") > text.rfind("."):
            text = text.replace(".", "").replace(",", ".")
        else:
            text = text.replace(",", "")
    elif "," in text:
        text = text.replace(",", ".")
    try:
        return round(float(text), 2)
    except ValueError:
        return None


def _parse_date_str(raw: str) -> date | None:
    text = (raw or "").strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y", "%d/%m/%y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def _normalize_header(h: str) -> str:
    clean = (h or "").strip().lower()
    replacements = {
        "é": "e",
        "è": "e",
        "ê": "e",
        "à": "a",
        "â": "a",
        "î": "i",
        "ô": "o",
        "û": "u",
        "ç": "c",
    }
    for src, dst in replacements.items():
        clean = clean.replace(src, dst)
    clean = re.sub(r"[\s\-]+", "_", clean)
    aliases = {
        "account": "compte",
        "nom_compte": "compte",
        "tiers": "libelle",
        "payee": "libelle",
        "nom": "libelle",
        "amount": "montant",
        "frequency": "frequence",
        "category": "categorie",
        "start_date": "date_debut",
        "debut": "date_debut",
        "end_date": "date_fin",
        "fin": "date_fin",
        "next_due_date": "prochaine_echeance",
        "echeance": "prochaine_echeance",
        "auto_create": "auto",
        "automatique": "auto",
        "is_active": "actif",
        "statut": "actif",
        "notes": "memo",
        "note": "memo",
    }
    return aliases.get(clean, clean)


def export_recurring_csv(conn: sqlite3.Connection) -> bytes:
    """Export all recurring rules from SQLite into a UTF-8-BOM semicolon-delimited CSV."""
    rows = conn.execute(
        """
        SELECT
            r.*,
            a.name AS account_name,
            COALESCE(c.name, '') AS category_name
        FROM recurring_transactions r
        JOIN accounts a ON a.id = r.account_id
        LEFT JOIN categories c ON c.id = r.category_id
        ORDER BY r.is_active DESC, r.next_due_date ASC, r.id ASC
        """
    ).fetchall()

    buf = io.StringIO()
    writer = csv.writer(buf, delimiter=";", lineterminator="\n")
    writer.writerow(CSV_HEADERS)

    for r in rows:
        amt = float(r["amount"])
        tx_type = "revenu" if amt >= 0 else "depense"
        writer.writerow(
            [
                r["account_name"],
                tx_type,
                r["payee"],
                f"{abs(amt):.2f}".replace(".", ","),
                _format_freq_export(r["frequency"]),
                r["category_name"],
                parse_iso_date(r["start_date"]).strftime("%d/%m/%Y"),
                parse_iso_date(r["end_date"]).strftime("%d/%m/%Y") if r["end_date"] else "",
                parse_iso_date(r["next_due_date"]).strftime("%d/%m/%Y"),
                "oui" if r["auto_create"] else "non",
                "oui" if r["is_active"] else "non",
                r["memo"] or "",
            ]
        )

    return ("\ufeff" + buf.getvalue()).encode("utf-8")


def generate_recurring_template_csv(account_name: str = "Compte Courant") -> bytes:
    """Generate a ready-to-fill sample CSV template for importing N recurring items."""
    today = date.today()
    sample_start = today.replace(day=1).strftime("%d/%m/%Y")
    salary_date = today.replace(day=min(28, today.day)).strftime("%d/%m/%Y")
    next_year_end = today.replace(year=today.year + 2, month=12, day=31).strftime("%d/%m/%Y")

    buf = io.StringIO()
    writer = csv.writer(buf, delimiter=";", lineterminator="\n")
    writer.writerow(CSV_HEADERS)
    writer.writerows(
        [
            [account_name, "revenu", "Salaire", "2500,00", "mensuel", "Salaire & Revenus", salary_date, "", "", "oui", "oui", "Virement employeur"],
            [account_name, "depense", "Loyer Appartement", "850,00", "mensuel", "Logement & Loyer", sample_start, "", "", "oui", "oui", "Loyer mensuel"],
            [account_name, "depense", "Électricité EDF", "95,50", "mensuel", "Factures & Énergie", sample_start, "", "", "oui", "oui", "Échéancier mensuel"],
            [account_name, "depense", "Abonnement Streaming", "13,49", "mensuel", "Abonnements & Multimédia", sample_start, "", "", "oui", "oui", ""],
            [account_name, "depense", "Assurance Auto", "420,00", "annuel", "Transport & Carburant", sample_start, next_year_end, "", "oui", "oui", "Cotisation annuelle"],
        ]
    )
    return ("\ufeff" + buf.getvalue()).encode("utf-8")


def import_recurring_csv(
    conn: sqlite3.Connection,
    raw_bytes: bytes,
    default_account_id: int | None = None,
    create_categories: bool = True,
    skip_duplicates: bool = True,
) -> RecurringImportResult:
    """Import N recurring income/expense schedules from a CSV file."""
    text = _decode_csv_bytes(raw_bytes)
    lines = [ln for ln in text.splitlines() if ln.strip() and not ln.strip().startswith("#")]
    if len(lines) < 2:
        raise ValueError("Le fichier CSV doit contenir une ligne d'en-tête et au moins une mensualité.")

    header_line = lines[0]
    delimiter = ";" if header_line.count(";") >= header_line.count(",") else ","

    reader = csv.reader(lines, delimiter=delimiter)
    raw_headers = next(reader)
    headers = [_normalize_header(h) for h in raw_headers]

    if "libelle" not in headers or "montant" not in headers:
        raise ValueError(
            "En-têtes requis introuvables : le fichier doit contenir au minimum 'libelle' et 'montant'."
        )

    # Build lookup caches
    acc_rows = conn.execute(
        "SELECT id, name FROM accounts WHERE is_archived = 0 ORDER BY id ASC"
    ).fetchall()
    acc_by_name = {r["name"].strip().lower(): int(r["id"]) for r in acc_rows}
    if default_account_id is None and acc_rows:
        default_account_id = int(acc_rows[0]["id"])

    cat_rows = conn.execute("SELECT id, name FROM categories").fetchall()
    cat_by_name = {r["name"].strip().lower(): int(r["id"]) for r in cat_rows}

    imported = 0
    skipped = 0
    categories_created = 0
    errors: list[str] = []
    today = date.today()

    for line_num, row_values in enumerate(reader, start=2):
        if not any(v.strip() for v in row_values):
            continue

        row = {
            headers[i]: row_values[i].strip() if i < len(row_values) else ""
            for i in range(len(headers))
        }

        payee = row.get("libelle", "").strip()
        raw_amt = _parse_amount(row.get("montant", ""))
        if not payee or raw_amt is None or raw_amt == 0:
            errors.append(f"Ligne {line_num} ignorée : libellé ou montant invalide.")
            skipped += 1
            continue

        # Determine sign from 'type' column if provided, else from amount sign
        raw_type = row.get("type", "").strip().lower()
        if raw_type in ("revenu", "income", "credit", "crédit", "+"):
            signed_amount = abs(raw_amt)
        elif raw_type in ("depense", "dépense", "expense", "debit", "débit", "-"):
            signed_amount = -abs(raw_amt)
        else:
            signed_amount = raw_amt

        # Frequency
        raw_freq = row.get("frequence", "mensuel").strip().lower() or "mensuel"
        frequency = _parse_freq_import(raw_freq)
        if not frequency:
            errors.append(f"Ligne {line_num} ({payee}) ignorée : fréquence inconnue « {raw_freq} ».")
            skipped += 1
            continue

        # Account resolution
        acc_name = row.get("compte", "").strip().lower()
        account_id = acc_by_name.get(acc_name) if acc_name else default_account_id
        if account_id is None:
            account_id = default_account_id
        if account_id is None:
            errors.append(f"Ligne {line_num} ({payee}) ignorée : aucun compte disponible.")
            skipped += 1
            continue

        # Category resolution
        cat_name = row.get("categorie", "").strip()
        category_id: int | None = None
        if cat_name:
            cat_key = cat_name.lower()
            if cat_key in cat_by_name:
                category_id = cat_by_name[cat_key]
            elif create_categories:
                cat_type = "income" if signed_amount >= 0 else "expense"
                color = _CATEGORY_PALETTE[sum(ord(c) for c in cat_name) % len(_CATEGORY_PALETTE)]
                cur = conn.execute(
                    """
                    INSERT INTO categories (name, type, color, icon, monthly_budget, keywords)
                    VALUES (?, ?, ?, 'bi-tag', 0.0, '')
                    """,
                    (cat_name, cat_type, color),
                )
                category_id = int(cur.lastrowid)
                cat_by_name[cat_key] = category_id
                categories_created += 1

        # Dates
        start_dt = _parse_date_str(row.get("date_debut", "")) or today
        end_dt = _parse_date_str(row.get("date_fin", ""))
        next_due_dt = _parse_date_str(row.get("prochaine_echeance", "")) or start_dt

        auto_create = 1 if _parse_bool(row.get("auto", ""), default=True) else 0
        is_active = 1 if _parse_bool(row.get("actif", ""), default=True) else 0
        memo = row.get("memo", "").strip()

        if skip_duplicates:
            dup = conn.execute(
                """
                SELECT id FROM recurring_transactions
                WHERE account_id = ? AND LOWER(payee) = ? AND ABS(amount - ?) < 0.01 AND frequency = ?
                LIMIT 1
                """,
                (account_id, payee.lower(), signed_amount, frequency),
            ).fetchone()
            if dup:
                skipped += 1
                continue

        conn.execute(
            """
            INSERT INTO recurring_transactions (
                account_id, category_id, payee, memo, amount, frequency,
                day_of_month, start_date, end_date, next_due_date, auto_create, is_active
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                account_id,
                category_id,
                payee,
                memo,
                round(signed_amount, 2),
                frequency,
                start_dt.day,
                start_dt.isoformat(),
                end_dt.isoformat() if end_dt else None,
                next_due_dt.isoformat(),
                auto_create,
                is_active,
            ),
        )
        imported += 1

    return RecurringImportResult(
        imported_count=imported,
        skipped_count=skipped,
        categories_created=categories_created,
        materialized_count=0,
        errors=errors,
    )
