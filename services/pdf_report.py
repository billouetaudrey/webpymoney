"""Vector PDF graphical financial report generator for WebPyMoney."""

from __future__ import annotations

import io
import os
import tempfile
from datetime import date
from typing import Any

os.environ.setdefault("MPLCONFIGDIR", os.path.join(tempfile.gettempdir(), "webpymoney_mpl"))

import matplotlib

matplotlib.use("Agg")

import matplotlib.dates as mdates
import matplotlib.ticker as mticker
from matplotlib.backends.backend_pdf import FigureCanvasPdf, PdfPages
from matplotlib.figure import Figure
from matplotlib.patches import FancyBboxPatch
import numpy as np

COLOR_PRIMARY = "#0d6efd"
COLOR_SUCCESS = "#198754"
COLOR_DANGER = "#dc3545"
COLOR_INFO = "#0dcaf0"
COLOR_MUTED = "#6c757d"
COLOR_BORDER = "#dee2e6"
COLOR_BG_CARD = "#f8f9fa"
COLOR_TEXT = "#212529"

BANK_PALETTE = [
    "#0d6efd",
    "#198754",
    "#6f42c1",
    "#fd7e14",
    "#0dcaf0",
    "#d63384",
    "#20c997",
    "#6610f2",
]


def _fmt_eur(value: float, signed: bool = False) -> str:
    """Format a float amount in French style with Euro symbol."""
    amount = float(value)
    if abs(amount) < 0.005:
        amount = 0.0
    sign_prefix = ""
    if signed:
        sign_prefix = "+" if amount > 0 else ("-" if amount < 0 else "")
        formatted = f"{abs(amount):,.2f}"
    else:
        sign_prefix = "-" if amount < 0 else ""
        formatted = f"{abs(amount):,.2f}"
    formatted = formatted.replace(",", " ").replace(".", ",")
    return f"{sign_prefix}{formatted} €"


def _fmt_axis_eur(val: float, _pos: Any) -> str:
    """Format matplotlib Y-axis ticks concisely in Euros."""
    if abs(val) >= 1000:
        return f"{val:,.0f} €".replace(",", " ")
    return f"{val:.0f} €"


def _truncate(text: str, max_len: int = 24) -> str:
    """Truncate label cleanly for PDF charts and tables."""
    clean = (text or "").strip()
    if len(clean) <= max_len:
        return clean
    return clean[: max_len - 1] + "…"


def _new_a4_landscape_figure() -> Figure:
    """Create an A4 landscape vector Figure bound to FigureCanvasPdf."""
    fig = Figure(figsize=(11.69, 8.27), dpi=150, facecolor="#ffffff")
    FigureCanvasPdf(fig)
    return fig


def _draw_page_header(
    fig: Figure,
    title: str,
    subtitle: str,
    page_num: int,
    total_pages: int,
    generated_on: date,
) -> None:
    """Draw consistent executive header and footer on each PDF page."""
    fig.text(
        0.04,
        0.955,
        title,
        fontsize=15,
        fontweight="bold",
        color=COLOR_TEXT,
        va="top",
    )
    fig.text(
        0.04,
        0.922,
        subtitle,
        fontsize=9.5,
        color=COLOR_MUTED,
        va="top",
    )
    fig.text(
        0.96,
        0.955,
        f"WebPyMoney · Exporté le {generated_on.strftime('%d/%m/%Y')}",
        fontsize=8.5,
        color=COLOR_MUTED,
        ha="right",
        va="top",
    )
    fig.text(
        0.96,
        0.018,
        f"Page {page_num} / {total_pages}",
        fontsize=8,
        color=COLOR_MUTED,
        ha="right",
        va="bottom",
    )
    fig.text(
        0.04,
        0.018,
        "Hors virements internes et soldes d'ouverture dans les totaux Revenus / Dépenses",
        fontsize=7.8,
        color=COLOR_MUTED,
        ha="left",
        va="bottom",
    )


