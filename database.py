"""SQLite database management and data access helpers for WebPyMoney."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import unicodedata
from contextlib import contextmanager
from datetime import date
from typing import Any, Iterator

DEFAULT_DB_PATH = os.environ.get(
    "WEBPYMONEY_DB_PATH",
    os.environ.get(
        "PYMONEY_DB_PATH",
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "pymoney.db"),
    ),
)

DEFAULT_CATEGORIES: list[tuple[str, str, str, str, float, str]] = [
    # (name, type, color, icon, monthly_budget, keywords)
    ("Salaire & Revenus", "income", "#198754", "bi-cash-stack", 0.0, "salaire,paie,virement employeur,caf,prime"),
    ("Remboursements", "income", "#20c997", "bi-arrow-return-left", 0.0, "remboursement,cpam,mutuelle,secu"),
    ("Autres revenus", "income", "#0dcaf0", "bi-plus-circle", 0.0, "dividende,interet,vente"),
    ("Logement & Loyer", "expense", "#0d6efd", "bi-house-door", 900.0, "loyer,foncier,syndic,bail,assurance habitation"),
    ("Alimentation & Courses", "expense", "#fd7e14", "bi-cart4", 450.0, "carrefour,leclerc,auchan,lidl,intermarche,monoprix,super u,boulangerie,franprix,picard,courses"),
    ("Restaurants & Sorties", "expense", "#e83e8c", "bi-cup-hot", 150.0, "restaurant,ubereats,deliveroo,cafe,bar,cinema,mcdo,burger"),
    ("Transport & Carburant", "expense", "#6f42c1", "bi-fuel-pump", 180.0, "sncf,ratp,navigo,total,esso,shell,autoroute,peage,uber,parking,essence"),
    ("Factures & Énergie", "expense", "#ffc107", "bi-lightning-charge", 200.0, "edf,engie,totalenergies,eau,veolia,orange,sfr,free,bouygues,internet"),
    ("Santé & Pharmacie", "expense", "#dc3545", "bi-heart-pulse", 80.0, "pharmacie,doctolib,medecin,dentiste,hopital,optique"),
    ("Abonnements & Multimédia", "expense", "#6610f2", "bi-collection-play", 60.0, "netflix,spotify,amazon prime,apple,google,canal,disney,abonnement"),
    ("Shopping & Équipement", "expense", "#d63384", "bi-bag", 120.0, "amazon,fnac,decathlon,ikea,zara,leroy merlin,darty"),
    ("Impôts & Taxes", "expense", "#495057", "bi-bank", 0.0, "dgfip,impots,tresor public,taxe"),
    ("Frais bancaires", "expense", "#adb5bd", "bi-credit-card", 15.0, "cotisation carte,frais bancaire,commission,agios"),
    ("Épargne & Placements", "expense", "#198754", "bi-piggy-bank", 300.0, "livret,pea,assurance vie,epargne"),
    ("Virement interne", "transfer", "#6c757d", "bi-arrow-left-right", 0.0, "virement interne,vir interne"),
    ("Divers", "expense", "#6c757d", "bi-three-dots", 100.0, ""),
]


def get_connection(db_path: str | None = None) -> sqlite3.Connection:
    """Create a configured SQLite connection with Row factory and foreign keys enabled."""
    path = db_path or DEFAULT_DB_PATH
    parent_dir = os.path.dirname(os.path.abspath(path))
    if parent_dir:
        os.makedirs(parent_dir, exist_ok=True)
    conn = sqlite3.connect(path, detect_types=sqlite3.PARSE_DECLTYPES)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA journal_mode = WAL;")
    return conn


@contextmanager
def db_session(db_path: str | None = None) -> Iterator[sqlite3.Connection]:
    """Context manager yielding a SQLite connection with automatic commit/rollback."""
    conn = get_connection(db_path)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db(db_path: str | None = None) -> None:
    """Initialize SQLite schema, indexes, and default seed data if empty."""
    with db_session(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS accounts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                bank_name TEXT NOT NULL DEFAULT '',
                account_number TEXT NOT NULL DEFAULT '',
                account_type TEXT NOT NULL DEFAULT 'checking'
                    CHECK (account_type IN ('checking', 'savings', 'credit', 'cash', 'investment')),
                currency TEXT NOT NULL DEFAULT 'EUR',
                initial_balance REAL NOT NULL DEFAULT 0.0,
                color TEXT NOT NULL DEFAULT '#0d6efd',
                is_archived INTEGER NOT NULL DEFAULT 0,
                woob_account_id TEXT,
                woob_backend_name TEXT,
                consent_expires_at TEXT,
                last_synced_at TEXT,
                sync_status TEXT NOT NULL DEFAULT 'ok',
                sync_error TEXT,
                show_savings_capacity INTEGER NOT NULL DEFAULT 0,
                is_savings INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS categories (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                type TEXT NOT NULL DEFAULT 'expense'
                    CHECK (type IN ('expense', 'income', 'transfer')),
                color TEXT NOT NULL DEFAULT '#6c757d',
                icon TEXT NOT NULL DEFAULT 'bi-tag',
                monthly_budget REAL NOT NULL DEFAULT 0.0,
                keywords TEXT NOT NULL DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS recurring_transactions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id INTEGER NOT NULL,
                category_id INTEGER,
                transfer_group_id TEXT,
                payee TEXT NOT NULL,
                memo TEXT NOT NULL DEFAULT '',
                amount REAL NOT NULL,
                frequency TEXT NOT NULL DEFAULT 'monthly'
                    CHECK (frequency IN ('weekly', 'biweekly', 'monthly', 'bimonthly', 'quarterly', 'fourmonthly', 'semiannual', 'yearly', 'biennial') OR frequency GLOB 'every:[1-9]*:*'),
                day_of_month INTEGER,
                start_date TEXT NOT NULL,
                end_date TEXT,
                next_due_date TEXT NOT NULL,
                last_generated_date TEXT,
                auto_create INTEGER NOT NULL DEFAULT 1,
                is_active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                FOREIGN KEY (account_id) REFERENCES accounts(id) ON DELETE CASCADE,
                FOREIGN KEY (category_id) REFERENCES categories(id) ON DELETE SET NULL
            );

            CREATE TABLE IF NOT EXISTS transactions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id INTEGER NOT NULL,
                category_id INTEGER,
                recurring_id INTEGER,
                pending_recurring_id INTEGER,
                transfer_group_id TEXT,
                date TEXT NOT NULL,
                payee TEXT NOT NULL,
                memo TEXT NOT NULL DEFAULT '',
                amount REAL NOT NULL,
                fitid TEXT,
                source TEXT NOT NULL DEFAULT 'manual'
                    CHECK (source IN ('manual', 'ofx', 'recurring', 'transfer', 'woob', 'csv')),
                is_reconciled INTEGER NOT NULL DEFAULT 0,
                is_transfer INTEGER NOT NULL DEFAULT 0,
                is_unseen INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                FOREIGN KEY (account_id) REFERENCES accounts(id) ON DELETE CASCADE,
                FOREIGN KEY (category_id) REFERENCES categories(id) ON DELETE SET NULL,
                FOREIGN KEY (recurring_id) REFERENCES recurring_transactions(id) ON DELETE SET NULL,
                FOREIGN KEY (pending_recurring_id) REFERENCES recurring_transactions(id) ON DELETE SET NULL
            );

            CREATE TABLE IF NOT EXISTS ofx_imports (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id INTEGER NOT NULL,
                filename TEXT NOT NULL,
                encoding_detected TEXT NOT NULL DEFAULT '',
                imported_count INTEGER NOT NULL DEFAULT 0,
                skipped_count INTEGER NOT NULL DEFAULT 0,
                statement_balance REAL,
                imported_at TEXT NOT NULL DEFAULT (datetime('now')),
                FOREIGN KEY (account_id) REFERENCES accounts(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS app_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS category_rules (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                pattern TEXT NOT NULL,
                tx_sign TEXT NOT NULL CHECK(tx_sign IN ('expense', 'income')),
                category_id INTEGER NOT NULL REFERENCES categories(id) ON DELETE CASCADE,
                hit_count INTEGER NOT NULL DEFAULT 1,
                last_used_at TEXT NOT NULL DEFAULT (datetime('now')),
                UNIQUE(pattern, tx_sign)
            );
            CREATE INDEX IF NOT EXISTS idx_category_rules_sign ON category_rules(tx_sign);

            CREATE UNIQUE INDEX IF NOT EXISTS idx_transactions_account_fitid
                ON transactions(account_id, fitid)
                WHERE fitid IS NOT NULL AND fitid != '';

            CREATE INDEX IF NOT EXISTS idx_transactions_date
                ON transactions(date DESC);

            CREATE INDEX IF NOT EXISTS idx_transactions_account_date
                ON transactions(account_id, date DESC);

            CREATE INDEX IF NOT EXISTS idx_transactions_category
                ON transactions(category_id);

            CREATE UNIQUE INDEX IF NOT EXISTS idx_transactions_recurring_date
                ON transactions(recurring_id, date)
                WHERE recurring_id IS NOT NULL;
            """
        )

        # Non-destructive column migration on existing accounts table
        acc_cols = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(accounts)").fetchall()
        }
        acc_migrations = [
            ("woob_account_id", "ALTER TABLE accounts ADD COLUMN woob_account_id TEXT"),
            ("woob_backend_name", "ALTER TABLE accounts ADD COLUMN woob_backend_name TEXT"),
            ("consent_expires_at", "ALTER TABLE accounts ADD COLUMN consent_expires_at TEXT"),
            ("last_synced_at", "ALTER TABLE accounts ADD COLUMN last_synced_at TEXT"),
            ("sync_status", "ALTER TABLE accounts ADD COLUMN sync_status TEXT NOT NULL DEFAULT 'ok'"),
            ("sync_error", "ALTER TABLE accounts ADD COLUMN sync_error TEXT"),
            ("show_savings_capacity", "ALTER TABLE accounts ADD COLUMN show_savings_capacity INTEGER NOT NULL DEFAULT 0"),
            ("is_savings", "ALTER TABLE accounts ADD COLUMN is_savings INTEGER NOT NULL DEFAULT 0"),
        ]
        for col_name, alter_sql in acc_migrations:
            if col_name not in acc_cols:
                conn.execute(alter_sql)
        if "is_savings" not in acc_cols:
            conn.execute(
                """
                UPDATE accounts
                SET is_savings = 1,
                    account_type = CASE WHEN account_type = 'checking' THEN 'savings' ELSE account_type END
                WHERE account_type = 'savings'
                   OR LOWER(name) LIKE '%livret%'
                   OR LOWER(name) LIKE '%epargne%'
                   OR LOWER(name) LIKE '%épargne%'
                """
            )

        # Non-destructive column migration on existing transactions table
        tx_cols = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(transactions)").fetchall()
        }
        if "is_transfer" not in tx_cols:
            conn.execute("ALTER TABLE transactions ADD COLUMN is_transfer INTEGER NOT NULL DEFAULT 0")
        if "is_unseen" not in tx_cols:
            conn.execute("ALTER TABLE transactions ADD COLUMN is_unseen INTEGER NOT NULL DEFAULT 0")
        if "pending_recurring_id" not in tx_cols:
            conn.execute(
                "ALTER TABLE transactions ADD COLUMN pending_recurring_id INTEGER REFERENCES recurring_transactions(id) ON DELETE SET NULL"
            )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_transactions_pending_recurring ON transactions(pending_recurring_id)"
        )

        # Non-destructive column migration on existing recurring_transactions table
        rec_cols = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(recurring_transactions)").fetchall()
        }
        if "transfer_group_id" not in rec_cols:
            conn.execute("ALTER TABLE recurring_transactions ADD COLUMN transfer_group_id TEXT")
        if "payment_method" not in tx_cols:
            conn.execute("ALTER TABLE transactions ADD COLUMN payment_method TEXT NOT NULL DEFAULT ''")
        if "payment_method" not in rec_cols:
            conn.execute("ALTER TABLE recurring_transactions ADD COLUMN payment_method TEXT NOT NULL DEFAULT ''")

        conn.executescript(
            """
            DROP TRIGGER IF EXISTS trg_transactions_infer_payment_method;
        CREATE TRIGGER trg_transactions_infer_payment_method
        AFTER INSERT ON transactions
        FOR EACH ROW
        WHEN COALESCE(NEW.payment_method, '') = ''
        BEGIN
            UPDATE transactions
            SET payment_method = COALESCE(
                NULLIF((SELECT payment_method FROM recurring_transactions WHERE id = NEW.recurring_id), ''),
                CASE
                    WHEN NEW.is_transfer = 1 OR LOWER(COALESCE(NEW.source, '')) = 'transfer' THEN 'virement'
                    WHEN LOWER(COALESCE(NEW.payee, '') || ' ' || COALESCE(NEW.memo, '')) LIKE '%remise de ch%'
                      OR (
                          (LOWER(COALESCE(NEW.payee, '') || ' ' || COALESCE(NEW.memo, '')) LIKE '%dépôt%'
                           OR LOWER(COALESCE(NEW.payee, '') || ' ' || COALESCE(NEW.memo, '')) LIKE '%depot%')
                          AND (LOWER(COALESCE(NEW.payee, '') || ' ' || COALESCE(NEW.memo, '')) LIKE '%chèque%'
                               OR LOWER(COALESCE(NEW.payee, '') || ' ' || COALESCE(NEW.memo, '')) LIKE '%cheque%')
                      ) THEN 'depot_cheque'
                    WHEN LOWER(COALESCE(NEW.payee, '') || ' ' || COALESCE(NEW.memo, '')) LIKE '%dépôt%'
                      OR LOWER(COALESCE(NEW.payee, '') || ' ' || COALESCE(NEW.memo, '')) LIKE '%depot%' THEN 'depot_especes'
                    WHEN LOWER(COALESCE(NEW.payee, '') || ' ' || COALESCE(NEW.memo, '')) LIKE '%versement%' THEN 'versement'
                    WHEN LOWER(COALESCE(NEW.payee, '') || ' ' || COALESCE(NEW.memo, '')) LIKE '%chèque%'
                      OR LOWER(COALESCE(NEW.payee, '') || ' ' || COALESCE(NEW.memo, '')) LIKE '%cheque%' THEN
                        CASE WHEN NEW.amount > 0 THEN 'depot_cheque' ELSE 'cheque' END
                    WHEN LOWER(COALESCE(NEW.payee, '') || ' ' || COALESCE(NEW.memo, '')) LIKE '%prélèvement%'
                      OR LOWER(COALESCE(NEW.payee, '') || ' ' || COALESCE(NEW.memo, '')) LIKE '%prelevement%'
                      OR LOWER(COALESCE(NEW.payee, '') || ' ' || COALESCE(NEW.memo, '')) LIKE '%prélèvt%'
                      OR LOWER(COALESCE(NEW.payee, '') || ' ' || COALESCE(NEW.memo, '')) LIKE '%prelevt%'
                      OR LOWER(COALESCE(NEW.payee, '') || ' ' || COALESCE(NEW.memo, '')) LIKE 'prel %' THEN 'prelevement'
                    WHEN LOWER(COALESCE(NEW.payee, '') || ' ' || COALESCE(NEW.memo, '')) LIKE '%virement%'
                      OR LOWER(COALESCE(NEW.payee, '') || ' ' || COALESCE(NEW.memo, '')) LIKE '%vir inst%'
                      OR LOWER(COALESCE(NEW.payee, '') || ' ' || COALESCE(NEW.memo, '')) LIKE 'vir %'
                      OR LOWER(COALESCE(NEW.payee, '') || ' ' || COALESCE(NEW.memo, '')) LIKE '%wero%' THEN 'virement'
                    WHEN LOWER(COALESCE(NEW.payee, '') || ' ' || COALESCE(NEW.memo, '')) LIKE '%paiement par carte%'
                      OR LOWER(COALESCE(NEW.payee, '') || ' ' || COALESCE(NEW.memo, '')) LIKE '%carte bancaire%'
                      OR LOWER(COALESCE(NEW.payee, '') || ' ' || COALESCE(NEW.memo, '')) LIKE '%sans contact%' THEN 'carte'
                    WHEN LOWER(COALESCE(NEW.payee, '') || ' ' || COALESCE(NEW.memo, '')) LIKE '%retrait%'
                      OR LOWER(COALESCE(NEW.payee, '') || ' ' || COALESCE(NEW.memo, '')) LIKE '%espèces%'
                      OR LOWER(COALESCE(NEW.payee, '') || ' ' || COALESCE(NEW.memo, '')) LIKE '%especes%' THEN
                        CASE WHEN NEW.amount > 0 THEN 'depot_especes' ELSE 'especes' END
                    ELSE ''
                END
            )
            WHERE id = NEW.id;
        END;
            
            CREATE TABLE IF NOT EXISTS ignored_fitids (
                account_id INTEGER NOT NULL,
                fitid TEXT NOT NULL,
                deleted_at TEXT NOT NULL DEFAULT (datetime('now')),
                PRIMARY KEY (account_id, fitid)
            );

            CREATE TRIGGER IF NOT EXISTS trg_transactions_save_deleted_fitid
            BEFORE DELETE ON transactions
            FOR EACH ROW
            WHEN OLD.fitid IS NOT NULL AND OLD.fitid != ''
            BEGIN
                INSERT OR IGNORE INTO ignored_fitids (account_id, fitid)
                VALUES (OLD.account_id, OLD.fitid);
            END;

            CREATE TRIGGER IF NOT EXISTS trg_transactions_block_ignored_fitid
            BEFORE INSERT ON transactions
            FOR EACH ROW
            WHEN NEW.fitid IS NOT NULL AND NEW.fitid != ''
              AND EXISTS (
                  SELECT 1 FROM ignored_fitids
                  WHERE account_id = NEW.account_id AND fitid = NEW.fitid
              )
            BEGIN
                SELECT RAISE(IGNORE);
            END;
        """
        )
        for row in conn.execute("SELECT id, payee, memo, transfer_group_id FROM recurring_transactions WHERE COALESCE(payment_method, '') = ''").fetchall():
            pm = infer_payment_method(row["payee"], row["memo"], is_transfer=bool(row["transfer_group_id"]))
            if pm:
                conn.execute("UPDATE recurring_transactions SET payment_method = ? WHERE id = ?", (pm, row["id"]))
        for row in conn.execute("SELECT id, payee, memo, source, is_transfer, recurring_id FROM transactions WHERE COALESCE(payment_method, '') = ''").fetchall():
            pm = ""
            if row["recurring_id"]:
                r_row = conn.execute("SELECT payment_method FROM recurring_transactions WHERE id = ?", (row["recurring_id"],)).fetchone()
                if r_row and r_row["payment_method"]:
                    pm = r_row["payment_method"]
            if not pm:
                pm = infer_payment_method(row["payee"], row["memo"], row["source"], row["is_transfer"])
            if pm:
                conn.execute("UPDATE transactions SET payment_method = ? WHERE id = ?", (pm, row["id"]))

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS action_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                action_type TEXT NOT NULL,
                entity_type TEXT NOT NULL,
                summary TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                is_undone INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
            )
            """
        )

        conn.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_accounts_woob_id
                ON accounts(woob_account_id)
                WHERE woob_account_id IS NOT NULL AND woob_account_id != '';
            """
        )

        # Seed default categories if table is empty
        cat_count = conn.execute("SELECT COUNT(*) FROM categories").fetchone()[0]
        if cat_count == 0:
            conn.executemany(
                """
                INSERT INTO categories (name, type, color, icon, monthly_budget, keywords)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                DEFAULT_CATEGORIES,
            )

        # Seed a default checking account only on a brand-new database
        acc_count = conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0]
        if cat_count == 0 and acc_count == 0:
            conn.execute(
                """
                INSERT INTO accounts (name, bank_name, account_number, account_type, currency, initial_balance, color)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                ("Compte Courant", "Ma Banque", "", "checking", "EUR", 0.0, "#0d6efd"),
            )

    # Migrate existing recurring_transactions CHECK constraint to include 'biennial' if needed
    conn = get_connection(db_path)
    try:
        ddl_row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'recurring_transactions'"
        ).fetchone()
        if ddl_row and ddl_row["sql"] and "biennial" not in ddl_row["sql"]:
            conn.commit()
            conn.execute("PRAGMA foreign_keys = OFF;")
            conn.executescript(
                """
                BEGIN;
                CREATE TABLE recurring_transactions_new (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    account_id INTEGER NOT NULL,
                    category_id INTEGER,
                    transfer_group_id TEXT,
                    payee TEXT NOT NULL,
                    memo TEXT NOT NULL DEFAULT '',
                    amount REAL NOT NULL,
                    frequency TEXT NOT NULL DEFAULT 'monthly'
                        CHECK (frequency IN ('weekly', 'biweekly', 'monthly', 'bimonthly', 'quarterly', 'fourmonthly', 'semiannual', 'yearly', 'biennial') OR frequency GLOB 'every:[1-9]*:*'),
                    day_of_month INTEGER,
                    start_date TEXT NOT NULL,
                    end_date TEXT,
                    next_due_date TEXT NOT NULL,
                    last_generated_date TEXT,
                    auto_create INTEGER NOT NULL DEFAULT 1,
                    is_active INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL DEFAULT (datetime('now')),
                    FOREIGN KEY (account_id) REFERENCES accounts(id) ON DELETE CASCADE,
                    FOREIGN KEY (category_id) REFERENCES categories(id) ON DELETE SET NULL
                );
                INSERT INTO recurring_transactions_new (
                    id, account_id, category_id, payee, memo, amount, frequency,
                    day_of_month, start_date, end_date, next_due_date,
                    last_generated_date, auto_create, is_active, created_at
                )
                SELECT
                    id, account_id, category_id, payee, memo, amount, frequency,
                    day_of_month, start_date, end_date, next_due_date,
                    last_generated_date, auto_create, is_active, created_at
                FROM recurring_transactions;
                DROP TABLE recurring_transactions;
                ALTER TABLE recurring_transactions_new RENAME TO recurring_transactions;
                COMMIT;
                """
            )
            conn.execute("PRAGMA foreign_keys = ON;")

        rec_ddl2 = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'recurring_transactions'"
        ).fetchone()
        if rec_ddl2 and rec_ddl2["sql"] and "semiannual" not in rec_ddl2["sql"]:
            import re as _re
            old_sql = rec_ddl2["sql"]
            new_sql = _re.sub(
                r"CREATE TABLE\s+(?:IF NOT EXISTS\s+)?[\"`']?recurring_transactions[\"`']?",
                "CREATE TABLE recurring_transactions_new",
                old_sql, count=1, flags=_re.IGNORECASE,
            )
            new_sql = _re.sub(
                r"CHECK\s*\(\s*frequency\s+IN\s*\([^)]+\)\s*\)",
                "CHECK (frequency IN ('weekly', 'biweekly', 'monthly', 'bimonthly', 'quarterly', 'fourmonthly', 'semiannual', 'yearly', 'biennial') OR frequency GLOB 'every:[1-9]*:*')",
                new_sql, count=1, flags=_re.IGNORECASE,
            )
            if "semiannual" in new_sql and "recurring_transactions_new" in new_sql:
                cols = [r["name"] for r in conn.execute("PRAGMA table_info(recurring_transactions)").fetchall()]
                cols_sql = ", ".join(f'"{c}"' for c in cols)
                idx_sqls = [
                    r["sql"] for r in conn.execute(
                        "SELECT sql FROM sqlite_master WHERE type = 'index' AND tbl_name = 'recurring_transactions' AND sql IS NOT NULL"
                    ).fetchall()
                ]
                idx_block = "\n".join(x.rstrip(";") + ";" for x in idx_sqls)
                dep_objs = conn.execute(
                    "SELECT type, name, sql FROM sqlite_master "
                    "WHERE type IN ('view', 'trigger') AND sql IS NOT NULL "
                    "AND (tbl_name = 'recurring_transactions' OR lower(sql) LIKE '%recurring_transactions%') "
                    "ORDER BY CASE type WHEN 'trigger' THEN 0 ELSE 1 END"
                ).fetchall()
                drop_dep_block = "\n".join(
                    f'DROP {r["type"].upper()} IF EXISTS "' + r["name"].replace('"', '""') + '";'
                    for r in dep_objs
                )
                recreate_dep_block = "\n".join(
                    r["sql"].rstrip(";") + ";" for r in reversed(dep_objs)
                )
                conn.commit()
                conn.execute("PRAGMA foreign_keys = OFF;")
                try:
                    conn.executescript(
                        f"BEGIN;\n{drop_dep_block}\n{new_sql.rstrip(';')};\n"
                        f"INSERT INTO recurring_transactions_new ({cols_sql}) SELECT {cols_sql} FROM recurring_transactions;\n"
                        "DROP TABLE recurring_transactions;\n"
                        "ALTER TABLE recurring_transactions_new RENAME TO recurring_transactions;\n"
                        f"{idx_block}\n{recreate_dep_block}\nCOMMIT;"
                    )
                finally:
                    conn.execute("PRAGMA foreign_keys = ON;")

        rec_ddl3 = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'recurring_transactions'"
        ).fetchone()
        if rec_ddl3 and rec_ddl3["sql"] and "every:[1-9]*:*" not in rec_ddl3["sql"]:
            import re as _re
            old_sql = rec_ddl3["sql"]
            new_sql = _re.sub(
                r"CREATE TABLE\s+(?:IF NOT EXISTS\s+)?[\"`']?recurring_transactions[\"`']?",
                "CREATE TABLE recurring_transactions_new",
                old_sql, count=1, flags=_re.IGNORECASE,
            )
            new_sql = _re.sub(
                r"CHECK\s*\(\s*frequency\s+IN\s*\([^)]+\)(?:\s+OR\s+[^)]+)?\s*\)",
                "CHECK (frequency IN ('weekly', 'biweekly', 'monthly', 'bimonthly', 'quarterly', 'fourmonthly', 'semiannual', 'yearly', 'biennial') OR frequency GLOB 'every:[1-9]*:*')",
                new_sql, count=1, flags=_re.IGNORECASE,
            )
            if "every:[1-9]*:*" in new_sql and "recurring_transactions_new" in new_sql:
                cols = [r["name"] for r in conn.execute("PRAGMA table_info(recurring_transactions)").fetchall()]
                cols_sql = ", ".join(f'"{c}"' for c in cols)
                idx_sqls = [
                    r["sql"] for r in conn.execute(
                        "SELECT sql FROM sqlite_master WHERE type = 'index' AND tbl_name = 'recurring_transactions' AND sql IS NOT NULL"
                    ).fetchall()
                ]
                idx_block = "\n".join(x.rstrip(";") + ";" for x in idx_sqls)
                dep_objs = conn.execute(
                    "SELECT type, name, sql FROM sqlite_master "
                    "WHERE type IN ('view', 'trigger') AND sql IS NOT NULL "
                    "AND (tbl_name = 'recurring_transactions' OR lower(sql) LIKE '%recurring_transactions%') "
                    "ORDER BY CASE type WHEN 'trigger' THEN 0 ELSE 1 END"
                ).fetchall()
                drop_dep_block = "\n".join(
                    f'DROP {r["type"].upper()} IF EXISTS "' + r["name"].replace('"', '""') + '";'
                    for r in dep_objs
                )
                recreate_dep_block = "\n".join(
                    r["sql"].rstrip(";") + ";" for r in reversed(dep_objs)
                )
                conn.commit()
                conn.execute("PRAGMA foreign_keys = OFF;")
                try:
                    conn.executescript(
                        f"BEGIN;\n{drop_dep_block}\n{new_sql.rstrip(';')};\n"
                        f"INSERT INTO recurring_transactions_new ({cols_sql}) SELECT {cols_sql} FROM recurring_transactions;\n"
                        "DROP TABLE recurring_transactions;\n"
                        "ALTER TABLE recurring_transactions_new RENAME TO recurring_transactions;\n"
                        f"{idx_block}\n{recreate_dep_block}\nCOMMIT;"
                    )
                finally:
                    conn.execute("PRAGMA foreign_keys = ON;")

        tx_ddl_row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'transactions'"
        ).fetchone()
        if tx_ddl_row and tx_ddl_row["sql"] and ("'woob'" not in tx_ddl_row["sql"] or "'csv'" not in tx_ddl_row["sql"]):
            conn.commit()
            conn.execute("PRAGMA foreign_keys = OFF;")
            conn.executescript(
                """
                BEGIN;
                CREATE TABLE transactions_new (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    account_id INTEGER NOT NULL,
                    category_id INTEGER,
                    recurring_id INTEGER,
                    transfer_group_id TEXT,
                    date TEXT NOT NULL,
                    payee TEXT NOT NULL,
                    memo TEXT NOT NULL DEFAULT '',
                    amount REAL NOT NULL,
                    fitid TEXT,
                    source TEXT NOT NULL DEFAULT 'manual'
                        CHECK (source IN ('manual', 'ofx', 'recurring', 'transfer', 'woob', 'csv')),
                    is_reconciled INTEGER NOT NULL DEFAULT 0,
                    is_transfer INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL DEFAULT (datetime('now')),
                    FOREIGN KEY (account_id) REFERENCES accounts(id) ON DELETE CASCADE,
                    FOREIGN KEY (category_id) REFERENCES categories(id) ON DELETE SET NULL,
                    FOREIGN KEY (recurring_id) REFERENCES recurring_transactions(id) ON DELETE SET NULL
                );
                INSERT INTO transactions_new (
                    id, account_id, category_id, recurring_id, transfer_group_id,
                    date, payee, memo, amount, fitid, source, is_reconciled, is_transfer, created_at
                )
                SELECT
                    id, account_id, category_id, recurring_id, transfer_group_id,
                    date, payee, memo, amount, fitid, source, is_reconciled, COALESCE(is_transfer, 0), created_at
                FROM transactions;
                DROP TABLE transactions;
                ALTER TABLE transactions_new RENAME TO transactions;
                CREATE UNIQUE INDEX IF NOT EXISTS idx_transactions_account_fitid
                    ON transactions(account_id, fitid)
                    WHERE fitid IS NOT NULL AND fitid != '';
                CREATE INDEX IF NOT EXISTS idx_transactions_date
                    ON transactions(date DESC);
                CREATE INDEX IF NOT EXISTS idx_transactions_account_date
                    ON transactions(account_id, date DESC);
                CREATE INDEX IF NOT EXISTS idx_transactions_category
                    ON transactions(category_id);
                CREATE UNIQUE INDEX IF NOT EXISTS idx_transactions_recurring_date
                    ON transactions(recurring_id, date)
                    WHERE recurring_id IS NOT NULL;
                COMMIT;
                """
            )
            conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute(
            """
            UPDATE transactions
            SET is_transfer = 1
            WHERE COALESCE(is_transfer, 0) = 0
              AND (
                source = 'transfer'
                OR category_id IN (
                    SELECT id FROM categories
                    WHERE type = 'transfer'
                       OR LOWER(name) LIKE '%virement%'
                       OR LOWER(name) LIKE '%virmt%'
                       OR LOWER(name) LIKE '%transfert%'
                )
                OR (
                    category_id IN (
                        SELECT id FROM categories
                        WHERE LOWER(name) LIKE '%epargne%'
                           OR LOWER(name) LIKE '%épargne%'
                    )
                    AND LOWER(COALESCE(payee, '') || ' ' || COALESCE(memo, '')) NOT LIKE '%caisse d''epargne%'
                    AND LOWER(COALESCE(payee, '') || ' ' || COALESCE(memo, '')) NOT LIKE '%caisse d epargne%'
                )
                OR LOWER(payee) LIKE 'virement vers %'
                OR LOWER(payee) LIKE 'virement depuis %'
                OR LOWER(payee) LIKE 'virement → %'
                OR LOWER(payee) LIKE 'virement ← %'
                OR LOWER(COALESCE(payee, '') || ' ' || COALESCE(memo, '')) LIKE '%virement interne%'
                OR LOWER(COALESCE(payee, '') || ' ' || COALESCE(memo, '')) LIKE '%vir interne%'
                OR LOWER(COALESCE(payee, '') || ' ' || COALESCE(memo, '')) LIKE '%virement de compte%'
                OR LOWER(COALESCE(payee, '') || ' ' || COALESCE(memo, '')) LIKE '%virement compte a compte%'
                OR LOWER(COALESCE(payee, '') || ' ' || COALESCE(memo, '')) LIKE '%vers livret%'
                OR LOWER(COALESCE(payee, '') || ' ' || COALESCE(memo, '')) LIKE '%depuis livret%'
                OR LOWER(COALESCE(payee, '') || ' ' || COALESCE(memo, '')) LIKE '%macsf-epar%'
                OR LOWER(COALESCE(payee, '') || ' ' || COALESCE(memo, '')) LIKE '%cumul epargne macsf%'
              )
            """
        )
        conn.commit()
    finally:
        conn.close()


