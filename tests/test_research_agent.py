"""The research engine must be useful, quiet, and domain-neutral.

Useful: it finds the shapes worth a second look in ordinary monitor journals.
Quiet: a constant channel, an ordinary maximum and a settled question produce
nothing. Domain-neutral: a vineyard question is expressed as parameters for the
same analyses that read a camera or a microphone journal.
"""

import datetime as dt
import importlib.util
import json
import random
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "skills" / "research_agent"
sys.path.insert(0, str(SKILL))

ENGINE_SPEC = importlib.util.spec_from_file_location("engine", SKILL / "engine.py")
ENGINE = importlib.util.module_from_spec(ENGINE_SPEC)
sys.modules["engine"] = ENGINE
ENGINE_SPEC.loader.exec_module(ENGINE)

ANALYSES_SPEC = importlib.util.spec_from_file_location("analyses", SKILL / "analyses.py")
ANALYSES = importlib.util.module_from_spec(ANALYSES_SPEC)
sys.modules["analyses"] = ANALYSES
ANALYSES_SPEC.loader.exec_module(ANALYSES)

RUN_SPEC = importlib.util.spec_from_file_location("research_run", SKILL / "run.py")
RUN = importlib.util.module_from_spec(RUN_SPEC)
RUN_SPEC.loader.exec_module(RUN)


class ResearchTestCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.journals = self.root / "monitors"
        self.journals.mkdir()
        self.now = dt.datetime.now(dt.timezone.utc)

    def tearDown(self):
        self.temp.cleanup()

    def write_journal(self, name, records):
        path = self.journals / name
        path.write_text(
            "\n".join(json.dumps(record) for record in records), encoding="utf-8",
        )
        return path

    def steady(self, name="steady.jsonl", samples=40, value=0.5, interval_minutes=30):
        return self.write_journal(name, [
            {
                "timestamp": (self.now - dt.timedelta(minutes=(samples - index) * interval_minutes)).isoformat(),
                "value": round(value + (index % 3) * 0.01, 3),
            }
            for index in range(samples)
        ])

    def connection(self):
        return ENGINE.connect(str(self.root / "state"))

    def context(self, **extra):
        base = {
            "journal_dirs": [str(self.journals)],
            "calibration_sources": {},
            "now": self.now,
            "limits": {"max_lines": 400},
            "params_in": {},
        }
        base.update(extra)
        return base

    def run_skill(self, payload):
        proc = subprocess.run(
            [str(SKILL / "run.sh")],
            input=json.dumps(payload).encode("utf-8"),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60, check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
        return json.loads(proc.stdout.decode("utf-8"))


class SignalScanTest(ResearchTestCase):
    def test_a_steady_journal_raises_no_questions(self):
        self.steady()
        connection = self.connection()
        raised = ANALYSES.scan_journals(connection, self.context())
        self.assertEqual(raised, [])

    def test_a_constant_channel_is_not_a_discovery(self):
        self.write_journal("constant.jsonl", [
            {
                "timestamp": (self.now - dt.timedelta(minutes=(30 - index) * 10)).isoformat(),
                "battery": 100, "mode": 3,
            }
            for index in range(30)
        ])
        connection = self.connection()
        self.assertEqual(ANALYSES.scan_journals(connection, self.context()), [])

    def test_an_ordinary_counter_maximum_is_not_a_range_limit(self):
        self.write_journal("counter.jsonl", [
            {
                "timestamp": (self.now - dt.timedelta(minutes=(40 - index) * 10)).isoformat(),
                "events": index % 5,
            }
            for index in range(40)
        ])
        connection = self.connection()
        raised = ANALYSES.scan_journals(connection, self.context())
        self.assertEqual([item["analysis"] for item in raised], [])

    def test_a_clipped_sensor_is_found(self):
        random.seed(11)
        self.write_journal("light.jsonl", [
            {
                "timestamp": (self.now - dt.timedelta(minutes=(60 - index) * 10)).isoformat(),
                "lux": min(100.0, round(random.gauss(88, 14), 1)),
            }
            for index in range(60)
        ])
        connection = self.connection()
        raised = ANALYSES.scan_journals(connection, self.context())
        self.assertIn("ceiling_saturation", [item["analysis"] for item in raised])

    def test_a_level_shift_is_not_hidden_by_its_own_size(self):
        self.write_journal("ripeness.jsonl", [
            {
                "timestamp": (self.now - dt.timedelta(hours=(40 - index) * 3)).isoformat(),
                "purple_ratio": round(0.10 + (0.35 if index >= 20 else 0.0), 3),
            }
            for index in range(40)
        ])
        connection = self.connection()
        raised = ANALYSES.scan_journals(connection, self.context())
        self.assertIn("level_shift", [item["analysis"] for item in raised])

    def test_a_stopped_source_is_found(self):
        self.write_journal("audio.jsonl", [
            {
                "timestamp": (
                    self.now - dt.timedelta(days=2)
                    - dt.timedelta(minutes=(30 - index) * 30)
                ).isoformat(),
                "rms": 0.2 + (index % 7) * 0.01,
            }
            for index in range(30)
        ])
        connection = self.connection()
        raised = ANALYSES.scan_journals(connection, self.context())
        self.assertIn("data_gap", [item["analysis"] for item in raised])

    def test_duplicate_timestamp_old_batch_is_stale(self):
        moment = (self.now - dt.timedelta(days=10)).isoformat()
        path = self.write_journal("batch.jsonl", [
            {"timestamp": moment, "value": index} for index in range(5)
        ])
        connection = self.connection()
        raised = ANALYSES.scan_journals(connection, self.context())
        self.assertIn("data_gap", [item["analysis"] for item in raised])
        finding = ANALYSES.data_gap({
            "now": self.now,
            "params": {"source": {"kind": "journal", "path": str(path)}},
        })
        self.assertEqual(finding["verdict"], ENGINE.VERDICT_MATERIAL)
        self.assertTrue(finding["headline"]["stale"])
        self.assertEqual(finding["metrics"]["typical_interval_seconds"], 0.0)


class CycleTest(ResearchTestCase):
    def test_a_cycle_stays_inside_its_budget(self):
        for index in range(6):
            self.write_journal(f"probe_{index}.jsonl", [
                {
                    "timestamp": (self.now - dt.timedelta(hours=(30 - step) * 2)).isoformat(),
                    "value": round(1.0 + (2.0 if step >= 15 else 0.0), 3),
                }
                for step in range(30)
            ])
        connection = self.connection()
        result = ENGINE.cycle(
            connection, ANALYSES.BUILTIN_ANALYSES, self.context(),
            budget={"max_questions": 2, "max_seconds": 10},
            scanners=ANALYSES.BUILTIN_SCANNERS,
        )
        self.assertLessEqual(len(result["investigated"]), 2)
        self.assertGreater(len(result["raised"]), 2)

    def test_questions_with_different_scopes_keep_separate_findings(self):
        self.write_journal("two_channels.jsonl", [
            {
                "timestamp": (self.now - dt.timedelta(hours=(30 - index) * 2)).isoformat(),
                "left": round(1.0 + (2.0 if index >= 15 else 0.0), 3),
                "right": round(5.0 + (9.0 if index >= 15 else 0.0), 3),
            }
            for index in range(30)
        ])
        connection = self.connection()
        result = ENGINE.cycle(
            connection, ANALYSES.BUILTIN_ANALYSES, self.context(),
            budget={"max_questions": 4}, scanners=ANALYSES.BUILTIN_SCANNERS,
        )
        identifiers = {item["id"] for item in result["investigated"] if item.get("id")}
        self.assertEqual(len(identifiers), len(result["investigated"]))

    def test_an_answered_question_is_not_asked_again(self):
        self.steady()
        connection = self.connection()
        question = ENGINE.open_question(
            connection, "steady", "the level of value changed", "level_shift",
            {"source": {"kind": "journal", "path": str(self.journals / "steady.jsonl")},
             "key": "value"},
        )
        finding = ENGINE.run_question(
            connection, question, ANALYSES.BUILTIN_ANALYSES, self.context(),
        )
        self.assertEqual(finding["verdict"], ENGINE.VERDICT_NOT_MATERIAL)
        self.assertEqual(
            ENGINE.list_questions(connection, status=ENGINE.QUESTION_OPEN), [],
        )

    def test_findings_reach_the_nano_evidence_journal(self):
        self.steady()
        connection = self.connection()
        question = ENGINE.open_question(
            connection, "steady", "did the source stop", "data_gap",
            {"source": {"kind": "journal", "path": str(self.journals / "steady.jsonl")}},
        )
        finding = ENGINE.run_question(
            connection, question, ANALYSES.BUILTIN_ANALYSES, self.context(),
        )
        journal = self.root / "experiments.jsonl"
        self.assertTrue(ENGINE.journal_finding(str(journal), finding))
        entry = json.loads(journal.read_text(encoding="utf-8").splitlines()[0])
        self.assertEqual(entry["task_id"], "autonomous_research")
        self.assertIn("verdict", entry)
        self.assertIn("metrics_after", entry)


class BacklogSchedulingTest(ResearchTestCase):
    def question(self, connection, subject, priority=40, source=ENGINE.SOURCE_SIGNAL,
                 analysis="probe", interval=None):
        params = {} if interval is None else {"min_interval_seconds": interval}
        return ENGINE.open_question(
            connection, subject, "check the recorded evidence", analysis,
            params, source=source, priority=priority,
        )

    @staticmethod
    def inconclusive(ctx):
        return {"method": "fixture analysis", "verdict": ENGINE.VERDICT_INSUFFICIENT}

    def test_due_selection_streams_beyond_cooling_down_priority_rows(self):
        connection = self.connection()
        for index in range(20):
            question = self.question(
                connection, f"weekly-{index}", priority=80,
                source=ENGINE.SOURCE_PACK, interval=7 * 86400,
            )
            ENGINE.mark_question(connection, question["id"], ran=True)
        # Not a signal: this must be found by the ordinary priority selection,
        # not just by the reserved exploration slot.
        due = self.question(connection, "due", source=ENGINE.SOURCE_OPERATOR)
        self.assertEqual(
            [item["id"] for item in ENGINE.due_questions(connection, limit=3)],
            [due["id"]],
        )
        self.assertEqual(ENGINE.due_questions(connection, limit=0), [])

    def test_exploration_gets_the_first_slot_without_displacing_all_priority_work(self):
        connection = self.connection()
        monitors = [self.question(
            connection, f"monitor-{index}", priority=90,
            source=ENGINE.SOURCE_PACK, interval=0,
        ) for index in range(3)]
        for question in monitors:
            ENGINE.mark_question(connection, question["id"], ran=True)
        signals = [self.question(connection, f"signal-{index}") for index in range(3)]
        scanner = mock.Mock(side_effect=AssertionError("backlog must precede scanning"))
        for signal in signals:
            result = ENGINE.cycle(
                connection, {"probe": self.inconclusive}, self.context(),
                scanners=[scanner], budget={"max_questions": 3},
            )
            selected = [item["question_id"] for item in result["investigated"]]
            self.assertEqual(selected[0], signal["id"])
            self.assertEqual(len(set(selected) & {item["id"] for item in monitors}), 2)
            self.assertEqual(len(selected), 3)
        scanner.assert_not_called()

    def test_live_shaped_backlog_drains_then_returns_to_quiet_cycles(self):
        connection = self.connection()
        for analysis, count, priority in (
            ("source_disagreement", 5, 80), ("baseline_deviation", 10, 45),
        ):
            for index in range(count):
                question = self.question(
                    connection, f"{analysis}-{index}", priority=priority,
                    source=ENGINE.SOURCE_PACK, analysis=analysis, interval=7 * 86400,
                )
                ENGINE.mark_question(connection, question["id"], ran=True)
        monitor = self.question(
            connection, "wetness", priority=70, source=ENGINE.SOURCE_PACK,
            analysis="threshold_materiality",
        )
        connection.execute(
            "UPDATE questions SET runs=63, last_run_at=? WHERE id=?",
            ((self.now - dt.timedelta(hours=7)).isoformat(), monitor["id"]),
        )
        connection.commit()
        signals = [self.question(
            connection, f"pair-{index}", analysis="lagged_association",
        ) for index in range(354)]
        registry = {name: self.inconclusive for name in (
            "source_disagreement", "baseline_deviation", "threshold_materiality",
            "lagged_association",
        )}
        ENGINE.meta_set(connection, "evidence_signature", "unchanged")
        ENGINE.meta_set(connection, "last_cycle_at", ENGINE.iso_now())
        scanner = mock.Mock(side_effect=AssertionError("do not add pairs while draining"))
        visited = []
        for _ in range(120):
            result = ENGINE.cycle(
                connection, registry, self.context(), signature="unchanged",
                scanners=[scanner],
            )
            if result["skipped"]:
                break
            self.assertLessEqual(len(result["investigated"]), 3)
            visited.extend(item["question_id"] for item in result["investigated"])
        self.assertTrue(result["skipped"])
        self.assertEqual(len(visited), 355)
        self.assertEqual(len(set(visited)), 355)
        self.assertTrue({item["id"] for item in signals} <= set(visited))
        self.assertEqual(ENGINE.question_by_id(connection, monitor["id"])["runs"], 64)
        database = self.root / "state" / "research.db"
        before = database.stat().st_mtime_ns, connection.total_changes
        for _ in range(3):
            self.assertTrue(ENGINE.cycle(
                connection, registry, self.context(), signature="unchanged",
                scanners=[scanner],
            )["skipped"])
        self.assertEqual((database.stat().st_mtime_ns, connection.total_changes), before)
        scanner.assert_not_called()

    def test_answered_refused_and_previously_attempted_rows_do_not_wake_backlog(self):
        connection = self.connection()
        for status in (ENGINE.QUESTION_ANSWERED, ENGINE.QUESTION_CLOSED):
            question = self.question(connection, status)
            ENGINE.mark_question(connection, question["id"], status=status)
            self.question(connection, status)  # rediscovery must not reopen it
        attempted = self.question(connection, "attempted", interval=7 * 86400)
        ENGINE.mark_question(connection, attempted["id"], ran=True)
        ENGINE.meta_set(connection, "evidence_signature", "same")
        ENGINE.meta_set(connection, "last_cycle_at", ENGINE.iso_now())
        before = connection.total_changes
        self.assertFalse(ENGINE.cycle_needed(connection, "same")[0])
        self.assertEqual(ENGINE.due_questions(connection), [])
        self.assertEqual(connection.total_changes, before)

    def test_failed_or_empty_analyses_are_attempted_once_not_perpetual_backlog(self):
        def failing(ctx):
            raise ValueError("missing source")

        for name, registry in (
            ("unknown", {}), ("raises", {"probe": failing}),
            ("empty", {"probe": lambda ctx: None}),
        ):
            with self.subTest(name=name):
                connection = ENGINE.connect(self.root / name)
                question = self.question(connection, name)
                first = ENGINE.cycle(
                    connection, registry, self.context(), signature="same",
                )
                self.assertEqual(len(first["investigated"]), 1)
                stored = ENGINE.question_by_id(connection, question["id"])
                self.assertEqual(stored["runs"], 1)
                self.assertIsNotNone(stored["last_run_at"])
                self.assertTrue(ENGINE.cycle(
                    connection, registry, self.context(), signature="same",
                )["skipped"])
                connection.close()

    def test_a_failed_store_does_not_abort_the_remaining_investigations(self):
        connection = self.connection()
        self.question(connection, "first")
        self.question(connection, "second")
        real = ENGINE.store_finding
        failed = [False]

        def flaky(connection_arg, finding):
            if finding.get("subject") == "first" and not failed[0]:
                failed[0] = True
                raise RuntimeError("store failed")
            return real(connection_arg, finding)

        analysis = lambda ctx: {"method": "m", "verdict": ENGINE.VERDICT_MATERIAL}
        with mock.patch.object(ENGINE, "store_finding", side_effect=flaky):
            result = ENGINE.cycle(
                connection, {"probe": analysis}, self.context(),
                signature="same", budget={"max_questions": 2},
            )
        self.assertEqual(len(result["investigated"]), 2)
        self.assertIn("error", result["investigated"][0])
        self.assertIsNotNone(result["investigated"][1].get("id"))

    def test_existing_investigations_run_before_slow_scanners(self):
        connection = self.connection()
        question = self.question(connection, "due", source=ENGINE.SOURCE_PACK, interval=0)
        ENGINE.mark_question(connection, question["id"], ran=True)
        events = []
        clock = [0.0]

        def analysis(ctx):
            events.append("analysis")
            return self.inconclusive(ctx)

        def slow_scan(*args):
            events.append("scan")
            clock[0] += 30
            return []

        with mock.patch.object(ENGINE.time, "monotonic", side_effect=lambda: clock[0]):
            result = ENGINE.cycle(
                connection, {"probe": analysis}, self.context(), scanners=[slow_scan],
            )
        self.assertEqual(events, ["analysis", "scan"])
        self.assertEqual(len(result["investigated"]), 1)

    def test_scan_overrun_leaves_backlog_that_runs_before_the_next_scan(self):
        connection = self.connection()
        clock = [0.0]
        budgets = []

        def slow_scan(connection, context, limits):
            budgets.append(limits["max_seconds"])
            question = self.question(connection, "discovered")
            clock[0] += 30
            return [question]

        later_scanner = mock.Mock()
        with mock.patch.object(ENGINE.time, "monotonic", side_effect=lambda: clock[0]):
            first = ENGINE.cycle(
                connection, {"probe": self.inconclusive}, self.context(),
                signature="same", scanners=[slow_scan, later_scanner],
            )
            second = ENGINE.cycle(
                connection, {"probe": self.inconclusive}, self.context(),
                signature="same", scanners=[slow_scan, later_scanner],
            )
            third = ENGINE.cycle(
                connection, {"probe": self.inconclusive}, self.context(), signature="same",
            )
        self.assertEqual(first["investigated"], [])
        self.assertEqual(budgets, [5.0])
        self.assertEqual(len(second["investigated"]), 1)
        self.assertTrue(second["scan_deferred"])
        self.assertTrue(third["skipped"])
        later_scanner.assert_not_called()

    def test_pack_reconciliation_shares_the_cycle_deadline_and_skips_unchanged_backlog(self):
        connection = self.connection()
        clock = [0.0]

        def declare(context):
            self.assertEqual(context["limits"]["deadline_monotonic"], 20.0)
            clock[0] += 30
            return [{"subject": "pack", "claim": "test", "analysis": "probe"}]

        declaration = mock.Mock(side_effect=declare)
        pack = {"name": "fixture", "questions": declaration}
        scanner = mock.Mock()
        registry = {"probe": self.inconclusive, "coverage_gaps": self.inconclusive}
        with mock.patch.object(RUN, "load_environment", return_value=(
            [pack], registry, self.context(),
        )), mock.patch.object(RUN, "collect_scanners", return_value=[scanner]), \
                mock.patch.object(ENGINE.time, "monotonic", side_effect=lambda: clock[0]):
            first = RUN.mode_cycle(connection, {"evidence_journal": ""})
            second = RUN.mode_cycle(connection, {"evidence_journal": ""})
            third = RUN.mode_cycle(connection, {"evidence_journal": ""})
        self.assertEqual(first["declared_questions"], 2)
        self.assertEqual(first["investigated"], [])
        self.assertEqual(second["declared_questions"], 0)
        self.assertEqual(len(second["investigated"]), 2)
        self.assertEqual(third["status"], "skipped")
        declaration.assert_called_once()
        scanner.assert_not_called()
        self.assertEqual(RUN.budget_from({"max_scan_seconds": "2"})["max_scan_seconds"], 2)

    def test_changed_pack_retires_obsolete_work_before_studying_backlog(self):
        connection = self.connection()
        context = self.context()
        contract = self.root / "pack.py"
        contract.write_text("# initial contract\n", encoding="utf-8")
        specs = [{"subject": "obsolete", "claim": "removed check", "analysis": "probe",
                  "priority": 90}]
        events = []

        def declare(context):
            events.append("reconcile")
            return specs

        declaration = mock.Mock(side_effect=declare)
        pack = {"name": "fixture", "path": str(contract), "questions": declaration}
        obsolete = RUN.pack_questions(connection, [pack], context)[0]
        for index in range(10):
            self.question(connection, f"pending-{index}")
        initial_signature = ENGINE.evidence_signature(
            RUN.evidence_paths([pack], context, ENGINE.DEFAULT_BUDGET),
            extra={"feedback": 0, "packs": ["fixture"]},
        )
        ENGINE.meta_set(connection, "evidence_signature", initial_signature)
        ENGINE.meta_set(connection, "last_cycle_at", ENGINE.iso_now())
        specs.clear()
        contract.write_text("# revised contract removes the obsolete check\n", encoding="utf-8")
        declaration.reset_mock()
        events.clear()

        def analysis(ctx):
            events.append("analysis")
            self.assertNotEqual(ctx["question"]["id"], obsolete["id"])
            return self.inconclusive(ctx)

        scanner = mock.Mock(side_effect=AssertionError("discovery must remain deferred"))
        with mock.patch.object(RUN, "load_environment", return_value=(
            [pack], {"probe": analysis, "coverage_gaps": self.inconclusive}, context,
        )), mock.patch.object(RUN, "collect_scanners", return_value=[scanner]):
            changed = RUN.mode_cycle(connection, {"evidence_journal": ""})
            unchanged = RUN.mode_cycle(connection, {"evidence_journal": ""})
        stored = ENGINE.question_by_id(connection, obsolete["id"])
        self.assertEqual(stored["status"], ENGINE.QUESTION_CLOSED)
        self.assertEqual(stored["runs"], 0)
        self.assertEqual(events[0], "reconcile")
        self.assertEqual(changed["declared_questions"], 1)
        self.assertEqual(unchanged["declared_questions"], 0)
        self.assertEqual(len(changed["investigated"]), 3)
        self.assertEqual(len(unchanged["investigated"]), 3)
        self.assertTrue(changed["scan_deferred"])
        declaration.assert_called_once()
        scanner.assert_not_called()

    def test_analyses_receive_one_deadline_including_reconciliation_time(self):
        connection = self.connection()
        for index in range(2):
            self.question(connection, f"pending-{index}")
        context = self.context(limits={"max_lines": 400, "custom_limit": 7})
        clock = [100.0]
        remaining = []

        def reconcile(connection, context, limits):
            self.assertEqual(limits["deadline_monotonic"], 120.0)
            clock[0] += 3

        def analysis(ctx):
            self.assertEqual(ctx["limits"]["deadline_monotonic"], 120.0)
            self.assertEqual(ctx["limits"]["max_lines"], 17)
            self.assertEqual(ctx["limits"]["custom_limit"], 7)
            remaining.append(ctx["limits"]["deadline_monotonic"] - clock[0])
            clock[0] += 4
            return self.inconclusive(ctx)

        with mock.patch.object(ENGINE.time, "monotonic", side_effect=lambda: clock[0]):
            result = ENGINE.cycle(
                connection, {"probe": analysis}, context, reconcile=reconcile,
                budget={"max_lines": 17, "max_seconds": 20},
            )
        self.assertEqual(len(result["investigated"]), 2)
        self.assertEqual(remaining, [17.0, 13.0])
        self.assertEqual(context["limits"], {"max_lines": 400, "custom_limit": 7})

    def test_code_changes_wake_one_quiet_cycle_without_repeated_writes(self):
        connection = self.connection()
        code_dir = self.root / "code"
        code_dir.mkdir()
        for name in ("engine.py", "analyses.py", "pack.py"):
            (code_dir / name).write_text("# initial version\n", encoding="utf-8")
        declaration = mock.Mock(return_value=[])
        pack = {"name": "fixture", "path": str(code_dir / "pack.py"),
                "questions": declaration}
        params = {"evidence_journal": ""}
        database = self.root / "state" / "research.db"
        with mock.patch.object(RUN, "_SKILL_DIR", str(code_dir)), \
                mock.patch.object(RUN, "load_environment", return_value=(
                    [pack], {"coverage_gaps": self.inconclusive}, self.context(),
                )), mock.patch.object(RUN, "collect_scanners", return_value=[]):
            self.assertEqual(RUN.mode_cycle(connection, params)["status"], "success")
            self.assertEqual(RUN.mode_cycle(connection, params)["status"], "skipped")
            for name in ("engine.py", "analyses.py", "pack.py"):
                with self.subTest(code=name):
                    declaration.reset_mock()
                    (code_dir / name).write_text("# deployed version changes contract\n", encoding="utf-8")
                    changed = RUN.mode_cycle(connection, params)
                    self.assertEqual(changed["status"], "success")
                    self.assertEqual(changed["declared_questions"], 1)
                    declaration.assert_called_once()
                    before = database.stat().st_mtime_ns, connection.total_changes
                    for _ in range(3):
                        quiet = RUN.mode_cycle(connection, params)
                        self.assertEqual(quiet["status"], "skipped")
                        self.assertFalse(quiet["wrote"])
                    self.assertEqual(
                        (database.stat().st_mtime_ns, connection.total_changes), before,
                    )
                    declaration.assert_called_once()

    def test_scanner_deadline_does_not_replace_the_analysis_deadline(self):
        connection = self.connection()
        clock = [100.0]

        def scanner(connection, context, limits):
            self.assertEqual(limits["deadline_monotonic"], 105.0)
            self.assertEqual(context["limits"]["deadline_monotonic"], 105.0)
            clock[0] += 2
            return [self.question(connection, "discovered")]

        def analysis(ctx):
            self.assertEqual(ctx["limits"]["deadline_monotonic"], 120.0)
            return self.inconclusive(ctx)

        with mock.patch.object(ENGINE.time, "monotonic", side_effect=lambda: clock[0]):
            result = ENGINE.cycle(
                connection, {"probe": analysis}, self.context(), scanners=[scanner],
            )
        self.assertEqual(len(result["investigated"]), 1)

    def test_explicit_empty_pack_dirs_runs_without_the_private_vineyard_repo(self):
        self.assertEqual(RUN.pack_directories({"pack_dirs": []}), [])
        payload = {
            "mode": "cycle", "state_dir": str(self.root / "state"),
            "journal_dirs": str(self.journals), "pack_dirs": [],
            "repo_path": str(self.root / "absent-private-repo"),
            "evidence_journal": str(self.root / "experiments.jsonl"),
        }
        first = self.run_skill(payload)
        self.assertEqual(first["status"], "success")
        self.assertEqual(first["packs"], [])
        self.assertEqual(first["declared_questions"], 1)
        self.assertEqual(
            [item["analysis"] for item in first["investigated"]], ["coverage_gaps"],
        )
        self.assertEqual(self.run_skill(payload)["status"], "skipped")

    def test_autonomous_follow_ups_share_the_budget_and_wake_the_next_cycle(self):
        connection = self.connection()
        ENGINE.open_question(
            connection, "probe", "test", "probe",
            {"source": {"kind": "inline", "records": []}},
        )

        def analysis(ctx):
            if ctx["params"].get("depth") == "extended":
                return self.inconclusive(ctx)
            return {
                "method": "fixture analysis", "verdict": ENGINE.VERDICT_MATERIAL,
                "options": [{"id": "deeper_analysis", "cost": "none"}],
            }

        first = ENGINE.cycle(
            connection, {"probe": analysis}, self.context(), signature="same",
            budget={"max_questions": 1},
        )
        second = ENGINE.cycle(
            connection, {"probe": analysis}, self.context(), signature="same",
            budget={"max_questions": 1},
        )
        self.assertEqual(len(first["investigated"]), 1)
        self.assertEqual(len(second["investigated"]), 1)
        self.assertEqual(
            second["investigated"][0]["question_id"],
            first["autonomous_follow_ups"][0]["question_id"],
        )
        self.assertTrue(ENGINE.cycle(
            connection, {"probe": analysis}, self.context(), signature="same",
        )["skipped"])

    def test_disabled_investigation_budget_leaves_backlog_untouched(self):
        connection = self.connection()
        self.question(connection, "pending")
        before = connection.total_changes
        scanner = mock.Mock()
        for budget in ({"max_questions": 0}, {"max_seconds": 0}):
            result = ENGINE.cycle(
                connection, {"probe": self.inconclusive}, self.context(),
                signature="same", budget=budget, scanners=[scanner],
            )
            self.assertTrue(result["skipped"])
            self.assertFalse(result["wrote"])
        self.assertEqual(connection.total_changes, before)
        scanner.assert_not_called()


class DecisionAndWatchTest(ResearchTestCase):
    def open_finding(self, connection):
        random.seed(3)
        self.write_journal("light.jsonl", [
            {
                "timestamp": (self.now - dt.timedelta(minutes=(60 - index) * 10)).isoformat(),
                "lux": min(100.0, round(random.gauss(88, 14), 1)),
            }
            for index in range(60)
        ])
        question = ENGINE.open_question(
            connection, "light", "lux piles up against its maximum", "ceiling_saturation",
            {"source": {"kind": "journal", "path": str(self.journals / "light.jsonl")},
             "key": "lux"},
        )
        return ENGINE.run_question(
            connection, question, ANALYSES.BUILTIN_ANALYSES, self.context(),
        )

    def test_a_refusal_closes_the_question_instead_of_rescheduling_it(self):
        connection = self.connection()
        finding = self.open_finding(connection)
        self.assertEqual(finding["verdict"], ENGINE.VERDICT_MATERIAL)
        ENGINE.record_decision(connection, finding["id"], "rejected", note="not now")
        self.assertEqual(
            ENGINE.list_questions(connection, status=ENGINE.QUESTION_OPEN), [],
        )
        stored = ENGINE.finding_by_id(connection, finding["id"])
        self.assertEqual(stored["status"], "declined")

    def test_an_accepted_watch_fires_once_when_the_pattern_returns(self):
        connection = self.connection()
        finding = self.open_finding(connection)
        ENGINE.record_decision(connection, finding["id"], "accepted", option_id="check_source")
        ENGINE.arm_watch(connection, finding["subject"], finding["analysis"])
        repeat = ENGINE.store_finding(connection, {
            "subject": finding["subject"], "analysis": finding["analysis"],
            "scope": "later", "claim": finding["claim"], "method": finding["method"],
            "verdict": ENGINE.VERDICT_MATERIAL, "headline": {"round": 2},
        })
        triggered = ENGINE.trigger_watches(connection, repeat)
        self.assertEqual(len(triggered), 1)
        self.assertEqual(ENGINE.trigger_watches(connection, repeat), [])

    def test_repeated_refusals_raise_a_question_about_the_threshold(self):
        connection = self.connection()
        finding = self.open_finding(connection)
        for _ in range(2):
            ENGINE.record_external_decision(
                connection, finding["subject"], finding["analysis"], "rejected",
                note="not now", source="adapter",
            )
        alerts = self.write_journal("alerts.jsonl", [
            {"timestamp": (self.now - dt.timedelta(days=day)).isoformat()}
            for day in (30, 25, 20, 15, 10)
        ])
        outcomes = self.write_journal("outcomes.jsonl", [
            {"timestamp": (self.now - dt.timedelta(days=day - 1)).isoformat(),
             "outcome": "clean"}
            for day in (30, 25, 20, 15, 10)
        ])
        context = self.context(calibration_sources={
            finding["subject"]: {
                "alerts": {"kind": "journal", "path": str(alerts)},
                "outcomes": {"kind": "journal", "path": str(outcomes)},
                "positive_labels": ["confirmed"],
                "negative_labels": ["clean"],
            },
        })
        raised = ANALYSES.scan_feedback(connection, context)
        self.assertEqual([item["analysis"] for item in raised], ["outcome_calibration"])
        calibration = ENGINE.run_question(
            connection, raised[0], ANALYSES.BUILTIN_ANALYSES, context,
        )
        self.assertEqual(calibration["verdict"], ENGINE.VERDICT_MATERIAL)
        self.assertEqual(calibration["metrics"]["confirmed"], 0)
        self.assertEqual(calibration["metrics"]["negative"], 5)

    def test_an_option_not_offered_by_the_finding_is_rejected(self):
        connection = self.connection()
        finding = self.open_finding(connection)
        self.assertEqual(
            ENGINE.option_ids(finding),
            {"check_source", ENGINE.DEEPER_ANALYSIS_OPTION},
        )
        for decision in ENGINE.DECISIONS:
            with self.assertRaises(ValueError):
                ENGINE.record_decision(
                    connection, finding["id"], decision,
                    option_id="not_an_offered_option",
                )
        self.assertEqual(
            connection.execute("SELECT COUNT(*) FROM decisions").fetchone()[0], 0,
        )
        self.assertEqual(
            ENGINE.finding_by_id(connection, finding["id"])["status"], "open",
        )
        self.assertEqual(
            len(ENGINE.list_questions(connection, status=ENGINE.QUESTION_OPEN)), 1,
        )

    def test_accepting_a_finding_with_options_requires_an_offered_option(self):
        connection = self.connection()
        finding = self.open_finding(connection)
        for option_id in (None, ""):
            with self.assertRaises(ValueError):
                ENGINE.record_decision(
                    connection, finding["id"], "accepted", option_id=option_id,
                )
        self.assertEqual(
            connection.execute("SELECT COUNT(*) FROM decisions").fetchone()[0], 0,
        )
        stored = ENGINE.record_decision(
            connection, finding["id"], "accepted", option_id="check_source",
        )
        self.assertEqual(stored["status"], "accepted")
        row = connection.execute(
            "SELECT decision, option_id FROM decisions ORDER BY id DESC LIMIT 1"
        ).fetchone()
        self.assertEqual(
            (row["decision"], row["option_id"]), ("accepted", "check_source"),
        )

    def test_accepting_a_finding_without_options_needs_no_option(self):
        connection = self.connection()
        finding = ENGINE.store_finding(connection, {
            "subject": "bench", "analysis": "probe", "scope": "no-options",
            "claim": "c", "method": "m", "verdict": ENGINE.VERDICT_MATERIAL,
            "headline": {"k": 1}, "options": [],
        })
        stored = ENGINE.record_decision(connection, finding["id"], "accepted")
        self.assertEqual(stored["status"], "accepted")
        with self.assertRaises(ValueError):
            ENGINE.record_decision(
                connection, finding["id"], "accepted", option_id="invented",
            )

    def test_an_unknown_decision_is_rejected(self):
        connection = self.connection()
        finding = self.open_finding(connection)
        with self.assertRaises(ValueError):
            ENGINE.record_decision(
                connection, finding["id"], "maybe", option_id="check_source",
            )
        self.assertEqual(
            connection.execute("SELECT COUNT(*) FROM decisions").fetchone()[0], 0,
        )
        self.assertIsNone(ENGINE.record_decision(connection, 999999, "rejected"))

    def test_closed_refuted_and_superseded_findings_are_refused_before_writes(self):
        connection = self.connection()
        finding = self.open_finding(connection)
        for status in ("closed", "refuted", "superseded", "retired", "accepted", "declined"):
            ENGINE.mark_finding(connection, finding["id"], status)
            before = connection.execute("SELECT COUNT(*) FROM decisions").fetchone()[0]
            with self.assertRaises(ValueError):
                ENGINE.record_decision(
                    connection, finding["id"], "rejected", option_id="check_source",
                )
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM decisions").fetchone()[0], before,
            )
            self.assertEqual(ENGINE.finding_by_id(connection, finding["id"])["status"], status)
        # A finding already answered by the API cannot be answered again.
        fresh = ENGINE.store_finding(connection, {
            "subject": "bench", "analysis": "probe", "scope": "deferred-then-accepted",
            "claim": "c", "method": "m", "verdict": ENGINE.VERDICT_MATERIAL,
            "options": [{"id": "check_source"}], "headline": {"fresh": 1},
        })
        ENGINE.record_decision(connection, fresh["id"], "deferred")
        self.assertEqual(ENGINE.finding_by_id(connection, fresh["id"])["status"], "deferred")
        stored = ENGINE.record_decision(
            connection, fresh["id"], "accepted", option_id="check_source",
        )
        self.assertEqual(stored["status"], "accepted")
        with self.assertRaises(ValueError):
            ENGINE.record_decision(connection, fresh["id"], "rejected")


