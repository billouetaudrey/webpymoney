"""WebPyMoney - Personal finance & multi-account web application inspired by Microsoft Money."""

from __future__ import annotations

import calendar
import difflib
import json
import os
import sqlite3
from database import PAYMENT_METHODS, PAYMENT_METHOD_MAP, normalize_payment_method, infer_payment_method
import uuid
from datetime import date, datetime, timedelta
from typing import Any

import pandas as pd
import plotly.graph_objects as go
from flask import (
    Flask,
    Response,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    send_from_directory,
    url_for,
)
from plotly.utils import PlotlyJSONEncoder

from database import (
    DEFAULT_DB_PATH,
    db_session,
    detect_cross_account_transfers,
    get_accounts_with_balances,
    get_app_setting,
    get_categories,
    init_db,
    is_internal_transfer_label,
    is_transfer_category,
    set_app_setting,
)
from services.ofx_importer import import_ofx_file
from services.pdf_report import generate_financial_report_pdf
from services.qif_importer import import_qif_file
from services.reconciliation import (
    evaluate_recurring_amount_deviation,
    find_candidate_recurring_for_pending,
    get_recurring_deviation_thresholds,
    merge_transactions_pair,
)
from services.revolut_csv_importer import import_revolut_csv_file
from services.recurring_io import (
    export_recurring_csv,
    generate_recurring_template_csv,
    import_recurring_csv,
)
from services.scheduler import (
    FREQUENCY_LABELS,
    advance_due_date,
    get_upcoming_occurrences,
    parse_iso_date,
    process_due_recurring, encode_frequency_spec, format_frequency_label, is_valid_frequency, monthly_equivalent_factor, parse_frequency_spec)
from services import enablebanking_sync, woob_sync
from services.updater import (
    check_for_updates,
    get_app_version,
    get_update_apply_status,
    request_update_apply,
)
from services.backup_manager import (
    create_backup,
    ensure_daily_backup,
    get_backup_dir,
    get_backup_settings,
    list_backups,
    restore_backup_file,
    save_backup_settings,
)
from services.category_learner import (
    learn_category_from_transaction,
    learn_from_existing_transactions,
    list_learned_rules,
    reapply_rules_to_uncategorized,
)
from services.telegram_notifier import (
    build_sync_notification_text,
    get_telegram_settings,
    notify_sync_result,
    save_telegram_settings,
    send_telegram_message,
)

FRENCH_MONTHS = [
    "",
    "Janvier",
    "Février",
    "Mars",
    "Avril",
    "Mai",
    "Juin",
    "Juillet",
    "Août",
    "Septembre",
    "Octobre",
    "Novembre",
    "Décembre",
]

FRENCH_MONTHS_SHORT = [
    "",
    "Jan",
    "Fév",
    "Mar",
    "Avr",
    "Mai",
    "Juin",
    "Juil",
    "Août",
    "Sep",
    "Oct",
    "Nov",
    "Déc",
]

ACCOUNT_TYPE_LABELS = {
    "checking": "Compte courant",
    "savings": "Épargne / Livret",
    "credit": "Carte / Crédit",
    "cash": "Espèces",
    "investment": "Placements",
}

MONTHLY_EQUIVALENT_FACTORS = {
    "weekly": 52.0 / 12.0,
    "biweekly": 26.0 / 12.0,
    "monthly": 1.0,
    "quarterly": 1.0 / 3.0,
    "yearly": 1.0 / 12.0,
    "bimonthly": 1.0 / 2.0,
    "fourmonthly": 1.0 / 4.0,
    "semiannual": 1.0 / 6.0,
    "biennial": 1.0 / 24.0,
}


def _safe_float(value: Any, default: float = 0.0) -> float:
    """Parse a float from form input accepting French comma decimal separator."""
    if value is None:
        return default
    text = str(value).strip().replace("\u00a0", "").replace(" ", "").replace(",", ".")
    if not text:
        return default
    try:
        return round(float(text), 2)
    except ValueError:
        return default


def _safe_int(value: Any, default: int | None = None) -> int | None:
    """Parse an integer safely from query or form parameters."""
    if value is None or str(value).strip() == "":
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _safe_redirect(fallback_endpoint: str, **values: Any):
    """Redirect to referrer if it belongs to the same host, else fallback endpoint."""
    next_url = request.form.get("next") or request.referrer
    if next_url and next_url.startswith("/") and not next_url.startswith("//"):
        return redirect(next_url)
    return redirect(url_for(fallback_endpoint, **values))


def _load_transactions_df(
    conn: sqlite3.Connection,
    account_id: int | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
) -> pd.DataFrame:
    """Load transactions joined with category & account metadata into a Pandas DataFrame."""
    clauses = ["a.is_archived = 0"]
    params: list[Any] = []
    if account_id is not None:
        clauses.append("t.account_id = ?")
        params.append(account_id)
    if start_date:
        clauses.append("t.date >= ?")
        params.append(start_date)
    if end_date:
        clauses.append("t.date <= ?")
        params.append(end_date)

    rows = conn.execute(
        f"""
        SELECT
            t.id,
            t.account_id,
            t.category_id,
            t.recurring_id,
            t.pending_recurring_id,
            t.date,
            t.payee,
            t.memo,
            t.payment_method,
            t.amount,
            t.source,
            t.transfer_group_id,
            t.is_reconciled,
            COALESCE(t.is_transfer, 0) AS tx_is_transfer,
            a.name AS account_name,
            a.initial_balance AS account_initial_balance,
            COALESCE(c.name, 'Non catégorisé') AS category_name,
            COALESCE(c.type, CASE WHEN t.amount >= 0 THEN 'income' ELSE 'expense' END) AS category_type,
            COALESCE(c.color, '#6c757d') AS category_color
        FROM transactions t
        JOIN accounts a ON a.id = t.account_id
        LEFT JOIN categories c ON c.id = t.category_id
        WHERE {' AND '.join(clauses)}
        ORDER BY t.date ASC, t.id ASC
        """,
        params,
    ).fetchall()

    columns = [
        "id",
        "account_id",
        "category_id",
        "recurring_id",
        "pending_recurring_id",
        "date",
        "payee",
        "memo",
        "amount",
        "source",
        "transfer_group_id",
        "is_reconciled",
        "tx_is_transfer",
        "account_name",
        "account_initial_balance",
        "category_name",
        "category_type",
        "category_color",
    ]
    if not rows:
        df = pd.DataFrame(columns=columns)
        df["date_dt"] = pd.to_datetime(df["date"])
        df["amount"] = pd.Series(dtype="float64")
        df["account_initial_balance"] = pd.Series(dtype="float64")
        df["is_transfer"] = pd.Series(dtype="bool")
        df["is_opening_entry"] = pd.Series(dtype="bool")
        df["exclude_from_flows"] = pd.Series(dtype="bool")
        return df

    df = pd.DataFrame([dict(r) for r in rows], columns=columns)
    df["date_dt"] = pd.to_datetime(df["date"])
    df["amount"] = df["amount"].astype(float)
    df["account_initial_balance"] = df["account_initial_balance"].astype(float)
    df["is_transfer"] = (
        (df["tx_is_transfer"] == 1)
        | (df["source"] == "transfer")
        | (df["category_type"] == "transfer")
        | df["category_name"].str.lower().str.contains("virement|virmt|transfert", na=False)
    )
    df["is_opening_entry"] = (
        df["payee"]
        .str.strip()
        .str.lower()
        .isin({"solde initial", "opening balance", "solde d'ouverture", "initial balance"})
        & (df["account_initial_balance"].abs() >= 0.005)
    )
    df["exclude_from_flows"] = df["is_transfer"] | df["is_opening_entry"]
    return df


def _figure_to_json(fig: go.Figure) -> str:
    """Serialize a Plotly Figure to JSON for client-side Plotly.js rendering."""
    return json.dumps(fig.to_plotly_json(), cls=PlotlyJSONEncoder)


def _base_layout(title: str = "", height: int = 340) -> dict[str, Any]:
    """Return consistent transparent-background Plotly layout settings."""
    return {
        "title": {"text": title, "font": {"size": 14}},
        "height": height,
        "margin": {"l": 48, "r": 20, "t": 44 if title else 24, "b": 42},
        "paper_bgcolor": "rgba(0,0,0,0)",
        "plot_bgcolor": "rgba(0,0,0,0)",
        "hovermode": "x unified",
        "legend": {
            "orientation": "h",
            "yanchor": "bottom",
            "y": 1.02,
            "xanchor": "right",
            "x": 1,
        },
        "xaxis": {"showgrid": False, "zeroline": False},
        "yaxis": {"gridcolor": "rgba(128,128,128,0.18)", "zerolinecolor": "rgba(128,128,128,0.35)"},
    }


def _parse_user_date(raw: str) -> date | None:
    """Parse a user-supplied date in ISO (YYYY-MM-DD) or French (DD/MM/YYYY) format."""
    text = (raw or "").strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def _add_months_to_date(base: date, months: int) -> date:
    """Return last day of the month that is `months` months ahead of `base`."""
    total_m = (base.year * 12 + (base.month - 1)) + months
    y = total_m // 12
    m = (total_m % 12) + 1
    return date(y, m, calendar.monthrange(y, m)[1])


def _build_annual_chart(
    conn: sqlite3.Connection,
    df_year: pd.DataFrame,
    year: int,
    account_id: int | None,
    height: int = 350,
) -> tuple[str, float, float, float]:
    """Build annual 12-month Income vs Expense chart combining actuals and recurring projections."""
    months = list(range(1, 13))
    labels = [FRENCH_MONTHS_SHORT[m] for m in months]
    today = date.today()

    incomes_map = {m: 0.0 for m in months}
    expenses_map = {m: 0.0 for m in months}

    if not df_year.empty:
        non_transfer = df_year[~df_year["exclude_from_flows"]].copy()
        non_transfer["month"] = non_transfer["date_dt"].dt.month
        for m, val in non_transfer[non_transfer["amount"] > 0].groupby("month")["amount"].sum().items():
            incomes_map[int(m)] += float(val)
        for m, val in non_transfer[non_transfer["amount"] < 0].groupby("month")["amount"].sum().abs().items():
            expenses_map[int(m)] += float(val)

    has_projection = False
    if year >= today.year:
        proj_start = max(today + timedelta(days=1), date(year, 1, 1))
        proj_end = date(year, 12, 31)
        if proj_start <= proj_end:
            upcoming_year = get_upcoming_occurrences(
                conn,
                start_date=proj_start,
                end_date=proj_end,
                account_id=account_id,
            )
            if upcoming_year:
                has_projection = True
                for occ in upcoming_year:
                    occ_m = int(occ["date"][5:7])
                    amt = float(occ["amount"])
                    if amt >= 0:
                        incomes_map[occ_m] += amt
                    else:
                        expenses_map[occ_m] += abs(amt)

    incomes = [round(incomes_map[m], 2) for m in months]
    expenses = [round(expenses_map[m], 2) for m in months]
    nets = [round(i - e, 2) for i, e in zip(incomes, expenses)]

    fig = go.Figure()
    fig.add_trace(
        go.Bar(
            name="Revenus",
            x=labels,
            y=incomes,
            marker_color="#198754",
            hovertemplate="%{x}: %{y:,.2f} €<extra>Revenus</extra>",
        )
    )
    fig.add_trace(
        go.Bar(
            name="Dépenses",
            x=labels,
            y=expenses,
            marker_color="#dc3545",
            hovertemplate="%{x}: %{y:,.2f} €<extra>Dépenses</extra>",
        )
    )
    fig.add_trace(
        go.Scatter(
            name="Balance nette",
            x=labels,
            y=nets,
            mode="lines+markers",
            line={"color": "#0d6efd", "width": 2.5},
            marker={"size": 6},
            hovertemplate="%{x}: %{y:+,.2f} €<extra>Balance nette</extra>",
        )
    )
    title_suffix = " (réel + mensualités prévues)" if has_projection else ""
    layout = _base_layout(f"Revenus & Dépenses {year}{title_suffix}", height=height)
    layout["barmode"] = "group"
    layout["yaxis"]["ticksuffix"] = " €"
    fig.update_layout(**layout)
    return (
        _figure_to_json(fig),
        round(sum(incomes), 2),
        round(sum(expenses), 2),
        round(sum(nets), 2),
    )


def _build_category_donut_chart(
    df_month: pd.DataFrame,
    month_label: str,
    height: int = 350,
) -> str:
    """Build monthly expense breakdown donut chart by category."""
    if not df_month.empty:
        exp_df = df_month[(~df_month["exclude_from_flows"]) & (df_month["amount"] < 0)].copy()
    else:
        exp_df = pd.DataFrame()

    if exp_df.empty:
        fig = go.Figure()
        layout = _base_layout(f"Dépenses par catégorie ({month_label})", height=height)
        layout["hovermode"] = "closest"
        layout["xaxis"] = {"visible": False}
        layout["yaxis"] = {"visible": False}
        layout["annotations"] = [
            {
                "text": "Aucune dépense sur cette période",
                "xref": "paper",
                "yref": "paper",
                "x": 0.5,
                "y": 0.5,
                "showarrow": False,
                "font": {"size": 14, "color": "#6c757d"},
            }
        ]
        fig.update_layout(**layout)
        return _figure_to_json(fig)

    exp_df["abs_amount"] = exp_df["amount"].abs()
    grouped = (
        exp_df.groupby(["category_name", "category_color"], as_index=False)["abs_amount"]
        .sum()
        .sort_values("abs_amount", ascending=False)
    )

    fig = go.Figure(
        data=[
            go.Pie(
                labels=grouped["category_name"].tolist(),
                values=[round(float(v), 2) for v in grouped["abs_amount"].tolist()],
                hole=0.55,
                marker={"colors": grouped["category_color"].tolist()},
                textinfo="percent",
                hovertemplate="<b>%{label}</b><br>%{value:,.2f} € (%{percent})<extra></extra>",
            )
        ]
    )
    layout = _base_layout(f"Dépenses par catégorie ({month_label})", height=height)
    layout["hovermode"] = "closest"
    layout["legend"] = {"orientation": "v", "yanchor": "middle", "y": 0.5, "x": 1.02}
    layout["margin"] = {"l": 16, "r": 120, "t": 44, "b": 20}
    fig.update_layout(**layout)
    return _figure_to_json(fig)


