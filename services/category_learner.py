"""Automatic merchant pattern extraction and category learning for WebPyMoney."""

from __future__ import annotations

import re
import sqlite3
import unicodedata
from typing import Any

GENERIC_PAYMENT_PREFIXES = (
    "paiement par carte",
    "paiement carte",
    "carte bancaire",
    "carte",
    "cb",
    "prlv sepa",
    "prelevement sepa",
    "prlv",
    "prelevement",
    "vir sepa",
    "vir inst",
    "virement sepa",
    "virement instantane",
    "virement",
    "vir",
    "avoir",
    "remise",
    "cheque",
    "chq",
    "facture",
    "fac",
    "echeance",
    "ech",
    "retrait dab",
    "dab",
)

IGNORED_GENERIC_PATTERNS = {
    "divers",
    "virement",
    "retrait",
    "retrait dab",
    "cheque",
    "remise cheque",
    "paypal",
    "sumup",
    "lydia",
    "wero",
    "paylib",
    "apple pay",
    "google pay",
}

FALLBACK_CATEGORY_NAMES = {"Divers", "Autres revenus"}


def _norm(text: str) -> str:
    decomposed = unicodedata.normalize("NFD", str(text or ""))
    stripped = "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")
    return re.sub(r"\s+", " ", stripped).strip().lower()


def extract_merchant_pattern(payee: str, memo: str = "") -> str:
    """Normalize a French bank label into a clean, reusable merchant signature."""
    raw = _norm(payee) or _norm(memo)
    if not raw:
        return ""

    agg_match = re.search(r"\b(?:paypal|sumup|izettle|zettle|sq)\s*[\*\-]\s*(.+)$", raw)
    if agg_match:
        raw = agg_match.group(1).strip()

    changed = True
    while changed:
        changed = False
        for prefix in GENERIC_PAYMENT_PREFIXES:
            if raw.startswith(prefix + " "):
                raw = raw[len(prefix) :].strip()
                changed = True

    raw = re.sub(r"\b\d{1,2}[/-]\d{1,2}(?:[/-]\d{2,4})?\b", " ", raw)
    raw = re.sub(r"\b\d{4}-\d{2}-\d{2}\b", " ", raw)
    raw = re.sub(r"\b(?:x+|\*+)\d{3,6}\b", " ", raw)
    raw = re.sub(r"\bfr\d{2}[a-z0-9]{10,}\b", " ", raw)
    raw = re.sub(r"\b\d{4,}\b", " ", raw)
    raw = re.sub(r"[^a-z0-9\s&'.-]", " ", raw)
    raw = re.sub(r"\s+", " ", raw).strip(" -.*'")

    tokens = [t for t in raw.split() if len(t) > 1 or t.isdigit()]
    pattern = " ".join(tokens[:4]).strip()

    if len(pattern) < 3 or pattern.isdigit() or pattern in IGNORED_GENERIC_PATTERNS:
        return ""
    return pattern


def learn_category_from_transaction(
    conn: sqlite3.Connection,
    *,
    payee: str,
    memo: str = "",
    amount: float,
    category_id: int | None,
) -> bool:
    """Record or update a learned (merchant_pattern, sign) -> category_id rule."""
    if not category_id:
        return False

    cat = conn.execute(
        "SELECT id, name, type FROM categories WHERE id = ?",
        (category_id,),
    ).fetchone()
    if not cat or cat["name"] in FALLBACK_CATEGORY_NAMES or cat["type"] == "transfer":
        return False

    pattern = extract_merchant_pattern(payee, memo)
    if not pattern:
        return False

    tx_sign = "income" if float(amount) >= 0 else "expense"
    conn.execute(
        """
        INSERT INTO category_rules (pattern, tx_sign, category_id, hit_count, last_used_at)
        VALUES (?, ?, ?, 1, datetime('now'))
        ON CONFLICT(pattern, tx_sign) DO UPDATE SET
            category_id = excluded.category_id,
            hit_count = category_rules.hit_count + 1,
            last_used_at = datetime('now')
        """,
        (pattern, tx_sign, int(category_id)),
    )
    return True


def match_learned_category(
    conn: sqlite3.Connection,
    payee: str,
    memo: str,
    amount: float,
) -> int | None:
    """Return learned category_id if a high-confidence rule matches the transaction."""
    tx_sign = "income" if float(amount) >= 0 else "expense"
    extracted = extract_merchant_pattern(payee, memo)
    combined = _norm(f"{payee} {memo}")

    if extracted:
        exact = conn.execute(
            "SELECT category_id FROM category_rules WHERE pattern = ? AND tx_sign = ?",
            (extracted, tx_sign),
        ).fetchone()
        if exact:
            return int(exact["category_id"])

    rules = conn.execute(
        """
        SELECT pattern, category_id
        FROM category_rules
        WHERE tx_sign = ?
        ORDER BY LENGTH(pattern) DESC, hit_count DESC
        """,
        (tx_sign,),
    ).fetchall()

    for rule in rules:
        pat = rule["pattern"]
        if len(pat) >= 4 and (pat == extracted or pat in combined):
            return int(rule["category_id"])

    return None


def learn_from_existing_transactions(conn: sqlite3.Connection) -> int:
    """Scan existing user-categorized transactions to bootstrap learned rules."""
    rows = conn.execute(
        """
        SELECT t.payee, t.memo, t.amount, t.category_id
        FROM transactions t
        JOIN categories c ON c.id = t.category_id
        WHERE COALESCE(t.is_transfer, 0) = 0
          AND c.type != 'transfer'
          AND c.name NOT IN ('Divers', 'Autres revenus')
        ORDER BY t.date ASC, t.id ASC
        """
    ).fetchall()

    learned = 0
    for r in rows:
        if learn_category_from_transaction(
            conn,
            payee=r["payee"],
            memo=r["memo"],
            amount=float(r["amount"]),
            category_id=int(r["category_id"]),
        ):
            learned += 1
    return learned


def reapply_rules_to_uncategorized(conn: sqlite3.Connection) -> int:
    """Re-classify transactions currently in 'Divers' or 'Autres revenus' using learned & keyword rules."""
    from database import match_category_by_text

    rows = conn.execute(
        """
        SELECT t.id, t.payee, t.memo, t.amount, t.category_id
        FROM transactions t
        LEFT JOIN categories c ON c.id = t.category_id
        WHERE COALESCE(t.is_transfer, 0) = 0
          AND (t.category_id IS NULL OR c.name IN ('Divers', 'Autres revenus'))
        """
    ).fetchall()

    updated = 0
    for r in rows:
        new_cat = match_category_by_text(conn, r["payee"], r["memo"], float(r["amount"]))
        if new_cat and new_cat != r["category_id"]:
            conn.execute(
                "UPDATE transactions SET category_id = ? WHERE id = ?",
                (new_cat, int(r["id"])),
            )
            updated += 1
    return updated


def list_learned_rules(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT r.id, r.pattern, r.tx_sign, r.category_id, r.hit_count, r.last_used_at,
               c.name AS category_name, c.color AS category_color, c.icon AS category_icon
        FROM category_rules r
        JOIN categories c ON c.id = r.category_id
        ORDER BY r.hit_count DESC, r.last_used_at DESC
        """
    ).fetchall()
    return [dict(r) for r in rows]