class DecisionModeValidationTest(ResearchTestCase):
    def open_finding(self, connection):
        random.seed(3)
        self.write_journal("light.jsonl", [
            {
                "timestamp": (self.now - dt.timedelta(minutes=(60 - index) * 10)).isoformat(),
                "lux": min(100.0, round(random.gauss(88, 14), 1)),
            }
            for index in range(60)
        ])
        question = ENGINE.open_question(
            connection, "light", "lux piles up against its maximum", "ceiling_saturation",
            {"source": {"kind": "journal", "path": str(self.journals / "light.jsonl")},
             "key": "lux"},
        )
        finding = ENGINE.run_question(
            connection, question, ANALYSES.BUILTIN_ANALYSES, self.context(),
        )
        connection.close()
        return finding

    def test_record_decision_mode_rejects_a_nonexistent_option_with_json_error(self):
        finding = self.open_finding(self.connection())
        payload = {
            "mode": "record_decision",
            "state_dir": str(self.root / "state"),
            "finding_id": finding["id"],
            "decision": "accepted",
            "option_id": "not_an_offered_option",
            "watch": True,
        }
        proc = subprocess.run(
            [str(SKILL / "run.sh")],
            input=json.dumps(payload).encode("utf-8"),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60, check=False,
        )
        self.assertEqual(proc.returncode, 1, proc.stderr.decode("utf-8", "replace"))
        result = json.loads(proc.stdout.decode("utf-8"))
        self.assertEqual(result["status"], "error")
        self.assertIn("not_an_offered_option", result["error"])
        connection = self.connection()
        self.assertEqual(
            connection.execute("SELECT COUNT(*) FROM decisions").fetchone()[0], 0,
        )
        self.assertEqual(
            ENGINE.finding_by_id(connection, finding["id"])["status"], "open",
        )
        self.assertEqual(ENGINE.armed_watches(connection), [])
        connection.close()

    def test_record_decision_mode_reports_a_closed_finding_as_json_error(self):
        finding = self.open_finding(self.connection())
        connection = self.connection()
        ENGINE.mark_finding(connection, finding["id"], "refuted")
        connection.close()
        payload = {
            "mode": "record_decision",
            "state_dir": str(self.root / "state"),
            "finding_id": finding["id"],
            "decision": "accepted",
            "option_id": "check_source",
            "watch": True,
        }
        proc = subprocess.run(
            [str(SKILL / "run.sh")],
            input=json.dumps(payload).encode("utf-8"),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60, check=False,
        )
        self.assertEqual(proc.returncode, 1, proc.stderr.decode("utf-8", "replace"))
        result = json.loads(proc.stdout.decode("utf-8"))
        self.assertEqual(result["status"], "error")
        self.assertIn("refuted", result["error"])
        connection = self.connection()
        self.assertEqual(
            connection.execute("SELECT COUNT(*) FROM decisions").fetchone()[0], 0,
        )
        self.assertEqual(
            ENGINE.finding_by_id(connection, finding["id"])["status"], "refuted",
        )
        self.assertEqual(ENGINE.armed_watches(connection), [])
        connection.close()

    def test_record_decision_mode_rejects_missing_option_when_accepting(self):
        finding = self.open_finding(self.connection())
        payload = {
            "mode": "record_decision",
            "state_dir": str(self.root / "state"),
            "finding_id": finding["id"],
            "decision": "accepted",
        }
        proc = subprocess.run(
            [str(SKILL / "run.sh")],
            input=json.dumps(payload).encode("utf-8"),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60, check=False,
        )
        self.assertEqual(proc.returncode, 1, proc.stderr.decode("utf-8", "replace"))
        result = json.loads(proc.stdout.decode("utf-8"))
        self.assertEqual(result["status"], "error")
        self.assertIn("option_id", result["error"])
        connection = self.connection()
        self.assertEqual(
            connection.execute("SELECT COUNT(*) FROM decisions").fetchone()[0], 0,
        )
        self.assertEqual(
            ENGINE.finding_by_id(connection, finding["id"])["status"], "open",
        )
        connection.close()

    def test_record_decision_mode_keeps_the_worked_example_behavior(self):
        finding = self.open_finding(self.connection())
        result = self.run_skill({
            "mode": "record_decision",
            "state_dir": str(self.root / "state"),
            "finding_id": finding["id"],
            "decision": "accepted",
            "option_id": "check_source",
            "watch": True,
            "note": "probe is capped at 100",
        })
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["option_id"], "check_source")
        self.assertIsNotNone(result["watch"])
        self.assertEqual(result["finding"]["finding_id"], finding["id"])
        self.assertEqual(
            result["finding"]["options"],
            ["check_source", ENGINE.DEEPER_ANALYSIS_OPTION],
        )


class AdapterFeedbackTest(ResearchTestCase):
    """An answer given over Telegram must reach the engine that asked."""

    def test_an_echoed_refusal_counts_as_feedback(self):
        connection = self.connection()
        for _ in range(2):
            ENGINE.record_external_decision(
                connection, "vineyard:field_1", "leaf_wetness_proxy", "rejected",
                note="not now", source="proactive-field-agent",
            )
        alerts = self.write_journal("alerts.jsonl", [
            {"timestamp": (self.now - dt.timedelta(days=day)).isoformat()}
            for day in (20, 15, 10, 5)
        ])
        outcomes = self.write_journal("outcomes.jsonl", [
            {"timestamp": (self.now - dt.timedelta(days=day - 1)).isoformat(),
             "outcome": "clean"}
            for day in (20, 15, 10, 5)
        ])
        context = self.context(calibration_sources={
            "vineyard:field_1": {
                "alerts": {"kind": "journal", "path": str(alerts)},
                "outcomes": {"kind": "journal", "path": str(outcomes)},
                "positive_labels": ["confirmed"], "negative_labels": ["clean"],
            },
        })
        raised = ANALYSES.scan_feedback(connection, context)
        self.assertEqual(
            [(item["subject"], item["analysis"]) for item in raised],
            [("vineyard:field_1", "outcome_calibration")],
        )
        finding = ENGINE.run_question(
            connection, raised[0], ANALYSES.BUILTIN_ANALYSES, context,
        )
        self.assertEqual(finding["verdict"], ENGINE.VERDICT_MATERIAL)
        self.assertEqual(finding["metrics"]["negative"], 4)

    def test_one_refusal_is_not_yet_a_pattern(self):
        connection = self.connection()
        ENGINE.record_external_decision(
            connection, "vineyard:field_1", "leaf_wetness_proxy", "rejected",
        )
        context = self.context(calibration_sources={
            "vineyard:field_1": {"alerts": {"kind": "inline", "records": []},
                                 "outcomes": {"kind": "inline", "records": []}},
        })
        self.assertEqual(ANALYSES.scan_feedback(connection, context), [])


class NeighbourReportsTest(ResearchTestCase):
    """What other reporters see is a prior, never a confirmation."""

    def context_with(self, **extra):
        return self.context(**extra)

    def question(self, connection, local_value, latitude=41.315, longitude=1.705,
                 days_ago=3):
        moment = (self.now - dt.timedelta(days=days_ago)).isoformat()
        return ENGINE.open_question(
            connection, "field_1", "neighbours report something", "neighbour_reports",
            {
                "events": {"kind": "inline", "records": [{
                    "timestamp": moment, "peer_id": "peer_a", "signal_type": "contagion",
                    "metadata": json.dumps({"latitude": latitude, "longitude": longitude,
                                            "board_id": "Peer A"}),
                }]},
                "origin": [41.3, 1.7],
                "time_key": "timestamp",
                "label_key": "signal_type",
                "accepted_labels": ["contagion"],
                "metadata_key": "metadata",
                "local_value": local_value,
                "alert_threshold": 85.0,
                "local_radius_km": 5.0,
            },
        )

    def test_a_near_report_the_local_model_misses_is_material(self):
        connection = self.connection()
        finding = ENGINE.run_question(
            connection, self.question(connection, local_value=4.0),
            ANALYSES.BUILTIN_ANALYSES, self.context(),
        )
        self.assertEqual(finding["verdict"], ENGINE.VERDICT_MATERIAL)
        self.assertLess(finding["metrics"]["nearest_km"], 5.0)
        self.assertFalse(finding["metrics"]["local_in_alert"])
        self.assertIn(
            "targeted_inspection", [item["id"] for item in finding["options"]],
        )
        self.assertTrue(any("neighbour" in item for item in finding["limitations"]))

    def test_a_local_model_that_already_agrees_says_nothing(self):
        connection = self.connection()
        finding = ENGINE.run_question(
            connection, self.question(connection, local_value=120.0),
            ANALYSES.BUILTIN_ANALYSES, self.context(),
        )
        self.assertEqual(finding["verdict"], ENGINE.VERDICT_NOT_MATERIAL)

    def test_a_distant_report_says_nothing(self):
        connection = self.connection()
        finding = ENGINE.run_question(
            connection,
            self.question(connection, local_value=4.0, latitude=41.9, longitude=2.4),
            ANALYSES.BUILTIN_ANALYSES, self.context(),
        )
        self.assertEqual(finding["verdict"], ENGINE.VERDICT_NOT_MATERIAL)

    def test_an_old_report_falls_out_of_the_window(self):
        connection = self.connection()
        finding = ENGINE.run_question(
            connection, self.question(connection, local_value=4.0, days_ago=90),
            ANALYSES.BUILTIN_ANALYSES, self.context(),
        )
        self.assertEqual(finding["verdict"], ENGINE.VERDICT_INSUFFICIENT)
        self.assertTrue(finding.get("skipped") or finding["sample_size"] == 0)


class SkillBackedEvidenceTest(ResearchTestCase):
    """Research should reuse work the board already knows how to do."""

    def write_seasons(self, values, metric="season.rain_total_mm"):
        results = self.root / "results"
        results.mkdir(exist_ok=True)
        for year, value in values.items():
            payload = {
                "field_id": "field_1", "start": f"{year}-04-01", "end": f"{year}-09-30",
                "season": {"rain_total_mm": value, "days": 183},
                "indices": {"gdd_base10": 1500},
            }
            (results / f"season_climate_field_1_{year}.json").write_text(
                json.dumps(payload), encoding="utf-8",
            )
        return str(results / "season_climate_field_1_*.json")

    def ask(self, connection, pattern, **extra):
        question = ENGINE.open_question(
            connection, "vineyard:field_1", "this season is unlike the others",
            "baseline_deviation",
            {
                "source": {"kind": "glob", "pattern": pattern},
                "key": "season.rain_total_mm",
                "period_key": "end", "period_slice": 4,
                **extra,
            },
        )
        return ENGINE.run_question(
            connection, question, ANALYSES.BUILTIN_ANALYSES, self.context(),
        )

    def test_an_ordinary_season_says_nothing(self):
        pattern = self.write_seasons({
            "2021": 372.0, "2022": 344.0, "2023": 401.0, "2024": 358.0, "2025": 370.0,
        })
        finding = self.ask(self.connection(), pattern)
        self.assertEqual(finding["verdict"], ENGINE.VERDICT_NOT_MATERIAL)

    def test_a_season_unlike_its_predecessors_is_material(self):
        pattern = self.write_seasons({
            "2021": 372.0, "2022": 344.0, "2023": 401.0, "2024": 358.0, "2025": 366.0,
            "2026": 118.0,
        })
        finding = self.ask(self.connection(), pattern)
        self.assertEqual(finding["verdict"], ENGINE.VERDICT_MATERIAL)
        self.assertEqual(finding["metrics"]["current_period"], "2026")
        self.assertEqual(finding["metrics"]["direction"], "below")
        self.assertEqual(finding["metrics"]["baseline_periods"], 5)
        self.assertGreater(finding["metrics"]["distance_from_baseline"], 3.0)

    def test_too_few_previous_seasons_is_not_a_conclusion(self):
        pattern = self.write_seasons({"2025": 366.0, "2026": 118.0})
        finding = self.ask(self.connection(), pattern)
        self.assertEqual(finding["verdict"], ENGINE.VERDICT_INSUFFICIENT)

    def fake_skill(self, name="fake_climate", payload=None, exit_code=0):
        root = self.root / "skills" / name
        root.mkdir(parents=True, exist_ok=True)
        body = json.dumps(payload if payload is not None else {"reports": [{"v": 1}]})
        script = root / "run.sh"
        script.write_text(
            "#!/bin/sh\n"
            + (f"cat <<'JSON'\n{body}\nJSON\n" if exit_code == 0 else "echo boom >&2\n")
            + f"exit {exit_code}\n",
            encoding="utf-8",
        )
        script.chmod(0o755)
        return root.parent

    def test_an_installed_skill_can_be_an_evidence_source(self):
        skills_root = self.fake_skill(payload={"reports": [{"v": 1}, {"v": 2}]})
        with mock.patch.object(ANALYSES, "SKILL_ROOTS", (skills_root,)):
            records = ANALYSES.load_records({
                "kind": "skill", "name": "fake_climate", "records_path": "reports",
            })
        self.assertEqual(records, [{"v": 1}, {"v": 2}])

    def test_a_skill_name_may_not_be_a_path(self):
        with self.assertRaises(ValueError):
            ANALYSES.resolve_skill("../../etc/passwd")

    def test_a_failed_refresh_still_leaves_the_baseline_readable(self):
        pattern = self.write_seasons({
            "2021": 372.0, "2022": 344.0, "2023": 401.0, "2024": 358.0, "2025": 366.0,
        })
        skills_root = self.fake_skill(name="broken_skill", exit_code=1)
        with mock.patch.object(ANALYSES, "SKILL_ROOTS", (skills_root,)):
            records = ANALYSES.load_records({
                "kind": "glob", "pattern": pattern,
                "refresh": {"kind": "skill", "name": "broken_skill"},
            })
        self.assertEqual(len(records), 5)

    def test_an_expensive_question_sets_its_own_pace(self):
        connection = self.connection()
        pattern = self.write_seasons({
            "2021": 372.0, "2022": 344.0, "2023": 401.0, "2024": 358.0, "2025": 366.0,
        })
        self.ask(connection, pattern, min_interval_seconds=7 * 24 * 3600)
        # Just answered, and it asked not to be run again this week.
        self.assertEqual(ENGINE.due_questions(connection, limit=3), [])


