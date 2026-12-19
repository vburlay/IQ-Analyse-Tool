from datetime import date
import json

import pandas as pd
import dash_ag_grid as dag
import plotly.graph_objects as go
from dash import html, dcc

from pack.data_access import FTAG_LABEL
from pack.config import ANALYSIS_START_YEAR, RAW_BESTAND_DISPLAY_COLUMNS
from pack.ui.styles import *
from pack.ui.ipl_comparison import ipl_comparison_panel
from pack.ui.components import (
    kpi_card,
    make_grid,
)

from pack.services.monitoring_service import (
    DSO_PAGE_SIZE,
    DSO_PAGE_SIZES,
    RESULT_LABELS,
    get_monitoring_kpis,
    get_monitoring_grid_data,
    get_monitoring_chart_data,
)


def build_monitoring_main_fig(
    year: int | None = None,
    date_basis: str = "elad",
    *,
    anchor_cases: pd.DataFrame | None = None,
):
    plot_df = get_monitoring_chart_data(year=year, date_basis=date_basis, anchor_cases=anchor_cases)

    fig = go.Figure()
    if plot_df.empty:
        return fig

    if date_basis == "ipl":
        fig.add_scatter(
            x=plot_df["x"], y=plot_df["DATENSAETZE"], mode="lines+markers",
            name="Datensätze je IPL", line={"width": 3}, marker={"size": 8},
            customdata=list(zip(plot_df["x"].dt.strftime("%d.%m.%Y"), plot_df["ERGEBNISSE"])),
            hoverinfo="none",
        )
    else:
        dates = pd.to_datetime(plot_df["x"])
        week_start = dates.dt.to_period("W-SUN").dt.start_time
        plot_df = plot_df.assign(week_start=week_start).set_index("week_start").reindex(
            pd.date_range(week_start.min(), week_start.max(), freq="W-MON")
        )
        week_start = pd.Series(plot_df.index, index=plot_df.index)
        selected_year = int(year) if year is not None else date.today().year
        period_start = week_start
        period_end = week_start + pd.Timedelta(days=6)
        if date_basis == "elad":
            period_start = period_start.clip(lower=pd.Timestamp(selected_year, 1, 1))
            period_end = period_end.clip(upper=pd.Timestamp(selected_year, 12, 31))
        fig.add_scatter(
            x=week_start + pd.Timedelta(days=3), y=plot_df["TAGEN"],
            mode="lines+markers", connectgaps=False,
            line={"color": ACCENT, "width": 2.5},
            marker={"color": ACCENT, "size": 6}, name="Lückentage je Woche",
            customdata=list(zip(
                period_start.dt.strftime("%d.%m.%Y"),
                period_end.dt.strftime("%d.%m.%Y"),
                plot_df["ERGEBNISSE"].fillna("{}"),
                [date_basis] * len(plot_df),
            )),
            hoverinfo="none",
        )

    fig.update_layout(
        template="plotly_white",
        height=520,
        font=dict(size=20),
        plot_bgcolor=BG_COLOR,
        paper_bgcolor=BG_COLOR,
        margin=dict(t=60, b=60, l=80, r=50),
        showlegend=False,
        legend=dict(
            orientation="h",
            x=1,
            xanchor="right",
            y=1.08,
            yanchor="bottom",
        ),
    )

    fig.update_yaxes(
        title_text=(
            "Datensätze je IPL"
            if date_basis == "ipl"
            else "Lückentage je Woche"
        ),
        title_font=dict(size=20),
        tickfont=dict(size=15),
        showgrid=True,
        gridcolor="rgba(44, 62, 80, 0.12)",
        zeroline=False,
    )
    fig.update_xaxes(
        title_text="IPL-Datum" if date_basis == "ipl" else "Woche der ersten Ladung",
        title_font=dict(size=20),
        tickfont=dict(size=15),
        tickangle=-35,
        tickformat="%Y-%m",
    )

    return fig


RESULT_PIE_COLORS = ("#386cb0", "#148171", "#64852a", "#ba553e", "#8658a6",
                     "#aa671d", "#52758a", "#aa4675", "#737981")


