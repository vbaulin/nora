"""Relationships within one experiment, and tests on later observations."""

import datetime as dt
import json
import random
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path

SKILL = Path(__file__).resolve().parents[1] / "skills" / "research_agent"
sys.path.insert(0, str(SKILL))
import analyses  # noqa: E402
import engine  # noqa: E402
import experiments  # noqa: E402

START = dt.datetime(2026, 3, 1, 8, tzinfo=dt.timezone.utc)


class ExperimentCase(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name)
        self.connection = engine.connect(str(self.root / "state"))
        self.addCleanup(self.connection.close)

    def series(self, count, delay=2, strength=1.0, seed=1, noise=0.4):
        rng = random.Random(seed)
        drive = [rng.gauss(0, 1) for _ in range(count + delay)]
        return [(drive[i + delay], 5 + strength * drive[i] + rng.gauss(0, noise)) for i in range(count)]

    def write(self, rows, minutes=5):
        (self.root / "j").mkdir(exist_ok=True)
        with open(self.root / "j" / "bench.jsonl", "w") as handle:
            for index, (a, b) in enumerate(rows):
                handle.write(json.dumps({
                    "timestamp": (START + dt.timedelta(minutes=minutes * index)).isoformat(),
                    "iteration": index, "success": True,
                    "result": {"heater": a, "temperature": b}}) + "\n")
        return START + dt.timedelta(minutes=minutes * len(rows))

    def context(self, now):
        return {"journal_dirs": [str(self.root / "j")], "now": now, "limits": {"max_lines": 5000}}

    def ask(self, question, now):
        return engine.run_question(self.connection, question, analyses.BUILTIN_ANALYSES, self.context(now))

    def discover(self, rows):
        now = self.write(rows)
        raised = experiments.scan_running_experiments(self.connection, self.context(now), {"max_lines": 5000})
        self.assertEqual(len(raised), 1)
        return raised[0], self.ask(raised[0], now), now


class DailyConfirmationTest(ExperimentCase):
    def daily_series(self, days=130, seed=7):
        rng = random.Random(seed)
        driver = [rng.gauss(50, 10) for _ in range(days)]
        response = [driver[index - 1] if index else driver[0] for index in range(days)]
        return driver, response

    def params(self, driver_source, found_at, time_key="taken"):
        return {
            "driver": {"source": driver_source, "key": "a", "time_key": time_key,
                       "label": "driver"},
            "response": {"source": driver_source, "key": "b", "time_key": time_key,
                         "label": "response"},
            "step_seconds": 86400.0, "lag_steps": 1, "expected_rho": 0.8,
            "required_pairs": 30, "found_at": found_at.isoformat(),
        }

    def test_subdaily_sqlite_confirmation_reads_time_filtered_rows(self):
        driver, response = self.daily_series()
        start = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)
        database = self.root / "bench.db"
        rows = []
        for day in range(len(driver)):
            for slot in range(288):
                moment = start + dt.timedelta(days=day, minutes=5 * slot)
                rows.append((moment.isoformat(), driver[day], response[day]))
        with sqlite3.connect(database) as connection:
            connection.execute("CREATE TABLE bench(taken TEXT, a REAL, b REAL)")
            connection.executemany("INSERT INTO bench VALUES(?,?,?)", rows)
        found_at = start + dt.timedelta(days=70, hours=23, minutes=59)
        now = start + dt.timedelta(days=130)
        source = {
            "kind": "sqlite", "path": str(database), "table": "bench",
            "columns": ["a", "b"], "time_column": "taken",
        }
        result = experiments.confirm_association({
            "now": now, "params": self.params(source, found_at),
        })
        self.assertEqual(result["verdict"], engine.VERDICT_RESOLVED, result["metrics"])
        self.assertEqual(result["metrics"]["new_pairs"], 30)

    def test_subdaily_jsonl_confirmation_reads_time_filtered_rows(self):
        driver, response = self.daily_series()
        start = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)
        path = self.root / "bench.jsonl"
        lines = []
        for day in range(len(driver)):
            for slot in range(96):
                moment = start + dt.timedelta(days=day, minutes=15 * slot)
                lines.append(json.dumps({
                    "taken": moment.isoformat(),
                    "a": driver[day], "b": response[day],
                }))
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        found_at = start + dt.timedelta(days=70, hours=23, minutes=59)
        now = start + dt.timedelta(days=130)
        source = {"kind": "journal", "path": str(path)}
        result = experiments.confirm_association({
            "now": now, "params": self.params(source, found_at),
        })
        self.assertEqual(result["verdict"], engine.VERDICT_RESOLVED, result["metrics"])
        self.assertEqual(result["metrics"]["new_pairs"], 30)

    def test_daily_confirmation_waits_instead_of_deciding_on_todays_partial_day(self):
        base = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)
        records = []
        for day in range(31):
            for hour in range(24):
                moment = base + dt.timedelta(days=day, hours=hour)
                records.append({
                    "timestamp": moment.isoformat(),
                    "a": float(day), "b": float(day),
                })
        records.append({
            "timestamp": dt.datetime(2026, 2, 1, tzinfo=dt.timezone.utc).isoformat(),
            "a": 31.0, "b": 31.0,
        })
        source = {"kind": "inline", "records": records, "time_column": "timestamp"}
        params = self.params(source, dt.datetime(
            2026, 1, 1, 12, tzinfo=dt.timezone.utc,
        ), time_key="timestamp")
        result = experiments.confirm_association({
            "now": dt.datetime(2026, 2, 1, 0, 30, tzinfo=dt.timezone.utc),
            "params": params,
        })
        self.assertEqual(result["verdict"], engine.VERDICT_INSUFFICIENT)
        # Jan 2-31 are 30 complete days after the discovery; differencing and
        # the one-day lag leave 28 aligned pairs. Including Feb 1's partial
        # hour would make it 29 and let a partial day move the count.
        self.assertEqual(result["metrics"]["new_pairs"], 28)


