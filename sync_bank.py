#!/usr/bin/env python3
"""Standalone CLI script for scheduled bank synchronization via Woob (cron / systemd)."""

from __future__ import annotations

import sys
from datetime import datetime
from typing import Any

from database import DEFAULT_DB_PATH, db_session, init_db
from services import enablebanking_sync
from services.backup_manager import ensure_daily_backup
from services.telegram_notifier import notify_sync_result
from services.woob_sync import sync_all_accounts


def _log(msg: str) -> None:
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def _send_telegram_sync_report(result: Any, eb_res: Any) -> None:
    try:
        added_txs = list(getattr(result, "added_transactions", []) or [])
        alerts = list(getattr(result, "alerts", []) or [])
        added_count = int(getattr(result, "added_count", getattr(result, "imported_count", 0)) or 0)
        synced_at = getattr(result, "synced_at", "") or datetime.now().isoformat(timespec="seconds")

        if eb_res:
            added_txs.extend(list(getattr(eb_res, "added_transactions", []) or []))
            added_count += int(getattr(eb_res, "added_count", getattr(eb_res, "imported_count", 0)) or 0)
            alerts.extend(list(getattr(eb_res, "alerts", []) or []))
            if eb_res.status == "expired":
                alerts.append("Revolut (Enable Banking) expiré")

        combined = {
            "added_count": added_count,
            "added_transactions": added_txs,
            "synced_at": synced_at,
            "alerts": alerts,
        }
        with db_session(DEFAULT_DB_PATH) as conn:
            ok, info = notify_sync_result(conn, combined)
            if ok:
                _log(f"Telegram : {info}")
    except Exception as exc:
        _log(f"Avertissement Telegram ignoré : {exc}")


def main() -> int:
    init_db(DEFAULT_DB_PATH)
    try:
        created_bkp = ensure_daily_backup(DEFAULT_DB_PATH)
        if created_bkp:
            _log(f"Sauvegarde quotidienne créée : {created_bkp['filename']} ({created_bkp['size_kb']} Ko)")
    except Exception as bkp_exc:
        _log(f"Avertissement sauvegarde ignoré : {bkp_exc}")
    _log("Démarrage de la synchronisation bancaire Woob...")

    result = sync_all_accounts(DEFAULT_DB_PATH)
    eb_status = enablebanking_sync.get_status()
    eb_res = (
        enablebanking_sync.sync_enablebanking_accounts(DEFAULT_DB_PATH)
        if eb_status.get("has_session")
        else None
    )
    if eb_res:
        _log(f"Revolut (Enable Banking) [{eb_res.status}] — {eb_res.message}")

    if result.status == "ok":
        days_info = (
            f" | Validité SécuriPass restante : {result.min_consent_days_left} jour(s)"
            if result.min_consent_days_left is not None
            else ""
        )
        extras = []
        if result.reconciled_count:
            extras.append(f"{result.reconciled_count} rapprochée(s)/fusionnée(s)")
        if result.advanced_recurring_count:
            extras.append(f"{result.advanced_recurring_count} mensualité(s) avancée(s)")
        extra_str = f", {', '.join(extras)}" if extras else ""
        _log(
            f"OK — {result.accounts_synced} compte(s) synchronisé(s), "
            f"{result.imported_count} nouvelle(s) opération(s){extra_str}, "
            f"{result.skipped_count} doublon(s) ignoré(s){days_info}."
        )
        if result.min_consent_days_left is not None and result.min_consent_days_left < 10:
            _log(
                f"ATTENTION : Le consentement DSP2 expire dans {result.min_consent_days_left} jour(s). "
                "Pensez à cliquer sur 'Renew Account' dans l'interface web."
            )
        _send_telegram_sync_report(result, eb_res)
        if eb_res and eb_res.status == "expired":
            return 2
        return 0

    _send_telegram_sync_report(result, eb_res)
    if result.status == "expired" or (eb_res and eb_res.status == "expired"):
        _log(
            f"AUTHENTIFICATION EXPIRÉE (DSP2/SécuriPass) : {result.message} "
            "Veuillez ouvrir l'interface web et cliquer sur 'Renew Account'."
        )
        return 2

    _log(f"ERREUR TECHNIQUE : {result.message}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
