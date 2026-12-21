from dataclasses import fields, replace
from datetime import date, datetime
from decimal import Decimal
from tempfile import TemporaryDirectory
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import UUID

from dash import Dash, no_update
import pandas as pd

from pack.config import RAW_BESTAND_COLUMNS
from pack.data_access import database_connection
from pack.forecast_runs import (
    ForecastRun,
    clear_forecast_runs,
    ensure_forecast_runs_table,
    load_forecast_runs,
    load_forecast_value_comparisons,
    load_forecast_value_history,
    load_forecast_values,
    load_latest_forecast_run,
    save_forecast_run,
    save_forecast_value_comparisons,
)
from pack.ui.refresh import run_hana_refresh
from pack.hana_import import HanaImportError, clear_local_database, ensure_local_database, refresh_from_hana
from pack.services.forecast_check_service import load_forecast_checks, prepare_next_load_check
from pack.ui.forecast_checks import (
    _accuracy_summary, _difference, _history_chart, forecast_check_charts, forecast_check_weeks,
)
from pack.services.forecast_service import calculate_stichtag_forecast
from pack.services.quality_service import load_quality_report
from pack.ui.callbacks import register_callbacks
from pack.ui.forecast import CURRENT_RUN_MESSAGE, forecast_detail_grid_data, forecast_values_panel, render_forecast_tab


class ForecastRunsTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        database = str(Path(directory) / "test.db")
        self.enterContext(patch("pack.data_access.DB_PATH", database))
        self.enterContext(patch("pack.hana_import.DB_PATH", database))
        self.enterContext(patch("pack.services.quality_service.DB_PATH", database))
        ensure_local_database()
        self.calculation = {
            "current_cases": 10.0,
            "forecast_cases": 14.6,
            "case_future": pd.DataFrame({"lower": [12.7], "upper": [16.1]}),
            "current_value": 100.0,
            "forecast": 132.8,
            "lower": 121.6,
            "upper": 142.1,
            "data_cutoff": date(2025, 10, 3),
            "intervallniveau": 90,
        }
        self.target = date(2025, 11, 1)

    def make_run(self):
        return ForecastRun.from_result(self.calculation, self.target, 2025, "000")

    def test_schema_and_empty_history(self):
        ensure_forecast_runs_table()
        with database_connection(read_only=True) as connection:
            columns = connection.execute("PRAGMA table_info('forecast_runs')").fetchall()
        self.assertEqual([column[1] for column in columns], [field.name for field in fields(ForecastRun) if field.name != "result_code"])
        types = {column[1]: column[2] for column in columns}
        self.assertEqual(types["revenue_forecast"], "DECIMAL(18,2)")
        self.assertEqual(types["euro_per_day"], "DECIMAL(10,2)")
        self.assertEqual(types["interval_level"], "DOUBLE")
        self.assertTrue(columns[0][5])
        self.assertEqual(load_forecast_runs(), [])
        self.assertIsNone(load_latest_forecast_run())
        rows, columns = forecast_detail_grid_data([])
        self.assertEqual(rows, [])
        self.assertEqual(columns[0]["headerName"], "Berechnet am")
        self.assertIsNotNone(render_forecast_tab())

    def test_rounding_and_monetary_invariants(self):
        run = self.make_run()
        save_forecast_run(run)
        run = load_latest_forecast_run()
        self.assertEqual(UUID(run.run_id).version, 4)
        self.assertEqual(run.data_cutoff, date(2025, 10, 3))
        self.assertEqual(run.interval_level, 0.90)
        self.assertEqual((run.cases_actual, run.cases_expected, run.cases_forecast), (10, 5, 15))
        self.assertEqual((run.days_actual, run.days_expected, run.days_forecast), (100, 33, 133))
        self.assertEqual((run.cases_lower, run.cases_upper), (12, 17))
        self.assertEqual((run.days_lower, run.days_upper), (121, 143))
        self.assertEqual(run.euro_per_day, Decimal("11.00"))
        for suffix in ("actual", "expected", "forecast", "lower", "upper"):
            self.assertEqual(getattr(run, f"revenue_{suffix}"), getattr(run, f"days_{suffix}") * 11)
        self.assertEqual(run.revenue_actual + run.revenue_expected, run.revenue_forecast)
        self.assertEqual((run.cases_model_name, run.days_model_name), ("illustrative", "illustrative"))
        self.assertTrue(run.is_experimental)

    def test_history_order_current_style_and_reload(self):
        older = replace(self.make_run(), created_at=datetime(2025, 10, 1))
        newer = replace(self.make_run(), created_at=datetime(2025, 10, 2))
        save_forecast_run(newer)
        save_forecast_run(older)
        runs = load_forecast_runs()
        self.assertEqual(runs, [newer, older])
        rows, columns = forecast_detail_grid_data(runs, newer.run_id)
        self.assertEqual([(r["run_id"], r["is_current"]) for r in rows],
                         [(newer.run_id, True), (older.run_id, False)])
        self.assertNotIn("run_id", [column.get("field") for column in columns])
        self.assertFalse(any(row["is_current"] for row in forecast_detail_grid_data(runs)[0]))

        def find_grid(component):
            if getattr(component, "id", None) == "forecast-detail-grid":
                return component
            children = getattr(component, "children", [])
            for child in children if isinstance(children, list) else [children]:
                grid = find_grid(child)
                if grid is not None:
                    return grid
            return None

        grid = find_grid(render_forecast_tab())
        self.assertEqual([row["run_id"] for row in grid.rowData], [newer.run_id, older.run_id])

    def test_persistence_failure_rolls_back_insert(self):
        run = self.make_run()
        with patch("pack.forecast_runs._read_runs", side_effect=RuntimeError("read failed")):
            with self.assertRaisesRegex(RuntimeError, "read failed"):
                save_forecast_run(run, {"rows": [{"status": "Prognose"}]})
        self.assertEqual(load_forecast_runs(), [])
        self.assertIsNone(load_forecast_values(run.run_id))

    def test_weekly_check_freezes_on_view_after_monday(self):
        def import_sap(ipl, rows):
            records = [
                {
                    **dict.fromkeys(RAW_BESTAND_COLUMNS),
                    "/BIC/YBWRIQIQ": "RSA", "/BIC/YBWRSEL": "4.15.1",
                    "/BIC/YBWRSV": "000", "/B99/S_BWPKKD": case_id,
                    "/BIC/YBWRIPL": ipl, "/BIC/YBWRFTAGE": days,
                    "/BIC/YBWRAVON": "2025-01-01", "/BIC/YBWRABIS": "2025-12-31",
                    "/BIC/YBWRELAD": elad, "/BIC/YBWRWVGRD": reason,
                    "/BIC/YBWRERGBN": "001" if case_id in ("1", "3") else "003",
                }
                for case_id, elad, days, reason in rows
            ]
            with patch("pack.hana_import._load_hana_frame", return_value=pd.DataFrame(records)):
                refresh_from_hana("test", "test")

        import_sap("20251006", [("1", "2025-10-06", 10, None), ("2", "2025-10-06", 800, "107")])
        with patch("pack.ui.forecast.pd.Timestamp.today", return_value=pd.Timestamp("2025-10-08")):
            page = render_forecast_tab()
        values_grid = next(component for component in page._traverse()
                           if getattr(component, "id", None) == "forecast-values-grid")
        self.assertEqual(values_grid.rowData, [])

        run = replace(self.make_run(), created_at=datetime(2025, 10, 8))
        check = prepare_next_load_check(run)
        self.assertEqual(check, (date(2025, 10, 6), date(2025, 10, 13), 2, 810))
        save_forecast_run(run, load_check=check)
        open_run = replace(self.make_run(), created_at=run.created_at, result_code="001")
        save_forecast_run(open_run, {"year": 2025, "sv": "000", "rows": []}, load_check=check)
        calculated_run = replace(self.make_run(), created_at=run.created_at, result_code="001")
        save_forecast_run(
            calculated_run, {"year": 2025, "sv": "000", "rows": [], "days_method": "ankerjahr"},
            load_check=check,
        )
        self.assertTrue(load_forecast_checks("000")["actual_ipl"].isna().all())

        import_sap("20251013", [("3", "2025-10-13", 25, None)])
        self.assertTrue(load_forecast_checks("000")["actual_ipl"].isna().all())
        selection = {"year": 2025, "sv": "000", "stichtag": self.target.isoformat()}
        import_sap("20251018", [("6", "2025-10-06", 300, None)])
        with patch("pack.services.forecast_check_service.current_week_start", return_value=date(2025, 10, 20)):
            forecast_check_weeks(selection)
        self.assertTrue(load_forecast_checks("000")["actual_cases"].isna().all())
        import_sap("20251018", [
            ("3", "2025-10-13", 25, None), ("4", "2025-10-13", 100, "101"),
            ("5", "2025-10-13", 200, "106"), ("6", "2025-10-06", 300, None),
        ])
        self.assertTrue(load_forecast_checks("000")["actual_cases"].isna().all())
        with patch("pack.services.forecast_check_service.datetime") as clock:
            clock.now.return_value = datetime(2025, 10, 19, 23, 59)
            forecast_check_weeks(selection)
            self.assertTrue(load_forecast_checks("000")["actual_cases"].isna().all())
            clock.now.return_value = datetime(2025, 10, 20)
            self.assertEqual(forecast_check_weeks(selection)[2], "1 von 1 Zielwoche abgeglichen")
            self.assertTrue(load_forecast_checks("000", result_code="001")["actual_cases"].isna().all())
            forecast_check_weeks(dict(selection, result_code="001"))
        import_sap("20251021", [("3", "2025-10-13", 900, None)])
        forecast_check_weeks(selection)
        forecast_check_weeks(dict(selection, result_code="001"))
        result = load_forecast_checks("000", result_code="all")
        open_result = load_forecast_checks("000", result_code="001", days_method="sap").iloc[0]
        self.assertEqual((open_result["actual_cases"], open_result["actual_days"]), (1, 25))
        calculated = load_forecast_checks("000", result_code="001", days_method="ankerjahr").iloc[0]
        self.assertEqual((calculated["actual_cases"], calculated["actual_days"]), (1, 365))
        row = result.iloc[0]
        self.assertEqual(row["actual_ipl"].date(), date(2025, 10, 18))
        scope = {"year": 2025, "stichtag": self.target.isoformat(), "interval": .90}
        self.assertEqual(len(load_forecast_checks("000", **scope)), 1)
        for override in ({"year": 2026}, {"year": "all"}, {"stichtag": "2025-11-02"}, {"interval": .80}):
            self.assertTrue(load_forecast_checks("000", **{**scope, **override}).empty)
        self.assertTrue(load_forecast_checks("004", **scope).empty)
        self.assertEqual((row["actual_cases"], row["actual_days"]), (3, 325))
        self.assertEqual(_difference(10, 25, "Tage"), "Δ +15 Tage (+150,0 %)")
        self.assertEqual(_difference(0, 25, "Tage"), "Δ +25 Tage (Prognose = 0)")
        chart = _history_chart(result, "days", "Lückentage", "Tage", True)
        self.assertEqual(chart.children[2].children[2].children, "-59,9 %")
        self.assertIn("SAP-Ist: 325 Tage", chart.children[2].title)
        clear_local_database()
        self.assertTrue(load_forecast_checks("000").empty)

    def test_forecast_accuracy_separates_error_size_from_direction(self):
        completed = pd.DataFrame({
            "predicted_cases": [4, 4], "actual_cases": [3, 3],
            "predicted_days": [1000, 1029], "actual_days": [1329, 634],
        })
        cases, days = _accuracy_summary(completed).children
        self.assertEqual([item.children for item in cases.children[1:]], [
            "Mittlerer absoluter Fehler: 1,0 Fälle",
            "Mittlere Abweichung: -1,0 Fälle",
            "Abgeglichene Wochen: 2",
        ])
        self.assertEqual(days.children[1].children, "Mittlerer absoluter Fehler: 362,0 Tage")
        self.assertEqual(days.children[2].children, "Mittlere Abweichung: -33,0 Tage")

    def test_values_archive_reopens_the_saved_weekly_points(self):
        legacy, run = self.make_run(), self.make_run()
        snapshot = {"year": 2025, "sv": "000", "rows": [
            {"id": "ist-2025-10-03", "status": "Ist", "total_cases": 10},
            {"id": "prognose-2025-10-10", "status": "Prognose", "total_cases": 12.7},
        ]}
        save_forecast_run(legacy)
        save_forecast_run(run, snapshot)
        self.assertEqual(load_forecast_value_history(), [(run.run_id, run.created_at, snapshot)])
        self.assertEqual(load_forecast_values(run.run_id), snapshot)
        self.assertIsNone(load_forecast_values(legacy.run_id))

        later = replace(self.make_run(), created_at=run.created_at.replace(year=run.created_at.year + 1))
        save_forecast_run(later, snapshot)
        panel = forecast_values_panel(load_forecast_value_history())
        grid = next(child.children for child in panel.children
                    if getattr(getattr(child, "children", None), "id", None) == "forecast-values-grid")
        self.assertEqual([row["status"] for row in grid.rowData], ["Ist", "Prognose", "Ist", "Prognose"])
        self.assertTrue(grid.rowData[0]["id"].startswith(later.run_id))
        self.assertEqual(len({row["id"] for row in grid.rowData}), 4)
        self.assertEqual(grid.rowData[-1]["id"], f"{run.run_id}:prognose-2025-10-10")
        self.assertEqual(grid.rowData[-1]["total_cases"], 12.7)

        clear_forecast_runs()
        self.assertIsNone(load_forecast_values(run.run_id))

    def test_refresh_preserves_history_and_clear_preserves_schema(self):
        run = self.make_run()
        snapshot = {"year": 2025, "sv": "000", "rows": []}
        save_forecast_run(run, snapshot)
        frame = pd.DataFrame({column: ["x"] for column in RAW_BESTAND_COLUMNS})
        frame["/BIC/YBWRAVON"] = "20250101"
        frame["/BIC/YBWRABIS"] = "20251231"
        frame["/BIC/YBWRELAD"] = "20251003"
        frame["/BIC/YBWRFTAGE"] = "10"
        frame["/BIC/YBWRIPL"] = "20251006"
        frame["/BIC/YBWRSV"] = "000"
        frame["/BIC/YBWRMSD"] = "00000000"
        frame["/BIC/YBWRWVGRD"] = "001"
        frame["/BIC/YBWRIQBPS"] = ""
        frame["/BIC/YBWRBPF"] = None
        frame.attrs["hana_controls"] = (1, Decimal("10"))
        save_forecast_value_comparisons({run.run_id: {"old": {"days": "old"}}})
        with patch("pack.hana_import._load_hana_frame", return_value=frame):
            self.assertEqual(refresh_from_hana("test", "test"), 1)
        self.assertEqual(load_forecast_value_comparisons(), {})
        save_forecast_value_comparisons({run.run_id: {}})
        mismatch = frame.copy()
        mismatch.attrs["hana_controls"] = (1, Decimal("11"))
        with patch("pack.hana_import._load_hana_frame", return_value=mismatch):
            with self.assertRaisesRegex(HanaImportError, "SAP-HANA-Abgleich fehlgeschlagen"):
                refresh_from_hana("test", "test")
        self.assertEqual(load_forecast_value_comparisons(), {run.run_id: {}})
        report = load_quality_report()
        hana_check = next(check for check in report.checks if check["id"] == "hana_reconciliation")
        self.assertEqual(hana_check["Status"], "Bestätigt")
        self.assertEqual(load_forecast_runs(), [run])
        self.assertEqual(load_forecast_values(run.run_id), snapshot)
        forecast = calculate_stichtag_forecast("000", "2025-11-01", 90, 2025)
        self.assertEqual(forecast["data_cutoff"], date(2025, 10, 3))
        self.assertEqual(forecast["calculation_date"].date(), date(2025, 9, 29))
        clear_local_database()
        self.assertIsNone(load_forecast_values(run.run_id))
        report = load_quality_report()
        hana_check = next(check for check in report.checks if check["id"] == "hana_reconciliation")
        self.assertEqual(hana_check["Status"], "Nicht geprüft")
        self.assertEqual(load_forecast_runs(), [])
        with database_connection(read_only=True) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM raw_bestand").fetchone()[0], 0)
        save_forecast_run(run)
        clear_forecast_runs()
        self.assertEqual(load_forecast_runs(), [])

    def test_check_tab_shows_only_saved_forecasts_and_marks_overdue_week(self):
        scope = {"year": 2025, "sv": "000", "stichtag": self.target.isoformat(), "interval": 90}
        self.assertIn("keine Wochenprognose", forecast_check_charts(scope).children)

        run = self.make_run()
        save_forecast_run(run, load_check=(date(2025, 10, 6), date(2025, 10, 13), 3, 20))
        with patch("pack.ui.forecast_checks.current_week_start", return_value=date(2025, 10, 13)):
            charts = forecast_check_charts(scope)
        panels = charts[1].children
        self.assertEqual([panel.children[1].children[2].children for panel in panels], ["3", "20"])
        self.assertTrue(all(len(panel.children) == 2 for panel in panels))
        self.assertIn("SAP-Ist ausstehend", charts[0].children)

        with patch("pack.ui.forecast_checks.current_week_start", return_value=date(2025, 10, 20)):
            missing = forecast_check_charts(scope)
            self.assertIn("SAP-Ist —", missing[0].children)
            for panel in missing[1].children:
                self.assertEqual(panel.children[2].children[2].children, "—")

        save_forecast_run(self.make_run(), load_check=(date(2025, 10, 13), date(2025, 10, 20), 8, 60))
        options, default_week, summary, hidden = forecast_check_weeks(scope)
        self.assertEqual([option["value"] for option in options], ["2025-10-20", "2025-10-13"])
        self.assertEqual(default_week, "2025-10-20")
        self.assertEqual(summary, "0 von 2 Zielwochen abgeglichen")
        self.assertFalse(hidden)
        selected = forecast_check_charts(scope, "2025-10-13")
        self.assertIn("13.10.2025", selected[0].children)
        self.assertEqual(selected[1].children[0].children[1].children[2].children, "3")

    def test_forecast_values_reuse_comparisons_after_sap_refresh(self):
        run = self.make_run()
        snapshot = {"year": 2025, "sv": "000", "rows": [
            {"id": "ist-2025-10-06", "status": "Ist", "week": "06.10.2025",
             "start": "2025-10-06", "end": "2025-10-13", "cases": 1, "days": 10},
        ]}
        save_forecast_run(run, snapshot)
        app = Dash(__name__)
        register_callbacks(app)
        load_values = next(
            entry["callback"].__wrapped__ for key, entry in app.callback_map.items()
            if "forecast-values-grid.rowData" in key
        )

        with (
            patch("pack.ui.refresh.refresh_from_hana", return_value=2),
            patch("pack.ui.refresh.set_refresh_state") as refresh_state,
            patch("pack.services.forecast_comparison_service.load_forecast_actual_totals", return_value={
                ("2025-10-06", "2025-10-13"): (2, 10),
            }) as totals,
        ):
            self.assertIs(load_values("graphs", run.run_id, 0, None)[0], no_update)
            rows, message, version = load_values("values", run.run_id, 0, None)
            self.assertTrue(message)
            self.assertEqual(rows[0]["actual_differences"], {})
            totals.assert_not_called()

            run_hana_refresh("test", "test")
            self.assertTrue(refresh_state.call_args.kwargs["success"])
            for current_run_id in (run.run_id, None):
                rows, message, version = load_values("values", current_run_id, 1, version)
                self.assertEqual(message, "")
                self.assertEqual(set(rows[0]["actual_differences"]), {"cases"})
                with patch("pack.ui.callbacks.load_forecast_value_history") as read_history:
                    self.assertEqual(load_values("values", current_run_id, 1, version), (no_update,) * 3)
                    read_history.assert_not_called()
            totals.assert_called_once()

    def test_forecast_views_keep_applied_results_when_filters_change(self):
        app = Dash(__name__)
        register_callbacks(app)
        callback = next(entry["callback"].__wrapped__ for key, entry in app.callback_map.items()
                        if "forecast-check-panel.style" in key)
        scope = {"year": 2025, "sv": "000", "stichtag": self.target.isoformat(), "interval": 90}

        chart_callback = app.callback_map["forecast-check-charts.children"]["callback"].__wrapped__
        with patch("pack.ui.callbacks.forecast_check_charts") as charts:
            for index, tab in enumerate(("graphs", "values", "checks")):
                result = callback(tab)
                self.assertEqual([style["display"] == "block" for style in result[:3]],
                                 [other == index for other in range(3)])
                self.assertIs(result[3], tab != "graphs")
            charts.assert_not_called()
            self.assertIs(chart_callback(0, ["2025-10-06"], "graphs", scope), no_update)
            chart_callback(0, ["2025-10-06"], "checks", scope)
            charts.assert_called_once_with(scope, "2025-10-06")

    def test_filter_change_previews_shared_scope_without_saving_forecast(self):
        app = Dash(__name__)
        register_callbacks(app)
        callback = next(entry for key, entry in app.callback_map.items()
                        if "forecast-cases-graph.figure@" in key)
        self.assertEqual([item["id"] for item in callback["inputs"]], [
            "forecast-sachverhalt", "forecast-year-filter", "forecast-stichtag", "forecast-result-code",
        ])
        preview = callback["callback"].__wrapped__
        with (
            patch("pack.ui.callbacks.calculate_forecast_for_scope",
                  return_value=(pd.DataFrame(), self.calculation)),
            patch("pack.ui.callbacks.build_anchor_forecast_figures", return_value=("cases", "days")),
        ):
            cases, _title, message, scope, _note, days = preview("000", 2025, self.target.isoformat(), "001")
        self.assertEqual((cases, days), ("cases", "days"))
        self.assertEqual(message, "")
        self.assertEqual(scope, {"year": 2025, "sv": "000", "stichtag": self.target.isoformat(), "result_code": "001"})
        self.assertEqual(load_forecast_runs(), [])
        self.assertEqual(load_forecast_value_history(), [])
        self.assertTrue(load_forecast_checks("000").empty)

    def test_click_callback_saves_once_per_click(self):
        app = Dash(__name__)
        register_callbacks(app)
        callback = next(entry for entry in app.callback_map.values()
                        if any(item["id"] == "forecast-calculate-btn" for item in entry["inputs"]))
        self.assertEqual(callback["inputs"], [{"id": "forecast-calculate-btn", "property": "n_clicks"}])
        calculate = callback["callback"].__wrapped__
        args = ("form", "tab-anchor-forecast", "000", 2025, self.target.isoformat(), "001")

        with (
            patch("pack.ui.callbacks.prepare_anchor_forecast_plot_dataset"),
            patch("pack.ui.callbacks.calculate_stichtag_forecast", return_value=self.calculation),
            patch("pack.ui.callbacks.build_anchor_forecast_figures", return_value=("cases", "days")),
        ):
            calculate(0, *args)
            self.assertEqual(load_forecast_runs(), [])
            first = calculate(1, *args)
            calculate(1, *args)
            self.assertEqual(len(load_forecast_runs()), 1)
            second = calculate(2, *args)
            self.assertEqual(len(load_forecast_runs()), 2)
            self.assertNotEqual(first[3], second[3])
            self.assertEqual(second[2][0]["run_id"], second[3])
            self.assertTrue(second[2][0]["is_current"])
            self.assertEqual(second[2][0]["Ergebnisschlüssel"], "offen")
            self.assertEqual(second[4], CURRENT_RUN_MESSAGE)
            self.assertEqual(load_forecast_value_comparisons(), {first[3]: {}, second[3]: {}})
            with patch("pack.ui.callbacks.save_forecast_run", side_effect=RuntimeError("write failed")):
                with self.assertLogs(level="ERROR"):
                    failed = calculate(3, *args)
            self.assertEqual(failed[:5], (no_update,) * 5)
            self.assertIn("gespeichert", failed[5])
            self.assertEqual(len(load_forecast_runs()), 2)
