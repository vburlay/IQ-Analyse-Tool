from __future__ import annotations

from contextlib import contextmanager
from datetime import date
from threading import RLock
import time
from typing import Any, Optional

import duckdb
import pandas as pd

from pack.config import (
    ANALYSIS_START_YEAR,
    CASE_EXTRA_KEY_COLUMNS,
    CASE_KEY_COLUMNS,
    DB_PATH,
    DB_RETRIES,
    DB_RETRY_DELAY,
    TABLE_IPL_HISTORY,
    TABLE_RAW,
)


DATABASE_LOCK = RLock()
CASE_EXTRA_KEY_SQL = ", ".join(f'"{column}"' for column in CASE_EXTRA_KEY_COLUMNS)
CASE_EXTRA_KEY_SELECT = ", ".join(
    f'''CASE WHEN TRIM(CAST("{column}" AS VARCHAR)) = ''
         THEN NULL ELSE CAST("{column}" AS VARCHAR) END AS "{column}"'''
    for column in CASE_EXTRA_KEY_COLUMNS
)
EXCLUDED_FORECAST_REASONS = ("101", "106", "107")
FORECAST_REASON_SQL = """COALESCE(TRIM(CAST("/BIC/YBWRWVGRD" AS VARCHAR)), '')"""
FORECAST_REASON_LIST_SQL = ", ".join(f"'{code}'" for code in EXCLUDED_FORECAST_REASONS)

ANCHOR_YEAR_OVERLAP_SQL = '''CAST("/BIC/YBWRAVON" AS DATE) <= CAST(? AS DATE)
                             AND CAST("/BIC/YBWRABIS" AS DATE) >= CAST(? AS DATE)'''


SAP_DAYS = "sap"
ANCHOR_YEAR_DAYS = "ankerjahr"
FTAG_LABEL = "Lückentage im Ankerjahr (berechnet)"
SAP_DAYS_COLUMN = "/BIC/YBWRFTAGE"


def anchor_year_bounds(year):
    if year in (None, "all"):
        return ANALYSIS_START_YEAR, date.today().year
    return int(year), int(year)


def anchor_ftag_sql(year):
    first_year, last_year = anchor_year_bounds(year)
    start = 'TRY_CAST("/BIC/YBWRAVON" AS DATE)'
    end = 'TRY_CAST("/BIC/YBWRABIS" AS DATE)'
    return f"""CASE WHEN {start} IS NOT NULL AND {end} IS NOT NULL THEN
        GREATEST(0, DATE_DIFF('day', GREATEST({start}, DATE '{first_year:04d}-01-01'),
                              LEAST({end}, DATE '{last_year:04d}-12-31')) + 1)
    END"""


def forecast_days_column(days_method):
    return "ftag" if days_method == ANCHOR_YEAR_DAYS else SAP_DAYS_COLUMN


@contextmanager
def database_connection(*, read_only=False, path=None):
    with DATABASE_LOCK, duckdb.connect(path or DB_PATH, read_only=read_only) as connection:
        yield connection


def duck_query_df(
    sql: str,
    params: Optional[list[Any]] = None,
    retries: int = DB_RETRIES,
    delay: float = DB_RETRY_DELAY,
    read_only: bool = True,
) -> pd.DataFrame:
    """
    Execute SQL against DuckDB and return a pandas DataFrame.
    """
    last_error: Optional[Exception] = None

    for _ in range(retries):
        try:
            with database_connection(read_only=read_only) as connection:
                return connection.execute(sql, params or []).df()
        except Exception as exc:
            last_error = exc
            time.sleep(delay)

    if last_error is not None:
        raise last_error

    raise RuntimeError("DuckDB query failed without captured exception.")


def monitoring_archive_table():
    with database_connection(read_only=True) as connection:
        exists = connection.execute(
            "SELECT 1 FROM information_schema.tables WHERE table_name = ?", [TABLE_IPL_HISTORY],
        ).fetchone()
    return TABLE_IPL_HISTORY if exists else TABLE_RAW


