"""Exploratory weekly severity diagnostics for the selected forecast cohort."""

import pandas as pd
import plotly.graph_objects as go
from dash import dcc, html

from pack.config import EURO_PER_LUECKENTAG, MSD_COLUMN, RAW_BESTAND_DISPLAY_COLUMNS
from pack.data_access import ANCHOR_YEAR_DAYS, FTAG_LABEL, load_anchor_cohort_case_data
from pack.ui.components import make_grid
from pack.ui.styles import BG_COLOR


def weekly_case_severity(cases, start=None, end=None):
    if cases.empty:
        return pd.DataFrame()
    data = cases.copy()
    data["week"] = data["erstes_ladedatum"].dt.to_period("W-SUN").dt.start_time
    cutoff = cases["erstes_ladedatum"].max()
    if start is not None:
        data = data.loc[data["week"] >= pd.Timestamp(start)]
    if end is not None:
        data = data.loc[data["week"] <= pd.Timestamp(end)]
        cutoff = min(cutoff, pd.Timestamp(end))
    if data.empty:
        return pd.DataFrame()
    weekly = data.groupby("week").agg(
        cases=("lueckentage", "size"),
        days=("lueckentage", "sum"),
        median=("lueckentage", "median"),
        largest=("lueckentage", "max"),
    )
    weekly = weekly.reindex(pd.date_range(weekly.index.min(), weekly.index.max(), freq="W-MON"))
    weekly["mean"] = weekly["days"].div(weekly["cases"])
    weekly["largest_share"] = weekly["largest"].div(weekly["days"].replace(0, float("nan"))) * 100
    weekly["complete"] = weekly.index + pd.Timedelta(days=6) <= cutoff
    # Retrospective comparison across the displayed cohort, including later weeks.
    reference = weekly.loc[weekly["complete"], "mean"].dropna()
    q1, q3 = reference.quantile([.25, .75])
    weekly["reference"] = reference.median()
    weekly["upper"] = q3 + 3.0 * (q3 - q1) if len(reference) >= 4 else float("nan")
    weekly["mean_flagged"] = weekly["mean"].gt(weekly["upper"]) & weekly["complete"]
    totals = weekly.loc[weekly["complete"], "days"].dropna()
    total_q1, total_q3 = totals.quantile([.25, .75])
    weekly["days_upper"] = (
        total_q3 + 3.0 * (total_q3 - total_q1) if len(totals) >= 4 else float("nan")
    )
    weekly["days_flagged"] = weekly["days"].gt(weekly["days_upper"]) & weekly["complete"]
    case_q1, case_q3 = data["lueckentage"].quantile([.25, .75])
    case_upper = case_q3 + 3.0 * (case_q3 - case_q1)
    data["large_case"] = data["lueckentage"].gt(case_upper) & data["lueckentage"].notna()
    weekly["large_cases"] = data.groupby("week")["large_case"].sum().reindex(weekly.index).fillna(0).astype(int)
    weekly["case_flagged"] = weekly["large_cases"].gt(0)
    weekly["flagged"] = weekly["days_flagged"]
    weekly["volume_flagged"] = weekly["days_flagged"]
    return weekly


