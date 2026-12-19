"""On-demand IPL comparison and case evidence from the current SAP delivery."""

from datetime import date
import json
import logging

from dash import Input, Output, State, ctx, dcc, html, no_update
import plotly.graph_objects as go

from pack.data_access import FTAG_LABEL
from pack.config import RAW_BESTAND_DISPLAY_COLUMNS
from pack.services.ipl_comparison_service import (
    CATEGORIES, list_ipl_dates, load_ipl_case_records, load_ipl_comparison_page,
    summarize_ipl_comparison,
)
from pack.ui.components import format_forecast_raw_records, make_grid


SHORT_CATEGORY_LABELS = {
    "new": "Neue Fälle (ELAD)",
    "earlier": "Früher geladen, nur neuer IPL",
    "unknown": "Nur neuer IPL, ELAD unklar",
    "increase": "Bekannte Fälle mit Zuwachs",
    "decrease": "Bekannte Fälle mit Rückgang",
    "old": "Nur älterer IPL",
    "scope": "Auswahlwechsel",
    "unchanged": "Unverändert",
    "invalid": "Nicht eindeutig",
}


def _options(values):
    return [{"label": label, "value": key} for key, label in values]


def _number(value):
    return f"{value:,.6f}".rstrip("0").rstrip(".").translate(str.maketrans(",.", ".,"))


def _date(value):
    return date.fromisoformat(value).strftime("%d.%m.%Y")


def ipl_comparison_panel(year_options, sv_options):
    return html.Div([
        html.Button("IPL vergleichen", id="ipl-compare-open", className="ipl-compare-button"),
        html.Dialog([
            html.Div([
                html.H3("Bestand DSO zwischen zwei IPL vergleichen", id="ipl-compare-title"),
                html.Button("Schließen", id="ipl-compare-close", className="ipl-compare-button"),
            ], className="ipl-compare-heading"),
            html.P("Vergleichen Sie zwei IPL aus dem aktuellen SAP-Import anhand der Veränderungen je Fall."),
            html.Div([
                html.Div([html.Label(label, htmlFor=component_id),
                          dcc.Dropdown(id=component_id, options=options, clearable=False)])
                for label, component_id, options in [
                    ("Älterer IPL", "ipl-compare-older", []),
                    ("Neuerer IPL", "ipl-compare-newer", []),
                    ("Sachverhalt", "ipl-compare-sv", sv_options),
                    ("Ankerjahr", "ipl-compare-year", year_options),
                ]
            ], className="ipl-compare-fields"),
            html.Button("Vergleichen", id="ipl-compare-run", className="ipl-compare-button", disabled=True),
            html.Div(id="ipl-compare-status", role="status"),
            html.Div(id="ipl-compare-summary"),
            dcc.Graph(id="ipl-compare-chart", config={"displayModeBar": False}, style={"display": "none"}),
            html.Div(
                dcc.Dropdown(id="ipl-compare-category", clearable=False, options=[],
                             placeholder="Fallgruppe auswählen", style={"marginBottom": "8px"}),
                id="ipl-compare-category-picker", hidden=True,
            ),
            html.Div(id="ipl-compare-table"),
            html.Div(id="ipl-compare-evidence"),
            dcc.Store(id="ipl-compare-result"),
        ], id="ipl-compare-dialog", open=False, className="ipl-compare-dialog",
           **{"aria-labelledby": "ipl-compare-title"}),
    ])


def _figure(summary):
    points = [(category, summary[category]) for category in CATEGORIES
              if category not in ("unchanged", "invalid") and category in summary]
    labels = [SHORT_CATEGORY_LABELS[category] for category, _ in points]
    values = [float(delta) for _, (*_, delta) in points]
    chart = go.Figure(go.Bar(
        x=values, y=labels, orientation="h",
        customdata=[[category, row[0]] for category, row in points],
        marker_color=["#b36557" if value < 0 else "#26808b" for value in values],
        hovertext=[CATEGORIES[category] for category, _ in points],
        hovertemplate="%{hovertext}<br>%{x:,.2f} Lückentage · %{customdata[1]} Fälle<extra></extra>",
    ))
    chart.update_layout(template="plotly_white", height=max(220, 100 + 35 * len(values)),
                        margin=dict(l=12, r=20, t=15, b=35), clickmode="event")
    chart.update_yaxes(autorange="reversed", automargin=True)
    chart.update_xaxes(title_text="Veränderung der Lückentage")
    return chart