def _draw_kpi_cards(fig: Figure, kpis: list[dict[str, str]]) -> None:
    """Draw up to 4 styled KPI summary boxes across the top of a page."""
    if not kpis:
        return
    ax = fig.add_axes([0.04, 0.785, 0.92, 0.11])
    ax.set_xlim(0, 1)
    ax.set_ylim(0, 1)
    ax.axis("off")

    n = len(kpis)
    gap = 0.02
    card_w = (1.0 - gap * (n - 1)) / n
    for idx, kpi in enumerate(kpis):
        x0 = idx * (card_w + gap)
        accent = kpi.get("color", COLOR_PRIMARY)
        box = FancyBboxPatch(
            (x0, 0.04),
            card_w,
            0.92,
            boxstyle="round,pad=0.012,rounding_size=0.03",
            linewidth=1.0,
            edgecolor=COLOR_BORDER,
            facecolor=COLOR_BG_CARD,
        )
        ax.add_patch(box)
        ax.plot([x0 + 0.012, x0 + 0.012], [0.16, 0.84], color=accent, linewidth=3.5, solid_capstyle="round")
        ax.text(x0 + 0.028, 0.76, kpi.get("label", ""), fontsize=8.5, color=COLOR_MUTED, va="center")
        ax.text(x0 + 0.028, 0.44, kpi.get("value", ""), fontsize=13.5, fontweight="bold", color=accent, va="center")
        ax.text(x0 + 0.028, 0.16, kpi.get("sub", ""), fontsize=7.5, color=COLOR_MUTED, va="center")


def _style_axis(ax: Any, title: str) -> None:
    """Apply clean modern styling to a Matplotlib Axes."""
    ax.set_title(title, fontsize=10.5, fontweight="bold", color=COLOR_TEXT, loc="left", pad=8)
    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)
    ax.spines["left"].set_color(COLOR_BORDER)
    ax.spines["bottom"].set_color(COLOR_BORDER)
    ax.tick_params(colors=COLOR_MUTED, labelsize=8)
    ax.grid(axis="y", linestyle="--", linewidth=0.6, color="#e9ecef", zorder=0)


def _draw_empty_notice(ax: Any, title: str, message: str = "Aucune donnée sur cette période") -> None:
    """Render a clean placeholder panel when a chart has no rows."""
    ax.set_title(title, fontsize=10.5, fontweight="bold", color=COLOR_TEXT, loc="left", pad=8)
    ax.set_xticks([])
    ax.set_yticks([])
    for spine in ax.spines.values():
        spine.set_color(COLOR_BORDER)
    ax.text(0.5, 0.5, message, ha="center", va="center", fontsize=9.5, color=COLOR_MUTED, transform=ax.transAxes)


def _draw_category_barh(ax: Any, categories: list[dict[str, Any]], title: str) -> None:
    """Plot horizontal bar breakdown of top expense categories."""
    if not categories:
        _draw_empty_notice(ax, title, "Aucune dépense catégorisée")
        return

    top = categories[:8][::-1]
    labels = [_truncate(c["name"], 20) for c in top]
    values = [float(c["amount"]) for c in top]
    colors = [c.get("color") or COLOR_PRIMARY for c in top]
    total = sum(float(c["amount"]) for c in categories) or 1.0

    y_pos = np.arange(len(top))
    bars = ax.barh(y_pos, values, color=colors, height=0.62, edgecolor="none", zorder=3)
    ax.set_yticks(y_pos)
    ax.set_yticklabels(labels, fontsize=8, color=COLOR_TEXT)
    ax.set_title(title, fontsize=10.5, fontweight="bold", color=COLOR_TEXT, loc="left", pad=8)
    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)
    ax.spines["left"].set_color(COLOR_BORDER)
    ax.spines["bottom"].set_color(COLOR_BORDER)
    ax.grid(axis="x", linestyle="--", linewidth=0.6, color="#e9ecef", zorder=0)
    ax.xaxis.set_major_formatter(mticker.FuncFormatter(_fmt_axis_eur))
    ax.tick_params(axis="x", colors=COLOR_MUTED, labelsize=7.5)

    max_v = max(values) if values else 1.0
    ax.set_xlim(0, max_v * 1.32)
    for bar, val in zip(bars, values):
        pct = (val / total) * 100.0
        ax.text(
            val + max_v * 0.02,
            bar.get_y() + bar.get_height() / 2.0,
            f"{_fmt_eur(val)} ({pct:.0f}%)",
            va="center",
            ha="left",
            fontsize=7.5,
            color=COLOR_TEXT,
        )


