import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import duckdb
import pandas as pd
from dash import Dash

from pack.config import CASE_KEY_COLUMNS, RAW_BESTAND_COLUMNS
from pack.data_access import (
    ANCHOR_YEAR_DAYS, anchor_ftag_sql,
    load_anchor_cohort_weekly_data, load_anchor_year_diagnostics, load_anomaly_raw_records,
    load_forecast_actual_totals, load_anchor_cohort_case_data, load_current_forecast_actual_records,
)
from pack.services.quality_service import build_quality_report
from pack.ui.callbacks import register_callbacks
from pack.forecast_runs import ensure_forecast_runs_table, load_forecast_value_comparisons
from pack.services.forecast_comparison_service import refresh_forecast_value_comparisons


class AnomalyRawTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = str(Path(self.directory.name) / "test.db")
        self.patch = patch("pack.data_access.DB_PATH", self.path)
        self.patch.start()
        self.addCleanup(self.patch.stop)
        row = {column: "x" for column in RAW_BESTAND_COLUMNS}
        row.update({
            "/B99/S_BWPKKD": "one", "/BIC/YBWRSV": "01a",
            "/BIC/YBWRAVON": "2025-01-01", "/BIC/YBWRABIS": "2025-12-31",
            "/BIC/YBWRELAD": "2025-07-15", "/BIC/YBWRIPL": "20250721",
            "/BIC/YBWRFTAGE": "100",
        })
        self.row = row

    def write(self, rows):
        frame = pd.DataFrame(rows)
        with duckdb.connect(self.path) as connection:
            connection.register("source", frame)
            connection.execute("CREATE OR REPLACE TABLE raw_bestand AS SELECT * FROM source")

    def test_ftag_calendar_boundaries(self):
        periods = [
            (2025, "2025-01-01", "2025-05-31", 151),
            (2025, "2024-12-01", "2025-05-31", 151),
            (2025, "2025-01-01", "2026-01-31", 365),
            (2025, "2015-04-01", "9999-12-31", 365),
            (2025, "2025-07-01", "9999-12-31", 184),
            (2025, "2025-06-15", "2025-06-15", 1),
            (2025, "2026-01-01", "9999-12-31", 0),
            (2024, "2024-01-01", "9999-12-31", 366),
        ]
        with duckdb.connect() as connection:
            for year, start, end, expected in periods:
                with self.subTest(year=year, start=start, end=end):
                    result = connection.execute(
                        f'SELECT {anchor_ftag_sql(year)} FROM (SELECT ? AS "/BIC/YBWRAVON", ? AS "/BIC/YBWRABIS")',
                        [start, end],
                    ).fetchone()
                    self.assertEqual(result, (expected,))

    def test_open_anchor_ftag_matches_forecast_and_dso(self):
        period = ("2025-07-14", "2025-07-21")
        self.write([{**self.row, "/BIC/YBWRAVON": "2015-04-01",
                     "/BIC/YBWRABIS": "9999-12-31", "/BIC/YBWRFTAGE": "484"}])
        weekly = load_anchor_cohort_weekly_data("01a", 2025, days_method=ANCHOR_YEAR_DAYS)
        cases = load_anchor_cohort_case_data("01a", 2025, days_method=ANCHOR_YEAR_DAYS)
        raw = load_current_forecast_actual_records(*period, 2025, "01a", days_method=ANCHOR_YEAR_DAYS)
        self.assertEqual((weekly.TAGEN.sum(), cases.lueckentage.sum(), raw.ftag.sum()), (365, 365, 365))
        self.assertEqual(raw["/BIC/YBWRFTAGE"].tolist(), ["484"])
        self.assertEqual(load_forecast_actual_totals([period], 2025, "01a", days_method=ANCHOR_YEAR_DAYS),
                         {period: (1, 365)})
        self.assertEqual(load_forecast_actual_totals([period], 2025, "01a"), {period: (1, 484)})

    def test_offen_uses_only_the_latest_result_code(self):
        older_open = {**self.row, "/BIC/YBWRIPL": "20250720", "/BIC/YBWRERGBN": "001"}
        latest_closed = {**self.row, "/BIC/YBWRERGBN": "003"}
        still_open = {**self.row, "/B99/S_BWPKKD": "two", "/BIC/YBWRERGBN": "001"}
        self.write([older_open, latest_closed, still_open])

        period = ("2025-07-14", "2025-07-21")
        weekly = load_anchor_cohort_weekly_data("01a", 2025, result_code="001")
        self.assertEqual((weekly["FAELLE"].sum(), weekly["TAGEN"].sum()), (1, 100))
        cases = load_anchor_cohort_case_data("01a", 2025, result_code="001")
        self.assertEqual(cases["bw_case_id"].tolist(), ["two"])
        raw = load_current_forecast_actual_records(*period, 2025, "01a", result_code="001")
        self.assertEqual(raw["/B99/S_BWPKKD"].tolist(), ["two"])
        self.assertEqual(load_forecast_actual_totals([period], 2025, "01a", result_code="001"),
                         {period: (1, 100)})

    def test_exact_latest_source_row_and_cohort_filters(self):
        older = {**self.row, "/BIC/YBWRIPL": "20250714", "/BIC/YBWRFTAGE": "10"}
        other = {**self.row, "/B99/S_BWPKKD": "two", "/BIC/YBWRSV": "004"}
        self.write([older, self.row, self.row, other])
        result = load_anomaly_raw_records("2025-07-14", 2025, "01a", 1, 100)
        self.assertEqual(result.to_dict("records"), [self.row])
        self.assertEqual(list(result.columns), list(RAW_BESTAND_COLUMNS))
        period = ("2025-07-14", "2025-07-21")
        self.assertEqual(load_forecast_actual_totals([period], 2025, "01a"), {period: (1, 100)})
        with self.assertRaisesRegex(ValueError, "stimmen nicht"):
            load_anomaly_raw_records("2025-07-14", 2025, "01a", 37, 100)

    def test_forecast_details_show_current_rows_when_saved_days_differ(self):
        self.write([self.row])
        app = Dash(__name__)
        register_callbacks(app)
        callback = next(entry["callback"].__wrapped__ for key, entry in app.callback_map.items()
                        if "forecast-values-dso-grid.getRowsResponse" in key)
        selection = {
            "year": 2025, "sv": "01a",
            "row": {"week": "14.07.2025", "start": "2025-07-14", "end": "2025-07-21",
                    "cases": 1, "days": 120, "archived": True},
        }
        request = {"startRow": 0, "endRow": 25}
        response, message = callback(request, selection)
        self.assertEqual(response["rowCount"], 1)
        self.assertIn("Gespeichert · 1 Fälle · 120 Lückentage", str(message))
        self.assertIn("Aktuell · 1 Fälle · 100 Lückentage", str(message))
        self.assertIn("Abweichung · -20 Lückentage", str(message))

        selection["row"]["days"] = 100
        self.assertIn("Übereinstimmung", callback(request, selection)[1])

        selection["sv"] = "04c"
        response, message = callback(request, selection)
        self.assertEqual(response["rowCount"], 0)
        self.assertIn("Keine passenden Datensätze", message)

    def test_forecast_cells_only_mark_discrepancies_with_dso_records(self):
        self.write([self.row])
        week = {
            "id": "week", "status": "Ist", "start": "2025-07-14", "end": "2025-07-21",
            "cases": 1, "days": 120, "total_cases": 9, "total_days": 900,
        }
        snapshot = {"year": 2025, "sv": "01a", "rows": [
            week,
            {**week, "id": "new-case", "cases": 0, "days": 100},
            {**week, "id": "both-changed", "cases": 0},
            {**week, "id": "matching", "days": 100},
            {**week, "id": "empty", "start": "2025-07-21", "end": "2025-07-28"},
            {**week, "id": "baseline", "start": None, "total_cases": 1},
            {**week, "id": "forecast", "status": "Prognose"},
        ]}
        ensure_forecast_runs_table()
        history = [("run", datetime(2025, 7, 28), snapshot)]
        with patch("pack.services.forecast_comparison_service.load_forecast_value_history", return_value=history):
            self.assertTrue(refresh_forecast_value_comparisons())
        updates = load_forecast_value_comparisons()["run"]
        self.assertEqual({row_id: set(fields) for row_id, fields in updates.items()}, {
            "week": {"days"}, "new-case": {"cases"},
            "both-changed": {"cases", "days"}, "baseline": {"total_days"},
        })
        self.assertIn("Δ -20", updates["week"]["days"])
        self.assertIn("Δ +1", updates["new-case"]["cases"])

    def test_ambiguous_latest_rows_are_rejected(self):
        self.write([self.row, {**self.row, "/BIC/YBWRVA": "different"}])
        with self.assertRaisesRegex(ValueError, "Quellschlüssel"):
            load_anomaly_raw_records("2025-07-14", 2025, "01a", 1, 100)
        self.assertEqual(load_forecast_actual_totals([("2025-07-14", "2025-07-21")], 2025, "01a"), {})

    def test_each_additional_key_distinguishes_cases_in_the_same_ipl(self):
        rows = [
            self.row,
            {**self.row, "/BIC/YBWRIQBPS": "0000000001"},
            {**self.row, "/BIC/YBWRBPF": "0000000002"},
        ]
        self.write(rows)
        weekly = load_anchor_cohort_weekly_data("01a", 2025)
        self.assertEqual((weekly["FAELLE"].sum(), weekly["TAGEN"].sum()), (3, 300))
        self.assertEqual(len(load_anomaly_raw_records("2025-07-14", 2025, "01a", 3, 300)), 3)
        diagnostics = load_anchor_year_diagnostics(2025)
        self.assertEqual(len(diagnostics[list(CASE_KEY_COLUMNS)].drop_duplicates()), 3)
        report = build_quality_report(pd.DataFrame(rows))
        self.assertEqual(report.records("ipl_conflict")[1], 0)

    def test_missing_optional_keys_are_valid_and_blank_and_null_group_together(self):
        empty_key = {**self.row, **dict.fromkeys(CASE_KEY_COLUMNS[2:])}
        blank_key = {**empty_key, **dict.fromkeys(CASE_KEY_COLUMNS[2:], " ")}
        other = {**empty_key, "/BIC/YBWRBPF": "0000000001"}
        rows = [empty_key, blank_key, other]
        self.write(rows)
        weekly = load_anchor_cohort_weekly_data("01a", 2025)
        self.assertEqual((weekly["FAELLE"].sum(), weekly["TAGEN"].sum()), (2, 200))
        self.assertEqual(len(load_anomaly_raw_records("2025-07-14", 2025, "01a", 2, 200)), 2)
        report = build_quality_report(pd.DataFrame(rows))
        self.assertEqual(report.records("key")[1], 0)
        self.assertEqual(report.records("ipl_conflict")[1], 0)

    def test_changed_load_date_is_rejected_in_raw_details(self):
        older = {
            **self.row, "/BIC/YBWRIPL": "20250714",
            "/BIC/YBWRELAD": "2025-07-01", "/BIC/YBWRFTAGE": "10",
        }
        self.write([older, self.row])
        with self.assertRaisesRegex(ValueError, "Erstes Ladedatum ist je Fallschlüssel nicht eindeutig"):
            load_anomaly_raw_records("2025-07-14", 2025, "01a", 1, 100)
        periods = [("2025-06-30", "2025-07-07"), ("2025-07-14", "2025-07-21")]
        self.assertEqual(load_forecast_actual_totals(periods, 2025, "01a"), {})

    def test_click_opens_table_and_preserves_highlight(self):
        self.write([self.row])
        app = Dash(__name__, suppress_callback_exceptions=True)
        register_callbacks(app)
        entry = next(entry for entry in app.callback_map.values()
                     if entry["callback"].__wrapped__.__name__ == "highlight_severity_week")
        callback = entry["callback"].__wrapped__
        result = callback(
            {"points": [{"curveNumber": 1, "x": "2025-07-14"}]},
            [{"week_id": "2025-07-14", "week": "14.07.2025", "cases": 1, "days": 100}],
            {"year": 2025, "sachverhalt": "01a"},
        )
        self.assertTrue(result[2])
        expected = {
            **self.row,
            "/BIC/YBWRIPL": "21.07.2025",
            "/BIC/YBWRAVON": "01.01.2025",
            "/BIC/YBWRABIS": "31.12.2025",
            "/BIC/YBWRELAD": "15.07.2025",
        }
        self.assertEqual(result[3], [expected])
        self.assertIn("2025-07-14", result[0]["styleConditions"][0]["condition"])
