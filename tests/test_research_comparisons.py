"""Comparative studies: periods, sites and the causes of a difference.

The engine must compare a month with the previous one and with the same days
in earlier seasons, explain why two records differ (an incomplete record first,
then the conditions that account for the gap), notice a record that silently
lost hours of the day, and keep such standing studies current.
"""

import datetime as dt
import importlib.util
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "skills" / "research_agent"
sys.path.insert(0, str(SKILL))


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


ENGINE = sys.modules.get("engine") or load("engine", SKILL / "engine.py")
ANALYSES = sys.modules.get("analyses") or load("analyses", SKILL / "analyses.py")
COMPARISONS = sys.modules["comparisons"]


def days(first, last):
    day = first
    while day <= last:
        yield day
        day += dt.timedelta(days=1)


class ComparisonTestCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.path = self.root / "history.db"
        connection = sqlite3.connect(self.path)
        connection.execute(
            "CREATE TABLE daily(entity TEXT, day TEXT, risk REAL, favourable REAL, hot INTEGER, hours INTEGER)"
        )
        connection.execute(
            "CREATE TABLE readings(station TEXT, variable INTEGER, taken TEXT, value REAL)"
        )
        connection.commit()
        connection.close()
        self.now = dt.datetime(2026, 9, 29, 6, tzinfo=dt.timezone.utc)

    def tearDown(self):
        self.temp.cleanup()

    def insert(self, rows):
        with sqlite3.connect(self.path) as connection:
            connection.executemany("INSERT INTO daily VALUES(?,?,?,?,?,?)", rows)

    def insert_readings(self, station, day, hours):
        with sqlite3.connect(self.path) as connection:
            connection.executemany(
                "INSERT INTO readings VALUES(?,?,?,?)",
                [(station, 32, f"{day.isoformat()}T{hour:02d}:00:00", 20.0) for hour in hours],
            )

    def source(self, entity, column):
        return {
            "kind": "sqlite", "path": str(self.path), "table": "daily",
            "columns": [column], "time_column": "day", "where": "entity = ?",
            "where_values": [entity], "limit": 5000,
        }

    def ctx(self, params, claim=None):
        return {
            "params": params, "now": self.now, "subject": "site:a", "claim": claim,
            "limits": {"max_lines": 400},
        }


class PeriodComparisonTest(ComparisonTestCase):
    def build(self):
        rows = []
        for season, share in ((2023, 0.2), (2024, 0.3), (2025, 0.4)):
            for day in days(dt.date(season, 4, 1), dt.date(season, 9, 30)):
                high = (day.day % 10) < share * 10
                rows.append(("a", day.isoformat(), 90.0 if high else 10.0, 0, 0, 24))
        for day in days(dt.date(2026, 4, 1), dt.date(2026, 9, 28)):
            high = day.month >= 7 or day.day % 2 == 0
            rows.append(("a", day.isoformat(), 90.0 if high else 10.0, 0, 0, 24))
        self.insert(rows)

    def test_month_is_compared_with_previous_month_and_same_days_in_earlier_seasons(self):
        self.build()
        finding = COMPARISONS.period_comparison(self.ctx({
            "source": self.source("a", "risk"), "key": "risk",
            "measure": "days_at_or_above", "threshold": 70, "label": "high-risk days",
        }))
        metrics = finding["metrics"]
        self.assertEqual(metrics["period"], "2026-09")
        self.assertEqual(metrics["current"]["days"], 28)
        self.assertEqual(metrics["current"]["value"], 28)
        self.assertEqual(metrics["previous"]["value"], 31)
        earlier = {item["season"]: item for item in metrics["earlier_seasons"]}
        # Same calendar days (1-28 September), never the whole earlier month.
        self.assertEqual(earlier[2025]["days"], 28)
        self.assertEqual(earlier[2025]["end"], "2025-09-28")
        self.assertIn("persistent_high", {item["kind"] for item in metrics["patterns"]})
        self.assertIn("above_all_earlier", {item["kind"] for item in metrics["patterns"]})
        # Three earlier seasons and a value above all of them: an anomaly.
        self.assertEqual(finding["verdict"], ENGINE.VERDICT_MATERIAL)

    def test_one_earlier_season_describes_but_does_not_alarm(self):
        rows = []
        for season in (2025, 2026):
            for day in days(dt.date(season, 8, 1), dt.date(season, 9, 28)):
                rows.append(("a", day.isoformat(), 90.0 if season == 2026 else 10.0, 0, 0, 24))
        self.insert(rows)
        finding = COMPARISONS.period_comparison(self.ctx({
            "source": self.source("a", "risk"), "key": "risk",
            "measure": "days_at_or_above", "threshold": 70,
        }))
        self.assertEqual(finding["verdict"], ENGINE.VERDICT_RESOLVED)
        self.assertEqual(finding["metrics"]["change_vs_last_year"], 1.0)

    def test_the_season_so_far_is_set_against_the_same_span_of_earlier_seasons(self):
        self.build()
        finding = COMPARISONS.period_comparison(self.ctx({
            "source": self.source("a", "risk"), "key": "risk", "window": "season_to_date:04-01",
            "measure": "days_at_or_above", "threshold": 70,
        }))
        metrics = finding["metrics"]
        self.assertEqual(metrics["current"]["start"], "2026-04-01")
        self.assertEqual(metrics["current"]["end"], "2026-09-28")
        earlier = {item["season"]: item for item in metrics["earlier_seasons"]}
        self.assertEqual(earlier[2023]["start"], "2023-04-01")
        self.assertEqual(earlier[2023]["end"], "2023-09-28")
        self.assertEqual(metrics["months"], [])
        self.assertNotIn("change_vs_previous", metrics)
        self.assertIn("above_all_earlier", {item["kind"] for item in metrics["patterns"]})

    def test_early_in_a_month_the_last_complete_month_is_studied(self):
        self.insert([
            ("a", day.isoformat(), 50.0, 0, 0, 24)
            for day in days(dt.date(2026, 8, 1), dt.date(2026, 9, 3))
        ])
        finding = COMPARISONS.period_comparison(self.ctx({
            "source": self.source("a", "risk"), "key": "risk", "measure": "mean",
        }))
        self.assertEqual(finding["metrics"]["period"], "2026-08")
        self.assertEqual(finding["metrics"]["current"]["days"], 31)


