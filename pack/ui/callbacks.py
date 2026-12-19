from pack.services.forecast_check_service import prepare_next_load_check
from pack.ui.forecast_checks import forecast_check_charts, forecast_check_history, forecast_check_weeks
from pack.ui.quality import render_quality_tab, overview_content
from pack.services.quality_service import DISPLAY_DATES, load_quality_report, parse_source_date, text_filter_mask
from pack.data_access import ANCHOR_YEAR_DAYS, SAP_DAYS, forecast_days_column
from pack.data_access import DATABASE_LOCK, load_anchor_monitoring_cases, load_anomaly_raw_records, load_current_forecast_actual_records
from pack.ui.anomalies import build_severity_section
import logging
import threading
from collections import OrderedDict
from datetime import date

from pack.forecast_runs import (
    ForecastRun, load_forecast_value_comparisons, load_forecast_value_history, save_forecast_run,
)
from pack.services.forecast_comparison_service import refresh_forecast_value_comparisons
from pack.config import ANALYSIS_START_YEAR, RAW_BESTAND_COLUMNS

from dash import ALL, Input, Output, State, ctx, html, no_update
import pandas as pd

from pack.services.forecast_service import (
    calculate_stichtag_forecast,
    prepare_anchor_forecast_plot_dataset,
)
from pack.services.monitoring_service import (
    DSO_PAGE_SIZE, DSO_PAGE_SIZES, RESULT_CODES, get_monitoring_dso_page, get_monitoring_grid_data,
    get_monitoring_kpis, get_monitoring_stand_text,
)
from pack.ui.components import format_forecast_raw_records, sidebar_button_style
from pack.ui.ipl_comparison import register_ipl_comparison_callbacks
from pack.ui.forecast import (
    build_anchor_forecast_figures,
    forecast_detail_grid_data,
    forecast_evidence_grid,
    forecast_values_data,
    forecast_value_history_rows,
    CURRENT_RUN_MESSAGE,
    render_forecast_tab,
)
from pack.ui.monitoring import (
    build_monitoring_main_fig, ipl_result_tooltip, monitoring_chart_labels, monitoring_heading,
    render_monitoring_tab,
)
from pack.hana_import import clear_local_database
from pack.ui.refresh import get_refresh_state, run_hana_refresh, set_refresh_state
from pack.ui.styles import PAGE_STYLE, SECTION_STYLE, SIDEBAR_COLLAPSED_STYLE, SIDEBAR_STYLE


SIDEBAR_ITEMS = [
    ("tab-monitoring", "📊 Analyse"),
    ("tab-anchor-forecast", "📈 Prognose"),
    ("tab-quality", "🔎 Datenqualität"),
]


def forecast_parameters(sachverhalt, year, stichtag, result_code):
    target = date.fromisoformat(stichtag)
    if not sachverhalt or year is None or result_code not in ("all", "001"):
        raise ValueError
    if year != "all":
        year = int(year)
        if not 1 <= year <= 9999:
            raise ValueError
    return target, year


def calculate_forecast_for_scope(sachverhalt, year, target, result_code):
    dataset = prepare_anchor_forecast_plot_dataset(
        sachverhalt, year, result_code=result_code, days_method=ANCHOR_YEAR_DAYS,
    )
    return dataset, calculate_stichtag_forecast(sachverhalt, target.isoformat(), None, year, dataset=dataset)


def invalid_forecast_deadline(result):
    return f"Der Stichtag muss nach dem Datenstand ({result['data_cutoff']:%d.%m.%Y}) liegen."