def get_accounts_with_balances(
    conn: sqlite3.Connection,
    include_archived: bool = False,
    as_of_date: str | None = None,
) -> list[dict[str, Any]]:
    """Return accounts enriched with current balance (<= today), reconciled balance, and future total."""
    cutoff = as_of_date or date.today().isoformat()
    where_clause = "" if include_archived else "WHERE a.is_archived = 0"
    rows = conn.execute(
        f"""
        SELECT
            a.*,
            a.initial_balance + COALESCE(SUM(CASE WHEN t.date <= ? THEN t.amount ELSE 0.0 END), 0.0) AS current_balance,
            a.initial_balance + COALESCE(SUM(CASE WHEN t.is_reconciled = 1 AND t.date <= ? THEN t.amount ELSE 0.0 END), 0.0) AS reconciled_balance,
            COALESCE(SUM(CASE WHEN t.date > ? THEN t.amount ELSE 0.0 END), 0.0) AS future_amount,
            a.initial_balance + COALESCE(SUM(t.amount), 0.0) AS projected_balance,
            COUNT(t.id) AS transaction_count,
            MAX(t.date) AS last_transaction_date
        FROM accounts a
        LEFT JOIN transactions t ON t.account_id = a.id
        {where_clause}
        GROUP BY a.id
        ORDER BY a.is_archived ASC, a.id ASC
        """,
        (cutoff, cutoff, cutoff),
    ).fetchall()
    today_dt = date.today()
    result: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        exp_str = item.get("consent_expires_at")
        if exp_str:
            try:
                exp_dt = date.fromisoformat(str(exp_str)[:10])
                item["consent_days_left"] = (exp_dt - today_dt).days
            except ValueError:
                item["consent_days_left"] = None
        else:
            item["consent_days_left"] = None
        result.append(item)
    return result