def _render_flows_page(
    pdf: PdfPages,
    data: dict[str, Any],
    page_num: int,
    total_pages: int,
) -> None:
    """Render Page 1: KPI summary + Income vs Expenses (monthly/annual) + Categories."""
    fig = _new_a4_landscape_figure()
    period_mode = data["period_mode"]
    scope_label = data["scope_label"]
    today = data["generated_on"]
    year = data["year"]
    month_label = data["month_label"]

    mode_titles = {
        "monthly": f"Revenus & Dépenses — Focus mensuel ({month_label})",
        "annual": f"Revenus & Dépenses — Bilan annuel {year}",
        "complete": f"Synthèse financière — {month_label} & Année {year}",
    }
    _draw_page_header(
        fig,
        mode_titles.get(period_mode, mode_titles["complete"]),
        f"Périmètre : {scope_label}",
        page_num,
        total_pages,
        today,
    )

    if period_mode == "monthly":
        kpi_inc = data["month_income"]
        kpi_exp = data["month_expense"]
        kpi_net = round(kpi_inc - kpi_exp, 2)
        period_sub = f"Mois : {month_label}"
    else:
        kpi_inc = data["year_income"]
        kpi_exp = data["year_expense"]
        kpi_net = data["year_net"]
        period_sub = f"Année {year} (réel + prévu)"

    _draw_kpi_cards(
        fig,
        [
            {
                "label": "Solde actuel",
                "value": _fmt_eur(data["current_balance"]),
                "sub": f"{data['account_count']} compte(s) actif(s)",
                "color": COLOR_PRIMARY if data["current_balance"] >= 0 else COLOR_DANGER,
            },
            {
                "label": "Revenus",
                "value": _fmt_eur(kpi_inc, signed=True),
                "sub": period_sub,
                "color": COLOR_SUCCESS,
            },
            {
                "label": "Dépenses",
                "value": f"-{_fmt_eur(kpi_exp)}",
                "sub": period_sub,
                "color": COLOR_DANGER,
            },
            {
                "label": "Épargne / Net",
                "value": _fmt_eur(kpi_net, signed=True),
                "sub": f"Mois {month_label} : {_fmt_eur(data['month_income'] - data['month_expense'], signed=True)}",
                "color": COLOR_SUCCESS if kpi_net >= 0 else COLOR_DANGER,
            },
        ],
    )

    if period_mode == "monthly":
        ax_left = fig.add_axes([0.055, 0.14, 0.50, 0.56])
        daily = data["monthly_daily_flows"]
        if daily:
            days = [d["day"] for d in daily]
            inc_vals = [d["income"] for d in daily]
            exp_vals = [-d["expense"] for d in daily]
            ax_left.bar(days, inc_vals, width=0.65, color=COLOR_SUCCESS, alpha=0.85, label="Revenus", zorder=3)
            ax_left.bar(days, exp_vals, width=0.65, color=COLOR_DANGER, alpha=0.85, label="Dépenses", zorder=3)
            ax_left.axhline(0, color=COLOR_MUTED, linewidth=0.8, zorder=2)
            _style_axis(ax_left, f"Flux journaliers — {month_label}")
            ax_left.set_xlabel("Jour du mois", fontsize=8.5, color=COLOR_MUTED)
            ax_left.yaxis.set_major_formatter(mticker.FuncFormatter(_fmt_axis_eur))
            ax_left.legend(frameon=False, fontsize=8.5, loc="upper right")
        else:
            _draw_empty_notice(ax_left, f"Flux journaliers — {month_label}")

        ax_right = fig.add_axes([0.635, 0.14, 0.325, 0.56])
        _draw_category_barh(ax_right, data["month_categories"], f"Dépenses par catégorie ({month_label})")
    else:
        ax_left = fig.add_axes([0.055, 0.33, 0.52, 0.39])
        ann = data["annual_months"]
        x = np.arange(len(ann))
        labels = [m["label"] for m in ann]
        inc = [m["income"] for m in ann]
        exp = [m["expense"] for m in ann]
        net = [m["net"] for m in ann]
        w = 0.36
        ax_left.bar(x - w / 2, inc, width=w, color=COLOR_SUCCESS, label="Revenus", zorder=3)
        ax_left.bar(x + w / 2, exp, width=w, color=COLOR_DANGER, label="Dépenses", zorder=3)
        ax_left.plot(x, net, color=COLOR_PRIMARY, marker="o", markersize=4, linewidth=1.8, label="Balance nette", zorder=4)
        ax_left.axhline(0, color=COLOR_MUTED, linewidth=0.7, zorder=2)
        ax_left.set_xticks(x)
        ax_left.set_xticklabels(labels, fontsize=8)
        _style_axis(ax_left, f"Revenus & Dépenses mensuels {year}")
        ax_left.yaxis.set_major_formatter(mticker.FuncFormatter(_fmt_axis_eur))
        ax_left.legend(frameon=False, fontsize=8, loc="upper left", ncol=3)

        ax_right = fig.add_axes([0.645, 0.33, 0.315, 0.39])
        cat_rows = data["year_categories"] if period_mode == "annual" else data["month_categories"]
        cat_title = f"Top dépenses ({year})" if period_mode == "annual" else f"Dépenses par catégorie ({month_label})"
        _draw_category_barh(ax_right, cat_rows, cat_title)

        # Compact 12-month numerical summary table at bottom
        ax_tbl = fig.add_axes([0.04, 0.06, 0.92, 0.21])
        ax_tbl.axis("off")
        col_labels = ["Indicateur"] + labels + ["Total"]
        table_rows = [
            ["Revenus"] + [_fmt_eur(m["income"]).replace(" €", "") for m in ann] + [_fmt_eur(sum(inc)).replace(" €", "")],
            ["Dépenses"] + [_fmt_eur(m["expense"]).replace(" €", "") for m in ann] + [_fmt_eur(sum(exp)).replace(" €", "")],
            ["Balance"] + [_fmt_eur(m["net"], signed=True).replace(" €", "") for m in ann] + [_fmt_eur(sum(net), signed=True).replace(" €", "")],
        ]
        tbl = ax_tbl.table(
            cellText=table_rows,
            colLabels=col_labels,
            loc="center",
            cellLoc="right",
            colColours=[COLOR_BG_CARD] * len(col_labels),
        )
        tbl.auto_set_font_size(False)
        tbl.set_fontsize(7.2)
        tbl.scale(1.0, 1.35)
        for (r_idx, c_idx), cell in tbl.get_celld().items():
            cell.set_edgecolor(COLOR_BORDER)
            if r_idx == 0:
                cell.set_text_props(weight="bold", color=COLOR_TEXT)
            elif c_idx == 0:
                cell.set_text_props(weight="bold", color=COLOR_TEXT, ha="left")
            elif r_idx == 1:
                cell.set_text_props(color=COLOR_SUCCESS)
            elif r_idx == 2:
                cell.set_text_props(color=COLOR_DANGER)
            elif r_idx == 3:
                val_txt = table_rows[2][c_idx - 1] if c_idx > 0 else "0"
                cell.set_text_props(weight="bold", color=COLOR_DANGER if val_txt.startswith("-") else COLOR_PRIMARY)

    pdf.savefig(fig)