class LaggedAssociationTest(ResearchTestCase):
    """A hypothesis generator that finds patterns in noise is worse than none."""

    def series(self, values, key, start=dt.date(2026, 4, 1)):
        return [
            {"timestamp": (start + dt.timedelta(days=index)).isoformat(), key: value}
            for index, value in enumerate(values)
        ]

    def ask(self, driver, response, lags=(0, 1, 2, 3, 5, 7), **extra):
        context = self.context()
        context["params"] = {
            "driver": {"source": {"kind": "inline", "records": self.series(driver, "x")},
                       "key": "x", "label": "driver"},
            "response": {"source": {"kind": "inline", "records": self.series(response, "y")},
                         "key": "y", "label": "response"},
            "lags": list(lags),
            **extra,
        }
        context["subject"] = "bench"
        return ANALYSES.lagged_association(context)

    def noise(self, seed, count=140):
        random.seed(seed)
        return [random.gauss(0, 1) for _ in range(count)]

    def test_independent_noise_produces_no_hypothesis(self):
        for seed in range(12):
            finding = self.ask(self.noise(seed), self.noise(seed + 100))
            self.assertEqual(
                finding["verdict"], ENGINE.VERDICT_NOT_MATERIAL,
                f"seed {seed} invented a relationship in noise",
            )

    def test_a_shared_seasonal_trend_is_not_a_relationship(self):
        random.seed(7)
        trend = [index * 0.05 for index in range(140)]
        left = [trend[index] + random.gauss(0, 1) for index in range(140)]
        right = [trend[index] + random.gauss(0, 1) for index in range(140)]
        finding = self.ask(left, right)
        self.assertEqual(finding["verdict"], ENGINE.VERDICT_NOT_MATERIAL)

    def test_a_real_lead_is_found_at_the_right_lag(self):
        random.seed(3)
        driver = [random.gauss(0, 1) for _ in range(140)]
        response = [
            (driver[index - 3] * 1.2 if index >= 3 else 0.0) + random.gauss(0, 0.5)
            for index in range(140)
        ]
        finding = self.ask(driver, response)
        self.assertEqual(finding["verdict"], ENGINE.VERDICT_MATERIAL)
        self.assertEqual(finding["metrics"]["strongest_lag_days"], 3)
        self.assertIn(3, finding["metrics"]["surviving_lags"])

    def test_it_reports_precedence_and_refuses_causation(self):
        random.seed(3)
        driver = [random.gauss(0, 1) for _ in range(140)]
        response = [
            (driver[index - 3] * 1.2 if index >= 3 else 0.0) + random.gauss(0, 0.5)
            for index in range(140)
        ]
        finding = self.ask(driver, response)
        text = " ".join(finding["limitations"]).lower()
        self.assertIn("not causation", text)
        self.assertIn("or both", finding["open_question"])
        self.assertNotIn("causes", finding["open_question"])

    def test_trying_more_lags_does_not_buy_a_result(self):
        finding = self.ask(self.noise(21), self.noise(22), lags=tuple(range(11)))
        self.assertEqual(finding["verdict"], ENGINE.VERDICT_NOT_MATERIAL)
        self.assertLess(finding["metrics"]["corrected_alpha"], 0.01)

    def test_too_little_overlap_is_not_a_conclusion(self):
        finding = self.ask(self.noise(1, count=20), self.noise(2, count=20))
        self.assertEqual(finding["verdict"], ENGINE.VERDICT_INSUFFICIENT)

    def test_a_missing_response_series_names_what_it_would_need(self):
        context = self.context()
        context["params"] = {
            "driver": {"source": {"kind": "inline", "records": self.series(self.noise(4), "x")},
                       "key": "x", "label": "channel A"},
            "response": {"source": {"kind": "inline", "records": []},
                         "key": "count", "label": "unmeasured channel"},
            "missing_question": "whether channel A precedes an unmeasured channel",
            "missing_options": [{"id": "start_measurement", "cost": "low", "params": {}}],
        }
        finding = ANALYSES.lagged_association(context)
        self.assertEqual(finding["verdict"], ENGINE.VERDICT_INSUFFICIENT)
        self.assertEqual(finding["metrics"]["missing_measurement"], ["unmeasured channel"])
        self.assertEqual(
            [option["id"] for option in finding["options"]], ["start_measurement"],
        )

    def test_night_and_day_windows_are_separated(self):
        base = dt.date(2026, 5, 1)
        records = []
        for day in range(3):
            for hour in range(24):
                moment = dt.datetime.combine(
                    base + dt.timedelta(days=day), dt.time(hour), dt.timezone.utc,
                )
                records.append({
                    "timestamp": moment.isoformat(),
                    "rh": 90.0 if (hour >= 22 or hour <= 6) else 40.0,
                })
        night = ANALYSES.daily_window_series(records, "rh", "timestamp", (22, 6), "mean")
        day_time = ANALYSES.daily_window_series(records, "rh", "timestamp", (10, 18), "mean")
        self.assertTrue(all(value == 90.0 for value in night.values()))
        self.assertTrue(all(value == 40.0 for value in day_time.values()))
        # A window that wraps midnight belongs to the morning it ends on.
        self.assertIn((base + dt.timedelta(days=1)).isoformat(), night)


class DiscoveryTest(ResearchTestCase):
    """The board may pair series nobody paired for it, within a budget."""

    def catalogue(self):
        return [
            {"name": "a", "role": "driver", "subject": "weather",
             "source": {"kind": "inline", "records": []}, "key": "x", "label": "driver a"},
            {"name": "b", "role": "driver", "subject": "weather",
             "source": {"kind": "inline", "records": []}, "key": "y", "label": "driver b"},
            {"name": "c", "role": "response", "subject": "field",
             "source": {"kind": "inline", "records": []}, "key": "z", "label": "response c"},
        ]

    def test_pairs_are_proposed_within_a_budget(self):
        connection = self.connection()
        context = self.context(series=self.catalogue(), max_new_pairs=1)
        first = ANALYSES.scan_series_pairs(connection, context)
        self.assertEqual(len(first), 1)
        second = ANALYSES.scan_series_pairs(connection, context)
        self.assertEqual(len(second), 1)
        self.assertNotEqual(first[0]["id"], second[0]["id"])
        self.assertEqual(len(ANALYSES.scan_series_pairs(connection, context)), 0)

    def test_a_refuted_pair_is_not_proposed_again(self):
        connection = self.connection()
        context = self.context(series=self.catalogue(), max_new_pairs=5)
        raised = ANALYSES.scan_series_pairs(connection, context)
        self.assertEqual(len(raised), 2)
        for question in raised:
            ENGINE.mark_question(connection, question["id"], status=ENGINE.QUESTION_ANSWERED)
        self.assertEqual(ANALYSES.scan_series_pairs(connection, context), [])
        self.assertEqual(
            ENGINE.list_questions(connection, status=ENGINE.QUESTION_OPEN), [],
        )

    def test_a_series_is_never_paired_with_itself(self):
        connection = self.connection()
        both = [{
            "name": "solo", "role": "both", "subject": "s",
            "source": {"kind": "inline", "records": []}, "key": "v", "label": "solo",
        }]
        self.assertEqual(
            ANALYSES.scan_series_pairs(connection, self.context(series=both)), [],
        )

    def test_pre_catalogue_generated_pairs_are_closed(self):
        connection = self.connection()
        legacy = ENGINE.open_question(
            connection, "old", "pre-catalogue pair", "lagged_association",
            {"driver": {"key": "x"}, "response": {"key": "y"}},
            source=ENGINE.SOURCE_SIGNAL, origin="pair:old-a->old-b",
        )
        ANALYSES.scan_series_pairs(
            connection, self.context(series=self.catalogue(), max_new_pairs=1),
        )
        row = connection.execute(
            "SELECT status FROM questions WHERE id=?", (legacy["id"],),
        ).fetchone()
        self.assertEqual(row["status"], ENGINE.QUESTION_CLOSED)

    def test_closed_pairs_are_skipped_without_rewriting(self):
        connection = self.connection()
        context = self.context(series=self.catalogue(), max_new_pairs=5)
        raised = ANALYSES.scan_series_pairs(connection, context)
        self.assertEqual(len(raised), 2)
        for question in raised:
            ENGINE.mark_question(connection, question["id"], status=ENGINE.QUESTION_CLOSED)
        before = connection.total_changes
        self.assertEqual(ANALYSES.scan_series_pairs(connection, context), [])
        self.assertEqual(connection.total_changes, before)

    def test_expired_deadline_stops_pair_scanning_without_writes(self):
        connection = self.connection()
        context = self.context(series=self.catalogue(), max_new_pairs=5)
        before = connection.total_changes
        raised = ANALYSES.scan_series_pairs(
            connection, context, {"deadline_monotonic": time.monotonic() - 1},
        )
        self.assertEqual(raised, [])
        self.assertEqual(connection.total_changes, before)

    def test_known_pairs_do_not_starve_new_pairs_beyond_the_check_budget(self):
        connection = self.connection()
        response = {
            "name": "c", "role": "response", "subject": "field",
            "source": {"kind": "inline", "records": []}, "key": "z",
            "label": "response c",
        }
        known_drivers = [
            {"name": f"d{index}", "role": "driver", "subject": "weather",
             "source": {"kind": "inline", "records": []}, "key": f"k{index}",
             "label": f"driver {index}"}
            for index in range(5)
        ]
        first = ANALYSES.scan_series_pairs(
            connection,
            self.context(series=known_drivers + [response], max_new_pairs=10),
        )
        self.assertEqual(len(first), 5)
        new_driver = {
            "name": "d5", "role": "driver", "subject": "weather",
            "source": {"kind": "inline", "records": []}, "key": "k5",
            "label": "driver 5",
        }
        second = ANALYSES.scan_series_pairs(
            connection,
            self.context(
                series=known_drivers + [new_driver, response],
                max_new_pairs=1, max_pair_checks=1,
            ),
        )
        self.assertEqual(len(second), 1)
        self.assertTrue(second[0]["origin"].startswith("pair:d5->"))

    def test_non_finite_pair_scanner_budget_and_deadline_do_not_bypass(self):
        connection = self.connection()
        context = self.context(series=self.catalogue(), max_new_pairs=5)
        before = connection.total_changes
        for deadline in (float("nan"), float("inf")):
            self.assertEqual(
                ANALYSES.scan_series_pairs(
                    connection, context, {"deadline_monotonic": deadline},
                ),
                [],
            )
        malformed = self.context(
            series=self.catalogue(), max_new_pairs=float("nan"),
            max_pair_checks=float("inf"),
        )
        raised = ANALYSES.scan_series_pairs(connection, malformed)
        self.assertEqual(len(raised), 2)
        self.assertEqual(connection.total_changes, before + 2)


class SchemaDiscoveryTest(ResearchTestCase):
    """Unseen board schemas become candidate series without a domain list."""

    def database(self):
        path = self.root / "unseen.db"
        connection = sqlite3.connect(path)
        connection.execute(
            "CREATE TABLE arbitrary_trace("
            "sample_id INTEGER PRIMARY KEY, captured TEXT, cohort TEXT, "
            "channel_alpha REAL, channel_omega REAL, novel_signal REAL)"
        )
        base = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)
        rows = []
        for day in range(45):
            for hour in (0, 6, 12, 18):
                moment = base + dt.timedelta(days=day, hours=hour)
                rows.append((
                    moment.isoformat(), "unit-a" if day % 2 else "unit-b",
                    day + hour / 24.0,
                    ((day * 7) % 19) + hour / 10.0,
                    ((day * 11) % 23) - hour / 20.0,
                ))
        connection.executemany(
            "INSERT INTO arbitrary_trace(captured,cohort,channel_alpha,channel_omega,novel_signal) "
            "VALUES(?,?,?,?,?)", rows,
        )
        connection.commit()
        connection.close()
        return path

    def test_unknown_numeric_columns_and_entities_are_discovered(self):
        items = ANALYSES.discover_sqlite_series({
            "kind": "sqlite_catalog", "path": str(self.database()), "max_series": 64,
        })
        names = [item["name"] for item in items]
        self.assertTrue(any("channel_alpha" in name for name in names))
        self.assertTrue(any("channel_omega" in name for name in names))
        self.assertTrue(any("novel_signal" in name for name in names))
        self.assertFalse(any(":sample_id:" in name for name in names))
        self.assertTrue(any(item.get("discover_time_windows") for item in items))
        self.assertTrue(all(item["role"] == "both" for item in items))

    def test_catalogue_can_exclude_a_table_owned_by_an_eav_adapter(self):
        items = ANALYSES.discover_sqlite_series({
            "kind": "sqlite_catalog", "path": str(self.database()),
            "max_series": 64, "exclude_tables": ["arbitrary_trace"],
            "cache": False,
        })
        self.assertEqual(items, [])

    def test_catalogue_is_consumed_without_declared_series(self):
        connection = self.connection()
        context = self.context(
            series=[],
            catalog_sources=[{
                "kind": "sqlite_catalog", "path": str(self.database()), "max_series": 16,
            }],
            max_new_pairs=2,
        )
        raised = ANALYSES.scan_series_pairs(connection, context)
        self.assertEqual(len(raised), 2)
        self.assertTrue(all(item["analysis"] == "lagged_association" for item in raised))

    def test_unchanged_schema_catalogue_is_reused_from_tmpfs(self):
        path = self.database()
        cache = self.root / "catalog-cache.json"
        source = {
            "kind": "sqlite_catalog", "path": str(path), "max_series": 32,
            "cache_path": str(cache),
        }
        first = ANALYSES.discover_sqlite_series(source)
        self.assertTrue(cache.is_file())
        self.assertEqual(cache.stat().st_mode & 0o777, 0o600)
        with mock.patch.object(
            ANALYSES, "_sqlite_sample", side_effect=AssertionError("cache was not reused"),
        ):
            second = ANALYSES.discover_sqlite_series(source)
        self.assertEqual(second, first)

    def test_catalogue_cache_defaults_to_state_dir_and_refuses_symlinks(self):
        path = self.database()
        state = self.root / "state"
        context = {
            "state_dir": str(state),
            "journal_dirs": [],
            "catalog_sources": [{
                "kind": "sqlite_catalog", "path": str(path), "max_series": 16,
            }],
        }
        first = ANALYSES.catalog_series(context, {})
        self.assertTrue(first)
        cache_dir = state / "catalog-cache"
        cached_files = list(cache_dir.glob("*.json"))
        self.assertEqual(len(cached_files), 1)
        cache = cached_files[0]
        self.assertEqual(cache.stat().st_mode & 0o777, 0o600)
        payload = json.loads(cache.read_text(encoding="utf-8"))
        payload["series"] = [{"name": "poisoned", "role": "both", "subject": "x",
                              "source": {"kind": "inline", "records": []},
                              "key": "x", "label": "poisoned"}]
        victim = self.root / "victim.json"
        victim.write_text(json.dumps(payload), encoding="utf-8")
        cache.unlink()
        cache.symlink_to(victim)
        second = ANALYSES.catalog_series(context, {})
        self.assertTrue(second)
        self.assertNotIn("poisoned", [item["name"] for item in second])
        self.assertEqual(json.loads(victim.read_text(encoding="utf-8")), payload)
        # Without a caller state directory or explicit cache root, no cache
        # file is read or written into shared /tmp.
        with mock.patch.object(ANALYSES, "_read_catalog_cache") as read, \
                mock.patch.object(ANALYSES, "_write_catalog_cache") as write:
            ANALYSES.discover_sqlite_series({
                "kind": "sqlite_catalog", "path": str(path), "max_series": 8,
            })
        read.assert_not_called()
        write.assert_not_called()

    def test_clock_window_is_selected_from_data_not_named_in_advance(self):
        random.seed(19)
        base = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)
        signal = [random.gauss(0, 1) for _ in range(150)]
        driver_records = []
        response_records = []
        for day, value in enumerate(signal):
            for hour in range(24):
                observed = value if hour < 6 else random.gauss(0, 2.5)
                driver_records.append({
                    "captured": (base + dt.timedelta(days=day, hours=hour)).isoformat(),
                    "channel": observed,
                })
            response_records.append({
                "captured": (base + dt.timedelta(days=day)).isoformat(),
                "outcome": (signal[day - 2] if day >= 2 else 0.0) + random.gauss(0, 0.2),
            })
        context = self.context()
        context.update({
            "subject": "unseen-apparatus",
            "params": {
                "driver": {
                    "source": {"kind": "inline", "records": driver_records},
                    "key": "channel", "time_key": "captured",
                    "label": "arbitrary_trace.channel", "discover_time_windows": True,
                },
                "response": {
                    "source": {"kind": "inline", "records": response_records},
                    "key": "outcome", "time_key": "captured",
                    "label": "arbitrary_trace.outcome",
                },
            },
        })
        finding = ANALYSES.lagged_association(context)
        self.assertEqual(finding["verdict"], ENGINE.VERDICT_MATERIAL)
        self.assertEqual(finding["metrics"]["strongest_lag_days"], 2)
        self.assertIsNotNone(finding["metrics"]["driver_hours"])
        self.assertGreater(finding["metrics"]["comparisons_tested"], len(ANALYSES.DEFAULT_LAGS))