def _compute_balance_series(
    conn: sqlite3.Connection,
    accounts: list[dict[str, Any]],
    range_start: date,
    range_end: date,
    account_id: int | None = None,
    account_ids: set[int] | None = None,
    preloaded_df: pd.DataFrame | None = None,
    preloaded_upcoming: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Compute historical actual & recurring projected daily balance series for [range_start, range_end]."""
    today = date.today()
    if account_ids is not None:
        relevant_accounts = [a for a in accounts if int(a["id"]) in account_ids]
    elif account_id is not None:
        relevant_accounts = [a for a in accounts if int(a["id"]) == account_id]
    else:
        relevant_accounts = list(accounts)

    starting_initial = sum(float(a["initial_balance"]) for a in relevant_accounts)

    if preloaded_df is not None:
        if preloaded_df.empty:
            all_df = preloaded_df
        elif account_ids is not None:
            all_df = preloaded_df[preloaded_df["account_id"].isin(account_ids)]
        elif account_id is not None:
            all_df = preloaded_df[preloaded_df["account_id"] == account_id]
        else:
            all_df = preloaded_df
    else:
        all_df = _load_transactions_df(conn, account_id=account_id)
        if account_ids is not None and not all_df.empty:
            all_df = all_df[all_df["account_id"].isin(account_ids)]

    hist_points: list[tuple[str, float]] = []
    hist_end = min(range_end, today)
    if range_start <= hist_end:
        if all_df.empty:
            hist_idx = pd.date_range(range_start, hist_end, freq="D")
            val = round(starting_initial, 2)
            hist_points = [(d.strftime("%Y-%m-%d"), val) for d in hist_idx]
        else:
            prior_sum = float(all_df[all_df["date_dt"] < pd.Timestamp(range_start)]["amount"].sum())
            base_balance = starting_initial + prior_sum
            window_df = all_df[
                (all_df["date_dt"] >= pd.Timestamp(range_start))
                & (all_df["date_dt"] <= pd.Timestamp(hist_end))
            ]
            hist_idx = pd.date_range(range_start, hist_end, freq="D")
            daily_net = window_df.groupby("date_dt")["amount"].sum().reindex(hist_idx, fill_value=0.0)
            cum_balance = base_balance + daily_net.cumsum()
            hist_points = [(d.strftime("%Y-%m-%d"), round(float(v), 2)) for d, v in zip(cum_balance.index, cum_balance.tolist())]

    if all_df.empty:
        balance_today = starting_initial
    else:
        balance_today = starting_initial + float(all_df[all_df["date_dt"] <= pd.Timestamp(today)]["amount"].sum())

    proj_points: list[tuple[str, float]] = []
    if range_end > today:
        future_tx_df = (
            all_df[(all_df["date_dt"] > pd.Timestamp(today)) & (all_df["date_dt"] <= pd.Timestamp(range_end))]
            if not all_df.empty
            else pd.DataFrame()
        )
        if preloaded_upcoming is not None:
            upcoming = preloaded_upcoming
        else:
            upcoming = get_upcoming_occurrences(
                conn,
                start_date=today + timedelta(days=1),
                end_date=range_end,
                account_id=account_id,
            )
        if account_ids is not None:
            upcoming = [o for o in upcoming if int(o["account_id"]) in account_ids]
        elif account_id is not None:
            upcoming = [o for o in upcoming if int(o["account_id"]) == account_id]

        full_proj_idx = pd.date_range(today, range_end, freq="D")
        proj_changes = pd.Series(0.0, index=full_proj_idx)

        if not future_tx_df.empty:
            for dt_val, amt in future_tx_df.groupby("date_dt")["amount"].sum().items():
                if dt_val in proj_changes.index:
                    proj_changes[dt_val] += float(amt)

        for occ in upcoming:
            occ_dt = pd.Timestamp(occ["date"])
            if occ_dt in proj_changes.index:
                proj_changes[occ_dt] += float(occ["amount"])

        full_proj_series = balance_today + proj_changes.cumsum()
        slice_start = max(range_start, today)
        sliced_proj = full_proj_series[full_proj_series.index >= pd.Timestamp(slice_start)]
        proj_points = [(d.strftime("%Y-%m-%d"), round(float(v), 2)) for d, v in zip(sliced_proj.index, sliced_proj.tolist())]

    start_balance = (
        hist_points[0][1]
        if hist_points
        else (proj_points[0][1] if proj_points else round(balance_today, 2))
    )
    end_balance = (
        proj_points[-1][1]
        if proj_points
        else (hist_points[-1][1] if hist_points else round(balance_today, 2))
    )
    return {
        "hist_points": hist_points,
        "proj_points": proj_points,
        "start_balance": start_balance,
        "end_balance": end_balance,
        "current_balance": round(balance_today, 2),
    }


def _build_cashflow_forecast_chart(
    conn: sqlite3.Connection,
    accounts: list[dict[str, Any]],
    account_id: int | None,
    forecast_months: int = 12,
    start_date_override: date | None = None,
    end_date_override: date | None = None,
    height: int = 340,
    preloaded_df: pd.DataFrame | None = None,
) -> tuple[str, str, date, date, float, float]:
    """Build balance evolution & projection chart across any [start, end] date window."""
    today = date.today()
    hist_days = 60 if forecast_months <= 6 else 90
    range_start = start_date_override or (today - timedelta(days=hist_days))
    range_end = end_date_override or _add_months_to_date(today, forecast_months)

    if range_start > range_end:
        range_start, range_end = range_end, range_start

    # Safety clamp to max 20 years (~7305 days)
    if (range_end - range_start).days > 7305:
        range_start = range_end - timedelta(days=7305)

    horizon_label = (
        f"{range_start.strftime('%d/%m/%Y')} → {range_end.strftime('%d/%m/%Y')}"
        if (start_date_override or end_date_override)
        else f"fin {FRENCH_MONTHS[range_end.month]} {range_end.year}"
    )

    series = _compute_balance_series(
        conn,
        accounts,
        range_start,
        range_end,
        account_id=account_id,
        preloaded_df=preloaded_df,
    )
    hist_dates = [p[0] for p in series["hist_points"]]
    hist_values = [p[1] for p in series["hist_points"]]
    proj_dates = [p[0] for p in series["proj_points"]]
    proj_values = [p[1] for p in series["proj_points"]]
    start_balance = series["start_balance"]
    end_balance = series["end_balance"]

    fig = go.Figure()
    if hist_dates:
        fig.add_trace(
            go.Scatter(
                name="Solde réel",
                x=hist_dates,
                y=hist_values,
                mode="lines+markers" if len(hist_dates) <= 2 else "lines",
                marker={"size": 9},
                fill="tozeroy" if len(hist_dates) > 1 else None,
                fillcolor="rgba(13, 110, 253, 0.10)",
                line={"color": "#0d6efd", "width": 2.5},
                hovertemplate="%{x}: %{y:,.2f} €<extra>Solde réel</extra>",
            )
        )
    if proj_dates:
        fig.add_trace(
            go.Scatter(
                name="Prévision (mensualités)",
                x=proj_dates,
                y=proj_values,
                mode="lines+markers" if len(proj_dates) <= 2 else "lines",
                marker={"size": 8},
                fill="tozeroy" if (not hist_dates and len(proj_dates) > 1) else None,
                fillcolor="rgba(13, 202, 240, 0.10)" if not hist_dates else None,
                line={"color": "#0dcaf0", "width": 2.5, "dash": "dash"},
                hovertemplate="%{x}: %{y:,.2f} €<extra>Prévision</extra>",
            )
        )
    layout = _base_layout(
        f"Évolution du solde ({range_start.strftime('%d/%m/%Y')} → {range_end.strftime('%d/%m/%Y')})",
        height=height,
    )
    layout["yaxis"]["ticksuffix"] = " €"
    fig.update_layout(**layout)
    return _figure_to_json(fig), horizon_label, range_start, range_end, start_balance, end_balance


def _build_monthly_evolution_summary(
    conn: sqlite3.Connection,
    accounts: list[dict[str, Any]],
    account_id: int | None,
    range_start: date,
    range_end: date,
) -> tuple[str, list[dict[str, Any]], float, float]:
    """Build month-by-month balance & cashflow breakdown across [range_start, range_end]."""
    today = date.today()
    relevant_accounts = [a for a in accounts if account_id is None or a["id"] == account_id]
    starting_initial = sum(float(a["initial_balance"]) for a in relevant_accounts)

    all_df = _load_transactions_df(conn, account_id=account_id)
    upcoming = (
        get_upcoming_occurrences(
            conn,
            start_date=today + timedelta(days=1),
            end_date=range_end,
            account_id=account_id,
        )
        if range_end > today
        else []
    )

    # Enumerate months from range_start's month to range_end's month (max 120 months)
    month_tuples: list[tuple[int, int]] = []
    cy, cm = range_start.year, range_start.month
    while (cy, cm) <= (range_end.year, range_end.month) and len(month_tuples) < 120:
        month_tuples.append((cy, cm))
        cm += 1
        if cm > 12:
            cm = 1
            cy += 1

    # Pre-index non-transfer monthly income/expense and total monthly net cashflow
    inc_by_ym: dict[str, float] = {}
    exp_by_ym: dict[str, float] = {}
    net_all_by_ym: dict[str, float] = {}

    if not all_df.empty:
        all_df["ym"] = all_df["date"].str.slice(0, 7)
        for ym, grp in all_df.groupby("ym"):
            net_all_by_ym[ym] = net_all_by_ym.get(ym, 0.0) + float(grp["amount"].sum())
            non_tr = grp[~grp["exclude_from_flows"]]
            inc_by_ym[ym] = inc_by_ym.get(ym, 0.0) + float(non_tr[non_tr["amount"] > 0]["amount"].sum())
            exp_by_ym[ym] = exp_by_ym.get(ym, 0.0) + float(non_tr[non_tr["amount"] < 0]["amount"].sum().__abs__())

    prelinked_rec_dates: dict[int, list[date]] = {}
    if not all_df.empty and "pending_recurring_id" in all_df.columns:
        for _, row in all_df.dropna(subset=["pending_recurring_id"]).iterrows():
            pr_id = int(row["pending_recurring_id"])
            prelinked_rec_dates.setdefault(pr_id, []).append(date.fromisoformat(str(row["date"])[:10]))

    def _occ_covered_by_prelinked(occ: dict[str, Any]) -> bool:
        dates = prelinked_rec_dates.get(int(occ["recurring_id"]))
        if not dates:
            return False
        occ_dt = date.fromisoformat(occ["date"])
        return any(abs((occ_dt - d).days) <= 15 for d in dates)

    for occ in upcoming:
        if _occ_covered_by_prelinked(occ):
            continue
        ym = occ["date"][:7]
        amt = float(occ["amount"])
        net_all_by_ym[ym] = net_all_by_ym.get(ym, 0.0) + amt
        if amt >= 0:
            inc_by_ym[ym] = inc_by_ym.get(ym, 0.0) + amt
        else:
            exp_by_ym[ym] = exp_by_ym.get(ym, 0.0) + abs(amt)

    first_month_start = f"{month_tuples[0][0]:04d}-{month_tuples[0][1]:02d}-01" if month_tuples else range_start.isoformat()
    running_balance = starting_initial
    if not all_df.empty:
        running_balance += float(all_df[all_df["date"] < first_month_start]["amount"].sum())

    rows: list[dict[str, Any]] = []
    total_income = 0.0
    total_expense = 0.0
    current_ym = f"{today.year:04d}-{today.month:02d}"

    for y, m in month_tuples:
        ym = f"{y:04d}-{m:02d}"
        inc = round(inc_by_ym.get(ym, 0.0), 2)
        exp = round(exp_by_ym.get(ym, 0.0), 2)
        net = round(inc - exp, 2)
        running_balance = round(running_balance + net_all_by_ym.get(ym, 0.0), 2)
        total_income += inc
        total_expense += exp
        rows.append(
            {
                "ym": ym,
                "label": f"{FRENCH_MONTHS[m]} {y}",
                "short_label": f"{FRENCH_MONTHS_SHORT[m]} {str(y)[2:]}",
                "is_future": ym > current_ym,
                "is_current": ym == current_ym,
                "income": inc,
                "expense": exp,
                "net": net,
                "end_balance": running_balance,
            }
        )

    fig = go.Figure()
    if rows:
        x_labels = [r["short_label"] for r in rows]
        balances = [r["end_balance"] for r in rows]
        colors = [
            ("#0dcaf0" if r["is_future"] else "#0d6efd") if r["end_balance"] >= 0 else "#dc3545"
            for r in rows
        ]
        fig.add_trace(
            go.Bar(
                name="Solde fin de mois",
                x=x_labels,
                y=balances,
                marker_color=colors,
                hovertemplate="%{x}: %{y:,.2f} €<extra>Solde fin de mois</extra>",
            )
        )
    layout = _base_layout("Solde estimé mois par mois", height=320)
    layout["yaxis"]["ticksuffix"] = " €"
    fig.update_layout(**layout)
    return _figure_to_json(fig), rows, round(total_income, 2), round(total_expense, 2)


def _resolve_evolution_params(today: date) -> dict[str, Any]:
    """Parse shared filter & evolution period query parameters for Dashboard and Evolution views."""
    account_id = _safe_int(request.args.get("account_id"))
    year = _safe_int(request.args.get("year"), today.year) or today.year
    month = _safe_int(request.args.get("month"), today.month) or today.month
    month = max(1, min(12, month))
    forecast_months = _safe_int(request.args.get("forecast_months"), 12) or 12
    if forecast_months not in (2, 6, 12, 24, 36, 60):
        forecast_months = 12

    range_preset = (request.args.get("range_preset") or "").strip().lower()
    raw_f_start = (request.args.get("forecast_start") or "").strip()
    raw_f_end = (request.args.get("forecast_end") or "").strip()
    start_override: date | None = None
    end_override: date | None = None

    if range_preset == "today":
        start_override = today
        end_override = today
    elif range_preset == "month":
        start_override = date(year, month, 1)
        end_override = date(year, month, calendar.monthrange(year, month)[1])
    elif range_preset == "3m":
        start_override = today
        end_override = _add_months_to_date(today, 3)
    elif range_preset == "year":
        start_override = date(year, 1, 1)
        end_override = date(year, 12, 31)
    elif range_preset == "custom" or (raw_f_start or raw_f_end):
        start_override = _parse_user_date(raw_f_start)
        end_override = _parse_user_date(raw_f_end)
        if start_override or end_override:
            range_preset = "custom"
        else:
            range_preset = ""

    custom_range_active = bool(range_preset in ("today", "month", "3m", "year", "custom"))
    forecast_options = []
    for fm, base_lbl in ((2, "2 mois"), (6, "6 mois"), (12, "1 an"), (24, "2 ans"), (36, "3 ans"), (60, "5 ans")):
        target_dt = _add_months_to_date(today, fm)
        forecast_options.append(
            {
                "months": fm,
                "label": f"{base_lbl} (fin {FRENCH_MONTHS_SHORT[target_dt.month]} {target_dt.year})",
            }
        )

    return {
        "account_id": account_id,
        "year": year,
        "month": month,
        "forecast_months": forecast_months,
        "range_preset": range_preset,
        "start_override": start_override,
        "end_override": end_override,
        "custom_range_active": custom_range_active,
        "forecast_options": forecast_options,
    }


def _build_budget_chart(category_rows: list[dict[str, Any]], month_label: str) -> str:
    """Build horizontal bar chart comparing actual expenses vs monthly budget."""
    budgeted = [c for c in category_rows if c["type"] == "expense" and c["monthly_budget"] > 0]
    if not budgeted:
        fig = go.Figure()
        layout = _base_layout(f"Suivi des budgets ({month_label})", height=320)
        layout["xaxis"] = {"visible": False}
        layout["yaxis"] = {"visible": False}
        layout["annotations"] = [
            {
                "text": "Définissez un budget mensuel sur vos catégories pour activer ce graphique",
                "xref": "paper",
                "yref": "paper",
                "x": 0.5,
                "y": 0.5,
                "showarrow": False,
                "font": {"size": 13, "color": "#6c757d"},
            }
        ]
        fig.update_layout(**layout)
        return _figure_to_json(fig)

    names = [c["name"] for c in budgeted][::-1]
    actuals = [round(c["spent"], 2) for c in budgeted][::-1]
    budgets = [round(c["monthly_budget"], 2) for c in budgeted][::-1]

    fig = go.Figure()
    fig.add_trace(
        go.Bar(
            name="Dépensé",
            y=names,
            x=actuals,
            orientation="h",
            marker_color=["#dc3545" if a > b else "#0d6efd" for a, b in zip(actuals, budgets)],
            hovertemplate="%{y}: %{x:,.2f} €<extra>Dépensé</extra>",
        )
    )
    fig.add_trace(
        go.Bar(
            name="Budget fixé",
            y=names,
            x=budgets,
            orientation="h",
            marker_color="rgba(108, 117, 125, 0.35)",
            hovertemplate="%{y}: %{x:,.2f} €<extra>Budget</extra>",
        )
    )
    layout = _base_layout(f"Dépenses vs Budgets ({month_label})", height=max(300, 42 * len(names) + 80))
    layout["barmode"] = "overlay"
    layout["hovermode"] = "y unified"
    layout["margin"] = {"l": 160, "r": 24, "t": 44, "b": 36}
    layout["xaxis"] = {"gridcolor": "rgba(128,128,128,0.18)", "ticksuffix": " €"}
    layout["yaxis"] = {"showgrid": False}
    fig.update_layout(**layout)
    return _figure_to_json(fig)


def _build_recurring_projection_chart(upcoming: list[dict[str, Any]]) -> str:
    """Build 6-month recurring income vs expense projection chart."""
    today = date.today()
    month_keys: list[str] = []
    month_labels: list[str] = []
    for i in range(6):
        total_m = (today.year * 12 + (today.month - 1)) + i
        y = total_m // 12
        m = (total_m % 12) + 1
        month_keys.append(f"{y:04d}-{m:02d}")
        month_labels.append(f"{FRENCH_MONTHS_SHORT[m]} {y}")

    if not upcoming:
        incomes = [0.0] * 6
        expenses = [0.0] * 6
    else:
        df = pd.DataFrame(upcoming)
        df["ym"] = df["date"].str.slice(0, 7)
        inc_s = df[df["amount"] > 0].groupby("ym")["amount"].sum().reindex(month_keys, fill_value=0.0)
        exp_s = df[df["amount"] < 0].groupby("ym")["amount"].sum().abs().reindex(month_keys, fill_value=0.0)
        incomes = [round(float(v), 2) for v in inc_s.tolist()]
        expenses = [round(float(v), 2) for v in exp_s.tolist()]

    nets = [round(i - e, 2) for i, e in zip(incomes, expenses)]

    fig = go.Figure()
    fig.add_trace(go.Bar(name="Revenus prévus", x=month_labels, y=incomes, marker_color="#198754"))
    fig.add_trace(go.Bar(name="Charges prévues", x=month_labels, y=expenses, marker_color="#dc3545"))
    fig.add_trace(
        go.Scatter(
            name="Solde mensuel net",
            x=month_labels,
            y=nets,
            mode="lines+markers",
            line={"color": "#0d6efd", "width": 2.5},
        )
    )
    layout = _base_layout("Projection des mensualités sur 6 mois", height=320)
    layout["barmode"] = "group"
    layout["yaxis"]["ticksuffix"] = " €"
    fig.update_layout(**layout)
    return _figure_to_json(fig)


DEFAULT_DASHBOARD_PREFS: dict[str, Any] = {
    "show_global_banner": True,
    "show_account_kpis": True,
    "show_account_annual_chart": True,
    "show_account_category_chart": True,
    "show_account_forecast_chart": True,
    "show_account_recent_tx": True,
    "hidden_account_ids": [],
}

_MONTHLY_FACTOR_BY_FREQ: dict[str, float] = {
    "weekly": 52.0 / 12.0,
    "biweekly": 26.0 / 12.0,
    "monthly": 1.0,
    "quarterly": 1.0 / 3.0,
    "yearly": 1.0 / 12.0,
    "bimonthly": 1.0 / 2.0,
    "fourmonthly": 1.0 / 4.0,
    "semiannual": 1.0 / 6.0,
    "biennial": 1.0 / 24.0,
}


def _load_dashboard_preferences(conn: sqlite3.Connection) -> dict[str, Any]:
    """Load persisted dashboard preferences from app_settings with safe defaults."""
    saved = get_app_setting(conn, "dashboard_preferences", {})
    prefs = dict(DEFAULT_DASHBOARD_PREFS)
    if isinstance(saved, dict):
        for bool_key in (
            "show_global_banner",
            "show_account_kpis",
            "show_account_annual_chart",
            "show_account_category_chart",
            "show_account_forecast_chart",
            "show_account_recent_tx",
        ):
            if bool_key in saved:
                prefs[bool_key] = bool(saved[bool_key])
        raw_hidden = saved.get("hidden_account_ids")
        if isinstance(raw_hidden, list):
            prefs["hidden_account_ids"] = [int(x) for x in raw_hidden if str(x).isdigit()]
    return prefs


def compute_min_month_balance(
    conn: sqlite3.Connection,
    acc: dict[str, Any],
    all_acc_df: pd.DataFrame,
    today: date | None = None,
) -> tuple[float, str, str]:
    """Compute day-by-day minimum balance over the current calendar month (actual + recurring)."""
    ref_today = today or date.today()
    m_start = date(ref_today.year, ref_today.month, 1)
    m_end = date(ref_today.year, ref_today.month, calendar.monthrange(ref_today.year, ref_today.month)[1])
    m_start_iso = m_start.isoformat()
    m_end_iso = m_end.isoformat()

    initial_bal = float(acc.get("initial_balance") or 0.0)
    if all_acc_df.empty:
        prev_bal = initial_bal
    else:
        prev_bal = initial_bal + float(all_acc_df[all_acc_df["date"] < m_start_iso]["amount"].sum())

    daily_deltas: dict[date, float] = {}
    materialized_rec_keys: set[tuple[int, str]] = set()
    prelinked_rec_dates: dict[int, list[date]] = {}

    if not all_acc_df.empty:
        in_month = all_acc_df[(all_acc_df["date"] >= m_start_iso) & (all_acc_df["date"] <= m_end_iso)]
        for _, row in in_month.iterrows():
            d_dt = date.fromisoformat(str(row["date"])[:10])
            daily_deltas[d_dt] = daily_deltas.get(d_dt, 0.0) + float(row["amount"])
            rec_id = row.get("recurring_id")
            if rec_id is not None and pd.notna(rec_id):
                materialized_rec_keys.add((int(rec_id), str(row["date"])[:10]))
            pre_id = row.get("pending_recurring_id") if "pending_recurring_id" in in_month.columns else None
            if pre_id is not None and pd.notna(pre_id):
                prelinked_rec_dates.setdefault(int(pre_id), []).append(d_dt)

    upcoming = get_upcoming_occurrences(
        conn,
        start_date=max(m_start, ref_today),
        end_date=m_end,
        account_id=int(acc["id"]),
    )
    for occ in upcoming:
        occ_key = (int(occ["recurring_id"]), occ["date"])
        if occ_key in materialized_rec_keys:
            continue
        occ_dt = date.fromisoformat(occ["date"])
        pre_dates = prelinked_rec_dates.get(int(occ["recurring_id"]))
        if pre_dates and any(abs((occ_dt - d).days) <= 15 for d in pre_dates):
            continue
        daily_deltas[occ_dt] = daily_deltas.get(occ_dt, 0.0) + float(occ["amount"])

    running = prev_bal
    min_bal: float | None = None
    min_dt = m_start
    cur_dt = m_start
    while cur_dt <= m_end:
        running = round(running + daily_deltas.get(cur_dt, 0.0), 2)
        if min_bal is None or running < min_bal:
            min_bal = running
            min_dt = cur_dt
        cur_dt += timedelta(days=1)

    final_min = round(min_bal if min_bal is not None else prev_bal, 2)
    status = "success" if final_min > 100.0 else ("warning" if final_min >= 0.0 else "danger")
    return final_min, min_dt.isoformat(), status


def compute_account_savings_capacity(
    conn: sqlite3.Connection,
    acc: dict[str, Any],
    all_acc_df: pd.DataFrame,
    min_month_balance: float,
    today: date | None = None,
) -> dict[str, Any]:
    """Compute structural monthly savings, current-month actual savings, and 12-month projection."""
    ref_today = today or date.today()
    cur_ym = f"{ref_today.year:04d}-{ref_today.month:02d}"

    rules = conn.execute(
        """
        SELECT r.amount, r.frequency, COALESCE(c.type, '') AS cat_type, COALESCE(c.name, '') AS cat_name
        FROM recurring_transactions r
        LEFT JOIN categories c ON c.id = r.category_id
        WHERE r.account_id = ? AND r.is_active = 1
        """,
        (int(acc["id"]),),
    ).fetchall()

    struct_income = 0.0
    struct_expense = 0.0
    for rule in rules:
        cat_name_low = (rule["cat_name"] or "").lower()
        if rule["cat_type"] == "transfer" or "virement" in cat_name_low or "transfert" in cat_name_low:
            continue
        factor = monthly_equivalent_factor(rule["frequency"])
        monthly_amt = float(rule["amount"]) * factor
        if monthly_amt >= 0:
            struct_income += monthly_amt
        else:
            struct_expense += abs(monthly_amt)

    struct_income = round(struct_income, 2)
    struct_expense = round(struct_expense, 2)
    struct_monthly_savings = round(struct_income - struct_expense, 2)
    savings_rate = round((struct_monthly_savings / struct_income) * 100.0, 1) if struct_income > 0 else 0.0

    if all_acc_df.empty:
        actual_income = actual_expense = 0.0
    else:
        cur_df = all_acc_df[
            (all_acc_df["date"].str.startswith(cur_ym))
            & (all_acc_df["date"] <= ref_today.isoformat())
            & (~all_acc_df["exclude_from_flows"])
        ]
        actual_income = round(float(cur_df[cur_df["amount"] > 0]["amount"].sum()), 2)
        actual_expense = round(float(cur_df[cur_df["amount"] < 0]["amount"].sum().__abs__()), 2)

    actual_month_savings = round(actual_income - actual_expense, 2)
    projected_12m_savings = round(struct_monthly_savings * 12.0, 2)

    return {
        "structural_income": struct_income,
        "structural_expense": struct_expense,
        "structural_monthly_savings": struct_monthly_savings,
        "savings_rate": savings_rate,
        "actual_month_income": actual_income,
        "actual_month_expense": actual_expense,
        "actual_month_savings": actual_month_savings,
        "security_margin": round(min_month_balance, 2),
        "projected_12m_savings": projected_12m_savings,
    }


def create_app(db_path: str | None = None) -> Flask:
    """Application factory creating and configuring the WebPyMoney Flask instance."""
    app = Flask(__name__)
    app.config["SECRET_KEY"] = os.environ.get(
        "WEBPYMONEY_SECRET_KEY",
        os.environ.get("PYMONEY_SECRET_KEY", "webpymoney-local-dev-secret"),
    )
    app.config["DATABASE"] = db_path or DEFAULT_DB_PATH
    app.config["MAX_CONTENT_LENGTH"] = 16 * 1024 * 1024  # 16 MB max OFX upload

    init_db(app.config["DATABASE"])

    @app.template_filter("eur")
    def format_eur(value: Any, show_plus: bool = False) -> str:
        """Format numeric amount in French Euro style (e.g., 1 234,56 €)."""
        try:
            num = float(value or 0.0)
        except (TypeError, ValueError):
            num = 0.0
        sign = "+" if show_plus and num > 0 else ("-" if num < 0 else "")
        formatted = f"{abs(num):,.2f}".replace(",", "\u202f").replace(".", ",")
        return f"{sign}{formatted} €"

    @app.template_filter("date_fr")
    def format_date_fr(value: Any) -> str:
        """Format YYYY-MM-DD date string to DD/MM/YYYY."""
        if not value:
            return ""
        try:
            dt = parse_iso_date(str(value)[:10])
            return dt.strftime("%d/%m/%Y")
        except ValueError:
            return str(value)

    @app.before_request
    def auto_process_recurring() -> None:
        """Automatically materialize due recurring transactions on page visits."""
        if request.endpoint in ("static", "manifest_webmanifest", "service_worker"):
            return
        try:
            ensure_daily_backup(app.config["DATABASE"])
        except Exception:
            pass
        with db_session(app.config["DATABASE"]) as conn:
            process_due_recurring(conn, as_of=date.today(), only_auto=True)

    @app.context_processor
    def inject_globals() -> dict[str, Any]:
        """Inject accounts summary, categories, and date helpers into all templates."""
        with db_session(app.config["DATABASE"]) as conn:
            accounts = get_accounts_with_balances(conn, include_archived=False)
            telegram_settings = get_telegram_settings(conn)
            categories = get_categories(conn)
        total_balance = round(sum(float(a["current_balance"]) for a in accounts), 2)
        checking_balance = round(
            sum(
                float(a["current_balance"])
                for a in accounts
                if not int(a.get("is_savings") or (1 if a.get("account_type") == "savings" else 0))
            ),
            2,
        )
        savings_balance = round(
            sum(
                float(a["current_balance"])
                for a in accounts
                if int(a.get("is_savings") or (1 if a.get("account_type") == "savings" else 0))
            ),
            2,
        )
        linked_accounts = [a for a in accounts if a.get("woob_account_id")]
        days_list = [a["consent_days_left"] for a in linked_accounts if a.get("consent_days_left") is not None]
        woob_min_days_left = min(days_list) if days_list else None
        woob_needs_renewal = any(
            a.get("sync_status") in ("expired", "error")
            or (a.get("consent_days_left") is not None and a["consent_days_left"] < 10)
            for a in linked_accounts
        )
        woob_backends = woob_sync.list_configured_backends()
        woob_backend_configured = bool(woob_backends)
        woob_expired_backends: list[dict[str, str]] = []
        seen_expired: set[str] = set()
        for acc in linked_accounts:
            needs = (
                acc.get("sync_status") in ("expired", "error")
                or (acc.get("consent_days_left") is not None and acc["consent_days_left"] < 10)
            )
            if needs:
                bname = acc.get("woob_backend_name") or (
                    woob_backends[0]["backend_name"] if woob_backends else "cragr"
                )
                if bname not in seen_expired:
                    seen_expired.add(bname)
                    binfo = next((b for b in woob_backends if b["backend_name"] == bname), None)
                    label = (
                        binfo["bank_label"]
                        if binfo
                        else (acc.get("bank_name") or bname)
                    )
                    woob_expired_backends.append({"backend_name": bname, "label": label})
        today = date.today()
        nav_banks = sorted({(a.get("bank_name") or "").strip() or "Autres / Manuel" for a in accounts})
        return {
            "app_version": get_app_version(),
            "nav_accounts": accounts,
            "nav_banks": nav_banks,
            "nav_categories": categories,
            "total_balance": total_balance,
            "checking_balance": checking_balance,
            "savings_balance": savings_balance,
            "today_iso": today.isoformat(),
            "current_year": today.year,
            "current_month": today.month,
            "nav_years": [today.year - 2, today.year - 1, today.year, today.year + 1],
            "account_type_labels": ACCOUNT_TYPE_LABELS,
            "frequency_labels": FREQUENCY_LABELS,
            "format_frequency_label": format_frequency_label,
            "parse_frequency_spec": parse_frequency_spec,
            "french_months": FRENCH_MONTHS,
            "woob_has_linked": bool(linked_accounts),
            "woob_needs_renewal": woob_needs_renewal,
            "woob_min_days_left": woob_min_days_left,
            "woob_backend_configured": woob_backend_configured,
            "woob_backends": woob_backends,
            "woob_expired_backends": woob_expired_backends,
        }

    # ------------------------------------------------------------------
    # PWA Manifest & Service Worker
    # ------------------------------------------------------------------
    @app.route("/manifest.webmanifest")
    def manifest_webmanifest():
        """Serve the Web App Manifest with the standard MIME type."""
        static_dir = os.path.join(app.root_path, "static")
        resp = send_from_directory(static_dir, "manifest.json", mimetype="application/manifest+json")
        resp.headers["Cache-Control"] = "no-cache"
        return resp

    @app.route("/sw.js")
    def service_worker():
        """Serve the Service Worker from root scope cleanly."""
        static_dir = os.path.join(app.root_path, "static")
        resp = send_from_directory(static_dir, "sw.js", mimetype="application/javascript")
        resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        resp.headers["Service-Worker-Allowed"] = "/"
        return resp

    # ------------------------------------------------------------------
    # Dashboard & Accounts
    # ------------------------------------------------------------------
    @app.route("/")
    def dashboard():
        today = date.today()
        params = _resolve_evolution_params(today)
        account_id = params["account_id"]
        year = params["year"]
        month = params["month"]
        forecast_months = params["forecast_months"]
        range_preset = params["range_preset"]
        start_override = params["start_override"]
        end_override = params["end_override"]
        custom_range_active = params["custom_range_active"]
        forecast_options = params["forecast_options"]

        year_start = f"{year:04d}-01-01"
        year_end = f"{year:04d}-12-31"
        month_prefix = f"{year:04d}-{month:02d}"
        month_label = f"{FRENCH_MONTHS[month]} {year}"

        with db_session(app.config["DATABASE"]) as conn:
            accounts = get_accounts_with_balances(conn, include_archived=True)
            active_accounts = [a for a in accounts if not a["is_archived"]]
            dashboard_prefs = _load_dashboard_preferences(conn)

            if account_id is not None and not any(a["id"] == account_id for a in active_accounts):
                account_id = None

            all_df = _load_transactions_df(conn, account_id=None)
            df_scoped = all_df if account_id is None else all_df[all_df["account_id"] == account_id]
            df_year = df_scoped[df_scoped["date"].str.startswith(f"{year:04d}-")].copy() if not df_scoped.empty else df_scoped
            df_month = (
                df_year[df_year["date"].str.startswith(month_prefix)].copy()
                if not df_year.empty
                else df_year
            )

            # Monthly & Annual KPIs (excluding internal transfers & duplicate opening balances)
            if df_month.empty:
                month_income = month_expense = 0.0
            else:
                non_tr_m = df_month[~df_month["exclude_from_flows"]]
                month_income = round(float(non_tr_m[non_tr_m["amount"] > 0]["amount"].sum()), 2)
                month_expense = round(float(non_tr_m[non_tr_m["amount"] < 0]["amount"].sum().__abs__()), 2)
            month_net = round(month_income - month_expense, 2)

            if df_year.empty:
                year_income = year_expense = 0.0
            else:
                non_tr_y = df_year[~df_year["exclude_from_flows"]]
                year_income = round(float(non_tr_y[non_tr_y["amount"] > 0]["amount"].sum()), 2)
                year_expense = round(float(non_tr_y[non_tr_y["amount"] < 0]["amount"].sum().__abs__()), 2)
            year_net = round(year_income - year_expense, 2)

            selected_balance = (
                sum(float(a["current_balance"]) for a in active_accounts if a["id"] == account_id)
                if account_id is not None
                else sum(float(a["current_balance"]) for a in active_accounts)
            )

            # Recent transactions
            rec_clauses = ["a.is_archived = 0"]
            rec_params: list[Any] = []
            if account_id is not None:
                rec_clauses.append("t.account_id = ?")
                rec_params.append(account_id)
            recent_rows = conn.execute(
                f"""
                SELECT
                    t.*,
                    a.name AS account_name,
                    COALESCE(c.name, 'Non catégorisé') AS category_name,
                    COALESCE(c.color, '#6c757d') AS category_color,
                    COALESCE(c.icon, 'bi-tag') AS category_icon
                FROM transactions t
                JOIN accounts a ON a.id = t.account_id
                LEFT JOIN categories c ON c.id = t.category_id
                WHERE {' AND '.join(rec_clauses)}
                ORDER BY t.date DESC, t.id DESC
                LIMIT 8
                """,
                rec_params,
            ).fetchall()
            recent_transactions = [dict(r) for r in recent_rows]

            # Upcoming recurring occurrences in the next 30 days
            upcoming = get_upcoming_occurrences(
                conn,
                start_date=today,
                end_date=today + timedelta(days=30),
                account_id=account_id,
            )
            upcoming_net = round(sum(o["amount"] for o in upcoming), 2)

            # Build global Plotly figures
            annual_chart_json, year_income, year_expense, year_net = _build_annual_chart(
                conn, df_year, year, account_id
            )
            category_chart_json = _build_category_donut_chart(df_month, month_label)
            (
                cashflow_chart_json,
                forecast_horizon_label,
                forecast_start_dt,
                forecast_end_dt,
                forecast_start_balance,
                projected_end_balance,
            ) = _build_cashflow_forecast_chart(
                conn,
                active_accounts,
                account_id,
                forecast_months=forecast_months,
                start_date_override=start_override,
                end_date_override=end_override,
                preloaded_df=df_scoped,
            )
            forecast_delta = round(projected_end_balance - forecast_start_balance, 2)

            # Per-account distinct collapsible cards (filtered by preferences unless explicitly selected)
            hidden_ids = set(dashboard_prefs["hidden_account_ids"])
            visible_accounts = [
                a
                for a in active_accounts
                if (account_id is not None and a["id"] == account_id)
                or (account_id is None and a["id"] not in hidden_ids)
            ]
            account_cards: list[dict[str, Any]] = []
            for acc in visible_accounts:
                acc_id = int(acc["id"])
                acc_df = all_df[all_df["account_id"] == acc_id] if not all_df.empty else all_df
                min_bal, min_dt_iso, min_status = compute_min_month_balance(conn, acc, acc_df, today=today)
                acc_enriched = {
                    **acc,
                    "min_month_balance": min_bal,
                    "min_month_date": min_dt_iso,
                    "min_month_status": min_status,
                }
                acc_df_year = acc_df[acc_df["date"].str.startswith(f"{year:04d}-")].copy() if not acc_df.empty else acc_df
                acc_df_month = acc_df_year[acc_df_year["date"].str.startswith(month_prefix)].copy() if not acc_df_year.empty else acc_df_year

                acc_annual_json, acc_y_inc, acc_y_exp, acc_y_net = _build_annual_chart(
                    conn, acc_df_year, year, acc_id, height=250
                )
                acc_cat_json = _build_category_donut_chart(acc_df_month, month_label, height=250)
                acc_fc_json, _, _, _, _, acc_fc_end = _build_cashflow_forecast_chart(
                    conn,
                    [acc],
                    acc_id,
                    forecast_months=6,
                    height=250,
                    preloaded_df=acc_df,
                )

                if acc_df_month.empty:
                    acc_m_inc = acc_m_exp = 0.0
                else:
                    acc_m_flows = acc_df_month[~acc_df_month["exclude_from_flows"]]
                    acc_m_inc = round(float(acc_m_flows[acc_m_flows["amount"] > 0]["amount"].sum()), 2)
                    acc_m_exp = round(float(acc_m_flows[acc_m_flows["amount"] < 0]["amount"].sum().__abs__()), 2)

                acc_recent_rows = conn.execute(
                    """
                    SELECT
                        t.*,
                        COALESCE(c.name, 'Non catégorisé') AS category_name,
                        COALESCE(c.color, '#6c757d') AS category_color,
                        COALESCE(c.icon, 'bi-tag') AS category_icon
                    FROM transactions t
                    LEFT JOIN categories c ON c.id = t.category_id
                    WHERE t.account_id = ?
                    ORDER BY t.date DESC, t.id DESC
                    LIMIT 5
                    """,
                    (acc_id,),
                ).fetchall()

                savings_data = (
                    compute_account_savings_capacity(conn, acc, acc_df, min_bal, today=today)
                    if acc.get("show_savings_capacity")
                    else None
                )

                account_cards.append(
                    {
                        "acc": acc_enriched,
                        "savings": savings_data,
                        "month_income": acc_m_inc,
                        "month_expense": acc_m_exp,
                        "month_net": round(acc_m_inc - acc_m_exp, 2),
                        "year_income": acc_y_inc,
                        "year_expense": acc_y_exp,
                        "year_net": acc_y_net,
                        "projected_6m_balance": acc_fc_end,
                        "annual_chart_json": acc_annual_json,
                        "category_chart_json": acc_cat_json,
                        "forecast_chart_json": acc_fc_json,
                        "recent_transactions": [dict(r) for r in acc_recent_rows],
                    }
                )

            # Year choices from transaction history + current + next 3 years
            year_rows = conn.execute(
                "SELECT DISTINCT substr(date, 1, 4) AS y FROM transactions ORDER BY y DESC"
            ).fetchall()
            available_years = sorted(
                {today.year - 1, today.year, today.year + 1, today.year + 2, today.year + 3, year}
                | {int(r["y"]) for r in year_rows if r["y"] and r["y"].isdigit()},
                reverse=True,
            )

        return render_template(
            "dashboard.html",
            accounts=accounts,
            active_accounts=active_accounts,
            account_cards=account_cards,
            dashboard_prefs=dashboard_prefs,
            selected_account_id=account_id,
            selected_year=year,
            selected_month=month,
            month_label=month_label,
            available_years=available_years,
            forecast_months=forecast_months,
            forecast_options=forecast_options,
            forecast_horizon_label=forecast_horizon_label,
            forecast_start_iso=forecast_start_dt.isoformat(),
            forecast_end_iso=forecast_end_dt.isoformat(),
            forecast_start_balance=forecast_start_balance,
            projected_end_balance=projected_end_balance,
            forecast_delta=forecast_delta,
            custom_range_active=custom_range_active,
            range_preset=range_preset,
            selected_balance=round(selected_balance, 2),
            month_income=month_income,
            month_expense=month_expense,
            month_net=month_net,
            year_income=year_income,
            year_expense=year_expense,
            year_net=year_net,
            recent_transactions=recent_transactions,
            upcoming_occurrences=upcoming[:8],
            upcoming_net=upcoming_net,
            annual_chart_json=annual_chart_json,
            category_chart_json=category_chart_json,
            cashflow_chart_json=cashflow_chart_json,
        )

    @app.route("/dashboard/preferences", methods=["POST"])
    def save_dashboard_preferences():
        with db_session(app.config["DATABASE"]) as conn:
            active_accounts = get_accounts_with_balances(conn, include_archived=False)
            active_ids = [int(a["id"]) for a in active_accounts]

            if request.is_json and request.json is not None:
                payload = request.json
                prefs = {
                    "show_global_banner": bool(payload.get("show_global_banner", True)),
                    "show_account_kpis": bool(payload.get("show_account_kpis", True)),
                    "show_account_annual_chart": bool(payload.get("show_account_annual_chart", True)),
                    "show_account_category_chart": bool(payload.get("show_account_category_chart", True)),
                    "show_account_forecast_chart": bool(payload.get("show_account_forecast_chart", True)),
                    "show_account_recent_tx": bool(payload.get("show_account_recent_tx", True)),
                    "hidden_account_ids": [
                        int(x) for x in (payload.get("hidden_account_ids") or []) if str(x).isdigit()
                    ],
                }
                set_app_setting(conn, "dashboard_preferences", prefs)
                return jsonify({"ok": True, "preferences": prefs})

            visible_raw = request.form.getlist("visible_account_ids")
            visible_set = {int(x) for x in visible_raw if str(x).isdigit()}
            prefs = {
                "show_global_banner": "show_global_banner" in request.form,
                "show_account_kpis": "show_account_kpis" in request.form,
                "show_account_annual_chart": "show_account_annual_chart" in request.form,
                "show_account_category_chart": "show_account_category_chart" in request.form,
                "show_account_forecast_chart": "show_account_forecast_chart" in request.form,
                "show_account_recent_tx": "show_account_recent_tx" in request.form,
                "hidden_account_ids": [aid for aid in active_ids if aid not in visible_set],
            }
            set_app_setting(conn, "dashboard_preferences", prefs)
        flash("Préférences d'affichage du tableau de bord enregistrées.", "success")
        return _safe_redirect("dashboard")

    @app.route("/evolution")
    def evolution():
        today = date.today()
        params = _resolve_evolution_params(today)
        account_id = params["account_id"]
        year = params["year"]
        month = params["month"]
        forecast_months = params["forecast_months"]
        range_preset = params["range_preset"]
        start_override = params["start_override"]
        end_override = params["end_override"]
        custom_range_active = params["custom_range_active"]
        forecast_options = params["forecast_options"]

        with db_session(app.config["DATABASE"]) as conn:
            active_accounts = get_accounts_with_balances(conn, include_archived=False)
            if account_id is not None and not any(a["id"] == account_id for a in active_accounts):
                account_id = None

            selected_balance = (
                sum(float(a["current_balance"]) for a in active_accounts if a["id"] == account_id)
                if account_id is not None
                else sum(float(a["current_balance"]) for a in active_accounts)
            )

            (
                cashflow_chart_json,
                forecast_horizon_label,
                forecast_start_dt,
                forecast_end_dt,
                forecast_start_balance,
                projected_end_balance,
            ) = _build_cashflow_forecast_chart(
                conn,
                active_accounts,
                account_id,
                forecast_months=forecast_months,
                start_date_override=start_override,
                end_date_override=end_override,
            )
            forecast_delta = round(projected_end_balance - forecast_start_balance, 2)

            monthly_chart_json, monthly_rows, period_income, period_expense = _build_monthly_evolution_summary(
                conn,
                active_accounts,
                account_id,
                forecast_start_dt,
                forecast_end_dt,
            )

            year_rows = conn.execute(
                "SELECT DISTINCT substr(date, 1, 4) AS y FROM transactions ORDER BY y DESC"
            ).fetchall()
            available_years = sorted(
                {today.year - 1, today.year, today.year + 1, today.year + 2, today.year + 3, year}
                | {int(r["y"]) for r in year_rows if r["y"] and r["y"].isdigit()},
                reverse=True,
            )

        return render_template(
            "evolution.html",
            active_accounts=active_accounts,
            selected_account_id=account_id,
            selected_year=year,
            selected_month=month,
            available_years=available_years,
            forecast_months=forecast_months,
            forecast_options=forecast_options,
            forecast_horizon_label=forecast_horizon_label,
            forecast_start_iso=forecast_start_dt.isoformat(),
            forecast_end_iso=forecast_end_dt.isoformat(),
            forecast_start_balance=forecast_start_balance,
            projected_end_balance=projected_end_balance,
            forecast_delta=forecast_delta,
            custom_range_active=custom_range_active,
            range_preset=range_preset,
            selected_balance=round(selected_balance, 2),
            cashflow_chart_json=cashflow_chart_json,
            monthly_chart_json=monthly_chart_json,
            monthly_rows=monthly_rows,
            period_income=period_income,
            period_expense=period_expense,
        )

    @app.route("/reports/export-pdf")
    def export_pdf_report():
        """Generate and download a vector graphical PDF report (flows, evolution, by bank)."""
        today = date.today()
        params = _resolve_evolution_params(today)
        year = params["year"]
        month = params["month"]
        forecast_months = params["forecast_months"]
        start_override = params["start_override"]
        end_override = params["end_override"]

        period_mode = (request.args.get("period_mode") or "complete").strip().lower()
        if period_mode not in ("complete", "monthly", "annual"):
            period_mode = "complete"

        if request.args.get("submitted") == "1":
            include_flows = request.args.get("include_flows") == "1"
            include_evolution = request.args.get("include_evolution") == "1"
            include_by_bank = request.args.get("include_by_bank") == "1"
        else:
            include_flows = request.args.get("include_flows", "1") != "0"
            include_evolution = request.args.get("include_evolution", "1") != "0"
            include_by_bank = request.args.get("include_by_bank", "1") != "0"

        filter_target = (request.args.get("filter_target") or "").strip()
        selected_account_id = params["account_id"]
        selected_bank_name = (request.args.get("bank_name") or "").strip() or None
        if filter_target.startswith("account:"):
            selected_account_id = _safe_int(filter_target.split(":", 1)[1])
            selected_bank_name = None
        elif filter_target.startswith("bank:"):
            selected_bank_name = filter_target.split(":", 1)[1].strip() or None
            selected_account_id = None

        with db_session(app.config["DATABASE"]) as conn:
            all_accounts = get_accounts_with_balances(conn, include_archived=False)

            if selected_account_id is not None:
                filtered_accounts = [a for a in all_accounts if int(a["id"]) == selected_account_id]
                scope_label = filtered_accounts[0]["name"] if filtered_accounts else "Compte filtré"
            elif selected_bank_name is not None:
                filtered_accounts = [
                    a
                    for a in all_accounts
                    if ((a.get("bank_name") or "").strip() or "Autres / Manuel") == selected_bank_name
                ]
                scope_label = f"Banque : {selected_bank_name} ({len(filtered_accounts)} compte(s))"
            else:
                filtered_accounts = list(all_accounts)
                scope_label = f"Tous les comptes actifs ({len(filtered_accounts)})"

            filtered_ids = {int(a["id"]) for a in filtered_accounts}
            all_df = _load_transactions_df(conn, account_id=None)
            scoped_df = all_df[all_df["account_id"].isin(filtered_ids)] if (not all_df.empty and filtered_ids) else all_df.iloc[0:0]

            current_balance = round(sum(float(a["current_balance"]) for a in filtered_accounts), 2)
            month_label = f"{FRENCH_MONTHS[month]} {year}"
            ym_prefix = f"{year:04d}-{month:02d}"
            y_prefix = f"{year:04d}-"

            # Monthly & annual flows (excluding internal transfers & opening balances)
            df_month = scoped_df[scoped_df["date"].str.startswith(ym_prefix)] if not scoped_df.empty else scoped_df
            df_year = scoped_df[scoped_df["date"].str.startswith(y_prefix)] if not scoped_df.empty else scoped_df

            if not df_month.empty:
                m_non_tr = df_month[~df_month["exclude_from_flows"]]
                month_income = round(float(m_non_tr[m_non_tr["amount"] > 0]["amount"].sum()), 2)
                month_expense = round(float(m_non_tr[m_non_tr["amount"] < 0]["amount"].sum().__abs__()), 2)
                days_in_m = calendar.monthrange(year, month)[1]
                daily_rows = []
                m_copy = m_non_tr.copy()
                m_copy["day"] = m_copy["date_dt"].dt.day
                inc_by_d = m_copy[m_copy["amount"] > 0].groupby("day")["amount"].sum().to_dict()
                exp_by_d = m_copy[m_copy["amount"] < 0].groupby("day")["amount"].sum().abs().to_dict()
                for d_num in range(1, days_in_m + 1):
                    daily_rows.append(
                        {
                            "day": d_num,
                            "income": round(float(inc_by_d.get(d_num, 0.0)), 2),
                            "expense": round(float(exp_by_d.get(d_num, 0.0)), 2),
                        }
                    )
            else:
                month_income = 0.0
                month_expense = 0.0
                daily_rows = []

            def _top_cats(df_sub: pd.DataFrame) -> list[dict[str, Any]]:
                if df_sub.empty:
                    return []
                exp_sub = df_sub[(~df_sub["exclude_from_flows"]) & (df_sub["amount"] < 0)].copy()
                if exp_sub.empty:
                    return []
                exp_sub["abs_amount"] = exp_sub["amount"].abs()
                grouped = (
                    exp_sub.groupby(["category_name", "category_color"], as_index=False)["abs_amount"]
                    .sum()
                    .sort_values("abs_amount", ascending=False)
                )
                return [
                    {"name": r["category_name"], "color": r["category_color"], "amount": round(float(r["abs_amount"]), 2)}
                    for _, r in grouped.iterrows()
                ]

            month_categories = _top_cats(df_month)
            year_categories = _top_cats(df_year)

            # Annual 12 months breakdown (actuals + recurring projections for >= current year)
            incomes_map = {m: 0.0 for m in range(1, 13)}
            expenses_map = {m: 0.0 for m in range(1, 13)}
            if not df_year.empty:
                y_non_tr = df_year[~df_year["exclude_from_flows"]].copy()
                y_non_tr["m"] = y_non_tr["date_dt"].dt.month
                for m_idx, val in y_non_tr[y_non_tr["amount"] > 0].groupby("m")["amount"].sum().items():
                    incomes_map[int(m_idx)] += float(val)
                for m_idx, val in y_non_tr[y_non_tr["amount"] < 0].groupby("m")["amount"].sum().abs().items():
                    expenses_map[int(m_idx)] += float(val)

            if year >= today.year and filtered_ids:
                p_start = max(today + timedelta(days=1), date(year, 1, 1))
                p_end = date(year, 12, 31)
                if p_start <= p_end:
                    pre_rec_dates_y: dict[int, list[date]] = {}
                    if not all_df.empty and "pending_recurring_id" in all_df.columns:
                        for _, pr_row in all_df.dropna(subset=["pending_recurring_id"]).iterrows():
                            pre_rec_dates_y.setdefault(int(pr_row["pending_recurring_id"]), []).append(
                                date.fromisoformat(str(pr_row["date"])[:10])
                            )
                    up_y = get_upcoming_occurrences(conn, start_date=p_start, end_date=p_end, account_id=None)
                    for occ in up_y:
                        if int(occ["account_id"]) not in filtered_ids:
                            continue
                        occ_dt = date.fromisoformat(occ["date"])
                        pre_dates = pre_rec_dates_y.get(int(occ["recurring_id"]))
                        if pre_dates and any(abs((occ_dt - d).days) <= 15 for d in pre_dates):
                            continue
                        occ_m = int(occ["date"][5:7])
                        amt = float(occ["amount"])
                        if amt >= 0:
                            incomes_map[occ_m] += amt
                        else:
                            expenses_map[occ_m] += abs(amt)

            annual_months = []
            for m_idx in range(1, 13):
                inc_m = round(incomes_map[m_idx], 2)
                exp_m = round(expenses_map[m_idx], 2)
                annual_months.append(
                    {
                        "label": FRENCH_MONTHS_SHORT[m_idx],
                        "income": inc_m,
                        "expense": exp_m,
                        "net": round(inc_m - exp_m, 2),
                    }
                )
            year_income = round(sum(m["income"] for m in annual_months), 2)
            year_expense = round(sum(m["expense"] for m in annual_months), 2)
            year_net = round(year_income - year_expense, 2)

            # Resolve evolution date window
            if start_override and end_override:
                range_start, range_end = start_override, end_override
                evo_label = f"{range_start.strftime('%d/%m/%Y')} → {range_end.strftime('%d/%m/%Y')}"
            elif period_mode == "monthly":
                range_start = date(year, month, 1)
                range_end = date(year, month, calendar.monthrange(year, month)[1])
                evo_label = month_label
            elif period_mode == "annual":
                range_start = date(year, 1, 1)
                range_end = date(year, 12, 31)
                evo_label = f"Année {year}"
            else:
                hist_days = 60 if forecast_months <= 6 else 90
                range_start = today - timedelta(days=hist_days)
                range_end = _add_months_to_date(today, forecast_months)
                evo_label = f"fin {FRENCH_MONTHS[range_end.month]} {range_end.year}"

            if range_start > range_end:
                range_start, range_end = range_end, range_start
            if (range_end - range_start).days > 7305:
                range_start = range_end - timedelta(days=7305)

            upcoming_evo = (
                get_upcoming_occurrences(conn, start_date=today + timedelta(days=1), end_date=range_end, account_id=None)
                if range_end > today
                else []
            )
            evo_series = _compute_balance_series(
                conn,
                all_accounts,
                range_start,
                range_end,
                account_ids=filtered_ids,
                preloaded_df=all_df,
                preloaded_upcoming=upcoming_evo,
            )

            # Monthly evolution table across [range_start, range_end]
            m_tuples: list[tuple[int, int]] = []
            cy, cm = range_start.year, range_start.month
            while (cy, cm) <= (range_end.year, range_end.month) and len(m_tuples) < 120:
                m_tuples.append((cy, cm))
                cm += 1
                if cm > 12:
                    cm = 1
                    cy += 1

            inc_ym: dict[str, float] = {}
            exp_ym: dict[str, float] = {}
            net_all_ym: dict[str, float] = {}
            if not scoped_df.empty:
                scoped_copy = scoped_df.copy()
                scoped_copy["ym"] = scoped_copy["date"].str.slice(0, 7)
                for ym, grp in scoped_copy.groupby("ym"):
                    net_all_ym[ym] = net_all_ym.get(ym, 0.0) + float(grp["amount"].sum())
                    non_tr = grp[~grp["exclude_from_flows"]]
                    inc_ym[ym] = inc_ym.get(ym, 0.0) + float(non_tr[non_tr["amount"] > 0]["amount"].sum())
                    exp_ym[ym] = exp_ym.get(ym, 0.0) + float(non_tr[non_tr["amount"] < 0]["amount"].sum().__abs__())

            for occ in upcoming_evo:
                if int(occ["account_id"]) not in filtered_ids:
                    continue
                ym = occ["date"][:7]
                amt = float(occ["amount"])
                net_all_ym[ym] = net_all_ym.get(ym, 0.0) + amt
                if amt >= 0:
                    inc_ym[ym] = inc_ym.get(ym, 0.0) + amt
                else:
                    exp_ym[ym] = exp_ym.get(ym, 0.0) + abs(amt)

            first_m_start = f"{m_tuples[0][0]:04d}-{m_tuples[0][1]:02d}-01" if m_tuples else range_start.isoformat()
            run_bal = sum(float(a["initial_balance"]) for a in filtered_accounts)
            if not scoped_df.empty:
                run_bal += float(scoped_df[scoped_df["date"] < first_m_start]["amount"].sum())

            evo_monthly_rows = []
            period_income = 0.0
            period_expense = 0.0
            cur_ym = f"{today.year:04d}-{today.month:02d}"
            for yy, mm in m_tuples:
                ym = f"{yy:04d}-{mm:02d}"
                inc_v = round(inc_ym.get(ym, 0.0), 2)
                exp_v = round(exp_ym.get(ym, 0.0), 2)
                run_bal = round(run_bal + net_all_ym.get(ym, 0.0), 2)
                period_income += inc_v
                period_expense += exp_v
                evo_monthly_rows.append(
                    {
                        "ym": ym,
                        "label": f"{FRENCH_MONTHS[mm]} {yy}",
                        "short_label": f"{FRENCH_MONTHS_SHORT[mm]} {str(yy)[2:]}",
                        "is_future": ym > cur_ym,
                        "income": inc_v,
                        "expense": exp_v,
                        "net": round(inc_v - exp_v, 2),
                        "end_balance": run_bal,
                    }
                )

            # By-bank grouping & comparative evolution
            bank_groups: dict[str, list[dict[str, Any]]] = {}
            for acc in filtered_accounts:
                bname = (acc.get("bank_name") or "").strip() or "Autres / Manuel"
                bank_groups.setdefault(bname, []).append(acc)

            bank_period_df = df_month if period_mode == "monthly" else df_year
            bank_period_label = month_label if period_mode == "monthly" else f"Année {year}"
            bank_rows: list[dict[str, Any]] = []
            bank_evolution_series: list[dict[str, Any]] = []

            for bname, b_accs in sorted(
                bank_groups.items(),
                key=lambda item: sum(float(a["current_balance"]) for a in item[1]),
                reverse=True,
            ):
                b_ids = {int(a["id"]) for a in b_accs}
                b_cur = round(sum(float(a["current_balance"]) for a in b_accs), 2)
                if not bank_period_df.empty:
                    b_sub = bank_period_df[bank_period_df["account_id"].isin(b_ids) & (~bank_period_df["exclude_from_flows"])]
                    b_inc = round(float(b_sub[b_sub["amount"] > 0]["amount"].sum()), 2)
                    b_exp = round(float(b_sub[b_sub["amount"] < 0]["amount"].sum().__abs__()), 2)
                else:
                    b_inc = 0.0
                    b_exp = 0.0

                b_series = _compute_balance_series(
                    conn,
                    all_accounts,
                    range_start,
                    range_end,
                    account_ids=b_ids,
                    preloaded_df=all_df,
                    preloaded_upcoming=upcoming_evo,
                )
                merged_pts = list(b_series["hist_points"])
                if b_series["proj_points"]:
                    if merged_pts and b_series["proj_points"][0][0] == merged_pts[-1][0]:
                        merged_pts.extend(b_series["proj_points"][1:])
                    else:
                        merged_pts.extend(b_series["proj_points"])

                bank_rows.append(
                    {
                        "bank_name": bname,
                        "account_count": len(b_accs),
                        "current_balance": b_cur,
                        "period_income": b_inc,
                        "period_expense": b_exp,
                        "end_balance": b_series["end_balance"],
                    }
                )
                bank_evolution_series.append({"bank_name": bname, "points": merged_pts})

        pdf_bytes = generate_financial_report_pdf(
            {
                "generated_on": today,
                "period_mode": period_mode,
                "include_flows": include_flows,
                "include_evolution": include_evolution,
                "include_by_bank": include_by_bank,
                "scope_label": scope_label,
                "account_count": len(filtered_accounts),
                "year": year,
                "month": month,
                "month_label": month_label,
                "current_balance": current_balance,
                "month_income": month_income,
                "month_expense": month_expense,
                "monthly_daily_flows": daily_rows,
                "month_categories": month_categories,
                "year_categories": year_categories,
                "annual_months": annual_months,
                "year_income": year_income,
                "year_expense": year_expense,
                "year_net": year_net,
                "evolution_label": evo_label,
                "range_start": range_start,
                "range_end": range_end,
                "forecast_start_balance": evo_series["start_balance"],
                "forecast_end_balance": evo_series["end_balance"],
                "evolution_hist": evo_series["hist_points"],
                "evolution_proj": evo_series["proj_points"],
                "evolution_monthly_rows": evo_monthly_rows,
                "period_income": round(period_income, 2),
                "period_expense": round(period_expense, 2),
                "bank_period_label": bank_period_label,
                "bank_rows": bank_rows,
                "bank_evolution_series": bank_evolution_series,
            }
        )
        disp = "inline" if request.args.get("preview") == "1" else "attachment"
        filename = f"webpymoney_rapport_{period_mode}_{today.isoformat()}.pdf"
        return Response(
            pdf_bytes,
            mimetype="application/pdf",
            headers={"Content-Disposition": f"{disp}; filename={filename}"},
        )

    @app.route("/accounts")
    def accounts_page():
        with db_session(app.config["DATABASE"]) as conn:
            accounts = get_accounts_with_balances(conn, include_archived=True)
        active_count = sum(1 for a in accounts if not a["is_archived"])
        archived_count = sum(1 for a in accounts if a["is_archived"])
        total_initial = round(sum(float(a["initial_balance"]) for a in accounts), 2)
        total_current = round(sum(float(a["current_balance"]) for a in accounts), 2)
        return render_template(
            "accounts.html",
            accounts=accounts,
            active_count=active_count,
            archived_count=archived_count,
            total_initial=total_initial,
            total_current=total_current,
        )

    @app.route("/accounts/create", methods=["POST"])
    def create_account():
        name = (request.form.get("name") or "").strip()
        if not name:
            flash("Le nom du compte est obligatoire.", "danger")
            return _safe_redirect("dashboard")

        bank_name = (request.form.get("bank_name") or "").strip()
        account_number = (request.form.get("account_number") or "").strip()
        account_type = request.form.get("account_type") or "checking"
        if account_type not in ACCOUNT_TYPE_LABELS:
            account_type = "checking"
        currency = (request.form.get("currency") or "EUR").strip().upper()[:5] or "EUR"
        initial_balance = _safe_float(request.form.get("initial_balance"), 0.0)
        color = (request.form.get("color") or "#0d6efd").strip()
        show_savings_capacity = 1 if request.form.get("show_savings_capacity") else 0
        raw_is_savings = request.form.get("is_savings")
        if raw_is_savings in ("0", "1"):
            is_savings = int(raw_is_savings)
            if is_savings == 1 and account_type == "checking":
                account_type = "savings"
            elif is_savings == 0 and account_type == "savings":
                account_type = "checking"
        else:
            is_savings = 1 if account_type == "savings" else 0

        with db_session(app.config["DATABASE"]) as conn:
            conn.execute(
                """
                INSERT INTO accounts (
                    name, bank_name, account_number, account_type, currency,
                    initial_balance, color, show_savings_capacity, is_savings
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (name, bank_name, account_number, account_type, currency, initial_balance, color, show_savings_capacity, is_savings),
            )
        flash(f"Compte « {name} » créé avec succès.", "success")
        return _safe_redirect("dashboard")

    def _propagate_account_rename(conn: sqlite3.Connection, old_name: str, new_name: str) -> None:
        """Update internal transfer payees referencing the old account name."""
        if not old_name or not new_name or old_name == new_name:
            return
        for prefix in ("Virement vers ", "Virement depuis ", "Virement → ", "Virement ← "):
            conn.execute(
                """
                UPDATE transactions
                SET payee = ?
                WHERE source = 'transfer' AND payee = ?
                """,
                (f"{prefix}{new_name}", f"{prefix}{old_name}"),
            )

    @app.route("/accounts/<int:account_id>/update", methods=["POST"])
    def update_account(account_id: int):
        name = (request.form.get("name") or "").strip()
        if not name:
            flash("Le nom du compte est obligatoire.", "danger")
            return _safe_redirect("dashboard")

        with db_session(app.config["DATABASE"]) as conn:
            existing = conn.execute(
                """
                SELECT name, bank_name, account_number, account_type, initial_balance, color, show_savings_capacity, is_savings
                FROM accounts WHERE id = ?
                """,
                (account_id,),
            ).fetchone()
            if not existing:
                flash("Compte introuvable.", "danger")
                return _safe_redirect("dashboard")
            old_name = existing["name"]
            initial_balance = (
                _safe_float(request.form.get("initial_balance"), float(existing["initial_balance"]))
                if "initial_balance" in request.form
                else float(existing["initial_balance"])
            )
            bank_name = (
                request.form.get("bank_name", "").strip()
                if "bank_name" in request.form
                else existing["bank_name"]
            )
            account_number = (
                request.form.get("account_number", "").strip()
                if "account_number" in request.form
                else existing["account_number"]
            )
            account_type = (
                request.form.get("account_type") or existing["account_type"]
                if "account_type" in request.form
                else existing["account_type"]
            )
            if account_type not in ACCOUNT_TYPE_LABELS:
                account_type = existing["account_type"]
            color = (
                (request.form.get("color") or "").strip() or existing["color"]
                if "color" in request.form
                else existing["color"]
            )
            # Only overwrite show_savings_capacity when the full edit modal is submitted
            if "edit_modal_submitted" in request.form or "account_type" in request.form:
                show_savings_capacity = 1 if request.form.get("show_savings_capacity") else 0
            else:
                show_savings_capacity = int(existing["show_savings_capacity"] or 0)

            raw_is_savings = request.form.get("is_savings")
            if raw_is_savings in ("0", "1"):
                is_savings = int(raw_is_savings)
                if is_savings == 1 and account_type == "checking":
                    account_type = "savings"
                elif is_savings == 0 and account_type == "savings":
                    account_type = "checking"
            elif "account_type" in request.form:
                is_savings = 1 if account_type == "savings" else 0
            else:
                is_savings = int(existing["is_savings"] or 0)

            conn.execute(
                """
                UPDATE accounts
                SET name = ?, bank_name = ?, account_number = ?, account_type = ?,
                    initial_balance = ?, color = ?, show_savings_capacity = ?, is_savings = ?
                WHERE id = ?
                """,
                (
                    name,
                    bank_name,
                    account_number,
                    account_type,
                    initial_balance,
                    color,
                    show_savings_capacity,
                    is_savings,
                    account_id,
                ),
            )
            _propagate_account_rename(conn, old_name, name)
        flash(f"Compte renommé / mis à jour : « {name} ».", "success")
        return _safe_redirect("dashboard")

    @app.route("/accounts/<int:account_id>/rename", methods=["POST"])
    def rename_account(account_id: int):
        new_name = (request.form.get("name") or "").strip()
        if not new_name:
            flash("Le nouveau nom du compte est obligatoire.", "danger")
            return _safe_redirect("dashboard")

        with db_session(app.config["DATABASE"]) as conn:
            existing = conn.execute("SELECT name FROM accounts WHERE id = ?", (account_id,)).fetchone()
            if not existing:
                flash("Compte introuvable.", "danger")
                return _safe_redirect("dashboard")
            old_name = existing["name"]
            conn.execute("UPDATE accounts SET name = ? WHERE id = ?", (new_name, account_id))
            _propagate_account_rename(conn, old_name, new_name)
        flash(f"Compte « {old_name} » renommé en « {new_name} ».", "success")
        return _safe_redirect("dashboard")

    @app.route("/accounts/<int:account_id>/archive", methods=["POST"])
    def toggle_archive_account(account_id: int):
        with db_session(app.config["DATABASE"]) as conn:
            acc = conn.execute("SELECT name, is_archived FROM accounts WHERE id = ?", (account_id,)).fetchone()
            if not acc:
                flash("Compte introuvable.", "danger")
                return _safe_redirect("dashboard")
            new_state = 0 if acc["is_archived"] else 1
            conn.execute("UPDATE accounts SET is_archived = ? WHERE id = ?", (new_state, account_id))
            label = "archivé" if new_state else "réactivé"
            flash(f"Compte « {acc['name']} » {label}.", "info")
        return _safe_redirect("dashboard")

    @app.route("/accounts/<int:account_id>/delete", methods=["POST"])
    def delete_account(account_id: int):
        with db_session(app.config["DATABASE"]) as conn:
            acc = conn.execute("SELECT name FROM accounts WHERE id = ?", (account_id,)).fetchone()
            if not acc:
                flash("Compte introuvable.", "danger")
                return _safe_redirect("accounts_page")
            conn.execute("DELETE FROM accounts WHERE id = ?", (account_id,))
            flash(f"Compte « {acc['name']} » et ses opérations associées supprimés.", "success")
        if request.referrer and "/accounts" in request.referrer:
            return redirect(url_for("accounts_page"))
        return redirect(url_for("dashboard"))

    # ------------------------------------------------------------------
    # Transactions & OFX Import
    # ------------------------------------------------------------------
    @app.context_processor
    def inject_payment_methods():
        return {
            "payment_methods": PAYMENT_METHODS,
            "payment_method_map": PAYMENT_METHOD_MAP,
        }

    @app.route("/transactions")
    def transactions():
        account_id = _safe_int(request.args.get("account_id"))
        category_id = _safe_int(request.args.get("category_id"))
        tx_type = request.args.get("tx_type") or "all"
        month_filter = (request.args.get("month") or "").strip()
        search_q = (request.args.get("q") or "").strip()
        raw_reconciled = (request.args.get("reconciled") or "all").strip().lower()
        if raw_reconciled in ("1", "yes"):
            reconciled = "yes"
        elif raw_reconciled in ("0", "no"):
            reconciled = "no"
        else:
            reconciled = "all"

        clauses = ["a.is_archived = 0"]

        duplicates = (request.args.get("duplicates") or "").strip()
        payment_method = normalize_payment_method(request.args.get("payment_method"))
        if payment_method:
            clauses.append("t.payment_method = ?")
            params.append(payment_method)

        if duplicates == "same_day":

            clauses.append(

                "EXISTS (SELECT 1 FROM transactions t2 WHERE t2.id != t.id "

                "AND t2.account_id = t.account_id AND t2.date = t.date "

                "AND ABS(t2.amount - t.amount) < 0.005)"

            )

        elif duplicates == "near_7d":

            clauses.append(

                "EXISTS (SELECT 1 FROM transactions t2 WHERE t2.id != t.id "

                "AND t2.account_id = t.account_id "

                "AND ABS(julianday(t2.date) - julianday(t.date)) <= 7 "

                "AND ABS(t2.amount - t.amount) < 0.005)"

            )
        params: list[Any] = []

        if account_id is not None:
            clauses.append("t.account_id = ?")
            params.append(account_id)
        if category_id is not None:
            clauses.append("t.category_id = ?")
            params.append(category_id)
        if tx_type == "income":
            clauses.append("t.amount > 0 AND t.source != 'transfer'")
        elif tx_type == "expense":
            clauses.append("t.amount < 0 AND t.source != 'transfer'")
        elif tx_type == "transfer":
            clauses.append("t.source = 'transfer'")
        if month_filter and len(month_filter) == 7:
            clauses.append("substr(t.date, 1, 7) = ?")
            params.append(month_filter)
        if search_q:
            clauses.append("(LOWER(t.payee) LIKE ? OR LOWER(t.memo) LIKE ?)")
            like_pattern = f"%{search_q.lower()}%"
            params.extend([like_pattern, like_pattern])
        if reconciled == "yes":
            clauses.append("COALESCE(t.is_reconciled, 0) = 1")
        elif reconciled == "no":
            clauses.append("COALESCE(t.is_reconciled, 0) = 0")

        with db_session(app.config["DATABASE"]) as conn:
            rows = conn.execute(
                f"""
                SELECT
                    t.*,
                    a.name AS account_name,
                    a.currency AS account_currency,
                    COALESCE(c.name, 'Non catégorisé') AS category_name,
                    COALESCE(c.color, '#6c757d') AS category_color,
                    COALESCE(c.icon, 'bi-tag') AS category_icon,
                    COALESCE(c.type, 'expense') AS category_type,
                    r.payee AS recurring_payee,
                    pr.payee AS pending_recurring_payee,
                    pr.amount AS pending_recurring_amount,
                    COALESCE(t.is_unseen, 0) AS is_unseen,
                    (
                        SELECT pt.account_id
                        FROM transactions pt
                        WHERE pt.transfer_group_id = t.transfer_group_id
                          AND t.transfer_group_id IS NOT NULL
                          AND t.transfer_group_id != ''
                          AND pt.id != t.id
                        LIMIT 1
                    ) AS peer_account_id,
                    (
                        SELECT pt.id
                        FROM transactions pt
                        WHERE pt.transfer_group_id = t.transfer_group_id
                          AND t.transfer_group_id IS NOT NULL
                          AND t.transfer_group_id != ''
                          AND pt.id != t.id
                        LIMIT 1
                    ) AS peer_tx_id
                FROM transactions t
                JOIN accounts a ON a.id = t.account_id
                LEFT JOIN categories c ON c.id = t.category_id
                LEFT JOIN recurring_transactions r ON r.id = t.recurring_id
                LEFT JOIN recurring_transactions pr ON pr.id = t.pending_recurring_id
                WHERE {' AND '.join(clauses)}
                ORDER BY {"ABS(t.amount) DESC, t.date DESC, t.id DESC" if duplicates else "t.date DESC, t.id DESC"}
                LIMIT 500
                """,
                params,
            ).fetchall()
            tx_list = [dict(r) for r in rows]
            unseen_ids = [int(row["id"]) for row in tx_list if row.get("is_unseen")]
            if unseen_ids:
                placeholders = ",".join("?" for _ in unseen_ids)
                conn.execute(
                    f"UPDATE transactions SET is_unseen = 0 WHERE id IN ({placeholders})",
                    unseen_ids,
                )

            accounts = get_accounts_with_balances(conn, include_archived=False)
            pct_thresh, abs_thresh = get_recurring_deviation_thresholds(conn)
            today_iso = date.today().isoformat()
            other_acc_tokens = [
                (int(a["id"]), a["name"].strip().lower())
                for a in accounts
                if len(a["name"].strip()) >= 2
            ]
            for tx in tx_list:
                is_pending_or_upcoming = (
                    (not tx.get("is_reconciled"))
                    or (str(tx.get("date") or "")[:10] > today_iso)
                    or str(tx.get("fitid") or "").startswith("pending_")
                )
                tx["is_pending_or_upcoming"] = is_pending_or_upcoming
                tx["pending_deviation"] = None
                tx["suggested_recurring_id"] = None
                tx["suggested_recurring_payee"] = None
                tx["suggested_recurring_amount"] = None
                tx["suggested_deviation"] = None

                if tx.get("pending_recurring_id") and tx.get("pending_recurring_amount") is not None:
                    tx["pending_deviation"] = evaluate_recurring_amount_deviation(
                        float(tx["amount"]),
                        float(tx["pending_recurring_amount"]),
                        pct_thresh,
                        abs_thresh,
                    )
                elif is_pending_or_upcoming and not tx.get("recurring_id"):
                    cand_rule, cand_dev = find_candidate_recurring_for_pending(
                        conn,
                        int(tx["account_id"]),
                        str(tx["date"])[:10],
                        float(tx["amount"]),
                        payee=str(tx.get("payee") or ""),
                        memo=str(tx.get("memo") or ""),
                    )
                    if cand_rule is not None and cand_dev is not None:
                        tx["suggested_recurring_id"] = int(cand_rule["id"])
                        tx["suggested_recurring_payee"] = cand_rule["payee"]
                        tx["suggested_recurring_amount"] = round(float(cand_rule["amount"]), 2)
                        tx["suggested_deviation"] = cand_dev

                if tx.get("peer_account_id"):
                    tx["guessed_peer_account_id"] = tx["peer_account_id"]
                    continue
                haystack = f"{tx.get('payee') or ''} {tx.get('memo') or ''}".lower()
                guessed = None
                for aid, token in other_acc_tokens:
                    if aid == int(tx["account_id"]):
                        continue
                    if token in haystack:
                        guessed = aid
                        break
                tx["guessed_peer_account_id"] = guessed

            categories = get_categories(conn)
            imports = conn.execute(
                """
                SELECT i.*, a.name AS account_name
                FROM ofx_imports i
                JOIN accounts a ON a.id = i.account_id
                ORDER BY i.imported_at DESC, i.id DESC
                LIMIT 8
                """
            ).fetchall()
            recent_imports = [dict(r) for r in imports]

        # Summarize filtered results with Pandas (excluding internal transfers & opening entries)
        if tx_list:
            df = pd.DataFrame(tx_list)
            tx_is_tr = df["is_transfer"].fillna(0).astype(int) == 1 if "is_transfer" in df.columns else False
            cat_is_tr = df["category_name"].str.lower().str.contains("virement|transfert", na=False)
            non_transfer = df[(df["source"] != "transfer") & (df["category_type"] != "transfer") & (~tx_is_tr) & (~cat_is_tr)]
            filtered_income = round(float(non_transfer[non_transfer["amount"] > 0]["amount"].sum()), 2)
            filtered_expense = round(float(non_transfer[non_transfer["amount"] < 0]["amount"].sum().__abs__()), 2)
        else:
            filtered_income = 0.0
            filtered_expense = 0.0

        return render_template(
            "transactions.html",
            transactions=tx_list,
            accounts=accounts,
            categories=categories,
            recent_imports=recent_imports,
            filters={
                "account_id": account_id,
                "category_id": category_id,
                "tx_type": tx_type,
                "month": month_filter,
                "q": search_q,
                "reconciled": reconciled,
            },
            filtered_income=filtered_income,
            filtered_expense=filtered_expense,
            filtered_net=round(filtered_income - filtered_expense, 2),
            duplicates=duplicates, payment_method=payment_method,
        )

    @app.route("/transactions/create", methods=["POST"])
    def create_transaction():
        account_id = _safe_int(request.form.get("account_id"))
        category_id = _safe_int(request.form.get("category_id"))
        tx_date = (request.form.get("date") or date.today().isoformat()).strip()
        payee = (request.form.get("payee") or "").strip()
        memo = (request.form.get("memo") or "").strip()
        tx_sign = request.form.get("tx_sign") or "expense"
        raw_amount = abs(_safe_float(request.form.get("amount"), 0.0))
        is_reconciled = 1 if request.form.get("is_reconciled") else 0

        if not account_id or not payee or raw_amount <= 0:
            flash("Veuillez renseigner un compte, un libellé et un montant positif.", "danger")
            return _safe_redirect("transactions")

        signed_amount = raw_amount if tx_sign == "income" else -raw_amount

        with db_session(app.config["DATABASE"]) as conn:
            tx_is_transfer = 1 if (
                is_transfer_category(conn, category_id, payee=payee, memo=memo)
                or is_internal_transfer_label(payee, memo)
            ) else 0
            pm_val = normalize_payment_method(request.form.get("payment_method")) or infer_payment_method(payee, memo, "manual", tx_is_transfer)
            conn.execute(
                """
                INSERT INTO transactions (
                    account_id, category_id, date, payee, memo, payment_method, amount, source, is_reconciled, is_transfer
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, 'manual', ?, ?)
                """,
                (account_id, category_id, tx_date, payee, memo, pm_val, signed_amount, is_reconciled, tx_is_transfer),
            )
            if not tx_is_transfer and category_id:
                learn_category_from_transaction(
                    conn, payee=payee, memo=memo, amount=signed_amount, category_id=category_id
                )
            detect_cross_account_transfers(conn)
        flash(f"Opération « {payee} » enregistrée.", "success")
        return _safe_redirect("transactions")

    def _read_frequency(source: Any, default: str = "monthly") -> str:
        if hasattr(source, "get"):
            raw_int = str(source.get("frequency_interval") or "").strip()
            raw_unit = str(source.get("frequency_unit") or "").strip()
            if raw_int or raw_unit:
                if not raw_int or not raw_unit:
                    return "__invalid__"
                try:
                    return encode_frequency_spec(raw_int, raw_unit)
                except ValueError:
                    return "__invalid__"
            return str(source.get("frequency") or default).strip() or default
        return default

    def _create_recurring_transfer_pair(
        conn: sqlite3.Connection,
        *,
        from_account_id: int,
        to_account_id: int,
        src_name: str,
        dst_name: str,
        cat_id: int | None,
        amount: float,
        memo: str,
        frequency: str,
        start_dt: date,
        end_date_str: str | None,
        auto_create: int,
        link_source_tx: bool,
        source_tx_id: int | None,
        peer_tx_id: int | None,
    ) -> tuple[int, int]:
        """Create two paired recurring rules for an inter-account transfer."""
        start_iso = start_dt.isoformat()
        day_of_month = start_dt.day
        rec_group_id = uuid.uuid4().hex[:16]

        cur_out = conn.execute(
            """
            INSERT INTO recurring_transactions (
                account_id, category_id, transfer_group_id, payee, memo, payment_method, amount,
                frequency, day_of_month, start_date, end_date, next_due_date, auto_create, is_active
            )
            VALUES (?, ?, ?, ?, ?, 'virement', ?, ?, ?, ?, ?, ?, ?, 1)
            """,
            (
                from_account_id,
                cat_id,
                rec_group_id,
                f"Virement vers {dst_name}",
                memo,
                -amount,
                frequency,
                day_of_month,
                start_iso,
                end_date_str,
                start_iso,
                auto_create,
            ),
        )
        out_rule_id = int(cur_out.lastrowid)

        cur_in = conn.execute(
            """
            INSERT INTO recurring_transactions (
                account_id, category_id, transfer_group_id, payee, memo, payment_method, amount,
                frequency, day_of_month, start_date, end_date, next_due_date, auto_create, is_active
            )
            VALUES (?, ?, ?, ?, ?, 'virement', ?, ?, ?, ?, ?, ?, ?, 1)
            """,
            (
                to_account_id,
                cat_id,
                rec_group_id,
                f"Virement depuis {src_name}",
                memo,
                amount,
                frequency,
                day_of_month,
                start_iso,
                end_date_str,
                start_iso,
                auto_create,
            ),
        )
        in_rule_id = int(cur_in.lastrowid)

        if link_source_tx and source_tx_id:
            src_tx = conn.execute(
                "SELECT id, account_id, date, amount, recurring_id, transfer_group_id FROM transactions WHERE id = ?",
                (source_tx_id,),
            ).fetchone()
            candidates: list[sqlite3.Row] = []
            if src_tx:
                candidates.append(src_tx)
                if peer_tx_id and peer_tx_id != source_tx_id:
                    peer_row = conn.execute(
                        "SELECT id, account_id, date, amount, recurring_id FROM transactions WHERE id = ?",
                        (peer_tx_id,),
                    ).fetchone()
                    if peer_row:
                        candidates.append(peer_row)
                elif src_tx["transfer_group_id"]:
                    peer_row = conn.execute(
                        "SELECT id, account_id, date, amount, recurring_id FROM transactions WHERE transfer_group_id = ? AND id != ? LIMIT 1",
                        (src_tx["transfer_group_id"], source_tx_id),
                    ).fetchone()
                    if peer_row:
                        candidates.append(peer_row)

            for cand in candidates:
                c_acc = int(cand["account_id"])
                c_amt = float(cand["amount"])
                target_rule_id = None
                if c_acc == from_account_id and c_amt < 0:
                    target_rule_id = out_rule_id
                elif c_acc == to_account_id and c_amt >= 0:
                    target_rule_id = in_rule_id
                if target_rule_id is None:
                    continue
                if not cand["recurring_id"]:
                    conflict = conn.execute(
                        "SELECT id FROM transactions WHERE recurring_id = ? AND date = ?",
                        (target_rule_id, cand["date"]),
                    ).fetchone()
                    if not conflict:
                        conn.execute(
                            "UPDATE transactions SET recurring_id = ?, is_transfer = 1 WHERE id = ?",
                            (target_rule_id, int(cand["id"])),
                        )
                conn.execute(
                    "UPDATE recurring_transactions SET last_generated_date = ? WHERE id = ? AND (last_generated_date IS NULL OR last_generated_date < ?)",
                    (cand["date"], target_rule_id, cand["date"]),
                )

        if auto_create and start_dt <= date.today():
            process_due_recurring(conn, as_of=date.today(), only_auto=True, recurring_id=out_rule_id)
            process_due_recurring(conn, as_of=date.today(), only_auto=True, recurring_id=in_rule_id)

        return out_rule_id, in_rule_id

    @app.route("/transactions/transfer", methods=["POST"])
    def create_transfer():
        from_account_id = _safe_int(request.form.get("from_account_id"))
        to_account_id = _safe_int(request.form.get("to_account_id"))
        tx_date = (request.form.get("date") or date.today().isoformat()).strip()
        amount = abs(_safe_float(request.form.get("amount"), 0.0))
        memo = (request.form.get("memo") or "").strip()
        transfer_mode = (request.form.get("transfer_mode") or "once").strip()
        is_recurring = transfer_mode == "recurring" or bool(request.form.get("is_recurring"))

        if not from_account_id or not to_account_id or from_account_id == to_account_id or amount <= 0:
            flash("Sélectionnez deux comptes distincts et un montant strictement positif.", "danger")
            return _safe_redirect("transactions")

        with db_session(app.config["DATABASE"]) as conn:
            src = conn.execute("SELECT name FROM accounts WHERE id = ?", (from_account_id,)).fetchone()
            dst = conn.execute("SELECT name FROM accounts WHERE id = ?", (to_account_id,)).fetchone()
            if not src or not dst:
                flash("Compte source ou destination introuvable.", "danger")
                return _safe_redirect("transactions")

            cat_row = conn.execute("SELECT id FROM categories WHERE type = 'transfer' LIMIT 1").fetchone()
            cat_id = int(cat_row["id"]) if cat_row else None

            if is_recurring:
                frequency = _read_frequency(request.form)
                if not is_valid_frequency(frequency):
                    flash("Fréquence invalide pour le virement régulier.", "danger")
                    return _safe_redirect("recurring")
                end_date_str = (request.form.get("end_date") or "").strip() or None
                auto_create = 1 if request.form.get("auto_create") else 0
                source_tx_id = _safe_int(request.form.get("source_tx_id"))
                peer_tx_id = _safe_int(request.form.get("peer_tx_id"))
                link_source_tx = bool(request.form.get("link_source_tx"))
                try:
                    start_dt = parse_iso_date(tx_date)
                except ValueError:
                    start_dt = date.today()

                _create_recurring_transfer_pair(
                    conn,
                    from_account_id=from_account_id,
                    to_account_id=to_account_id,
                    src_name=src["name"],
                    dst_name=dst["name"],
                    cat_id=cat_id,
                    amount=amount,
                    memo=memo,
                    frequency=frequency,
                    start_dt=start_dt,
                    end_date_str=end_date_str,
                    auto_create=auto_create,
                    link_source_tx=link_source_tx,
                    source_tx_id=source_tx_id,
                    peer_tx_id=peer_tx_id,
                )

                freq_label = format_frequency_label(frequency).lower()
                flash(
                    f"Virement régulier de {amount:.2f} € programmé ({src['name']} → {dst['name']}, {freq_label}).",
                    "success",
                )
                return _safe_redirect("recurring")

            group_id = uuid.uuid4().hex[:16]
            conn.execute(
                """
                INSERT INTO transactions (
                    account_id, category_id, transfer_group_id, date, payee, memo, payment_method, amount, source, is_reconciled, is_transfer
                )
                VALUES (?, ?, ?, ?, ?, ?, 'virement', ?, 'transfer', 1, 1)
                """,
                (from_account_id, cat_id, group_id, tx_date, f"Virement vers {dst['name']}", memo, -amount),
            )
            conn.execute(
                """
                INSERT INTO transactions (
                    account_id, category_id, transfer_group_id, date, payee, memo, payment_method, amount, source, is_reconciled, is_transfer
                )
                VALUES (?, ?, ?, ?, ?, ?, 'virement', ?, 'transfer', 1, 1)
                """,
                (to_account_id, cat_id, group_id, tx_date, f"Virement depuis {src['name']}", memo, amount),
            )
        flash(f"Virement interne de {amount:.2f} € enregistré ({src['name']} → {dst['name']}).", "success")
        return _safe_redirect("transactions")

    @app.route("/transactions/<int:tx_id>/make-recurring", methods=["POST"])
    def make_transaction_recurring(tx_id: int):
        """Turn an existing transaction into a recurring schedule or paired transfer."""
        with db_session(app.config["DATABASE"]) as conn:
            tx = conn.execute("SELECT * FROM transactions WHERE id = ?", (tx_id,)).fetchone()
            if not tx:
                flash("Opération source introuvable.", "danger")
                return _safe_redirect("transactions")

            memo = (request.form.get("memo") if "memo" in request.form else tx["memo"] or "").strip()
            tx_sign = request.form.get("tx_sign") or ("income" if float(tx["amount"]) >= 0 else "expense")
            raw_amount = abs(_safe_float(request.form.get("amount"), abs(float(tx["amount"]))))
            frequency = _read_frequency(request.form)
            start_date_str = (request.form.get("start_date") or "").strip()
            end_date_str = (request.form.get("end_date") or "").strip() or None
            auto_create = 1 if request.form.get("auto_create") else 0
            link_source_tx = bool(request.form.get("link_source_tx"))

            if raw_amount <= 0 or not is_valid_frequency(frequency):
                flash("Veuillez renseigner un montant positif et une fréquence valide.", "danger")
                return _safe_redirect("transactions")

            tx_dt = parse_iso_date(tx["date"])
            if start_date_str:
                try:
                    next_due_dt = parse_iso_date(start_date_str)
                except ValueError:
                    flash("Date de prochaine échéance invalide.", "danger")
                    return _safe_redirect("transactions")
            else:
                next_due_dt = advance_due_date(tx_dt, frequency, anchor_day=tx_dt.day)

            if tx_sign == "transfer":
                from_account_id = _safe_int(request.form.get("from_account_id"))
                to_account_id = _safe_int(request.form.get("to_account_id"))
                peer_tx_id = _safe_int(request.form.get("peer_tx_id"))
                if not from_account_id or not to_account_id or from_account_id == to_account_id:
                    flash("Sélectionnez deux comptes distincts (compte depuis et compte vers).", "danger")
                    return _safe_redirect("transactions")
                src = conn.execute("SELECT name FROM accounts WHERE id = ?", (from_account_id,)).fetchone()
                dst = conn.execute("SELECT name FROM accounts WHERE id = ?", (to_account_id,)).fetchone()
                if not src or not dst:
                    flash("Compte source ou destination introuvable.", "danger")
                    return _safe_redirect("transactions")
                cat_row = conn.execute("SELECT id FROM categories WHERE type = 'transfer' LIMIT 1").fetchone()
                cat_id = int(cat_row["id"]) if cat_row else None

                _create_recurring_transfer_pair(
                    conn,
                    from_account_id=from_account_id,
                    to_account_id=to_account_id,
                    src_name=src["name"],
                    dst_name=dst["name"],
                    cat_id=cat_id,
                    amount=raw_amount,
                    memo=memo or (tx["payee"] if tx["source"] != "transfer" else ""),
                    frequency=frequency,
                    start_dt=next_due_dt,
                    end_date_str=end_date_str,
                    auto_create=auto_create,
                    link_source_tx=link_source_tx,
                    source_tx_id=tx_id,
                    peer_tx_id=peer_tx_id,
                )
                freq_label = format_frequency_label(frequency).lower()
                flash(
                    f"Virement régulier de {raw_amount:.2f} € programmé ({src['name']} → {dst['name']}, {freq_label}, prochaine échéance le {next_due_dt.strftime('%d/%m/%Y')}).",
                    "success",
                )
                return _safe_redirect("transactions")

            account_id = _safe_int(request.form.get("account_id")) or int(tx["account_id"])
            category_id = _safe_int(request.form.get("category_id"))
            if "category_id" not in request.form:
                category_id = tx["category_id"]
            payee = (request.form.get("payee") or tx["payee"] or "").strip()
            if not payee:
                flash("Veuillez renseigner un libellé.", "danger")
                return _safe_redirect("transactions")

            signed_amount = raw_amount if tx_sign == "income" else -raw_amount
            next_due_iso = next_due_dt.isoformat()
            day_of_month = next_due_dt.day
            last_gen = tx["date"] if link_source_tx else None

            pm_val = normalize_payment_method(request.form.get("payment_method")) or normalize_payment_method(tx["payment_method"]) or infer_payment_method(payee, memo)
            cursor = conn.execute(
                """
                INSERT INTO recurring_transactions (
                    account_id, category_id, payee, memo, payment_method, amount, frequency,
                    day_of_month, start_date, end_date, next_due_date, last_generated_date, auto_create, is_active
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
                """,
                (
                    account_id,
                    category_id,
                    payee,
                    memo,
                    pm_val,
                    signed_amount,
                    frequency,
                    day_of_month,
                    next_due_iso,
                    end_date_str,
                    next_due_iso,
                    last_gen,
                    auto_create,
                ),
            )
            new_rec_id = int(cursor.lastrowid)

            if link_source_tx and not tx["recurring_id"]:
                conflict = conn.execute(
                    "SELECT id FROM transactions WHERE recurring_id = ? AND date = ?",
                    (new_rec_id, tx["date"]),
                ).fetchone()
                if not conflict:
                    conn.execute(
                        "UPDATE transactions SET recurring_id = ? WHERE id = ?",
                        (new_rec_id, tx_id),
                    )

            if auto_create and next_due_dt <= date.today():
                process_due_recurring(conn, as_of=date.today(), only_auto=True, recurring_id=new_rec_id)

        flash(
            f"Mensualité « {payee} » créée (prochaine échéance le {next_due_dt.strftime('%d/%m/%Y')}).",
            "success",
        )
        return _safe_redirect("transactions")

    @app.route("/transactions/<int:tx_id>/update", methods=["POST"])
    def update_transaction(tx_id: int):
        account_id = _safe_int(request.form.get("account_id"))
        category_id = _safe_int(request.form.get("category_id"))
        tx_date = (request.form.get("date") or "").strip()
        payee = (request.form.get("payee") or "").strip()
        memo = (request.form.get("memo") or "").strip()
        tx_sign = request.form.get("tx_sign") or "expense"
        raw_amount = abs(_safe_float(request.form.get("amount"), 0.0))
        is_reconciled = 1 if request.form.get("is_reconciled") else 0

        if not account_id or not tx_date or not payee or raw_amount <= 0:
            flash("Champs invalides lors de la modification de l'opération.", "danger")
            return _safe_redirect("transactions")

        signed_amount = raw_amount if tx_sign == "income" else -raw_amount

        with db_session(app.config["DATABASE"]) as conn:
            existing_tx = conn.execute("SELECT source FROM transactions WHERE id = ?", (tx_id,)).fetchone()
            is_src_transfer = bool(existing_tx and existing_tx["source"] == "transfer")
            tx_is_transfer = 1 if (
                is_src_transfer
                or is_transfer_category(conn, category_id, payee=payee, memo=memo)
                or is_internal_transfer_label(payee, memo)
            ) else 0
            pm_val = normalize_payment_method(request.form.get("payment_method"))
            conn.execute(
                """
                UPDATE transactions
                SET account_id = ?, category_id = ?, date = ?, payee = ?, memo = ?, payment_method = ?, amount = ?, is_reconciled = ?, is_transfer = ?
                WHERE id = ?
                """,
                (account_id, category_id, tx_date, payee, memo, pm_val, signed_amount, is_reconciled, tx_is_transfer, tx_id),
            )
            if not tx_is_transfer and category_id:
                learn_category_from_transaction(
                    conn, payee=payee, memo=memo, amount=signed_amount, category_id=category_id
                )
            detect_cross_account_transfers(conn)
        flash("Opération mise à jour.", "success")
        return _safe_redirect("transactions")

    @app.route("/transactions/<int:tx_id>/toggle-reconcile", methods=["POST"])
    def toggle_reconcile(tx_id: int):
        with db_session(app.config["DATABASE"]) as conn:
            row = conn.execute("SELECT is_reconciled FROM transactions WHERE id = ?", (tx_id,)).fetchone()
            if not row:
                if request.is_json:
                    return jsonify({"error": "Not found"}), 404
                return _safe_redirect("transactions")
            new_val = 0 if row["is_reconciled"] else 1
            conn.execute("UPDATE transactions SET is_reconciled = ? WHERE id = ?", (new_val, tx_id))

        if request.is_json or request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return jsonify({"id": tx_id, "is_reconciled": bool(new_val)})
        return _safe_redirect("transactions")

    def _score_recurring_match(tx: sqlite3.Row, rule: sqlite3.Row) -> float:
        """Compute relevance score [0..3+] between a transaction and an active recurring rule."""
        tx_amt = float(tx["amount"])
        rule_amt = float(rule["amount"])
        if (tx_amt >= 0) != (rule_amt >= 0):
            return -1.0

        tx_payee = str(tx["payee"] or "").strip().lower()
        rule_payee = str(rule["payee"] or "").strip().lower()
        sim = difflib.SequenceMatcher(None, tx_payee, rule_payee).ratio() if (tx_payee and rule_payee) else 0.0
        if tx_payee and rule_payee and (rule_payee in tx_payee or tx_payee in rule_payee):
            sim = max(sim, 0.85)

        abs_tx = abs(tx_amt)
        abs_rule = abs(rule_amt)
        amt_diff = abs(abs_tx - abs_rule)
        if amt_diff < 0.01:
            amt_score = 1.0
        elif max(abs_tx, abs_rule) > 0:
            rel_diff = amt_diff / max(abs_tx, abs_rule)
            amt_score = max(0.0, 1.0 - rel_diff * 2.0)
        else:
            amt_score = 0.0

        acc_bonus = 0.35 if int(tx["account_id"]) == int(rule["account_id"]) else 0.0
        return round(sim * 1.4 + amt_score * 1.2 + acc_bonus, 4)

    @app.route("/api/transactions/<int:tx_id>/reconcile-options", methods=["GET"])
    def api_transaction_reconcile_options(tx_id: int):
        """Return transaction details, ranked active recurring rules, and new schedule defaults."""
        with db_session(app.config["DATABASE"]) as conn:
            tx = conn.execute(
                """
                SELECT
                    t.*,
                    a.name AS account_name,
                    COALESCE(c.name, 'Non catégorisé') AS category_name
                FROM transactions t
                JOIN accounts a ON a.id = t.account_id
                LEFT JOIN categories c ON c.id = t.category_id
                WHERE t.id = ?
                """,
                (tx_id,),
            ).fetchone()
            if not tx:
                return jsonify({"error": "Opération introuvable"}), 404

            rules = conn.execute(
                """
                SELECT
                    r.*,
                    a.name AS account_name,
                    COALESCE(c.name, 'Non catégorisé') AS category_name
                FROM recurring_transactions r
                JOIN accounts a ON a.id = r.account_id
                LEFT JOIN categories c ON c.id = r.category_id
                WHERE r.is_active = 1 AND a.is_archived = 0
                ORDER BY r.next_due_date ASC, r.id ASC
                """
            ).fetchall()

            pct_thresh, abs_thresh = get_recurring_deviation_thresholds(conn)

        scored: list[tuple[float, dict[str, Any]]] = []
        tx_amt = float(tx["amount"])
        for rule in rules:
            score = _score_recurring_match(tx, rule)
            rule_amt = float(rule["amount"])
            dev = evaluate_recurring_amount_deviation(tx_amt, rule_amt, pct_thresh, abs_thresh)
            scored.append(
                (
                    score,
                    {
                        "id": int(rule["id"]),
                        "account_id": int(rule["account_id"]),
                        "account_name": rule["account_name"],
                        "category_id": rule["category_id"],
                        "category_name": rule["category_name"],
                        "payee": rule["payee"],
                        "amount": round(rule_amt, 2),
                        "frequency": rule["frequency"],
                        "frequency_label": format_frequency_label(rule["frequency"]),
                        "next_due_date": rule["next_due_date"],
                        "next_due_date_fr": format_date_fr(rule["next_due_date"]),
                        "score": score,
                        "deviation": dev,
                    },
                )
            )
        scored.sort(key=lambda item: (-item[0], item[1]["next_due_date"]))
        options = [item[1] for item in scored]
        pending_rec_id = int(tx["pending_recurring_id"]) if tx["pending_recurring_id"] is not None else None
        recommended_id = pending_rec_id if (pending_rec_id and any(o["id"] == pending_rec_id for o in options)) else (
            options[0]["id"] if (options and options[0]["score"] >= 1.0) else None
        )

        tx_dt = parse_iso_date(tx["date"])
        default_next = advance_due_date(tx_dt, "monthly", anchor_day=tx_dt.day).isoformat()
        is_pending_or_upcoming = (
            (not tx["is_reconciled"])
            or (str(tx["date"])[:10] > date.today().isoformat())
            or str(tx["fitid"] or "").startswith("pending_")
        )

        return jsonify(
            {
                "transaction": {
                    "id": int(tx["id"]),
                    "account_id": int(tx["account_id"]),
                    "account_name": tx["account_name"],
                    "category_id": tx["category_id"],
                    "category_name": tx["category_name"],
                    "date": tx["date"],
                    "date_fr": format_date_fr(tx["date"]),
                    "payee": tx["payee"],
                    "memo": tx["memo"] or "",
                    "amount": round(tx_amt, 2),
                    "is_reconciled": bool(tx["is_reconciled"]),
                    "recurring_id": int(tx["recurring_id"]) if tx["recurring_id"] is not None else None,
                    "pending_recurring_id": pending_rec_id,
                    "is_pending_or_upcoming": is_pending_or_upcoming,
                },
                "recurring_options": options,
                "recommended_id": recommended_id,
                "thresholds": {"pct": pct_thresh, "abs": abs_thresh},
                "new_schedule": {
                    "account_id": int(tx["account_id"]),
                    "payee": tx["payee"],
                    "amount": round(abs(tx_amt), 2),
                    "tx_sign": "income" if tx_amt >= 0 else "expense",
                    "category_id": tx["category_id"],
                    "memo": tx["memo"] or "",
                    "frequency": "monthly",
                    "next_date": default_next,
                },
            }
        )

    @app.route("/transactions/<int:tx_id>/prelink", methods=["POST"])
    def prelink_transaction_recurring(tx_id: int):
        """Pre-link or unlink a pending/upcoming transaction to a recurring rule without advancing it."""
        payload = request.get_json(silent=True) if request.is_json else request.form
        if payload is None:
            payload = {}
        is_ajax = request.is_json or request.headers.get("X-Requested-With") == "XMLHttpRequest"
        raw_rec_id = payload.get("recurring_id")
        rec_id = _safe_int(raw_rec_id)

        with db_session(app.config["DATABASE"]) as conn:
            tx = conn.execute("SELECT * FROM transactions WHERE id = ?", (tx_id,)).fetchone()
            if not tx:
                if is_ajax:
                    return jsonify({"ok": False, "error": "Opération introuvable"}), 404
                flash("Opération introuvable.", "danger")
                return _safe_redirect("transactions")

            if rec_id is None:
                conn.execute("UPDATE transactions SET pending_recurring_id = NULL WHERE id = ?", (tx_id,))
                msg = "Pré-liaison retirée."
                if is_ajax:
                    return jsonify(
                        {
                            "ok": True,
                            "id": tx_id,
                            "pending_recurring_id": None,
                            "pending_recurring_payee": None,
                            "pending_recurring_amount": None,
                            "deviation": None,
                            "message": msg,
                        }
                    )
                flash(msg, "info")
                return _safe_redirect("transactions")

            rule = conn.execute("SELECT * FROM recurring_transactions WHERE id = ?", (rec_id,)).fetchone()
            if not rule:
                if is_ajax:
                    return jsonify({"ok": False, "error": "Mensualité sélectionnée introuvable."}), 400
                flash("Mensualité sélectionnée introuvable.", "danger")
                return _safe_redirect("transactions")

            conn.execute("UPDATE transactions SET pending_recurring_id = ? WHERE id = ?", (rec_id, tx_id))
            pct_thresh, abs_thresh = get_recurring_deviation_thresholds(conn)
            dev = evaluate_recurring_amount_deviation(
                float(tx["amount"]), float(rule["amount"]), pct_thresh, abs_thresh
            )
            msg = f"Opération pré-liée à la mensualité « {rule['payee']} » (sans avancer l'échéance)."
            if dev["has_deviation"]:
                msg += f" Attention : écart de {format_eur(dev['abs_diff'])} ({dev['pct_diff']} %)."

        if is_ajax:
            return jsonify(
                {
                    "ok": True,
                    "id": tx_id,
                    "pending_recurring_id": rec_id,
                    "pending_recurring_payee": rule["payee"],
                    "pending_recurring_amount": round(float(rule["amount"]), 2),
                    "deviation": dev,
                    "message": msg,
                }
            )
        flash(msg, "warning" if dev["has_deviation"] else "success")
        return _safe_redirect("transactions")

    @app.route("/transactions/<int:tx_id>/reconcile", methods=["POST"])
    def reconcile_transaction(tx_id: int):
        """Reconcile a transaction (R) via existing recurring rule, new rule, or simple mark."""
        payload = request.get_json(silent=True) if request.is_json else request.form
        if payload is None:
            payload = {}
        mode = str(payload.get("mode") or "simple").strip().lower()
        if mode not in ("existing", "new", "simple"):
            mode = "simple"
        is_ajax = request.is_json or request.headers.get("X-Requested-With") == "XMLHttpRequest"

        with db_session(app.config["DATABASE"]) as conn:
            tx = conn.execute("SELECT * FROM transactions WHERE id = ?", (tx_id,)).fetchone()
            if not tx:
                if is_ajax:
                    return jsonify({"ok": False, "error": "Opération introuvable"}), 404
                flash("Opération introuvable.", "danger")
                return _safe_redirect("transactions")

            linked_rec_id = tx["recurring_id"]
            if mode == "existing":
                rec_id = _safe_int(payload.get("recurring_id"))
                rule = (
                    conn.execute("SELECT * FROM recurring_transactions WHERE id = ?", (rec_id,)).fetchone()
                    if rec_id
                    else None
                )
                if not rule:
                    if is_ajax:
                        return jsonify({"ok": False, "error": "Mensualité sélectionnée introuvable."}), 400
                    flash("Mensualité sélectionnée introuvable.", "danger")
                    return _safe_redirect("transactions")

                pct_thresh, abs_thresh = get_recurring_deviation_thresholds(conn)
                dev = evaluate_recurring_amount_deviation(
                    float(tx["amount"]), float(rule["amount"]), pct_thresh, abs_thresh
                )
                raw_confirm = payload.get("confirm_deviation")
                confirm_dev = str(raw_confirm).strip().lower() in ("1", "true", "on", "yes") if raw_confirm is not None else False
                if dev["has_deviation"] and not confirm_dev:
                    err_msg = (
                        f"Écart important détecté ({format_eur(float(tx['amount']))} vs "
                        f"{format_eur(float(rule['amount']))} pour « {rule['payee']} », "
                        f"soit {dev['pct_diff']} %). Confirmez l'écart ou utilisez la pré-liaison."
                    )
                    if is_ajax:
                        return (
                            jsonify(
                                {
                                    "ok": False,
                                    "requires_confirmation": True,
                                    "deviation": dev,
                                    "error": err_msg,
                                }
                            ),
                            409,
                        )
                    flash(err_msg, "warning")
                    return _safe_redirect("transactions")

                new_cat_id = tx["category_id"] if tx["category_id"] is not None else rule["category_id"]
                set_rec_id = tx["recurring_id"]
                if not set_rec_id:
                    conflict = conn.execute(
                        "SELECT id FROM transactions WHERE recurring_id = ? AND date = ? AND id != ?",
                        (rec_id, tx["date"], tx_id),
                    ).fetchone()
                    if not conflict:
                        set_rec_id = rec_id

                conn.execute(
                    """
                    UPDATE transactions
                    SET is_reconciled = 1, category_id = ?, recurring_id = ?, pending_recurring_id = NULL
                    WHERE id = ?
                    """,
                    (new_cat_id, set_rec_id, tx_id),
                )
                linked_rec_id = set_rec_id

                anchor = rule["day_of_month"] or parse_iso_date(rule["start_date"]).day
                next_dt = advance_due_date(parse_iso_date(rule["next_due_date"]), rule["frequency"], anchor_day=anchor)
                last_gen = rule["last_generated_date"]
                if not last_gen or str(tx["date"]) > str(last_gen):
                    last_gen = tx["date"]
                conn.execute(
                    "UPDATE recurring_transactions SET next_due_date = ?, last_generated_date = ? WHERE id = ?",
                    (next_dt.isoformat(), last_gen, rec_id),
                )
                if new_cat_id and not tx["is_transfer"]:
                    learn_category_from_transaction(
                        conn,
                        payee=tx["payee"],
                        memo=tx["memo"] or "",
                        amount=float(tx["amount"]),
                        category_id=int(new_cat_id),
                    )
                flash_msg = f"Opération rapprochée (R) avec la mensualité « {rule['payee']} »."

            elif mode == "new":
                acc_id = _safe_int(payload.get("account_id")) or int(tx["account_id"])
                cat_id = _safe_int(payload.get("category_id"))
                if "category_id" not in payload:
                    cat_id = tx["category_id"]
                payee = str(payload.get("payee") or tx["payee"] or "").strip()
                memo = str(payload.get("memo") if "memo" in payload else (tx["memo"] or "")).strip()
                tx_sign = str(payload.get("tx_sign") or ("income" if float(tx["amount"]) >= 0 else "expense"))
                raw_amount = abs(_safe_float(payload.get("amount"), abs(float(tx["amount"]))))
                frequency = str(payload.get("frequency") or "monthly").strip()
                next_date_str = str(payload.get("next_date") or "").strip()

                if not payee or raw_amount <= 0 or not is_valid_frequency(frequency):
                    err = "Veuillez renseigner un tiers, un montant positif et une fréquence valide."
                    if is_ajax:
                        return jsonify({"ok": False, "error": err}), 400
                    flash(err, "danger")
                    return _safe_redirect("transactions")

                tx_dt = parse_iso_date(tx["date"])
                if next_date_str:
                    try:
                        next_dt = parse_iso_date(next_date_str)
                    except ValueError:
                        err = "Date de prochaine échéance invalide."
                        if is_ajax:
                            return jsonify({"ok": False, "error": err}), 400
                        flash(err, "danger")
                        return _safe_redirect("transactions")
                else:
                    next_dt = advance_due_date(tx_dt, frequency, anchor_day=tx_dt.day)

                signed_amt = raw_amount if tx_sign == "income" else -raw_amount
                next_iso = next_dt.isoformat()
                pm_val = normalize_payment_method(tx["payment_method"]) or infer_payment_method(payee, memo)
                cur = conn.execute(
                    """
                    INSERT INTO recurring_transactions (
                        account_id, category_id, payee, memo, payment_method, amount, frequency,
                        day_of_month, start_date, next_due_date, last_generated_date, auto_create, is_active
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 1)
                    """,
                    (
                        acc_id,
                        cat_id,
                        payee,
                        memo,
                        pm_val,
                        signed_amt,
                        frequency,
                        next_dt.day,
                        next_iso,
                        next_iso,
                        tx["date"],
                    ),
                )
                new_rec_id = int(cur.lastrowid)
                new_cat_id = tx["category_id"] if tx["category_id"] is not None else cat_id
                conn.execute(
                    """
                    UPDATE transactions
                    SET is_reconciled = 1, recurring_id = ?, pending_recurring_id = NULL, category_id = ?
                    WHERE id = ?
                    """,
                    (new_rec_id, new_cat_id, tx_id),
                )
                linked_rec_id = new_rec_id
                flash_msg = f"Opération rapprochée (R) et mensualité « {payee} » créée."

            else:
                conn.execute("UPDATE transactions SET is_reconciled = 1 WHERE id = ?", (tx_id,))
                flash_msg = "Opération marquée rapprochée (R)."

            updated_row = conn.execute(
                """
                SELECT
                    t.account_id,
                    COALESCE(c.name, 'Non catégorisé') AS category_name,
                    COALESCE(c.color, '#6c757d') AS category_color,
                    COALESCE(c.icon, 'bi-tag') AS category_icon
                FROM transactions t
                LEFT JOIN categories c ON c.id = t.category_id
                WHERE t.id = ?
                """,
                (tx_id,),
            ).fetchone()
            accs = {int(a["id"]): a for a in get_accounts_with_balances(conn, include_archived=False)}
            acc_info = accs.get(int(updated_row["account_id"])) if updated_row else None

        if is_ajax:
            return jsonify(
                {
                    "ok": True,
                    "id": tx_id,
                    "is_reconciled": True,
                    "mode": mode,
                    "recurring_id": linked_rec_id,
                    "category_name": updated_row["category_name"] if updated_row else "Non catégorisé",
                    "category_color": updated_row["category_color"] if updated_row else "#6c757d",
                    "category_icon": updated_row["category_icon"] if updated_row else "bi-tag",
                    "account_reconciled_balance": acc_info["reconciled_balance"] if acc_info else None,
                    "account_current_balance": acc_info["current_balance"] if acc_info else None,
                    "message": flash_msg,
                }
            )
        flash(flash_msg, "success")
        return _safe_redirect("transactions")

    @app.route("/transactions/<int:tx_id>/unreconcile", methods=["POST"])
    def unreconcile_transaction(tx_id: int):
        """Clear reconciled flag (is_reconciled = 0) on a transaction."""
        is_ajax = request.is_json or request.headers.get("X-Requested-With") == "XMLHttpRequest"
        with db_session(app.config["DATABASE"]) as conn:
            row = conn.execute("SELECT account_id FROM transactions WHERE id = ?", (tx_id,)).fetchone()
            if not row:
                if is_ajax:
                    return jsonify({"ok": False, "error": "Opération introuvable"}), 404
                flash("Opération introuvable.", "danger")
                return _safe_redirect("transactions")
            conn.execute("UPDATE transactions SET is_reconciled = 0 WHERE id = ?", (tx_id,))
            accs = {int(a["id"]): a for a in get_accounts_with_balances(conn, include_archived=False)}
            acc_info = accs.get(int(row["account_id"]))

        if is_ajax:
            return jsonify(
                {
                    "ok": True,
                    "id": tx_id,
                    "is_reconciled": False,
                    "account_reconciled_balance": acc_info["reconciled_balance"] if acc_info else None,
                    "account_current_balance": acc_info["current_balance"] if acc_info else None,
                }
            )
        flash("Rapprochement (R) annulé.", "info")
        return _safe_redirect("transactions")

    @app.route("/transactions/merge", methods=["POST"])
    def merge_transactions_route():
        id_1 = _safe_int(request.form.get("id_1"))
        id_2 = _safe_int(request.form.get("id_2"))
        if not id_1 or not id_2:
            flash("Veuillez sélectionner exactement 2 opérations valides à fusionner.", "danger")
            return _safe_redirect("transactions")

        try:
            with db_session(app.config["DATABASE"]) as conn:
                merged = merge_transactions_pair(conn, id_1, id_2)
        except ValueError as exc:
            flash(str(exc), "danger")
            return _safe_redirect("transactions")

        acc_label = f" sur « {merged['account_name']} »" if merged.get("account_name") else ""
        flash(
            f"Opérations fusionnées avec succès : « {merged['payee']} » ({format_eur(merged['amount'])}). "
            f"Solde actuel recalculé{acc_label} : {format_eur(merged['current_balance'])}.",
            "success",
        )
        return _safe_redirect("transactions")

    @app.route("/transactions/<int:tx_id>/delete", methods=["POST"])
    def delete_transaction(tx_id: int):
        with db_session(app.config["DATABASE"]) as conn:
            row = conn.execute(
                "SELECT payee, transfer_group_id FROM transactions WHERE id = ?",
                (tx_id,),
            ).fetchone()
            if row:
                if row["transfer_group_id"]:
                    conn.execute(
                        "DELETE FROM transactions WHERE transfer_group_id = ?",
                        (row["transfer_group_id"],),
                    )
                    flash("Virement interne (débit et crédit liés) supprimé.", "info")
                else:
                    conn.execute("DELETE FROM transactions WHERE id = ?", (tx_id,))
                    flash(f"Opération « {row['payee']} » supprimée.", "info")
        return _safe_redirect("transactions")

    @app.route("/transactions/import-ofx", methods=["POST"])
    def import_ofx_route():
        account_id = _safe_int(request.form.get("account_id"))
        uploaded = request.files.get("ofx_file")
        smart_reconcile = "smart_reconcile" in request.form

        if not account_id:
            flash("Veuillez sélectionner le compte de destination pour l'import OFX.", "danger")
            return _safe_redirect("transactions")

        if not uploaded or not uploaded.filename:
            flash("Veuillez sélectionner un fichier .ofx ou .qfx valide.", "danger")
            return _safe_redirect("transactions")

        raw_bytes = uploaded.read()
        if not raw_bytes:
            flash("Le fichier OFX envoyé est vide.", "danger")
            return _safe_redirect("transactions")

        try:
            with db_session(app.config["DATABASE"]) as conn:
                result = import_ofx_file(
                    conn=conn,
                    raw_bytes=raw_bytes,
                    account_id=account_id,
                    filename=uploaded.filename,
                    smart_reconcile=smart_reconcile,
                )
        except Exception as exc:
            flash(f"Erreur lors de l'analyse du fichier OFX : {exc}", "danger")
            return _safe_redirect("transactions")

        parts = [
            f"{result.imported_count} nouvelle(s) opération(s)",
            f"{result.skipped_count} doublon(s) ignoré(s)",
        ]
        if result.reconciled_existing_count:
            parts.append(f"{result.reconciled_existing_count} opération(s) rapprochée(s)/fusionnée(s)")
        if result.advanced_recurring_count:
            parts.append(f"{result.advanced_recurring_count} mensualité(s) avancée(s) à l'échéance suivante")
        if result.statement_balance is not None:
            parts.append(f"Solde relevé : {format_eur(result.statement_balance)}")

        flash(
            f"Import OFX terminé ({result.encoding_detected}) : " + " · ".join(parts) + ".",
            "success" if (result.imported_count > 0 or result.reconciled_existing_count > 0) else "info",
        )
        return redirect(url_for("transactions", account_id=account_id))

    @app.route("/accounts/import-qif", methods=["POST"])
    def import_qif_route():
        uploaded = request.files.get("qif_file")
        import_mode = request.form.get("import_mode") or "new"
        create_account = import_mode != "existing"
        target_account_id = _safe_int(request.form.get("account_id"))
        custom_account_name = (request.form.get("account_name") or "").strip() or None
        date_format = request.form.get("date_format") or "auto"
        create_categories = bool(request.form.get("create_categories"))

        if not create_account and not target_account_id:
            flash("Veuillez sélectionner un compte existant ou choisir de créer un nouveau compte.", "danger")
            return _safe_redirect("dashboard")

        if not uploaded or not uploaded.filename:
            flash("Veuillez sélectionner un fichier Microsoft Money (.qif).", "danger")
            return _safe_redirect("dashboard")

        raw_bytes = uploaded.read()
        if not raw_bytes:
            flash("Le fichier QIF envoyé est vide.", "danger")
            return _safe_redirect("dashboard")

        try:
            with db_session(app.config["DATABASE"]) as conn:
                result = import_qif_file(
                    conn=conn,
                    raw_bytes=raw_bytes,
                    filename=uploaded.filename,
                    create_account=create_account,
                    target_account_id=target_account_id,
                    custom_account_name=custom_account_name,
                    create_categories=create_categories,
                    date_format=date_format,
                )
        except Exception as exc:
            flash(f"Erreur lors de l'importation QIF : {exc}", "danger")
            return _safe_redirect("dashboard")

        acc_msg = (
            f"Compte(s) créé(s) : {', '.join(result.accounts_created)} · "
            if result.accounts_created
            else f"Compte(s) : {', '.join(result.accounts_used)} · "
        )
        cat_msg = (
            f" · {result.categories_created} catégorie(s) créée(s)"
            if result.categories_created > 0
            else ""
        )
        open_msg = (
            f" · Solde initial : {format_eur(result.opening_balance)}"
            if result.opening_balance is not None
            else ""
        )
        flash(
            f"Import Microsoft Money QIF terminé ({result.encoding_detected}, format {result.date_order_used.upper()}) — "
            f"{acc_msg}{result.imported_count} opération(s) importée(s), "
            f"{result.skipped_count} doublon(s) ignoré(s){open_msg}{cat_msg}.",
            "success" if (result.imported_count > 0 or result.accounts_created or result.opening_balance is not None) else "info",
        )
        if result.primary_account_id:
            return redirect(url_for("transactions", account_id=result.primary_account_id))
        return redirect(url_for("dashboard"))

    @app.route("/transactions/import-revolut", methods=["POST"])
    def import_revolut_route():
        uploaded = request.files.get("revolut_file")
        import_mode = request.form.get("import_mode") or "new"
        target_account_id = _safe_int(request.form.get("account_id"))
        custom_account_name = (request.form.get("account_name") or "").strip() or None
        target_currency = (request.form.get("currency") or "EUR").strip().upper()
        include_pending = "include_pending" in request.form
        smart_reconcile = "smart_reconcile" in request.form

        if import_mode == "existing" and not target_account_id:
            flash("Veuillez sélectionner le compte de destination ou créer un compte Revolut.", "danger")
            return _safe_redirect("transactions")

        if not uploaded or not uploaded.filename:
            flash("Veuillez sélectionner un fichier relevé Revolut (.csv).", "danger")
            return _safe_redirect("transactions")

        raw_bytes = uploaded.read()
        if not raw_bytes:
            flash("Le fichier CSV Revolut envoyé est vide.", "danger")
            return _safe_redirect("transactions")

        try:
            with db_session(app.config["DATABASE"]) as conn:
                result = import_revolut_csv_file(
                    conn=conn,
                    raw_bytes=raw_bytes,
                    filename=uploaded.filename,
                    import_mode=import_mode,
                    target_account_id=target_account_id,
                    custom_account_name=custom_account_name,
                    target_currency=target_currency,
                    include_pending=include_pending,
                    smart_reconcile=smart_reconcile,
                )
        except Exception as exc:
            flash(f"Erreur lors de l'importation du relevé Revolut CSV : {exc}", "danger")
            return _safe_redirect("transactions")

        parts = [
            f"Compte : {result.account_name}" + (" (créé)" if result.account_created else ""),
            f"{result.imported_count} nouvelle(s) opération(s)",
            f"{result.skipped_count} doublon(s) ignoré(s)",
        ]
        if result.reconciled_existing_count:
            parts.append(f"{result.reconciled_existing_count} rapprochée(s)/fusionnée(s)")
        if result.advanced_recurring_count:
            parts.append(f"{result.advanced_recurring_count} mensualité(s) avancée(s)")
        if result.ignored_state_count:
            parts.append(f"{result.ignored_state_count} annulée(s)/refusée(s) écartée(s)")
        if result.ignored_currency_count:
            parts.append(f"{result.ignored_currency_count} autre(s) devise(s) ignorée(s)")
        if result.opening_balance is not None:
            parts.append(f"Solde initial : {format_eur(result.opening_balance)}")
        if result.statement_balance is not None:
            parts.append(f"Solde relevé : {format_eur(result.statement_balance)}")

        flash(
            f"Import Revolut CSV terminé ({result.encoding_detected}) — " + " · ".join(parts) + ".",
            "success" if (result.imported_count > 0 or result.reconciled_existing_count > 0 or result.account_created) else "info",
        )
        return redirect(url_for("transactions", account_id=result.account_id))

    # ------------------------------------------------------------------
    # Woob Banking Synchronization & DSP2 Renewal ("Renew Account")
    # ------------------------------------------------------------------
    @app.route("/bank-connect")
    def bank_connect():
        configured_backends = woob_sync.list_configured_backends()
        backend_status = woob_sync.get_backend_config_status()
        discovered = woob_sync.load_discovered_accounts()
        renewal_state = woob_sync.renewal_manager.get_status()
        if renewal_state.get("accounts_found"):
            renewed_b = {a.get("backend_name") for a in renewal_state["accounts_found"]}
            discovered = [a for a in discovered if a.get("backend_name") not in renewed_b] + renewal_state["accounts_found"]
        eb_status = enablebanking_sync.get_status()
        if eb_status.get("discovered_accounts"):
            discovered = [a for a in discovered if a.get("backend_name") != "enablebanking"] + eb_status["discovered_accounts"]

        with db_session(app.config["DATABASE"]) as conn:
            accounts = get_accounts_with_balances(conn, include_archived=False)
            telegram_settings = get_telegram_settings(conn)

        linked_by_woob = {
            a["woob_account_id"]: a
            for a in accounts
            if a.get("woob_account_id")
        }

        for binfo in configured_backends:
            bname = binfo["backend_name"]
            b_linked = [
                a for a in accounts
                if a.get("woob_backend_name") == bname
                or (not a.get("woob_backend_name") and a.get("woob_account_id") and len(configured_backends) == 1)
            ]
            binfo["linked_count"] = len(b_linked)
            binfo["needs_renewal"] = any(
                a.get("sync_status") in ("expired", "error")
                or (a.get("consent_days_left") is not None and a["consent_days_left"] < 10)
                for a in b_linked
            )
            days_vals = [a["consent_days_left"] for a in b_linked if a.get("consent_days_left") is not None]
            binfo["min_days_left"] = min(days_vals) if days_vals else None

        selected_bank = (request.args.get("bank") or "").strip()

        with db_session(app.config["DATABASE"]) as conn:
            backups = list_backups(app.config["DATABASE"])
            backup_settings = get_backup_settings(conn)

        return render_template(
            "bank_connect.html",
            backups=backups,
            backup_settings=backup_settings,
            ca_websites=woob_sync.CA_REGIONAL_WEBSITES,
            bank_catalog=woob_sync.FRENCH_BANK_CATALOG,
            configured_backends=configured_backends,
            backend_status=backend_status,
            discovered_accounts=discovered,
            accounts=accounts,
            linked_by_woob=linked_by_woob,
            renewal_state=renewal_state,
            woob_version=woob_sync.get_woob_version(),
            eb_status=eb_status,
            eb_default_redirect_url=request.url_root.rstrip("/") + url_for("bank_enablebanking_callback"),
            selected_bank=selected_bank,
            telegram_settings=telegram_settings,
        )

    @app.route("/bank/configure", methods=["POST"])
    def bank_configure():
        module_choice = (request.form.get("module_name") or "cragr").strip()
        custom_module = (request.form.get("custom_module") or "").strip()
        module_name = custom_module if module_choice == "__custom__" and custom_module else module_choice
        backend_name = (request.form.get("backend_name") or "").strip() or None
        website = (request.form.get("website") or "").strip()
        login = (request.form.get("login") or "").strip()
        password = (request.form.get("password") or "").strip()

        try:
            saved_name = woob_sync.configure_bank_backend(
                module_name=module_name,
                login=login,
                password=password,
                website=website,
                backend_name=backend_name,
            )
            label = woob_sync.BANK_LABELS.get(module_name, module_name.upper())
            flash(
                f"Connexion « {label} » ([{saved_name}]) enregistrée dans ./woob_data/backends (permissions 0600). "
                "Cliquez sur « Renew Account » pour effectuer l'appairage 2FA.",
                "success",
            )
        except Exception as exc:
            flash(f"Erreur de configuration bancaire : {exc}", "danger")
        return redirect(url_for("bank_connect"))

    @app.route("/bank/backend/<backend_name>/delete", methods=["POST"])
    def bank_delete_backend(backend_name: str):
        removed = woob_sync.remove_bank_backend(backend_name)
        with db_session(app.config["DATABASE"]) as conn:
            conn.execute(
                "UPDATE accounts SET woob_backend_name = NULL WHERE woob_backend_name = ?",
                (backend_name,),
            )
        if removed:
            flash(f"Connexion Woob [{backend_name}] supprimée (les comptes et opérations WebPyMoney sont conservés).", "info")
        else:
            flash(f"Connexion [{backend_name}] introuvable.", "warning")
        return redirect(url_for("bank_connect"))

    @app.route("/bank/link", methods=["POST"])
    def bank_link():
        woob_id = (request.form.get("woob_account_id") or "").strip()
        woob_label = (request.form.get("woob_label") or "").strip() or "Compte bancaire"
        woob_number = (request.form.get("woob_number") or "").strip()
        woob_backend_name = (request.form.get("woob_backend_name") or "").strip() or None
        target_account_id = _safe_int(request.form.get("account_id"))
        create_new = request.form.get("create_new") == "1"

        if not woob_id:
            flash("Identifiant Woob manquant.", "danger")
            return redirect(url_for("bank_connect"))

        inferred_bank_name = "Banque"
        if woob_backend_name == "enablebanking":
            inferred_bank_name = "Revolut"
        elif woob_backend_name:
            mod_prefix = woob_backend_name.split("_", 1)[0]
            inferred_bank_name = woob_sync.BANK_LABELS.get(mod_prefix, mod_prefix.upper())

        expiry_iso = (date.today() + timedelta(days=90)).isoformat()
        try:
            with db_session(app.config["DATABASE"]) as conn:
                conn.execute(
                    "UPDATE accounts SET woob_account_id = NULL, woob_backend_name = NULL WHERE woob_account_id = ?",
                    (woob_id,),
                )
                if create_new or not target_account_id:
                    cursor = conn.execute(
                        """
                        INSERT INTO accounts (
                            name, bank_name, account_number, account_type, currency,
                            initial_balance, color, woob_account_id, woob_backend_name, consent_expires_at, sync_status
                        )
                        VALUES (?, ?, ?, 'checking', 'EUR', 0.0, '#198754', ?, ?, ?, 'ok')
                        """,
                        (woob_label, inferred_bank_name, woob_number, woob_id, woob_backend_name, expiry_iso),
                    )
                    linked_name = woob_label
                    linked_id = cursor.lastrowid
                else:
                    row = conn.execute("SELECT name FROM accounts WHERE id = ?", (target_account_id,)).fetchone()
                    if not row:
                        flash("Compte WebPyMoney introuvable.", "danger")
                        return redirect(url_for("bank_connect"))
                    conn.execute(
                        """
                        UPDATE accounts
                        SET woob_account_id = ?,
                            woob_backend_name = COALESCE(?, woob_backend_name),
                            account_number = CASE WHEN account_number = '' THEN ? ELSE account_number END,
                            consent_expires_at = COALESCE(consent_expires_at, ?),
                            sync_status = 'ok',
                            sync_error = NULL
                        WHERE id = ?
                        """,
                        (woob_id, woob_backend_name, woob_number, expiry_iso, target_account_id),
                    )
                    linked_name = row["name"]
                    linked_id = target_account_id
            flash(f"Compte Woob « {woob_label} » rattaché à « {linked_name} » (ID {linked_id}).", "success")
        except Exception as exc:
            flash(f"Erreur lors du rattachement du compte : {exc}", "danger")
        return redirect(url_for("bank_connect"))

    @app.route("/bank/unlink/<int:account_id>", methods=["POST"])
    def bank_unlink(account_id: int):
        with db_session(app.config["DATABASE"]) as conn:
            row = conn.execute("SELECT name FROM accounts WHERE id = ?", (account_id,)).fetchone()
            if row:
                conn.execute(
                    """
                    UPDATE accounts
                    SET woob_account_id = NULL, woob_backend_name = NULL, consent_expires_at = NULL,
                        last_synced_at = NULL, sync_status = 'ok', sync_error = NULL
                    WHERE id = ?
                    """,
                    (account_id,),
                )
                flash(f"Liaison Woob supprimée pour « {row['name']} ».", "info")
        return redirect(url_for("bank_connect"))

    @app.route("/bank/sync", methods=["POST"])
    def bank_sync():
        backend_name = (request.form.get("backend_name") or "").strip() or None
        if backend_name == "enablebanking":
            eb_res = enablebanking_sync.sync_enablebanking_accounts(app.config["DATABASE"])
            with db_session(app.config["DATABASE"]) as conn:
                eb_alerts = list(getattr(eb_res, "alerts", []) or [])
                if eb_res.status == "expired" and "Revolut (Enable Banking) expiré" not in eb_alerts:
                    eb_alerts.append("Revolut (Enable Banking) expiré")
                notify_sync_result(
                    conn,
                    {
                        "added_count": int(getattr(eb_res, "added_count", eb_res.imported_count) or 0),
                        "added_transactions": list(getattr(eb_res, "added_transactions", []) or []),
                        "synced_at": getattr(eb_res, "synced_at", "") or datetime.now().isoformat(timespec="seconds"),
                        "alerts": eb_alerts,
                    },
                )
            if eb_res.status == "ok":
                is_changed = eb_res.imported_count > 0 or eb_res.reconciled_count > 0
                flash(eb_res.message, "success" if is_changed else "info")
            elif eb_res.status == "expired":
                flash(
                    f"Consentement Revolut (Enable Banking) expiré : {eb_res.message}. "
                    "Rendez-vous sur Connexion bancaire pour reconnecter Revolut.",
                    "warning",
                )
            else:
                flash(f"Erreur de synchronisation Revolut (Enable Banking) : {eb_res.message}", "danger")
            return _safe_redirect("dashboard")

        result = woob_sync.sync_all_accounts(app.config["DATABASE"], backend_name=backend_name)
        eb_res = (
            enablebanking_sync.sync_enablebanking_accounts(app.config["DATABASE"])
            if backend_name is None and enablebanking_sync.get_status().get("has_session")
            else None
        )

        # Send Telegram report if enabled (errors are handled safely inside notifier)
        added_txs = list(getattr(result, "added_transactions", []) or [])
        added_count = int(getattr(result, "added_count", result.imported_count) or 0)
        alerts = list(getattr(result, "alerts", []) or [])
        synced_at = getattr(result, "synced_at", "") or datetime.now().isoformat(timespec="seconds")
        if eb_res:
            added_txs.extend(list(getattr(eb_res, "added_transactions", []) or []))
            added_count += int(getattr(eb_res, "added_count", eb_res.imported_count) or 0)
            alerts.extend(list(getattr(eb_res, "alerts", []) or []))
            if eb_res.status == "expired":
                alerts.append("Revolut (Enable Banking) expiré")
        with db_session(app.config["DATABASE"]) as conn:
            notify_sync_result(
                conn,
                {
                    "added_count": added_count,
                    "added_transactions": added_txs,
                    "synced_at": synced_at,
                    "alerts": alerts,
                },
            )

        if result.status == "ok":
            is_changed = result.imported_count > 0 or result.reconciled_count > 0
            msg = result.message
            if eb_res and eb_res.accounts_synced > 0:
                msg = f"{msg} | {eb_res.message}"
                is_changed = is_changed or eb_res.imported_count > 0 or eb_res.reconciled_count > 0
            elif eb_res and eb_res.status in ("expired", "error"):
                flash(f"Revolut (Enable Banking) : {eb_res.message}", "warning")
            flash(msg, "success" if is_changed else "info")
        elif result.status == "expired":
            exp_note = f" ({', '.join(result.expired_backends)})" if result.expired_backends else ""
            flash(
                f"Authentification forte DSP2 / SécuriPass requise{exp_note} : {result.message} "
                "Cliquez sur « Renew Account » pour renouveler l'accès.",
                "warning",
            )
            if eb_res and eb_res.status == "ok" and eb_res.accounts_synced > 0:
                flash(eb_res.message, "info")
        else:
            if eb_res and eb_res.status == "ok" and eb_res.accounts_synced > 0:
                flash(eb_res.message, "success" if (eb_res.imported_count > 0 or eb_res.reconciled_count > 0) else "info")
            else:
                flash(f"Erreur de synchronisation Woob : {result.message}", "danger")
        return _safe_redirect("dashboard")

    @app.route("/bank/enablebanking/generate-key", methods=["POST"])
    def bank_enablebanking_generate_key():
        try:
            enablebanking_sync.generate_rsa_keypair()
            flash(
                "Paire de clés RSA-2048 et certificat X.509 générés dans ./woob_data/ (0600). "
                "Copiez le certificat ci-dessous dans votre espace Enable Banking.",
                "success",
            )
        except Exception as exc:
            flash(f"Erreur génération clé RSA : {exc}", "danger")
        return redirect(url_for("bank_connect", bank="revolut"))

    @app.route("/bank/enablebanking/configure", methods=["POST"])
    def bank_enablebanking_configure():
        app_id = (request.form.get("app_id") or "").strip()
        private_key_pem = (request.form.get("private_key_pem") or "").strip()
        aspsp_country = (request.form.get("aspsp_country") or "FR").strip().upper()
        redirect_url = (request.form.get("redirect_url") or "").strip()
        try:
            enablebanking_sync.save_credentials(
                app_id=app_id,
                private_key_pem=private_key_pem,
                aspsp_country=aspsp_country,
                redirect_url=redirect_url,
            )
            flash(
                "Identifiants Enable Banking enregistrés dans ./woob_data/enablebanking.json (0600). "
                "Cliquez maintenant sur « Connecter Revolut (OAuth DSP2) ».",
                "success",
            )
        except Exception as exc:
            flash(f"Erreur configuration Enable Banking : {exc}", "danger")
        return redirect(url_for("bank_connect", bank="revolut"))

    @app.route("/api/updater/check", methods=["GET"])
    def api_updater_check():
        """Return current version and cached/fresh remote update check status."""
        force = str(request.args.get("force") or "").strip().lower() in ("1", "true", "yes")
        info = check_for_updates(force=force)
        return jsonify(info)

    @app.route("/api/updater/status", methods=["GET"])
    def api_updater_status():
        """Return current host-side update execution status and log tail."""
        return jsonify(get_update_apply_status(app.config["DATABASE"]))

    @app.route("/api/updater/apply", methods=["POST"])
    def api_updater_apply():
        """Queue a host-side update request without exposing Docker socket to the container."""
        payload = request.get_json(silent=True) or {}
        force = str(payload.get("force") or "").strip().lower() in ("1", "true", "yes")
        data, code = request_update_apply(app.config["DATABASE"], force=force)
        return jsonify(data), code

    @app.route("/settings")
    def settings_page():
        with db_session(app.config["DATABASE"]) as conn:
            accounts = get_accounts_with_balances(conn, include_archived=False)
            telegram_settings = get_telegram_settings(conn)
            backups = list_backups(app.config["DATABASE"])
            backup_settings = get_backup_settings(conn)
            pct_thresh, abs_thresh = get_recurring_deviation_thresholds(conn)
        return render_template(
            "settings.html",
            accounts=accounts,
            telegram_settings=telegram_settings,
            backups=backups,
            backup_settings=backup_settings,
            reconciliation_settings={"pct": pct_thresh, "abs": abs_thresh},
            woob_version=woob_sync.get_woob_version(),
        )

    @app.route("/settings/reconciliation", methods=["POST"])
    def save_reconciliation_settings_route():
        pct_val = max(0.0, _safe_float(request.form.get("recurring_deviation_pct"), 25.0))
        abs_val = max(0.0, _safe_float(request.form.get("recurring_deviation_abs"), 20.0))
        with db_session(app.config["DATABASE"]) as conn:
            set_app_setting(conn, "recurring_deviation_pct", pct_val)
            set_app_setting(conn, "recurring_deviation_abs", abs_val)
        flash("Seuils de tolérance des mensualités enregistrés.", "success")
        return redirect(url_for("settings_page"))

    @app.route("/settings/telegram", methods=["POST"])
    def save_telegram_settings_route():
        payload = {
            "tg_enabled": "1" if request.form.get("tg_enabled") else "0",
            "tg_bot_token": request.form.get("tg_bot_token") or "",
            "tg_chat_id": request.form.get("tg_chat_id") or "",
            "tg_notify_only_if_new": "1" if request.form.get("tg_notify_only_if_new") else "0",
            "tg_show_balances": "1" if request.form.get("tg_show_balances") else "0",
            "tg_show_sync_time": "1" if request.form.get("tg_show_sync_time") else "0",
            "tg_show_added_details": "1" if request.form.get("tg_show_added_details") else "0",
            "tg_account_ids": request.form.getlist("tg_account_ids"),
        }
        with db_session(app.config["DATABASE"]) as conn:
            save_telegram_settings(conn, payload)
        flash("Paramètres de notifications Telegram enregistrés.", "success")
        return redirect(url_for("settings_page"))

    @app.route("/settings/telegram/test", methods=["POST"])
    def test_telegram_settings_route():
        with db_session(app.config["DATABASE"]) as conn:
            cfg = get_telegram_settings(conn)
            if "tg_chat_id" in request.form:
                submitted_token = (request.form.get("tg_bot_token") or "").strip()
                if submitted_token:
                    cfg["tg_bot_token"] = submitted_token
                cfg["tg_chat_id"] = (request.form.get("tg_chat_id") or "").strip()
                cfg["tg_show_balances"] = "1" if request.form.get("tg_show_balances") else "0"
                cfg["tg_show_sync_time"] = "1" if request.form.get("tg_show_sync_time") else "0"
                cfg["tg_show_added_details"] = "1" if request.form.get("tg_show_added_details") else "0"
                cfg["tg_account_ids"] = [
                    int(x) for x in request.form.getlist("tg_account_ids") if str(x).strip().isdigit()
                ]

            last_sync_row = conn.execute(
                "SELECT MAX(last_synced_at) AS ts FROM accounts WHERE is_archived = 0"
            ).fetchone()
            synced_at = (
                (last_sync_row["ts"] if last_sync_row and last_sync_row["ts"] else None)
                or datetime.now().isoformat(timespec="seconds")
            )

            recent_rows = conn.execute(
                """
                SELECT t.account_id, a.name AS account_name, t.date, t.payee, t.amount
                FROM transactions t
                JOIN accounts a ON a.id = t.account_id
                WHERE a.is_archived = 0 AND t.source IN ('woob', 'ofx', 'csv')
                ORDER BY t.date DESC, t.id DESC
                LIMIT 5
                """
            ).fetchall()
            sample_txs = [dict(r) for r in recent_rows]
            test_payload = {
                "added_count": len(sample_txs),
                "added_transactions": sample_txs,
                "synced_at": synced_at,
                "alerts": [],
            }
            text = build_sync_notification_text(conn, test_payload, settings=cfg, is_test=True)
            ok, msg = send_telegram_message(cfg["tg_bot_token"], cfg["tg_chat_id"], text)

        if ok:
            flash("Notification Telegram de test envoyée avec succès !", "success")
        else:
            flash(f"Échec de l'envoi du test Telegram : {msg}", "danger")
        return redirect(url_for("settings_page"))

    @app.route("/bank/enablebanking/auth", methods=["POST"])
    def bank_enablebanking_auth():
        redirect_url = (
            (request.form.get("redirect_url") or "").strip()
            or enablebanking_sync.get_status().get("redirect_url")
            or (request.url_root.rstrip("/") + url_for("bank_enablebanking_callback"))
        )
        try:
            auth_url = enablebanking_sync.start_revolut_auth(redirect_url=redirect_url)
            return redirect(auth_url)
        except Exception as exc:
            flash(f"Impossible d'initier la connexion Revolut Enable Banking : {exc}", "danger")
            return redirect(url_for("bank_connect", bank="revolut"))

    @app.route("/bank/enablebanking/callback")
    def bank_enablebanking_callback():
        err = (request.args.get("error_description") or request.args.get("error") or "").strip()
        if err:
            flash(f"Autorisation Revolut annulée ou refusée : {err}", "warning")
            return redirect(url_for("bank_connect"))
        code = (request.args.get("code") or "").strip()
        state = (request.args.get("state") or "").strip() or None
        if not code:
            flash("Code d'autorisation Enable Banking absent.", "danger")
            return redirect(url_for("bank_connect"))
        try:
            res = enablebanking_sync.complete_revolut_auth(code, state=state, db_path=app.config["DATABASE"])
            sync_res = enablebanking_sync.sync_enablebanking_accounts(app.config["DATABASE"])
            acc_cnt = len(res.get("accounts") or [])
            flash(
                f"Revolut connecté via Enable Banking ({acc_cnt} compte(s) détecté(s), consentement jusqu'au {res['consent_expires_at']}). "
                f"{sync_res.message}",
                "success",
            )
        except Exception as exc:
            flash(f"Erreur lors du retour OAuth Enable Banking : {exc}", "danger")
        return redirect(url_for("bank_connect", bank="revolut"))

    @app.route("/bank/enablebanking/complete-manual", methods=["POST"])
    def bank_enablebanking_complete_manual():
        code_or_url = (request.form.get("code_or_url") or "").strip()
        if not code_or_url:
            flash("Collez l'URL de redirection complète ou le paramètre code.", "danger")
            return redirect(url_for("bank_connect"))
        try:
            res = enablebanking_sync.complete_revolut_auth(code_or_url, db_path=app.config["DATABASE"])
            sync_res = enablebanking_sync.sync_enablebanking_accounts(app.config["DATABASE"])
            acc_cnt = len(res.get("accounts") or [])
            flash(
                f"Revolut connecté via Enable Banking ({acc_cnt} compte(s) détecté(s), consentement jusqu'au {res['consent_expires_at']}). "
                f"{sync_res.message}",
                "success",
            )
        except Exception as exc:
            flash(f"Erreur finalisation manuelle Enable Banking : {exc}", "danger")
        return redirect(url_for("bank_connect", bank="revolut"))

    @app.route("/bank/enablebanking/delete", methods=["POST"])
    def bank_enablebanking_delete():
        enablebanking_sync.clear_session_and_config()
        with db_session(app.config["DATABASE"]) as conn:
            conn.execute(
                "UPDATE accounts SET woob_backend_name = NULL, woob_account_id = NULL WHERE woob_backend_name = 'enablebanking'"
            )
        flash("Configuration Enable Banking (Revolut) supprimée (vos comptes et opérations sont conservés).", "info")
        return redirect(url_for("bank_connect"))

    @app.route("/bank/renew", methods=["POST"])
    def bank_renew():
        run_update = True
        backend_name: str | None = None
        if request.is_json and request.json is not None:
            run_update = bool(request.json.get("run_update", True))
            backend_name = (request.json.get("backend_name") or "").strip() or None
        else:
            if "run_update" in request.form:
                run_update = request.form.get("run_update") not in ("0", "false", "False")
            backend_name = (request.form.get("backend_name") or "").strip() or None

        status = woob_sync.renewal_manager.start_renewal(
            db_path=app.config["DATABASE"],
            run_update=run_update,
            backend_name=backend_name,
        )
        return jsonify(status), 202

    @app.route("/bank/woob-update", methods=["POST"])
    def bank_woob_update():
        result = woob_sync.run_woob_maintenance_update(run_pip_upgrade=True)
        http_code = 409 if result.get("status") == "busy" else 200
        return jsonify(result), http_code

    @app.route("/bank/renew/status")
    def bank_renew_status():
        return jsonify(woob_sync.renewal_manager.get_status())

    @app.route("/bank/renew/otp", methods=["POST"])
    def bank_renew_otp():
        if request.is_json and request.json is not None:
            code = str(request.json.get("code") or "")
        else:
            code = str(request.form.get("code") or "")
        accepted = woob_sync.renewal_manager.submit_otp(code)
        if not accepted:
            return jsonify({"ok": False, "error": "Aucun code OTP attendu actuellement."}), 400
        return jsonify({"ok": True})

    # ------------------------------------------------------------------
    # Recurring Schedules (Mensualités)
    # ------------------------------------------------------------------
    @app.route("/recurring")
    def recurring():
        today = date.today()
        with db_session(app.config["DATABASE"]) as conn:
            rows = conn.execute(
                """
                SELECT
                    r.*,
                    a.name AS account_name,
                    a.currency AS account_currency,
                    COALESCE(c.name, 'Non catégorisé') AS category_name,
                    COALESCE(c.color, '#6c757d') AS category_color,
                    COALESCE(c.icon, 'bi-tag') AS category_icon
                FROM recurring_transactions r
                JOIN accounts a ON a.id = r.account_id
                LEFT JOIN categories c ON c.id = r.category_id
                WHERE a.is_archived = 0
                ORDER BY r.is_active DESC, r.next_due_date ASC, r.id ASC
                """
            ).fetchall()
            rules = [dict(r) for r in rows]

            accounts = get_accounts_with_balances(conn, include_archived=False)
            categories = get_categories(conn)
            pct_thresh, abs_thresh = get_recurring_deviation_thresholds(conn)

            rule_amt_map = {int(r["id"]): float(r["amount"]) for r in rules}
            pre_rows = conn.execute(
                """
                SELECT
                    t.id,
                    t.account_id,
                    t.pending_recurring_id,
                    t.date,
                    t.payee,
                    t.amount,
                    a.name AS account_name
                FROM transactions t
                JOIN accounts a ON a.id = t.account_id
                WHERE t.pending_recurring_id IS NOT NULL AND a.is_archived = 0
                ORDER BY t.date ASC, t.id ASC
                """
            ).fetchall()
            prelinked_by_rule: dict[int, list[dict[str, Any]]] = {}
            prelinked_dates_by_rule: dict[int, list[date]] = {}
            for pr in pre_rows:
                rid = int(pr["pending_recurring_id"])
                amt_val = float(pr["amount"])
                dev = (
                    evaluate_recurring_amount_deviation(amt_val, rule_amt_map[rid], pct_thresh, abs_thresh)
                    if rid in rule_amt_map
                    else None
                )
                prelinked_by_rule.setdefault(rid, []).append(
                    {
                        "id": int(pr["id"]),
                        "account_id": int(pr["account_id"]),
                        "account_name": pr["account_name"],
                        "date": str(pr["date"])[:10],
                        "payee": pr["payee"],
                        "amount": round(amt_val, 2),
                        "deviation": dev,
                    }
                )
                prelinked_dates_by_rule.setdefault(rid, []).append(parse_iso_date(str(pr["date"])[:10]))

            for rule in rules:
                plist = prelinked_by_rule.get(int(rule["id"]), [])
                rule["prelinked_txs"] = plist
                rule["prelinked_count"] = len(plist)
                rule["prelinked_has_deviation"] = any(
                    bool(p.get("deviation") and p["deviation"].get("has_deviation")) for p in plist
                )

            # 6-month upcoming projection (skip occurrences already covered by a pre-linked operation)
            horizon_end = today + timedelta(days=183)
            raw_upcoming = get_upcoming_occurrences(conn, start_date=today, end_date=horizon_end)
            upcoming = [
                occ
                for occ in raw_upcoming
                if not any(
                    abs((parse_iso_date(occ["date"]) - d).days) <= 15
                    for d in prelinked_dates_by_rule.get(int(occ["recurring_id"]), [])
                )
            ]

        monthly_income_est = 0.0
        monthly_expense_est = 0.0
        for rule in rules:
            if not rule["is_active"] or rule.get("transfer_group_id"):
                continue
            factor = monthly_equivalent_factor(rule["frequency"])
            monthly_val = float(rule["amount"]) * factor
            if monthly_val >= 0:
                monthly_income_est += monthly_val
            else:
                monthly_expense_est += abs(monthly_val)

        monthly_income_est = round(monthly_income_est, 2)
        monthly_expense_est = round(monthly_expense_est, 2)
        monthly_net_est = round(monthly_income_est - monthly_expense_est, 2)
        recurring_chart_json = _build_recurring_projection_chart(upcoming)

        return render_template(
            "recurring.html",
            rules=rules,
            upcoming=upcoming[:40],
            accounts=accounts,
            categories=categories,
            monthly_income_est=monthly_income_est,
            monthly_expense_est=monthly_expense_est,
            monthly_net_est=monthly_net_est,
            recurring_chart_json=recurring_chart_json,
        )

    @app.route("/recurring/create", methods=["POST"])
    def create_recurring():
        account_id = _safe_int(request.form.get("account_id"))
        category_id = _safe_int(request.form.get("category_id"))
        payee = (request.form.get("payee") or "").strip()
        memo = (request.form.get("memo") or "").strip()
        tx_sign = request.form.get("tx_sign") or "expense"
        raw_amount = abs(_safe_float(request.form.get("amount"), 0.0))
        frequency = _read_frequency(request.form)
        start_date_str = (request.form.get("start_date") or date.today().isoformat()).strip()
        end_date_str = (request.form.get("end_date") or "").strip() or None
        auto_create = 1 if request.form.get("auto_create") else 0

        if not account_id or not payee or raw_amount <= 0 or not is_valid_frequency(frequency):
            flash("Veuillez remplir correctement tous les champs de la mensualité.", "danger")
            return _safe_redirect("recurring")

        signed_amount = raw_amount if tx_sign == "income" else -raw_amount
        start_dt = parse_iso_date(start_date_str)
        day_of_month = start_dt.day

        with db_session(app.config["DATABASE"]) as conn:
            pm_val = normalize_payment_method(request.form.get("payment_method")) or infer_payment_method(payee, memo)
            cursor = conn.execute(
                """
                INSERT INTO recurring_transactions (
                    account_id, category_id, payee, memo, payment_method, amount, frequency,
                    day_of_month, start_date, end_date, next_due_date, auto_create, is_active
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
                """,
                (
                    account_id,
                    category_id,
                    payee,
                    memo,
                    pm_val,
                    signed_amount,
                    frequency,
                    day_of_month,
                    start_dt.isoformat(),
                    end_date_str,
                    start_dt.isoformat(),
                    auto_create,
                ),
            )
            new_id = cursor.lastrowid
            if auto_create and start_dt <= date.today():
                created = process_due_recurring(conn, as_of=date.today(), only_auto=True, recurring_id=new_id)
                if created:
                    flash(
                        f"Mensualité « {payee} » créée ({len(created)} échéance(s) générée(s) automatiquement).",
                        "success",
                    )
                    return _safe_redirect("recurring")

        flash(f"Mensualité « {payee} » enregistrée.", "success")
        return _safe_redirect("recurring")

    @app.route("/recurring/<int:rec_id>/update", methods=["POST"])
    def update_recurring(rec_id: int):
        account_id = _safe_int(request.form.get("account_id"))
        category_id = _safe_int(request.form.get("category_id"))
        payee = (request.form.get("payee") or "").strip()
        memo = (request.form.get("memo") or "").strip()
        tx_sign = request.form.get("tx_sign") or "expense"
        raw_amount = abs(_safe_float(request.form.get("amount"), 0.0))
        frequency = _read_frequency(request.form)
        next_due_str = (request.form.get("next_due_date") or "").strip()
        end_date_str = (request.form.get("end_date") or "").strip() or None
        auto_create = 1 if request.form.get("auto_create") else 0

        if not account_id or not payee or raw_amount <= 0 or not next_due_str or not is_valid_frequency(frequency):
            flash("Paramètres invalides pour la mensualité.", "danger")
            return _safe_redirect("recurring")

        signed_amount = raw_amount if tx_sign == "income" else -raw_amount
        next_dt = parse_iso_date(next_due_str)

        with db_session(app.config["DATABASE"]) as conn:
            pm_val = normalize_payment_method(request.form.get("payment_method"))
            conn.execute(
                """
                UPDATE recurring_transactions
                SET account_id = ?, category_id = ?, payee = ?, memo = ?, payment_method = ?, amount = ?,
                    frequency = ?, day_of_month = ?, next_due_date = ?, end_date = ?, auto_create = ?
                WHERE id = ?
                """,
                (
                    account_id,
                    category_id,
                    payee,
                    memo,
                    pm_val,
                    signed_amount,
                    frequency,
                    next_dt.day,
                    next_dt.isoformat(),
                    end_date_str,
                    auto_create,
                    rec_id,
                ),
            )
        flash(f"Mensualité « {payee} » mise à jour.", "success")
        return _safe_redirect("recurring")

    @app.route("/recurring/<int:rec_id>/skip", methods=["POST"])
    def skip_recurring(rec_id: int):
        """Skip only the next scheduled occurrence of a recurring rule without creating a transaction."""
        with db_session(app.config["DATABASE"]) as conn:
            rule = conn.execute(
                "SELECT * FROM recurring_transactions WHERE id = ?",
                (rec_id,),
            ).fetchone()
            if not rule:
                flash("Mensualité introuvable.", "danger")
                return _safe_redirect("recurring")

            old_due_str = str(rule["next_due_date"])
            anchor = rule["day_of_month"] or parse_iso_date(rule["start_date"]).day
            next_dt = advance_due_date(parse_iso_date(old_due_str), rule["frequency"], anchor_day=anchor)
            end_dt = parse_iso_date(rule["end_date"]) if rule["end_date"] else None
            still_active = 0 if (end_dt is not None and next_dt > end_dt) else int(rule["is_active"])

            conn.execute(
                "UPDATE recurring_transactions SET next_due_date = ?, is_active = ? WHERE id = ?",
                (next_dt.isoformat(), still_active, rec_id),
            )

            if rule["transfer_group_id"]:
                paired = conn.execute(
                    """
                    SELECT * FROM recurring_transactions
                    WHERE transfer_group_id = ? AND id != ? AND next_due_date = ?
                    """,
                    (rule["transfer_group_id"], rec_id, old_due_str),
                ).fetchall()
                for p_rule in paired:
                    p_anchor = p_rule["day_of_month"] or parse_iso_date(p_rule["start_date"]).day
                    p_next = advance_due_date(parse_iso_date(old_due_str), p_rule["frequency"], anchor_day=p_anchor)
                    p_end = parse_iso_date(p_rule["end_date"]) if p_rule["end_date"] else None
                    p_active = 0 if (p_end is not None and p_next > p_end) else int(p_rule["is_active"])
                    conn.execute(
                        "UPDATE recurring_transactions SET next_due_date = ?, is_active = ? WHERE id = ?",
                        (p_next.isoformat(), p_active, p_rule["id"]),
                    )

        old_fr = "/".join(reversed(old_due_str[:10].split("-")))
        new_fr = "/".join(reversed(next_dt.isoformat().split("-")))
        flash(
            f"Échéance du {old_fr} ignorée pour « {rule['payee']} » (prochaine échéance : {new_fr}).",
            "info",
        )
        return _safe_redirect("recurring")

    @app.route("/recurring/<int:rec_id>/toggle", methods=["POST"])
    def toggle_recurring(rec_id: int):
        with db_session(app.config["DATABASE"]) as conn:
            row = conn.execute(
                "SELECT payee, is_active, transfer_group_id FROM recurring_transactions WHERE id = ?",
                (rec_id,),
            ).fetchone()
            if row:
                new_state = 0 if row["is_active"] else 1
                if row["transfer_group_id"]:
                    conn.execute(
                        "UPDATE recurring_transactions SET is_active = ? WHERE transfer_group_id = ?",
                        (new_state, row["transfer_group_id"]),
                    )
                    status_txt = "activé" if new_state else "mis en pause"
                    flash(f"Virement récurrent « {row['payee']} » {status_txt} (les 2 comptes).", "info")
                else:
                    conn.execute(
                        "UPDATE recurring_transactions SET is_active = ? WHERE id = ?",
                        (new_state, rec_id),
                    )
                    status_txt = "activée" if new_state else "mise en pause"
                    flash(f"Mensualité « {row['payee']} » {status_txt}.", "info")
        return _safe_redirect("recurring")

    @app.route("/recurring/<int:rec_id>/trigger", methods=["POST"])
    def trigger_recurring(rec_id: int):
        """Force immediate execution of the next scheduled occurrence of a rule."""
        with db_session(app.config["DATABASE"]) as conn:
            row = conn.execute(
                "SELECT * FROM recurring_transactions WHERE id = ?",
                (rec_id,),
            ).fetchone()
            if not row:
                flash("Mensualité introuvable.", "danger")
                return _safe_redirect("recurring")
            due_dt = parse_iso_date(row["next_due_date"])
            cutoff = max(date.today(), due_dt)
            if row["transfer_group_id"]:
                pair_rows = conn.execute(
                    "SELECT id FROM recurring_transactions WHERE transfer_group_id = ?",
                    (row["transfer_group_id"],),
                ).fetchall()
                created: list[dict[str, Any]] = []
                for p in pair_rows:
                    created.extend(
                        process_due_recurring(conn, as_of=cutoff, only_auto=False, recurring_id=int(p["id"]))
                    )
            else:
                created = process_due_recurring(conn, as_of=cutoff, only_auto=False, recurring_id=rec_id)
            if created:
                flash(f"{len(created)} échéance(s) comptabilisée(s) pour « {row['payee']} ».", "success")
            else:
                flash(f"Aucune nouvelle échéance à générer pour « {row['payee']} ».", "info")
        return _safe_redirect("recurring")

    @app.route("/recurring/process-due", methods=["POST"])
    def process_all_due_recurring():
        with db_session(app.config["DATABASE"]) as conn:
            created = process_due_recurring(conn, as_of=date.today(), only_auto=False)
        if created:
            flash(f"{len(created)} échéance(s) due(s) comptabilisée(s).", "success")
        else:
            flash("Toutes les échéances dues jusqu'à aujourd'hui sont déjà à jour.", "info")
        return _safe_redirect("recurring")

    @app.route("/recurring/<int:rec_id>/delete", methods=["POST"])
    def delete_recurring(rec_id: int):
        with db_session(app.config["DATABASE"]) as conn:
            row = conn.execute(
                "SELECT payee, transfer_group_id FROM recurring_transactions WHERE id = ?",
                (rec_id,),
            ).fetchone()
            if row:
                if row["transfer_group_id"]:
                    conn.execute(
                        "DELETE FROM recurring_transactions WHERE transfer_group_id = ?",
                        (row["transfer_group_id"],),
                    )
                    flash(
                        f"Virement récurrent « {row['payee']} » supprimé sur les 2 comptes (l'historique passé est conservé).",
                        "info",
                    )
                else:
                    conn.execute("DELETE FROM recurring_transactions WHERE id = ?", (rec_id,))
                    flash(f"Mensualité « {row['payee']} » supprimée (l'historique passé est conservé).", "info")
        return _safe_redirect("recurring")

    @app.route("/recurring/export")
    def export_recurring():
        with db_session(app.config["DATABASE"]) as conn:
            csv_bytes = export_recurring_csv(conn)
        filename = f"webpymoney_mensualites_{date.today().isoformat()}.csv"
        return Response(
            csv_bytes,
            mimetype="text/csv; charset=utf-8",
            headers={"Content-Disposition": f"attachment; filename={filename}"},
        )

    @app.route("/recurring/template")
    def download_recurring_template():
        with db_session(app.config["DATABASE"]) as conn:
            first_acc = conn.execute(
                "SELECT name FROM accounts WHERE is_archived = 0 ORDER BY id ASC LIMIT 1"
            ).fetchone()
        acc_name = first_acc["name"] if first_acc else "Compte Courant"
        csv_bytes = generate_recurring_template_csv(account_name=acc_name)
        return Response(
            csv_bytes,
            mimetype="text/csv; charset=utf-8",
            headers={"Content-Disposition": "attachment; filename=modele_mensualites.csv"},
        )

    @app.route("/recurring/import", methods=["POST"])
    def import_recurring_route():
        uploaded = request.files.get("csv_file")
        default_account_id = _safe_int(request.form.get("default_account_id"))
        create_categories = bool(request.form.get("create_categories"))
        skip_duplicates = bool(request.form.get("skip_duplicates"))
        materialize_due = bool(request.form.get("materialize_due"))

        if not uploaded or not uploaded.filename:
            flash("Veuillez sélectionner un fichier CSV de mensualités.", "danger")
            return _safe_redirect("recurring")

        raw_bytes = uploaded.read()
        if not raw_bytes:
            flash("Le fichier CSV envoyé est vide.", "danger")
            return _safe_redirect("recurring")

        try:
            with db_session(app.config["DATABASE"]) as conn:
                result = import_recurring_csv(
                    conn=conn,
                    raw_bytes=raw_bytes,
                    default_account_id=default_account_id,
                    create_categories=create_categories,
                    skip_duplicates=skip_duplicates,
                )
                if materialize_due and result.imported_count > 0:
                    created = process_due_recurring(conn, as_of=date.today(), only_auto=True)
                    result.materialized_count = len(created)
        except Exception as exc:
            flash(f"Erreur lors de l'import des mensualités : {exc}", "danger")
            return _safe_redirect("recurring")

        extras = []
        if result.categories_created:
            extras.append(f"{result.categories_created} catégorie(s) créée(s)")
        if result.materialized_count:
            extras.append(f"{result.materialized_count} échéance(s) comptabilisée(s)")
        extra_str = f" ({', '.join(extras)})" if extras else ""

        flash(
            f"Import terminé : {result.imported_count} mensualité(s) importée(s), "
            f"{result.skipped_count} ignorée(s){extra_str}.",
            "success" if result.imported_count > 0 else "info",
        )
        for err in result.errors[:5]:
            flash(err, "warning")
        return redirect(url_for("recurring"))

    # ------------------------------------------------------------------
    # Categories & Budgets
    # ------------------------------------------------------------------
    @app.route("/categories")
    def categories():
        today = date.today()
        month_str = (request.args.get("month") or today.strftime("%Y-%m")).strip()
        try:
            sel_year, sel_month = [int(p) for p in month_str.split("-")]
            if not (1 <= sel_month <= 12):
                raise ValueError
        except ValueError:
            sel_year, sel_month = today.year, today.month
            month_str = f"{sel_year:04d}-{sel_month:02d}"

        month_label = f"{FRENCH_MONTHS[sel_month]} {sel_year}"
        last_day = calendar.monthrange(sel_year, sel_month)[1]
        month_start = f"{sel_year:04d}-{sel_month:02d}-01"
        month_end = f"{sel_year:04d}-{sel_month:02d}-{last_day:02d}"

        with db_session(app.config["DATABASE"]) as conn:
            cats = get_categories(conn)
            df_month = _load_transactions_df(conn, start_date=month_start, end_date=month_end)
            learned_rules = list_learned_rules(conn)

        spent_by_cat: dict[int, float] = {}
        income_by_cat: dict[int, float] = {}
        count_by_cat: dict[int, int] = {}

        if not df_month.empty:
            valid = df_month[df_month["category_id"].notna()].copy()
            if not valid.empty:
                valid["cid"] = valid["category_id"].astype(int)
                for cid, grp in valid.groupby("cid"):
                    count_by_cat[cid] = int(len(grp))
                    spent_by_cat[cid] = round(float(grp[grp["amount"] < 0]["amount"].sum().__abs__()), 2)
                    income_by_cat[cid] = round(float(grp[grp["amount"] > 0]["amount"].sum()), 2)

        enriched_cats: list[dict[str, Any]] = []
        total_budget = 0.0
        total_budget_spent = 0.0

        for c in cats:
            cid = int(c["id"])
            spent = spent_by_cat.get(cid, 0.0)
            received = income_by_cat.get(cid, 0.0)
            budget = float(c["monthly_budget"] or 0.0)
            pct = round((spent / budget) * 100.0, 1) if budget > 0 else 0.0
            if c["type"] == "expense" and budget > 0:
                total_budget += budget
                total_budget_spent += spent

            enriched_cats.append(
                {
                    **c,
                    "spent": spent,
                    "received": received,
                    "tx_count": count_by_cat.get(cid, 0),
                    "budget_pct": pct,
                    "budget_status": "danger" if pct > 100 else ("warning" if pct >= 80 else "success"),
                }
            )

        budget_chart_json = _build_budget_chart(enriched_cats, month_label)

        return render_template(
            "categories.html",
            learned_rules=learned_rules,
            categories=enriched_cats,
            selected_month_str=month_str,
            month_label=month_label,
            total_budget=round(total_budget, 2),
            total_budget_spent=round(total_budget_spent, 2),
            budget_chart_json=budget_chart_json,
        )

    @app.route("/categories/create", methods=["POST"])
    def create_category():
        name = (request.form.get("name") or "").strip()
        cat_type = request.form.get("type") or "expense"
        if cat_type not in ("expense", "income", "transfer"):
            cat_type = "expense"
        color = (request.form.get("color") or "#0d6efd").strip()
        icon = (request.form.get("icon") or "bi-tag").strip()
        monthly_budget = abs(_safe_float(request.form.get("monthly_budget"), 0.0))
        keywords = (request.form.get("keywords") or "").strip()

        if not name:
            flash("Le nom de la catégorie est obligatoire.", "danger")
            return _safe_redirect("categories")

        try:
            with db_session(app.config["DATABASE"]) as conn:
                conn.execute(
                    """
                    INSERT INTO categories (name, type, color, icon, monthly_budget, keywords)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (name, cat_type, color, icon, monthly_budget, keywords),
                )
            flash(f"Catégorie « {name} » ajoutée.", "success")
        except sqlite3.IntegrityError:
            flash(f"Une catégorie nommée « {name} » existe déjà.", "warning")
        return _safe_redirect("categories")

    @app.route("/categories/<int:cat_id>/update", methods=["POST"])
    def update_category(cat_id: int):
        name = (request.form.get("name") or "").strip()
        cat_type = request.form.get("type") or "expense"
        if cat_type not in ("expense", "income", "transfer"):
            cat_type = "expense"
        color = (request.form.get("color") or "#6c757d").strip()
        icon = (request.form.get("icon") or "bi-tag").strip()
        monthly_budget = abs(_safe_float(request.form.get("monthly_budget"), 0.0))
        keywords = (request.form.get("keywords") or "").strip()

        if not name:
            flash("Le nom de la catégorie est obligatoire.", "danger")
            return _safe_redirect("categories")

        try:
            with db_session(app.config["DATABASE"]) as conn:
                conn.execute(
                    """
                    UPDATE categories
                    SET name = ?, type = ?, color = ?, icon = ?, monthly_budget = ?, keywords = ?
                    WHERE id = ?
                    """,
                    (name, cat_type, color, icon, monthly_budget, keywords, cat_id),
                )
            flash(f"Catégorie « {name} » mise à jour.", "success")
        except sqlite3.IntegrityError:
            flash(f"Une autre catégorie porte déjà le nom « {name} ».", "warning")
        return _safe_redirect("categories")

    @app.route("/categories/<int:cat_id>/delete", methods=["POST"])
    def delete_category(cat_id: int):
        with db_session(app.config["DATABASE"]) as conn:
            row = conn.execute("SELECT name FROM categories WHERE id = ?", (cat_id,)).fetchone()
            if row:
                conn.execute("DELETE FROM categories WHERE id = ?", (cat_id,))
                flash(f"Catégorie « {row['name']} » supprimée.", "info")
        return _safe_redirect("categories")

    @app.route("/backups/settings", methods=["POST"])
    def update_backup_settings():
        auto_enabled = request.form.get("backup_auto_enabled") == "1"
        retention = _safe_int(request.form.get("backup_retention_count"), 15)
        with db_session(app.config["DATABASE"]) as conn:
            save_backup_settings(conn, auto_enabled=auto_enabled, retention_count=retention)
        flash("Paramètres de sauvegarde automatique enregistrés.", "success")
        return redirect(url_for("settings_page"))

    @app.route("/backups/create", methods=["POST"])
    def create_manual_backup():
        with db_session(app.config["DATABASE"]) as conn:
            settings = get_backup_settings(conn)
        info = create_backup(
            app.config["DATABASE"],
            tag="manuel",
            retention_count=settings["retention_count"],
        )
        flash(f"Sauvegarde créée : {info['filename']} ({info['size_kb']} Ko).", "success")
        return redirect(url_for("settings_page"))

    @app.route("/backups/<path:filename>/download")
    def download_backup(filename: str):
        safe_name = os.path.basename(filename)
        backup_dir = get_backup_dir(app.config["DATABASE"])
        full_path = os.path.join(backup_dir, safe_name)
        if not os.path.isfile(full_path):
            flash("Fichier de sauvegarde introuvable.", "danger")
            return redirect(url_for("bank_connect"))
        return send_from_directory(backup_dir, safe_name, as_attachment=True)

    @app.route("/backups/restore", methods=["POST"])
    def restore_backup():
        existing_name = os.path.basename(str(request.form.get("existing_backup") or "").strip())
        uploaded = request.files.get("backup_file")
        backup_dir = get_backup_dir(app.config["DATABASE"])

        if uploaded and uploaded.filename:
            tmp_upload = os.path.join(backup_dir, f"_upload_{os.path.basename(uploaded.filename)}")
            uploaded.save(tmp_upload)
            try:
                ok, msg = restore_backup_file(app.config["DATABASE"], tmp_upload)
            finally:
                if os.path.exists(tmp_upload):
                    os.remove(tmp_upload)
        elif existing_name:
            target = os.path.join(backup_dir, existing_name)
            if not os.path.isfile(target):
                flash("Archive sélectionnée introuvable.", "danger")
                return redirect(url_for("settings_page"))
            ok, msg = restore_backup_file(app.config["DATABASE"], target)
        else:
            flash("Veuillez choisir une sauvegarde existante ou importer un fichier .db / .db.gz.", "warning")
            return redirect(url_for("settings_page"))

        flash(msg, "success" if ok else "danger")
        return redirect(url_for("settings_page"))

    @app.route("/categories/rules/bootstrap", methods=["POST"])
    def bootstrap_category_rules():
        with db_session(app.config["DATABASE"]) as conn:
            learned = learn_from_existing_transactions(conn)
            reclassified = reapply_rules_to_uncategorized(conn)
        flash(
            f"Apprentissage terminé : {learned} opération(s) analysée(s), {reclassified} opération(s) « Divers » reclassée(s).",
            "success",
        )
        return redirect(url_for("categories"))

    @app.route("/categories/rules/<int:rule_id>/delete", methods=["POST"])
    def delete_category_rule(rule_id: int):
        with db_session(app.config["DATABASE"]) as conn:
            conn.execute("DELETE FROM category_rules WHERE id = ?", (rule_id,))
        flash("Règle de catégorisation supprimée.", "info")
        return redirect(url_for("categories"))

    return app


app = create_app()

if __name__ == "__main__":
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "6100"))
    debug = os.environ.get("FLASK_DEBUG", "1") == "1"
    app.run(host=host, port=port, debug=debug)
