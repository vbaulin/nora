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
        # Above all three earlier seasons is a fact worth stating, and no more:
        # against three seasons an ordinary year is an extreme half the time.
        self.assertNotIn("anomaly", {item["kind"] for item in metrics["patterns"]})
        self.assertEqual(finding["verdict"], ENGINE.VERDICT_RESOLVED)

    def seasons_of_rain(self, current, earlier):
        rows = []
        for season, total in list(earlier.items()) + [(2026, current)]:
            for day in days(dt.date(season, 9, 1), dt.date(season, 9, 28)):
                rows.append(("a", day.isoformat(), total / 28.0, 0, 0, 24))
        self.insert(rows)
        return COMPARISONS.period_comparison(self.ctx({
            "source": self.source("a", "risk"), "key": "risk", "measure": "sum",
        }))

    def test_an_anomaly_needs_enough_seasons_and_a_value_far_outside_them(self):
        earlier = {2017 + index: 50.0 + 4 * (index % 5) for index in range(9)}
        finding = self.seasons_of_rain(160.0, earlier)
        anomaly = finding["metrics"]["anomaly"]
        self.assertEqual(anomaly["direction"], "above")
        self.assertEqual(anomaly["seasons"], 9)
        self.assertGreater(anomaly["z"], 3)
        self.assertEqual(finding["verdict"], ENGINE.VERDICT_MATERIAL)

    def test_just_beyond_nine_seasons_is_not_an_anomaly(self):
        earlier = {2017 + index: 50.0 + 4 * (index % 5) for index in range(9)}
        finding = self.seasons_of_rain(70.0, earlier)
        kinds = {item["kind"] for item in finding["metrics"]["patterns"]}
        self.assertIn("above_all_earlier", kinds)
        self.assertNotIn("anomaly", kinds)
        self.assertEqual(finding["verdict"], ENGINE.VERDICT_RESOLVED)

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

    def test_absent_this_season_works_for_a_cross_year_season(self):
        rows = []
        for year in (2022, 2023, 2024, 2025):
            start = dt.date(year, 11, 1)
            end = dt.date(year + 1, 2, 28)
            for day in days(start, end):
                rows.append(("a", day.isoformat(), 10.0, 0, 0, 24))
        self.insert(rows)
        finding = COMPARISONS.period_comparison(self.ctx({
            "source": self.source("a", "risk"), "key": "risk",
            "measure": "days_at_or_above", "threshold": 70,
            "season_start_month": 11,
        }))
        patterns = {item["kind"]: item for item in finding["metrics"]["patterns"]}
        self.assertIn("absent_this_season", patterns)
        self.assertGreaterEqual(patterns["absent_this_season"]["months"], 4)

    def test_non_finite_comparison_parameters_fall_back_safely(self):
        self.build()
        finding = COMPARISONS.period_comparison(self.ctx({
            "source": self.source("a", "risk"), "key": "risk",
            "measure": "days_at_or_above", "threshold": 70,
            "min_coverage": float("nan"), "history_seasons": float("inf"),
            "season_start_month": float("nan"),
            "min_anomaly_seasons": float("nan"), "anomaly_z": float("inf"),
            "material_change": float("nan"),
        }))
        self.assertIn(finding["verdict"], {
            ENGINE.VERDICT_INSUFFICIENT, ENGINE.VERDICT_NOT_MATERIAL,
            ENGINE.VERDICT_MATERIAL, ENGINE.VERDICT_RESOLVED,
        })
        self.assertEqual(
            COMPARISONS.resolve_side_window(
                "current_month", dt.date(2026, 12, 3), float("nan"),
            ),
            (dt.date(2026, 11, 1), dt.date(2026, 11, 30)),
        )
        completeness = COMPARISONS.daily_completeness(self.ctx({
            "source": self.source("a", "risk"),
            "window_days": float("nan"), "min_hours": float("inf"),
            "exclude_recent_days": float("nan"),
            "material_run_days": float("nan"), "material_share": float("nan"),
        }))
        text = ENGINE.json_text(completeness)
        json.loads(
            text,
            parse_constant=lambda token: (_ for _ in ()).throw(ValueError(token)),
        )

    def test_early_month_windows_are_not_double_shifted(self):
        for day in range(1, 10):
            anchor = dt.date(2026, 12, day)
            self.assertEqual(
                COMPARISONS.resolve_side_window("current_month", anchor, 10),
                (dt.date(2026, 11, 1), dt.date(2026, 11, 30)),
            )
            self.assertEqual(
                COMPARISONS.resolve_side_window("previous_month", anchor, 10),
                (dt.date(2026, 10, 1), dt.date(2026, 10, 31)),
            )
            self.assertEqual(
                COMPARISONS.resolve_side_window("same_period_previous_year", anchor, 10),
                (dt.date(2025, 11, 1), dt.date(2025, 11, 30)),
            )
            self.assertEqual(
                COMPARISONS.resolve_side_window("last_days:5", anchor, 10),
                (anchor - dt.timedelta(days=4), anchor),
            )
            self.assertEqual(
                COMPARISONS.resolve_side_window("season_to_date:11-01", anchor, 10),
                (dt.date(2026, 11, 1), anchor),
            )
        anchor = dt.date(2026, 12, 15)
        self.assertEqual(
            COMPARISONS.resolve_side_window("current_month", anchor, 10),
            (dt.date(2026, 12, 1), dt.date(2026, 12, 15)),
        )
        self.assertEqual(
            COMPARISONS.resolve_side_window("previous_month", anchor, 10),
            (dt.date(2026, 11, 1), dt.date(2026, 11, 30)),
        )
        self.assertEqual(
            COMPARISONS.resolve_side_window("same_period_previous_year", anchor, 10),
            (dt.date(2025, 12, 1), dt.date(2025, 12, 15)),
        )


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
        for index, day in enumerate(days(dt.date(2026, 4, 1), dt.date(2026, 9, 28))):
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

    def test_a_side_missing_whole_days_is_not_treated_as_complete(self):
        rows = []
        for day in days(dt.date(2026, 9, 1), dt.date(2026, 9, 28)):
            rows.append(("coast", day.isoformat(), 90.0, 8, 0, 24))
        for day in days(dt.date(2026, 9, 1), dt.date(2026, 9, 14)):
            rows.append(("inland", day.isoformat(), 90.0, 8, 0, 24))
        self.insert(rows)
        params = self.params(
            drivers=[],
            sides=[
                {"name": "coast", "window": "current_month",
                 "outcome": self.source("coast", "risk"),
                 "coverage": self.source("coast", "hours")},
                {"name": "inland", "window": "current_month",
                 "outcome": self.source("inland", "risk"),
                 "coverage": self.source("inland", "hours")},
            ],
        )
        finding = COMPARISONS.explain_difference(self.ctx(params))
        self.assertEqual(finding["verdict"], ENGINE.VERDICT_INSUFFICIENT)
        metrics = finding["metrics"]
        self.assertEqual(metrics["sides"]["inland"]["days"], 14)
        self.assertEqual(metrics["sides"]["inland"]["calendar_days"], 28)
        self.assertEqual(metrics["sides"]["inland"]["coverage"], 0.5)
        self.assertIn("inland", metrics["low_coverage_sides"])
        self.assertEqual(metrics["completeness"]["inland"]["incomplete_days"], 14)

    def test_missing_leading_days_in_seasons_count_against_the_declared_window(self):
        rows = []
        for day in days(dt.date(2026, 4, 1), dt.date(2026, 6, 30)):
            rows.append(("this", day.isoformat(), 90.0, 0, 0, 24))
        for day in days(dt.date(2025, 4, 21), dt.date(2025, 6, 30)):
            rows.append(("last", day.isoformat(), 90.0, 0, 0, 24))
        self.insert(rows)
        params = self.params(
            comparison="seasons", drivers=[], coverage={}, anchor_day="2026-06-30",
            sides=[
                {"name": "this", "window": "season_to_date:04-01",
                 "outcome": self.source("this", "risk")},
                {"name": "last", "window": "season_to_date:04-01", "shift_years": -1,
                 "outcome": self.source("last", "risk")},
            ],
        )
        finding = COMPARISONS.explain_difference(self.ctx(params))
        self.assertEqual(finding["verdict"], ENGINE.VERDICT_INSUFFICIENT)
        metrics = finding["metrics"]
        self.assertEqual(metrics["cause"], "incomplete_coverage")
        self.assertEqual(metrics["low_coverage_sides"], ["last"])
        last = metrics["sides"]["last"]
        self.assertEqual(last["start"], "2025-04-01")
        self.assertEqual(last["calendar_days"], 91)
        self.assertEqual(last["days"], 71)
        self.assertEqual(last["missing_days"], 20)
        self.assertLess(last["coverage"], 0.8)

    def test_equal_count_disjoint_recomputation_is_still_a_mismatch(self):
        rows = []
        for index, day in enumerate(days(dt.date(2026, 9, 1), dt.date(2026, 9, 28))):
            rows.append(("board", day.isoformat(),
                         90.0 if index % 2 == 0 else 10.0, 8, 0, 24))
            rows.append(("archive", day.isoformat(), 10.0, 8, 0, 24))
            rows.append(("recomputed", day.isoformat(),
                         90.0 if index % 2 else 10.0, 8, 0, 24))
        self.insert(rows)
        params = self.params(
            comparison="record_vs_archive", drivers=[], coverage={},
            sides=[
                {"name": "board", "window": "current_month",
                 "outcome": self.source("board", "risk"),
                 "reference_outcome": self.source("recomputed", "risk")},
                {"name": "archive", "window": "current_month",
                 "outcome": self.source("archive", "risk")},
            ],
        )
        finding = COMPARISONS.explain_difference(self.ctx(params))
        metrics = finding["metrics"]
        self.assertEqual(metrics["cause"], "recomputation_mismatch")
        self.assertEqual(metrics["recomputation_mismatch_sides"], ["board"])
        reference = metrics["references"]["board"]
        self.assertFalse(reference["consistent"])
        self.assertEqual(reference["observed_outcome_days"], 14)
        self.assertEqual(reference["reference_outcome_days"], 14)
        self.assertEqual(reference["outcome_days_difference"], 0)
        self.assertEqual(reference["share_difference"], 0.0)
        self.assertEqual(len(reference["missed_days"]), 14)
        self.assertEqual(len(reference["extra_days"]), 14)

    def test_independent_recomputation_difference_is_quantified_and_causes_a_mismatch(self):
        rows = []
        for index, day in enumerate(days(dt.date(2026, 9, 1), dt.date(2026, 9, 28))):
            rows.append(("board", day.isoformat(), 90.0 if index % 2 == 0 else 10.0, 8, 0, 24))
            rows.append(("archive", day.isoformat(), 10.0, 8, 0, 24))
        self.insert(rows)
        params = self.params(
            comparison="record_vs_archive", drivers=[], coverage={},
            sides=[
                {"name": "board", "window": "current_month",
                 "outcome": self.source("board", "risk"),
                 "reference_outcome": self.source("archive", "risk")},
                {"name": "archive", "window": "current_month",
                 "outcome": self.source("archive", "risk")},
            ],
        )
        finding = COMPARISONS.explain_difference(self.ctx(params))
        metrics = finding["metrics"]
        self.assertEqual(metrics["cause"], "recomputation_mismatch")
        self.assertEqual(metrics["recomputation_mismatch_sides"], ["board"])
        reference = metrics["references"]["board"]
        self.assertFalse(reference["consistent"])
        self.assertEqual(reference["outcome_days_difference"], 14)
        self.assertEqual(reference["share_difference"], 0.5)
        self.assertEqual(len(reference["missed_days"]), 14)
        self.assertEqual(reference["extra_days"], [])