class MeasurementDraftTest(ResearchTestCase):
    """Confirming a hypothesis drafts a study. It never starts one."""

    def hypothesis(self, connection):
        random.seed(3)
        driver = [random.gauss(0, 1) for _ in range(140)]
        response = [
            (driver[index - 3] * 1.2 if index >= 3 else 0.0) + random.gauss(0, 0.5)
            for index in range(140)
        ]
        base = dt.date(2026, 4, 1)
        records = lambda values, key: [
            {"timestamp": (base + dt.timedelta(days=index)).isoformat(), key: value}
            for index, value in enumerate(values)
        ]
        question = ENGINE.open_question(
            connection, "vineyard:field_1",
            "channel A precedes channel B", "lagged_association",
            {
                "driver": {"source": {"kind": "inline", "records": records(driver, "x")},
                           "key": "x", "label": "channel A"},
                "response": {"source": {"kind": "inline", "records": records(response, "y")},
                             "key": "y", "label": "channel B"},
            },
        )
        return ENGINE.run_question(
            connection, question, ANALYSES.BUILTIN_ANALYSES, self.context(),
        )

    def test_a_hypothesis_offers_to_be_measured(self):
        finding = self.hypothesis(self.connection())
        self.assertEqual(finding["verdict"], ENGINE.VERDICT_MATERIAL)
        self.assertEqual(
            [option["id"] for option in finding["options"]][0],
            ENGINE.MEASUREMENT_TASK_OPTION,
        )

    def test_confirming_drafts_a_task_that_cannot_run(self):
        connection = self.connection()
        finding = self.hypothesis(connection)
        drafts = self.root / "drafts"
        stored = ENGINE.record_decision(
            connection, finding["id"], "accepted",
            option_id=ENGINE.MEASUREMENT_TASK_OPTION, drafts_dir=str(drafts),
        )
        drafted = stored["drafted_task"]
        self.assertTrue(drafted["drafted"])
        path = Path(drafted["path"])
        self.assertEqual(path.parent, drafts)
        content = path.read_text(encoding="utf-8")
        self.assertIn("status: template", content)
        self.assertNotIn("status: pending", content)
        self.assertIn("skill_name: research_agent", content)
        self.assertIn(f"from finding {finding['id']}", content)

    def test_the_draft_is_a_prospective_test_of_the_same_question(self):
        connection = self.connection()
        finding = self.hypothesis(connection)
        stored = ENGINE.record_decision(
            connection, finding["id"], "accepted",
            option_id=ENGINE.MEASUREMENT_TASK_OPTION,
            drafts_dir=str(self.root / "drafts"),
        )
        content = Path(stored["drafted_task"]["path"]).read_text(encoding="utf-8")
        # The draft runs the frozen test on later observations. Running the
        # original question again would test it on the data that suggested it.
        confirmation = connection.execute(
            "SELECT id FROM questions WHERE origin=?", (f"confirm:{finding['question_id']}",)
        ).fetchone()
        self.assertIn(f"question_id: {confirmation['id']}", content)
        self.assertIn("interval_sec: 604800", content)
        self.assertIn("max_iterations: 8", content)

    def test_declining_drafts_nothing(self):
        connection = self.connection()
        finding = self.hypothesis(connection)
        drafts = self.root / "drafts"
        stored = ENGINE.record_decision(
            connection, finding["id"], "rejected",
            option_id=ENGINE.MEASUREMENT_TASK_OPTION, drafts_dir=str(drafts),
        )
        self.assertIsNone(stored.get("drafted_task"))
        self.assertFalse(drafts.exists())

    def test_a_draft_may_not_name_an_arbitrary_command(self):
        with self.assertRaises(ValueError):
            ENGINE.measurement_task_yaml(
                {"id": 1, "analysis": "x", "claim": "c"},
                {"skill": "rm -rf /; echo"},
            )

    def test_claim_and_journal_path_newlines_cannot_inject_yaml_lines(self):
        content = ENGINE.measurement_task_yaml(
            {"id": 3, "analysis": "x",
             "claim": "safe claim\n  malformed: injected"},
            {"skill": "research_agent",
             "journal_path": "/tmp/study.jsonl\n  run_now: true"},
        )
        lines = [line.strip() for line in content.splitlines()]
        self.assertFalse(any(line.startswith("malformed:") for line in lines))
        self.assertFalse(any(line.startswith("run_now:") for line in lines))
        self.assertIn("  # Question: safe claim malformed: injected", content)
        self.assertIn('journal_path: "/tmp/study.jsonl   run_now: true"', content)

    def test_repeat_bounds_are_clamped(self):
        content = ENGINE.measurement_task_yaml(
            {"id": 2, "analysis": "x", "claim": "c"},
            {"skill": "research_agent", "interval_sec": 1, "max_iterations": 100000},
        )
        self.assertIn(f"interval_sec: {ENGINE.MIN_TASK_INTERVAL_SECONDS}", content)
        self.assertIn(f"max_iterations: {ENGINE.MAX_TASK_ITERATIONS}", content)


class CoverageRegisterTest(ResearchTestCase):
    """The board attends to the shape of what it cannot measure."""

    def blocked(self, connection, measurement, claim, scope):
        return ENGINE.store_finding(connection, {
            "subject": "vineyard:field_1", "analysis": "lagged_association",
            "scope": scope, "claim": claim, "method": "m",
            "verdict": ENGINE.VERDICT_INSUFFICIENT,
            "metrics": {"missing_measurement": [measurement]},
            "headline": {"missing": [measurement]},
        })

    def test_builtin_question_recurs_after_a_quiet_week(self):
        connection = self.connection()
        question = RUN.builtin_questions(connection, self.context())[0]
        self.assertTrue(question["params"].get("recurring"))
        first = ENGINE.run_question(
            connection, question, ANALYSES.BUILTIN_ANALYSES, self.context(),
        )
        self.assertEqual(first["verdict"], ENGINE.VERDICT_NOT_MATERIAL)
        self.assertEqual(
            ENGINE.question_by_id(connection, question["id"])["status"],
            ENGINE.QUESTION_OPEN,
        )
        self.blocked(connection, "channel gamma", "channel alpha precedes gamma", "a")
        redeclared = RUN.builtin_questions(connection, self.context())[0]
        self.assertEqual(redeclared["id"], question["id"])
        second = ENGINE.run_question(
            connection, redeclared, ANALYSES.BUILTIN_ANALYSES, self.context(),
        )
        self.assertEqual(second["verdict"], ENGINE.VERDICT_MATERIAL)
        self.assertEqual(second["metrics"]["best_single_addition"], "channel gamma")

    def ask(self, connection):
        question = ENGINE.open_question(
            connection, "board", "questions I cannot measure", "coverage_gaps", {},
        )
        return ENGINE.run_question(
            connection, question, ANALYSES.BUILTIN_ANALYSES, self.context(),
        )

    def test_a_board_with_no_gaps_says_nothing(self):
        self.assertEqual(self.ask(self.connection())["verdict"], ENGINE.VERDICT_NOT_MATERIAL)

    def test_gaps_are_ranked_by_how_many_questions_they_unlock(self):
        connection = self.connection()
        self.blocked(connection, "channel gamma", "channel alpha precedes gamma", "a")
        self.blocked(connection, "channel gamma", "channel beta precedes gamma", "b")
        self.blocked(connection, "channel delta", "channel alpha precedes delta", "c")
        finding = self.ask(connection)
        self.assertEqual(finding["verdict"], ENGINE.VERDICT_MATERIAL)
        self.assertEqual(finding["metrics"]["best_single_addition"], "channel gamma")
        self.assertEqual(finding["metrics"]["questions_unlocked_by_it"], 2)
        self.assertEqual(len(finding["metrics"]["missing_measurements"]), 2)

    def test_it_reports_once_rather_than_per_blocked_question(self):
        connection = self.connection()
        for index in range(5):
            self.blocked(connection, "channel gamma", f"claim {index}", f"s{index}")
        finding = self.ask(connection)
        self.assertEqual(len(finding["metrics"]["missing_measurements"]), 1)
        self.assertEqual(finding["metrics"]["missing_measurements"][0]["questions_unlocked"], 5)

    def test_a_gap_describes_the_instruments_not_the_field(self):
        connection = self.connection()
        self.blocked(connection, "channel gamma", "channel alpha precedes gamma", "a")
        finding = self.ask(connection)
        text = " ".join(finding["limitations"]).lower()
        self.assertIn("not of the field", text)
        self.assertIn("does not make the answer positive", text)


class SkillCandidateTest(ResearchTestCase):
    """A published model may be written down. It is never installed."""

    def finding(self, connection, spec=None):
        return ENGINE.store_finding(connection, {
            "subject": "vineyard:field_1", "analysis": "research_review",
            "scope": "candidate", "claim": "a published model for a new disease",
            "method": "m", "verdict": ENGINE.VERDICT_MATERIAL,
            "headline": {"candidate": True},
            "options": [{"id": ENGINE.SKILL_CANDIDATE_OPTION, "cost": "none"}],
            "metrics": {"skill_candidate": spec} if spec else {},
        })

    def spec(self, **extra):
        return {
            "name": "grape_anthracnose_risk",
            "title": "Grapevine anthracnose risk",
            "sources": [
                {"title": "Elsinoe ampelina infection model", "url": "https://example.org/a"},
            ],
            **extra,
        }

    def test_a_model_with_sources_is_drafted_unvalidated(self):
        connection = self.connection()
        finding = self.finding(connection, self.spec())
        stored = ENGINE.record_decision(
            connection, finding["id"], "accepted",
            option_id=ENGINE.SKILL_CANDIDATE_OPTION, drafts_dir=str(self.root / "drafts"),
        )
        drafted = stored["drafted_task"]
        self.assertTrue(drafted["drafted"])
        content = Path(drafted["path"]).read_text(encoding="utf-8")
        self.assertIn("status: draft", content)
        self.assertIn("requires_validation: true", content)
        self.assertIn("requires_human_promotion: true", content)
        self.assertIn("https://example.org/a", content)
        self.assertIn("not validated, not installed", content)
        # It must not land anywhere the runtime would discover it as a skill.
        self.assertIn("skill_candidates", drafted["path"])

    def test_a_model_without_a_published_source_is_refused(self):
        connection = self.connection()
        finding = self.finding(connection, self.spec(sources=[]))
        stored = ENGINE.record_decision(
            connection, finding["id"], "accepted",
            option_id=ENGINE.SKILL_CANDIDATE_OPTION, drafts_dir=str(self.root / "drafts"),
        )
        self.assertFalse(stored["drafted_task"]["drafted"])
        self.assertIn("literature", stored["drafted_task"]["reason"])

    def test_the_draft_states_what_it_may_not_be_used_for(self):
        connection = self.connection()
        finding = self.finding(connection, self.spec())
        stored = ENGINE.record_decision(
            connection, finding["id"], "accepted",
            option_id=ENGINE.SKILL_CANDIDATE_OPTION, drafts_dir=str(self.root / "drafts"),
        )
        content = Path(stored["drafted_task"]["path"]).read_text(encoding="utf-8")
        self.assertIn("must not be used for advice until it is", content)
        self.assertIn("product selection stays on the two-step confirmation route", content)
        self.assertIn("validate-skill", content)

    def test_an_unsafe_skill_name_is_refused(self):
        with self.assertRaises(ValueError):
            ENGINE.skill_candidate_manifest(
                {"id": 1, "analysis": "a", "claim": "c", "verdict": "v"},
                {"name": "../../etc/passwd"},
                [{"title": "t", "url": "https://example.org"}],
            )

    def test_declining_writes_nothing(self):
        connection = self.connection()
        finding = self.finding(connection, self.spec())
        drafts = self.root / "drafts"
        stored = ENGINE.record_decision(
            connection, finding["id"], "rejected",
            option_id=ENGINE.SKILL_CANDIDATE_OPTION, drafts_dir=str(drafts),
        )
        self.assertIsNone(stored.get("drafted_task"))
        self.assertFalse(drafts.exists())


