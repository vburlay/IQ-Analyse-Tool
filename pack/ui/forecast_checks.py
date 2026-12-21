from datetime import timedelta

from dash import dcc, html
import pandas as pd

from pack.data_access import ANCHOR_YEAR_DAYS, FTAG_LABEL
from pack.services.forecast_check_service import current_week_start, load_forecast_checks, record_completed_weeks
from pack.ui.styles import CHART_CARD_STYLE, SUBTITLE_STYLE, TEXT, TEXT_MUTED


METRICS = (("cases", "Neue Fälle", "Fälle"), ("days", "Neue Lückentage", "Tage"))


def _days_method_label(method):
    return FTAG_LABEL if method == ANCHOR_YEAR_DAYS else "Lückentage aus SAP"


def _number(value, *, signed=False, decimals=0):
    if pd.isna(value):
        return "—"
    template = f"{value:+,.{decimals}f}" if signed and value else f"{value:,.{decimals}f}"
    return template.translate(str.maketrans(",.", ".,"))


def _relative(prediction, actual):
    if pd.isna(actual) or prediction == 0:
        return None
    return (actual - prediction) / prediction * 100


def _difference(prediction, actual, unit):
    if pd.isna(actual):
        return "Ist ausstehend"
    relative = _relative(prediction, actual)
    percentage = "Prognose = 0" if relative is None else f"{_number(relative, signed=True, decimals=1)} %"
    return f"Δ {_number(actual - prediction, signed=True)} {unit} ({percentage})"


def _chart_row(charts):
    return html.Div(charts, className="forecast-check-grid")


def _bar_row(label, display, width, color, *, left=0, centered=False, tooltip=None):
    return html.Div([
        html.Span(label),
        html.Span(
            html.Span(className=f"forecast-check-bar {color}",
                      style={"width": f"{width}%", "left": f"{left}%"}),
            className="forecast-check-track centered" if centered else "forecast-check-track",
            **{"aria-hidden": "true"},
        ),
        html.Strong(display),
    ], className="forecast-check-bar-row", title=tooltip)


def _first_check(data, key, title, unit, *, missing=False):
    row = data.iloc[0]
    forecast, actual = row[f"predicted_{key}"], row[f"actual_{key}"]
    observed = pd.notna(actual)
    limit = max(1, forecast, actual if observed else 0)
    lines = [_bar_row("Prognose", _number(forecast), 100 * forecast / limit, "forecast")]
    if observed:
        lines.append(_bar_row("Ist", _number(actual), 100 * actual / limit, "actual"))
    elif missing:
        lines.append(_bar_row("Ist", "—", 0, "actual"))
    summary = _difference(forecast, actual, unit) if observed else None
    return html.Div([
        html.Div([html.H4(title), html.Span(summary)], className="forecast-check-card-heading"),
        *lines,
    ], className="forecast-check-card")


def _history_chart(data, key, title, unit, relative):
    rows = data.sort_values("target_week")
    pairs = list(zip(rows[f"predicted_{key}"], rows[f"actual_{key}"]))
    deltas = [_relative(f, a) if relative else a - f for f, a in pairs]
    limit = max((abs(delta) for delta in deltas if pd.notna(delta)), default=0) or 1
    bars = []
    methods = rows["days_method"] if "days_method" in rows else ["sap"] * len(rows)
    for week, delta, (forecast, actual), method in zip(rows["target_week"], deltas, pairs, methods):
        available = pd.notna(delta)
        width = 50 * abs(delta) / limit if available else 0
        left = 50 - width if available and delta < 0 else 50
        suffix = "%" if relative else unit
        value = f"{_number(delta, signed=True, decimals=1 if relative else 0)} {suffix}" if available else "—"
        tooltip = (
            f"Prognose: {_number(forecast)} {unit} · SAP-Ist: {_number(actual)} {unit} "
            f"· Abweichung: {_number(actual - forecast, signed=True)} {unit}"
            + (f" · {_days_method_label(method)}" if key == "days" else "")
        )
        bars.append(_bar_row(
            week.strftime("%d.%m.%Y"), value, width, "actual", left=left, centered=True, tooltip=tooltip,
        ))
    return html.Div([
        html.H4(title),
        html.Div("0", className="forecast-check-zero", **{"aria-hidden": "true"}),
        *bars,
    ], className="forecast-check-card")


def _scoped_checks(scope):
    return load_forecast_checks(
        scope["sv"], year=scope["year"], stichtag=scope["stichtag"], result_code=scope.get("result_code", "all"),
        unfiltered_only=True,
    )


def _week_status(data):
    completed = data["actual_cases"].notna()
    overdue = ~completed & (data["target_week"] < pd.Timestamp(current_week_start()))
    return completed, overdue


def _default_week(data, completed):
    return data.loc[completed, "target_week"].max() if completed.any() else data["target_week"].max()


def forecast_check_weeks(scope):
    record_completed_weeks(scope)
    data = _scoped_checks(scope)
    if data.empty:
        return [], None, "", True
    completed, overdue = _week_status(data)
    options = [
        {
            "label": f"{row.target_week:%d.%m.%Y} · " + (
                "Abgeglichen" if completed.loc[row.Index] else
                "—" if overdue.loc[row.Index] else "SAP-Ist ausstehend"
            ),
            "value": row.target_week.date().isoformat(),
        }
        for row in data.sort_values("target_week", ascending=False).itertuples()
    ]
    count = int(completed.sum())
    label = "Zielwoche" if len(data) == 1 else "Zielwochen"
    summary = f"{count} von {len(data)} {label} abgeglichen"
    return options, _default_week(data, completed).date().isoformat(), summary, False