def get_categories(conn: sqlite3.Connection, cat_type: str | None = None) -> list[dict[str, Any]]:
    """Return categories optionally filtered by type ('expense', 'income', 'transfer')."""
    if cat_type:
        rows = conn.execute(
            "SELECT * FROM categories WHERE type = ? ORDER BY name ASC",
            (cat_type,),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM categories ORDER BY type ASC, name ASC"
        ).fetchall()
    return [dict(row) for row in rows]


def _normalize_search_text(text: str) -> str:
    """Lowercase and strip diacritics for resilient French banking label matching."""
    decomposed = unicodedata.normalize("NFD", str(text or ""))
    stripped = "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")
    return re.sub(r"\s+", " ", stripped).strip().lower()


def _is_caisse_epargne_bank_charge(norm_text: str) -> bool:
    """Guard against treating bank name 'Caisse d'Epargne' on non-savings bills as savings."""
    if "caisse d epargne" not in norm_text and "caisse d'epargne" not in norm_text:
        return False
    explicit_savings = ("livret", "pel ", "cel ", "ldds", "lep ", "virement vers", "virement depuis", "vir interne")
    return not any(tok in norm_text for tok in explicit_savings)


def match_category_by_text(
    conn: sqlite3.Connection,
    payee: str,
    memo: str,
    amount: float,
) -> int | None:
    """Find best matching category ID based on learned merchant rules first, then keyword rules."""
    from services.category_learner import match_learned_category

    learned_id = match_learned_category(conn, payee, memo, amount)
    if learned_id:
        return learned_id

    text = f"{payee} {memo}".lower()
    norm_text = _normalize_search_text(f"{payee} {memo}")
    # Prevent bank name "Caisse d'Epargne" in non-savings bills from matching keyword "epargne"
    sanitized_for_kw = (
        re.sub(r"caisse d[' ]epargne", "banque_ce", norm_text)
        if _is_caisse_epargne_bank_charge(norm_text)
        else norm_text
    )
    expected_type = "income" if amount >= 0 else "expense"

    categories = conn.execute(
        "SELECT id, type, keywords FROM categories WHERE keywords != ''"
    ).fetchall()

    # First pass: match category with matching type (income vs expense)
    for cat in categories:
        if cat["type"] != expected_type:
            continue
        keywords = [_normalize_search_text(kw) for kw in cat["keywords"].split(",") if kw.strip()]
        if any(kw in sanitized_for_kw or kw in text for kw in keywords if kw != "epargne" or kw in sanitized_for_kw):
            return int(cat["id"])

    # Second pass: match transfer keywords regardless of sign
    for cat in categories:
        if cat["type"] != "transfer":
            continue
        keywords = [_normalize_search_text(kw) for kw in cat["keywords"].split(",") if kw.strip()]
        if any(kw in norm_text or kw in text for kw in keywords):
            return int(cat["id"])

    # Fallback to 'Divers' or 'Autres revenus'
    fallback_name = "Autres revenus" if amount >= 0 else "Divers"
    fallback = conn.execute(
        "SELECT id FROM categories WHERE name = ?",
        (fallback_name,),
    ).fetchone()
    return int(fallback["id"]) if fallback else None


