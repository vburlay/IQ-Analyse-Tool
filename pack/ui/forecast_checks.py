from datetime import timedelta

from dash import dcc, html
import pandas as pd
import plotly.graph_objects as go

from pack.services.forecast_check_service import load_forecast_checks
from pack.ui.styles import ACCENT, BG_COLOR, CHART_CARD_STYLE, SUBTITLE_STYLE, TEXT, TEXT_MUTED


METRICS = (("cases", "Neue Fälle", "Fälle"), ("days", "Neue Lückentage", "Tage"))
SERIES_COLORS = (ACCENT, "#7950a0", "#507d62", "#ac5f27")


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


def _chart(figure, title, axis_title, *, graph_id):
    figure.update_layout(
        title=dict(text=title, x=0.5, xanchor="center"),
        font=dict(size=14), paper_bgcolor=BG_COLOR, plot_bgcolor=BG_COLOR,
        margin=dict(l=75, r=25, t=80, b=65),
        legend=dict(orientation="h", x=0.5, xanchor="center", y=1.04, yanchor="bottom"),
        separators=",.", yaxis=dict(title=axis_title, automargin=True),
    )
    return dcc.Graph(
        id=graph_id, figure=figure,
        responsive=True,
        config={"displaylogo": False},
        style={"height": "380px", "flex": "1 1 380px", "minWidth": 0},
    )


def _chart_row(charts, *, row_key):
    return html.Div(charts, key=row_key, style={"display": "flex", "flexWrap": "wrap", "gap": "14px"})


def _first_check(data, key, title, unit, *, group):
    labels = data["ankerjahr"].map(lambda year: f"Ankerjahr {year}" if year else "Alle Ankerjahre").tolist()
    forecast = data[f"predicted_{key}"].tolist()
    actual = data[f"actual_{key}"].tolist()
    summary = [_difference(f, a, unit) for f, a in zip(forecast, actual)]
    dates = data["actual_ipl"].map(lambda day: "—" if pd.isna(day) else day.strftime("%d.%m.%Y"))
    fig = go.Figure()
    for name, values, color in (("Prognose", forecast, "#f28e2b"), ("Ist", actual, ACCENT)):
        fig.add_bar(
            name=name, x=labels, y=[None if pd.isna(v) else v for v in values],
            marker_color=color, text=[_number(v) if pd.notna(v) else "" for v in values],
            textposition="outside", cliponaxis=False,
            customdata=list(zip(dates, summary)),
            hovertemplate="%{x}<br>" + name + ": %{y:,.0f} " + unit
                          + "<br>SAP-Stand: %{customdata[0]}<br>%{customdata[1]}<extra></extra>",
        )
    fig.update_layout(barmode="group")
    available = [value for value in forecast + actual if pd.notna(value)]
    fig.update_yaxes(range=[0, max([1, *available]) * 1.22])
    return html.Div([
        _chart(fig, title, unit, graph_id=f"forecast-check-{group}-{key}"),
        html.Ul([html.Li(f"{label} · {value}") for label, value in zip(labels, summary)],
                style={"color": TEXT_MUTED, "margin": "0 0 12px"}),
    ], key=key, style={"flex": "1 1 380px", "minWidth": 0})


def _history_chart(data, key, title, unit, relative):
    fig = go.Figure()
    weeks = pd.date_range(data["target_week"].min(), data["target_week"].max(), freq="W-MON")
    for index, (year, rows) in enumerate(data.groupby("ankerjahr", sort=True)):
        rows = rows.set_index("target_week").reindex(weeks).rename_axis("target_week").reset_index()
        forecast, actual = rows[f"predicted_{key}"], rows[f"actual_{key}"]
        values = [_relative(f, a) if relative else a - f for f, a in zip(forecast, actual)]
        times = rows["actual_ipl"].map(lambda day: "—" if pd.isna(day) else day.strftime("%d.%m.%Y"))
        fig.add_scatter(
            x=rows["target_week"], y=values, mode="lines+markers", connectgaps=False,
            name=str(year) if year else "Alle Ankerjahre", line=dict(color=SERIES_COLORS[index % len(SERIES_COLORS)]),
            customdata=[(day, _difference(f, a, unit)) for day, f, a in zip(times, forecast, actual)],
            hovertemplate="Woche ab %{x|%d.%m.%Y}<br>SAP-Stand: %{customdata[0]}"
                          "<br>%{customdata[1]}<extra>%{fullData.name}</extra>",
        )
    fig.add_hline(y=0, line_color="#60758b", line_width=1)
    fig.update_xaxes(title="Woche ab", tickformat="%d.%m.%Y")
    fig.update_yaxes(ticksuffix=" %" if relative else "")
    return _chart(fig, title, "%" if relative else unit, graph_id=f"forecast-check-history-{key}")


