"""Synthetic evidence-integrity checks; no hardware or external services."""

import datetime as dt
import json
import random
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills" / "research_agent"))
import analyses as a
import engine


START = dt.date(2020, 1, 1)
NOW = dt.datetime(2030, 1, 1, tzinfo=dt.timezone.utc)


def series(values, days=None, **extra):
    days = range(len(values)) if days is None else days
    return {
        "key": "value", "time_key": "day",
        "source": {"kind": "inline", "records": [
            {"day": (START + dt.timedelta(days=day)).isoformat(), "value": value}
            for day, value in zip(days, values)
        ]}, **extra,
    }


def association(left, right, **params):
    return a.lagged_association({
        "now": NOW, "params": {"driver": left, "response": right, **params},
    })


class TemporalAssociationTest(unittest.TestCase):
    def test_changes_require_consecutive_calendar_days(self):
        self.assertEqual(a.daily_differences({
            "2020-01-01": 1, "2020-01-02": 4, "2020-01-07": 9,
            "2020-01-08": 11,
        }), {"2020-01-02": 3, "2020-01-08": 2})

    def test_gapped_linear_trends_do_not_invent_a_lead(self):
        rng = random.Random(17)
        left = [day + rng.gauss(0, .05) for day in range(800)]
        right = [day + rng.gauss(0, .05) for day in range(800)]
        days, day = [], 0
        for _ in range(140):
            day += rng.choice([1, 2, 7])
            days.append(day)
        result = association(series([left[d] for d in days], days),
                             series([right[d] for d in days], days), lags=[3])
        self.assertNotEqual(result["verdict"], "material_unresolved")

    def test_sample_floor_counts_changes_not_levels(self):
        values = [random.Random(i).random() for i in range(30)]
        result = association(series(values), series(values), lags=[0])
        self.assertEqual(result["verdict"], "insufficient_data")

    def test_null_regression_seed_six_is_rejected(self):
        rng = random.Random(6)
        left, right = [[rng.gauss(0, 1) for _ in range(60)] for _ in range(2)]
        result = association(series(left), series(right))
        self.assertEqual(result["verdict"], "not_material")
        self.assertTrue(all(row["effective_pairs"] <= row["pairs"] / 2
                            for row in result["metrics"]["by_lag"]))

    def test_independent_noise_is_conservative_across_1000_fixed_seeds(self):
        discoveries = 0
        for seed in range(1000):
            rng = random.Random(seed)
            left, right = [[rng.gauss(0, 1) for _ in range(60)] for _ in range(2)]
            result = association(series(left), series(right))
            discoveries += result["verdict"] == "material_unresolved"
        self.assertLessEqual(discoveries, 10)

    def test_real_leads_remain_detectable(self):
        for seed in range(20):
            rng = random.Random(seed)
            left = [rng.gauss(0, 1) for _ in range(140)]
            right = [(left[i - 3] if i >= 3 else 0) + rng.gauss(0, .5)
                     for i in range(140)]
            result = association(series(left), series(right))
            self.assertEqual(result["verdict"], "material_unresolved", seed)
            self.assertEqual(result["metrics"]["strongest_lag_days"], 3)

    def test_real_lead_survives_missing_dates_in_either_series(self):
        rng = random.Random(3)
        left = [rng.gauss(0, 1) for _ in range(140)]
        right = [(left[i - 3] if i >= 3 else 0) + rng.gauss(0, .3) for i in range(140)]
        first, second = series(left), series(right)
        for spec, stride in ((first, 13), (second, 17)):
            spec["source"]["records"] = [row for i, row in enumerate(spec["source"]["records"])
                                          if i % stride]
        result = association(first, second)
        self.assertEqual(result["verdict"], "material_unresolved")
        self.assertEqual(result["metrics"]["strongest_lag_days"], 3)
        self.assertLess(result["sample_size"], 136)

    def test_serial_penalty_recognises_smooth_changes(self):
        rng = random.Random(8)
        left, right = [], []
        for output in (left, right):
            state = 0
            for _ in range(140):
                state = .97 * state + rng.gauss(0, 1)
                output.append(state)
        days = [(START + dt.timedelta(days=i)).isoformat() for i in range(140)]
        self.assertLess(a.serial_effective_sample_size(left, right, days), 35)

    def test_future_only_evidence_is_insufficient(self):
        values = [random.Random(i).random() for i in range(140)]
        future = series(values, range(5000, 5140))
        self.assertEqual(association(future, future)["verdict"], "insufficient_data")

    def test_forecast_and_modelled_sources_are_not_observations(self):
        for provenance in ("forecast", "modelled", "simulated"):
            spec = series(list(range(140)))
            spec["source"]["provenance"] = provenance
            self.assertEqual(a.load_daily({"now": NOW}, spec), {})

    def test_row_provenance_and_invalid_values_are_filtered(self):
        spec = series([1, 2, 3, 4, float("nan"), float("inf")])
        records = spec["source"]["records"]
        records[1]["is_forecast"] = True
        records[2]["evidence_kind"] = "modelled"
        records[3]["is_prediction"] = "1"
        self.assertEqual(a.load_daily({"now": NOW}, spec), {"2020-01-01": 1})

    def test_unqualified_series_respects_source_time_column(self):
        spec = {"key": "value", "source": {
            "kind": "inline", "time_column": "captured", "records": [
                {"captured": "2020-01-01", "value": 3},
            ],
        }}
        self.assertEqual(a.load_daily({"now": NOW}, spec), {"2020-01-01": 3})

    def test_explicit_invalid_time_cannot_fall_back_to_processing_time(self):
        self.assertIsNone(a.record_moment({
            "observed_at": "invalid", "timestamp": "2020-01-01",
        }, "observed_at"))

    def test_wrapping_window_cannot_create_a_future_observation_day(self):
        spec = series([])
        spec.update(time_key="timestamp", hours=[22, 6])
        spec["source"]["records"] = [{"timestamp": "2020-01-01T22:00:00Z", "value": 1}]
        context = {"now": dt.datetime(2020, 1, 1, 23, tzinfo=dt.timezone.utc)}
        self.assertEqual(a.load_daily(context, spec), {})
        self.assertEqual(a.load_daily_variants(context, spec)[0]["daily"], {})

    def test_large_lag_search_is_bounded(self):
        with self.assertRaises(ValueError):
            association(series([]), series([]), lags=list(range(1000)))