def is_internal_transfer_label(payee: str, memo: str = "") -> bool:
    """Return True when transaction labels clearly identify an internal or savings transfer."""
    norm_payee = _normalize_search_text(payee)
    norm_memo = _normalize_search_text(memo)
    combined = f"{norm_payee} {norm_memo}".strip()
    if not combined or _is_caisse_epargne_bank_charge(combined):
        return False

    explicit_phrases = (
        "virement interne",
        "vir interne",
        "virement de compte",
        "virement compte a compte",
        "virement vers ",
        "virement depuis ",
        "virement ->",
        "virement <-",
        "vers livret",
        "depuis livret",
        "virement livret",
        "vir livret",
        "vers lep",
        "depuis lep",
        "vers ldd",
        "depuis ldd",
        "vers pel",
        "depuis pel",
        "vers cel",
        "depuis cel",
        "vers pea",
        "depuis pea",
        "vers compte courant",
        "depuis compte courant",
        "vers compte epargne",
        "depuis compte epargne",
        "macsf-epar",
        "cumul epargne",
        "to vault",
        "from vault",
        "to pocket",
        "from pocket",
        "pocket withdrawal",
        "vers coffre",
        "depuis coffre",
        "depot sur compte booste",
        "retrait depuis compte booste",
        "retrait de compte booste",
        "vers compte booste",
        "depuis compte booste",
    )
    if any(phrase in combined for phrase in explicit_phrases):
        return True

    has_vir_prefix = (
        norm_payee.startswith("vir ")
        or norm_payee.startswith("virement")
        or norm_memo.startswith("vir ")
        or norm_memo.startswith("virement")
    )
    if has_vir_prefix:
        savings_targets = (
            "livret a",
            "livret jeune",
            "livret epargne",
            "livret bleu",
            "livret dev",
            "compte a compte",
            "mon compte",
            "compte courant",
            "compte epargne",
        )
        if any(target in combined for target in savings_targets):
            return True

    return False