class ExplainDifferenceTest(ComparisonTestCase):
    def sides(self, window="season_to_date:04-01", coverage=None):
        return [
            {"name": "coast", "label": "Coast", "window": window,
             "outcome": self.source("coast", "risk"),
             "drivers": {"favourable": self.source("coast", "favourable"),
                         "hot": self.source("coast", "hot")},
             "coverage": coverage or self.source("coast", "hours")},
            {"name": "inland", "label": "Inland", "window": window,
             "outcome": self.source("inland", "risk"),
             "drivers": {"favourable": self.source("inland", "favourable"),
                         "hot": self.source("inland", "hot")},
             "coverage": self.source("inland", "hours")},
        ]

    def params(self, **extra):
        params = {
            "study": "powdery", "comparison": "sites",
            "outcome": {"key": "risk", "threshold": 70, "label": "high-risk days"},
            "drivers": [
                {"name": "favourable", "key": "favourable", "label": "favourable days",
                 "condition": {"op": ">=", "value": 6}, "direction": "raises"},
                {"name": "hot", "key": "hot", "label": "hot days",
                 "condition": {"op": ">=", "value": 1}, "direction": "lowers"},
            ],
            "coverage": {"key": "hours", "min": 20, "mode": "column"},
            "sides": self.sides(),
            "options": [{"id": "observe_in_vineyard", "cost": "none", "params": {}}],
        }
        params.update(extra)
        return params

    def test_heat_that_stops_the_index_is_found_as_the_cause(self):
        rows = []
        for index, day in enumerate(days(dt.date(2026, 6, 1), dt.date(2026, 9, 28))):
            # Both sites are warm enough every day; the inland site has a hot
            # day in three and the index does not rise on those days.
            rows.append(("coast", day.isoformat(), 90.0, 8, 0, 24))
            hot = index % 3 == 0
            rows.append(("inland", day.isoformat(), 20.0 if hot else 90.0, 8, int(hot), 24))
        self.insert(rows)
        finding = COMPARISONS.explain_difference(self.ctx(self.params()))
        metrics = finding["metrics"]
        self.assertEqual(finding["verdict"], ENGINE.VERDICT_MATERIAL)
        self.assertEqual(metrics["cause"], "conditions")
        top = metrics["drivers"][0]
        self.assertEqual(top["name"], "hot")
        self.assertGreater(top["explained_share"], 0.9)
        self.assertEqual(top["sides"]["inland"]["outcome_when_met"], 0.0)
        self.assertTrue(finding["options"])

    def test_an_incomplete_record_is_reported_before_any_condition(self):
        rows = []
        for day in days(dt.date(2026, 9, 1), dt.date(2026, 9, 28)):
            rows.append(("archive", day.isoformat(), 90.0, 8, 0, 24))
            rows.append(("board", day.isoformat(), 10.0, 0, 0, 0))
            # The board kept only the first eight hours of each day.
            self.insert_readings("W4", day, range(8))
        self.insert(rows)
        readings = {
            "kind": "sqlite", "path": str(self.path), "table": "readings",
            "columns": ["value"], "time_column": "taken",
            "where": "station = ? AND variable = ?", "where_values": ["W4", 32], "limit": 5000,
        }
        params = self.params(
            comparison="record_vs_archive", drivers=[],
            coverage={"min": 20}, option_causes=["incomplete_record"],
            sides=[
                {"name": "board", "label": "board record", "window": "current_month",
                 "outcome": self.source("board", "risk"),
                 "coverage": {"mode": "readings", "source": readings}},
                {"name": "archive", "label": "public record", "window": "current_month",
                 "outcome": self.source("archive", "risk"),
                 "coverage": {"mode": "column", "key": "hours", "source": self.source("archive", "hours")}},
            ],
        )
        finding = COMPARISONS.explain_difference(self.ctx(params))
        metrics = finding["metrics"]
        self.assertEqual(metrics["cause"], "incomplete_record")
        self.assertEqual(metrics["incomplete_sides"], ["board"])
        check = metrics["completeness"]["board"]
        self.assertEqual(check["incomplete_days"], 28)
        self.assertEqual(check["median_hours"], 8)
        self.assertEqual(check["clock_hours_on_incomplete_days"], [0, 7])
        self.assertEqual(metrics["sides"]["board"]["outcome_days"], 0)
        self.assertEqual(metrics["sides"]["archive"]["outcome_days"], 28)
        self.assertTrue(finding["options"])

    def test_a_small_gap_is_not_material_and_a_complete_disagreement_stays_internal(self):
        rows = []
        for index, day in enumerate(days(dt.date(2026, 9, 1), dt.date(2026, 9, 28))):
            rows.append(("coast", day.isoformat(), 90.0, 8, 0, 24))
            rows.append(("inland", day.isoformat(), 20.0 if index == 0 else 90.0, 8, 0, 24))
        self.insert(rows)
        finding = COMPARISONS.explain_difference(self.ctx(self.params(sides=self.sides("current_month"))))
        self.assertEqual(finding["verdict"], ENGINE.VERDICT_NOT_MATERIAL)
        self.assertEqual(finding["metrics"]["cause"], "no_material_difference")

        more = []
        for index, day in enumerate(days(dt.date(2026, 9, 1), dt.date(2026, 9, 28))):
            more.append(("x", day.isoformat(), 90.0, 8, 0, 24))
            more.append(("y", day.isoformat(), 10.0 if index % 2 else 90.0, 8, 0, 24))
        self.insert(more)
        params = self.params(
            option_causes=["incomplete_record"], drivers=[],
            sides=[
                {"name": "x", "label": "x", "window": "current_month",
                 "outcome": self.source("x", "risk"), "coverage": self.source("x", "hours")},
                {"name": "y", "label": "y", "window": "current_month",
                 "outcome": self.source("y", "risk"), "coverage": self.source("y", "hours")},
            ],
        )
        finding = COMPARISONS.explain_difference(self.ctx(params))
        self.assertEqual(finding["verdict"], ENGINE.VERDICT_MATERIAL)
        self.assertEqual(finding["metrics"]["cause"], "unexplained")
        self.assertEqual(finding["options"], [])

    def test_this_month_is_set_against_the_same_days_last_season(self):
        rows = []
        for season in (2025, 2026):
            for day in days(dt.date(season, 9, 1), dt.date(season, 9, 28)):
                rows.append(("coast", day.isoformat(), 90.0 if season == 2026 else 10.0, 8, 0, 24))
        self.insert(rows)
        params = self.params(comparison="seasons", sides=[
            dict(self.sides("current_month")[0]),
            dict(self.sides("same_period_previous_year")[0], name="coast@previous_year"),
        ])
        finding = COMPARISONS.explain_difference(self.ctx(params))
        sides = finding["metrics"]["sides"]
        self.assertEqual(sides["coast"]["start"], "2026-09-01")
        self.assertEqual(sides["coast@previous_year"]["start"], "2025-09-01")
        self.assertEqual(sides["coast@previous_year"]["end"], "2025-09-28")
        self.assertEqual(finding["metrics"]["gap_days"], 28.0)