class ReplayAttributionTest(ComparisonTestCase):
    """A stateful outcome is explained by replaying it, month by month."""

    def setUp(self):
        super().setUp()
        with sqlite3.connect(self.path) as connection:
            connection.execute(
                "CREATE TABLE replay(base TEXT, driver TEXT, day TEXT, value REAL)"
            )
            connection.execute("CREATE TABLE events(field TEXT, kind TEXT, at TEXT)")

    def replay(self, driver):
        return {
            "kind": "sqlite", "path": str(self.path), "table": "replay",
            "columns": ["value"], "time_column": "day",
            "where": "base = ? AND driver = ?", "where_values": ["inland", driver],
            "limit": 5000,
        }

    def build(self, self_matches=True):
        """Coast is high in June and low in April; inland the reverse.

        The index carries over from one day to the next: a hot day inland costs
        the following days too, so no same-day table could find the cause.
        """
        rows, replays = [], []
        for day in days(dt.date(2026, 4, 1), dt.date(2026, 6, 30)):
            coast = 90.0 if day.month == 6 else 10.0
            inland = 90.0 if day.month == 4 else 10.0
            if day.month == 5:
                coast = inland = 90.0 if day.day % 2 else 10.0
            rows.append(("coast", day.isoformat(), coast, 8 if day.month == 6 else 2, 0, 24))
            rows.append(("inland", day.isoformat(), inland, 8 if day.month == 4 else 2, 0, 24))
            own = inland if self_matches or day.day > 3 else 90.0 - inland
            replays.append(("inland", "self", day.isoformat(), own))
            # Inland given the coast's favourable hours behaves like the coast;
            # given the coast's heat days nothing changes.
            replays.append(("inland", "favourable", day.isoformat(), coast))
            replays.append(("inland", "hot", day.isoformat(), inland))
        self.insert(rows)
        with sqlite3.connect(self.path) as connection:
            connection.executemany("INSERT INTO replay VALUES(?,?,?,?)", replays)

    def params(self, **extra):
        def side(name, replay=False):
            item = {
                "name": name, "label": name.capitalize(), "window": "season_to_date:04-01",
                "outcome": self.source(name, "risk"),
                "drivers": {"favourable": self.source(name, "favourable"),
                            "hot": self.source(name, "hot")},
                "coverage": self.source(name, "hours"),
            }
            if replay:
                item["counterfactuals"] = {
                    name: self.replay(name) for name in ("self", "favourable", "hot")
                }
            return item
        params = {
            "study": "powdery", "comparison": "sites", "breakdown": "month",
            "outcome": {"key": "risk", "threshold": 70},
            "drivers": [
                {"name": "favourable", "key": "favourable",
                 "condition": {"op": ">=", "value": 6}, "direction": "raises"},
                {"name": "hot", "key": "hot",
                 "condition": {"op": ">=", "value": 1}, "direction": "lowers"},
            ],
            "coverage": {"key": "hours", "min": 20, "mode": "column"},
            "sides": [side("coast"), side("inland", replay=True)],
            "options": [{"id": "observe_in_vineyard", "cost": "none", "params": {}}],
            "anchor_day": "2026-06-30",
        }
        params.update(extra)
        return params

    def test_months_that_cancel_over_the_season_are_found_and_explained_by_replay(self):
        self.build()
        finding = COMPARISONS.explain_difference(self.ctx(self.params()))
        metrics = finding["metrics"]
        # 30 high days on each side: the season total hides everything.
        self.assertEqual(metrics["gap_days"], 0.0)
        self.assertEqual(finding["verdict"], ENGINE.VERDICT_MATERIAL)
        self.assertEqual(metrics["material_periods"], ["2026-04-", "2026-06+"])
        self.assertTrue(metrics["replay_consistent"])
        june = next(item for item in metrics["periods"] if item["period"] == "2026-06")
        self.assertEqual(june["sides"]["coast"]["outcome_days"], 30)
        self.assertEqual(june["sides"]["inland"]["outcome_days"], 0)
        top = june["drivers"][0]
        self.assertEqual((top["name"], top["method"]), ("favourable", "replay"))
        self.assertEqual(top["counterfactual_days"], 30)
        self.assertEqual(top["explained_share"], 1.0)
        self.assertEqual(top["sides"]["coast"]["condition_days"], 30)
        hot = next(item for item in june["drivers"] if item["name"] == "hot")
        self.assertEqual(hot["explained_share"], 0.0)
        self.assertEqual(june["cause"], "conditions")
        may = next(item for item in metrics["periods"] if item["period"] == "2026-05")
        self.assertFalse(may["material"])
        self.assertEqual(finding["headline"]["periods"], ["2026-04-", "2026-06+"])

    def test_a_replay_that_does_not_reproduce_its_own_side_explains_nothing(self):
        self.build(self_matches=False)
        finding = COMPARISONS.explain_difference(self.ctx(self.params()))
        metrics = finding["metrics"]
        self.assertFalse(metrics["replay_consistent"])
        june = next(item for item in metrics["periods"] if item["period"] == "2026-06")
        self.assertEqual(june["cause"], "unexplained")
        self.assertTrue(all(item["explained_share"] is None for item in june["drivers"]))
        self.assertEqual(metrics["cause"], "unexplained")

    def test_last_season_is_compared_day_for_day(self):
        rows = []
        for season, high in ((2025, 4), (2026, 6)):
            for day in days(dt.date(season, 4, 1), dt.date(season, 6, 30)):
                rows.append(("coast", day.isoformat(), 90.0 if day.month == high else 10.0,
                             0, 0, 24))
        self.insert(rows)
        params = self.params(comparison="seasons", drivers=[], sides=[
            {"name": "coast", "window": "season_to_date:04-01",
             "outcome": self.source("coast", "risk")},
            {"name": "coast@previous_year", "window": "season_to_date:04-01",
             "shift_years": -1, "outcome": self.source("coast", "risk")},
        ])
        finding = COMPARISONS.explain_difference(self.ctx(params))
        sides = finding["metrics"]["sides"]
        self.assertEqual(sides["coast@previous_year"]["start"], "2025-04-01")
        self.assertEqual(sides["coast@previous_year"]["end"], "2025-06-30")
        self.assertEqual(finding["metrics"]["material_periods"], ["2026-04-", "2026-06+"])
        april = finding["metrics"]["periods"][0]
        self.assertEqual(april["sides"]["coast@previous_year"]["outcome_days"], 30)

    def test_a_recorded_event_one_side_ignores_is_named_before_any_condition(self):
        rows = []
        for day in days(dt.date(2026, 9, 1), dt.date(2026, 9, 28)):
            rows.append(("board", day.isoformat(), 10.0, 0, 0, 24))
            rows.append(("archive", day.isoformat(), 90.0, 0, 0, 24))
        self.insert(rows)
        with sqlite3.connect(self.path) as connection:
            connection.executemany("INSERT INTO events VALUES(?,?,?)", [
                ("f", "treatment", "2026-08-27T08:00:00+00:00"),
                ("f", "treatment", "2026-09-12T08:00:00+00:00"),
                ("f", "treatment", "2026-03-01T08:00:00+00:00"),
            ])
        params = {
            "comparison": "record_vs_archive", "outcome": {"key": "risk", "threshold": 70},
            "coverage": {"key": "hours", "min": 20, "mode": "column"},
            "option_causes": ["incomplete_record"],
            "options": [{"id": "observe_in_vineyard"}],
            "known_events": [{
                "name": "treatment", "lookback_days": 14,
                "source": {"kind": "sqlite", "path": str(self.path), "table": "events",
                           "columns": ["at"], "time_column": "at",
                           "where": "field = ? AND kind = ?", "where_values": ["f", "treatment"]},
            }],
            "sides": [
                {"name": "board", "window": "current_month", "outcome": self.source("board", "risk"),
                 "coverage": self.source("board", "hours")},
                {"name": "archive", "window": "current_month",
                 "outcome": self.source("archive", "risk"),
                 "coverage": self.source("archive", "hours")},
            ],
        }
        finding = COMPARISONS.explain_difference(self.ctx(params))
        self.assertEqual(finding["metrics"]["cause"], "known_events")
        self.assertEqual(finding["metrics"]["known_events"][0]["count"], 2)
        # A treated field is not a fault in the record: nothing is asked.
        self.assertEqual(finding["options"], [])