def build_severity_section(sachverhalt, year, start=None, end=None, *, exclude_followup_reasons=False, result_code="all", days_method=ANCHOR_YEAR_DAYS):
    cases = load_anchor_cohort_case_data(sachverhalt, year, exclude_followup_reasons=exclude_followup_reasons, result_code=result_code, days_method=days_method)
    weekly = weekly_case_severity(cases, start=start, end=end)
    if weekly.empty:
        return html.Div("Für diese Auswahl sind keine Falldaten verfügbar.")

    fig = go.Figure()
    hover = (
        "Woche ab %{x|%d.%m.%Y}<br>"
        "<b>Neue Lückentage: %{y:.0f}</b><br>"
        "Neue Fälle: %{customdata[0]:.0f}<br>"
        "Durchschnittliche Lückentage je neuem Fall: %{customdata[2]:.1f}<br>"
        "Lückentage des größten Falls: %{customdata[1]:.0f}<extra></extra>"
    )
    fig.add_scatter(
        x=weekly.index, y=weekly["days"], mode="lines",
        line={"color": "#167c9c", "width": 2.4},
        name="Neue Lückentage je Woche", connectgaps=False,
        customdata=weekly[["cases", "largest", "mean"]].to_numpy(), hovertemplate=hover,
    )
    points = weekly.loc[weekly["days_flagged"]]
    fig.add_scatter(
        x=points.index, y=points["days"], mode="markers",
        marker={"color": "#e88b35", "size": 11, "line": {"color": "#ffffff", "width": 2}},
        name="Ungewöhnlich hoher Zuwachs",
        customdata=points[["cases", "largest", "mean"]].to_numpy(), hovertemplate=hover,
    )
    flagged = weekly.loc[weekly["flagged"]]
    visible_start = pd.Timestamp(start) if start is not None else weekly.index.min()
    visible_end = min(pd.Timestamp(end), weekly.index.max()) if end is not None else weekly.index.max()
    if visible_end <= visible_start:
        visible_end = visible_start + pd.Timedelta(days=1)
    fig.update_xaxes(
        range=[visible_start, visible_end], showgrid=False, tickformat="%m.%Y",
        nticks=7, showline=True, linecolor="#dce8ed",
    )
    fig.update_xaxes(title_text="Woche der ersten Ladung")
    fig.update_yaxes(rangemode="tozero", gridcolor="#cfdee3", zeroline=False)
    fig.update_yaxes(title_text="Neue Lückentage je Woche")
    fig.update_layout(
        template="plotly_white", height=390,
        paper_bgcolor=BG_COLOR, plot_bgcolor=BG_COLOR,
        font={"family": "Georgia, 'Times New Roman', serif", "color": "#304b5b", "size": 14},
        hovermode="closest",
        margin={"l": 65, "r": 25, "t": 70, "b": 55},
        legend={"orientation": "h", "y": 1.15, "x": 0},
    )
    rows = []
    for week, row in flagged.sort_index(ascending=False).iterrows():
        rows.append({
            "week_id": week.strftime("%Y-%m-%d"),
            "week": week.strftime("%d.%m.%Y"),
            "cases": int(row["cases"]), "days": round(row["days"], 2),
            "mean": round(row["mean"], 2), "median": round(row["median"], 2),
            "mean_revenue": round(row["mean"] * EURO_PER_LUECKENTAG, 2),
            "share": round(row["largest_share"], 1),
            "largest": round(row["largest"], 2),
            "large_cases": int(row["large_cases"]),
        })
    columns = [
        {"headerName": label, "field": field, "minWidth": width, "flex": 1,
         "wrapHeaderText": True, "autoHeaderHeight": True}
        for field, label, width in [
            ("week", "Woche ab", 130), ("cases", "Neue Fälle", 120),
            ("days", "Lückentage neuer Fälle", 180),
            ("mean", "AVG Tage je Fall", 140),
            ("mean_revenue", "AVG Ertrag je Fall (€)", 165),
            ("share", "Größter Fall (%)", 150),
            ("largest", "Lückentage größter Fall", 180),
        ]
    ]
    for column in columns:
        if column["field"] == "mean_revenue":
            column["valueFormatter"] = {
                "function": "params.value == null ? '' : params.value.toLocaleString('de-DE', "
                "{minimumFractionDigits: 2, maximumFractionDigits: 2}) + ' €'"
            }
    raw_columns = [
        {"headerName": column, "field": column, "minWidth": 190, "cellDataType": False}
        for column in RAW_BESTAND_DISPLAY_COLUMNS
    ]
    if days_method == ANCHOR_YEAR_DAYS:
        raw_columns.append({"headerName": FTAG_LABEL, "field": "ftag", "minWidth": 225})
    for column in raw_columns:
        if column["field"] in {
            "/BIC/YBWRAVON", "/BIC/YBWRELAD", "/BIC/YBWRABIS", "/BIC/YBWRIPL", MSD_COLUMN,
        }:
            column["valueFormatter"] = {
                "function": "params.value == null ? '' : "
                r"String(params.value).replace(/^(\d{4})-?(\d{2})-?(\d{2})(?:T.*| .*)?$/, '$3.$2.$1')"
            }
    # The graph callback needs the grid even when no weeks are flagged.
    weekly_grid = make_grid("forecast-severity-grid", rows, columns, auto_height=True,
                            get_row_id="params.data.week_id")
    del weekly_grid.columnSize
    if not rows:
        weekly_grid.style = {**weekly_grid.style, "display": "none"}
    return html.Div([
        dcc.Store(id="forecast-anomaly-context", data={"year": year, "sachverhalt": sachverhalt,
                        "exclude_followup_reasons": exclude_followup_reasons, "result_code": result_code, "days_method": days_method}),
        html.Div(f"Ankerjahr: {year} · Sachverhalt: {sachverhalt}", className="severity-selection"),
        html.P(
            "Die Linie zeigt, wie viele zusätzliche Lückentage die neuen Fälle je Woche "
            "mitgebracht haben. Orange Punkte markieren außergewöhnlich hohe Wochensummen. "
            "Die Tabelle zeigt die betroffenen Wochen und den Beitrag des größten Falls.",
            className="severity-description",
        ),
        dcc.Graph(id="forecast-severity-graph", figure=fig,
                  config={"displaylogo": False, "displayModeBar": "hover"}),
        html.Details([
            html.Summary("Wie werden die orangefarbenen Punkte bestimmt?"),
            html.P(
                "Verglichen werden die Wochensummen im angezeigten tatsächlichen Zeitraum. "
                "Bei mindestens 4 abgeschlossenen Wochen gilt: oberes Quartil plus "
                "3 Quartilsabstände. Nur Wochensummen über diesem Grenzwert werden markiert. "
                "Die letzte möglicherweise unvollständige Woche bleibt ohne Markierung. "
                "Ein einzelner großer Fall allein löst keine Wochenmarkierung aus."

            ),
        ], style={"marginBottom": "12px"}),
        weekly_grid,
        None if rows else html.Div("Keine auffälligen Wochen nach dieser Regel."),
        html.Details([
            html.Summary("Bestand DSO", style={"cursor": "pointer", "marginTop": "16px"}),
            html.Div(id="forecast-anomaly-raw-message", role="status", style={"margin": "10px 0"}),
            make_grid(
                "forecast-anomaly-raw-grid", [], raw_columns,
            ),
        ], id="forecast-anomaly-raw-details", open=False),
    ], className="severity-panel")