def ipl_result_tooltip(point):
    data = point["customdata"]
    if len(data) == 2:
        ipl, raw_counts = data
        period, unit = f"IPL {ipl}", "Datensätze"
    else:
        start, end, raw_counts, _ = data
        period, unit = f"{start} – {end}", "Lückentage"
    counts = json.loads(raw_counts)
    total = sum(counts.values())
    categories = [(label, counts.get(code, 0), color)
                  for (code, label), color in zip(RESULT_LABELS.items(), RESULT_PIE_COLORS)]
    unassigned = sum(count for code, count in counts.items() if code not in RESULT_LABELS)
    categories.append(("Ohne Zuordnung", unassigned, RESULT_PIE_COLORS[-1]))

    stops = []
    legend = []
    cumulative = 0
    for label, count, color in categories:
        if not count:
            continue
        start = cumulative / total * 100
        cumulative += count
        stops.append(f"{color} {start:.8f}% {cumulative / total * 100:.8f}%")
        detail = f"{count:,} · {count / total:.1%}".translate(str.maketrans(",.", ".,"))
        legend.append(html.Li([
            html.Span(className="monitoring-ipl-swatch", style={"backgroundColor": color}, **{"aria-hidden": "true"}),
            html.Span(label),
            html.Strong(detail),
        ]))
    if not stops:
        return html.Strong(f"{period} · 0 {unit}")
    formatted_total = f"{total:,}".replace(",", ".")
    return html.Div([
        html.Strong(f"{period} · {formatted_total} {unit}"),
        html.Div([
            html.Div(className="monitoring-ipl-pie",
                     style={"background": f"conic-gradient({', '.join(stops)})"}, **{"aria-hidden": "true"}),
            html.Ul(legend, className="monitoring-ipl-legend"),
        ], className="monitoring-ipl-breakdown"),
    ], className="monitoring-ipl-tooltip")


def monitoring_chart_labels(year, date_basis):
    if date_basis == "ipl":
        return (
            "Geladene Datensätze je IPL",
            "Jeder Punkt zeigt die Anzahl geladener Datensätze mit diesem IPL-Datum.",
        )
    if date_basis == "anchor":
        selected_year = int(year) if year is not None else date.today().year
        return (
            f"Berechnete Lückentage im Ankerjahr {selected_year}",
            "Je Datensatz zählen die Kalendertage des Ankerzeitraums im gewählten Jahr. "
            "Gruppierung nach Woche der ersten Ladung.",
        )
    selected_year = int(year) if year is not None else date.today().year
    return (
        f"Berechnete Lückentage im Jahr {selected_year} nach Woche der ersten Ladung",
        "Je Datensatz zählen die Kalendertage des Ankerzeitraums im gewählten Jahr. "
        "Wochen ohne Datensätze erscheinen als Lücken in der Linie.",
    )


def monitoring_heading(stand):
    return [html.Span("Potential und Ertrag"), html.Span(f"({stand})", role="status")]


