from datetime import date, timedelta
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pandas as pd
from dash import Dash

from pack.config import RAW_BESTAND_COLUMNS, TABLE_RAW
from pack.data_access import database_connection
from pack.services.ipl_comparison_service import (
    list_ipl_dates, load_ipl_case_records, load_ipl_comparison_page, summarize_ipl_comparison,
)
from pack.ui.ipl_comparison import _figure, register_ipl_comparison_callbacks


class IplComparisonTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch("pack.data_access.DB_PATH", str(Path(directory) / "test.db")))
        self.older, self.newer = "2026-11-16", "2026-11-23"
        rows = []

        def add(key, ipl, days, *, elad="2026-11-02", sv="000", duplicate=False, anchor_end=None):
            row = dict.fromkeys(RAW_BESTAND_COLUMNS)
            row.update({
                "/B99/S_BWPKKD": key, "/BIC/YBWRIPL": ipl.replace("-", ""), "/BIC/YBWRELAD": elad,
                "/BIC/YBWRAVON": "2025-01-01",
                "/BIC/YBWRABIS": anchor_end or (date(2026, 1, 1) + timedelta(days=days - 1)).isoformat(),
                "/BIC/YBWRFTAGE": str(days), "/BIC/YBWRSV": sv,
            })
            rows.extend([row, row] if duplicate else [row])

        add("increase", self.older, 10)
        add("increase", self.newer, 30, duplicate=True)
        add("old", self.older, 9)
        add("new", self.newer, 5, elad="20261120")
        add("earlier", self.newer, 7)
        add("unknown", self.newer, 2, elad="invalid")
        add("move", self.older, 20, sv="004")
        add("move", self.newer, 21)
        add("move-out", self.older, 4)
        add("move-out", self.newer, 8, sv="004")
        add("decrease", self.older, 14)
        add("decrease", self.newer, 11)
        add("unchanged", self.older, 12)
        add("unchanged", self.newer, 12)
        add("conflict", self.older, 3)
        add("conflict", self.older, 4)
        add("conflict", self.newer, 5)
        add("year-change", self.older, 317, sv="01a")
        add("year-change", self.newer, 30, sv="01a", anchor_end="2025-12-31")
        with database_connection() as db:
            db.register("source", pd.DataFrame(rows))
            db.execute(f"CREATE TABLE {TABLE_RAW} AS SELECT * FROM source")

    def test_scoped_totals_and_exact_case_evidence(self):
        self.assertEqual(list_ipl_dates(), [self.newer, self.older])
        summary = {category: row for category, *row in summarize_ipl_comparison(self.older, self.newer, "000", 2026)}
        self.assertEqual({key: value[-1] for key, value in summary.items()}, {
            "increase": 20, "old": -9, "new": 5, "earlier": 7, "unknown": 2, "scope": 17,
            "decrease": -3, "unchanged": 0, "invalid": None,
        })
        old = sum(row[3] for row in summary.values())
        new = sum(row[4] for row in summary.values())
        self.assertEqual((old, new), (49, 88))
        self.assertEqual(sum(row[-1] or 0 for row in summary.values()), new - old)
        bars = _figure(summary).data[0]
        self.assertEqual(dict(zip((data[0] for data in bars.customdata), bars.x)), {
            "increase": 20, "decrease": -3, "old": -9, "new": 5, "earlier": 7, "unknown": 2, "scope": 17,
        })
        self.assertEqual(sum(bars.x), new - old)
        for (category, count), delta in zip(bars.customdata, bars.x):
            cases = load_ipl_comparison_page(self.older, self.newer, "000", 2026, category, 0, 25)
            self.assertEqual(len(cases), count)
            self.assertEqual(cases["delta"].sum(), delta)
            for case in cases.itertuples():
                raw = load_ipl_case_records(self.older, self.newer, case.case_key)
                days_by_ipl = dict(zip(raw["/BIC/YBWRIPL"], raw["/BIC/YBWRFTAGE"]))
                for ipl, displayed_days in ((self.older, case.old_days), (self.newer, case.new_days)):
                    source_days = days_by_ipl.get(ipl.replace("-", ""))
                    if source_days is None:
                        self.assertTrue(pd.isna(displayed_days))
                    else:
                        self.assertEqual(displayed_days, int(source_days))

        page = load_ipl_comparison_page(self.older, self.newer, "000", 2026, None, 0, 2)
        self.assertEqual(list(page["case_id"]), ["move", "increase"])
        moved = load_ipl_comparison_page(self.older, self.newer, "000", 2026, "scope", 0, 25).set_index("case_id")
        self.assertEqual(tuple(moved.loc["move-out", ["old_days", "new_days", "delta"]]), (4, 8, -4))
        self.assertFalse(moved.loc["move-out", "new_in_scope"])
        raw = load_ipl_case_records(self.older, self.newer, page.iloc[1]["case_key"])
        self.assertEqual(list(raw["/BIC/YBWRFTAGE"]), ["10", "30"])
        conflicts = load_ipl_comparison_page(self.older, self.newer, "000", 2026, "invalid", 0, 25)
        self.assertEqual(len(load_ipl_case_records(self.older, self.newer, conflicts.iloc[0]["case_key"])), 3)

    def test_ankerjahr_exit_shows_both_values_and_only_the_scoped_contribution(self):
        cases = load_ipl_comparison_page(self.older, self.newer, "01a", 2026, "scope", 0, 25)
        self.assertEqual(len(cases), 1)
        row = cases.iloc[0]
        self.assertEqual((row.old_sv, row.new_sv), ("01a", "01a"))
        self.assertEqual((row.old_days, row.new_days, row.delta), (317, 0, -317))
        evidence = load_ipl_case_records(self.older, self.newer, row.case_key, year=2026)
        self.assertEqual(evidence["/BIC/YBWRFTAGE"].tolist(), ["317", "30"])
        self.assertEqual(evidence["ftag"].tolist(), [317, 0])
        self.assertTrue(row.old_in_scope)
        self.assertFalse(row.new_in_scope)
        summary = summarize_ipl_comparison(self.older, self.newer, "01a", 2026)
        self.assertEqual(summary, [("scope", 1, 1, 0, 317, 0, -317)])

    def test_validates_dates_and_feeds_the_grid(self):
        with self.assertRaisesRegex(ValueError, "vor dem neueren"):
            summarize_ipl_comparison(self.newer, self.older, "all", "all")
        with self.assertRaisesRegex(ValueError, "im aktuellen SAP-Import nicht verfügbar"):
            summarize_ipl_comparison(self.older, "2026-11-30", "all", "all")

        app = Dash(__name__)
        register_ipl_comparison_callbacks(app)
        load_page = app.callback_map["ipl-compare-cases.getRowsResponse"]["callback"].__wrapped__
        page = load_page({"startRow": 0, "endRow": 25}, {
            "scope": [self.older, self.newer, "000", 2026], "counts": {"new": 1},
        }, "new")
        self.assertEqual(page["rowCount"], 1)
        self.assertEqual(page["rowData"][0]["elad"], "20.11.2026")
        self.assertEqual(page["rowData"][0]["delta"], 5)