def load_raw_weekly_data(year: int, sachverhalt: str = "all") -> pd.DataFrame:
    """Aggregate the row count and Lückentage by IPL in the selected year."""
    selected = str(sachverhalt or "all")
    sql = f"""
    WITH result_counts AS (
        SELECT
            STRFTIME(STRPTIME(CAST("/BIC/YBWRIPL" AS VARCHAR), '%Y%m%d'), '%Y-%m-%d') AS IPL,
            COALESCE(TRIM(CAST("/BIC/YBWRERGBN" AS VARCHAR)), '') AS result_code,
            SUM({anchor_ftag_sql(year)}) AS days,
            COUNT(*) AS records
        FROM {monitoring_archive_table()}
        WHERE (? = 'all' OR CAST("/BIC/YBWRSV" AS VARCHAR) = ?)
          AND CAST("/BIC/YBWRIPL" AS VARCHAR) BETWEEN ? AND ?
        GROUP BY IPL, result_code
    )
    SELECT IPL, SUM(days) AS TAGEN, SUM(records)::BIGINT AS DATENSAETZE,
           to_json(map(list(result_code), list(records))) AS ERGEBNISSE
    FROM result_counts
    GROUP BY IPL
    ORDER BY 1
    """
    df = duck_query_df(sql, [selected, selected, f"{year:04d}0101", f"{year:04d}1231"])

    if df.empty:
        return df

    out = df.copy()
    out["TAGEN"] = pd.to_numeric(out["TAGEN"], errors="coerce").fillna(0)
    out["IPL_dt"] = pd.to_datetime(out["IPL"], errors="coerce")
    return out


def load_anchor_monitoring_cases(year: int, *, raw: bool = False) -> pd.DataFrame:
    """Select every archived SAP row with an anchor period overlapping the year."""
    source = monitoring_archive_table()
    source_fields = "*," if raw else ""
    return duck_query_df(
        f'''
        SELECT
            {source_fields}
            CAST("/BIC/YBWRELAD" AS DATE) AS first_load,
            CAST("/BIC/YBWRSV" AS VARCHAR) AS SV,
            CAST("/BIC/YBWRERGBN" AS VARCHAR) AS Ergebnis,
            {anchor_ftag_sql(year)} AS days
        FROM "{source}"
        WHERE {ANCHOR_YEAR_OVERLAP_SQL}
        ''',
        [f"{year}-12-31", f"{year}-01-01"],
    )


