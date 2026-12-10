import logging
from collections import defaultdict
from typing import Optional
from uuid import uuid4

import duckdb
import pandas as pd
import plotly.graph_objects as go
from dash import html, dcc

from pack.data_access import load_forecast_actual_totals
from pack.forecast_runs import ALL_ANCHOR_YEARS, load_forecast_runs
from pack.config import ANALYSIS_START_YEAR, RAW_BESTAND_DISPLAY_COLUMNS
from pack.ui.styles import *
from pack.ui.forecast_checks import forecast_check_panel
from pack.ui.components import (
    section_title,
    make_grid,
)

from pack.services.forecast_service import (
    calculate_stichtag_forecast,
    prepare_anchor_forecast_plot_dataset,
)


CURRENT_RUN_MESSAGE = " (Die gelb markierte Zeile gehört zur Prognose in den Diagrammen.)"


def forecast_detail_grid_data(runs, current_run_id=None):
    def format_number(value):
        return f"{value:,}".replace(",", ".")

    def format_euro(value):
        return f"{value:,.2f}".translate(str.maketrans(",.", ".,")) + " €"

    def interval(lower, upper, format_value):
        if lower is None or upper is None:
            return "—"
        return f"{format_value(lower)} – {format_value(upper)}"

    rows = [
        {
            "run_id": run.run_id,
            "is_current": run.run_id == current_run_id,
            "BerechnetAm": run.created_at.isoformat(sep=" ", timespec="seconds"),
            "Datenstand": run.data_cutoff.strftime("%d.%m.%Y"),
            "Stichtag": run.stichtag.strftime("%d.%m.%Y"),
            "Ankerjahr": "all" if run.ankerjahr == ALL_ANCHOR_YEARS else str(run.ankerjahr),
            "Sachverhalt": run.sachverhalt,
            "Intervallniveau": f"{run.interval_level:.0%}",
            "FaelleAktuell": format_number(run.cases_actual),
            "FaelleNochErwartet": format_number(run.cases_expected),
            "FaellePrognose": format_number(run.cases_forecast),
            "FaelleIntervall": interval(run.cases_lower, run.cases_upper, format_number),
            "LueckentageAktuell": format_number(run.days_actual),
            "LueckentageNochErwartet": format_number(run.days_expected),
            "LueckentagePrognose": format_number(run.days_forecast),
            "LueckentageIntervall": interval(run.days_lower, run.days_upper, format_number),
            "ErtragAktuell": format_euro(run.revenue_actual),
            "ErtragNochErwartet": format_euro(run.revenue_expected),
            "ErtragPrognose": format_euro(run.revenue_forecast),
            "Prognoseintervall": interval(run.revenue_lower, run.revenue_upper, format_euro),
        }
        for run in runs
    ]
    column_defs = [
        *[
            {"headerName": label, "field": field, "minWidth": width,
             "headerClass": "header-datenstand", "cellDataType": "text"}
            for label, field, width in (
                ("Berechnet am", "BerechnetAm", 185),
                ("Datenstand", "Datenstand", 145),
                ("Stichtag", "Stichtag", 125),
                ("Ankerjahr", "Ankerjahr", 110),
                ("Sachverhalt", "Sachverhalt", 125),
                ("Intervallniveau", "Intervallniveau", 130),
            )
        ],
            {
                "headerName": "Fälle",
                "headerClass": "header-faelle",
                "children": [
                    {"headerName": "Aktuell", "field": "FaelleAktuell", "minWidth": 125, "flex": 1, "headerClass": "header-faelle-sub"},
                    {"headerName": "Noch erwartet", "field": "FaelleNochErwartet", "minWidth": 145, "flex": 1, "headerClass": "header-faelle-sub"},
                    {"headerName": "Zum Stichtag", "field": "FaellePrognose", "minWidth": 145, "flex": 1, "headerClass": "header-faelle-sub"},
                    {"headerName": "Prognoseintervall", "field": "FaelleIntervall", "minWidth": 180, "wrapText": False, "autoHeight": False, "headerClass": "header-faelle-sub"},
                ],
            },
            {
                "headerName": "Lückentage",
                "headerClass": "header-lueckentage",
                "children": [
                    {"headerName": "Aktuell", "field": "LueckentageAktuell", "minWidth": 135, "flex": 1, "headerClass": "header-lueckentage-sub"},
                    {"headerName": "Noch erwartet", "field": "LueckentageNochErwartet", "minWidth": 155, "flex": 1, "headerClass": "header-lueckentage-sub"},
                    {"headerName": "Zum Stichtag", "field": "LueckentagePrognose", "minWidth": 155, "flex": 1, "headerClass": "header-lueckentage-sub"},
                    {"headerName": "Prognoseintervall", "field": "LueckentageIntervall", "minWidth": 205, "flex": 1, "wrapText": False, "autoHeight": False, "headerClass": "header-lueckentage-sub"},
                ],
            },
            {
                "headerName": "Ertragswert",
                "headerClass": "header-ertragswert",
                "children": [
                    {"headerName": "Aktuell (€)", "field": "ErtragAktuell", "minWidth": 155, "flex": 1, "headerClass": "header-ertragswert-sub"},
                    {"headerName": "Noch erwartet (€)", "field": "ErtragNochErwartet", "minWidth": 185, "flex": 1, "headerClass": "header-ertragswert-sub"},
                    {"headerName": "Zum Stichtag (€)", "field": "ErtragPrognose", "minWidth": 180, "flex": 1, "headerClass": "header-ertragswert-sub"},
                    {"headerName": "Prognoseintervall (€)", "field": "Prognoseintervall", "minWidth": 340, "flex": 1, "wrapText": False, "autoHeight": False, "headerClass": "header-ertragswert-sub"},
                ],
            },
    ]
    return rows, column_defs