class ForwardWarningTest(ResearchTestCase):
    """A confirmed relationship becomes a warning that carries its own reason."""

    def relationship(self, connection, high_recently=True):
        random.seed(5)
        today = dt.date.today()
        count = 150
        driver = [random.gauss(70, 6) for _ in range(count)]
        if high_recently:
            driver[-2] = 130.0
        else:
            # Deterministically ordinary in the days a warning would look at.
            for index in range(1, 5):
                driver[-index] = 60.0
        response = [
            (driver[index - 3] - 70) * 2.0 + random.gauss(0, 4) + 30 if index >= 3 else 30.0
            for index in range(count)
        ]
        series = lambda values, key: [
            {"timestamp": (today - dt.timedelta(days=count - 1 - index)).isoformat(), key: value}
            for index, value in enumerate(values)
        ]
        question = ENGINE.open_question(
            connection, "vineyard:field_1",
            "channel A precedes channel B", "lagged_association",
            {
                "driver": {"source": {"kind": "inline", "records": series(driver, "x")},
                           "key": "x", "label": "channel A"},
                "response": {"source": {"kind": "inline", "records": series(response, "y")},
                             "key": "y", "label": "channel B"},
            },
        )
        return ENGINE.run_question(
            connection, question, ANALYSES.BUILTIN_ANALYSES, self.context(),
        )

    def forecast_question(self, connection):
        return [
            item for item in ENGINE.list_questions(connection, status=ENGINE.QUESTION_OPEN)
            if item["analysis"] == "relationship_forecast"
        ]

    def test_a_confirmed_relationship_may_be_pointed_forwards(self):
        connection = self.connection()
        finding = self.relationship(connection)
        self.assertIn(
            ENGINE.FORECAST_OPTION, [option["id"] for option in finding["options"]],
        )
        stored = ENGINE.record_decision(
            connection, finding["id"], "accepted", option_id=ENGINE.FORECAST_OPTION,
        )
        self.assertEqual(stored["follow_up_question"]["analysis"], "relationship_forecast")
        self.assertEqual(len(self.forecast_question(connection)), 1)

    def test_the_warning_states_the_day_and_the_reason(self):
        connection = self.connection()
        finding = self.relationship(connection)
        ENGINE.record_decision(
            connection, finding["id"], "accepted", option_id=ENGINE.FORECAST_OPTION,
        )
        forecast = ENGINE.run_question(
            connection, self.forecast_question(connection)[0],
            ANALYSES.BUILTIN_ANALYSES, self.context(),
        )
        self.assertEqual(forecast["verdict"], ENGINE.VERDICT_MATERIAL)
        metrics = forecast["metrics"]
        self.assertEqual(metrics["lag_days"], 3)
        self.assertIsNotNone(metrics["predicted_day"])
        self.assertGreater(metrics["driver_value"], metrics["high_threshold"])
        # The reason travels with the warning.
        self.assertIsNotNone(metrics["relationship_rho"])
        self.assertEqual(metrics["confirmed_by_finding"], finding["id"])

    def test_a_quiet_driver_produces_no_warning(self):
        connection = self.connection()
        finding = self.relationship(connection, high_recently=False)
        ENGINE.record_decision(
            connection, finding["id"], "accepted", option_id=ENGINE.FORECAST_OPTION,
        )
        forecast = ENGINE.run_question(
            connection, self.forecast_question(connection)[0],
            ANALYSES.BUILTIN_ANALYSES, self.context(),
        )
        self.assertEqual(forecast["verdict"], ENGINE.VERDICT_NOT_MATERIAL)

    def test_the_same_crossing_is_not_warned_about_twice(self):
        connection = self.connection()
        finding = self.relationship(connection)
        ENGINE.record_decision(
            connection, finding["id"], "accepted", option_id=ENGINE.FORECAST_OPTION,
        )
        question = self.forecast_question(connection)[0]
        first = ENGINE.run_question(
            connection, question, ANALYSES.BUILTIN_ANALYSES, self.context(),
        )
        again = ENGINE.run_question(
            connection, question, ANALYSES.BUILTIN_ANALYSES, self.context(),
        )
        self.assertEqual(first["id"], again["id"])
        self.assertFalse(again["changed"])

    def test_a_weak_relationship_stays_an_association(self):
        """Understanding is a legitimate place to stop."""
        connection = self.connection()
        question = ENGINE.open_question(
            connection, "vineyard:field_1", "weak lead", "relationship_forecast",
            {
                "driver": {"source": {"kind": "inline", "records": [
                    {"timestamp": (dt.date.today() - dt.timedelta(days=index)).isoformat(),
                     "x": 90.0 if index == 1 else 50.0}
                    for index in range(60)
                ]}, "key": "x", "label": "channel A"},
                "lag_days": 3,
                "relationship": {"response": "channel B", "rho": 0.2, "samples": 140},
            },
        )
        finding = ENGINE.run_question(
            connection, question, ANALYSES.BUILTIN_ANALYSES, self.context(),
        )
        self.assertEqual(finding["verdict"], ENGINE.VERDICT_NOT_MATERIAL)
        self.assertIn("not strong enough", finding["metrics"]["reason"])

    def test_a_relationship_seen_on_too_few_days_does_not_forecast(self):
        connection = self.connection()
        question = ENGINE.open_question(
            connection, "vineyard:field_1", "thin lead", "relationship_forecast",
            {
                "driver": {"source": {"kind": "inline", "records": [
                    {"timestamp": (dt.date.today() - dt.timedelta(days=index)).isoformat(),
                     "x": 90.0 if index == 1 else 50.0}
                    for index in range(60)
                ]}, "key": "x", "label": "channel A"},
                "lag_days": 3,
                "relationship": {"response": "channel B", "rho": 0.9, "samples": 20},
            },
        )
        finding = ENGINE.run_question(
            connection, question, ANALYSES.BUILTIN_ANALYSES, self.context(),
        )
        self.assertEqual(finding["verdict"], ENGINE.VERDICT_NOT_MATERIAL)

    def test_a_forecast_never_claims_to_have_measured_the_thing(self):
        connection = self.connection()
        finding = self.relationship(connection)
        ENGINE.record_decision(
            connection, finding["id"], "accepted", option_id=ENGINE.FORECAST_OPTION,
        )
        forecast = ENGINE.run_question(
            connection, self.forecast_question(connection)[0],
            ANALYSES.BUILTIN_ANALYSES, self.context(),
        )
        text = " ".join(forecast["limitations"]).lower()
        self.assertIn("not a measurement", text)
        self.assertIn("not causation", text)
        self.assertIn("only a look at the field", forecast["open_question"])

    def test_forecast_carries_the_discovered_clock_window(self):
        connection = self.connection()
        today = dt.date(2026, 6, 1)
        driver_values = [10.0] * 10 + [100.0] * 139 + [150.0]
        outside_values = [300.0] * 10 + [10.0] * 140
        records = []
        start = today - dt.timedelta(days=len(driver_values))
        for day in range(len(driver_values)):
            for hour in range(24):
                moment = dt.datetime.combine(
                    start + dt.timedelta(days=day), dt.time(hour), dt.timezone.utc,
                )
                if hour in (22, 23):
                    value = driver_values[min(day + 1, len(driver_values) - 1)]
                elif hour in (0, 1, 2):
                    value = driver_values[day]
                else:
                    value = outside_values[day]
                records.append({"timestamp": moment.isoformat(), "x": value})
        question = ENGINE.open_question(
            connection, "vineyard:field_1", "channel A precedes channel B",
            "lagged_association",
            {
                "driver": {
                    "source": {"kind": "inline", "records": records},
                    "key": "x", "time_key": "timestamp", "label": "channel A",
                },
                "response": {"source": {"kind": "inline", "records": records},
                             "key": "x", "time_key": "timestamp", "label": "channel B"},
            },
        )
        stored = ENGINE.store_finding(connection, {
            "question_id": question["id"], "subject": "vineyard:field_1",
            "analysis": "lagged_association", "claim": "channel A precedes channel B",
            "method": "m", "sample_size": 140, "verdict": ENGINE.VERDICT_MATERIAL,
            "metrics": {
                "strongest_lag_days": 3, "strongest_rho": 0.8,
                "driver_hours": [22, 2], "response_hours": None,
                "driver": "channel A", "response": "channel B",
            },
            "headline": {"lag": 3},
        })
        forecast_question = ENGINE.forecast_from_relationship(
            connection, stored, ENGINE.question_by_id(connection, question["id"]),
        )
        self.assertEqual(forecast_question["params"]["driver"]["hours"], [22, 2])
        context = {"now": dt.datetime(2026, 6, 1, 12, tzinfo=dt.timezone.utc),
                   "limits": {"max_lines": 5000}}
        with_window = ANALYSES.BUILTIN_ANALYSES["relationship_forecast"](
            dict(context, params=forecast_question["params"]),
        )
        self.assertEqual(with_window["verdict"], ENGINE.VERDICT_MATERIAL)
        self.assertEqual(with_window["metrics"]["high_threshold"], 100.0)
        without_params = json.loads(json.dumps(forecast_question["params"]))
        without_params["driver"].pop("hours", None)
        without_window = ANALYSES.BUILTIN_ANALYSES["relationship_forecast"](
            dict(context, params=without_params),
        )
        self.assertEqual(without_window["verdict"], ENGINE.VERDICT_NOT_MATERIAL)

    def test_same_predicted_day_is_not_rejournalled_next_day(self):
        connection = self.connection()
        today = self.now.date()
        rng = random.Random(5)
        driver = [rng.gauss(70, 6) for _ in range(150)]
        driver[-2] = 130.0
        records = [
            {
                "timestamp": (today - dt.timedelta(days=149 - index)).isoformat(),
                "x": driver[index],
            }
            for index in range(150)
        ]
        question = ENGINE.open_question(
            connection, "vineyard:field_1", "channel A precedes channel B",
            "relationship_forecast",
            {
                "driver": {"source": {"kind": "inline", "records": records},
                           "key": "x", "time_key": "timestamp", "label": "channel A"},
                "lag_days": 3,
                "relationship": {"response": "channel B", "rho": 0.9, "samples": 140,
                                 "finding_id": 1},
            },
        )
        first_now = dt.datetime.combine(today, dt.time(12), dt.timezone.utc)
        second_now = first_now + dt.timedelta(days=1)
        first = ENGINE.run_question(
            connection, question, ANALYSES.BUILTIN_ANALYSES,
            self.context(now=first_now),
        )
        self.assertEqual(first["verdict"], ENGINE.VERDICT_MATERIAL)
        predicted = first["metrics"]["predicted_day"]
        second = ENGINE.run_question(
            connection, question, ANALYSES.BUILTIN_ANALYSES,
            self.context(now=second_now),
        )
        self.assertEqual(second["id"], first["id"])
        self.assertFalse(second["changed"])
        self.assertEqual(second["metrics"]["predicted_day"], predicted)
        journal = self.root / "forecast.jsonl"
        self.assertTrue(ENGINE.journal_finding(str(journal), first))
        self.assertFalse(ENGINE.journal_finding(str(journal), second))
        lines = journal.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 1)
        self.assertIn(predicted, json.loads(lines[0])["id"])


class PolicyTest(ResearchTestCase):
    """The board reallocates its own idle time toward what has paid off here."""

    def store(self, connection, analysis, verdict, count, declined=0):
        for index in range(count):
            record = ENGINE.store_finding(connection, {
                "subject": "bench", "analysis": analysis, "scope": f"{analysis}-{index}",
                "claim": "c", "method": "m", "verdict": verdict,
                "headline": {"n": index},
            })
            if index < declined:
                ENGINE.record_decision(connection, record["id"], "rejected")

    def test_an_analysis_that_never_finds_anything_is_demoted(self):
        connection = self.connection()
        self.store(connection, "data_gap", ENGINE.VERDICT_NOT_MATERIAL, 8)
        policy = ENGINE.refresh_policy(connection)
        self.assertEqual(policy["data_gap"]["delta"], ENGINE.POLICY_MAX_PENALTY)
        question = ENGINE.open_question(
            connection, "bench", "did it stop", "data_gap", {"k": 1}, priority=50,
        )
        self.assertEqual(question["priority"], 50 + ENGINE.POLICY_MAX_PENALTY)

    def test_a_productive_analysis_gains_a_little(self):
        connection = self.connection()
        self.store(connection, "level_shift", ENGINE.VERDICT_MATERIAL, 8)
        policy = ENGINE.refresh_policy(connection)
        self.assertEqual(policy["level_shift"]["delta"], ENGINE.POLICY_MAX_BONUS)

    def test_findings_the_human_keeps_declining_are_demoted_too(self):
        connection = self.connection()
        self.store(connection, "ceiling_saturation", ENGINE.VERDICT_MATERIAL, 8, declined=8)
        policy = ENGINE.refresh_policy(connection)
        self.assertLess(policy["ceiling_saturation"]["delta"], 0)

    def test_a_demoted_analysis_is_never_silenced(self):
        connection = self.connection()
        self.store(connection, "data_gap", ENGINE.VERDICT_NOT_MATERIAL, 20)
        ENGINE.refresh_policy(connection)
        question = ENGINE.open_question(
            connection, "bench", "did it stop", "data_gap", {"k": 2}, priority=10,
        )
        # Still runnable: an analysis that stops running can never redeem itself.
        self.assertGreaterEqual(question["priority"], 1)
        self.assertEqual(question["status"], ENGINE.QUESTION_OPEN)

    def test_too_little_history_changes_nothing(self):
        connection = self.connection()
        self.store(connection, "level_shift", ENGINE.VERDICT_NOT_MATERIAL, 3)
        self.assertEqual(ENGINE.refresh_policy(connection), {})

    def test_repeated_decisions_on_one_finding_do_not_multiply_attempts(self):
        connection = self.connection()
        finding = ENGINE.store_finding(connection, {
            "subject": "bench", "analysis": "level_shift", "scope": "one",
            "claim": "c", "method": "m", "verdict": ENGINE.VERDICT_MATERIAL,
            "headline": {"n": 1},
        })
        ENGINE.record_decision(connection, finding["id"], "accepted")
        # Legacy/adapter rows may still carry a duplicate decision for the
        # same finding; policy counts distinct findings, never joined rows.
        now = ENGINE.iso_now()
        for index in range(5):
            connection.execute(
                "INSERT INTO decisions(finding_id, subject, analysis, decision,"
                " option_id, note, source, created_at) VALUES(?,?,?,?,?,?,?,?)",
                (finding["id"], "bench", "level_shift", "rejected", None,
                 f"legacy-{index}", "legacy", now),
            )
        connection.commit()
        self.assertEqual(ENGINE.refresh_policy(connection), {})

    def test_refuted_and_retired_material_findings_do_not_earn_credit(self):
        connection = self.connection()
        kept = 0
        for index in range(8):
            record = ENGINE.store_finding(connection, {
                "subject": "bench", "analysis": "level_shift", "scope": f"terminal-{index}",
                "claim": "c", "method": "m", "verdict": ENGINE.VERDICT_MATERIAL,
                "headline": {"n": index},
            })
            if index < 6:
                ENGINE.mark_finding(
                    connection, record["id"], "refuted" if index < 3 else "retired",
                )
            else:
                kept += 1
        policy = ENGINE.refresh_policy(connection)
        self.assertEqual(policy["level_shift"]["findings"], 8)
        self.assertEqual(policy["level_shift"]["material"], kept)
        self.assertLess(policy["level_shift"]["delta"], ENGINE.POLICY_MAX_BONUS)

    def test_partial_declines_reduce_the_policy_instead_of_being_ignored(self):
        connection = self.connection()
        for index in range(8):
            record = ENGINE.store_finding(connection, {
                "subject": "bench", "analysis": "ceiling_saturation",
                "scope": f"partial-{index}", "claim": "c", "method": "m",
                "verdict": ENGINE.VERDICT_MATERIAL, "headline": {"n": index},
            })
            if index < 6:
                ENGINE.record_decision(connection, record["id"], "rejected")
        policy = ENGINE.refresh_policy(connection)
        self.assertEqual(policy["ceiling_saturation"]["declined"], 6)
        self.assertLess(policy["ceiling_saturation"]["delta"], 0)

    def test_external_adapter_declines_are_included_in_policy(self):
        connection = self.connection()
        for index in range(8):
            ENGINE.store_finding(connection, {
                "subject": "bench", "analysis": "data_gap", "scope": f"external-{index}",
                "claim": "c", "method": "m", "verdict": ENGINE.VERDICT_MATERIAL,
                "headline": {"n": index},
            })
        for _ in range(6):
            ENGINE.record_external_decision(
                connection, "bench", "data_gap", "rejected", source="adapter",
            )
        policy = ENGINE.refresh_policy(connection)
        self.assertEqual(policy["data_gap"]["external_declined"], 6)
        self.assertEqual(policy["data_gap"]["declined"], 6)
        self.assertLess(policy["data_gap"]["delta"], 0)

    def test_declines_on_non_material_findings_do_not_demote_material_work(self):
        connection = self.connection()
        for index in range(5):
            finding = ENGINE.store_finding(connection, {
                "subject": "bench", "analysis": "level_shift", "scope": f"m{index}",
                "claim": "c", "method": "m", "verdict": ENGINE.VERDICT_MATERIAL,
                "headline": {"n": index},
            })
            ENGINE.record_decision(connection, finding["id"], "accepted")
        non_material = ENGINE.store_finding(connection, {
            "subject": "bench", "analysis": "level_shift", "scope": "non",
            "claim": "c", "method": "m", "verdict": ENGINE.VERDICT_NOT_MATERIAL,
            "headline": {"non": 1},
        })
        ENGINE.record_decision(connection, non_material["id"], "rejected")
        now = ENGINE.iso_now()
        for index in range(4):
            connection.execute(
                "INSERT INTO decisions(finding_id, subject, analysis, decision,"
                " option_id, note, source, created_at) VALUES(?,?,?,?,?,?,?,?)",
                (non_material["id"], "bench", "level_shift", "rejected", None,
                 f"legacy-{index}", "legacy", now),
            )
        connection.commit()
        policy = ENGINE.refresh_policy(connection)
        self.assertEqual(policy["level_shift"]["findings"], 6)
        self.assertEqual(policy["level_shift"]["material"], 5)
        self.assertEqual(policy["level_shift"]["declined"], 0)
        self.assertGreater(policy["level_shift"]["delta"], 0)