def load_anchor_cohort_weekly_data(
    sachverhalt: str = "all",
    anchor_year: int | str | None = "all",
    *,
    exclude_followup_reasons: bool = False,
    result_code: str = "all",
    days_method: str = SAP_DAYS,
    connection=None,
) -> pd.DataFrame:
    """Load unique anchor-overlap cases grouped by their erstes Ladedatum."""
    selected_sachverhalt = str(sachverhalt or "all")
    params: list[Any] = []
    sachverhalt_filter = ""
    if selected_sachverhalt != "all":
        sachverhalt_filter = 'AND CAST("/BIC/YBWRSV" AS VARCHAR) = ?'
        params.append(selected_sachverhalt)
    if anchor_year not in (None, "all"):
        selected_year = int(anchor_year)
        anchor_filter = f'''
          AND CAST("/BIC/YBWRAVON" AS DATE) <= DATE '{selected_year}-12-31'
          AND CAST("/BIC/YBWRABIS" AS DATE) >= DATE '{selected_year}-01-01'
        '''
    else:
        anchor_filter = f"""AND CAST("/BIC/YBWRABIS" AS DATE) >= DATE '{ANALYSIS_START_YEAR}-01-01'"""

    reason_select = (
        f", {FORECAST_REASON_SQL} AS followup_reason"
        if exclude_followup_reasons else ""
    )
    reason_aggregate = (
        ", ARG_MAX(followup_reason, ipl_datum) AS followup_reason"
        if exclude_followup_reasons else ""
    )
    reason_filter = (
        f"WHERE followup_reason NOT IN ({FORECAST_REASON_LIST_SQL})" if exclude_followup_reasons else ""
    )

    result_filter = ""
    if result_code != "all":
        result_filter = "AND ARG_MAX(COALESCE(TRIM(Ergebnis), ''), ipl_datum) = ?"
        params.append(result_code)

    days_sql = (anchor_ftag_sql(anchor_year) if days_method == ANCHOR_YEAR_DAYS
                else 'TRY_CAST("/BIC/YBWRFTAGE" AS DOUBLE)')
    sql = f'''
    WITH selected AS (
        SELECT
            "/B99/S_BWPKKD" AS bw_case_id,
            CAST("/BIC/YBWRAVON" AS DATE) AS ankerbeginn,
            {CASE_EXTRA_KEY_SELECT},
            CAST("/BIC/YBWRELAD" AS DATE) AS erstes_ladedatum,
            {days_sql} AS lueckentage,
            STRPTIME(CAST("/BIC/YBWRIPL" AS VARCHAR), '%Y%m%d') AS ipl_datum
            , CAST("/BIC/YBWRERGBN" AS VARCHAR) AS Ergebnis
            {reason_select}
        FROM {TABLE_RAW}
        WHERE TRUE
        {sachverhalt_filter}
        {anchor_filter}
    ), latest_cases AS (
        SELECT
            bw_case_id,
            ankerbeginn,
            ANY_VALUE(erstes_ladedatum) AS erstes_ladedatum,
            MAX(erstes_ladedatum) AS latest_load_date,
            ARG_MAX(lueckentage, ipl_datum) AS lueckentage
            {reason_aggregate}
        FROM selected
        GROUP BY bw_case_id, ankerbeginn, {CASE_EXTRA_KEY_SQL}
        HAVING TRUE {result_filter}
    )
    SELECT
        STRFTIME(
            DATE_TRUNC('week', erstes_ladedatum),
            '%Y-%m-%d'
        ) AS IPL,
        SUM(lueckentage) AS TAGEN,
        COUNT(*) AS FAELLE,
        MAX(latest_load_date) AS data_cutoff
    FROM latest_cases
    {reason_filter}
    GROUP BY 1
    ORDER BY 1
    '''
    df = duck_query_df(sql, params) if connection is None else connection.execute(sql, params).df()
    if df.empty:
        return df

    out = df.copy()
    out["TAGEN"] = pd.to_numeric(out["TAGEN"], errors="coerce").fillna(0)
    out["FAELLE"] = pd.to_numeric(out["FAELLE"], errors="coerce").fillna(0).astype(int)
    out["IPL_dt"] = pd.to_datetime(out["IPL"], errors="coerce")
    return out