def _scoped_checks(scope):
    return load_forecast_checks(
        scope["sv"], year=scope["year"], stichtag=scope["stichtag"], interval=scope["interval"] / 100,
    )


def forecast_check_charts(scope):
    data = _scoped_checks(scope)
    preview = scope.get("preview") if data.empty or scope.get("show_preview") else None
    preview_section = []
    if preview:
        year = scope["year"]
        week = pd.Timestamp(preview["week"])
        sunday = week + timedelta(days=6)
        preview_data = pd.DataFrame([{
            "ankerjahr": 0 if year == "all" else int(year),
            "actual_ipl": pd.NaT,
            "predicted_cases": preview["cases"], "predicted_days": preview["days"],
            "actual_cases": None, "actual_days": None,
        }])
        preview_section = [
            html.P(
                "Vorschau. Mit „Prognose berechnen“ wird die Wochenprognose für den SAP-Abgleich gespeichert.",
                style={"color": TEXT_MUTED},
            ),
            html.H4(f"Woche {week:%d.%m.%Y} bis {sunday:%d.%m.%Y}", style={"margin": "12px 0 0"}),
            _chart_row([_first_check(preview_data, *metric, group="preview") for metric in METRICS], row_key="preview"),
        ]
        if data.empty:
            return preview_section
        preview_section.append(html.H4("Gespeicherter SAP-Abgleich"))
    if data.empty:
        return html.P(
            "Für diese Auswahl liegt kein gespeicherter Vergleichslauf vor. "
            "Eine Wochenprognose kann bei der Berechnung gespeichert werden, "
            "wenn der SAP-Stand aktuell ist und die Zielwoche vollständig vor oder am Stichtag endet."
        )
    completed = data.loc[data["actual_ipl"].notna()]
    week = completed["target_week"].max() if not completed.empty else data["target_week"].max()
    latest = data.loc[data["target_week"] == week]
    sunday = week + timedelta(days=6)
    pending = data.loc[(data["target_week"] > week) & data["actual_ipl"].isna(), "target_week"]
    pending_note = (
        html.P(f"SAP-Ist ausstehend für die Woche ab {pending.max():%d.%m.%Y}.",
               style={"color": TEXT_MUTED})
        if not pending.empty else None
    )
    return preview_section + [
        html.H4(f"Woche {week:%d.%m.%Y} bis {sunday:%d.%m.%Y}", style={"margin": "12px 0 0"}),
        _chart_row([_first_check(latest, *metric, group="saved") for metric in METRICS], row_key="saved"),
        pending_note,
    ]


def forecast_check_history(scope, unit):
    data = _scoped_checks(scope)
    completed = data.loc[data["actual_ipl"].notna()]
    if data.empty and not scope.get("preview"):
        return None
    history = (
        _chart_row([_history_chart(completed, *metric, unit == "relative") for metric in METRICS],
                   row_key="history")
        if completed["target_week"].nunique() >= 2
        else html.P("Der Verlauf erscheint ab zwei abgeglichenen Wochen.", style={"color": TEXT_MUTED})
    )
    return [
        html.H4("Verlauf der Abweichungen", style={"margin": "14px 0 6px"}),
        history,
    ]


def forecast_check_panel():
    return html.Section([
        html.H3(
            "Wochenprognose und SAP-Ist", id="forecast-check-title",
            style={**SUBTITLE_STYLE, "marginTop": 0},
        ),
        html.P(
            "Neue Fälle und Lückentage nach erstem Ladedatum. "
            "Folgegründe 101, 106 und 107 sind ausgeschlossen. "
            "Je Ankerjahr und Woche wird der letzte verfügbare Prognoselauf vor dem Abgleich "
            "mit dem ersten SAP-Stand der Zielwoche verglichen. "
            "Die Abweichung in Prozent bezieht sich auf die Wochenprognose.",
            style={"color": TEXT_MUTED, "fontSize": "15px", "margin": "0 0 12px"},
        ),
        html.Div([
            html.Label("Einheit im Verlauf", htmlFor="forecast-check-unit", style={"marginRight": "12px"}),
            dcc.RadioItems(
                id="forecast-check-unit", value="absolute",
                options=[{"label": "Absolut", "value": "absolute"},
                         {"label": "In Prozent", "value": "relative"}],
                inline=True, labelStyle={"marginRight": "14px"},
                style={"display": "inline-block"},
            ),
        ]),
        html.Div(id="forecast-check-charts"),
        html.Div(id="forecast-check-history"),
    ], style={**CHART_CARD_STYLE, "color": TEXT}, **{"aria-labelledby": "forecast-check-title"})