def _render_evolution_page(
    pdf: PdfPages,
    data: dict[str, Any],
    page_num: int,
    total_pages: int,
) -> None:
    """Render Page 2: Detailed balance curve (actual + forecast) + monthly evolution."""
    fig = _new_a4_landscape_figure()
    today = data["generated_on"]
    _draw_page_header(
        fig,
        f"Évolution & Projection du solde ({data['evolution_label']})",
        f"Périmètre : {data['scope_label']} · Période : {data['range_start'].strftime('%d/%m/%Y')} → {data['range_end'].strftime('%d/%m/%Y')}",
        page_num,
        total_pages,
        today,
    )

    delta = round(data["forecast_end_balance"] - data["forecast_start_balance"], 2)
    _draw_kpi_cards(
        fig,
        [
            {
                "label": "Solde début de période",
                "value": _fmt_eur(data["forecast_start_balance"]),
                "sub": f"Au {data['range_start'].strftime('%d/%m/%Y')}",
                "color": COLOR_PRIMARY,
            },
            {
                "label": "Solde actuel",
                "value": _fmt_eur(data["current_balance"]),
                "sub": f"Au {today.strftime('%d/%m/%Y')}",
                "color": COLOR_PRIMARY if data["current_balance"] >= 0 else COLOR_DANGER,
            },
            {
                "label": "Solde fin de période",
                "value": _fmt_eur(data["forecast_end_balance"]),
                "sub": f"Au {data['range_end'].strftime('%d/%m/%Y')}",
                "color": COLOR_SUCCESS if data["forecast_end_balance"] >= 0 else COLOR_DANGER,
            },
            {
                "label": "Variation sur la période",
                "value": _fmt_eur(delta, signed=True),
                "sub": f"+{_fmt_eur(data['period_income'])} / -{_fmt_eur(data['period_expense'])}",
                "color": COLOR_SUCCESS if delta >= 0 else COLOR_DANGER,
            },
        ],
    )

    # Top chart: Daily actual + forecast balance line
    ax_line = fig.add_axes([0.055, 0.44, 0.905, 0.30])
    hist_pts = data["evolution_hist"]
    proj_pts = data["evolution_proj"]

    if hist_pts or proj_pts:
        if hist_pts:
            hx = [date.fromisoformat(p[0]) for p in hist_pts]
            hy = [float(p[1]) for p in hist_pts]
            ax_line.plot(hx, hy, color=COLOR_PRIMARY, linewidth=2.0, label="Solde réel", zorder=4)
            ax_line.fill_between(hx, hy, 0, color=COLOR_PRIMARY, alpha=0.08, zorder=2)
        if proj_pts:
            px = [date.fromisoformat(p[0]) for p in proj_pts]
            py = [float(p[1]) for p in proj_pts]
            ax_line.plot(px, py, color=COLOR_INFO, linewidth=2.0, linestyle="--", label="Prévision (mensualités)", zorder=4)
            if not hist_pts:
                ax_line.fill_between(px, py, 0, color=COLOR_INFO, alpha=0.08, zorder=2)
        if data["range_start"] <= today <= data["range_end"]:
            ax_line.axvline(today, color=COLOR_MUTED, linestyle=":", linewidth=1.1, label="Aujourd'hui", zorder=3)
        ax_line.axhline(0, color=COLOR_MUTED, linewidth=0.7, alpha=0.5, zorder=1)
        _style_axis(ax_line, "Courbe d'évolution journalière du solde")
        ax_line.yaxis.set_major_formatter(mticker.FuncFormatter(_fmt_axis_eur))
        ax_line.xaxis.set_major_formatter(mdates.DateFormatter("%d/%m/%y"))
        ax_line.xaxis.set_major_locator(mdates.AutoDateLocator(minticks=5, maxticks=10))
        ax_line.legend(frameon=False, fontsize=8.5, loc="upper left", ncol=3)
    else:
        _draw_empty_notice(ax_line, "Courbe d'évolution journalière du solde")

    # Bottom-left: Month-by-month end balances
    monthly_rows = data["evolution_monthly_rows"]
    ax_bars = fig.add_axes([0.055, 0.08, 0.43, 0.28])
    if monthly_rows:
        display_rows = monthly_rows[-18:]
        bx = np.arange(len(display_rows))
        by = [r["end_balance"] for r in display_rows]
        bcolors = [
            (COLOR_INFO if r["is_future"] else COLOR_PRIMARY) if r["end_balance"] >= 0 else COLOR_DANGER
            for r in display_rows
        ]
        ax_bars.bar(bx, by, color=bcolors, width=0.62, zorder=3)
        ax_bars.axhline(0, color=COLOR_MUTED, linewidth=0.7, zorder=2)
        ax_bars.set_xticks(bx)
        ax_bars.set_xticklabels([r["short_label"] for r in display_rows], rotation=35, ha="right", fontsize=7.2)
        _style_axis(ax_bars, "Solde en fin de mois (bleu = réel, cyan = prévu)")
        ax_bars.yaxis.set_major_formatter(mticker.FuncFormatter(_fmt_axis_eur))
    else:
        _draw_empty_notice(ax_bars, "Solde en fin de mois")

    # Bottom-right: Month-by-month table (up to 12 most recent/upcoming rows)
    ax_tbl = fig.add_axes([0.525, 0.075, 0.445, 0.295])
    ax_tbl.axis("off")
    ax_tbl.set_title("Détail mensuel sur la période", fontsize=10.5, fontweight="bold", color=COLOR_TEXT, loc="left", pad=8)
    if monthly_rows:
        rows_slice = monthly_rows[:12] if len(monthly_rows) <= 12 else monthly_rows[-12:]
        cell_text = [
            [
                _truncate(r["label"], 16) + (" *" if r["is_future"] else ""),
                _fmt_eur(r["income"]).replace(" €", ""),
                _fmt_eur(r["expense"]).replace(" €", ""),
                _fmt_eur(r["net"], signed=True).replace(" €", ""),
                _fmt_eur(r["end_balance"]),
            ]
            for r in rows_slice
        ]
        tbl = ax_tbl.table(
            cellText=cell_text,
            colLabels=["Mois (* prévu)", "Revenus", "Dépenses", "Balance", "Solde fin"],
            loc="upper center",
            cellLoc="right",
            colColours=[COLOR_BG_CARD] * 5,
        )
        tbl.auto_set_font_size(False)
        tbl.set_fontsize(7.3)
        tbl.scale(1.0, 1.28)
        for (r_idx, c_idx), cell in tbl.get_celld().items():
            cell.set_edgecolor(COLOR_BORDER)
            if r_idx == 0:
                cell.set_text_props(weight="bold", color=COLOR_TEXT)
            elif c_idx == 0:
                cell.set_text_props(ha="left", color=COLOR_TEXT)
            elif c_idx == 4:
                cell.set_text_props(weight="bold", color=COLOR_TEXT)
    else:
        ax_tbl.text(0.5, 0.5, "Aucune ligne mensuelle", ha="center", va="center", color=COLOR_MUTED)

    pdf.savefig(fig)


