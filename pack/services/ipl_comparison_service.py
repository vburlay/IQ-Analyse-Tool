"""Read-only comparison of two IPL dates in the current SAP delivery."""

from datetime import date

from pack.config import CASE_KEY_COLUMNS, RAW_BESTAND_COLUMNS, TABLE_RAW
from pack.data_access import anchor_ftag_sql, database_connection


CASE_FIELDS = ("case_id", "anchor_start", "iqbps", "bpf")
IPL = '"/BIC/YBWRIPL"'
SV = '"/BIC/YBWRSV"'
RAW_COLUMNS = ", ".join(f'"{column}"' for column in RAW_BESTAND_COLUMNS)
KEY = ", ".join(CASE_FIELDS)
KEY_JSON = "to_json(list_value(case_id, anchor_start::VARCHAR, iqbps, bpf))::VARCHAR"
CASE_ID, ANCHOR_START, IQBPS, BPF = (f'"{column}"' for column in CASE_KEY_COLUMNS)
KEY_SELECT = f"""
    CASE WHEN trim({CASE_ID}::VARCHAR) <> '' THEN {CASE_ID}::VARCHAR END AS case_id,
    try_cast({ANCHOR_START} AS DATE) AS anchor_start,
    CASE WHEN trim({IQBPS}::VARCHAR) <> '' THEN {IQBPS}::VARCHAR END AS iqbps,
    CASE WHEN trim({BPF}::VARCHAR) <> '' THEN {BPF}::VARCHAR END AS bpf
"""
CATEGORIES = {
    "new": "Nur neuer IPL · ELAD im Vergleichszeitraum",
    "earlier": "Nur neuer IPL · früheres ELAD",
    "unknown": "Nur neuer IPL · ELAD unklar",
    "increase": "Bekannte Fälle mit Zuwachs",
    "decrease": "Bekannte Fälle mit Rückgang",
    "old": "Nur älterer IPL",
    "scope": "Wechsel in oder aus der Auswahl",
    "unchanged": "Gleiche Anzahl Lückentage",
    "invalid": "Nicht eindeutig vergleichbar",
}

PAIR_SQL = f"""
WITH selected_ipl AS (
    SELECT DISTINCT {RAW_COLUMNS}
    FROM {TABLE_RAW}
    WHERE {IPL} IN ($older, $newer)
), records AS (
    SELECT {KEY_SELECT}, {IPL} AS ipl, {SV} AS sv,
           {{days_sql}} AS days,
           coalesce(try_cast("/BIC/YBWRELAD" AS DATE),
                    try_strptime("/BIC/YBWRELAD"::VARCHAR, '%Y%m%d')::DATE) AS elad,
           ($sv = 'all' OR coalesce({SV} = $sv, false))
           AND ($year = 'all' OR coalesce(
                try_cast({ANCHOR_START} AS DATE) <= try_cast($year || '-12-31' AS DATE)
                AND try_cast("/BIC/YBWRABIS" AS DATE) >= try_cast($year || '-01-01' AS DATE),
                false
           )) AS in_scope
    FROM selected_ipl
), per_case AS (
    SELECT {KEY}, ipl, any_value(sv) AS sv, any_value(elad) AS elad,
           any_value(days) AS days, bool_or(in_scope) AS in_scope,
           count(*) <> 1 OR count(days) <> 1 OR case_id IS NULL OR anchor_start IS NULL AS invalid
    FROM records
    GROUP BY {KEY}, ipl
), pair AS (
    SELECT coalesce(a.case_id, b.case_id) AS case_id,
           coalesce(a.anchor_start, b.anchor_start) AS anchor_start,
           coalesce(a.iqbps, b.iqbps) AS iqbps, coalesce(a.bpf, b.bpf) AS bpf,
           a.ipl AS old_ipl, b.ipl AS new_ipl, a.sv AS old_sv, b.sv AS new_sv,
           coalesce(b.elad, a.elad) AS elad,
           a.days AS old_record_days, b.days AS new_record_days,
           CASE WHEN a.in_scope THEN a.days END AS old_days,
           CASE WHEN b.in_scope THEN b.days END AS new_days,
           coalesce(a.in_scope, false) AS old_in_scope, coalesce(b.in_scope, false) AS new_in_scope,
           coalesce(a.invalid, false) OR coalesce(b.invalid, false) AS invalid
    FROM (SELECT * FROM per_case WHERE ipl = $older) a
    FULL OUTER JOIN (SELECT * FROM per_case WHERE ipl = $newer) b
      ON {" AND ".join(f"a.{key} IS NOT DISTINCT FROM b.{key}" for key in CASE_FIELDS)}
    WHERE a.in_scope OR b.in_scope
), comparison AS (
    SELECT {KEY_JSON} AS case_key, case_id, anchor_start, iqbps, bpf, old_sv, new_sv, elad,
           old_in_scope, new_in_scope,
           CASE WHEN NOT invalid THEN old_record_days END AS old_record_days,
           CASE WHEN NOT invalid THEN new_record_days END AS new_record_days,
           CASE WHEN NOT invalid THEN old_days END AS old_days,
           CASE WHEN NOT invalid THEN new_days END AS new_days,
           CASE WHEN NOT invalid THEN coalesce(new_days, 0) - coalesce(old_days, 0) END AS delta,
           CASE
             WHEN invalid THEN 'invalid'
             WHEN old_ipl IS NULL THEN CASE
               WHEN elad IS NULL OR elad > strptime($newer, '%Y%m%d')::DATE THEN 'unknown'
               WHEN elad > strptime($older, '%Y%m%d')::DATE THEN 'new'
               ELSE 'earlier'
             END
             WHEN new_ipl IS NULL THEN 'old'
             WHEN old_in_scope <> new_in_scope THEN 'scope'
             WHEN new_days > old_days THEN 'increase'
             WHEN new_days < old_days THEN 'decrease'
             ELSE 'unchanged'
           END AS category
    FROM pair
)
"""