def prepare_anchor_forecast_display_data(
    cumulative_data: pd.DataFrame,
    selected_year: int | str,
    stichtag: Optional[str] = None,
) -> tuple[pd.DataFrame, pd.Timestamp, pd.Timestamp]:
    """Limit the chart window without discarding the pre-year cumulative level."""
    data = cumulative_data.copy().sort_values("IPL_dt")
    target_date = pd.to_datetime(stichtag, errors="coerce")

    if selected_year in (None, "all"):
        start_date = data["IPL_dt"].min()
    else:
        start_date = pd.Timestamp(year=int(selected_year), month=1, day=1)

    if pd.isna(target_date):
        target_date = data["IPL_dt"].max()

    visible = data[
        (data["IPL_dt"] >= start_date) & (data["IPL_dt"] <= target_date)
    ].copy()

    earlier = data.loc[data["IPL_dt"] < start_date]
    if start_date <= target_date and not earlier.empty:
        last_earlier = earlier.iloc[-1]
        baseline = pd.DataFrame(
            {
                "IPL_dt": [start_date],
                "Kumulierte_Faelle": [last_earlier["Kumulierte_Faelle"]],
                "Kumulierte_Lueckentage": [last_earlier["Kumulierte_Lueckentage"]],
            }
        )
        visible = pd.concat([baseline, visible], ignore_index=True, sort=False)

    return visible, start_date, target_date


def forecast_week_label(week_start, *, prefix="Woche "):
    week_end = week_start + pd.Timedelta(days=6)
    start_format = "%d.%m." if week_start.year == week_end.year else "%d.%m.%Y"
    return f"{prefix}{week_start.strftime(start_format)}–{week_end:%d.%m.%Y}"


def forecast_table_week_label(value):
    week_start = pd.to_datetime(value, format="%d.%m.%Y", errors="coerce")
    return value if pd.isna(week_start) else forecast_week_label(week_start, prefix="")


