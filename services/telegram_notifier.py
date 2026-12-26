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
from services.reconciliation import find_candidate_recurring_for_pending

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

    today_iso = date.today().isoformat()  # tg-compact-v2
    short_ts = ""
    if cfg.get("tg_show_sync_time") == "1":
        raw_ts = sync_result.get("synced_at")
        parsed_dt = None
        if raw_ts:
            try:
                parsed_dt = datetime.fromisoformat(str(raw_ts)[:19])
            except ValueError:
                parsed_dt = None
        short_ts = (parsed_dt or datetime.now()).strftime("%d/%m \u00b7 %H:%M")

    # DSP2 alerts
    dsp2_warnings: list[str] = []
    for a in accounts:
        days = a.get("consent_days_left")
        st = a.get("sync_status")
        if st == "expired":
            dsp2_warnings.append(f"{a['name']} (expir\u00e9)")
        elif days is not None and days < 7:
            dsp2_warnings.append(f"{a['name']} ({days} j)")
    for alert in sync_result.get("alerts") or []:
        alert_txt = str(alert).strip()
        if alert_txt and alert_txt not in dsp2_warnings:
            dsp2_warnings.append(alert_txt)

    show_balances = cfg.get("tg_show_balances") == "1" and bool(accounts)
    show_added = cfg.get("tg_show_added_details") == "1"
    added_txs, added_count = (
        _filter_added_transactions(sync_result, selected_ids) if show_added else ([], 0)
    )

    # Upcoming balances (date > today). Add AND fitid LIKE 'pending_%' for PDNG only.
    upcoming_entries: list[tuple[dict[str, Any], float, float, float]] = []
    overdraft_alerts: list[str] = []
    # tg-pending-always-v4: toujours lister les operations en attente / a venir, meme sans nouvel ajout
    pending_txs: list[dict[str, Any]] = []
    if accounts:
        acc_ids = [int(a['id']) for a in accounts]
        acc_names = {int(a['id']): str(a['name']) for a in accounts}
        ph = ','.join('?' for _ in acc_ids)
        cols = {r[1] for r in conn.execute('PRAGMA table_info(transactions)').fetchall()}
        conds = ['date > ?']
        if 'fitid' in cols:
            conds.append("LOWER(COALESCE(fitid, '')) LIKE 'pending_%'")
        if 'status' in cols:
            conds.append("LOWER(COALESCE(status, '')) IN ('pending', 'en_attente', 'pdng')")
        if 'is_pending' in cols:
            conds.append('COALESCE(is_pending, 0) = 1')
        where_extra = '(' + ' OR '.join(conds) + ')'
        order_col = 'id DESC' if 'id' in cols else 'rowid DESC'
        memo_expr = 'memo' if 'memo' in cols else "''"
        pre_rec_expr = 'pending_recurring_id' if 'pending_recurring_id' in cols else 'NULL'
        p_rows = conn.execute(
            f'SELECT account_id, date, payee, amount, {memo_expr}, {pre_rec_expr} FROM transactions '
            f'WHERE account_id IN ({ph}) AND {where_extra} ORDER BY date ASC, {order_col} LIMIT 15',
            (*acc_ids, today_iso),
        ).fetchall()
        for r in p_rows:
            aid = int(r[0])
            d_str = str(r[1] or '')[:10]
            payee_str = str(r[2] or 'Operation en attente').strip()
            amt_val = float(r[3] or 0.0)
            memo_str = str(r[4] or '').strip()
            pre_rec_id = int(r[5]) if r[5] is not None else None
            cand_rule, cand_dev = find_candidate_recurring_for_pending(
                conn,
                aid,
                d_str or today_iso,
                amt_val,
                payee=payee_str,
                memo=memo_str,
                pending_recurring_id=pre_rec_id,
            )
            pending_txs.append({
                'account_id': aid,
                'account_name': acc_names.get(aid, ''),
                'date': d_str,
                'payee': payee_str,
                'amount': amt_val,
                'candidate_payee': str(cand_rule['payee'] or '').strip() if cand_rule is not None else '',
                'candidate_amount': float(cand_rule['amount']) if cand_rule is not None else None,
                'is_prelinked': pre_rec_id is not None and cand_rule is not None,
                'deviation': cand_dev,
            })
    if pending_txs and 'upcoming_entries' in locals() and not upcoming_entries:
        by_acc: dict[int, list[float]] = {}
        for t in pending_txs:
            by_acc.setdefault(int(t['account_id']), []).append(float(t['amount']))
        for acc in accounts:
            amts = by_acc.get(int(acc['id']), [])
            if amts:
                c = round(sum(x for x in amts if x > 0), 2)
                d = round(sum(x for x in amts if x < 0), 2)
                upcoming_entries.append((acc, c, d, float(acc['current_balance']) + c + d))
    if show_balances:
        upcoming_entries.clear()
        acc_ids = [int(a["id"]) for a in accounts]
        placeholders = ",".join("?" for _ in acc_ids)
        up_rows = conn.execute(
            f"SELECT account_id, "
            f"COALESCE(SUM(CASE WHEN amount > 0 THEN amount ELSE 0.0 END), 0.0), "
            f"COALESCE(SUM(CASE WHEN amount < 0 THEN amount ELSE 0.0 END), 0.0) "
            f"FROM transactions WHERE account_id IN ({placeholders}) AND date > ? "
            f"GROUP BY account_id",
            (*acc_ids, today_iso),
        ).fetchall()
        upcoming_by_acc = {int(r[0]): (round(float(r[1]), 2), round(float(r[2]), 2)) for r in up_rows}
        for acc in accounts:
            up_cred, up_deb = upcoming_by_acc.get(int(acc["id"]), (0.0, 0.0))
            if up_cred < 0.005 and up_deb > -0.005:
                continue
            up_bal = float(acc["current_balance"]) + up_cred + up_deb
            upcoming_entries.append((acc, up_cred, up_deb, up_bal))
            if up_bal <= -0.005:
                overdraft_alerts.append(
                    f"\u2022 <b>{html.escape(acc['name'])}</b> : <code>{html.escape(_fmt_eur_tg(up_bal, signed=True))}</code>"
                )

    def _fmt_deltas(up_cred: float, up_deb: float) -> str:
        parts = []
        if up_cred >= 0.005:
            parts.append(f"<code>{html.escape(_fmt_eur_tg(up_cred, signed=True))}</code>")
        if up_deb <= -0.005:
            parts.append(f"<code>{html.escape(_fmt_eur_tg(up_deb, signed=True))}</code>")
        return ("  \u21b3 " + "  \u00b7  ".join(parts)) if parts else ""

    # Compact 1-line mode: single account, 0 new ops, no upcoming, no alerts
    if (
        show_balances
        and len(accounts) == 1
        and not added_txs
        and added_count == 0
        and not upcoming_entries
        and not pending_txs
        and not overdraft_alerts
        and not dsp2_warnings
    ):
        acc = accounts[0]
        bal_str = _fmt_eur_tg(float(acc["current_balance"]), signed=True)
        head = "\U0001f9ea <b>[TEST]</b>" if is_test else "\U0001f3e6"
        if short_ts:
            sep = " \u00b7 " if is_test else " "
            head += f"{sep}<b>{html.escape(short_ts)}</b>"
        ras = " (RAS)" if show_added else ""
        return f"{head} \u2014 <b>{html.escape(acc['name'])}</b> : <code>{html.escape(bal_str)}</code>{ras}"[:TELEGRAM_MAX_LEN]

    lines: list[str] = []
    if is_test:
        lines.append(
            f"\U0001f9ea <b>[TEST]</b> \u00b7 <i>{html.escape(short_ts)}</i>" if short_ts else "\U0001f9ea <b>[TEST] Synchro</b>"
        )
    else:
        lines.append(f"\U0001f3e6 <b>{html.escape(short_ts)}</b>" if short_ts else "\U0001f3e6 <b>Synchro</b>")

    # tg-order-v3: en compte unique, l alerte est portee directement par la ligne de solde apres retrait.
    if overdraft_alerts and len(accounts) > 1:
        lines.extend(["", "\U0001f6a8 <b>ALERTE D\u00c9COUVERT \u00c0 VENIR</b>", *overdraft_alerts])

    if show_balances:
        if overdraft_alerts:
            lines.append("")
        if len(accounts) == 1:
            acc = accounts[0]
            bal_str = _fmt_eur_tg(float(acc["current_balance"]), signed=True)
            lines.append(f"\U0001f4b3 <b>{html.escape(acc['name'])}</b> : <code>{html.escape(bal_str)}</code>")
        else:
            lines.extend(["", "\U0001f4b3 <b>Soldes des comptes</b>"])
            for acc in accounts:
                bal_str = _fmt_eur_tg(float(acc["current_balance"]), signed=True)
                lines.append(f"\u2022 <b>{html.escape(acc['name'])}</b> : <code>{html.escape(bal_str)}</code>")
            total_bal = sum(float(a["current_balance"]) for a in accounts)
            lines.append(f"\U0001f4b0 <b>Total</b> : <code>{html.escape(_fmt_eur_tg(total_bal, signed=True))}</code>")

        if upcoming_entries:
            if len(accounts) == 1:
                _, up_cred, up_deb, up_bal = upcoming_entries[0]
                net_up = up_cred + up_deb
                delta_label = (
                    "Retraits \u00e0 venir" if (up_deb <= -0.005 and up_cred < 0.005)
                    else ("Cr\u00e9dits \u00e0 venir" if (up_cred >= 0.005 and up_deb > -0.005) else "Op\u00e9rations \u00e0 venir")
                )
                lines.append(f"\U0001f52e <b>{delta_label}</b> : <code>{html.escape(_fmt_eur_tg(net_up, signed=True))}</code>")
                if up_cred >= 0.005 and up_deb <= -0.005:
                    dline = _fmt_deltas(up_cred, up_deb)
                    if dline:
                        lines.append(dline)
                after_label = "Solde apr\u00e8s retrait" if up_deb <= -0.005 else "Solde apr\u00e8s op\u00e9rations"
                if up_bal <= -0.005:
                    lines.append(f"\U0001f6a8 <b>{after_label}</b> : <code>{html.escape(_fmt_eur_tg(up_bal, signed=True))}</code>")
                else:
                    lines.append(f"\u2705 <b>{after_label}</b> : <code>{html.escape(_fmt_eur_tg(up_bal, signed=True))}</code>")
            else:
                up_title = "Solde \u00e0 venir" if len(upcoming_entries) == 1 else "Soldes \u00e0 venir"
                lines.extend(["", f"\U0001f52e <b>{up_title}</b>"])
                total_up_cred = sum(x[1] for x in upcoming_entries)
                total_up_deb = sum(x[2] for x in upcoming_entries)
                for acc, up_cred, up_deb, up_bal in upcoming_entries:
                    dot = "\u2022 \U0001f6a8 " if up_bal <= -0.005 else "\u2022 "
                    lines.append(f"{dot}<b>{html.escape(acc['name'])}</b> : <code>{html.escape(_fmt_eur_tg(up_bal, signed=True))}</code>")
                    dline = _fmt_deltas(up_cred, up_deb)
                    if dline:
                        lines.append(dline)
                total_up_bal = sum(float(a["current_balance"]) for a in accounts) + total_up_cred + total_up_deb
                lines.append(f"\U0001f4b0 <b>Total \u00e0 venir</b> : <code>{html.escape(_fmt_eur_tg(total_up_bal, signed=True))}</code>")

    if dsp2_warnings:
        lines.extend(["", f"\u26a0\ufe0f <b>DSP2 \u00e0 renouveler :</b> {html.escape(', '.join(dsp2_warnings))}"])

    detail_entries: list[str] = []
    overflow_note = ""
    if show_added:
        lines.append("")
        if added_txs:
            label = "1 nouvelle op\u00e9ration" if added_count == 1 else f"{added_count} nouvelles op\u00e9rations"
            lines.append(f"\U0001f4e5 <b>{label}</b>")
            if len(added_txs) >= 2:
                credits = sum(float(t["amount"]) for t in added_txs if float(t["amount"]) > 0)
                debits = sum(abs(float(t["amount"])) for t in added_txs if float(t["amount"]) < 0)
                if credits > 0 and debits > 0:
                    lines.append(
                        f"\U0001f7e2\u00a0<code>{html.escape(_fmt_eur_tg(credits, signed=True))}</code>"
                        f"  \u00b7  \U0001f534\u00a0<code>{html.escape(_fmt_eur_tg(-debits, signed=True))}</code>"
                    )
                    lines.append(f"\U0001f4ca\u00a0Net : <code>{html.escape(_fmt_eur_tg(credits - debits, signed=True))}</code>")
                elif credits > 0:
                    lines.append(f"\U0001f4ca\u00a0Total : <code>{html.escape(_fmt_eur_tg(credits, signed=True))}</code>")
                elif debits > 0:
                    lines.append(f"\U0001f4ca\u00a0Total : <code>{html.escape(_fmt_eur_tg(-debits, signed=True))}</code>")

            distinct_acc = {str(t.get("account_name") or "").strip() for t in added_txs if str(t.get("account_name") or "").strip()}
            show_acc_tag = len(accounts) > 1 or len(distinct_acc) > 1
            max_items = 15
            for t in added_txs[:max_items]:
                amt = float(t["amount"])
                dot = "\U0001f7e2" if amt > 0 else ("\U0001f534" if amt < 0 else "\u26aa")
                raw_date = str(t.get("date") or "")[:10]
                d_fr = _fmt_short_date(raw_date)
                payee = html.escape(str(t.get("payee") or "Op\u00e9ration").strip()[:56])
                acc_name = html.escape(str(t.get("account_name") or "").strip())
                head_parts = [f"{dot} <b>{d_fr}</b>" if d_fr else dot, f"<code>{html.escape(_fmt_eur_tg(amt, signed=True))}</code>"]
                if show_acc_tag and acc_name:
                    head_parts.append(f"<i>{acc_name}</i>")
                if t.get("is_reconciled"):
                    head_parts.append("<i>\u2713 Rapproch\u00e9e</i>")
                elif len(raw_date) == 10 and raw_date > today_iso:
                    head_parts.append("<i>\u23f3 \u00c0 venir</i>")
                else:
                    head_parts.append("<i>Non rapproch\u00e9e</i>")
                entry_lines = [" \u00b7 ".join(head_parts), payee]
                rec_payee = str(t.get("reconciled_payee") or "").strip()
                if rec_payee:
                    suffix = "" if t.get("is_reconciled") else " (opération pré-liée)"
                    entry_lines.append(f"\U0001f504 <i>Mensualit\u00e9 : {html.escape(rec_payee[:36])}{suffix}</i>")
                detail_entries.append("\n".join(entry_lines))
            if len(added_txs) > max_items:
                overflow_note = f"<i>+ {len(added_txs) - max_items} autre(s) op\u00e9ration(s)</i>"
        elif added_count == 0:
            lines.append("\U0001f4e5 <i>Aucune nouvelle op\u00e9ration</i>")
        else:
            label = "1 nouvelle op\u00e9ration" if added_count == 1 else f"{added_count} nouvelles op\u00e9rations"
            lines.append(f"\U0001f4e5 <b>{label}</b>")

    if pending_txs:
        lines.append('')
        lines.append(f'\u23f3 <b>En attente ({len(pending_txs)})</b>')
        show_p_acc = len(accounts) > 1
        p_cards = []
        for t in pending_txs[:15]:
            amt = float(t['amount'])
            dot = '\U0001f7e2' if amt > 0 else ('\U0001f534' if amt < 0 else '\u26aa')
            d_fr = _fmt_short_date(t['date'])
            parts = [f'{dot} <b>{d_fr}</b>' if d_fr else dot, f'<code>{html.escape(_fmt_eur_tg(amt, signed=True))}</code>']
            if show_p_acc and t['account_name']:
                parts.append(f"<i>{html.escape(t['account_name'])}</i>")
            payee = html.escape(t['payee'][:56])
            card_lines = [' \u00b7 '.join(parts) + '\n' + payee]
            cand_payee = str(t.get('candidate_payee') or '').strip()
            if cand_payee:
                dev = t.get('deviation') or {}
                role_tag = 'pr\u00e9-li\u00e9e' if t.get('is_prelinked') else 'candidate'
                if dev.get('has_deviation'):
                    diff_str = _fmt_eur_tg(float(dev.get('diff_amount') or 0.0), signed=True)
                    pct_str = f"{float(dev.get('pct_diff') or 0.0):.0f}%"
                    rule_amt_str = _fmt_eur_tg(abs(float(t.get('candidate_amount') or 0.0)), signed=False)
                    card_lines.append(
                        f"\u26a0\ufe0f <i>Mensualit\u00e9 : {html.escape(cand_payee[:32])} "
                        f"({role_tag} \u00b7 \u00e9cart {html.escape(diff_str)} / {pct_str} vs {html.escape(rule_amt_str)})</i>"
                    )
                else:
                    card_lines.append(
                        f"\U0001f504 <i>Mensualit\u00e9 : {html.escape(cand_payee[:32])} ({role_tag})</i>"
                    )
            p_cards.append('\n'.join(card_lines))
        lines.append('<blockquote>' + '\n\n'.join(p_cards) + '</blockquote>')
    base_text = "\n".join(lines)
    if not detail_entries:
        return base_text[:TELEGRAM_MAX_LEN]

    kept_entries: list[str] = []
    truncated_note = ""
    for idx, entry in enumerate(detail_entries):
        block = "<blockquote>" + "\n\n".join(kept_entries + [entry]) + "</blockquote>"
        if len(base_text + "\n\n" + block) > TELEGRAM_MAX_LEN - 80:
            truncated_note = f"<i>\u2026 + {len(detail_entries) - idx} autre(s) ligne(s) tronqu\u00e9e(s)</i>"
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