def forecast_check_charts(scope, selected_week=None):
    data = _scoped_checks(scope)
    if data.empty:
        return html.P("Für diese Auswahl ist keine Wochenprognose gespeichert. "
                      "Mit „Prognose berechnen“ speichern Sie einen neuen Lauf.")

    completed, missed = _week_status(data)
    requested = pd.to_datetime(selected_week, errors="coerce")
    week = requested if data["target_week"].eq(requested).any() else _default_week(data, completed)
    latest = data.loc[data["target_week"] == week]
    row = latest.iloc[0]
    sunday = week + timedelta(days=6)
    metadata = [f"Zielwoche {week:%d.%m.%Y}–{sunday:%d.%m.%Y}"]
    if pd.notna(row.actual_cases) and pd.isna(row.actual_ipl):
        metadata.append("Abgeglichen")
    elif pd.notna(row.actual_ipl):
        metadata.append(f"SAP-IPL {row.actual_ipl:%d.%m.%Y}")
    else:
        metadata.append("SAP-Ist —" if missed.loc[row.name] else "SAP-Ist ausstehend")
    metadata.append(_days_method_label(row.days_method))
    return [
        html.P(" · ".join(metadata), className="forecast-check-meta"),
        _chart_row([_first_check(latest, *metric, missing=missed.loc[row.name]) for metric in METRICS]),
    ]


def _accuracy_summary(completed):
    cards = []
    for key, title, unit in METRICS:
        deviations = (completed[f"actual_{key}"] - completed[f"predicted_{key}"]).dropna()
        cards.append(html.Div([
            html.H4(title),
            html.Div(f"Mittlerer absoluter Fehler: {_number(deviations.abs().mean(), decimals=1)} {unit}"),
            html.Div(f"Mittlere Abweichung: {_number(deviations.mean(), signed=True, decimals=1)} {unit}"),
            html.Div(f"Abgeglichene Wochen: {len(deviations)}", className="forecast-check-meta"),
        ], className="forecast-check-card"))
    return _chart_row(cards)


def forecast_check_history(scope, unit):
    data = _scoped_checks(scope)
    if data.empty:
        return None, True
    completed = data.loc[data["actual_cases"].notna()]
    can_show_history = completed["target_week"].nunique() >= 2
    history = (
        _chart_row([_history_chart(completed, *metric, unit == "relative") for metric in METRICS])
        if can_show_history
        else html.P("Der Verlauf erscheint ab zwei abgeglichenen Wochen.", style={"color": TEXT_MUTED})
    )
    return [
        *([
            html.H4("Prognosegüte", style={"margin": "14px 0 6px"}),
            *[
                html.Div([
                    html.P(_days_method_label(method), className="forecast-check-meta"),
                    _accuracy_summary(group),
                ])
                for method, group in completed.groupby("days_method", sort=False)
            ],
        ] if not completed.empty else []),
        html.H4("Abweichung von der Wochenprognose (SAP-Ist − Prognose)",
                style={"margin": "14px 0 6px"}),
        history,
    ], not can_show_history


def forecast_check_panel():
    return html.Section([
        html.H3(
            "Wochenprognose und SAP-Ist", id="forecast-check-title",
            style={**SUBTITLE_STYLE, "marginTop": 0},
        ),
        html.P(
            "Neue Fälle und Lückentage nach erstem Ladedatum. "
            "Abweichung in Prozent bezogen auf die Wochenprognose.",
            style={"color": TEXT_MUTED, "fontSize": "15px", "margin": "0 0 12px"},
        ),
        html.Div([
            html.Div(id="forecast-check-week-summary", role="status", className="forecast-check-meta"),
            dcc.Store(id="forecast-check-week-dates", data=[]),
            html.Div([
                html.Button("‹", id="forecast-check-prev-week", n_clicks=0,
                            className="forecast-week-arrow", **{"aria-label": "Vorherige Woche"}),
                dcc.Dropdown(id="forecast-check-week", options=[], value=None, clearable=False,
                             disabled=True, placeholder="Zielwoche auswählen"),
                html.Button("›", id="forecast-check-next-week", n_clicks=0,
                            className="forecast-week-arrow", **{"aria-label": "Nächste Woche"}),
            ], className="forecast-week-navigation"),
        ], id="forecast-check-week-picker", hidden=True, role="group",
           **{"aria-label": "Gespeicherte Zielwochen"}),
        html.Div(id="forecast-check-charts"),
        html.Div([
            html.Label("Einheit im Verlauf", htmlFor="forecast-check-unit", style={"marginRight": "12px"}),
            dcc.RadioItems(
                id="forecast-check-unit", value="absolute",
                options=[{"label": "Absolut", "value": "absolute"},
                         {"label": "In Prozent", "value": "relative"}],
                inline=True, labelStyle={"marginRight": "14px"},
                style={"display": "inline-block"},
            ),
        ], id="forecast-check-units", hidden=True, style={"marginTop": "14px"}),
        html.Div(id="forecast-check-history", className="forecast-check-history-scroll"),
    ], style={**CHART_CARD_STYLE, "color": TEXT}, **{"aria-labelledby": "forecast-check-title"})