def load_anchor_cohort_case_data(
    sachverhalt: str = "all",
    anchor_year: int | str | None = "all",
    *,
    exclude_followup_reasons: bool = False,
    result_code: str = "all",
    days_method: str = SAP_DAYS,
) -> pd.DataFrame:
    """Return one latest record per selected case for diagnostics."""
    selected_sachverhalt = str(sachverhalt or "all")
    params: list[Any] = []
    sachverhalt_filter = ""
    if selected_sachverhalt != "all":
        sachverhalt_filter = 'AND CAST("/BIC/YBWRSV" AS VARCHAR) = ?'
        params.append(selected_sachverhalt)

    anchor_filter = f"""AND CAST("/BIC/YBWRABIS" AS DATE) >= DATE '{ANALYSIS_START_YEAR}-01-01'"""
    if anchor_year not in (None, "all"):
        selected_year = int(anchor_year)
        anchor_filter = f'''
          AND CAST("/BIC/YBWRAVON" AS DATE) <= DATE '{selected_year}-12-31'
          AND CAST("/BIC/YBWRABIS" AS DATE) >= DATE '{selected_year}-01-01'
        '''

    reason_select = f", {FORECAST_REASON_SQL} AS followup_reason" if exclude_followup_reasons else ""
    reason_filter = (
        f"AND ARG_MAX(followup_reason, ipl_datum) NOT IN ({FORECAST_REASON_LIST_SQL})"
        if exclude_followup_reasons else ""
    )
    result_filter = ""
    if result_code != "all":
        result_filter = "AND ARG_MAX(COALESCE(TRIM(Ergebnis), ''), ipl_datum) = ?"
        params.append(result_code)

    days_sql = (anchor_ftag_sql(anchor_year) if days_method == ANCHOR_YEAR_DAYS
                else 'TRY_CAST("/BIC/YBWRFTAGE" AS DOUBLE)')
    sql = f'''
    WITH selected AS (
        SELECT
            "/B99/S_BWPKKD" AS bw_case_id,
            CAST("/BIC/YBWRAVON" AS DATE) AS ankerbeginn,
            {CASE_EXTRA_KEY_SELECT},
            CAST("/BIC/YBWRELAD" AS DATE) AS erstes_ladedatum,
            {days_sql} AS lueckentage,
            STRPTIME(CAST("/BIC/YBWRIPL" AS VARCHAR), '%Y%m%d') AS ipl_datum
            , CAST("/BIC/YBWRERGBN" AS VARCHAR) AS Ergebnis
            {reason_select}
        FROM {TABLE_RAW}
        WHERE TRUE
        {sachverhalt_filter}
        {anchor_filter}
    )
    SELECT
        bw_case_id,
        ankerbeginn,
        {CASE_EXTRA_KEY_SQL},
        ANY_VALUE(erstes_ladedatum) AS erstes_ladedatum,
        ARG_MAX(lueckentage, ipl_datum) AS lueckentage
    FROM selected
    GROUP BY bw_case_id, ankerbeginn, {CASE_EXTRA_KEY_SQL}
    HAVING TRUE {reason_filter} {result_filter}
    ORDER BY erstes_ladedatum, bw_case_id, ankerbeginn
    '''
    df = duck_query_df(sql, params)
    if not df.empty:
        df["erstes_ladedatum"] = pd.to_datetime(df["erstes_ladedatum"], errors="coerce")
        df["lueckentage"] = pd.to_numeric(df["lueckentage"], errors="coerce")
    return df


def load_anchor_year_diagnostics(anchor_year: int) -> pd.DataFrame:
    """Return the unique overlap cohort with a transparent selection reason."""
    selected_year = int(anchor_year)
    sql = f'''
    WITH selected AS (
        SELECT
            "/B99/S_BWPKKD" AS bw_case_id,
            CAST("/BIC/YBWRAVON" AS DATE) AS ankerbeginn,
            {CASE_EXTRA_KEY_SELECT},
            CAST("/BIC/YBWRABIS" AS DATE) AS ankerende,
            CAST("/BIC/YBWRELAD" AS DATE) AS erstes_ladedatum,
            STRPTIME(CAST("/BIC/YBWRIPL" AS VARCHAR), '%Y%m%d') AS ipl_datum
        FROM {TABLE_RAW}
        WHERE CAST("/BIC/YBWRAVON" AS DATE) <= DATE '{selected_year}-12-31'
          AND CAST("/BIC/YBWRABIS" AS DATE) >= DATE '{selected_year}-01-01'
    ), latest_cases AS (
        SELECT
            bw_case_id,
            ankerbeginn,
            {CASE_EXTRA_KEY_SQL},
            ARG_MAX(ankerende, ipl_datum) AS ankerende,
            ANY_VALUE(erstes_ladedatum) AS erstes_ladedatum
        FROM selected
        GROUP BY bw_case_id, ankerbeginn, {CASE_EXTRA_KEY_SQL}
    )
    SELECT
        bw_case_id AS "/B99/S_BWPKKD",
        ankerbeginn AS "/BIC/YBWRAVON",
        {CASE_EXTRA_KEY_SQL},
        ankerbeginn,
        ankerende,
        erstes_ladedatum,
        CASE
            WHEN EXTRACT(YEAR FROM ankerbeginn) = {selected_year}
                THEN 'Ankerbeginn im Jahr {selected_year}'
            WHEN ankerbeginn < DATE '{selected_year}-01-01'
                THEN 'Ankerbeginn vor {selected_year}; Ankerende überschneidet {selected_year}'
            ELSE 'Sonstiger Überschneidungsfall'
        END AS "grund_der_auswahl"
    FROM latest_cases
    ORDER BY ankerbeginn, erstes_ladedatum
    '''
    return duck_query_df(sql)