def _case_grid(key, older, newer):
    def column(label, field, width, *, tooltip=None):
        definition = {
            "headerName": label, "field": field, "minWidth": width, "flex": 1,
            "wrapHeaderText": True, "autoHeaderHeight": True,
            "sortable": False, "filter": False,
        }
        if tooltip:
            definition["headerTooltip"] = tooltip
        if field in ("old_days", "new_days", "delta"):
            definition["valueFormatter"] = {"function": (
                "params.value == null ? '—' : params.value.toLocaleString('de-DE', {maximumFractionDigits: 6})"
            )}
        else:
            definition["valueFormatter"] = {"function": "params.value == null || params.value === '' ? '—' : params.value"}
        if field in ("old_days", "new_days"):
            scope_field = field.replace("_days", "_in_scope")
            definition["tooltipValueGetter"] = {"function": (
                f"params.value != null && !params.data?.{scope_field} "
                "? 'Wert aus dem IPL. Außerhalb der aktuellen Auswahl, daher nicht in der Differenz enthalten.' : null"
            )}
        if field == "category_short":
            definition["tooltipField"] = "category"
        return definition

    columns = [
        column("BP Versicherter", "case_id", 104),
        column("Erstes Ladedatum (ELAD)", "elad", 104),
        *({
            "headerName": f"{label} · {_date(ipl)}",
            "wrapHeaderText": True, "autoHeaderHeight": True,
            "children": [
                column("Sachverhalt", f"{side}_sv", 94),
                column("Lückentage", f"{side}_days", 94),
            ],
        } for label, ipl, side in (("Älterer IPL", older, "old"), ("Neuerer IPL", newer, "new"))),
        column("Differenz in der Auswahl", "delta", 112,
               tooltip="Lückentage im neueren minus älteren IPL. Pro IPL zählen nur Fälle in der aktuellen Auswahl."),
        column("Fallgruppe", "category_short", 150),
        column("Ankerbeginn", "anchor_start", 120),
        column("BP des Stammversicherten", "iqbps", 138),
        column("BP-Nummer der Firma", "bpf", 118),
    ]
    grid = make_grid("ipl-compare-cases", column_defs=columns, get_row_id="params.data.case_key")
    grid.defaultColDef.update(floatingFilter=False, wrapText=False, autoHeight=False)
    del grid.columnSize
    del grid.rowData
    grid.rowModelType = "infinite"
    grid.dashGridOptions.update(animateRows=False, paginationPageSize=25, cacheBlockSize=25,
                                maxBlocksInCache=3, maxConcurrentDatasourceRequests=1)
    grid.style["height"] = "380px"
    return html.Div(grid, key=key)