class OrderingAndFiniteValueTest(unittest.TestCase):
    def test_reverse_and_shuffled_jsonl_are_ordered_before_level_shift(self):
        values = [1.0] * 15 + [10.0] * 15
        records = [
            {"day": (START + dt.timedelta(days=index)).isoformat(), "value": value}
            for index, value in enumerate(values)
        ]
        orders = [list(reversed(records))]
        shuffled = list(records)
        random.Random(4).shuffle(shuffled)
        orders.append(shuffled)
        with tempfile.TemporaryDirectory() as directory:
            for index, ordered in enumerate(orders):
                path = Path(directory) / f"order_{index}.jsonl"
                path.write_text(
                    "\n".join(json.dumps(record) for record in ordered) + "\n",
                    encoding="utf-8",
                )
                finding = a.level_shift({"now": NOW, "params": {
                    "source": {"kind": "journal", "path": str(path)},
                    "key": "value",
                }})
                self.assertEqual(finding["verdict"], "material_unresolved")
                self.assertGreater(finding["metrics"]["shift"], 0)
                self.assertEqual(finding["headline"]["direction"], "up")

    def test_non_finite_inputs_are_rejected_and_output_is_strict_json(self):
        for value in (float("nan"), float("inf"), float("-inf"), "nan", "inf"):
            self.assertIsNone(engine.as_float(value))
        self.assertEqual(engine.as_float("1.5"), 1.5)
        wall = a.wall_test([10] * 20 + [100] * 25 + [50] * 5 + [float("inf"), float("nan")])
        self.assertTrue(wall["is_wall"])
        self.assertEqual(wall["top"], 100)
        text = engine.json_text({
            "a": float("nan"), "b": float("inf"), "c": [1, float("-inf")],
        })
        self.assertNotIn("NaN", text)
        self.assertNotIn("Infinity", text)
        parsed = json.loads(
            text, parse_constant=lambda token: (_ for _ in ()).throw(ValueError(token)),
        )
        self.assertEqual(parsed, {"a": None, "b": None, "c": [1, None]})

    def test_source_disagreement_with_nan_stays_finite(self):
        records = lambda offset: [
            {"day": (START + dt.timedelta(days=index)).isoformat(),
             "value": float("nan") if offset and index == 0 else index + offset}
            for index in range(20)
        ]
        primary = records(0)
        primary[0]["value"] = float("nan")
        finding = a.source_disagreement({
            "now": NOW, "params": {
                "primary": {"kind": "inline", "records": primary},
                "reference": {"kind": "inline", "records": records(0)},
                "key": "value", "time_key": "day", "tolerance": 0.5,
            },
        })
        self.assertTrue(all(
            not isinstance(value, float) or value == value
            for value in finding["metrics"].values()
        ))
        text = engine.json_text(finding["metrics"])
        self.assertNotIn("NaN", text)
        self.assertNotIn("Infinity", text)
        json.loads(text, parse_constant=lambda token: (_ for _ in ()).throw(ValueError(token)))

    def test_journal_reader_rejects_non_finite_json_literals(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bad.jsonl"
            path.write_text(
                '{"day": "2020-01-01", "value": 1}\n'
                '{"day": "2020-01-02", "value": NaN}\n'
                '{"day": "2020-01-03", "value": Infinity}\n'
                '{"day": "2020-01-04", "value": 2}\n',
                encoding="utf-8",
            )
            records = a.read_journal(path)
            self.assertEqual([record["value"] for record in records], [1, 2])

    def test_journal_window_reports_truncation_and_limits(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "window.jsonl"
            lines = [
                f'{{"timestamp": "2020-01-{index + 1:02d}T00:00:00+00:00", "value": {index}}}'
                for index in range(20)
            ]
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            full, truncated = a.read_journal_window(path)
            self.assertFalse(truncated)
            self.assertEqual(len(full), 20)
            tail, truncated = a.read_journal_window(path, max_bytes=len(lines[0]) * 4 + 5)
            self.assertTrue(truncated)
            self.assertLess(len(tail), 20)
            self.assertGreater(len(tail), 0)

    def test_journal_reader_zero_max_lines_returns_empty(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "window.jsonl"
            path.write_text(
                "\n".join(
                    json.dumps({"timestamp": (START + dt.timedelta(days=index)).isoformat(),
                                "value": index})
                    for index in range(5)
                ) + "\n",
                encoding="utf-8",
            )
            self.assertEqual(a.read_journal(path, max_lines=0), [])
            self.assertEqual(a.read_journal(path, max_lines=-1), [])

    def test_journal_window_truncated_only_when_tail_cannot_reach_not_before(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "long.jsonl"
            path.write_text(
                "\n".join(
                    json.dumps({
                        "timestamp": (START + dt.timedelta(days=index)).isoformat(),
                        "value": index,
                    })
                    for index in range(400)
                ) + "\n",
                encoding="utf-8",
            )
            max_bytes = 4000
            # The tail reaches back well before day 350, so the window is whole.
            records, truncated = a.read_journal_window(
                path, not_before=(START + dt.timedelta(days=350)).isoformat(),
                max_bytes=max_bytes,
            )
            self.assertFalse(truncated)
            self.assertGreater(len(records), 0)
            # Day 300 is before the earliest row the tail can contain.
            records, truncated = a.read_journal_window(
                path, not_before=(START + dt.timedelta(days=300)).isoformat(),
                max_bytes=max_bytes,
            )
            self.assertTrue(truncated)
            self.assertGreater(len(records), 0)

    def test_sqlite_window_pads_timezones_and_filters_calendar_days(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "offset.db"
            connection = sqlite3.connect(path)
            connection.execute("CREATE TABLE readings(day TEXT, value REAL)")
            connection.executemany("INSERT INTO readings VALUES(?,?)", [
                ("2026-09-01T00:30:00+02:00", 1.0),
                ("2026-09-01T23:30:00-02:00", 2.0),
                ("2026-09-02T00:30:00+02:00", 3.0),
            ])
            connection.commit()
            connection.close()
            records, truncated = a.load_window_records({}, {
                "kind": "sqlite", "path": str(path), "table": "readings",
                "columns": ["value"], "time_column": "day",
            }, dt.date(2026, 9, 1), dt.date(2026, 9, 1))
            self.assertFalse(truncated)
            self.assertEqual([row["value"] for row in records], [1.0, 2.0])

    def test_non_finite_numeric_parameters_fall_back_safely(self):
        now = dt.datetime(2020, 1, 10, tzinfo=dt.timezone.utc)
        records = [
            {
                "timestamp": (START + dt.timedelta(days=index)).isoformat(),
                "value": 10.0 + index % 3,
                "upper": 11.0 + index % 4,
                "risk": index % 2,
                "outcome": "clean",
                "lat": 41.0 + index * 0.01,
                "lon": 1.0,
            }
            for index in range(30)
        ]
        inline = {"kind": "inline", "records": records}
        for bad in (float("nan"), float("inf"), "nan", "Infinity"):
            findings = [
                a.threshold_materiality({
                    "now": now, "params": {
                        "source": inline, "lower_key": "value", "upper_key": "upper",
                        "threshold": 11, "coverage_tolerance": bad,
                    },
                }),
                a.outcome_calibration({
                    "now": now, "params": {
                        "alerts": inline, "outcomes": inline, "outcome_key": "outcome",
                        "positive_labels": ["bad"], "negative_labels": ["clean"],
                        "response_days": bad, "min_labels": bad,
                    },
                }),
                a.neighbour_reports({
                    "now": now, "params": {
                        "events": inline, "origin": [41.0, 1.0],
                        "window_days": bad, "local_radius_km": bad,
                        "regional_radius_km": bad, "local_value": 0,
                        "alert_threshold": 5,
                    },
                }),
                a.baseline_deviation({
                    "now": now, "params": {
                        "source": inline, "key": "value", "period_key": "timestamp",
                        "period_slice": bad, "require_coverage": True,
                        "min_coverage_pct": bad, "min_baseline": bad,
                        "deviation_threshold": bad, "relative_threshold": bad,
                        "coverage": {"sample_pct": 100},
                    },
                }),
            ]
            for finding in findings:
                if finding is not None:
                    text = engine.json_text(finding)
                    json.loads(
                        text,
                        parse_constant=lambda token: (_ for _ in ()).throw(
                            ValueError(token)
                        ),
                    )
        with self.assertRaises(ValueError):
            a.lagged_association({
                "now": now, "params": {
                    "driver": {"source": inline, "key": "value"},
                    "response": {"source": inline, "key": "upper"},
                    "lags": [float("nan")],
                },
            })
        finding = a.lagged_association({
            "now": now, "params": {
                "driver": {"source": inline, "key": "value"},
                "response": {"source": inline, "key": "upper"},
                "min_pairs": float("nan"), "alpha": float("inf"),
                "min_abs_rho": float("nan"),
            },
        })
        self.assertIn(finding["verdict"], {
            engine.VERDICT_INSUFFICIENT, engine.VERDICT_NOT_MATERIAL,
            engine.VERDICT_MATERIAL, engine.VERDICT_RESOLVED,
        })

    def test_load_window_records_is_time_bounded_for_sqlite(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "window.db"
            connection = sqlite3.connect(path)
            connection.execute("CREATE TABLE readings(day TEXT, value REAL)")
            connection.executemany("INSERT INTO readings VALUES(?,?)", [
                ((START + dt.timedelta(days=index)).isoformat(), index)
                for index in range(1, 200)
            ])
            connection.commit()
            connection.close()
            records, truncated = a.load_window_records({}, {
                "kind": "sqlite", "path": str(path), "table": "readings",
                "columns": ["value"], "time_column": "day",
            }, dt.date(2020, 1, 5), dt.date(2020, 1, 10))
            self.assertFalse(truncated)
            self.assertEqual(len(records), 6)
            self.assertEqual(records[0]["value"], 4)
            self.assertEqual(records[-1]["value"], 9)


class CatalogueIntegrityTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "evidence.db"
        self.connection = sqlite3.connect(self.path)

    def tearDown(self):
        self.connection.close()
        self.temp.cleanup()

    def catalogue(self, **options):
        self.connection.commit()
        return a.discover_sqlite_series({
            "path": str(self.path), "cache": False, "sample_rows": 1000, **options,
        })

    def test_acquisition_axis_wins_over_batch_processing_timestamps(self):
        self.connection.execute("CREATE TABLE trace(observed_at TEXT, updated_at TEXT, value REAL)")
        self.connection.executemany("INSERT INTO trace VALUES(?,?,?)", [
            ((START + dt.timedelta(days=i // 2)).isoformat(),
             (NOW + dt.timedelta(seconds=i)).isoformat(), i / 7) for i in range(120)
        ])
        items = self.catalogue()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["time_key"], "observed_at")
        self.assertEqual(len(a.load_daily({"now": NOW}, items[0])), 60)

    def test_ambiguous_axes_require_metadata(self):
        self.connection.execute("CREATE TABLE trace(clock_a TEXT, clock_b TEXT, value REAL)")
        self.connection.executemany("INSERT INTO trace VALUES(?,?,?)", [
            ((START + dt.timedelta(days=i)).isoformat(),
             (START + dt.timedelta(days=i + 3)).isoformat(), i / 7) for i in range(40)
        ])
        self.assertEqual(self.catalogue(), [])
        items = self.catalogue(table_metadata={"trace": {"time_column": "clock_a"}})
        self.assertEqual(items[0]["time_key"], "clock_a")

    def test_timestamp_and_day_choose_the_subdaily_acquisition_axis(self):
        rows = [{"day": "2020-01-01", "timestamp": f"2020-01-01T{i:02d}:00:00Z"}
                for i in range(24)]
        self.assertEqual(a._moment_column(rows, ["day", "timestamp"]), ("timestamp", True))

    def test_all_identity_keys_survive_the_partition_budget(self):
        self.connection.execute(
            "CREATE TABLE trace(apparatus TEXT, channel TEXT, source TEXT, day TEXT, value REAL, "
            "PRIMARY KEY(apparatus,channel,source,day))"
        )
        self.connection.executemany("INSERT INTO trace VALUES(?,?,?,?,?)", [
            (unit, channel, source, (START + dt.timedelta(days=i)).isoformat(),
             i + (100 if source == "forecast" else 0))
            for unit in ("a", "b") for channel in ("x", "y")
            for source in ("observed", "forecast") for i in range(40)
        ])
        items = self.catalogue()
        self.assertEqual(len(items), 8)
        for item in items:
            self.assertEqual(item["source"]["where"].count(" = ?"), 3)
            values = a.read_sqlite(str(self.path), "trace", ["value"], "day",
                                   where=item["source"]["where"],
                                   where_values=item["source"]["where_values"])
            self.assertIn(values[0]["value"], (0, 100))
            daily = a.load_daily({"now": NOW}, item)
            if "forecast" in item["source"]["where_values"]:
                self.assertEqual(daily, {})
            else:
                self.assertEqual(list(daily.values()), list(range(40)))
        limited = self.catalogue(max_partitions_per_table=2)
        self.assertEqual(len(limited), 2)
        self.assertTrue(all(item["source"]["where"].count(" = ?") == 3 for item in limited))

    def test_binary_measurement_is_not_its_own_partition(self):
        self.connection.execute("CREATE TABLE counts(day TEXT, detections INTEGER)")
        self.connection.executemany("INSERT INTO counts VALUES(?,?)", [
            ((START + dt.timedelta(days=i)).isoformat(), i % 2) for i in range(120)
        ])
        items = self.catalogue()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["key"], "detections")
        self.assertIsNone(items[0]["source"]["where"])

    def test_latest_bounded_sqlite_read_is_chronological(self):
        self.connection.execute("CREATE TABLE trace(day TEXT, value REAL)")
        self.connection.executemany("INSERT INTO trace VALUES(?,?)", [
            ((START + dt.timedelta(days=i)).isoformat(), i) for i in range(120)
        ])
        self.connection.commit()
        rows = a.read_sqlite(str(self.path), "trace", ["value"], "day", limit=30)
        self.assertEqual([row["value"] for row in rows], list(range(90, 120)))
        spec = {"key": "value", "time_key": "day", "source": {
            "kind": "sqlite", "path": str(self.path), "table": "trace",
            "columns": ["value"], "time_column": "day", "limit": 30,
        }}
        cutoff = dt.datetime(2020, 3, 10, tzinfo=dt.timezone.utc)
        daily = a.load_daily({"now": cutoff}, spec)
        self.assertEqual(list(daily.values()), list(range(40, 70)))

    def test_sqlite_keeps_provenance_columns_for_filtering(self):
        self.connection.execute("CREATE TABLE trace(day TEXT, value REAL, is_forecast INTEGER)")
        self.connection.executemany("INSERT INTO trace VALUES(?,?,?)", [
            ((START + dt.timedelta(days=i)).isoformat(), i, i % 2) for i in range(60)
        ])
        self.connection.commit()
        daily = a.load_daily({"now": NOW}, {"key": "value", "time_key": "day", "source": {
            "kind": "sqlite", "path": str(self.path), "table": "trace", "columns": ["value"],
        }})
        self.assertEqual(list(daily.values()), list(range(0, 60, 2)))

    def test_forecast_table_is_classified_without_a_domain_name(self):
        self.assertEqual(a.source_provenance({"table": "latency_forecast_daily"}), "forecast")
        self.assertEqual(a.source_provenance({"table": "latency_forecast_daily",
                                              "provenance": "observed"}), "observed")


class BaselineIntegrityTest(unittest.TestCase):
    def reports(self):
        return [{"start": f"{year}-04-01", "end": f"{year}-04-30", "value": 30,
                 "status": "success", "coverage": {"sample_pct": 100}}
                for year in (2023, 2024, 2025, 2026)]

    def ask(self, records, **options):
        return a.baseline_deviation({"now": NOW, "params": {
            "source": {"kind": "inline", "records": records}, "key": "value",
            "period_key": "end", "period_slice": 4, "current_period": "2026",
            "match_period_start_key": "start", "require_coverage": True,
            "min_coverage_pct": 80, **options,
        }})

    def test_matched_covered_periods_remain_usable(self):
        self.assertEqual(self.ask(self.reports())["verdict"], "not_material")

    def test_mismatched_month_day_windows_are_excluded(self):
        for key, value in (("start", "2023-03-01"), ("end", "2023-09-30")):
            records = self.reports()
            records[0][key] = value
            result = self.ask(records)
            self.assertEqual(result["verdict"], "insufficient_data")
            self.assertEqual(result["metrics"]["excluded_periods"]["2023"], "unmatched_period")

    def test_current_missing_or_zero_coverage_does_not_mean_zero_exposure(self):
        for coverage in ({}, {"sample_pct": 0}, {"sample_pct": 79}, {"sample_pct": None}):
            records = self.reports()
            records[-1].update(value=0, coverage=coverage)
            self.assertEqual(self.ask(records)["verdict"], "insufficient_data")

    def test_no_data_status_is_excluded(self):
        records = self.reports()
        records[-1].update(status="no_data", value=0)
        self.assertEqual(self.ask(records)["verdict"], "insufficient_data")

    def test_coverage_keys_can_select_the_metric_relevant_measurement(self):
        records = self.reports()
        for record in records:
            record["coverage"]["unrelated_pct"] = 0
        result = self.ask(records, coverage_keys=["coverage.sample_pct"])
        self.assertEqual(result["verdict"], "not_material")
        result = self.ask(records, coverage_key="coverage.sample_pct")
        self.assertEqual(result["verdict"], "not_material")

    def test_supplied_missing_coverage_path_cannot_fall_back_to_other_metrics(self):
        result = self.ask(self.reports(), coverage_key="coverage.other_pct")
        self.assertEqual(result["verdict"], "insufficient_data")

    def test_missing_current_year_cannot_promote_the_previous_year(self):
        self.assertEqual(self.ask(self.reports()[:-1])["verdict"], "insufficient_data")

    def test_coverage_is_opt_in_for_legacy_generic_records(self):
        records = self.reports()
        for record in records:
            record.pop("coverage")
            record.pop("status")
        self.assertEqual(self.ask(records, require_coverage=False)["verdict"], "not_material")

    def test_future_periods_do_not_enter_a_historical_baseline(self):
        records = self.reports() + [{"start": "2027-04-01", "end": "2027-04-30", "value": 999}]
        result = self.ask(records)
        self.assertEqual(result["metrics"]["baseline_periods"], 3)
        self.assertNotIn("2027", result["metrics"]["period_values"])

    def test_refresh_failure_cannot_supply_the_current_period(self):
        source = {"kind": "inline", "records": self.reports(),
                  "refresh": {"kind": "skill", "name": "fixture"}}
        with mock.patch.object(a, "run_skill", side_effect=ValueError("unavailable")):
            records = a.load_records(source)
        self.assertIn("unavailable", records[-1]["_research_refresh_error"])
        result = self.ask(records)
        self.assertEqual(result["verdict"], "insufficient_data")
        self.assertEqual(result["metrics"]["excluded_periods"]["2026"], "current_refresh_failed")

    def test_skill_timeout_respects_remaining_monotonic_budget(self):
        source = {"kind": "inline", "records": [], "refresh": {
            "kind": "skill", "name": "fixture", "timeout": 170,
        }}
        with mock.patch.object(a.time, "monotonic", return_value=100), \
                mock.patch.object(a, "run_skill", return_value={}) as run:
            a.load_records(source, {"deadline_monotonic": 102.5})
        self.assertEqual(run.call_args.kwargs["timeout"], 2.5)

    def test_expired_budget_does_not_run_a_skill(self):
        with mock.patch.object(a.time, "monotonic", return_value=103), \
                mock.patch.object(a, "run_skill") as run:
            with self.assertRaises(TimeoutError):
                a.load_records({"kind": "skill", "name": "fixture"},
                               {"deadline_monotonic": 102.5})
        run.assert_not_called()

    def test_failed_json_status_is_not_a_successful_refresh(self):
        with mock.patch.object(a, "run_skill", return_value={"status": "error"}):
            with self.assertRaises(ValueError):
                a.load_records({"kind": "skill", "name": "fixture"})


if __name__ == "__main__":
    unittest.main()
