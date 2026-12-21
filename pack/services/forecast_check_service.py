from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pandas as pd

from pack.config import TABLE_RAW
from pack.data_access import database_connection, load_anchor_cohort_weekly_data
from pack.forecast_runs import ALL_ANCHOR_YEARS
from pack.services.forecast_service import calculate_stichtag_forecast


def _latest_ipl(connection):
    return connection.execute(f"""
        SELECT MAX(TRY_STRPTIME(CAST("/BIC/YBWRIPL" AS VARCHAR), '%Y%m%d'))::DATE
        FROM "{TABLE_RAW}"
    """).fetchone()[0]


def prepare_next_load_check(run, dataset=None, result=None):
    year = "all" if run.ankerjahr == ALL_ANCHOR_YEARS else run.ankerjahr
    with database_connection(read_only=True) as connection:
        base_ipl = _latest_ipl(connection)
        if dataset is None:
            dataset = load_anchor_cohort_weekly_data(
                run.sachverhalt, year, result_code=run.result_code, connection=connection,
            )
    if base_ipl is None or dataset.empty:
        return None

    target_week = base_ipl + timedelta(days=7 - base_ipl.weekday())
    if (target_week + timedelta(days=6) > run.stichtag
            or run.created_at.date() >= target_week + timedelta(days=7)
            or dataset["IPL_dt"].max().date() >= target_week):
        return None

    if result is None:
        result = calculate_stichtag_forecast(
            run.sachverhalt, run.stichtag.isoformat(), run.interval_level * 100 or None,
            year, dataset=dataset,
        )
    if result["forecast"] is None:
        return None

    increments = []
    for series in ("case_future", "future"):
        points = result[series].set_index("date")["forecast"].diff()
        increments.append(round(points.loc[pd.Timestamp(target_week)]))
    return (base_ipl, target_week, *increments)


def current_week_start():
    today = datetime.now(ZoneInfo("Europe/Berlin")).date()
    return today - timedelta(days=today.weekday())


def record_completed_weeks(scope):
    """Freeze available ELAD actuals once, when the comparison is viewed."""
    year, sv = scope["year"], scope["sv"]
    result_code = scope.get("result_code", "all")
    with database_connection() as connection:
        pending = connection.execute("""
            SELECT run_id, target_week,
                   COALESCE(json_extract_string(values_snapshot, '$.days_method'), 'sap')
            FROM forecast_load_checks JOIN forecast_runs USING (run_id)
            LEFT JOIN forecast_run_values USING (run_id)
            WHERE actual_cases IS NULL AND target_week < ?
              AND ankerjahr = ? AND sachverhalt = ? AND stichtag = CAST(? AS DATE)
              AND COALESCE(json_extract_string(values_snapshot, '$.result_code'), 'all') = ?
              AND NOT COALESCE(CAST(json_extract(values_snapshot, '$.exclude_followup_reasons') AS BOOLEAN), FALSE)
        """, [current_week_start(), ALL_ANCHOR_YEARS if year == "all" else year,
              sv, scope["stichtag"], result_code]).fetchall()
        if not pending:
            return

        # IPL is retained only as metadata about the source snapshot.
        ipl = _latest_ipl(connection)
        totals = {}
        for run_id, week, method in pending:
            if method not in totals:
                data = load_anchor_cohort_weekly_data(
                    sv, year, result_code=result_code, days_method=method, connection=connection,
                )
                totals[method] = {
                    row.IPL_dt.date(): (int(row.FAELLE), round(max(0, row.TAGEN)))
                    for row in data.itertuples() if pd.notna(row.IPL_dt) and row.FAELLE > 0
                }
            observed = totals[method].get(week)
            if observed is None:
                continue
            connection.execute("""
                UPDATE forecast_load_checks SET actual_ipl = ?, actual_cases = ?, actual_days = ?
                WHERE run_id = ? AND actual_cases IS NULL
            """, [ipl, *observed, run_id])


def load_forecast_checks(sachverhalt, *, year=None, stichtag=None, interval=None, unfiltered_only=False, result_code=None, days_method=None):
    year = ALL_ANCHOR_YEARS if year == "all" else year
    with database_connection(read_only=True) as connection:
        return connection.execute("""
            SELECT ankerjahr, target_week, actual_ipl, created_at,
                   predicted_cases, predicted_days, actual_cases, actual_days,
                   COALESCE(json_extract_string(values_snapshot, '$.days_method'), 'sap') AS days_method
            FROM forecast_load_checks JOIN forecast_runs USING (run_id)
            LEFT JOIN forecast_run_values USING (run_id)
            WHERE sachverhalt = ?
              AND (NOT ? OR NOT COALESCE(
                  CAST(json_extract(values_snapshot, '$.exclude_followup_reasons') AS BOOLEAN), FALSE
              ))
              AND (? IS NULL OR ankerjahr = ?)
              AND (? IS NULL OR forecast_runs.stichtag = CAST(? AS DATE))
              AND (? IS NULL OR interval_level = ?)
              AND (? IS NULL OR COALESCE(json_extract_string(values_snapshot, '$.result_code'), 'all') = ?)
              AND (? IS NULL OR COALESCE(json_extract_string(values_snapshot, '$.days_method'), 'sap') = ?)
            QUALIFY ROW_NUMBER() OVER (
                PARTITION BY ankerjahr, target_week
                ORDER BY (actual_cases IS NOT NULL) DESC, created_at DESC, run_id DESC
            ) = 1
            ORDER BY target_week, ankerjahr
        """, [sachverhalt, unfiltered_only, year, year, stichtag, stichtag, interval, interval, result_code, result_code, days_method, days_method]).df()