def get_latest_elad_value() -> str:
    """Return the latest erstes Ladedatum as an ISO date string."""
    sql = f'SELECT MAX(CAST("/BIC/YBWRELAD" AS DATE)) AS max_elad FROM {TABLE_RAW}'
    df = duck_query_df(sql)

    if df.empty:
        return "—"

    value = df.iloc[0]["max_elad"]
    if pd.isna(value):
        return "—"

    dt = pd.to_datetime(value, errors="coerce")
    if pd.notna(dt):
        return str(dt.date())

    return str(value)


def get_latest_ipl_value() -> str:
    """Return the latest IPL snapshot date as an ISO date string."""
    sql = f'SELECT MAX(CAST("/BIC/YBWRIPL" AS VARCHAR)) AS max_ipl FROM {TABLE_RAW}'
    df = duck_query_df(sql)

    if df.empty:
        return "—"

    value = df.iloc[0]["max_ipl"]
    if pd.isna(value):
        return "—"

    dt = pd.to_datetime(str(value), format="%Y%m%d", errors="coerce")
    return str(dt.date()) if pd.notna(dt) else str(value)


def load_anomaly_raw_records(
    week, anchor_year, sachverhalt, expected_cases, expected_days, *, exclude_followup_reasons=False, result_code="all", days_method=SAP_DAYS,
):
    """Return unaggregated latest source records matching the selected weekly cohort.

    Exact duplicate snapshots are represented once. Conflicting latest records
    cannot be resolved from the graph context and are reported to the caller.
    """
    week_start = pd.Timestamp(week).normalize()
    if week_start.weekday() != 0:
        raise ValueError("Die ausgewählte Anomalie muss eine Kalenderwoche bezeichnen.")
    return load_forecast_actual_records(
        week_start, week_start + pd.Timedelta(days=7), anchor_year, sachverhalt,
        expected_cases, expected_days, exclude_followup_reasons=exclude_followup_reasons, result_code=result_code, days_method=days_method,
    )


def load_forecast_actual_records(
    start, end, anchor_year, sachverhalt, expected_cases, expected_days, *, exclude_followup_reasons=False, result_code="all", days_method=SAP_DAYS,
):
    result = load_current_forecast_actual_records(
        start, end, anchor_year, sachverhalt, exclude_followup_reasons=exclude_followup_reasons, result_code=result_code, days_method=days_method,
    )
    days = pd.to_numeric(result[forecast_days_column(days_method)], errors="raise").sum()
    if len(result) != int(expected_cases) or abs(float(days) - float(expected_days)) > 0.001:
        raise ValueError(
            "Rohdaten und ausgewählter Istwert stimmen nicht überein. "
            "Bitte die Prognose mit dem aktuellen Datenstand erneut berechnen."
        )
    return result


def load_current_forecast_actual_records(start, end, anchor_year, sachverhalt, *, exclude_followup_reasons=False, result_code="all", days_method=SAP_DAYS):
    source = _load_forecast_actual_source(anchor_year, sachverhalt, days_method)
    in_period = source["_load"].lt(pd.Timestamp(end))
    if start is not None:
        in_period &= source["_load"].ge(pd.Timestamp(start))
    return _forecast_actual_records(source.loc[in_period], exclude_followup_reasons, result_code, days_method)


def load_forecast_actual_totals(periods, anchor_year, sachverhalt, *, exclude_followup_reasons=False, result_code="all", days_method=SAP_DAYS):
    """Summarize the same source records used by Bestand DSO for each period."""
    source = _load_forecast_actual_source(anchor_year, sachverhalt, days_method).sort_values("_load", kind="stable")
    dates = source["_load"]
    totals = {}
    for start, end in periods:
        try:
            end_date = pd.Timestamp(end)
            if pd.isna(end_date):
                continue
            first = 0 if start is None else dates.searchsorted(pd.Timestamp(start))
            last = dates.searchsorted(end_date)
            if first >= last:
                continue
            records = _forecast_actual_records(source.iloc[first:last], exclude_followup_reasons, result_code, days_method)
            if not records.empty:
                days = pd.to_numeric(records[forecast_days_column(days_method)], errors="raise").sum()
                totals[start, end] = (len(records), days)
        except ValueError:
            # Bestand DSO reports invalid or ambiguous records for this period.
            continue
    return totals


