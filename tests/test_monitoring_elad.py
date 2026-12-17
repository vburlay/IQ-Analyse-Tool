import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pandas as pd

from pack.services.monitoring_service import (
    get_monitoring_chart_data,
    get_monitoring_dso_page,
    get_monitoring_grid_data,
)
from pack.config import RAW_BESTAND_COLUMNS
from pack.data_access import database_connection, load_anchor_monitoring_cases
from pack.services.ipl_comparison_service import list_ipl_dates, load_ipl_comparison_page
from pack.ui.monitoring import build_monitoring_main_fig, ipl_result_tooltip
from pack.hana_import import clear_local_database, refresh_from_hana


class MonitoringEladTests(unittest.TestCase):
    def test_ipl_tooltip_combines_unknown_and_empty_codes(self):
        tooltip = ipl_result_tooltip({"customdata": ["23.11.2026", '{"001":2,"002":1,"":1,"999":1}']})
        legend = tooltip.children[1].children[1].children
        self.assertEqual([(item.children[1].children, item.children[2].children) for item in legend], [
            ("offen", "2 · 40,0%"), ("Fami erfasst", "1 · 20,0%"), ("Ohne Zuordnung", "2 · 40,0%"),
        ])

    def test_weekly_tooltip_uses_calculated_days(self):
        for basis in ("elad", "anchor"):
            trace = build_monitoring_main_fig(2026, basis).data[0]
            self.assertEqual(trace.hoverinfo, "none")
            for value, data in zip(trace.y, trace.customdata):
                if pd.isna(value):
                    continue
                start, end, raw, mode = data
                self.assertEqual(mode, basis)
                self.assertEqual(sum(json.loads(raw).values()), value)
                tooltip = ipl_result_tooltip({"customdata": data})
                title = tooltip.children[0].children if value else tooltip.children
                total = f"{int(value):,}".replace(",", ".")
                self.assertEqual(title, f"{start} – {end} · {total} Lückentage")

    def test_zero_days_have_no_pie(self):
        tooltip = ipl_result_tooltip({"customdata": ["01.01.2026", "04.01.2026", '{"001":0}', "elad"]})
        self.assertEqual(tooltip.children, "01.01.2026 – 04.01.2026 · 0 Lückentage")

    def test_ipl_archive_preserves_absent_dates_and_refreshes_all_imported_dates(self):
        record = {
            **dict.fromkeys(RAW_BESTAND_COLUMNS),
            "/BIC/YBWRIQIQ": "RSA", "/BIC/YBWRSEL": "4.15.1",
            "/B99/S_BWPKKD": "case", "/BIC/YBWRSV": "01a", "/BIC/YBWRERGBN": "001",
            "/BIC/YBWRAVON": "2026-01-01", "/BIC/YBWRABIS": "2026-12-31",
            "/BIC/YBWRELAD": "2026-11-23",
        }
        with TemporaryDirectory() as directory:
            db = str(Path(directory) / "test.duckdb")
            with patch("pack.hana_import.DB_PATH", db), patch("pack.data_access.DB_PATH", db):
                for ipl, days in (("20261123", 10), ("20261130", 12), ("20261130", 15)):
                    source = pd.DataFrame([{**record, "/BIC/YBWRIPL": ipl, "/BIC/YBWRFTAGE": days}])
                    with patch("pack.hana_import._load_hana_frame", return_value=source):
                        refresh_from_hana("test", "test")

                chart = get_monitoring_chart_data(2026, "ipl")
                self.assertEqual(chart["x"].tolist(), [pd.Timestamp("2026-11-23"), pd.Timestamp("2026-11-30")])
                self.assertEqual(chart["TAGEN"].tolist(), [365, 365])
                self.assertEqual(chart["DATENSAETZE"].tolist(), [1, 1])
                figure = build_monitoring_main_fig(2026, "ipl")
                self.assertEqual(list(figure.data[0].y), [1, 1])
                self.assertEqual(figure.layout.yaxis.title.text, "Datensätze je IPL")
                tooltip = ipl_result_tooltip({"customdata": figure.data[0].customdata[0]})
                self.assertEqual(tooltip.children[0].children, "IPL 23.11.2026 · 1 Datensätze")
                self.assertEqual(tooltip.children[1].children[1].children[0].children[1].children, "offen")
                rows, _ = get_monitoring_grid_data(2026, "ipl")
                self.assertEqual(rows[-1]["Potential"], 730)
                _, days, _, _, _, count = get_monitoring_dso_page(2026, "ipl", "01a", 0)
                self.assertEqual((days, count), (730, 2))
                elad_chart = get_monitoring_chart_data(2026, "elad")
                self.assertEqual(elad_chart["x"].tolist(), [pd.Timestamp("2026-11-23")])
                self.assertEqual(elad_chart["TAGEN"].tolist(), [730])
                rows, _ = get_monitoring_grid_data(2026, "elad")
                self.assertEqual(rows[-1]["Potential"], 730)
                _, days, _, _, _, count = get_monitoring_dso_page(2026, "elad", "01a", 0)
                self.assertEqual((days, count), (730, 2))
                self.assertTrue(get_monitoring_chart_data(2025, "elad").empty)
                self.assertEqual(get_monitoring_chart_data(2026, "anchor")["TAGEN"].sum(), 730)
                rows, _ = get_monitoring_grid_data(2026, "anchor")
                self.assertEqual(rows[-1]["Potential"], 730)
                _, days, _, _, _, count = get_monitoring_dso_page(2026, "anchor", "01a", 0, field="offen")
                self.assertEqual((days, count), (730, 2))
                self.assertTrue(get_monitoring_chart_data(2025, "anchor").empty)
                for delivery in (
                    [("20261205", "old-only"), ("20261205", "current"),
                     ("20261213", "old-only"), ("20261213", "current")],
                    [("20261205", "current"), ("20261213", "current"), ("20261220", "current")],
                ):
                    source = pd.DataFrame([
                        {**record, "/BIC/YBWRIPL": ipl, "/B99/S_BWPKKD": case, "/BIC/YBWRFTAGE": 10,
                         "/BIC/YBWRSV": "01b" if ipl == "20261205" else "01a"}
                        for ipl, case in delivery
                    ])
                    with patch("pack.hana_import._load_hana_frame", return_value=source):
                        refresh_from_hana("test", "test")

                chart = get_monitoring_chart_data(2026, "ipl")
                self.assertEqual(chart["x"].dt.strftime("%Y%m%d").tolist(),
                                 ["20261123", "20261130", "20261205", "20261213", "20261220"])
                self.assertEqual(chart["DATENSAETZE"].tolist(), [1, 1, 1, 1, 1])
                self.assertEqual(list_ipl_dates(), ["2026-12-20", "2026-12-13", "2026-12-05"])
                transitions = load_ipl_comparison_page("2026-12-05", "2026-12-20", "01a", 2026, None, 0, 25)
                self.assertEqual(list(zip(transitions["old_sv"], transitions["new_sv"], transitions["category"])),
                                 [("01b", "01a", "scope")])
                clear_local_database()
                self.assertTrue(get_monitoring_chart_data(2026, "ipl").empty)

    def test_anchor_chart_and_grid_use_all_overlapping_rows_across_calendar_years(self):
        case = {
            **dict.fromkeys(RAW_BESTAND_COLUMNS),
            "/B99/S_BWPKKD": "case", "/BIC/YBWRIQBPS": "01", "/BIC/YBWRBPF": None,
            "/BIC/YBWRAVON": "2024-12-01", "/BIC/YBWRABIS": "2025-04-30",
            "/BIC/YBWRELAD": "2024-12-16", "/BIC/YBWRIPL": "20250104",
            "/BIC/YBWRSV": "01a", "/BIC/YBWRERGBN": "001", "/BIC/YBWRFTAGE": "10",
        }
        data = pd.DataFrame([
            case,
            {**case, "/BIC/YBWRIPL": "20250111", "/BIC/YBWRERGBN": "002", "/BIC/YBWRFTAGE": "15"},
            {**case, "/BIC/YBWRIQBPS": "02", "/BIC/YBWRERGBN": "999", "/BIC/YBWRFTAGE": "5"},
            {**case, "/B99/S_BWPKKD": "outside", "/BIC/YBWRABIS": "2024-12-31"},
        ])
        with TemporaryDirectory() as directory, patch(
            "pack.data_access.DB_PATH", str(Path(directory) / "test.duckdb")
        ):
            with database_connection() as connection:
                connection.register("test_data", data)
                connection.execute("CREATE TABLE raw_bestand AS SELECT * FROM test_data")
            cases = load_anchor_monitoring_cases(2025)
            chart = get_monitoring_chart_data(2025, "anchor", anchor_cases=cases)
            rows, _ = get_monitoring_grid_data(2025, "anchor", anchor_cases=cases)
            graph = build_monitoring_main_fig(2025, "anchor", anchor_cases=cases)
            for mode, year, expected_days, expected_count in (
                ("anchor", 2025, 360, 3), ("elad", 2024, 124, 4), ("ipl", 2025, 360, 4),
            ):
                with self.subTest(mode=mode):
                    records, days, _, _, _, count = get_monitoring_dso_page(year, mode, "01a", 0)
                    self.assertEqual((days, count, len(records)), (expected_days, expected_count, expected_count))
                    self.assertIn("999", {row["/BIC/YBWRERGBN"] for row in records})
                    self.assertEqual(sum(row["ftag"] for row in records), days)
                    mode_rows, _ = get_monitoring_grid_data(year, mode)
                    self.assertEqual(mode_rows[-1]["Potential"], days)
                    self.assertEqual(get_monitoring_chart_data(year, mode)["TAGEN"].sum(), days)
            for sv, field, expected in (
                ("01a", "Fami erfasst", 120),
                ("Gesamtergebnis", "offen", 120),
                ("01a", "Sonstige Ergebnisschlüssel", 120),
                ("01a", "Ertrag", 120),
                ("01a", "storno", 0),
            ):
                with self.subTest(sv=sv, field=field):
                    _, days, _, _, _, count = get_monitoring_dso_page(2025, "anchor", sv, 0, field=field)
                    self.assertEqual((days, count), (expected, int(expected != 0)))
            for mode, year, expected_days in (("elad", 2024, 62), ("ipl", 2025, 120)):
                _, days, _, _, _, count = get_monitoring_dso_page(year, mode, "01a", 0, field="offen")
                self.assertEqual((days, count), (expected_days, 2))

        self.assertEqual(len(cases), 3)
        self.assertEqual(chart["x"].tolist(), [pd.Timestamp("2024-12-16")])
        self.assertEqual(chart["TAGEN"].sum(), 360)
        self.assertEqual(rows[-1]["Potential"], 360)
        self.assertEqual(rows[-1]["Fami erfasst"], 120)
        self.assertEqual(graph.data[0].customdata[0][0], "16.12.2024")

    def test_chart_uses_only_selected_elad_year(self):
        for year in (2024, 2025, 2026):
            chart = get_monitoring_chart_data(year)
            self.assertFalse(chart.empty)
            self.assertEqual(set(pd.to_datetime(chart["x"]).dt.year), {year})

    def test_chart_and_grid_cover_same_elad_year_total(self):
        for year in (2024, 2025, 2026):
            chart = get_monitoring_chart_data(year)
            rows, _ = get_monitoring_grid_data(year)
            self.assertTrue(rows)
            self.assertAlmostEqual(float(chart["TAGEN"].sum()), rows[-1]["Potential"])

    def test_boundary_weeks_are_marked_as_incomplete(self):
        chart = get_monitoring_chart_data(2024)
        last_week = chart.iloc[-1]
        self.assertEqual(last_week["Kalendertage"], 2)
        self.assertFalse(bool(last_week["Vollstaendige_Woche"]))

    def test_ipl_chart_and_grid_use_the_same_year_total(self):
        for year in (2024, 2025, 2026):
            chart = get_monitoring_chart_data(year, "ipl")
            rows, _ = get_monitoring_grid_data(year, "ipl")
            self.assertTrue(rows)
            self.assertEqual(set(pd.to_datetime(chart["x"]).dt.year), {year})
            self.assertAlmostEqual(float(chart["TAGEN"].sum()), rows[-1]["Potential"])


if __name__ == "__main__":
    unittest.main()