def register_callbacks(app):
    register_ipl_comparison_callbacks(app)
    forecast_lock = threading.Lock()
    last_forecast_click = OrderedDict()

    @app.callback(
        Output("quality-panel-overview", "style"),
        Output("quality-panel-checks", "style"),
        Output("quality-panel-raw", "style"),
        Input("quality-subtab", "value"),
    )
    def show_quality_panel(selected):
        return tuple({
            "display": "block" if selected == name else "none",
            "width": "100%", "boxSizing": "border-box", "padding": "22px",
            "margin": "16px 0 24px", "backgroundColor": "#ffffff",
            "border": "1px solid #d9e2ec", "borderRadius": "10px",
        } for name in ("overview", "checks", "raw"))

    @app.callback(
        Output("quality-overview", "children"),
        Output("quality-checks", "rowData"),
        Output("quality-check-choice", "options"),
        Output("quality-scope-note", "children"),
        Input("quality-year", "data"),
        Input("quality-sv", "data"),
        Input("data-version-store", "data"),
        State("active-tab-store", "data"),
    )
    def update_quality(year, sv, _version, tab):
        if tab != "tab-quality":
            return (no_update,) * 4
        try:
            report = load_quality_report(year, sv)
            return (
                overview_content(report, year, sv), report.checks,
                [{"label": f"{c['Prüfung']} ({c['Zeilen']} Zeilen)", "value": c["id"]} for c in report.checks],
                f"Die Qualitätsprüfung zeigt Zeilen mit erstem Ladedatum von {ANALYSIS_START_YEAR} "
                "bis zum laufenden Jahr. Fehlende oder nicht lesbare erste Ladedaten bleiben zur Prüfung enthalten. "
                "Frühere Versionen können zur Erkennung von Widersprüchen herangezogen werden. "
                "Sachverhalte und Ankerbeginn-Jahre zeigen, wo die Hinweise auftreten. "
                "Ein Fall kann mehrere Ankerjahre betreffen. Die angezeigten Jahre bezeichnen "
                "den Beginn seines Ankerzeitraums. Die genauen Datumsangaben stehen unter Rohdaten.",
            )
        except Exception:
            logging.exception("Data quality report failed")
            return "Die Datenqualität konnte nicht geprüft werden.", [], [], ""

    @app.callback(
        Output("quality-check-choice", "value"),
        Output("quality-subtab", "value"),
        Input("quality-checks", "cellClicked"),
        prevent_initial_call=True,
    )
    def select_quality_check(event):
        if not event or not event.get("rowId"):
            return no_update, no_update
        return event["rowId"], "raw"

    @app.callback(
        Output("quality-evidence", "rowData"),
        Output("quality-evidence", "columnDefs"),
        Output("quality-evidence-note", "children"),
        Output("quality-page", "data"),
        Output("quality-page-label", "children"),
        Output("quality-prev", "disabled"),
        Output("quality-next", "disabled"),
        Output("quality-sort", "data"),
        Input("quality-evidence", "columnState"),
        Input("quality-evidence", "filterModel"),
        Input("quality-check-choice", "value"),
        Input("quality-year", "data"),
        Input("quality-sv", "data"),
        Input("data-version-store", "data"),
        Input("quality-prev", "n_clicks"),
        Input("quality-next", "n_clicks"),
        State("quality-page", "data"),
        State("quality-sort", "data"),
        State("active-tab-store", "data"),
    )
    def quality_evidence(column_state, filter_model, check_id, year, sv, _version, _prev, _next, page, previous_sort, tab):
        if tab != "tab-quality":
            return (no_update,) * 8
        sort_model = [
            {"colId": c["colId"], "sort": c["sort"]}
            for c in sorted(column_state or [], key=lambda c: c.get("sortIndex") or 0)
            if c.get("sort") in ("asc", "desc")
        ]
        if set(ctx.triggered_prop_ids) == {"quality-evidence.columnState"} and sort_model == (previous_sort or []):
            return (no_update,) * 8
        try:
            report = load_quality_report(year, sv)
            check = next((c for c in report.checks if c["id"] == check_id), None)
            if check is None:
                return [], [], "Bitte Prüfung auswählen.", 0, "", True, True, sort_model
            requested = 0
            if ctx.triggered_id == "quality-prev":
                requested = max(0, (page or 0) - 1)
            elif ctx.triggered_id == "quality-next":
                requested = (page or 0) + 1
            records, count, page = report.records(check_id, requested, sort_model=sort_model, filter_model=filter_model)
            from pack.config import RAW_BESTAND_DISPLAY_COLUMNS
            columns = [{
                "headerName": c, "field": c, "minWidth": 190, "cellDataType": False,
                "headerClass": "pivot-highlighted-header",
                **({"cellStyle": {"backgroundColor": "#fff4ce"}} if c in check["columns"] else {}),
            } for c in RAW_BESTAND_DISPLAY_COLUMNS]
            pages = max(1, (count + 99) // 100)
            return (
                records, columns if ctx.triggered_id == "quality-check-choice" or not column_state else no_update,
                f"{check['Prüfung']} · {count} Datensätze. {check['Auswirkung']} "
                "Gelb markierte Felder gehören zur ausgewählten Prüfung. "
                "Vergleichen Sie bei widersprüchlichen Angaben die Datenstände desselben Falls.",
                page, f"Seite {page + 1} / {pages}", page == 0, page + 1 >= pages, sort_model,
            )
        except Exception:
            logging.exception("Data quality evidence failed")
            return [], [], "Die Datensätze konnten nicht geladen werden.", 0, "", True, True, no_update

    @app.callback(
        Output("active-tab-store", "data"),
        Input({"type": "sidebar-tab", "index": ALL}, "n_clicks"),
        State("active-tab-store", "data"),
        prevent_initial_call=True,
    )
    def switch_tab(_n_clicks_list, current_tab):
        triggered_id = ctx.triggered_id
        tab = triggered_id["index"] if triggered_id else None
        return tab if tab and tab != current_tab else no_update

    @app.callback(
        Output("sidebar-collapsed-store", "data"),
        Input("sidebar-toggle-btn", "n_clicks"),
        State("sidebar-collapsed-store", "data"),
        prevent_initial_call=True,
    )
    def toggle_sidebar(n_clicks, collapsed):
        return not collapsed

    @app.callback(
        Output("sidebar", "style"),
        Output("sidebar-toggle-btn", "children"),
        Input("sidebar-collapsed-store", "data"),
    )
    def update_sidebar_style(collapsed):
        if collapsed:
            return SIDEBAR_COLLAPSED_STYLE, "➡"
        return SIDEBAR_STYLE, "⬅ Ausblenden"

    @app.callback(
        Output({"type": "sidebar-tab", "index": ALL}, "children"),
        Output({"type": "sidebar-tab", "index": ALL}, "style"),
        Output({"type": "sidebar-tab", "index": ALL}, "title"),
        Input("active-tab-store", "data"),
        Input("sidebar-collapsed-store", "data"),
    )
    def update_sidebar_tabs(active_tab, collapsed):
        children, styles, titles = [], [], []
        for tab_id, label in SIDEBAR_ITEMS:
            children.append(label.split(" ")[0] if collapsed else label)
            styles.append(sidebar_button_style(tab_id, active_tab, collapsed))
            titles.append(label)
        return children, styles, titles

    @app.callback(
        Output("tabs-content", "children"),
        Output("current-forecast-run-id", "data"),
        Input("active-tab-store", "data"),
    )
    def render_tab(tab):
        if tab == "tab-monitoring":
            return render_monitoring_tab(), None
        if tab == "tab-anchor-forecast":
            return render_forecast_tab(), None
        if tab == "tab-quality":
            return render_quality_tab(), None
        return html.Div(style=PAGE_STYLE), None

    @app.callback(
        Output("app-section-title", "children"),
        Output("app-section-title", "className"),
        Input("active-tab-store", "data"),
        Input("refresh-poll-interval", "n_intervals"),
        Input("data-version-store", "data"),
        Input("monitoring-date-basis", "value", allow_optional=True),
        Input("monitoring-year-filter", "value", allow_optional=True),
    )
    def update_section_title(tab, _n_intervals, _data_version, date_basis, selected_year):
        heading_class = "app-section-heading app-section-title--monitoring"
        if tab == "tab-monitoring":
            state = get_refresh_state()
            date_basis = date_basis or "elad"
            if state["running"]:
                stand = "⏳ Daten werden aktualisiert …"
            else:
                stand = get_monitoring_stand_text(
                    state["last_stand"] if date_basis == "elad" else None,
                    date_basis,
                    year=selected_year,
                )
            return monitoring_heading(stand), heading_class
        if tab == "tab-quality":
            return "Datenqualität und Auswirkungen auf die Prognose", heading_class
        if tab == "tab-anchor-forecast":
            return "Lückentage nach Ankerjahr: Ist-Wert und Prognose", heading_class
        return "", heading_class

    @app.callback(
        Output("refresh-poll-interval", "disabled"),
        Output("hana-password", "value"),
        Input("refresh-data-btn", "n_clicks"),
        State("active-tab-store", "data"),
        State("hana-username", "value"),
        State("hana-password", "value"),
        prevent_initial_call=True,
    )
    def start_data_refresh(n_clicks, active_tab, username, password):
        if active_tab != "tab-monitoring" or not n_clicks:
            return True, ""
        with forecast_lock:
            if get_refresh_state()["running"]:
                return False, ""
            if not username or not password:
                set_refresh_state(
                    success=False,
                    message="Bitte HANA-Benutzer und Passwort eingeben.",
                )
                return False, ""
            worker = threading.Thread(
                target=run_hana_refresh,
                args=(username, password),
                daemon=True,
            )
            set_refresh_state(running=True, message=None)
            try:
                worker.start()
            except RuntimeError:
                set_refresh_state(
                    running=False,
                    success=False,
                    message="Die SAP-HANA-Aktualisierung konnte nicht gestartet werden.",
                )
        return False, ""

    @app.callback(
        Output("refresh-poll-interval", "disabled", allow_duplicate=True),
        Output("data-version-store", "data"),
        Output("hana-login-message", "children"),
        Input("refresh-poll-interval", "n_intervals"),
        State("data-version-store", "data"),
        State("active-tab-store", "data"),
        prevent_initial_call=True,
    )
    def poll_refresh_status(_n_intervals, current_version, active_tab):
        state = get_refresh_state()
        if state["running"]:
            message = state["message"] or "Verbindung mit SAP HANA wird hergestellt …"
            return no_update, no_update, message if active_tab == "tab-monitoring" else no_update
        if state["success"] is True:
            message = html.Span(
                [
                    html.Span("✓ ", **{"aria-hidden": "true"}),
                    state["message"] or "Aktualisierung aus SAP HANA abgeschlossen.",
                ],
                className="hana-login-success",
            )
            return True, (current_version or 0) + 1, message if active_tab == "tab-monitoring" else no_update
        message = state["message"] or "Lokale Daten bleiben unverändert."
        return True, no_update, message if active_tab == "tab-monitoring" else no_update

    @app.callback(
        Output("confirm-clear-local-data", "displayed"),
        Input("clear-local-data-btn", "n_clicks"),
        prevent_initial_call=True,
    )
    def request_local_data_clear(n_clicks):
        return bool(n_clicks)

    @app.callback(
        Output("data-version-store", "data", allow_duplicate=True),
        Output("hana-login-message", "children", allow_duplicate=True),
        Output("current-forecast-run-id", "data", allow_duplicate=True),
        Input("confirm-clear-local-data", "submit_n_clicks"),
        State("data-version-store", "data"),
        prevent_initial_call=True,
    )
    def clear_local_data(submit_n_clicks, current_version):
        if not submit_n_clicks:
            return no_update, no_update, no_update
        with forecast_lock:
            if get_refresh_state()["running"]:
                return no_update, "Bitte warten Sie, bis die SAP-HANA-Aktualisierung abgeschlossen ist.", no_update
            clear_local_database()
            set_refresh_state(
                running=False,
                success=None,
                last_stand=None,
                message="Lokale DuckDB wurde vollständig geleert.",
            )
        return (current_version or 0) + 1, "Lokale DuckDB wurde vollständig geleert.", None

    @app.callback(
        Output("monitoring-graphs-panel", "hidden"),
        Output("monitoring-table-panel", "hidden"),
        Output("monitoring-chart-title", "hidden"),
        Output("monitoring-table-title", "hidden"),
        Output("monitoring-ipl-actions", "hidden"),
        Input("monitoring-view", "value"),
        Input("monitoring-date-basis", "value"),
        prevent_initial_call=True,
    )
    def show_monitoring_view(view, basis):
        return view != "graphs", view != "table", view != "graphs", view != "table" or basis != "ipl", basis != "ipl"

    @app.callback(
        Output("monitoring-ipl-tooltip", "show"),
        Output("monitoring-ipl-tooltip", "bbox"),
        Output("monitoring-ipl-tooltip", "children"),
        Input("monitoring-main-graph", "hoverData"),
        Input("monitoring-date-basis", "value"),
        Input("monitoring-view", "value"),
        prevent_initial_call=True,
    )
    def show_monitoring_ipl_tooltip(hover, date_basis, view):
        points = (hover or {}).get("points", [])
        if view != "graphs" or not points:
            return False, no_update, no_update
        point = points[0]
        data = point.get("customdata") or []
        matches = len(data) == 2 if date_basis == "ipl" else len(data) == 4 and data[3] == date_basis
        if not point.get("bbox") or not matches:
            return False, no_update, no_update
        content = ipl_result_tooltip(point)
        return bool(content), point["bbox"], content

    @app.callback(
        Output("monitoring-kpi-potential", "children"),
        Output("monitoring-kpi-ertrag", "children"),
        Output("monitoring-kpi-ertragsanteil", "children"),
        Output("monitoring-kpi-euro-pro-tag", "children"),
        Output("monitoring-kpi-potential-ertragsanteil", "children"),
        Output("monitoring-main-graph", "figure"),
        Output("monitoring-risk-grid", "rowData"),
        Output("monitoring-risk-grid", "columnDefs"),
        Output("monitoring-chart-title", "children"),
        Output("monitoring-chart-description", "children"),
        Input("data-version-store", "data"),
        Input("monitoring-year-filter", "value"),
        Input("monitoring-date-basis", "value"),
        State("active-tab-store", "data"),
        prevent_initial_call=True,
    )
    def refresh_monitoring_tab_after_load(
        data_version, selected_year, date_basis, active_tab,
    ):
        if active_tab != "tab-monitoring":
            return tuple(no_update for _ in range(10))
        date_basis = date_basis or "elad"
        year = selected_year if selected_year is not None else date.today().year
        anchor_cases = load_anchor_monitoring_cases(year) if date_basis == "anchor" else None
        rows, cols = get_monitoring_grid_data(year, date_basis, anchor_cases=anchor_cases)
        kpi = get_monitoring_kpis(year, date_basis, rows=rows)
        return (
            kpi["potential"], kpi["ertrag"], kpi["ertragsanteil"],
            kpi["euro_pro_tag"], kpi["potential_ertragsanteil"],
            build_monitoring_main_fig(year, date_basis, anchor_cases=anchor_cases),
            rows, cols,
            *monitoring_chart_labels(year, date_basis),
        )

    @app.callback(
        Output("monitoring-dso-details", "open"),
        Output("monitoring-dso-content", "hidden"),
        Output("monitoring-dso-message", "children"),
        Output("monitoring-dso-grid", "rowData"),
        Output("monitoring-dso-total", "children"),
        Output("monitoring-dso-range", "children"),
        Output("monitoring-dso-page", "children"),
        Output("monitoring-dso-first", "disabled"),
        Output("monitoring-dso-prev", "disabled"),
        Output("monitoring-dso-next", "disabled"),
        Output("monitoring-dso-last", "disabled"),
        Output("monitoring-dso-selection", "data"),
        Input("monitoring-risk-grid", "cellClicked"),
        Input("monitoring-risk-grid", "rowData"),
        Input("monitoring-dso-grid", "filterModel"),
        Input("monitoring-dso-size", "value"),
        Input("monitoring-dso-first", "n_clicks"),
        Input("monitoring-dso-prev", "n_clicks"),
        Input("monitoring-dso-next", "n_clicks"),
        Input("monitoring-dso-last", "n_clicks"),
        State("monitoring-dso-selection", "data"),
        State("monitoring-year-filter", "value"),
        State("monitoring-date-basis", "value"),
        prevent_initial_call=True,
    )
    def update_monitoring_dso(click, cross_rows, filters, size, _first, _prev, _next, _last,
                              selection, year, date_basis):
        trigger = ctx.triggered_prop_ids
        empty_content = ([], "", "", "", True, True, True, True, None)
        clicked = "monitoring-risk-grid.cellClicked" in trigger
        if clicked:
            sachverhalt = (click or {}).get("rowId")
            field = (click or {}).get("colId")
        else:
            sachverhalt = (selection or {}).get("sv")
            field = (selection or {}).get("field")
        if (
            field not in RESULT_CODES
            or sachverhalt in (None, "Gesamtergebnis", "(leer)", "")
            or not any(row["SV"] == sachverhalt and field in row for row in cross_rows or [])
        ):
            return (False, True, "Wählen Sie einen Ergebnisschlüssel zu einem Sachverhalt.", *empty_content)
        size = size if size in DSO_PAGE_SIZES else DSO_PAGE_SIZE
        page = (selection or {}).get("page", 0)
        if clicked or any(prop in trigger for prop in (
            "monitoring-dso-grid.filterModel", "monitoring-risk-grid.rowData",
            "monitoring-dso-size.value", "monitoring-dso-first.n_clicks",
        )):
            page = 0
        elif ctx.triggered_id == "monitoring-dso-prev":
            page -= 1
        elif ctx.triggered_id == "monitoring-dso-next":
            page += 1
        elif ctx.triggered_id == "monitoring-dso-last":
            page = None
        selected_year = int(year) if year is not None else date.today().year
        date_basis = date_basis or "elad"
        try:
            records, total_days, page, pages, visible, total = get_monitoring_dso_page(
                selected_year, date_basis,
                sachverhalt, page, filters, page_size=size, field=field,
            )
        except (ValueError, KeyError):
            logging.exception("Bestand DSO could not be loaded")
            return (True, True, "Bestand DSO konnte nicht geladen werden.", *empty_content)
        mode_label = {"elad": "Erstes Ladedatum", "ipl": "IPL", "anchor": "Ankerjahr"}[date_basis]
        label = f"Sachverhalt {sachverhalt} · {field} · {mode_label} {selected_year}"
        if not total:
            return (True if clicked else no_update, True, f"{label} · Keine Datensätze.", *empty_content)
        formatted_days = f"{total_days:,.6f}".rstrip("0").rstrip(".").translate(str.maketrans(",.", ".,"))
        first_row = page * size + 1 if visible else 0
        last_row = min((page + 1) * size, visible)
        at_end = page + 1 >= pages
        return (
            True if clicked else no_update, False, f"{label} · {visible} von {total} Datensätzen",
            records, f"Summe Lückentage: {formatted_days}", f"{first_row}–{last_row} von {visible}",
            f"Seite {page + 1} von {pages}", page == 0, page == 0, at_end, at_end,
            {"sv": sachverhalt, "field": field, "page": page},
        )

    @app.callback(
        Output("forecast-values-grid", "rowData"),
        Output("forecast-values-check-status", "children"),
        Output("forecast-values-loaded-version", "data"),
        Input("forecast-view", "value"),
        Input("current-forecast-run-id", "data"),
        Input("data-version-store", "data"),
        State("forecast-values-loaded-version", "data"),
        prevent_initial_call=True,
    )
    def load_forecast_values_view(view, current_run_id, data_version, loaded_version):
        version = [data_version, current_run_id]
        if view != "values" or version == loaded_version:
            return no_update, no_update, no_update
        with DATABASE_LOCK:
            history = load_forecast_value_history()
            comparisons = load_forecast_value_comparisons()
        missing = any(
            run_id not in comparisons and any(
                row["status"] == "Ist" and "start" in row and "end" in row for row in snapshot["rows"]
            )
            for run_id, _, snapshot in history
        )
        message = "Für einige Berechnungen liegt kein gespeicherter Abgleich mit dem Bestand DSO vor." if missing else ""
        return forecast_value_history_rows(history, current_run_id, comparisons=comparisons), message, version

    @app.callback(
        Output("forecast-graphs-panel", "style"),
        Output("forecast-values-panel", "style"),
        Output("forecast-check-panel", "style"),
        Output("forecast-section-title", "hidden"),
        Input("forecast-view", "value"),
    )
    def show_forecast_view(view):
        return (
            {"display": "block" if view == "graphs" else "none"},
            {**SECTION_STYLE, "display": "block" if view == "values" else "none"},
            {**SECTION_STYLE, "display": "block" if view == "checks" else "none"},
            view != "graphs",
        )

    @app.callback(
        Output("forecast-check-charts", "children"),
        Input("forecast-check-week", "value"),
        Input("forecast-check-week-dates", "data"),
        State("forecast-view", "value"),
        State("forecast-applied-scope", "data"),
    )
    def update_forecast_check_charts(index, dates, view, applied):
        if not applied or view != "checks":
            return no_update
        week = dates[index] if dates and index is not None and 0 <= index < len(dates) else None
        return forecast_check_charts(applied, week)

    @app.callback(
        Output("forecast-check-week-dates", "data"),
        Output("forecast-check-week", "options"),
        Output("forecast-check-week", "value"),
        Output("forecast-check-week", "disabled"),
        Output("forecast-check-week-summary", "children"),
        Output("forecast-check-week-picker", "hidden"),
        Input("forecast-view", "value"),
        Input("forecast-applied-scope", "data"),
        Input("data-version-store", "data"),
    )
    def update_forecast_check_weeks(view, applied, _data_version):
        if not applied or view != "checks":
            return (no_update,) * 6
        options, default_week, summary, hidden = forecast_check_weeks(applied)
        ordered = list(reversed(options))
        dates = [option["value"] for option in ordered]
        choices = [{"label": option["label"], "value": index} for index, option in enumerate(ordered)]
        index = dates.index(default_week) if dates else None
        return dates, choices, index, len(dates) < 2, summary, hidden

    @app.callback(
        Output("forecast-check-week", "value", allow_duplicate=True),
        Input("forecast-check-prev-week", "n_clicks"),
        Input("forecast-check-next-week", "n_clicks"),
        State("forecast-check-week", "value"),
        State("forecast-check-week-dates", "data"),
        prevent_initial_call=True,
    )
    def step_forecast_week(_prev, _next, index, dates):
        if not dates or index is None:
            return no_update
        step = -1 if ctx.triggered_id == "forecast-check-prev-week" else 1
        return min(max(index + step, 0), len(dates) - 1)

    @app.callback(
        Output("forecast-check-prev-week", "disabled"),
        Output("forecast-check-next-week", "disabled"),
        Input("forecast-check-week", "value"),
        Input("forecast-check-week-dates", "data"),
    )
    def update_forecast_week_arrows(index, dates):
        if index is None or not dates:
            return True, True
        return index <= 0, index >= len(dates) - 1

    @app.callback(
        Output("forecast-check-history", "children"),
        Output("forecast-check-units", "hidden"),
        Input("forecast-view", "value"),
        Input("forecast-applied-scope", "data"),
        Input("data-version-store", "data"),
        Input("forecast-check-unit", "value"),
    )
    def update_forecast_check_history(view, applied, _data_version, unit):
        return forecast_check_history(applied, unit) if applied and view == "checks" else (no_update, no_update)

    @app.callback(
        Output("forecast-values-grid", "paginationGoTo"),
        Input("forecast-values-grid", "filterModel"),
        Input("forecast-values-grid", "rowData"),
        prevent_initial_call=True,
    )
    def reset_forecast_values_page(_filters, _rows):
        return "first"

    @app.callback(
        Output("forecast-values-dso-details", "open"),
        Output("forecast-values-dso-content", "hidden"),
        Output("forecast-values-dso-anchor", "children"),
        Output("forecast-values-selection", "data"),
        Input("forecast-values-grid", "cellClicked"),
        Input("forecast-values-grid", "rowData"),
        State("forecast-values-selection", "data"),
        prevent_initial_call=True,
    )
    def show_forecast_evidence(click, rows, selection):
        empty = (False, True, None, None)
        if "forecast-values-grid.cellClicked" not in ctx.triggered_prop_ids:
            return empty
        selected_id = (click or {}).get("rowId")
        row = next((
            row for row in rows or []
            if row["id"] == selected_id and row["status"] == "Ist" and "start" in row and "end" in row
        ), None)
        if row is None:
            return empty
        if selection and selection["row"]["id"] == selected_id and "forecast-values-grid.rowData" not in ctx.triggered_prop_ids:
            return True, no_update, no_update, no_update
        return (
            True, False, html.Div(forecast_evidence_grid(row.get("days_method", SAP_DAYS)), key=row["id"]),
            {"year": row["year"], "sv": row["sv"], "row": row},
        )

    @app.callback(
        Output("forecast-values-dso-grid", "getRowsResponse"),
        Output("forecast-values-dso-message", "children"),
        Input("forecast-values-dso-grid", "getRowsRequest"),
        State("forecast-values-selection", "data"),
        prevent_initial_call=True,
    )
    def load_forecast_evidence_block(request, selection):
        if not request or not selection:
            return no_update, no_update
        row = selection["row"]
        baseline = row["start"] is None
        cases = row["total_cases"] if baseline else row["cases"]
        days = row["total_days"] if baseline else row["days"]
        empty = {"rowData": [], "rowCount": 0}
        try:
            raw = load_current_forecast_actual_records(
                row["start"], row["end"], selection["year"], selection["sv"],
                exclude_followup_reasons=row.get("exclude_followup_reasons", False),
                result_code=row.get("result_code", "all"), days_method=row.get("days_method", SAP_DAYS),
            )
            if raw.empty:
                return empty, "Keine passenden Datensätze im aktuellen Bestand DSO."
            actual_days = pd.to_numeric(raw[forecast_days_column(row.get("days_method", SAP_DAYS))], errors="raise").sum()
            visible = raw
            for column, model in (request.get("filterModel") or {}).items():
                if column not in raw.columns:
                    raise ValueError("Ungültige Filterspalte")
                values = visible[column]
                if column in DISPLAY_DATES:
                    values = values.map(parse_source_date).map(
                        lambda value: value.strftime("%d.%m.%Y") if value else ""
                    )
                visible = visible.loc[text_filter_mask(values, model)]
            batch = visible.iloc[request["startRow"]:request["endRow"]]
            records = format_forecast_raw_records(batch)
        except ValueError as exc:
            return empty, str(exc)
        except Exception:
            logging.exception("Forecast Istwert records could not be loaded")
            return empty, "Die Rohdaten konnten nicht geladen werden."

        period = "Anfangsbestand" if baseline else f"Woche ab {row['week']}"
        actual_cases = len(raw)
        same_cases = actual_cases == cases
        same_days = abs(actual_days - days) <= 0.001
        title = f"{period} · Bestand DSO"
        if same_cases and same_days:
            message = f"{title} · Übereinstimmung · {cases:,.0f} Fälle · {days:,.0f} Lückentage"
        else:
            differences = []
            if not same_cases:
                differences.append(f"{actual_cases - cases:+,.0f} Fälle")
            if not same_days:
                differences.append(f"{actual_days - days:+,.0f} Lückentage")
            message = html.Div([
                html.Strong(title),
                html.Div(
                    f"Gespeichert · {cases:,.0f} Fälle · {days:,.0f} Lückentage".replace(",", ".")
                ),
                html.Div(
                    f"Aktuell · {actual_cases:,.0f} Fälle · {actual_days:,.0f} Lückentage".replace(",", ".")
                ),
                html.Div(("Abweichung · " + " · ".join(differences)).replace(",", "."),
                         style={"fontWeight": "600"}),
            ], style={"display": "grid", "gap": "3px", "paddingBottom": "8px"})
        if isinstance(message, str):
            message = message.replace(",", ".")
        return {"rowData": records, "rowCount": len(visible)}, message

    @app.callback(
        Output("forecast-severity-content", "children"),
        Input("forecast-cases-graph", "figure"),
        State("forecast-applied-scope", "data"),
    )
    def update_severity_section(figure, scope):
        if not scope:
            return "Bitte Ankerjahr und Sachverhalt auswählen."
        try:
            start, end = figure["layout"]["xaxis"]["range"]
            return build_severity_section(
                scope["sv"], scope["year"], start=start, end=end, result_code=scope.get("result_code", "all"),
                days_method=ANCHOR_YEAR_DAYS,
            )
        except Exception:
            logging.exception("Weekly case severity diagnostics failed")
            return "Die Auffälligkeiten konnten nicht geladen werden."

    @app.callback(
        Output("forecast-severity-grid", "getRowStyle"),
        Output("forecast-severity-grid", "scrollTo"),
        Output("forecast-anomaly-raw-details", "open"),
        Output("forecast-anomaly-raw-grid", "rowData"),
        Output("forecast-anomaly-raw-message", "children"),
        Input("forecast-severity-graph", "clickData"),
        State("forecast-severity-grid", "rowData"),
        State("forecast-anomaly-context", "data"),
        prevent_initial_call=True,
    )
    def highlight_severity_week(click_data, rows, context):
        if not click_data or not click_data.get("points"):
            return (no_update,) * 5
        point = click_data["points"][0]
        if point.get("curveNumber") != 1:
            return (no_update,) * 5
        week_id = str(point.get("x", ""))[:10]
        if not any(row.get("week_id") == week_id for row in (rows or [])):
            return (no_update,) * 5
        selected = next(row for row in rows if row["week_id"] == week_id)
        try:
            raw = load_anomaly_raw_records(
                week_id, context["year"], context["sachverhalt"],
                selected["cases"], selected["days"],
                exclude_followup_reasons=context.get("exclude_followup_reasons", False),
                result_code=context.get("result_code", "all"), days_method=context.get("days_method", SAP_DAYS),
            )
            raw_rows = format_forecast_raw_records(raw)
            message = (
                f"Woche ab {selected['week']} · {len(raw_rows)} Fälle · "
                f"{selected['days']:,.0f} Lückentage. "
                "Originalspalten des letzten IPL je Fall; identische doppelte Zeilen einmal angezeigt."
            )
        except ValueError as exc:
            raw_rows, message = [], str(exc)
        except Exception:
            logging.exception("Anomaly raw records could not be loaded")
            raw_rows, message = [], "Die Rohdaten konnten nicht geladen werden."
        return (
            {"styleConditions": [{
                "condition": f"params.data && params.data.week_id === '{date.fromisoformat(week_id).isoformat()}'",
                "style": {"backgroundColor": "#fff4ce", "fontWeight": "600"},
            }]},
            {"rowId": week_id, "rowPosition": "middle"},
            True,
            raw_rows,
            message,
        )

    @app.callback(
        Output("forecast-cases-graph", "figure", allow_duplicate=True),
        Output("forecast-section-title", "children", allow_duplicate=True),
        Output("forecast-calculation-message", "children", allow_duplicate=True),
        Output("forecast-applied-scope", "data", allow_duplicate=True),
        Output("current-forecast-note", "children", allow_duplicate=True),
        Output("forecast-days-graph", "figure", allow_duplicate=True),
        Input("forecast-sachverhalt", "value"),
        Input("forecast-year-filter", "value"),
        Input("forecast-stichtag", "date"),
        Input("forecast-result-code", "value"),
        prevent_initial_call=True,
    )
    def preview_forecast(sachverhalt, year, stichtag, result_code):
        try:
            target, year = forecast_parameters(sachverhalt, year, stichtag, result_code)
        except (TypeError, ValueError):
            return no_update, no_update, "Bitte gültige Prognoseparameter eingeben.", no_update, no_update, no_update

        try:
            with DATABASE_LOCK:
                dataset, result = calculate_forecast_for_scope(sachverhalt, year, target, result_code)
                if result["forecast"] is None:
                    return no_update, no_update, result["message"], no_update, no_update, no_update
                if target <= result["data_cutoff"]:
                    return no_update, no_update, invalid_forecast_deadline(result), no_update, no_update, no_update
            cases_figure, days_figure = build_anchor_forecast_figures(dataset, result, target.isoformat(), year)
        except Exception:
            logging.exception("Forecast preview failed")
            return no_update, no_update, "Die Vorschau konnte nicht berechnet werden.", no_update, no_update, no_update

        scope = {"year": year, "sv": sachverhalt, "stichtag": target.isoformat(), "result_code": result_code}
        return (
            cases_figure, f"Prognose für Fälle mit Bezug zum Ankerjahr {year} · Vorschau",
            "", scope, " (Die Vorschau wird nicht gespeichert.)", days_figure,
        )

    @app.callback(
        Output("forecast-cases-graph", "figure"),
        Output("forecast-section-title", "children"),
        Output("forecast-detail-grid", "rowData"),
        Output("current-forecast-run-id", "data", allow_duplicate=True),
        Output("current-forecast-note", "children"),
        Output("forecast-calculation-message", "children"),
        Output("forecast-applied-scope", "data"),
        Output("forecast-days-graph", "figure"),
        Input("forecast-calculate-btn", "n_clicks"),
        State("forecast-form-id", "data"),
        State("active-tab-store", "data"),
        State("forecast-sachverhalt", "value"),
        State("forecast-year-filter", "value"),
        State("forecast-stichtag", "date"),
        State("forecast-result-code", "value"),
        prevent_initial_call=True,
        running=[(Output("forecast-calculate-btn", "disabled"), True, False)],
    )
    def update_forecast_graph(n_clicks, form_id, tab, sachverhalt, year, stichtag, result_code):
        unchanged = (no_update,) * 5
        unchanged_values = (no_update,) * 2
        if tab != "tab-anchor-forecast" or not n_clicks or not form_id:
            return (*unchanged, no_update, *unchanged_values)

        with forecast_lock:
            if n_clicks <= last_forecast_click.get(form_id, 0):
                return (*unchanged, no_update, *unchanged_values)
            last_forecast_click[form_id] = n_clicks
            last_forecast_click.move_to_end(form_id)
            if len(last_forecast_click) > 1024:
                last_forecast_click.popitem(last=False)

            try:
                target, year = forecast_parameters(sachverhalt, year, stichtag, result_code)
            except (TypeError, ValueError):
                return (*unchanged, "Bitte gültige Prognoseparameter eingeben.", *unchanged_values)

            scope = {"year": year, "sv": sachverhalt, "stichtag": target.isoformat(), "result_code": result_code}
            try:
                with DATABASE_LOCK:
                    dataset, result = calculate_forecast_for_scope(sachverhalt, year, target, result_code)
                    if result["forecast"] is None:
                        return (*unchanged, result["message"], *unchanged_values)
                    if target <= result["data_cutoff"]:
                        return (
                            *unchanged,
                            invalid_forecast_deadline(result),
                            *unchanged_values,
                        )
                    run = ForecastRun.from_result(result, target, year, sachverhalt, result_code=result_code)
                    cases_figure, days_figure = build_anchor_forecast_figures(dataset, result, target.isoformat(), year)
                    values = forecast_values_data(
                        dataset, result, target.isoformat(), year, sachverhalt, run.created_at,
                        result_code=result_code, days_method=ANCHOR_YEAR_DAYS,
                    )
                    load_check = prepare_next_load_check(run, dataset, result)
                    history = save_forecast_run(run, values, load_check=load_check)
                    try:
                        refresh_forecast_value_comparisons([run.run_id])
                    except Exception:
                        logging.exception("Could not save Bestand DSO comparison for forecast %s", run.run_id)
                rows, _ = forecast_detail_grid_data(history, run.run_id)
            except Exception:
                logging.exception("Forecast calculation or persistence failed")
                return (*unchanged, "Die Prognose konnte nicht berechnet oder gespeichert werden.", *unchanged_values)

            return (
                cases_figure,
                f"Prognose für Fälle mit Bezug zum Ankerjahr {year}",
                rows,
                run.run_id,
                CURRENT_RUN_MESSAGE,
                "",
                scope,
                days_figure,
            )