def _load_forecast_actual_source(anchor_year, sachverhalt, days_method):
    from pack.config import RAW_BESTAND_COLUMNS

    params = []
    filters = []
    if sachverhalt != "all":
        filters.append('CAST("/BIC/YBWRSV" AS VARCHAR) = ?')
        params.append(str(sachverhalt))
    if anchor_year != "all":
        year = int(anchor_year)
        filters.extend([
            'CAST("/BIC/YBWRAVON" AS DATE) <= CAST(? AS DATE)',
            'CAST("/BIC/YBWRABIS" AS DATE) >= CAST(? AS DATE)',
        ])
        params.extend([f"{year}-12-31", f"{year}-01-01"])
    else:
        filters.append('CAST("/BIC/YBWRABIS" AS DATE) >= CAST(? AS DATE)')
        params.append(f"{ANALYSIS_START_YEAR}-01-01")
    columns = ", ".join(f'"{column}"' for column in RAW_BESTAND_COLUMNS)
    if days_method == ANCHOR_YEAR_DAYS:
        columns += f", {anchor_ftag_sql(anchor_year)} AS ftag"
    where = " AND ".join(filters) or "TRUE"
    source = duck_query_df(f'SELECT {columns} FROM {TABLE_RAW} WHERE {where}', params)
    keys = list(CASE_KEY_COLUMNS)
    source["_anchor"] = pd.to_datetime(source[keys[1]], errors="raise")
    source["_load"] = pd.to_datetime(source["/BIC/YBWRELAD"], errors="raise")
    source["_ipl"] = pd.to_datetime(source["/BIC/YBWRIPL"].astype(str), format="%Y%m%d", errors="raise")
    for column in CASE_EXTRA_KEY_COLUMNS:
        values = source[column].astype("string")
        source[column] = values.mask(values.str.strip().eq("").fillna(False))
    source = source.loc[source["_load"].notna()].copy()
    group_keys = [keys[0], "_anchor", *CASE_EXTRA_KEY_COLUMNS]
    source["_load_counts"] = source.groupby(group_keys, dropna=False)["_load"].transform("nunique")

    # Periods are selected by load date. Resolve latest snapshots within each
    # date, while retaining invalid groups so every affected period reports them.
    keys_by_load = [*group_keys, "_load"]
    latest = source.groupby(keys_by_load, dropna=False)["_ipl"].transform("max")
    unresolved_loads = source["_load_counts"].gt(1)
    source = source.loc[source["_ipl"].eq(latest) | unresolved_loads].drop_duplicates(
        subset=list(RAW_BESTAND_COLUMNS),
    ).copy()
    source["_ipl_conflict"] = source.duplicated(keys_by_load)
    return source


def _forecast_actual_records(cohort, exclude_followup_reasons, result_code, days_method):
    from pack.config import RAW_BESTAND_COLUMNS

    if cohort["_load_counts"].gt(1).any():
        raise ValueError("Erstes Ladedatum ist je Fallschlüssel nicht eindeutig. Eine genaue Zuordnung ist nicht möglich.")
    if cohort["_ipl_conflict"].any():
        raise ValueError(
            "Mehrere unterschiedliche Rohdatensätze im letzten IPL je Fall. "
            "Für eine eindeutige Auswahl fehlt ein zusätzlicher Quellschlüssel."
        )
    columns = list(RAW_BESTAND_COLUMNS)
    if days_method == ANCHOR_YEAR_DAYS:
        columns.append("ftag")
    result = cohort.loc[:, columns]
    if exclude_followup_reasons:
        reasons = result["/BIC/YBWRWVGRD"].astype("string").str.strip()
        result = result.loc[~reasons.isin(EXCLUDED_FORECAST_REASONS)]
    if result_code != "all":
        result = result.loc[result["/BIC/YBWRERGBN"].astype("string").str.strip().eq(result_code)]
    return result