def build_anchor_forecast_figures(
    df_filtered: pd.DataFrame,
    forecast_result: Optional[dict] = None,
    stichtag: Optional[str] = None,
    selected_year: int | str = "all",
):
    """Build two independent figures with the same erstes-Ladedatum range."""
    if df_filtered.empty:
        return go.Figure(), go.Figure()

    full_data = df_filtered.copy().sort_values("IPL_dt")
    data, x_start, target_date = prepare_anchor_forecast_display_data(
        full_data, selected_year, stichtag,)
    cases_fig = go.Figure()
    days_fig = go.Figure()
    last_actual_week = full_data["IPL_dt"].max()

    actual_labels = [forecast_week_label(week_start) for week_start in data["IPL_dt"]]
    if actual_labels and x_start <= target_date and full_data["IPL_dt"].lt(x_start).any():
        actual_labels[0] = f"Anfangsbestand am {x_start:%d.%m.%Y}"

    def forecast_trace(points):
        is_forecast = points["date"].gt(last_actual_week)
        return go.Scatter(
            x=points["date"], y=points["forecast"],
            mode="lines+markers", name="Prognose",
            line=dict(width=3, color="#f28e2b"),
            marker=dict(size=[6 if is_future else 0 for is_future in is_forecast]),
            hoverinfo=["x+y+name" if is_future else "skip" for is_future in is_forecast],
            xhoverformat="%d.%m.%Y", yhoverformat=".0f", legendrank=2,
        )

    cases_fig.add_trace(
        go.Scatter(
            x=data["IPL_dt"], y=data["Kumulierte_Faelle"],
            mode="lines+markers", name="Ist-Wert",
            line=dict(width=3, color="#0b6fb3"), marker=dict(size=5),
            customdata=actual_labels,
            hovertemplate="%{customdata}<br>Ist-Wert: %{y:.0f} Fälle<extra></extra>",
            zorder=2,
            legendrank=1,
        )
    )
    days_fig.add_trace(
        go.Scatter(
            x=data["IPL_dt"], y=data["Kumulierte_Lueckentage"],
            mode="lines+markers", name="Ist-Wert",
            line=dict(width=3, color="#0b6fb3"), marker=dict(size=5),
            customdata=actual_labels,
            hovertemplate="%{customdata}<br>Ist-Wert: %{y:.0f} Lückentage<extra></extra>",
            zorder=2,
            legendrank=1,
        )
    )

    if forecast_result and forecast_result.get("forecast") is not None:
        interval_level = int(forecast_result.get("intervallniveau", 80))
        case_future = forecast_result.get("case_future", pd.DataFrame())
        if not case_future.empty:
            case_future = case_future[
                (case_future["date"] >= x_start)
                & (case_future["date"] <= target_date)
            ]
            cases_fig.add_trace(
                go.Scatter(
                    x=case_future["date"], y=case_future["upper"], mode="lines",
                    line=dict(width=0), hoverinfo="skip", showlegend=False,
                )
            )
            cases_fig.add_trace(
                go.Scatter(
                    x=case_future["date"], y=case_future["lower"], mode="lines",
                    line=dict(width=0), fill="tonexty",
                    hoverinfo="skip",
                    fillcolor="rgba(242, 142, 43, 0.18)",
                    name=f"{interval_level}-%-Prognoseintervall",
                    legendrank=3,
                )
            )
            cases_fig.add_trace(forecast_trace(case_future))

        future = forecast_result.get("future", pd.DataFrame())
        if not future.empty:
            future = future[
                (future["date"] >= x_start) & (future["date"] <= target_date)
            ]
            days_fig.add_trace(
                go.Scatter(
                    x=future["date"], y=future["upper"], mode="lines",
                    line=dict(width=0), hoverinfo="skip", showlegend=False,
                )
            )
            days_fig.add_trace(
                go.Scatter(
                    x=future["date"], y=future["lower"], mode="lines",
                    line=dict(width=0), fill="tonexty",
                    hoverinfo="skip",
                    fillcolor="rgba(242, 142, 43, 0.18)",
                    name=f"{interval_level}-%-Prognoseintervall",
                    legendrank=3,
                )
            )
            days_fig.add_trace(forecast_trace(future))

    x_end = target_date
    figures = (
        (cases_fig, "Kumulierte Fallzahl", "Kumulierte eindeutige Fälle"),
        (
            days_fig,
            "Kumulierte Lückentage",
            "Kumulierte Lückentage",
        ),
    )
    for figure, title, y_title in figures:
        if pd.notna(target_date):
            figure.add_vline(
                x=target_date.timestamp() * 1000,
                line_dash="dot",
                line_color="#6b7785",
                annotation=None,
            )
            figure.add_annotation(
                x=target_date,
                y=0.5,
                xref="x",
                yref="paper",
                text="Stichtag",
                showarrow=False,
                textangle=-90,
                xanchor="center",
                yanchor="middle",
                xshift=-14,
                font=dict(size=15, color=TEXT),
            )
        figure.update_xaxes(
            title_text="Erstes Ladedatum", tickformat="%Y-%m", tickangle=-35,
            range=[x_start, x_end],
        )
        figure.update_yaxes(title_text=y_title, domain=[0.0, 0.82])
        figure.update_layout(
            title=dict(text=title, x=0.5, xanchor="center", y=0.97, yanchor="top"),
            height=540,
            plot_bgcolor=BG_COLOR,
            paper_bgcolor=BG_COLOR,
            font=dict(size=14),
            margin=dict(t=35, b=70, l=75, r=25),
            legend=dict(
                orientation="h", x=0.5, xanchor="center", y=0.89, yanchor="middle",
            ),
        )
    return cases_fig, days_fig


