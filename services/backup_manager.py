"""Automatic and on-demand SQLite backup & restore manager (WAL-safe)."""

from __future__ import annotations

import gzip
import os
import re
import shutil
import sqlite3
import tempfile
from datetime import datetime
from typing import Any

from database import get_app_setting, get_connection, set_app_setting

BACKUP_FILENAME_RE = re.compile(r"^pymoney_backup_\d{4}-\d{2}-\d{2}_\d{6}(?:_[a-zA-Z0-9_-]+)?\.db\.gz$")


def get_backup_dir(db_path: str) -> str:
    backup_dir = os.path.join(os.path.dirname(os.path.abspath(db_path)), "backups")
    os.makedirs(backup_dir, exist_ok=True)
    return backup_dir


def get_backup_settings(conn: sqlite3.Connection) -> dict[str, Any]:
    return {
        "auto_enabled": bool(get_app_setting(conn, "backup_auto_enabled", True)),
        "retention_count": int(get_app_setting(conn, "backup_retention_count", 15)),
    }


def save_backup_settings(conn: sqlite3.Connection, auto_enabled: bool, retention_count: int) -> None:
    retention = max(3, min(100, int(retention_count)))
    set_app_setting(conn, "backup_auto_enabled", bool(auto_enabled))
    set_app_setting(conn, "backup_retention_count", retention)


def create_backup(db_path: str, tag: str = "auto", retention_count: int = 15) -> dict[str, Any]:
    """Create a WAL-consistent gzipped SQLite backup and prune old archives."""
    backup_dir = get_backup_dir(db_path)
    ts = datetime.now().strftime("%Y-%m-%d_%H%M%S")
    safe_tag = re.sub(r"[^a-zA-Z0-9_-]", "", tag or "auto")[:20] or "auto"
    filename = f"pymoney_backup_{ts}_{safe_tag}.db.gz"
    final_path = os.path.join(backup_dir, filename)

    fd, tmp_db_path = tempfile.mkstemp(prefix="pymoney_snap_", suffix=".db", dir=backup_dir)
    os.close(fd)
    try:
        src_conn = get_connection(db_path)
        dst_conn = sqlite3.connect(tmp_db_path)
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
            src_conn.close()

        with open(tmp_db_path, "rb") as f_in, gzip.open(final_path, "wb", compresslevel=6) as f_out:
            shutil.copyfileobj(f_in, f_out)
    finally:
        if os.path.exists(tmp_db_path):
            os.remove(tmp_db_path)

    prune_old_backups(db_path, retention_count=retention_count)
    stat = os.stat(final_path)
    return {
        "filename": filename,
        "path": final_path,
        "size_bytes": stat.st_size,
        "size_kb": round(stat.st_size / 1024, 1),
        "created_at": datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
    }


def prune_old_backups(db_path: str, retention_count: int = 15) -> int:
    """Keep only the N most recent backups."""
    backups = list_backups(db_path)
    keep = max(3, int(retention_count))
    removed = 0
    for old in backups[keep:]:
        try:
            os.remove(old["path"])
            removed += 1
        except OSError:
            pass
    return removed


def list_backups(db_path: str) -> list[dict[str, Any]]:
    """Return available backup archives sorted newest first."""
    backup_dir = get_backup_dir(db_path)
    items: list[dict[str, Any]] = []
    for name in os.listdir(backup_dir):
        if not BACKUP_FILENAME_RE.match(name):
            continue
        full_path = os.path.join(backup_dir, name)
        if not os.path.isfile(full_path):
            continue
        st = os.stat(full_path)
        items.append(
            {
                "filename": name,
                "path": full_path,
                "size_bytes": st.st_size,
                "size_kb": round(st.st_size / 1024, 1),
                "created_at": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
                "date_prefix": name[15:25],
            }
        )
    items.sort(key=lambda x: x["filename"], reverse=True)
    return items


def ensure_daily_backup(db_path: str) -> dict[str, Any] | None:
    """Create a daily automatic backup if enabled and none exists for today."""
    if not os.path.exists(db_path):
        return None
    conn = get_connection(db_path)
    try:
        settings = get_backup_settings(conn)
    finally:
        conn.close()

    if not settings["auto_enabled"]:
        return None

    today_str = datetime.now().strftime("%Y-%m-%d")
    existing = list_backups(db_path)
    if any(b["date_prefix"] == today_str for b in existing):
        return None

    return create_backup(db_path, tag="auto", retention_count=settings["retention_count"])


def verify_sqlite_file(candidate_db_path: str) -> tuple[bool, str]:
    """Validate SQLite integrity and required WebPyMoney tables before restoring."""
    try:
        conn = sqlite3.connect(candidate_db_path)
        try:
            integrity = conn.execute("PRAGMA integrity_check;").fetchone()
            if not integrity or str(integrity[0]).lower() != "ok":
                return False, "Échec du contrôle d'intégrité SQLite."
            tables = {
                row[0]
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            if not {"accounts", "categories", "transactions"}.issubset(tables):
                return False, "Le fichier ne contient pas les tables WebPyMoney attendues."
        finally:
            conn.close()
        return True, "OK"
    except sqlite3.Error as exc:
        return False, f"Fichier SQLite invalide : {exc}"


def restore_backup_file(db_path: str, archive_or_db_path: str) -> tuple[bool, str]:
    """Restore a .db or .db.gz backup after taking a pre-restore safety snapshot."""
    backup_dir = get_backup_dir(db_path)
    fd, extracted_path = tempfile.mkstemp(prefix="pymoney_restore_", suffix=".db", dir=backup_dir)
    os.close(fd)
    try:
        if archive_or_db_path.endswith(".gz"):
            with gzip.open(archive_or_db_path, "rb") as f_in, open(extracted_path, "wb") as f_out:
                shutil.copyfileobj(f_in, f_out)
        else:
            shutil.copy2(archive_or_db_path, extracted_path)

        ok, msg = verify_sqlite_file(extracted_path)
        if not ok:
            return False, msg

        if os.path.exists(db_path):
            create_backup(db_path, tag="pre_restore", retention_count=20)

        src_conn = sqlite3.connect(extracted_path)
        dst_conn = get_connection(db_path)
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
            src_conn.close()
        return True, "Base de données restaurée avec succès."
    except Exception as exc:
        return False, f"Erreur lors de la restauration : {exc}"
    finally:
        if os.path.exists(extracted_path):
            os.remove(extracted_path)