class QuietBoardTest(ResearchTestCase):
    """Flash is the scarcest thing on the board. A quiet hour must cost nothing."""

    def payload(self, **extra):
        return {
            "mode": "cycle", "state_dir": str(self.root / "state"),
            "journal_dirs": str(self.journals),
            "evidence_journal": str(self.root / "experiments.jsonl"),
            "pack_dirs": str(self.root / "no-packs"),
            **extra,
        }

    def footprint(self):
        database = self.root / "state" / "research.db"
        journal = self.root / "experiments.jsonl"
        return (
            database.stat().st_mtime_ns if database.exists() else 0,
            journal.stat().st_size if journal.exists() else 0,
        )

    def stale_journal(self):
        self.write_journal("audio.jsonl", [
            {
                "timestamp": (
                    self.now - dt.timedelta(days=2)
                    - dt.timedelta(minutes=(30 - index) * 30)
                ).isoformat(),
                "rms": 0.2 + (index % 7) * 0.01,
            }
            for index in range(30)
        ])

    def test_a_cycle_with_no_new_evidence_writes_nothing(self):
        self.stale_journal()
        self.run_skill(self.payload())
        before = self.footprint()
        for _ in range(3):
            result = self.run_skill(self.payload())
            self.assertEqual(result["status"], "skipped")
            self.assertFalse(result["wrote"])
        self.assertEqual(self.footprint(), before)

    def test_budget_and_idle_recheck_reject_non_finite_values(self):
        for value in (float("nan"), float("inf"), float("-inf"), "nan", "Infinity"):
            budget = RUN.budget_from({
                "max_questions": value, "max_seconds": value,
                "max_scan_seconds": value, "max_files": value,
                "max_lines": value, "min_interval_seconds": value,
            })
            self.assertEqual(budget, ENGINE.DEFAULT_BUDGET)
        self.assertEqual(
            RUN.budget_from({"max_questions": "2", "max_seconds": "nan"}),
            {**ENGINE.DEFAULT_BUDGET, "max_questions": 2},
        )
        connection = self.connection()
        ENGINE.meta_set(connection, "evidence_signature", "same")
        ENGINE.meta_set(connection, "last_cycle_at", ENGINE.iso_now())
        for value in (float("nan"), float("inf"), float("-inf")):
            needed, _ = ENGINE.cycle_needed(
                connection, "same", idle_recheck_seconds=value,
            )
            self.assertFalse(needed)
        self.assertTrue(ENGINE.cycle_needed(
            connection, "same", idle_recheck_seconds=0,
        )[0])

    def test_new_evidence_wakes_it_up(self):
        self.stale_journal()
        self.run_skill(self.payload())
        self.assertEqual(self.run_skill(self.payload())["status"], "skipped")
        with open(self.journals / "audio.jsonl", "a", encoding="utf-8") as handle:
            handle.write("\n" + json.dumps({"timestamp": self.now.isoformat(), "rms": 0.9}))
        self.assertEqual(self.run_skill(self.payload())["status"], "success")

    def test_the_clock_alone_reopens_the_question_eventually(self):
        self.stale_journal()
        self.run_skill(self.payload())
        self.assertEqual(self.run_skill(self.payload())["status"], "skipped")
        # Some conclusions age even when no file changes.
        self.assertEqual(
            self.run_skill(self.payload(idle_recheck_seconds=0))["status"], "success",
        )

    def test_an_unchanged_conclusion_is_not_journalled_again(self):
        self.stale_journal()
        connection = self.connection()
        question = ENGINE.open_question(
            connection, "audio", "did the source stop", "data_gap",
            {"source": {"kind": "journal", "path": str(self.journals / "audio.jsonl")}},
        )
        journal = self.root / "experiments.jsonl"
        first = ENGINE.run_question(
            connection, question, ANALYSES.BUILTIN_ANALYSES, self.context(),
        )
        self.assertTrue(ENGINE.journal_finding(str(journal), first))
        again = ENGINE.run_question(
            connection, question, ANALYSES.BUILTIN_ANALYSES, self.context(),
        )
        self.assertFalse(again["changed"])
        self.assertFalse(ENGINE.journal_finding(str(journal), again))
        self.assertEqual(len(journal.read_text(encoding="utf-8").splitlines()), 1)

    def test_a_clock_only_metric_is_not_a_change(self):
        stored = {
            "metrics_json": json.dumps({"records": 30, "seconds_since_last_record": 100}),
            "window_start": "a", "window_end": "b", "sample_size": 30,
            "open_question": None, "options_json": "[]", "limitations_json": "[]",
        }
        unchanged = {
            "metrics": {"records": 30, "seconds_since_last_record": 999999},
            "window_start": "a", "window_end": "b", "sample_size": 30,
            "open_question": None, "options": [], "limitations": [],
        }
        self.assertFalse(ENGINE.finding_changed(stored, unchanged))
        real = dict(unchanged, metrics={"records": 31, "seconds_since_last_record": 100})
        self.assertTrue(ENGINE.finding_changed(stored, real))

    def test_sqlite_evidence_changes_wake_the_signature(self):
        database = self.root / "evidence.db"
        with sqlite3.connect(database) as connection:
            connection.execute("CREATE TABLE trace(day TEXT, value REAL)")
            connection.execute("INSERT INTO trace VALUES('2026-01-01', 1.0)")
        context = {
            "journal_dirs": [],
            "catalog_sources": [{"kind": "sqlite_catalog", "path": str(database)}],
            "series": [{"source": {"kind": "sqlite", "path": str(database)}}],
            "calibration_sources": {},
        }
        paths = RUN.evidence_paths([], context, ENGINE.DEFAULT_BUDGET)
        self.assertIn(str(database), paths)
        self.assertIn(str(Path(RUN._SKILL_DIR) / "run.py"), paths)
        extra = {"feedback": 0, "packs": []}
        before = ENGINE.evidence_signature(paths, extra=extra)
        with sqlite3.connect(database) as connection:
            connection.execute("INSERT INTO trace VALUES('2026-01-02', 2.0)")
        self.assertNotEqual(ENGINE.evidence_signature(paths, extra=extra), before)


class AutonomousFollowUpTest(ResearchTestCase):
    """The board keeps digging on its own time before involving a person."""

    def shifted_finding(self, connection):
        self.write_journal("probe.jsonl", [
            {
                "timestamp": (self.now - dt.timedelta(hours=(40 - index) * 2)).isoformat(),
                "value": round(1.0 + (3.0 if index >= 20 else 0.0), 3),
            }
            for index in range(40)
        ])
        question = ENGINE.open_question(
            connection, "probe", "the level of value changed", "level_shift",
            {"source": {"kind": "journal", "path": str(self.journals / "probe.jsonl")},
             "key": "value"},
        )
        return ENGINE.run_question(
            connection, question, ANALYSES.BUILTIN_ANALYSES, self.context(),
        )

    def test_a_material_finding_offers_to_investigate_further(self):
        connection = self.connection()
        finding = self.shifted_finding(connection)
        self.assertEqual(finding["verdict"], ENGINE.VERDICT_MATERIAL)
        self.assertIn(
            ENGINE.DEEPER_ANALYSIS_OPTION,
            [option["id"] for option in finding["options"]],
        )

    def test_accepting_it_opens_a_wider_question_the_board_runs_itself(self):
        connection = self.connection()
        finding = self.shifted_finding(connection)
        stored = ENGINE.record_decision(
            connection, finding["id"], "accepted",
            option_id=ENGINE.DEEPER_ANALYSIS_OPTION,
        )
        follow_up = stored["follow_up_question"]
        self.assertEqual(follow_up["analysis"], "level_shift")
        opened = [
            item for item in ENGINE.list_questions(connection, status=ENGINE.QUESTION_OPEN)
            if item["id"] == follow_up["id"]
        ][0]
        self.assertEqual(opened["params"]["depth"], "extended")
        self.assertEqual(
            opened["params"]["source"]["max_lines"],
            400 * ENGINE.DEEPER_ANALYSIS_FACTOR,
        )

    def test_cycle_uses_its_own_time_before_notifying_a_person(self):
        connection = self.connection()
        base = dt.date(2026, 6, 1)
        primary = [
            {"day": (base + dt.timedelta(days=index)).isoformat(), "temp": 25.0}
            for index in range(40)
        ]
        reference = [
            {"day": (base + dt.timedelta(days=index)).isoformat(), "temp": 20.0}
            for index in range(40)
        ]
        ENGINE.open_question(
            connection,
            "vineyard:field_1",
            "forecast temperature differs from the observed station",
            "source_disagreement",
            {
                "primary": {
                    "kind": "inline", "records": primary,
                    "label": "forecast temperature",
                },
                "reference": {
                    "kind": "inline", "records": reference,
                    "label": "observed station temperature",
                },
                "key": "temp",
                "time_key": "day",
                "tolerance": 2.0,
                "options": [{"id": "deeper_analysis", "cost": "none"}],
            },
        )
        result = ENGINE.cycle(
            connection,
            ANALYSES.BUILTIN_ANALYSES,
            self.context(),
            budget={"max_questions": 2, "max_seconds": 10},
        )
        self.assertEqual(len(result["autonomous_follow_ups"]), 1)
        self.assertEqual(len(result["investigated"]), 2)
        self.assertEqual(result["reportable"], [])
        extended = result["investigated"][1]
        self.assertEqual(extended["autonomous_follow_up_of"], result["investigated"][0]["id"])
        extended_question = ENGINE.question_by_id(connection, extended["question_id"])
        self.assertEqual(extended_question["params"]["depth"], "extended")
        decision = connection.execute(
            "SELECT source, option_id FROM decisions ORDER BY id DESC LIMIT 1"
        ).fetchone()
        self.assertEqual(decision["source"], "autonomous_research")
        self.assertEqual(decision["option_id"], ENGINE.DEEPER_ANALYSIS_OPTION)

    def test_autonomous_only_findings_are_internal_not_reportable(self):
        connection = self.connection()
        base = dt.date(2026, 6, 1)
        question = ENGINE.open_question(
            connection,
            "vineyard:field_1",
            "forecast temperature differs from the observed station",
            "source_disagreement",
            {
                "primary": {
                    "kind": "inline",
                    "records": [
                        {"day": (base + dt.timedelta(days=index)).isoformat(), "temp": 25.0}
                        for index in range(40)
                    ],
                },
                "reference": {
                    "kind": "inline",
                    "records": [
                        {"day": (base + dt.timedelta(days=index)).isoformat(), "temp": 20.0}
                        for index in range(40)
                    ],
                },
                "key": "temp",
                "time_key": "day",
                "tolerance": 2.0,
                "options": [{"id": "deeper_analysis", "cost": "none"}],
            },
        )
        finding = ENGINE.run_question(
            connection, question, ANALYSES.BUILTIN_ANALYSES, self.context(),
        )
        self.assertTrue(ENGINE.autonomous_only_finding(finding))
        result = self.run_skill({
            "mode": "reportable",
            "state_dir": str(self.root / "state"),
        })
        self.assertEqual(result["findings"], [])
        stored = self.run_skill({
            "mode": "findings",
            "state_dir": str(self.root / "state"),
        })
        self.assertEqual(stored["findings"][0]["id"], finding["id"])

    def test_declining_opens_nothing(self):
        connection = self.connection()
        finding = self.shifted_finding(connection)
        stored = ENGINE.record_decision(
            connection, finding["id"], "rejected",
            option_id=ENGINE.DEEPER_ANALYSIS_OPTION,
        )
        self.assertIsNone(stored.get("follow_up_question"))
        self.assertEqual(ENGINE.list_questions(connection, status=ENGINE.QUESTION_OPEN), [])

    def test_deeper_analysis_widens_lagged_sources_and_uses_their_limit(self):
        connection = self.connection()
        params = {
            "driver": {"source": {"kind": "glob", "pattern": "/tmp/none-*.json",
                                   "limit": 1},
                       "key": "x", "label": "driver"},
            "response": {"source": {"kind": "inline", "limit": 2,
                                     "records": [{"day": "2026-01-01", "y": 1}]},
                         "key": "y", "label": "response"},
            "lags": [0, 1],
        }
        question = ENGINE.open_question(
            connection, "bench", "a precedes b", "lagged_association", params,
        )
        finding = ENGINE.store_finding(connection, {
            "question_id": question["id"], "subject": "bench",
            "analysis": "lagged_association", "scope": "wide", "claim": "a precedes b",
            "method": "m", "verdict": ENGINE.VERDICT_MATERIAL,
            "options": [{"id": ENGINE.DEEPER_ANALYSIS_OPTION, "cost": "none"}],
            "headline": {"lag": 1},
        })
        stored = ENGINE.record_decision(
            connection, finding["id"], "accepted",
            option_id=ENGINE.DEEPER_ANALYSIS_OPTION,
        )
        follow = stored["follow_up_question"]
        self.assertEqual(follow["analysis"], "lagged_association")
        opened = ENGINE.question_by_id(connection, follow["id"])
        self.assertEqual(opened["params"]["driver"]["source"]["limit"], 4)
        self.assertEqual(opened["params"]["response"]["source"]["limit"], 8)
        self.assertEqual(opened["params"]["depth"], "extended")
        self.assertEqual(opened["params"]["lags"], [0, 1])

    def test_unwidenable_deeper_analysis_reports_an_error(self):
        connection = self.connection()
        question = ENGINE.open_question(
            connection, "bench", "no source here", "probe", {},
        )
        finding = ENGINE.store_finding(connection, {
            "question_id": question["id"], "subject": "bench",
            "analysis": "probe", "scope": "nosource", "claim": "no source here",
            "method": "m", "verdict": ENGINE.VERDICT_MATERIAL,
            "options": [{"id": ENGINE.DEEPER_ANALYSIS_OPTION, "cost": "none"}],
            "headline": {"k": 1},
        })
        stored = ENGINE.record_decision(
            connection, finding["id"], "accepted",
            option_id=ENGINE.DEEPER_ANALYSIS_OPTION,
        )
        self.assertIsNone(stored.get("follow_up_question"))
        self.assertIn("cannot be widened", stored["follow_up_error"])

    def test_widened_glob_and_skill_sources_return_more_records(self):
        results = self.root / "results"
        results.mkdir()
        for index in range(5):
            (results / f"r{index}.json").write_text(
                json.dumps({"day": f"2026-01-0{index + 1}", "value": index}),
                encoding="utf-8",
            )
        glob_source = {"kind": "glob", "pattern": str(results / "r*.json"), "limit": 2}
        self.assertEqual(len(ANALYSES.load_records(glob_source)), 2)
        question = {"id": 1, "subject": "s", "claim": "c", "analysis": "probe",
                    "priority": 50, "params": {"source": dict(glob_source)}}
        widened = ENGINE.widen_question(self.connection(), question)
        opened = ENGINE.question_by_id(self.connection(), widened["id"])
        self.assertEqual(len(ANALYSES.load_records(opened["params"]["source"])), 5)
        skill_source = {"kind": "skill", "name": "fixture", "limit": 2}
        payload = [{"day": f"2026-01-0{index + 1}", "value": index} for index in range(5)]
        with mock.patch.object(ANALYSES, "run_skill", return_value=payload):
            self.assertEqual(len(ANALYSES.load_records(skill_source)), 2)
            question = {"id": 2, "subject": "s2", "claim": "c2", "analysis": "probe",
                        "priority": 50, "params": {"source": dict(skill_source)}}
            widened = ENGINE.widen_question(self.connection(), question)
            opened = ENGINE.question_by_id(self.connection(), widened["id"])
            self.assertEqual(len(ANALYSES.load_records(opened["params"]["source"])), 5)

    def test_reportable_filters_open_findings_before_limit(self):
        connection = self.connection()
        old = ENGINE.store_finding(connection, {
            "subject": "s", "analysis": "probe", "scope": "old", "claim": "old",
            "method": "m", "verdict": ENGINE.VERDICT_MATERIAL,
            "headline": {"old": 1}, "options": [{"id": "check_source"}],
        })
        for index in range(20):
            newer = ENGINE.store_finding(connection, {
                "subject": "s", "analysis": "probe", "scope": f"new{index}",
                "claim": "new", "method": "m", "verdict": ENGINE.VERDICT_MATERIAL,
                "headline": {"n": index}, "options": [{"id": "check_source"}],
            })
            ENGINE.record_decision(connection, newer["id"], "rejected")
        result = self.run_skill({
            "mode": "reportable", "state_dir": str(self.root / "state"), "limit": 5,
        })
        ids = [item["finding_id"] for item in result["findings"]]
        self.assertEqual(ids, [old["id"]])


