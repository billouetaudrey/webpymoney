"""Telegram notification service for bank synchronization reports."""

from __future__ import annotations

import html
import json
import os
import sqlite3
from datetime import date, datetime
from typing import Any

import requests

from database import get_accounts_with_balances, get_app_setting, set_app_setting

TELEGRAM_API_BASE = "https://api.telegram.org"
TELEGRAM_MAX_LEN = 4000

TELEGRAM_SETTING_DEFAULTS: dict[str, Any] = {
    "tg_enabled": "0",
    "tg_bot_token": "",
    "tg_chat_id": "",
    "tg_notify_only_if_new": "1",
    "tg_show_balances": "1",
    "tg_show_sync_time": "1",
    "tg_show_added_details": "1",
    "tg_account_ids": [],
}


def _norm_flag(val: Any, default: str = "0") -> str:
    if val is None:
        return default
    if isinstance(val, bool):
        return "1" if val else "0"
    text = str(val).strip().lower()
    if text in ("1", "true", "on", "yes"):
        return "1"
    if text in ("0", "false", "off", "no", ""):
        return "0"
    return default


def _norm_account_ids(raw: Any) -> list[int]:
    if raw is None or raw == "":
        return []
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (ValueError, TypeError):
            return []
    if not isinstance(raw, (list, tuple, set)):
        return []
    out: list[int] = []
    for item in raw:
        try:
            val = int(item)
            if val not in out:
                out.append(val)
        except (ValueError, TypeError):
            continue
    return out