class ScannerBoundTest(ExperimentCase):
    def write_channels(self, rows):
        (self.root / "j").mkdir(exist_ok=True)
        with open(self.root / "j" / "bench.jsonl", "w") as handle:
            for index, row in enumerate(rows):
                record = {
                    "timestamp": (START + dt.timedelta(minutes=5 * index)).isoformat(),
                }
                record.update(row)
                handle.write(json.dumps(record) + "\n")
        return START + dt.timedelta(minutes=5 * len(rows))

    def test_expired_deadline_stops_the_pair_scanner_without_writes(self):
        now = self.write(self.series(80))
        before = self.connection.total_changes
        raised = experiments.scan_running_experiments(
            self.connection, self.context(now),
            {"max_lines": 5000, "deadline_monotonic": time.monotonic() - 1},
        )
        self.assertEqual(raised, [])
        self.assertEqual(self.connection.total_changes, before)

    def test_non_finite_deadline_stops_the_pair_scanner_without_writes(self):
        now = self.write(self.series(80))
        before = self.connection.total_changes
        for deadline in (float("nan"), float("inf")):
            raised = experiments.scan_running_experiments(
                self.connection, self.context(now),
                {"max_lines": 5000, "deadline_monotonic": deadline},
            )
            self.assertEqual(raised, [])
        self.assertEqual(self.connection.total_changes, before)

    def test_known_timed_pairs_do_not_starve_a_new_pair(self):
        rng = random.Random(11)
        old_keys = ("a", "b", "c")
        rows = [{key: rng.gauss(0, 1) for key in old_keys} for _ in range(80)]
        now = self.write_channels(rows)
        first = experiments.scan_running_experiments(
            self.connection, self.context(now),
            {"max_lines": 5000, "max_new_pairs": 50},
        )
        self.assertEqual(len(first), 3)
        extended = [dict(row, d=rng.gauss(0, 1)) for row in rows]
        now = self.write_channels(extended)
        second = experiments.scan_running_experiments(
            self.connection, self.context(now),
            {"max_lines": 5000, "max_new_pairs": 1, "max_pair_checks": 1},
        )
        self.assertEqual(len(second), 1)
        self.assertIn(".d", second[0]["origin"])

    def test_a_closed_timed_pair_is_not_rewritten_by_the_scanner(self):
        now = self.write(self.series(80))
        raised = experiments.scan_running_experiments(
            self.connection, self.context(now), {"max_lines": 5000},
        )
        self.assertEqual(len(raised), 1)
        engine.mark_question(
            self.connection, raised[0]["id"], status=engine.QUESTION_CLOSED,
        )
        before = self.connection.total_changes
        again = experiments.scan_running_experiments(
            self.connection, self.context(now), {"max_lines": 5000},
        )
        self.assertEqual(again, [])
        self.assertEqual(self.connection.total_changes, before)