def is_transfer_category(
    conn: sqlite3.Connection,
    category_id: int | None,
    payee: str = "",
    memo: str = "",
) -> bool:
    """Return True if a category represents an internal transfer or savings allocation."""
    if not category_id:
        return False
    row = conn.execute(
        "SELECT type, name FROM categories WHERE id = ?",
        (category_id,),
    ).fetchone()
    if not row:
        return False
    name_norm = _normalize_search_text(row["name"] or "")
    if row["type"] == "transfer" or any(tok in name_norm for tok in ("virement", "virmt", "transfert")):
        return True
    if "epargne" in name_norm:
        combined = _normalize_search_text(f"{payee} {memo}")
        if combined and _is_caisse_epargne_bank_charge(combined):
            return False
        return True
    return False


def detect_cross_account_transfers(
    conn: sqlite3.Connection,
    date_prefix: str | None = None,
) -> int:
    """Pair opposite-amount transactions across distinct active accounts (+/- 3 days) as transfers."""
    date_filter = "AND t.date LIKE ?" if date_prefix else ""
    params: list[Any] = [f"{date_prefix}%"] if date_prefix else []

    rows = conn.execute(
        f"""
        SELECT t.id, t.account_id, t.date, t.amount, t.payee, t.memo,
               COALESCE(t.is_transfer, 0) AS is_transfer
        FROM transactions t
        JOIN accounts a ON a.id = t.account_id
        WHERE a.is_archived = 0
          AND ABS(t.amount) > 0.005
          {date_filter}
        ORDER BY t.date ASC, t.id ASC
        """,
        params,
    ).fetchall()

    debits = [dict(r) for r in rows if float(r["amount"]) < 0]
    credits = [dict(r) for r in rows if float(r["amount"]) > 0]

    candidates: list[tuple[int, int, int, int]] = []
    for c_row in credits:
        c_date = date.fromisoformat(str(c_row["date"])[:10])
        c_amt = float(c_row["amount"])
        for d_row in debits:
            if int(c_row["account_id"]) == int(d_row["account_id"]):
                continue
            d_amt = float(d_row["amount"])
            if abs(c_amt + d_amt) > 0.01:
                continue
            d_date = date.fromisoformat(str(d_row["date"])[:10])
            gap = abs((c_date - d_date).days)
            if gap <= 3:
                candidates.append((gap, abs(int(c_row["id"]) - int(d_row["id"])), int(c_row["id"]), int(d_row["id"])))

    candidates.sort()
    used_ids: set[int] = set()
    to_flag: list[int] = []
    for _gap, _id_diff, c_id, d_id in candidates:
        if c_id in used_ids or d_id in used_ids:
            continue
        used_ids.add(c_id)
        used_ids.add(d_id)
        to_flag.extend((c_id, d_id))

    if not to_flag:
        return 0

    placeholders = ",".join("?" for _ in to_flag)
    cursor = conn.execute(
        f"""
        UPDATE transactions
        SET is_transfer = 1
        WHERE id IN ({placeholders}) AND COALESCE(is_transfer, 0) = 0
        """,
        to_flag,
    )
    return int(cursor.rowcount)