def list_ipl_dates():
    with database_connection(read_only=True) as db:
        return [value for (value,) in db.execute(f"""
            SELECT DISTINCT strftime(try_strptime({IPL}::VARCHAR, '%Y%m%d'), '%Y-%m-%d') AS value
            FROM {TABLE_RAW} WHERE value IS NOT NULL ORDER BY value DESC
        """).fetchall()]


def _parameters(older, newer, sv, year):
    older_date, newer_date = date.fromisoformat(older), date.fromisoformat(newer)
    if older_date >= newer_date:
        raise ValueError("Der ältere IPL muss vor dem neueren IPL liegen.")
    return {"older": older_date.strftime("%Y%m%d"), "newer": newer_date.strftime("%Y%m%d"),
            "sv": str(sv), "year": str(year)}


def _comparison_sql(year):
    if year in (None, "all"):
        raise ValueError("Für den IPL-Vergleich bitte ein Ankerjahr auswählen.")
    return PAIR_SQL.format(days_sql=anchor_ftag_sql(year))


def summarize_ipl_comparison(older, newer, sv, year):
    params = _parameters(older, newer, sv, year)
    with database_connection(read_only=True) as db:
        available = db.execute(f"""
            SELECT count(DISTINCT {IPL}) FROM {TABLE_RAW} WHERE {IPL} IN (?, ?)
        """, [params["older"], params["newer"]]).fetchone()[0]
        if available != 2:
            raise ValueError("Die gewählten IPL sind im aktuellen SAP-Import nicht verfügbar.")
        return db.execute(_comparison_sql(year) + """
            SELECT category, count(*) AS cases,
                   countif(category <> 'invalid' AND old_in_scope) AS old_cases,
                   countif(category <> 'invalid' AND new_in_scope) AS new_cases,
                   coalesce(sum(old_days), 0) AS old_days, coalesce(sum(new_days), 0) AS new_days,
                   sum(delta) AS delta
            FROM comparison GROUP BY category
        """, params).fetchall()


def load_ipl_comparison_page(older, newer, sv, year, category, start, end):
    params = _parameters(older, newer, sv, year)
    params.update(category=category, start=start, size=end - start)
    with database_connection(read_only=True) as db:
        return db.execute(_comparison_sql(year) + """
            SELECT case_key, case_id, anchor_start, iqbps, bpf, old_sv, new_sv, elad,
                   old_record_days AS old_days, new_record_days AS new_days,
                   old_in_scope, new_in_scope, delta, category
            FROM comparison WHERE ($category IS NULL OR category = $category)
            ORDER BY abs(delta) DESC NULLS LAST, case_key
            LIMIT $size OFFSET $start
        """, params).df()


def load_ipl_case_records(older, newer, case_key, *, year=None):
    params = _parameters(older, newer, "all", "all")
    ftag_column = f", {anchor_ftag_sql(year)} AS ftag" if year is not None else ""
    with database_connection(read_only=True) as db:
        return db.execute(f"""
            WITH cases AS (
                SELECT DISTINCT {RAW_COLUMNS}, {KEY_SELECT}
                FROM {TABLE_RAW} WHERE {IPL} IN ($older, $newer)
            )
            SELECT {RAW_COLUMNS}{ftag_column} FROM cases WHERE {KEY_JSON} = $case_key ORDER BY {IPL}
        """, {"older": params["older"], "newer": params["newer"], "case_key": case_key}).df()