class SearchTest(ExperimentCase):
    def test_a_delay_is_found_in_an_experiment_of_a_few_hours(self):
        _, finding, _ = self.discover(self.series(80))
        self.assertEqual(finding["verdict"], engine.VERDICT_MATERIAL)
        self.assertEqual(finding["metrics"]["relation"],
                         "temperature follows heater after 10 minutes in bench, in the same direction")

    def test_a_row_number_is_not_a_measurement(self):
        rows = [{"iteration": i, "value": random.Random(i).random()} for i in range(40)]
        self.assertEqual(analyses.numeric_keys(rows), ["value"])
        temperatures = [{"value": 20.0 + i} for i in (0, 1, 3, 4, 4, 5, 7)]
        self.assertEqual(analyses.numeric_keys(temperatures), ["value"])

    def test_unrelated_channels_are_rarely_taken_for_related(self):
        wrong = 0
        for seed in range(150):
            rng = random.Random(1000 + seed)
            a = b = 0.0
            rows = []
            for _ in range(120):  # slow independent drifts are the hard case
                a, b = 0.9 * a + rng.gauss(0, 1), 0.9 * b + rng.gauss(0, 1)
                rows.append((a, b))
            now = self.write(rows)
            source = {"kind": "journal", "path": str(self.root / "j" / "bench.jsonl")}
            finding = experiments.timed_association({**self.context(now), "params": {
                "driver": {"source": source, "key": "result.heater"},
                "response": {"source": source, "key": "result.temperature"}}})
            wrong += finding["verdict"] == engine.VERDICT_MATERIAL
        self.assertLessEqual(wrong, 4)


class ConfirmationTest(ExperimentCase):
    def follow(self, later):
        rows = self.series(80)
        original, finding, found = self.discover(rows)
        question = engine.question_by_id(self.connection, finding["confirmation_question"]["id"])
        waiting = self.ask(question, found)
        self.assertEqual(waiting["verdict"], engine.VERDICT_INSUFFICIENT)
        self.assertEqual(waiting["metrics"]["new_pairs"], 0)
        now = self.write(rows + later)
        return original, finding, self.ask(question, now)

    def test_a_real_relationship_holds_on_later_observations(self):
        original, _, result = self.follow(self.series(260, seed=9))
        self.assertEqual(result["verdict"], engine.VERDICT_RESOLVED, result["metrics"])
        self.assertEqual(engine.question_by_id(self.connection, original["id"])["status"], engine.QUESTION_OPEN)

    def test_a_relationship_that_does_not_hold_is_withdrawn(self):
        original, finding, result = self.follow(self.series(260, seed=9, strength=0))
        self.assertEqual(result["verdict"], engine.VERDICT_NOT_MATERIAL)
        self.assertEqual(engine.finding_by_id(self.connection, finding["id"])["status"], "refuted")
        self.assertEqual(engine.question_by_id(self.connection, original["id"])["status"], engine.QUESTION_CLOSED)

    def test_the_discovery_data_cannot_change_the_test(self):
        rows, later = self.series(80), self.series(260, seed=9)
        _, finding, _ = self.discover(rows)
        question = engine.question_by_id(self.connection, finding["confirmation_question"]["id"])
        now = self.write(rows + later)
        first = experiments.confirm_association({**self.context(now), "params": question["params"]})
        now = self.write([(0.0, 0.0)] * len(rows) + later)
        second = experiments.confirm_association({**self.context(now), "params": question["params"]})
        self.assertEqual(first["metrics"], second["metrics"])

    def test_one_discovery_is_tested_once(self):
        original, finding, now = self.discover(self.series(80))
        self.assertIsNone(self.ask(original, now + dt.timedelta(hours=1)).get("confirmation_question"))

    def test_non_finite_confirmation_parameters_are_refused(self):
        source = {"kind": "inline", "records": []}
        base = {
            "found_at": START.isoformat(),
            "driver": {"source": source, "key": "a"},
            "response": {"source": source, "key": "b"},
            "step_seconds": 300.0, "lag_steps": 1,
            "expected_rho": 0.5, "required_pairs": 30,
        }
        cases = (
            ("step_seconds", float("nan")), ("step_seconds", float("inf")),
            ("step_seconds", 0), ("lag_steps", float("nan")),
            ("expected_rho", float("inf")), ("required_pairs", float("nan")),
            ("required_pairs", 0),
        )
        for field, value in cases:
            with self.assertRaises(ValueError):
                experiments.confirm_association({"params": {**base, field: value}})
        self.assertIsInstance(experiments.required_pairs(float("nan")), int)

    def test_the_sample_is_large_enough_for_the_strength_that_was_found(self):
        self.assertGreater(experiments.required_pairs(0.4), experiments.required_pairs(0.8))
        held = 0
        for seed in range(60):
            rows = self.series(80, seed=seed)
            now = self.write(rows + self.series(260, seed=500 + seed))
            source = {"kind": "journal", "path": str(self.root / "j" / "bench.jsonl")}
            result = experiments.confirm_association({**self.context(now), "params": {
                "driver": {"source": source, "key": "result.heater"},
                "response": {"source": source, "key": "result.temperature"},
                "found_at": (START + dt.timedelta(minutes=400)).isoformat(), "step_seconds": 300.0,
                "lag_steps": 2, "expected_rho": 0.9, "required_pairs": experiments.required_pairs(0.9)}})
            held += result["verdict"] == engine.VERDICT_RESOLVED
        self.assertGreaterEqual(held, 54)


if __name__ == "__main__":
    unittest.main()