def get_app_setting(conn: sqlite3.Connection, key: str, default: Any = None) -> Any:
    """Read a JSON-encoded setting from app_settings, returning default if absent."""
    row = conn.execute("SELECT value FROM app_settings WHERE key = ?", (key,)).fetchone()
    if not row:
        return default
    try:
        return json.loads(row["value"])
    except (ValueError, TypeError):
        return row["value"]


def set_app_setting(conn: sqlite3.Connection, key: str, value: Any) -> None:
    """Persist a JSON-encoded setting into app_settings."""
    encoded = json.dumps(value, ensure_ascii=False)
    conn.execute(
        """
        INSERT INTO app_settings (key, value)
        VALUES (?, ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value
        """,
        (key, encoded),
    )


PAYMENT_METHODS = [
    ("versement", "Versement", "bi-box-arrow-in-down", "success"),
    ("virement", "Virement", "bi-arrow-left-right", "info"),
    ("depot_especes", "Dépôt d'espèces", "bi-cash-stack", "primary"),
    ("depot_cheque", "Dépôt de chèque", "bi-journal-plus", "primary"),
    ("carte", "Carte bancaire", "bi-credit-card", "secondary"),
    ("cheque", "Chèque", "bi-journal-check", "warning"),
    ("prelevement", "Prélèvement", "bi-arrow-repeat", "primary"),
    ("especes", "Espèces", "bi-cash-coin", "success"),
]
PAYMENT_METHOD_MAP = {code: (label, icon, color) for code, label, icon, color in PAYMENT_METHODS}
PAYMENT_METHOD_MAP["depot"] = ("Dépôt", "bi-safe2", "primary")