def anchor_graph_components(df_filtered, forecast_result, stichtag, selected_year):
    cases_fig, days_fig = build_anchor_forecast_figures(
        df_filtered, forecast_result, stichtag, selected_year,
    )
    return [
        html.Div(
            dcc.Graph(
                id="forecast-cases-graph", figure=cases_fig,
                config={"displayModeBar": "hover", "displaylogo": False},
            ),
            style={"flex": "1 1 520px", "minWidth": "0"},
        ),
        html.Div(
            dcc.Graph(
                id="forecast-days-graph", figure=days_fig,
                config={"displayModeBar": "hover", "displaylogo": False},
            ),
            style={"flex": "1 1 520px", "minWidth": "0"},
        ),
    ]


def forecast_values_data(dataset, result, target, year, sachverhalt, calculated_at):
    rows = []
    context = {"year": year, "sv": sachverhalt, "rows": rows}
    if dataset.empty:
        return context
    visible, start, end = prepare_anchor_forecast_display_data(dataset, year, target)
    for point in visible.to_dict("records"):
        day = point["IPL_dt"]
        if pd.isna(point["FAELLE"]):
            first_visible_week = start + pd.Timedelta(days=(-start.weekday()) % 7)
            rows.append({
                "id": "baseline", "week": "Anfangsbestand", "status": "Ist", "calculated": "—",
                "cases": None, "days": None, "total_cases": float(point["Kumulierte_Faelle"]),
                "total_days": float(point["Kumulierte_Lueckentage"]),
                "start": None, "end": first_visible_week.date().isoformat(), "target": day.strftime("%d.%m.%Y"),
            })
            continue
        rows.append({
            "id": f"ist-{day.date()}", "week": day.strftime("%d.%m.%Y"),
            "status": "Ist", "calculated": "—", "cases": float(point["FAELLE"]),
            "days": float(point["TAGEN"]), "total_cases": float(point["Kumulierte_Faelle"]),
            "total_days": float(point["Kumulierte_Lueckentage"]),
            "start": day.date().isoformat(), "end": (day + pd.Timedelta(days=7)).date().isoformat(),
            "target": day.strftime("%d.%m.%Y"),
        })
    if not result or result.get("forecast") is None:
        return context
    cases = result.get("case_future", pd.DataFrame())
    days = result.get("future", pd.DataFrame())
    if cases.empty or days.empty:
        return context
    future = cases[["date", "forecast"]].merge(days[["date", "forecast"]], on="date", suffixes=("_cases", "_days"))
    future = future.sort_values("date")
    future[["cases", "days"]] = future[["forecast_cases", "forecast_days"]].diff()
    for point in future.dropna(subset=["cases", "days"]).itertuples(index=False):
        if not start <= point.date <= end:
            continue
        week = point.date.to_period("W-SUN").start_time
        rows.append({
            "id": f"prognose-{point.date.date()}", "week": week.strftime("%d.%m.%Y"),
            "status": "Prognose", "calculated": calculated_at.strftime("%d.%m.%Y %H:%M:%S"),
            "cases": point.cases, "days": point.days, "total_cases": point.forecast_cases,
            "total_days": point.forecast_days, "target": point.date.strftime("%d.%m.%Y"),
        })
    return context


def _forecast_value_differences(row, totals):
    if totals is None:
        return {}
    fields = ("total_cases", "total_days") if row["start"] is None else ("cases", "days")

    def format_value(value, *, signed=False):
        pattern = "+,.3f" if signed else ",.3f"
        return format(value, pattern).rstrip("0").rstrip(".").translate(str.maketrans(",.", ".,"))

    differences = {}
    for field, current in zip(fields, totals):
        saved = row.get(field)
        if pd.notna(saved) and pd.notna(current) and abs(current - saved) > 0.001:
            differences[field] = (
                f"Gespeichert: {format_value(saved)} · Aktuell: {format_value(current)}"
                f" · Δ {format_value(current - saved, signed=True)}"
            )
    return differences