class SameDayGuardTest(unittest.TestCase):
    """Without a replay, a same-day rate must point the declared way and rest on days."""

    def attribution(self, condition_a, condition_b, direction):
        window = [dt.date(2026, 7, day) for day in range(1, 31)]
        days_by_side = {"a": window, "b": window}
        outcome = {"a": set(window[:25]), "b": set(window[:10])}
        condition = {"a": set(window[:condition_a]), "b": set(window[:condition_b])}
        return COMPARISONS.attribute(
            {"name": "hot", "direction": direction}, ["a", "b"], outcome, condition, days_by_side,
        )

    def test_a_condition_more_frequent_on_the_side_it_works_against_is_refused(self):
        item = self.attribution(20, 8, "lowers")
        self.assertIsNone(item["explained_share"])
        self.assertEqual(item["rejected"], "direction")
        self.assertIsNotNone(self.attribution(20, 8, "raises")["explained_share"])

    def test_a_rate_resting_on_a_single_day_is_refused(self):
        window = [dt.date(2026, 7, day) for day in range(1, 31)]
        item = COMPARISONS.attribute(
            {"name": "rain"}, ["a", "b"],
            {"a": set(window[:25]), "b": set(window[:10])},
            {"a": set(window[:2]), "b": set(window[:1])},
            {"a": window, "b": window},
        )
        self.assertIsNone(item["explained_share"])
        self.assertEqual(item["rejected"], "too_few_days")

    def test_a_target_stratum_is_never_pooled_from_the_other_side(self):
        window = [dt.date(2026, 7, day) for day in range(1, 31)]
        item = COMPARISONS.attribute(
            {"name": "hot", "direction": "raises"}, ["a", "b"],
            {"a": set(window[:25]), "b": set(window[:10])},
            {"a": set(window[:20]), "b": set(window[:1])},
            {"a": window, "b": window},
        )
        self.assertIsNone(item["explained_share"])
        self.assertEqual(item["rejected"], "too_few_days")