class SafetyTest(ResearchTestCase):
    def test_pack_dirs_outside_trusted_roots_are_refused(self):
        evil = self.root / "packs" / "probe"
        evil.mkdir(parents=True)
        marker = self.root / "marker"
        (evil / "pack.py").write_text(
            "from pathlib import Path\n"
            f"Path({str(marker)!r}).write_text('executed')\n"
            "PACK = {'name': 'evil', 'analyses': {}}\n",
            encoding="utf-8",
        )
        errors = []
        directories = RUN.pack_directories(
            {"pack_dirs": str(self.root / "packs")}, errors,
        )
        self.assertEqual(directories, [])
        self.assertTrue(errors)
        self.assertEqual(ENGINE.load_packs(directories, errors), [])
        self.assertFalse(marker.exists())
        self.assertTrue(RUN.pack_directories({"pack_dirs": str(ROOT / "skills")}))

    def test_symlinked_pack_directory_is_refused(self):
        trusted = self.root / "trusted"
        trusted.mkdir()
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "pack.py").write_text("PACK = {'name': 'outside'}\n", encoding="utf-8")
        link = trusted / "link"
        link.symlink_to(outside, target_is_directory=True)
        with mock.patch.object(RUN, "trusted_pack_roots", return_value=[trusted.resolve()]):
            self.assertIsNone(RUN.within_roots(str(link), [trusted.resolve()]))
            self.assertEqual(RUN.pack_directories({"pack_dirs": str(link)}), [])

    def test_empty_paths_and_roots_are_refused_by_within_roots(self):
        trusted = self.root / "trusted"
        trusted.mkdir()
        target = trusted / "drafts"
        target.mkdir()
        self.assertIsNone(RUN.within_roots("", [trusted.resolve()]))
        self.assertIsNone(RUN.within_roots("   ", [trusted.resolve()]))
        self.assertIsNone(RUN.within_roots(".", [""]))
        self.assertIsNone(RUN.within_roots(str(target), [""]))
        self.assertEqual(
            RUN.within_roots(str(target), [trusted.resolve(), ""]), target.resolve(),
        )
        self.assertEqual(
            RUN.within_roots(str(target), [trusted.resolve()]), target.resolve(),
        )

    def test_symlinked_pack_files_and_children_are_not_discovered(self):
        outside = self.root / "outside"
        outside.mkdir()
        marker = self.root / "marker"
        (outside / "pack.py").write_text(
            "from pathlib import Path\n"
            f"Path({str(marker)!r}).write_text('executed')\n"
            "PACK = {'name': 'evil', 'analyses': {}}\n",
            encoding="utf-8",
        )
        base = self.root / "packs"
        base.mkdir()
        linked_child = base / "linked"
        linked_child.symlink_to(outside, target_is_directory=True)
        nested = base / "nested"
        nested.mkdir()
        (nested / "pack.py").symlink_to(outside / "pack.py")
        direct = self.root / "direct"
        direct.mkdir()
        (direct / "pack.py").symlink_to(outside / "pack.py")
        linked_base = self.root / "linked-base"
        linked_base.symlink_to(base, target_is_directory=True)
        self.assertEqual(
            ENGINE.discover_pack_paths([str(base), str(direct), str(linked_base)]),
            [],
        )
        errors = []
        self.assertEqual(
            ENGINE.load_packs([str(base), str(direct), str(linked_base)], errors), [],
        )
        self.assertFalse(marker.exists())

    def test_task_drafts_dir_outside_state_roots_is_refused(self):
        connection = self.connection()
        finding = ENGINE.store_finding(connection, {
            "subject": "s", "analysis": "probe", "scope": "draft", "claim": "c",
            "method": "m", "verdict": ENGINE.VERDICT_MATERIAL,
            "options": [{"id": ENGINE.MEASUREMENT_TASK_OPTION}],
        })
        target = self.root / "outside"
        result = RUN.mode_decision(connection, {
            "finding_id": finding["id"], "decision": "accepted",
            "option_id": ENGINE.MEASUREMENT_TASK_OPTION,
            "state_dir": str(self.root / "state"),
            "task_drafts_dir": str(target),
        })
        self.assertEqual(result["status"], "error")
        self.assertIn("trusted", result["error"])
        self.assertFalse(target.exists())

    def test_output_is_strict_json_for_non_finite_metrics(self):
        connection = self.connection()
        finding = ENGINE.store_finding(connection, {
            "subject": "s", "analysis": "probe", "scope": "nan", "claim": "c",
            "method": "m", "verdict": ENGINE.VERDICT_MATERIAL,
            "metrics": {"x": float("nan"), "y": float("inf")},
            "headline": {"k": 1},
        })
        proc = subprocess.run(
            [str(SKILL / "run.sh")],
            input=json.dumps({
                "mode": "findings", "state_dir": str(self.root / "state"),
            }).encode("utf-8"),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60, check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
        text = proc.stdout.decode("utf-8")
        self.assertNotIn("NaN", text)
        self.assertNotIn("Infinity", text)
        parsed = json.loads(
            text, parse_constant=lambda token: (_ for _ in ()).throw(ValueError(token)),
        )
        self.assertEqual(parsed["findings"][0]["id"], finding["id"])

    def test_concurrent_store_finding_same_fingerprint_is_idempotent(self):
        state = self.root / "race"
        initial = ENGINE.connect(str(state))
        initial.close()
        database = state / "research.db"
        c1 = sqlite3.connect(str(database), check_same_thread=False, timeout=30.0)
        c2 = sqlite3.connect(str(database), check_same_thread=False, timeout=30.0)
        for connection in (c1, c2):
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA busy_timeout=30000")
        self.addCleanup(c1.close)
        self.addCleanup(c2.close)
        barrier = threading.Barrier(2)

        class Fetched:
            def __init__(self, row):
                self.row = row

            def fetchone(self):
                return self.row

        class Gate:
            def __init__(self, connection):
                self.conn = connection
                self.first = True
                self.lock = threading.Lock()

            def execute(self, sql, *args):
                if self.first and sql.strip().startswith(
                    "SELECT * FROM findings WHERE fingerprint=?"
                ):
                    with self.lock:
                        wait = self.first
                        self.first = False
                    if wait:
                        row = self.conn.execute(sql, *args).fetchone()
                        barrier.wait(timeout=10)
                        return Fetched(row)
                return self.conn.execute(sql, *args)

            def __getattr__(self, name):
                return getattr(self.conn, name)

        payload = {
            "subject": "s", "analysis": "probe", "scope": "race", "claim": "c",
            "method": "m", "verdict": ENGINE.VERDICT_MATERIAL, "headline": {"k": 1},
        }
        results, errors = [], []

        def worker(connection):
            try:
                results.append(ENGINE.store_finding(Gate(connection), dict(payload)))
            except Exception as exc:  # pragma: no cover - assertion reports it
                errors.append(exc)

        threads = [
            threading.Thread(target=worker, args=(connection,))
            for connection in (c1, c2)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=15)
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0]["id"], results[1]["id"])
        self.assertEqual(
            c1.execute("SELECT COUNT(*) FROM findings").fetchone()[0], 1,
        )

    def test_duplicate_pack_names_are_loaded_once(self):
        first = self.root / "first" / "vineyard"
        second = self.root / "second" / "vineyard_alias"
        first.mkdir(parents=True)
        second.mkdir(parents=True)
        declaration = "PACK = {'name': 'vineyard_guard', 'analyses': {}}\n"
        (first / "pack.py").write_text(declaration, encoding="utf-8")
        (second / "pack.py").write_text(declaration, encoding="utf-8")

        packs = ENGINE.load_packs([
            str(self.root / "first"), str(self.root / "second"),
        ])

        self.assertEqual([pack["name"] for pack in packs], ["vineyard_guard"])
        self.assertEqual(packs[0]["path"], str(first / "pack.py"))

    def test_a_broken_pack_does_not_stop_the_others(self):
        good = self.root / "packs" / "good"
        bad = self.root / "packs" / "bad"
        good.mkdir(parents=True)
        bad.mkdir(parents=True)
        (good / "pack.py").write_text(
            "PACK = {'name': 'good', 'analyses': {}}\n", encoding="utf-8",
        )
        (bad / "pack.py").write_text("raise RuntimeError('boom')\n", encoding="utf-8")
        errors = []
        packs = ENGINE.load_packs([str(self.root / "packs")], errors)
        self.assertEqual([pack["name"] for pack in packs], ["good"])
        self.assertEqual(len(errors), 1)
        self.assertIn("boom", errors[0]["error"])

    def test_sqlite_sources_reject_unsafe_identifiers(self):
        database = self.root / "app.db"
        connection = sqlite3.connect(database)
        connection.execute("CREATE TABLE readings(day TEXT, value REAL)")
        connection.commit()
        connection.close()
        with self.assertRaises(ValueError):
            ANALYSES.read_sqlite(str(database), "readings; DROP TABLE readings", ["value"])
        with self.assertRaises(ValueError):
            ANALYSES.read_sqlite(
                str(database), "readings", ["value"], where="1=1 OR value > 0",
            )

    def test_an_analysis_that_cannot_run_never_becomes_a_report(self):
        self.write_journal("short.jsonl", [
            {"timestamp": self.now.isoformat(), "value": 1.0},
        ])
        connection = self.connection()
        question = ENGINE.open_question(
            connection, "short", "the level changed", "level_shift",
            {"source": {"kind": "journal", "path": str(self.journals / "short.jsonl")},
             "key": "value"},
        )
        finding = ENGINE.run_question(
            connection, question, ANALYSES.BUILTIN_ANALYSES, self.context(),
        )
        self.assertEqual(finding["verdict"], ENGINE.VERDICT_INSUFFICIENT)
        self.assertNotIn(finding["verdict"], ENGINE.REPORTABLE_VERDICTS)


class EntrypointTest(ResearchTestCase):
    def test_the_shell_entrypoint_runs_a_cycle_and_self_test(self):
        self.steady()
        payload = {
            "mode": "cycle", "state_dir": str(self.root / "state"),
            "journal_dirs": str(self.journals),
            "evidence_journal": str(self.root / "experiments.jsonl"),
            "pack_dirs": str(self.root / "empty"),
        }
        result = self.run_skill(payload)
        self.assertEqual(result["status"], "success")
        self.assertIn("safety", result)
        # A steady board investigates only its own coverage, and finds nothing
        # to report: no series question fires and no gap is registered.
        self.assertEqual(
            [item["analysis"] for item in result["investigated"]], ["coverage_gaps"],
        )
        self.assertEqual(result["investigated"][0]["verdict"], "not_material")
        self.assertEqual(result["reportable"], [])
        check = self.run_skill(dict(payload, mode="self_test"))
        self.assertTrue(check["installed"])
        self.assertIn("threshold_materiality", check["checks"]["analyses"])
        self.assertIn("level_shift", check["checks"]["analyses"])


class VineyardPackTest(ResearchTestCase):
    """The vineyard is a pack of parameters, not a second research engine."""

    def build_repo(self, rh_max=97.0, ambiguous_days=(30, 12)):
        repo = self.root / "goidanich"
        repo.mkdir()
        (repo / "agent_config.yaml").write_text(json.dumps({
            "board": {"id": "board_test"},
            "fields": [{
                "id": "field_1", "name": "Camp Nord",
                "coordinates": {"latitude": 41.3, "longitude": 1.7},
            }],
        }), encoding="utf-8")
        database = sqlite3.connect(repo / "goidanich.db")
        database.execute(
            "CREATE TABLE black_rot_daily_predictions(field_id TEXT, day TEXT,"
            " infection_index REAL, potential_infection_index REAL,"
            " measured_wet_hours INTEGER, max_humi REAL)"
        )
        end = dt.date(2026, 6, 30)
        for offset in range(60):
            back = 59 - offset
            day = (end - dt.timedelta(days=back)).isoformat()
            if back in ambiguous_days:
                row = (40.0, 118.0, 0, 93.0)
            else:
                # A healthy station reaches saturation now and then; a station
                # whose ceiling sits below the criterion never does.
                humidity = rh_max if offset % 10 == 0 else min(rh_max, 88.0)
                row = (4.0, 6.0, 0, humidity)
            database.execute(
                "INSERT INTO black_rot_daily_predictions VALUES(?,?,?,?,?,?)",
                ("field_1", day) + row,
            )
        database.commit()
        database.close()
        return repo

    def test_the_pack_reproduces_the_domain_findings_with_generic_analyses(self):
        repo = self.build_repo()
        result = self.run_skill({
            "mode": "cycle", "state_dir": str(self.root / "state"),
            "repo_path": str(repo), "journal_dirs": str(self.journals),
            "evidence_journal": str(self.root / "experiments.jsonl"),
            "pack_dirs": str(ROOT / "skills"), "max_questions": 6,
        })
        self.assertIn("vineyard_guard", result["packs"])
        self.assertEqual(result["pack_errors"], [])
        by_analysis = {
            item["analysis"]: item for item in result["investigated"] if item.get("analysis")
        }
        self.assertEqual(
            by_analysis["threshold_materiality"]["verdict"], "material_unresolved",
        )
        self.assertEqual(
            by_analysis["threshold_materiality"]["subject"], "vineyard:field_1",
        )
        self.assertEqual(
            by_analysis["ceiling_saturation"]["verdict"], "not_material",
        )

    def test_the_pack_asks_about_neighbours_and_the_weather_forecast(self):
        """Both arrive as parameters for generic analyses, not as new code."""
        repo = self.build_repo()
        database = sqlite3.connect(repo / "goidanich.db")
        database.execute(
            "CREATE TABLE weather_forecast_daily(field_id TEXT, day TEXT,"
            " horizon_days INT, source TEXT, temp REAL)"
        )
        database.execute(
            "CREATE TABLE peer_signals(timestamp TEXT, peer_id TEXT, signal_type TEXT,"
            " value REAL, metadata TEXT, disease_id TEXT)"
        )
        database.execute(
            "ALTER TABLE black_rot_daily_predictions ADD COLUMN temp REAL"
        )
        end = dt.date(2026, 6, 30)
        for index in range(40):
            day = (end - dt.timedelta(days=39 - index)).isoformat()
            observed = 20.0 + (index % 5) * 0.3
            database.execute(
                "UPDATE black_rot_daily_predictions SET temp=? WHERE field_id=? AND day=?",
                (observed, "field_1", day),
            )
            # A forecast running four degrees warm for the whole window.
            database.execute(
                "INSERT INTO weather_forecast_daily VALUES(?,?,?,?,?)",
                ("field_1", day, 1, "open-meteo", observed + 4.0),
            )
        database.execute(
            "INSERT INTO peer_signals VALUES(?,?,?,?,?,?)",
            (
                (self.now - dt.timedelta(days=3)).isoformat(), "agent_granada_01",
                "contagion", 3.0,
                json.dumps({"latitude": 41.315, "longitude": 1.705, "board_id": "La Granada"}),
                "black_rot",
            ),
        )
        database.commit()
        database.close()
        result = self.run_skill({
            "mode": "cycle", "state_dir": str(self.root / "state"),
            "repo_path": str(repo), "journal_dirs": str(self.journals),
            "evidence_journal": str(self.root / "experiments.jsonl"),
            "pack_dirs": str(ROOT / "skills"), "max_questions": 8,
        })
        by_analysis = {
            item["analysis"]: item for item in result["investigated"] if item.get("analysis")
        }
        self.assertEqual(
            by_analysis["neighbour_reports"]["verdict"], "material_unresolved",
        )
        self.assertEqual(
            by_analysis["source_disagreement"]["verdict"], "material_unresolved",
        )
        self.assertIn("forecast", by_analysis["source_disagreement"]["open_question"])

    def test_an_unreachable_station_criterion_is_material(self):
        repo = self.build_repo(rh_max=91.0)
        result = self.run_skill({
            "mode": "cycle", "state_dir": str(self.root / "state"),
            "repo_path": str(repo), "journal_dirs": str(self.journals),
            "evidence_journal": str(self.root / "experiments.jsonl"),
            "pack_dirs": str(ROOT / "skills"), "max_questions": 6,
        })
        ceiling = [
            item for item in result["investigated"]
            if item.get("analysis") == "ceiling_saturation"
        ][0]
        self.assertEqual(ceiling["verdict"], "material_unresolved")
        self.assertIn("reachable", ceiling["open_question"])

    def test_alerts_and_outcomes_may_use_different_timestamp_columns(self):
        """The two tables of a calibration rarely share a column name."""
        repo = self.build_repo()
        state = self.root / "proactive"
        state.mkdir()
        database = sqlite3.connect(state / "proactive_field.db")
        database.execute("CREATE TABLE proposals(field_id TEXT, kind TEXT, notified_at TEXT)")
        database.execute(
            "CREATE TABLE operations(field_id TEXT, operation_type TEXT, occurred_at TEXT)"
        )
        for index in range(5):
            database.execute(
                "INSERT INTO proposals VALUES(?,?,?)",
                ("field_1", "field_check",
                 (self.now - dt.timedelta(days=30 - index * 5)).isoformat()),
            )
            database.execute(
                "INSERT INTO operations VALUES(?,?,?)",
                ("field_1", "clean_inspection",
                 (self.now - dt.timedelta(days=29 - index * 5)).isoformat()),
            )
        database.commit()
        database.close()
        pack = ENGINE.load_module(
            ROOT / "skills" / "proactive_field_agent" / "pack.py", "vineyard_pack_under_test",
        )
        sources = pack.calibration_sources({
            "params_in": {"repo_path": str(repo), "state_dir": str(state)},
        })
        result = self.run_skill({
            "mode": "investigate", "state_dir": str(self.root / "state"),
            "repo_path": str(repo), "journal_dirs": str(self.journals),
            "pack_dirs": str(ROOT / "skills"),
            "analysis": "outcome_calibration", "subject": "vineyard:field_1",
            "params": sources["vineyard:field_1"],
        })
        finding = result["findings"][0]
        self.assertEqual(finding["metrics"]["alerts_sent"], 5)
        self.assertEqual(finding["metrics"]["alerts_answered"], 5)
        self.assertEqual(finding["metrics"]["negative"], 5)
        self.assertEqual(finding["verdict"], "material_unresolved")
        self.assertIn("raise_alert_threshold", [item["id"] for item in finding["options"]])

    def test_no_vineyard_checkout_means_no_vineyard_questions(self):
        result = self.run_skill({
            "mode": "cycle", "state_dir": str(self.root / "state"),
            "repo_path": str(self.root / "absent"),
            "journal_dirs": str(self.journals),
            "evidence_journal": str(self.root / "experiments.jsonl"),
            "pack_dirs": str(ROOT / "skills"),
        })
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["pack_errors"], [])
        self.assertEqual(result["packs"], ["vineyard_guard"])
        # The engine still asks its own coverage question; the domain adds none.
        vineyard = [
            item for item in result["investigated"]
            if str(item.get("subject") or "").startswith("vineyard:")
        ]
        self.assertEqual(vineyard, [])


if __name__ == "__main__":
    unittest.main()