def register_ipl_comparison_callbacks(app):
    @app.callback(
        Output("ipl-compare-dialog", "open"),
        Output("ipl-compare-older", "options"), Output("ipl-compare-older", "value"),
        Output("ipl-compare-newer", "options"), Output("ipl-compare-newer", "value"),
        Output("ipl-compare-sv", "value"), Output("ipl-compare-year", "value"),
        Output("ipl-compare-run", "disabled"),
        Input("ipl-compare-open", "n_clicks"), Input("ipl-compare-close", "n_clicks"),
        Input("monitoring-date-basis", "value"), Input("monitoring-view", "value"),
        State("monitoring-year-filter", "value"),
        prevent_initial_call=True,
    )
    def open_comparison(_open, _close, basis, view, year):
        if ctx.triggered_id != "ipl-compare-open" or basis != "ipl" or view != "graphs":
            return False, *(no_update,) * 7
        try:
            dates = list_ipl_dates()
        except Exception:
            logging.exception("Could not read IPL dates from the current SAP delivery")
            dates = []
        options = _options((value, _date(value)) for value in dates)
        return True, options, dates[1] if len(dates) >= 2 else None, options, next(iter(dates), None), "all", year, len(dates) < 2

    @app.callback(
        Output("ipl-compare-result", "data"),
        Output("ipl-compare-status", "children"),
        Output("ipl-compare-summary", "children"),
        Output("ipl-compare-chart", "figure"),
        Output("ipl-compare-chart", "style"),
        Input("ipl-compare-run", "n_clicks"), Input("ipl-compare-dialog", "open"),
        Input("data-version-store", "data"),
        State("ipl-compare-older", "value"), State("ipl-compare-newer", "value"),
        State("ipl-compare-sv", "value"), State("ipl-compare-year", "value"),
        prevent_initial_call=True,
    )
    def compare(clicks, opened, version, older, newer, sv, year):
        empty = (None, "", None, {}, {"display": "none"})
        if ctx.triggered_id != "ipl-compare-run" or not opened or not clicks:
            if "data-version-store.data" in ctx.triggered_prop_ids and opened:
                return None, "Die Daten wurden aktualisiert. Bitte öffnen Sie den Vergleich erneut.", *empty[2:]
            if opened and (not older or not newer):
                return None, "Für den Vergleich sind zwei IPL im aktuellen SAP-Import erforderlich.", *empty[2:]
            return empty
        if not older or not newer:
            return None, "Bitte wählen Sie zwei IPL aus.", *empty[2:]
        try:
            groups = {category: values for category, *values in summarize_ipl_comparison(older, newer, sv, year)}
        except ValueError as exc:
            return None, str(exc), *empty[2:]
        except Exception:
            logging.exception("IPL comparison failed")
            return None, "Der IPL-Vergleich konnte nicht geladen werden.", *empty[2:]
        if not groups:
            return None, "Für diese Auswahl sind keine Datensätze vorhanden.", *empty[2:]
        counts = {category: row[0] for category, row in groups.items()}
        old_cases, new_cases, old_days, new_days = (sum(row[i] for row in groups.values()) for i in range(1, 5))
        delta = new_days - old_days
        header = html.Div([
            html.Strong(f"{_date(older)} → {_date(newer)} · Sachverhalt {sv} · Ankerjahr {year}"),
            html.P(f"Älterer IPL  {_number(old_cases)} Fälle · {_number(old_days)} Lückentage"),
            html.P(f"Neuerer IPL  {_number(new_cases)} Fälle · {_number(new_days)} Lückentage"),
            html.Strong(f"Veränderung  {'+' if delta > 0 else ''}{_number(delta)} Lückentage"),
            html.P(f"Teilergebnis · {_number(counts['invalid'])} nicht eindeutig vergleichbare Fallgruppen.")
            if counts.get("invalid") else None,
        ], className="ipl-compare-summary")
        result = {"scope": [older, newer, sv, year], "version": version, "clicks": clicks, "counts": counts}
        return result, "", header, _figure(groups), {}

    @app.callback(
        Output("ipl-compare-category", "options"), Output("ipl-compare-category", "value"),
        Output("ipl-compare-category-picker", "hidden"),
        Input("ipl-compare-result", "data"), Input("ipl-compare-chart", "clickData"),
    )
    def select_category(result, click):
        if not result or not result["counts"]:
            return [], None, True
        counts = result["counts"]
        if "ipl-compare-result.data" not in ctx.triggered_prop_ids and click and click.get("points"):
            category = click["points"][0].get("customdata", [None])[0]
            if category in counts:
                return no_update, category, False
        return _options([("all", "Alle Fälle"), *(
            (key, f"{label} ({_number(counts[key])})") for key, label in SHORT_CATEGORY_LABELS.items() if key in counts
        )]), "all", False

    @app.callback(
        Output("ipl-compare-table", "children"),
        Input("ipl-compare-result", "data"), Input("ipl-compare-category", "value"),
    )
    def show_cases(result, category):
        if not result or category is None:
            return None
        return _case_grid(f"{result['version']}:{result['clicks']}:{category}", *result["scope"][:2])

    @app.callback(
        Output("ipl-compare-cases", "getRowsResponse"),
        Input("ipl-compare-cases", "getRowsRequest"),
        State("ipl-compare-result", "data"), State("ipl-compare-category", "value"),
    )
    def load_cases(request, result, category):
        if not request or not result or category is None:
            return no_update
        counts = result["counts"]
        total = sum(counts.values()) if category == "all" else counts.get(category, 0)
        try:
            rows = load_ipl_comparison_page(
                *result["scope"], None if category == "all" else category, request["startRow"], request["endRow"],
            )
        except Exception:
            logging.exception("IPL case page could not be loaded")
            return {"rowData": [], "rowCount": 0}
        for field in ("anchor_start", "elad"):
            rows[field] = rows[field].dt.strftime("%d.%m.%Y")
        rows["category_short"] = rows["category"].map(SHORT_CATEGORY_LABELS)
        rows["category"] = rows["category"].map(CATEGORIES)
        return {"rowData": json.loads(rows.to_json(orient="records")), "rowCount": total}

    @app.callback(
        Output("ipl-compare-evidence", "children"),
        Input("ipl-compare-cases", "cellClicked", allow_optional=True),
        Input("ipl-compare-result", "data"), Input("ipl-compare-category", "value"),
        prevent_initial_call=True,
    )
    def show_case_evidence(click, result, _category):
        if not click or not result or set(ctx.triggered_prop_ids) != {"ipl-compare-cases.cellClicked"}:
            return None
        key = click.get("rowId")
        if not key:
            return None
        try:
            older, newer, _, year = result["scope"]
            raw = load_ipl_case_records(older, newer, key, year=year)
            if raw.empty:
                return "Für diesen Fall sind keine Rohdatensätze vorhanden."
            records = format_forecast_raw_records(raw)
            summaries = []
            for label, value in (("Älterer IPL", older), ("Neuerer IPL", newer)):
                matching = [row for row in records if row["/BIC/YBWRIPL"] == _date(value)]
                days_field = "ftag"
                days = matching[0][days_field] if len(matching) == 1 else "—"
                summaries.append(html.P(f"{label} {_date(value)} · {len(matching)} Datensätze · {days} Lückentage"))
            columns = [{"headerName": field, "field": field, "minWidth": 155} for field in RAW_BESTAND_DISPLAY_COLUMNS]
            columns.append({"headerName": FTAG_LABEL, "field": "ftag", "minWidth": 225})
            grid = make_grid("ipl-compare-raw", records, columns, auto_height=True)
            grid.dashGridOptions["animateRows"] = False
            return html.Div([html.H4("Bestand DSO"), *summaries, grid])
        except Exception:
            logging.exception("IPL evidence from the current SAP delivery could not be loaded")
            return "Die Rohdatensätze konnten nicht geladen werden."