def _render_by_bank_page(
    pdf: PdfPages,
    data: dict[str, Any],
    page_num: int,
    total_pages: int,
) -> None:
    """Render Page 3: Balances, Income/Expenses and Balance Evolution grouped by bank."""
    fig = _new_a4_landscape_figure()
    today = data["generated_on"]
    period_label = data["bank_period_label"]
    _draw_page_header(
        fig,
        f"Analyse & Évolution par banque ({period_label})",
        f"Périmètre : {data['scope_label']} · {len(data['bank_rows'])} établissement(s) / groupe(s)",
        page_num,
        total_pages,
        today,
    )

    bank_rows = data["bank_rows"]
    # 1. Top-left: Current Balance by bank
    ax_bal = fig.add_axes([0.13, 0.535, 0.35, 0.315])
    if bank_rows:
        ordered = sorted(bank_rows, key=lambda r: r["current_balance"])
        names = [_truncate(r["bank_name"], 18) for r in ordered]
        bals = [r["current_balance"] for r in ordered]
        colors = [COLOR_PRIMARY if v >= 0 else COLOR_DANGER for v in bals]
        yp = np.arange(len(ordered))
        bars = ax_bal.barh(yp, bals, color=colors, height=0.58, zorder=3)
        ax_bal.axvline(0, color=COLOR_MUTED, linewidth=0.7, zorder=2)
        ax_bal.set_yticks(yp)
        ax_bal.set_yticklabels(names, fontsize=8.2, color=COLOR_TEXT)
        _style_axis(ax_bal, "Solde actuel par banque")
        ax_bal.grid(axis="x", linestyle="--", linewidth=0.6, color="#e9ecef", zorder=0)
        ax_bal.grid(axis="y", visible=False)
        ax_bal.xaxis.set_major_formatter(mticker.FuncFormatter(_fmt_axis_eur))
        max_abs = max((abs(v) for v in bals), default=1.0) or 1.0
        min_v = min(0.0, min(bals))
        max_v = max(0.0, max(bals))
        ax_bal.set_xlim(min_v - max_abs * 0.25, max_v + max_abs * 0.32)
        for bar, val in zip(bars, bals):
            offset = max_abs * 0.03 if val >= 0 else -max_abs * 0.03
            ax_bal.text(
                val + offset,
                bar.get_y() + bar.get_height() / 2.0,
                _fmt_eur(val),
                va="center",
                ha="left" if val >= 0 else "right",
                fontsize=7.6,
                fontweight="bold",
                color=COLOR_TEXT,
            )
    else:
        _draw_empty_notice(ax_bal, "Solde actuel par banque")

    # 2. Top-right: Income vs Expense by bank over selected period
    ax_ie = fig.add_axes([0.57, 0.535, 0.39, 0.315])
    if bank_rows:
        bx = np.arange(len(bank_rows))
        w = 0.35
        b_inc = [r["period_income"] for r in bank_rows]
        b_exp = [r["period_expense"] for r in bank_rows]
        ax_ie.bar(bx - w / 2, b_inc, width=w, color=COLOR_SUCCESS, label="Revenus", zorder=3)
        ax_ie.bar(bx + w / 2, b_exp, width=w, color=COLOR_DANGER, label="Dépenses", zorder=3)
        ax_ie.set_xticks(bx)
        ax_ie.set_xticklabels([_truncate(r["bank_name"], 13) for r in bank_rows], rotation=20, ha="right", fontsize=8)
        _style_axis(ax_ie, f"Revenus vs Dépenses par banque ({period_label})")
        ax_ie.yaxis.set_major_formatter(mticker.FuncFormatter(_fmt_axis_eur))
        ax_ie.legend(frameon=False, fontsize=8, loc="upper right")
    else:
        _draw_empty_notice(ax_ie, f"Revenus vs Dépenses par banque ({period_label})")

    # 3. Bottom-left: Balance evolution comparison by bank
    ax_evo = fig.add_axes([0.055, 0.085, 0.455, 0.33])
    bank_series = data["bank_evolution_series"]
    if bank_series:
        for idx, serie in enumerate(bank_series):
            pts = serie["points"]
            if not pts:
                continue
            sx = [date.fromisoformat(p[0]) for p in pts]
            sy = [float(p[1]) for p in pts]
            color = BANK_PALETTE[idx % len(BANK_PALETTE)]
            ax_evo.plot(sx, sy, color=color, linewidth=1.9, label=_truncate(serie["bank_name"], 18), zorder=4)
        if data["range_start"] <= today <= data["range_end"]:
            ax_evo.axvline(today, color=COLOR_MUTED, linestyle=":", linewidth=1.0, zorder=3)
        ax_evo.axhline(0, color=COLOR_MUTED, linewidth=0.7, alpha=0.5, zorder=1)
        _style_axis(
            ax_evo,
            f"Évolution comparée par banque ({data['range_start'].strftime('%d/%m/%y')} → {data['range_end'].strftime('%d/%m/%y')})",
        )
        ax_evo.yaxis.set_major_formatter(mticker.FuncFormatter(_fmt_axis_eur))
        ax_evo.xaxis.set_major_formatter(mdates.DateFormatter("%d/%m/%y"))
        ax_evo.xaxis.set_major_locator(mdates.AutoDateLocator(minticks=4, maxticks=8))
        ax_evo.legend(frameon=False, fontsize=7.6, loc="upper left", ncol=2)
    else:
        _draw_empty_notice(ax_evo, "Évolution comparée par banque")

    # 4. Bottom-right: Bank summary table
    ax_tbl = fig.add_axes([0.535, 0.075, 0.43, 0.345])
    ax_tbl.axis("off")
    ax_tbl.set_title("Synthèse par banque", fontsize=10.5, fontweight="bold", color=COLOR_TEXT, loc="left", pad=8)
    if bank_rows:
        tbl_rows = [
            [
                _truncate(r["bank_name"], 16),
                str(r["account_count"]),
                _fmt_eur(r["current_balance"]),
                _fmt_eur(r["period_income"]).replace(" €", ""),
                _fmt_eur(r["period_expense"]).replace(" €", ""),
                _fmt_eur(r["end_balance"]),
            ]
            for r in bank_rows[:10]
        ]
        tbl = ax_tbl.table(
            cellText=tbl_rows,
            colLabels=["Banque", "Cpt", "Solde actuel", "Revenus", "Dépenses", "Solde fin"],
            loc="upper center",
            cellLoc="right",
            colColours=[COLOR_BG_CARD] * 6,
        )
        tbl.auto_set_font_size(False)
        tbl.set_fontsize(7.3)
        tbl.scale(1.0, 1.32)
        for (r_idx, c_idx), cell in tbl.get_celld().items():
            cell.set_edgecolor(COLOR_BORDER)
            if r_idx == 0:
                cell.set_text_props(weight="bold", color=COLOR_TEXT)
            elif c_idx == 0:
                cell.set_text_props(ha="left", weight="bold", color=COLOR_TEXT)
            elif c_idx == 2:
                cell.set_text_props(weight="bold", color=COLOR_PRIMARY)
            elif c_idx == 3:
                cell.set_text_props(color=COLOR_SUCCESS)
            elif c_idx == 4:
                cell.set_text_props(color=COLOR_DANGER)
    else:
        ax_tbl.text(0.5, 0.5, "Aucune banque active", ha="center", va="center", color=COLOR_MUTED)

    pdf.savefig(fig)


def generate_financial_report_pdf(report_data: dict[str, Any]) -> bytes:
    """Build a multi-page vector PDF graphical report and return its bytes."""
    pages: list[str] = []
    if report_data.get("include_flows", True):
        pages.append("flows")
    if report_data.get("include_evolution", True):
        pages.append("evolution")
    if report_data.get("include_by_bank", True):
        pages.append("by_bank")
    if not pages:
        pages = ["flows"]

    buf = io.BytesIO()
    total_pages = len(pages)
    with PdfPages(buf) as pdf:
        info = pdf.infodict()
        info["Title"] = "WebPyMoney — Rapport financier graphique"
        info["Author"] = "WebPyMoney"
        for idx, page_kind in enumerate(pages, start=1):
            if page_kind == "flows":
                _render_flows_page(pdf, report_data, idx, total_pages)
            elif page_kind == "evolution":
                _render_evolution_page(pdf, report_data, idx, total_pages)
            elif page_kind == "by_bank":
                _render_by_bank_page(pdf, report_data, idx, total_pages)

    buf.seek(0)
    return buf.getvalue()