class DailyCompletenessTest(ComparisonTestCase):
    def readings(self):
        return {
            "kind": "sqlite", "path": str(self.path), "table": "readings",
            "columns": ["value"], "time_column": "taken",
            "where": "station = ? AND variable = ?", "where_values": ["W4", 32], "limit": 5000,
        }

    def test_days_holding_only_their_first_hours_are_found(self):
        for day in days(dt.date(2026, 8, 13), dt.date(2026, 9, 27)):
            self.insert_readings("W4", day, range(24) if day < dt.date(2026, 8, 25) else range(8))
        finding = COMPARISONS.daily_completeness(self.ctx({
            "source": self.readings(), "window_days": 45, "exclude_recent_days": 2,
        }))
        metrics = finding["metrics"]
        self.assertEqual(finding["verdict"], ENGINE.VERDICT_MATERIAL)
        self.assertEqual(metrics["longest_run_start"], "2026-08-25")
        self.assertEqual(metrics["typical_hours_on_incomplete_days"], 8)
        self.assertEqual(metrics["clock_hours_on_incomplete_days"], [0, 7])

    def test_a_complete_record_is_not_material(self):
        for day in days(dt.date(2026, 8, 1), dt.date(2026, 9, 28)):
            self.insert_readings("W4", day, range(24))
        finding = COMPARISONS.daily_completeness(self.ctx({
            "source": self.readings(), "window_days": 45, "exclude_recent_days": 2,
        }))
        self.assertEqual(finding["verdict"], ENGINE.VERDICT_NOT_MATERIAL)