def render_monitoring_tab():
    year_options = [{"label": str(year), "value": year}
                    for year in range(date.today().year, ANALYSIS_START_YEAR - 1, -1)]
    sv_options = [{"label": sv, "value": sv} for sv in
                  ("000", "004", "005", "01a", "01b", "01c", "04a", "04b", "04c", "all")]
    date_basis = "elad"

    monitoring_rows, monitoring_cols = get_monitoring_grid_data(
        date.today().year, date_basis
    )
    kpi = get_monitoring_kpis(date.today().year, date_basis, rows=monitoring_rows)
    chart_title, chart_description = monitoring_chart_labels(date.today().year, date_basis)

    risk_grid = make_grid(
        "monitoring-risk-grid", monitoring_rows, monitoring_cols, auto_height=True,
        get_row_id="params.data.SV",
    )
    risk_grid.columnSize = "responsiveSizeToFit"

    return html.Div(
        [
            html.Div(
                [
                    html.Div(
                        [
                            html.Div(
                                "Anmeldung bei SAP HANA (RBP)",
                                className="hana-login-title",
                            ),
                            dcc.Input(
                                id="hana-username",
                                type="text",
                                placeholder="Benutzername",
                                autoComplete="username",
                                className="hana-login-input",
                            ),
                            dcc.Input(
                                id="hana-password",
                                type="password",
                                placeholder="Passwort",
                                autoComplete="current-password",
                                className="hana-login-input",
                            ),
                            html.Button(
                                "Anmelden und aktualisieren",
                                id="refresh-data-btn",
                                n_clicks=0,
                                style=REFRESH_BUTTON_STYLE,
                            ),
                            html.Div(
                                id="hana-login-message",
                                className="hana-login-message",
                                role="status",
                            ),
                        ],
                        className="monitoring-toolbar-login",
                    ),
                    html.Div(
                        [
                            dcc.RadioItems(
                                id="monitoring-date-basis",
                                options=[
                                    {"label": "Erstes Ladedatum", "value": "elad"},
                                    {"label": "IPL", "value": "ipl"},
                                    {"label": "Ankerjahr", "value": "anchor"},
                                ],
                                value="elad",
                                inline=True,
                                labelStyle={"marginRight": "16px", "cursor": "pointer"},
                                style={
                                    "whiteSpace": "nowrap",
                                    "fontSize": "16px",
                                    "color": TEXT,
                                    "minHeight": "34px",
                                    "boxSizing": "border-box",
                                    "padding": "0 14px",
                                    "display": "flex",
                                    "flexWrap": "wrap",
                                    "alignItems": "center",
                                    "background": "white",
                                    "border": "1px solid #8893b2",
                                    "borderRadius": "8px",
                                },
                            ),
                            dcc.Dropdown(
                                id="monitoring-year-filter",
                                className="monitoring-year-dropdown",
                                options=year_options,
                                value=date.today().year,
                                placeholder="Ankerjahr",
                                clearable=False,
                                style={"width": "180px", "height": "34px"},
                            ),
                        ],
                        className="monitoring-toolbar-filters",
                    ),
                ],
                className="monitoring-toolbar",
            ),
            html.Div(
                [
                    kpi_card(
                        "Potential",
                        kpi["potential"],
                        value_id="monitoring-kpi-potential",
                    ),
                    kpi_card(
                        "Ertrag",
                        kpi["ertrag"],
                        value_id="monitoring-kpi-ertrag",
                    ),
                    kpi_card(
                        "Ertragsanteil",
                        kpi["ertragsanteil"],
                        value_id="monitoring-kpi-ertragsanteil",
                    ),
                    kpi_card(
                        "Ertragswert (11 € je Lückentag)",
                        kpi["euro_pro_tag"],
                        value_id="monitoring-kpi-euro-pro-tag",
                    ),
                    kpi_card(
                        "Erwartete Lückentage",
                        kpi["potential_ertragsanteil"],
                        value_id="monitoring-kpi-potential-ertragsanteil",
                    ),
                ],
                style=KPI_CONTAINER_STYLE,
            ),
            dcc.Tabs(
                id="monitoring-view",
                value="graphs",
                children=[
                    dcc.Tab(label="Grafiken", value="graphs"),
                    dcc.Tab(label="Kreuztabelle", value="table"),
                ],
                style=SECTION_STYLE,
            ),
            html.Div([
                html.Div(chart_title, id="monitoring-chart-title", style={**SUBTITLE_STYLE, "marginBottom": 0}),
                html.Div("Kreuztabelle", id="monitoring-table-title", hidden=True,
                         style={**SUBTITLE_STYLE, "marginBottom": 0}),
                html.Div(ipl_comparison_panel(year_options, sv_options), id="monitoring-ipl-actions", hidden=True),
            ], className="monitoring-view-heading", style={**SECTION_STYLE, "marginBottom": "12px"}),
            html.Div(
                [
                    html.Div(
                        chart_description,
                        id="monitoring-chart-description",
                        style={
                            "fontSize": "15px",
                            "color": TEXT_MUTED,
                            "marginBottom": "10px",
                        },
                    ),
                    html.Div(
                        html.Div([
                            dcc.Graph(
                                id="monitoring-main-graph",
                                clear_on_unhover=True,
                                figure=build_monitoring_main_fig(
                                    year=date.today().year,
                                    date_basis=date_basis,
                                ),
                            ),
                            dcc.Tooltip(id="monitoring-ipl-tooltip", direction="bottom"),
                        ], style={"position": "relative"}),
                        style=CHART_CARD_STYLE,
                    ),
                ],
                id="monitoring-graphs-panel",
                style=SECTION_STYLE,
            ),
            html.Div(
                [
                    html.Div(
                        risk_grid,
                        style=CHART_CARD_STYLE,
                    ),
                    dcc.Store(id="monitoring-dso-selection"),
                    html.Details([
                        html.Summary("Bestand DSO", style={"cursor": "pointer"}),
                        html.Div(id="monitoring-dso-message", role="status",
                                 children="Wählen Sie einen Ergebnisschlüssel zu einem Sachverhalt."),
                        html.Div([
                            dag.AgGrid(
                                id="monitoring-dso-grid", rowData=[],
                                columnDefs=[
                                    {"headerName": FTAG_LABEL, "field": "ftag", "width": 235},
                                    *({"headerName": column, "field": column, "width": 190}
                                      for column in RAW_BESTAND_DISPLAY_COLUMNS),
                                ],
                                defaultColDef={"resizable": True, "sortable": False, "filter": "agTextColumnFilter",
                                               "floatingFilter": True, "cellDataType": False},
                                style={"height": "420px", "marginTop": "12px"},
                                className="ag-theme-alpine monitoring-dso-grid",
                            ),
                            html.Div([
                                html.Span(id="monitoring-dso-total", className="monitoring-dso-total"),
                                html.Div([
                                    html.Label("Zeilen pro Seite", htmlFor="monitoring-dso-size"),
                                    dcc.Dropdown(id="monitoring-dso-size", options=list(DSO_PAGE_SIZES),
                                                 value=DSO_PAGE_SIZE, clearable=False, searchable=False,
                                                 style={"width": "74px"}),
                                    html.Span(id="monitoring-dso-range", role="status"),
                                    html.Button("⏮", id="monitoring-dso-first", disabled=True,
                                                title="Erste Seite", **{"aria-label": "Erste Seite"}),
                                    html.Button("‹", id="monitoring-dso-prev", disabled=True,
                                                title="Vorherige Seite", **{"aria-label": "Vorherige Seite"}),
                                    html.Span(id="monitoring-dso-page"),
                                    html.Button("›", id="monitoring-dso-next", disabled=True,
                                                title="Nächste Seite", **{"aria-label": "Nächste Seite"}),
                                    html.Button("⏭", id="monitoring-dso-last", disabled=True,
                                                title="Letzte Seite", **{"aria-label": "Letzte Seite"}),
                                ], className="monitoring-dso-pager"),
                            ], className="monitoring-dso-footer"),
                        ], id="monitoring-dso-content", hidden=True),
                    ], id="monitoring-dso-details", open=False, className="monitoring-bestand-dso"),
                ],
                id="monitoring-table-panel",
                hidden=True,
                style=SECTION_STYLE,
            ),
            html.Div(
                [
                    html.Div(
                        [
                            html.Div(
                                [
                                    html.Div("Datenverwaltung", className="data-management-title"),
                                    html.Div(
                                        "Entfernt ausschließlich die lokal gespeicherten DuckDB-Daten.",
                                        className="data-management-description",
                                    ),
                                ]
                            ),
                            html.Button(
                                "DuckDB leeren",
                                id="clear-local-data-btn",
                                n_clicks=0,
                                className="danger-outline-button",
                            ),
                        ],
                        className="data-management-row",
                    ),
                ],
                style=SECTION_STYLE,
            ),
        ],
        style=PAGE_STYLE,
    )