def forecast_value_history_rows(history, current_run_id=None):
    rows = []
    for run_id, created_at, snapshot in history:
        year = snapshot["year"]
        sachverhalt = snapshot["sv"]
        exclude_reasons = snapshot.get("exclude_followup_reasons", False)
        for row in snapshot["rows"]:
            rows.append({
                **row,
                "week_label": forecast_table_week_label(row.get("week")),
                "id": row["id"] if run_id == current_run_id else f"{run_id}:{row['id']}",
                "year": str(year),
                "sv": sachverhalt,
                "calculated": created_at.strftime("%d.%m.%Y %H:%M:%S"),
                "archived": run_id != current_run_id,
                "origin": "Aktuell" if run_id == current_run_id else "Historie",
                "exclude_followup_reasons": exclude_reasons,
            })
    return rows


def forecast_value_difference_updates(rows):
    by_cohort = defaultdict(list)
    for row in rows:
        if row["status"] == "Ist" and "start" in row and "end" in row:
            by_cohort[row["year"], row["sv"], row["exclude_followup_reasons"]].append(row)

    updates = []
    for (year, sachverhalt, exclude_reasons), cohort_rows in by_cohort.items():
        periods = {(row["start"], row["end"]) for row in cohort_rows}
        try:
            actual = load_forecast_actual_totals(
                periods, year, sachverhalt, exclude_followup_reasons=exclude_reasons,
            )
        except (duckdb.Error, ValueError, KeyError):
            logging.exception("Bestand DSO totals could not be calculated for %s / %s", year, sachverhalt)
            continue
        for row in cohort_rows:
            differences = _forecast_value_differences(row, actual.get((row["start"], row["end"])))
            if differences:
                updates.append({**row, "actual_differences": differences})
    return updates


def forecast_evidence_grid():
    raw_grid = make_grid("forecast-values-dso-grid", [], [
        {"headerName": field, "field": field, "minWidth": 190,
         "headerClass": "header-faelle-sub",
         "cellDataType": False, "filter": "agTextColumnFilter", "floatingFilter": True, "sortable": False,
         "filterParams": {"debounceMs": 350}}
        for field in RAW_BESTAND_DISPLAY_COLUMNS
    ])
    del raw_grid.rowData
    raw_grid.rowModelType = "infinite"
    raw_grid.dashGridOptions.update(
        pagination=True, paginationPageSize=25, paginationPageSizeSelector=[25, 50, 100],
        cacheBlockSize=100, maxBlocksInCache=4, maxConcurrentDatasourceRequests=1,
    )
    return raw_grid


def forecast_values_panel(saved_history=()):
    identity_columns = [
        {"headerName": label, "field": field, "minWidth": width, "headerClass": "header-datenstand",
         **({"comparator": {"function": "compareForecastDates"}} if field in ("week", "calculated") else {}),
         **({
             "tooltipField": "target", "sort": "asc", "sortIndex": 1,
             "valueFormatter": {"function": "params.data ? params.data.week_label : params.value"},
         } if field == "week" else {}),
         **({"sort": "desc", "sortIndex": 0} if field == "calculated" else {})}
        for field, label, width in (
            ("week", "Woche", 250), ("calculated", "Berechnet am", 170), ("status", "Status", 100),
            ("year", "Ankerjahr", 110), ("sv", "Sachverhalt", 125), ("origin", "Quelle", 145),
        )
    ]
    column_defs = [
        *identity_columns,
        *[
            {
                "headerName": group, "headerClass": header_class,
                "children": [
                    {"headerName": label, "field": field, "minWidth": 145, "flex": 1,
                     "wrapHeaderText": True, "autoHeaderHeight": True,
                     "headerClass": f"{header_class}-sub", "type": "numericColumn",
                     "cellClassRules": {"forecast-actual-difference": "forecastHasActualDifference(params)"},
                     "tooltipValueGetter": {"function": "forecastActualDifferenceTooltip(params)"},
                     "valueFormatter": {"function":
                         "params.value == null ? '—' : params.value.toLocaleString("
                         "'de-DE', {maximumFractionDigits: 0})"}}
                    for label, field in ((f"Neue {unit}", weekly), (f"{unit} insgesamt", total))
                ],
            }
            for group, unit, header_class, weekly, total in (
                ("Fälle", "Fälle", "header-faelle", "cases", "total_cases"),
                ("Lückentage", "Tage", "header-lueckentage", "days", "total_days"),
            )
        ],
    ]
    values_grid = make_grid(
        "forecast-values-grid", forecast_value_history_rows(saved_history), column_defs,
        get_row_id="params.data.id",
    )
    values_grid.dashGridOptions.update(
        paginationPageSize=25, paginationPageSizeSelector=[10, 25, 50, 100], suppressRowHoverHighlight=True,
    )
    note_style = {"fontSize": "13px", "color": TEXT_MUTED, "margin": "0 0 10px"}
    return html.Div([
        html.P(
            "Nach Berechnungszeitpunkt und Woche sortiert. Werte werden auf ganze Fälle und Tage gerundet angezeigt.",
            style=note_style,
        ),
        html.P(
            "Abweichungen werden mit dem Bestand DSO abgeglichen …",
            id="forecast-values-check-status", role="status", hidden=True,
            style={**note_style, "color": "#a65b5b"},
        ),
        html.Div(values_grid, style=CHART_CARD_STYLE),
        dcc.Store(id="forecast-values-selection"),
        html.Details([
            html.Summary("Bestand DSO"),
            html.Div([
                html.Div(id="forecast-values-dso-message", role="status"),
                html.Div(id="forecast-values-dso-anchor"),
            ], id="forecast-values-dso-content", hidden=True, style=CHART_CARD_STYLE),
        ], id="forecast-values-dso-details", open=False, className="monitoring-bestand-dso"),
    ], id="forecast-values-panel", style={**SECTION_STYLE, "display": "none"})


