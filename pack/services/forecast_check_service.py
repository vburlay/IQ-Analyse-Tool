from datetime import timedelta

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



def record_next_load_actuals(connection):
    """Freeze the first matching SAP delivery in the same transaction as its import."""
    actual_ipl = _latest_ipl(connection)
    if actual_ipl is None:
        return
    latest_first_load = connection.execute(f"""
        SELECT MAX(CAST("/BIC/YBWRELAD" AS DATE)) FROM "{TABLE_RAW}"
    """).fetchone()[0]
    if latest_first_load is None:
        return

    # A delivery must reach the end of the target week and contain first-load
    # dates from that week or later before a missing cohort can count as zero.
    latest_eligible_week = min(actual_ipl - timedelta(days=6), latest_first_load)
    pending = connection.execute("""
        SELECT run_id, ankerjahr, sachverhalt, target_week,
               COALESCE(CAST(json_extract(values_snapshot, '$.exclude_followup_reasons') AS BOOLEAN), FALSE),
               COALESCE(json_extract_string(values_snapshot, '$.result_code'), 'all'),
               COALESCE(json_extract_string(values_snapshot, '$.days_method'), 'sap')
        FROM forecast_load_checks
        JOIN forecast_runs USING (run_id)
        LEFT JOIN forecast_run_values USING (run_id)
        WHERE actual_ipl IS NULL AND base_ipl < ? AND target_week <= ?
    """, [actual_ipl, latest_eligible_week]).fetchall()
    totals = {}
    for run_id, year, sachverhalt, target_week, legacy_filter, result_code, days_method in pending:
        year = "all" if year == ALL_ANCHOR_YEARS else year
        scope = (year, sachverhalt, legacy_filter, result_code, days_method)
        if scope not in totals:
            data = load_anchor_cohort_weekly_data(
                sachverhalt, year, exclude_followup_reasons=legacy_filter, result_code=result_code, days_method=days_method, connection=connection,
            )
            totals[scope] = data.set_index("IPL_dt") if not data.empty else data
        weekly = totals[scope]
        observed = weekly.loc[weekly.index == pd.Timestamp(target_week)]
        cases = int(observed["FAELLE"].sum())
        days = round(observed["TAGEN"].clip(lower=0).sum())
        connection.execute("""
            UPDATE forecast_load_checks
            SET actual_ipl = ?, actual_cases = ?, actual_days = ?
            WHERE run_id = ?
        """, [actual_ipl, cases, days, run_id])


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
                ORDER BY (actual_ipl IS NOT NULL) DESC, created_at DESC, run_id DESC
            ) = 1
            ORDER BY target_week, ankerjahr
        """, [sachverhalt, unfiltered_only, year, year, stichtag, stichtag, interval, interval, result_code, result_code, days_method, days_method]).df()