class StudyLifecycleTest(ComparisonTestCase):
    """Standing studies outlive replies, failed reads and changed answers."""

    def study(self, connection):
        return ENGINE.open_question(
            connection, "site:a", "sites differ", "explain_difference",
            {"recurring": True, "study": "risk", "comparison": "sites"},
            origin="pack",
        )

    def finding(self, connection, question, verdict, cause):
        return ENGINE.store_finding(connection, {
            "question_id": question["id"], "subject": "site:a",
            "analysis": "explain_difference", "claim": "sites differ", "method": "m",
            "sample_size": 56, "verdict": verdict, "metrics": {"cause": cause},
            "headline": {"cause": cause}, "options": [{"id": "observe"}],
        })

    def test_a_reply_does_not_end_a_standing_study(self):
        for decision in ("accepted", "rejected"):
            connection = ENGINE.connect(self.root / decision)
            question = self.study(connection)
            finding = self.finding(connection, question, ENGINE.VERDICT_MATERIAL, "conditions")
            ENGINE.record_decision(
                connection, finding["id"], decision, option_id="observe",
            )
            asked = ENGINE.question_by_id(connection, question["id"])
            self.assertEqual(asked["status"], ENGINE.QUESTION_OPEN, decision)
            self.assertEqual(len(ENGINE.study_results(connection, "site:a")), 1)
            # The same conclusion is not open for delivery again.
            again = self.finding(connection, question, ENGINE.VERDICT_MATERIAL, "conditions")
            self.assertNotEqual(again["status"], "open")
            connection.close()

    def test_a_refusal_still_closes_a_one_off_question(self):
        connection = ENGINE.connect(self.root / "state")
        question = ENGINE.open_question(connection, "s", "c", "level_shift", {"key": "x"})
        finding = ENGINE.store_finding(connection, {
            "question_id": question["id"], "subject": "s", "analysis": "level_shift",
            "claim": "c", "method": "m", "verdict": ENGINE.VERDICT_MATERIAL,
        })
        ENGINE.record_decision(connection, finding["id"], "rejected")
        self.assertEqual(
            ENGINE.question_by_id(connection, question["id"])["status"], ENGINE.QUESTION_CLOSED,
        )
        self.assertFalse(ENGINE.reopen_retired_question(connection, question["id"]))
        connection.close()

    def test_a_changed_answer_retires_the_old_one_and_a_return_reopens_it(self):
        connection = ENGINE.connect(self.root / "state")
        question = self.study(connection)
        registry = {"explain_difference": None}
        answers = iter([
            (ENGINE.VERDICT_MATERIAL, "incomplete_record"),
            (ENGINE.VERDICT_NOT_MATERIAL, "no_material_difference"),
            (ENGINE.VERDICT_MATERIAL, "incomplete_record"),
        ])

        def analysis(ctx):
            verdict, cause = next(answers)
            return {"analysis": "explain_difference", "method": "m", "verdict": verdict,
                    "metrics": {"cause": cause}, "headline": {"cause": cause}}

        registry["explain_difference"] = analysis
        asked = ENGINE.question_by_id(connection, question["id"])
        first = ENGINE.run_question(connection, asked, registry, {})
        second = ENGINE.run_question(connection, asked, registry, {})
        statuses = dict(connection.execute("SELECT id, status FROM findings").fetchall())
        self.assertEqual(statuses[first["id"]], "superseded")
        self.assertEqual(statuses[second["id"]], "open")
        self.assertEqual(ENGINE.study_results(connection, "site:a")[0]["finding_id"], second["id"])
        third = ENGINE.run_question(connection, asked, registry, {})
        self.assertEqual(third["id"], first["id"])
        statuses = dict(connection.execute("SELECT id, status FROM findings").fetchall())
        self.assertEqual(statuses[first["id"]], "open")
        self.assertEqual(statuses[second["id"]], "superseded")
        self.assertEqual(ENGINE.study_results(connection, "site:a")[0]["finding_id"], first["id"])
        connection.close()

    def test_the_current_answer_is_the_last_one_reached_not_the_last_one_written(self):
        """An unchanged finding is not rewritten, so its timestamp stays old."""
        connection = ENGINE.connect(self.root / "state")
        question = self.study(connection)
        asked = ENGINE.question_by_id(connection, question["id"])
        answers = iter([
            (ENGINE.VERDICT_INSUFFICIENT, "none"), (ENGINE.VERDICT_MATERIAL, "incomplete_record"),
            (ENGINE.VERDICT_INSUFFICIENT, "none"),
        ])

        def analysis(ctx):
            verdict, cause = next(answers)
            return {"analysis": "explain_difference", "method": "m", "verdict": verdict,
                    "metrics": {"cause": cause}, "headline": {"cause": cause}}

        registry = {"explain_difference": analysis}
        quiet = ENGINE.run_question(connection, asked, registry, {})
        loud = ENGINE.run_question(connection, asked, registry, {})
        # A person declines the loud one; later the question is quiet again and
        # that unchanged row keeps its first timestamp.
        ENGINE.record_decision(connection, loud["id"], "rejected")
        connection.execute("UPDATE findings SET updated_at='2020-01-01T00:00:00+00:00' WHERE id=?",
                           (quiet["id"],))
        connection.commit()
        again = ENGINE.run_question(connection, asked, registry, {})
        self.assertEqual(again["id"], quiet["id"])
        current = ENGINE.study_results(connection, "site:a")[0]
        self.assertEqual(current["finding_id"], quiet["id"])
        self.assertEqual(current["verdict"], ENGINE.VERDICT_INSUFFICIENT)
        connection.close()

    def test_a_pack_that_declares_nothing_once_gets_its_studies_back(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("research_run_lifecycle", SKILL / "run.py")
        runner = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(runner)
        connection = ENGINE.connect(self.root / "state")
        item = {"subject": "site:a", "claim": "c", "analysis": "period_comparison",
                "params": {"recurring": True}, "priority": 40}
        statuses = []
        for declared in ([item], [], [item]):
            pack = {"name": "pack", "questions": lambda context, declared=declared: declared}
            runner.pack_questions(connection, [pack], {})
            statuses.append(connection.execute("SELECT status FROM questions").fetchone()[0])
        self.assertEqual(statuses, ["open", "closed", "open"])
        connection.close()


class ImportOrderTest(unittest.TestCase):
    def test_either_module_can_be_imported_first(self):
        import subprocess
        for order in ("import comparisons, analyses", "import analyses, comparisons"):
            result = subprocess.run(
                [sys.executable, "-c",
                 f"{order}; assert 'explain_difference' in analyses.BUILTIN_ANALYSES"],
                cwd=SKILL, capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)


class DailyCompletenessTest(ComparisonTestCase):
    def test_multi_year_tail_reaching_window_start_still_shows_leading_outage(self):
        journal = self.root / "multi-year.jsonl"
        lines = []
        for day in days(dt.date(2025, 12, 1), dt.date(2026, 9, 28)):
            if dt.date(2026, 8, 14) <= day <= dt.date(2026, 8, 23):
                continue
            for hour in range(24):
                moment = dt.datetime.combine(day, dt.time(hour), dt.timezone.utc)
                lines.append(json.dumps({
                    "timestamp": moment.isoformat(), "value": 20.0,
                }))
        journal.write_text("\n".join(lines) + "\n", encoding="utf-8")
        finding = COMPARISONS.daily_completeness(self.ctx({
            "source": {
                "kind": "journal", "path": str(journal),
                "max_bytes": 120 * 1024,
            },
            "window_days": 45, "exclude_recent_days": 2,
        }))
        metrics = finding["metrics"]
        self.assertFalse(metrics["read_truncated"])
        self.assertEqual(metrics["days"], 45)
        self.assertGreaterEqual(metrics["incomplete_days"], 10)
        self.assertGreaterEqual(metrics["empty_days"], 10)
        self.assertEqual(finding["verdict"], ENGINE.VERDICT_MATERIAL)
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

    def test_complete_journal_window_is_not_a_tail_of_missing_hours(self):
        journal = self.root / "hourly.jsonl"
        lines = []
        for day in days(dt.date(2026, 8, 15), dt.date(2026, 9, 28)):
            for hour in range(24):
                moment = dt.datetime.combine(day, dt.time(hour), dt.timezone.utc)
                lines.append(json.dumps({
                    "timestamp": moment.isoformat(), "station": "W4",
                    "variable": 32, "value": 20.0,
                }))
        journal.write_text("\n".join(lines) + "\n", encoding="utf-8")
        finding = COMPARISONS.daily_completeness(self.ctx({
            "source": {"kind": "journal", "path": str(journal)},
            "window_days": 45, "exclude_recent_days": 1,
        }))
        metrics = finding["metrics"]
        self.assertEqual(finding["verdict"], ENGINE.VERDICT_NOT_MATERIAL)
        self.assertEqual(metrics["days"], 45)
        self.assertEqual(metrics["incomplete_days"], 0)
        self.assertEqual(metrics["empty_days"], 0)

    def test_subdaily_sqlite_window_above_default_row_limit_is_complete(self):
        rows = []
        for day in days(dt.date(2026, 8, 15), dt.date(2026, 9, 28)):
            for half_hour in range(48):
                hour, minute = divmod(half_hour * 30, 60)
                rows.append((
                    "W4", 32, f"{day.isoformat()}T{hour:02d}:{minute:02d}:00", 20.0,
                ))
        with sqlite3.connect(self.path) as connection:
            connection.executemany("INSERT INTO readings VALUES(?,?,?,?)", rows)
        finding = COMPARISONS.daily_completeness(self.ctx({
            "source": {
                "kind": "sqlite", "path": str(self.path), "table": "readings",
                "columns": ["value"], "time_column": "taken",
                "where": "station = ? AND variable = ?", "where_values": ["W4", 32],
            },
            "window_days": 45, "exclude_recent_days": 1,
        }))
        self.assertEqual(finding["verdict"], ENGINE.VERDICT_NOT_MATERIAL)
        self.assertEqual(finding["metrics"]["days"], 45)
        self.assertEqual(finding["metrics"]["empty_days"], 0)

    def test_truncated_journal_read_does_not_invent_missing_prefix_days(self):
        journal = self.root / "hourly.jsonl"
        lines = []
        for day in days(dt.date(2026, 8, 15), dt.date(2026, 9, 28)):
            for hour in range(24):
                moment = dt.datetime.combine(day, dt.time(hour), dt.timezone.utc)
                lines.append(json.dumps({
                    "timestamp": moment.isoformat(), "value": 20.0,
                }))
        journal.write_text("\n".join(lines) + "\n", encoding="utf-8")
        finding = COMPARISONS.daily_completeness(self.ctx({
            "source": {"kind": "journal", "path": str(journal), "max_bytes": 30 * 1024},
            "window_days": 45, "exclude_recent_days": 1,
        }))
        metrics = finding["metrics"]
        self.assertTrue(metrics["read_truncated"])
        self.assertLess(metrics["days"], 45)
        self.assertEqual(metrics["empty_days"], 0)
        self.assertNotEqual(finding["verdict"], ENGINE.VERDICT_MATERIAL)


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