class StandingStudyTest(ComparisonTestCase):
    def test_a_recurring_study_stays_open_and_reports_its_latest_answer(self):
        self.insert([
            ("a", day.isoformat(), 50.0, 0, 0, 24)
            for day in days(dt.date(2026, 8, 1), dt.date(2026, 9, 28))
        ])
        connection = ENGINE.connect(self.root / "state")
        question = ENGINE.open_question(
            connection, "site:a", "monthly mean", "period_comparison",
            {"source": self.source("a", "risk"), "key": "risk", "measure": "mean",
             "recurring": True, "study": "risk", "min_interval_seconds": 72000},
        )
        registry = dict(ANALYSES.BUILTIN_ANALYSES)
        record = ENGINE.run_question(
            connection, ENGINE.question_by_id(connection, question["id"]), registry,
            {"now": self.now, "limits": {"max_lines": 400}},
        )
        self.assertEqual(record["verdict"], ENGINE.VERDICT_RESOLVED)
        self.assertEqual(ENGINE.question_by_id(connection, question["id"])["status"], ENGINE.QUESTION_OPEN)
        results = ENGINE.study_results(connection, "site:a")
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["study"], "risk")
        self.assertEqual(results[0]["metrics"]["period"], "2026-09")
        connection.close()


class PairHygieneTest(ComparisonTestCase):
    def series(self, name, table, key, provenance=None, where_value="a"):
        source = {"kind": "sqlite", "path": str(self.path), "table": table, "columns": [key]}
        if provenance:
            source["provenance"] = provenance
        return {"name": name, "key": key, "source": source, "subject": f"s:{name}"}

    def test_two_partitions_of_one_column_are_never_paired(self):
        first = self.series("line1", "daily", "risk")
        second = self.series("line2", "daily", "risk")
        self.assertFalse(ANALYSES.pair_eligible(first, second))
        other = self.series("hours", "daily", "hours")
        self.assertTrue(ANALYSES.pair_eligible(first, other))

    def test_declared_model_tables_are_not_observations(self):
        declared = ANALYSES.declared_provenance({"catalog_sources": [{
            "path": str(self.path), "table_metadata": {"daily": {"provenance": "modelled"}},
        }]})
        driver = self.series("rain", "readings", "value")
        response = self.series("risk", "daily", "risk", provenance="observed")
        self.assertFalse(ANALYSES.pair_eligible(driver, response, declared))

    def test_stored_pairs_the_rules_now_refuse_are_closed_with_their_findings(self):
        connection = ENGINE.connect(self.root / "state")
        params = {
            "driver_name": "a", "response_name": "b",
            "driver": {"source": {"kind": "sqlite", "path": str(self.path), "table": "daily",
                                  "columns": ["risk"], "provenance": "observed"}, "key": "risk"},
            "response": {"source": {"kind": "sqlite", "path": str(self.path), "table": "daily",
                                    "columns": ["risk"], "provenance": "observed"}, "key": "risk"},
        }
        question = ENGINE.open_question(
            connection, "s", "a precedes b", "lagged_association", params,
            source=ENGINE.SOURCE_SIGNAL,
        )
        ENGINE.store_finding(connection, {
            "question_id": question["id"], "subject": "s", "analysis": "lagged_association",
            "claim": "a precedes b", "method": "m", "verdict": ENGINE.VERDICT_MATERIAL,
            "metrics": {"rho": 1.0},
        })
        retired = ANALYSES.retire_legacy_pair_questions(connection, {})
        self.assertEqual(retired, [question["id"]])
        row = connection.execute("SELECT status FROM findings WHERE question_id=?", (question["id"],)).fetchone()
        self.assertEqual(row["status"], "retired")
        connection.close()


if __name__ == "__main__":
    unittest.main()