def get_telegram_settings(conn: sqlite3.Connection) -> dict[str, Any]:
    """Load Telegram settings from app_settings with env var fallbacks."""
    stored_token = str(get_app_setting(conn, "tg_bot_token", "") or "").strip()
    env_token = str(os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
    effective_token = stored_token or env_token

    stored_chat = str(get_app_setting(conn, "tg_chat_id", "") or "").strip()
    env_chat = str(os.environ.get("TELEGRAM_CHAT_ID") or "").strip()
    effective_chat = stored_chat or env_chat

    return {
        "tg_enabled": _norm_flag(get_app_setting(conn, "tg_enabled", "0"), "0"),
        "tg_bot_token": effective_token,
        "tg_has_stored_token": bool(stored_token),
        "tg_has_env_token": bool(env_token and not stored_token),
        "tg_chat_id": effective_chat,
        "tg_notify_only_if_new": _norm_flag(get_app_setting(conn, "tg_notify_only_if_new", "1"), "1"),
        "tg_show_balances": _norm_flag(get_app_setting(conn, "tg_show_balances", "1"), "1"),
        "tg_show_sync_time": _norm_flag(get_app_setting(conn, "tg_show_sync_time", "1"), "1"),
        "tg_show_added_details": _norm_flag(get_app_setting(conn, "tg_show_added_details", "1"), "1"),
        "tg_account_ids": _norm_account_ids(get_app_setting(conn, "tg_account_ids", [])),
    }


def save_telegram_settings(conn: sqlite3.Connection, payload: dict[str, Any]) -> dict[str, Any]:
    """Persist Telegram settings into app_settings, preserving stored token when omitted."""
    set_app_setting(conn, "tg_enabled", _norm_flag(payload.get("tg_enabled"), "0"))

    submitted_token = str(payload.get("tg_bot_token") or "").strip()
    if submitted_token:
        set_app_setting(conn, "tg_bot_token", submitted_token)

    set_app_setting(conn, "tg_chat_id", str(payload.get("tg_chat_id") or "").strip())
    set_app_setting(conn, "tg_notify_only_if_new", _norm_flag(payload.get("tg_notify_only_if_new"), "0"))
    set_app_setting(conn, "tg_show_balances", _norm_flag(payload.get("tg_show_balances"), "0"))
    set_app_setting(conn, "tg_show_sync_time", _norm_flag(payload.get("tg_show_sync_time"), "0"))
    set_app_setting(conn, "tg_show_added_details", _norm_flag(payload.get("tg_show_added_details"), "0"))
    set_app_setting(conn, "tg_account_ids", _norm_account_ids(payload.get("tg_account_ids")))
    return get_telegram_settings(conn)


def _fmt_eur_tg(value: float, signed: bool = True) -> str:
    amount = float(value)
    if abs(amount) < 0.005:
        amount = 0.0
    if signed:
        prefix = "+" if amount > 0 else ("-" if amount < 0 else "")
    else:
        prefix = "-" if amount < 0 else ""
    formatted = f"{abs(amount):,.2f}".replace(",", " ").replace(".", ",")
    return f"{prefix}{formatted} €"


def _fmt_sync_timestamp(raw_ts: str | None) -> str:
    if raw_ts:
        try:
            dt = datetime.fromisoformat(str(raw_ts)[:19])
            return dt.strftime("%d/%m/%Y à %H:%M")
        except ValueError:
            pass
    return datetime.now().strftime("%d/%m/%Y à %H:%M")


def _fmt_short_date(raw_date: str | None) -> str:
    if raw_date and len(str(raw_date)) >= 10:
        parts = str(raw_date)[:10].split("-")
        if len(parts) == 3:
            return f"{parts[2]}/{parts[1]}"
    return str(raw_date or "")


def send_telegram_message(bot_token: str, chat_id: str, text: str) -> tuple[bool, str]:
    """Send an HTML message via Telegram Bot API without raising on errors."""
    token = (bot_token or "").strip()
    target_chat = (chat_id or "").strip()
    if not token:
        return False, "Bot Token Telegram manquant."
    if not target_chat:
        return False, "Chat ID Telegram manquant."

    safe_text = text if len(text) <= 4096 else (text[:4080].rstrip() + "\n…")
    url = f"{TELEGRAM_API_BASE}/bot{token}/sendMessage"
    try:
        resp = requests.post(
            url,
            json={
                "chat_id": target_chat,
                "text": safe_text,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            },
            timeout=10,
        )
        if resp.status_code == 200:
            try:
                data = resp.json()
                if data.get("ok"):
                    return True, "Notification Telegram envoyée."
                return False, str(data.get("description") or "Réponse Telegram invalide.")
            except ValueError:
                return True, "Notification Telegram envoyée."

        err_desc = f"HTTP {resp.status_code}"
        try:
            data = resp.json()
            if data.get("description"):
                err_desc = f"{err_desc} : {data['description']}"
        except ValueError:
            if resp.text:
                err_desc = f"{err_desc} : {resp.text[:200]}"
        return False, err_desc
    except Exception as exc:
        return False, f"Erreur réseau Telegram : {exc}"


def _filter_added_transactions(
    sync_result: dict[str, Any],
    selected_ids: list[int],
) -> tuple[list[dict[str, Any]], int]:
    txs = list(sync_result.get("added_transactions") or [])
    if selected_ids:
        id_set = set(selected_ids)
        filtered = [t for t in txs if int(t.get("account_id") or 0) in id_set]
        return filtered, len(filtered)
    raw_count = sync_result.get("added_count")
    count = int(raw_count) if raw_count is not None else len(txs)
    return txs, count


def build_sync_notification_text(
    conn: sqlite3.Connection,
    sync_result: dict[str, Any],
    settings: dict[str, Any] | None = None,
    is_test: bool = False,
) -> str:
    """Build a mobile-friendly HTML Telegram message honoring user toggles."""
    cfg = settings or get_telegram_settings(conn)
    selected_ids = _norm_account_ids(cfg.get("tg_account_ids"))

    all_accounts = get_accounts_with_balances(conn, include_archived=False)
    if selected_ids:
        id_set = set(selected_ids)
        accounts = [a for a in all_accounts if int(a["id"]) in id_set]
    else:
        accounts = all_accounts

    today_iso = date.today().isoformat()
    lines: list[str] = []
    if is_test:
        lines.append("🧪 <b>[TEST] WebPyMoney</b>")
    else:
        lines.append("🏦 <b>WebPyMoney</b>")

    if cfg.get("tg_show_sync_time") == "1":
        ts_str = _fmt_sync_timestamp(sync_result.get("synced_at"))
        lines.append(f"🕒 <i>{html.escape(ts_str)}</i>")

    # Balances + DSP2 alerts
    dsp2_warnings: list[str] = []
    for a in accounts:
        days = a.get("consent_days_left")
        st = a.get("sync_status")
        if st == "expired":
            dsp2_warnings.append(f"{a['name']} (expiré)")
        elif days is not None and days < 7:
            dsp2_warnings.append(f"{a['name']} ({days} j)")
    for alert in sync_result.get("alerts") or []:
        alert_txt = str(alert).strip()
        if alert_txt and alert_txt not in dsp2_warnings:
            dsp2_warnings.append(alert_txt)

    overdraft_alerts: list[str] = []
    alert_insert_idx = len(lines)
    if cfg.get("tg_show_balances") == "1" and accounts:
        lines.append("")
        lines.append("💳 <b>Soldes des comptes</b>")
        for acc in accounts:
            bal_str = _fmt_eur_tg(float(acc["current_balance"]), signed=True)
            lines.append(f"• <b>{html.escape(acc['name'])}</b> : <code>{html.escape(bal_str)}</code>")
        if len(accounts) > 1:
            total_bal = sum(float(a["current_balance"]) for a in accounts)
            lines.append(f"💰 <b>Total</b> : <code>{html.escape(_fmt_eur_tg(total_bal, signed=True))}</code>")

        # Soldes à venir (opérations en base avec date > aujourd'hui).
        # Pour ne compter que les opérations bancaires en attente (PDNG/Woob),
        # ajoute : AND fitid LIKE 'pending_%' dans le WHERE ci-dessous.
        acc_ids = [int(a["id"]) for a in accounts]
        placeholders = ",".join("?" for _ in acc_ids)
        up_rows = conn.execute(
            f"""
            SELECT
                account_id,
                COALESCE(SUM(CASE WHEN amount > 0 THEN amount ELSE 0.0 END), 0.0),
                COALESCE(SUM(CASE WHEN amount < 0 THEN amount ELSE 0.0 END), 0.0)
            FROM transactions
            WHERE account_id IN ({placeholders})
              AND date > ?
            GROUP BY account_id
            """,
            (*acc_ids, today_iso),
        ).fetchall()
        upcoming_by_acc = {
            int(r[0]): (round(float(r[1]), 2), round(float(r[2]), 2))
            for r in up_rows
        }

        upcoming_lines: list[str] = []
        total_up_cred = 0.0
        total_up_deb = 0.0
        for acc in accounts:
            up_cred, up_deb = upcoming_by_acc.get(int(acc["id"]), (0.0, 0.0))
            if up_cred < 0.005 and up_deb > -0.005:
                continue
            total_up_cred += up_cred
            total_up_deb += up_deb
            up_bal = float(acc["current_balance"]) + up_cred + up_deb
            up_bal_str = _fmt_eur_tg(up_bal, signed=True)
            if up_bal <= -0.005:
                overdraft_alerts.append(
                    f"• <b>{html.escape(acc['name'])}</b> : <code>{html.escape(up_bal_str)}</code>"
                )
                upcoming_lines.append(
                    f"• 🚨 <b>{html.escape(acc['name'])}</b> : <code>{html.escape(up_bal_str)}</code>"
                )
            else:
                upcoming_lines.append(
                    f"• <b>{html.escape(acc['name'])}</b> : <code>{html.escape(up_bal_str)}</code>"
                )
            delta_parts: list[str] = []
            if up_cred >= 0.005:
                delta_parts.append(f"➕ <code>{html.escape(_fmt_eur_tg(up_cred, signed=True))}</code>")
            if up_deb <= -0.005:
                delta_parts.append(f"➖ <code>{html.escape(_fmt_eur_tg(up_deb, signed=True))}</code>")
            if delta_parts:
                upcoming_lines.append("  └ " + "  ·  ".join(delta_parts))

        if upcoming_lines:
            lines.append("")
            lines.append("🔮 <b>Soldes à venir</b>")
            lines.extend(upcoming_lines)
            if len(accounts) > 1:
                total_up_bal = sum(float(a["current_balance"]) for a in accounts) + total_up_cred + total_up_deb
                lines.append(
                    f"💰 <b>Total à venir</b> : <code>{html.escape(_fmt_eur_tg(total_up_bal, signed=True))}</code>"
                )

        if overdraft_alerts:
            banner = ["", "🚨 <b>ALERTE DÉCOUVERT À VENIR</b>", *overdraft_alerts]
            lines[alert_insert_idx:alert_insert_idx] = banner

    if dsp2_warnings:
        lines.append("")
        lines.append(f"⚠️ <b>DSP2 à renouveler :</b> {html.escape(', '.join(dsp2_warnings))}")

    # Added operations summary & mobile-friendly cards
    detail_entries: list[str] = []
    overflow_note = ""
    if cfg.get("tg_show_added_details") == "1":
        added_txs, added_count = _filter_added_transactions(sync_result, selected_ids)
        lines.append("")
        if added_txs:
            lines.append(f"📥 <b>Opérations ajoutées ({added_count})</b>")
            credits = sum(float(t["amount"]) for t in added_txs if float(t["amount"]) > 0)
            debits = sum(abs(float(t["amount"])) for t in added_txs if float(t["amount"]) < 0)
            net = credits - debits
            stat_parts: list[str] = []
            if credits > 0:
                stat_parts.append(f"➕\u00a0<code>{html.escape(_fmt_eur_tg(credits, signed=True))}</code>")
            if debits > 0:
                stat_parts.append(f"➖\u00a0<code>{html.escape(_fmt_eur_tg(-debits, signed=True))}</code>")
            if stat_parts:
                lines.append("  ·  ".join(stat_parts))
            if credits > 0 and debits > 0:
                lines.append(f"📊\u00a0Net : <code>{html.escape(_fmt_eur_tg(net, signed=True))}</code>")

            distinct_acc_names = {
                str(t.get("account_name") or "").strip()
                for t in added_txs
                if str(t.get("account_name") or "").strip()
            }
            show_acc_tag = len(accounts) > 1 or len(distinct_acc_names) > 1

            max_items = 15
            for t in added_txs[:max_items]:
                amt = float(t["amount"])
                dot = "🟢" if amt > 0 else ("🔴" if amt < 0 else "⚪")
                raw_date = str(t.get("date") or "")[:10]
                d_fr = _fmt_short_date(raw_date)
                amt_str = html.escape(_fmt_eur_tg(amt, signed=True))
                payee = html.escape(str(t.get("payee") or "Opération").strip()[:56])
                acc_name = html.escape(str(t.get("account_name") or "").strip())

                head_parts = [f"{dot} <b>{d_fr}</b>" if d_fr else dot, f"<code>{amt_str}</code>"]
                if show_acc_tag and acc_name:
                    head_parts.append(f"<i>{acc_name}</i>")
                if t.get("is_reconciled"):
                    head_parts.append("<i>✅ Rapprochée</i>")
                elif len(raw_date) == 10 and raw_date > today_iso:
                    head_parts.append("<i>⏳ À venir</i>")
                else:
                    head_parts.append("<i>Non rapprochée</i>")

                entry_lines = [" · ".join(head_parts), payee]
                rec_payee = str(t.get("reconciled_payee") or "").strip()
                if rec_payee:
                    entry_lines.append(f"🔄 <i>Mensualité : {html.escape(rec_payee[:36])}</i>")
                detail_entries.append("\n".join(entry_lines))

            if len(added_txs) > max_items:
                overflow_note = f"<i>+ {len(added_txs) - max_items} autre(s) opération(s)</i>"
        else:
            lines.append(f"📥 <b>Opérations ajoutées :</b> {added_count}")

    base_text = "\n".join(lines)
    if not detail_entries:
        return base_text[:TELEGRAM_MAX_LEN]

    # Assemble inside a single blockquote with safe truncation below Telegram's 4096-char limit
    kept_entries: list[str] = []
    truncated_note = ""
    for idx, entry in enumerate(detail_entries):
        block = "<blockquote>" + "\n\n".join(kept_entries + [entry]) + "</blockquote>"
        candidate = base_text + "\n" + block
        if len(candidate) > TELEGRAM_MAX_LEN - 80:
            remaining = len(detail_entries) - idx
            truncated_note = f"<i>… + {remaining} autre(s) ligne(s) tronquée(s)</i>"
            break
        kept_entries.append(entry)

    out = base_text
    if kept_entries:
        out += "\n\n<blockquote>" + "\n\n".join(kept_entries) + "</blockquote>"
    if truncated_note:
        out += "\n" + truncated_note
    elif overflow_note:
        out += "\n" + overflow_note
    return out


def notify_sync_result(
    conn: sqlite3.Connection,
    sync_result: dict[str, Any],
    force: bool = False,
) -> tuple[bool, str]:
    """Evaluate Telegram rules and send the sync notification if applicable."""
    try:
        cfg = get_telegram_settings(conn)
        if not force and cfg["tg_enabled"] != "1":
            return False, "Notifications Telegram désactivées."

        if not cfg["tg_bot_token"] or not cfg["tg_chat_id"]:
            return False, "Bot Token ou Chat ID Telegram non configuré."

        selected_ids = _norm_account_ids(cfg.get("tg_account_ids"))
        _, added_count = _filter_added_transactions(sync_result, selected_ids)

        has_critical_alert = bool(sync_result.get("alerts"))
        if not has_critical_alert:
            all_accounts = get_accounts_with_balances(conn, include_archived=False)
            id_set = set(selected_ids) if selected_ids else None
            for acc in all_accounts:
                if id_set is not None and int(acc["id"]) not in id_set:
                    continue
                if acc.get("sync_status") == "expired" or (
                    acc.get("consent_days_left") is not None and acc["consent_days_left"] < 7
                ):
                    has_critical_alert = True
                    break

        if not force and cfg["tg_notify_only_if_new"] == "1" and added_count == 0 and not has_critical_alert:
            return False, "Aucune nouvelle opération à notifier."

        text = build_sync_notification_text(conn, sync_result, settings=cfg, is_test=force)
        return send_telegram_message(cfg["tg_bot_token"], cfg["tg_chat_id"], text)
    except Exception as exc:
        return False, f"Erreur interne notification Telegram : {exc}"
