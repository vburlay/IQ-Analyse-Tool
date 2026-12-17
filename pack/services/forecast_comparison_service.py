"""Persist confirmed differences between forecast snapshots and Bestand DSO."""

import logging
from collections import defaultdict

import duckdb
import pandas as pd

from pack.data_access import DATABASE_LOCK, SAP_DAYS, load_forecast_actual_totals
from pack.forecast_runs import load_forecast_value_history, save_forecast_value_comparisons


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


def refresh_forecast_value_comparisons(run_ids=None):
    """Compare archived runs against one consistent local Bestand DSO."""
    with DATABASE_LOCK:
        comparisons = {}
        by_cohort = defaultdict(list)
        for run_id, _, snapshot in load_forecast_value_history(run_ids):
            comparisons[run_id] = {}
            cohort = (str(snapshot["year"]), snapshot["sv"], snapshot.get("exclude_followup_reasons", False),
                      snapshot.get("result_code", "all"), snapshot.get("days_method", SAP_DAYS))
            for row in snapshot["rows"]:
                if row["status"] == "Ist" and "start" in row and "end" in row:
                    by_cohort[cohort].append((run_id, row))

        complete = True
        for (year, sachverhalt, exclude_reasons, result_code, days_method), cohort_rows in by_cohort.items():
            periods = {(row["start"], row["end"]) for _, row in cohort_rows}
            try:
                actual = load_forecast_actual_totals(
                    periods, year, sachverhalt, exclude_followup_reasons=exclude_reasons, result_code=result_code, days_method=days_method,
                )
            except (duckdb.Error, ValueError, KeyError):
                complete = False
                logging.exception("Bestand DSO comparison failed for %s / %s", year, sachverhalt)
                for run_id, _ in cohort_rows:
                    comparisons.pop(run_id, None)
                continue
            for run_id, row in cohort_rows:
                differences = _forecast_value_differences(row, actual.get((row["start"], row["end"])))
                if differences:
                    comparisons[run_id][row["id"]] = differences

        save_forecast_value_comparisons(comparisons)
        return complete