def normalize_payment_method(val: str | None) -> str:
    raw = (val or "").strip().lower()
    if raw in PAYMENT_METHOD_MAP:
        return raw
    aliases = {
        "chèque": "cheque",
        "prélèvement": "prelevement",
        "dépôt": "depot",
        "dépôt d'espèces": "depot_especes",
        "depot d'especes": "depot_especes",
        "dépôt espèces": "depot_especes",
        "depot especes": "depot_especes",
        "dépôt de chèque": "depot_cheque",
        "depot de cheque": "depot_cheque",
        "dépôt chèque": "depot_cheque",
        "depot cheque": "depot_cheque",
        "cb": "carte",
        "carte bancaire": "carte",
        "espèces": "especes",
    }
    return aliases.get(raw, "")


def infer_payment_method(
    payee: str = "",
    memo: str = "",
    source: str = "",
    is_transfer: int | bool = 0,
    amount: float | None = None,
) -> str:
    if is_transfer or (source or "").strip().lower() == "transfer":
        return "virement"
    blob = f" {(payee or '').lower()} {(memo or '').lower()} "
    is_income = amount is not None and float(amount) > 0
    if "remise de ch" in blob or (("dépôt" in blob or "depot" in blob) and ("chèque" in blob or "cheque" in blob)):
        return "depot_cheque"
    if "dépôt" in blob or "depot" in blob:
        return "depot_especes"
    if "versement" in blob:
        return "versement"
    if any(k in blob for k in ("chèque", "cheque", "chq ")):
        return "depot_cheque" if is_income else "cheque"
    if any(k in blob for k in ("prélèvement", "prelevement", "prélèvt", "prelevt", "prel ")):
        return "prelevement"
    if any(k in blob for k in ("virement", "vir inst", " vir ", "wero")):
        return "virement"
    if any(k in blob for k in ("paiement par carte", "carte bancaire", " cb ", "sans contact")):
        return "carte"
    if any(k in blob for k in ("retrait", "espèces", "especes", " dab ")):
        return "depot_especes" if is_income else "especes"
    return ""