def render_forecast_tab():
    default_sachverhalt = "000"
    default_year = pd.Timestamp.today().year
    df_init = prepare_anchor_forecast_plot_dataset(
        default_sachverhalt, default_year,
    )
    last_date = pd.to_datetime(df_init.get("IPL"), errors="coerce").max() if not df_init.empty else pd.Timestamp.today()
    stichtag_default = (
        pd.Timestamp(year=pd.Timestamp.today().year + 1, month=2, day=1)
        + pd.offsets.MonthEnd(0)
    ).date()
    stichtag_max = (pd.Timestamp(stichtag_default) + pd.Timedelta(days=365)).date()
    initial_result = calculate_stichtag_forecast(
        default_sachverhalt,
        str(stichtag_default),
        80,
        default_year,
        dataset=df_init,
    )
    scope = {"year": default_year, "sv": default_sachverhalt, "stichtag": str(stichtag_default), "interval": 80}
    detail_rows, detail_cols = forecast_detail_grid_data(load_forecast_runs())

    page = html.Div(
        [
            dcc.Store(id="forecast-form-id", data=str(uuid4())),
            dcc.Store(id="forecast-applied-scope", data=scope),
            html.Div(
                [
                    html.Div(
                        [
                            html.Label("Stichtag", style={"fontWeight": "bold", "color": TEXT}),
                            dcc.DatePickerSingle(
                                id="forecast-stichtag", date=stichtag_default,
                                min_date_allowed=(last_date + pd.Timedelta(days=1)).date(),
                                max_date_allowed=stichtag_max,
                                display_format="DD.MM.YYYY",
                            ),
                        ],
                        style={**CONTROL_CARD_STYLE, "flex": "1", "minWidth": "220px"},
                    ),
                    html.Div(
                        [
                            html.Label("Intervallniveau", style={"fontWeight": "bold", "color": TEXT}),
                            dcc.Dropdown(
                                id="forecast-intervallniveau",
                                options=[{"label": f"{value} %", "value": value} for value in (80, 90, 95)],
                                value=80, clearable=False,
                            ),
                        ],
                        style={**CONTROL_CARD_STYLE, "flex": "1", "minWidth": "180px"},
                    ),
                    html.Div(
                        [
                            html.Label("Sachverhalt", style={"fontWeight": "bold", "color": TEXT}),
                            dcc.Dropdown(
                                id="forecast-sachverhalt",
                                options=[
                                    {"label": value, "value": value}
                                    for value in [
                                        "000",
                                        "004",
                                        "005",
                                        "01a",
                                        "01b",
                                        "01c",
                                        "04a",
                                        "04b",
                                        "04c",
                                        "all",
                                    ]
                                ],
                                value=default_sachverhalt,
                                placeholder="Sachverhalt auswählen",
                                clearable=False,
                            ),
                        ],
                        style={**CONTROL_CARD_STYLE, "flex": "1", "minWidth": "200px"},
                    ),
                    html.Div(
                        [
                            html.Label(
                                "Ankerjahr",
                                style={"fontWeight": "bold", "color": TEXT},
                            ),
                            dcc.Dropdown(
                                id="forecast-year-filter",
                                options=[
                                    *[
                                        {"label": str(year), "value": year}
                                        for year in range(default_year, ANALYSIS_START_YEAR - 1, -1)
                                    ],
                                    {"label": f"Alle ab {ANALYSIS_START_YEAR}", "value": "all"},
                                ],
                                value=default_year,
                                clearable=False,
                            ),
                        ],
                        style={**CONTROL_CARD_STYLE, "flex": "1", "minWidth": "160px"},
                    ),
                    html.Div(
                        [
                            html.Button(
                                "Prognose berechnen", id="forecast-calculate-btn", n_clicks=0,
                                style={**REFRESH_BUTTON_STYLE, "height": "42px", "fontSize": "15px"},
                            ),
                        ],
                        style={"display": "flex", "alignItems": "center"},
                    ),
                ],
                style=CONTROL_ROW_STYLE,
            ),
            html.Div(id="forecast-calculation-message", role="alert"),

            html.Div(
                [
                    html.Div(
                        "Eindeutige Fälle, deren Ankerzeitraum das ausgewählte Jahr überschneidet. "
                        "Die Zeitachse zeigt das erste Ladedatum. Illustrative Prognose auf Basis "
                        "der lokal gespeicherten Daten.",
                        id="forecast-section-description",
                        style={
                            "fontSize": "15px",
                            "color": TEXT_MUTED,
                            "marginBottom": "10px",
                        },
                    ),
                    html.Div(
                        anchor_graph_components(
                            df_init, initial_result, str(stichtag_default), default_year,
                        ),
                        id="graph-forecast-container",
                        style={
                            **CHART_CARD_STYLE,
                            "display": "flex",
                            "gap": "14px",
                            "flexWrap": "wrap",
                        },
                    ),
                ],
                style=SECTION_STYLE,
            ),

            html.Details(
                [
                    html.Summary(
                        "Neue Fälle mit auffälligen Lückentagen",
                        style={**SUBTITLE_STYLE, "fontSize": "18px", "cursor": "pointer"},
                    ),
                    html.Div(id="forecast-severity-content", style=CHART_CARD_STYLE),
                ],
                id="forecast-severity-details",
                open=False,
                style=SECTION_STYLE,
            ),

            html.Div(
                [
                    html.Div(
                        [
                            "Prognosehistorie",
                            html.Em(
                                id="current-forecast-note",
                                role="status",
                                style={"fontSize": "0.8em", "fontWeight": "normal"},
                            ),
                        ],
                        style=SUBTITLE_STYLE,
                    ),
                    html.Div(
                        make_grid(
                            "forecast-detail-grid",
                            detail_rows,
                            detail_cols,
                            row_class_rules={"forecast-current-run": "params.data && params.data.is_current"},
                            get_row_id="params.data.run_id",
                        ),
                        style=CHART_CARD_STYLE,
                    ),
                ],
                style=SECTION_STYLE,
            ),
        ],
        style=PAGE_STYLE,
    )
    tab_style = {"borderRadius": "10px 10px 0 0"}
    page.children[-3:] = [
        dcc.Tabs(id="forecast-view", value="graphs", children=[
            dcc.Tab(label="Grafiken", value="graphs", style=tab_style, selected_style=tab_style),
            dcc.Tab(label="Werte & Nachweis", value="values", style=tab_style, selected_style=tab_style),
            dcc.Tab(label="Prognoseabgleich", value="checks", style=tab_style, selected_style=tab_style),
        ], style=SECTION_STYLE),
        html.H3(
            f"Prognose für Fälle mit Bezug zum Ankerjahr {default_year}",
            id="forecast-section-title", style={**SUBTITLE_STYLE, **SECTION_STYLE},
        ),
        html.Div(page.children[-3:], id="forecast-graphs-panel"),
        forecast_values_panel(),
        html.Div(
            forecast_check_panel(), id="forecast-check-panel",
            style={**SECTION_STYLE, "display": "none"},
        ),
    ]
    return page
