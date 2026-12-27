"""The proactive agent must investigate before it asks.

These tests pin the behaviour that separates a research tool from a sales
pitch: the board analyses the evidence it already holds, reports what it found
with numbers, offers the cheapest way to close what remains open, and accepts
"no" as an answer.
"""

import datetime as dt
import importlib.util
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = ROOT / "skills" / "proactive_field_agent" / "run.py"
SPEC = importlib.util.spec_from_file_location("proactive_field_agent", MODULE_PATH)
MODULE = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = MODULE
SPEC.loader.exec_module(MODULE)
INVESTIGATIONS = MODULE.investigations

SERIES_END = dt.date(2026, 6, 30)
SERIES_DAYS = 60


class InvestigationTestCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.repo = self.root / "goidanich"
        self.state = self.root / "state"
        self.results = self.repo / "results"
        self.results.mkdir(parents=True)
        config = {
            "board": {"id": "board_test", "preferred_language": "ca"},
            "notifications": {"language": "ca"},
            "fields": [{
                "id": "field_1",
                "name": "Camp Nord",
                "location": "Penedès",
                "variety": "Chardonnay",
                "coordinates": {"latitude": 41.3, "longitude": 1.7},
                "metadata": {
                    "planting_year": 2018,
                    "rootstock": "110R",
                    "management": "organic",
                },
            }],
        }
        (self.repo / "agent_config.yaml").write_text(json.dumps(config), encoding="utf-8")
        self.field_db = sqlite3.connect(self.repo / "goidanich.db")
        self.field_db.execute(
            """
            CREATE TABLE farmer_feedback(
                timestamp TEXT, feedback_type TEXT, grade REAL, severity REAL,
                notes TEXT, metadata TEXT, field_id TEXT, disease_id TEXT
            )
            """
        )
        self.field_db.execute(
            """
            CREATE TABLE black_rot_daily_predictions(
                field_id TEXT, day TEXT, station TEXT,
                infection_index REAL, severity TEXT, infection_event INTEGER,
                wet_hours INTEGER, rain REAL, temp REAL, humi REAL,
                humidity_wet_hours INTEGER, rain_wet_hours INTEGER,
                measured_wet_hours INTEGER, near_saturation_hours INTEGER,
                potential_infection_index REAL, wetness_uncertain_watch INTEGER,
                max_humi REAL, wetness_driver TEXT,
                PRIMARY KEY (field_id, day, station)
            )
            """
        )
        self.field_db.commit()
        self.write_states()

    def tearDown(self):
        self.field_db.close()
        self.temp.cleanup()

    # -- fixtures ---------------------------------------------------------

    def state_payload(self, disease, wetness=False, powdery_risk=20.0, powdery_due=False):
        today = dt.datetime.now().astimezone().date()
        latest = {
            "field_id": "field_1",
            "day": today.isoformat(),
            "trained": 1,
            "baseline_risk": 12.0,
            "rossi_risk": 0.0,
            "powdery_risk": powdery_risk,
            "powdery_pmi": 5.0,
            "powdery_pmi_treatment_due": int(powdery_due),
        }
        if disease == "black_rot":
            latest = {
                "field_id": "field_1",
                "day": today.isoformat(),
                "black_rot_infection_index": 0.0,
                "black_rot_inoculum_status": "unknown",
                "black_rot_wetness_uncertain_watch": int(wetness),
            }
        return {
            "field": "field_1",
            "disease": disease,
            "end": today.isoformat(),
            "updated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
            "latest": latest,
            "plot_path": str(self.results / f"dashboard_latest_{disease}_field_1.png"),
            "model_layer_freshness": {
                "required_end": today.isoformat(),
                "latest_history_day": today.isoformat(),
                "history_current": True,
                "prediction_ok": True,
                "forecast_current": True,
                "forecast_refresh_ok": True,
            },
        }

    def write_states(self, wetness=True):
        for disease in ("downy_mildew", "powdery_mildew", "black_rot"):
            payload = self.state_payload(disease, wetness=wetness)
            path = self.results / f"dashboard_state_{disease}_field_1.json"
            path.write_text(json.dumps(payload), encoding="utf-8")

    def write_series(self, overrides=None, rh95_hours=3, measured_hours=0):
        """A quiet black-rot season, with per-day overrides for the interesting days."""
        overrides = overrides or {}
        rows = []
        for offset in range(SERIES_DAYS):
            day = (SERIES_END - dt.timedelta(days=SERIES_DAYS - 1 - offset)).isoformat()
            row = {
                "day": day,
                "infection_index": 4.0,
                "potential_infection_index": 6.0,
                "near_saturation_hours": 0,
                "humidity_wet_hours": rh95_hours if offset % 20 == 0 else 0,
                "rain_wet_hours": 1,
                "measured_wet_hours": measured_hours,
                "rain": 0.0,
                "max_humi": 84.0,
                "infection_event": 0,
            }
            row.update(overrides.get(day, {}))
            rows.append(row)
        for row in rows:
            self.field_db.execute(
                """
                INSERT INTO black_rot_daily_predictions(
                    field_id, day, station, infection_index, severity, infection_event,
                    wet_hours, rain, temp, humi, humidity_wet_hours, rain_wet_hours,
                    measured_wet_hours, near_saturation_hours, potential_infection_index,
                    wetness_uncertain_watch, max_humi, wetness_driver
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    "field_1", row["day"], "XX", row["infection_index"], "none",
                    row["infection_event"], 2, row["rain"], 18.0, 80.0,
                    row["humidity_wet_hours"], row["rain_wet_hours"],
                    row["measured_wet_hours"], row["near_saturation_hours"],
                    row["potential_infection_index"], 0, row["max_humi"], "humidity",
                ),
            )
        self.field_db.commit()

    def day(self, days_before_end):
        return (SERIES_END - dt.timedelta(days=days_before_end)).isoformat()

    def ambiguous(self, potential=120.0, primary=40.0):
        return {
            "infection_index": primary,
            "potential_infection_index": potential,
            "near_saturation_hours": 6,
            "max_humi": 93.0,
        }

    def confirmed_crossing(self):
        return {
            "infection_index": 140.0,
            "potential_infection_index": 160.0,
            "rain": 12.0,
            "rain_wet_hours": 9,
            "infection_event": 1,
        }

    def connection(self):
        return MODULE.connect_db(str(self.state))

    def params(self, **extra):
        return {"repo_path": str(self.repo), "state_dir": str(self.state), **extra}

    def write_black_rot_stub(self, ok=True):
        (self.repo / "black_rot.py").write_text(
            "import json, sys\n"
            f"print(json.dumps({{'ok': {ok!r}}}))\n",
            encoding="utf-8",
        )

    def tick(self, connection):
        return MODULE.mode_observe(connection, self.params(), create=True)

    def investigation(self, result, topic):
        for item in result["investigations"]:
            if item["topic"] == topic:
                return item
        return None


class LeafWetnessInvestigationTest(InvestigationTestCase):
    def test_ambiguity_resolved_by_rain_is_closed_without_writing_to_the_farmer(self):
        self.write_series(overrides={
            self.day(20): self.ambiguous(),
            self.day(19): self.confirmed_crossing(),
        })
        connection = self.connection()
        result = self.tick(connection)
        finding = self.investigation(result, "leaf_wetness_proxy")
        self.assertEqual(finding["verdict"], "not_material")
        self.assertEqual(result["proposals"], [])
        self.assertIsNone(result["research_request"])

    def test_unresolved_ambiguity_reports_the_analysis_before_asking_anything(self):
        self.write_series(overrides={
            self.day(30): self.ambiguous(potential=118.0, primary=44.0),
            self.day(12): self.ambiguous(potential=96.0, primary=31.0),
        })
        connection = self.connection()
        result = self.tick(connection)
        finding = self.investigation(result, "leaf_wetness_proxy")
        self.assertEqual(finding["verdict"], "material_unresolved")
        proposal = result["proposals"][0]
        self.assertEqual(proposal["kind"], "investigation:leaf_wetness_proxy")
        message = proposal["message"]
        # The message must show the work: sample, ambiguity count, both indices.
        self.assertIn("60 dies", message)
        self.assertIn("2 dies", message)
        self.assertIn("118", message)
        self.assertIn(self.day(30), message)
        # The first thing asked of the farmer is free, not a purchase.
        self.assertIn("1) que un matí d'avís mireu si les fulles són mullades", message)
        self.assertLess(message.index("mullades"), message.index("sensor"))
        self.assertIn("responeu «cap» i ho deixo tancat", message.lower())

    def test_measured_wetness_never_produces_a_sensor_proposal(self):
        self.write_series(measured_hours=4, overrides={
            self.day(30): self.ambiguous(),
        })
        connection = self.connection()
        result = self.tick(connection)
        finding = self.investigation(result, "leaf_wetness_proxy")
        self.assertEqual(finding["verdict"], "resolved_local")
        self.assertEqual(result["proposals"], [])

    def test_unreachable_wetness_threshold_queues_a_scientific_question(self):
        self.write_series(rh95_hours=0, overrides={
            self.day(30): self.ambiguous(),
            self.day(12): self.ambiguous(),
        })
        connection = self.connection()
        result = self.tick(connection)
        request = result["research_request"]
        self.assertIsNotNone(request)
        self.assertIn("threshold", request["query"])
        self.assertNotIn("buy", request["query"].lower())
        self.assertNotIn("low-power", request["query"].lower())
        message = result["proposals"][0]["message"]
        self.assertIn("no ha registrat ni una hora amb humitat ≥95%", message)
        self.assertIn("apunta al llindar del model en aquesta estació", message)

    def test_a_refusal_closes_the_subject_for_the_season(self):
        self.write_series(overrides={
            self.day(30): self.ambiguous(),
            self.day(12): self.ambiguous(),
        })
        connection = self.connection()
        proposal = self.tick(connection)["proposals"][0]
        decision = MODULE.mode_decision(connection, {
            "proposal_id": proposal["id"],
            "decision": "rejected",
            "note": "ara no",
        })
        self.assertFalse(decision["executed_action"])
        reopens = dt.datetime.fromisoformat(decision["reopens_after"])
        self.assertGreater((reopens - MODULE.utcnow()).days, 90)
        self.assertEqual(self.tick(connection)["proposals"], [])
        self.assertFalse(MODULE.hardware_option_allowed(connection, "field_1"))

    def test_hardware_option_is_offered_at_most_once_per_field(self):
        self.write_series(overrides={
            self.day(30): self.ambiguous(),
            self.day(12): self.ambiguous(),
        })
        connection = self.connection()
        first = self.tick(connection)["proposals"][0]
        self.assertIn("leaf_wetness_sensor", first["evidence"][0]["options"])
        self.assertFalse(MODULE.hardware_option_allowed(connection, "field_1"))
        profile = MODULE.field_profiles(str(self.repo))[0]
        records = MODULE.run_field_investigations(connection, profile, str(self.repo))
        wetness = [item for item in records if item["topic"] == "leaf_wetness_proxy"][0]
        self.assertNotIn(
            "leaf_wetness_sensor", [option["id"] for option in wetness["options"]],
        )

    def test_a_settled_question_is_reported_back_once(self):
        self.write_series(overrides={
            self.day(30): self.ambiguous(),
            self.day(12): self.ambiguous(),
        })
        connection = self.connection()
        opened = self.tick(connection)["proposals"][0]
        MODULE.mark_proposal_notified(connection, opened["id"])
        self.field_db.execute("DELETE FROM black_rot_daily_predictions")
        self.field_db.commit()
        self.write_series(overrides={
            self.day(30): self.ambiguous(),
            self.day(29): self.confirmed_crossing(),
            self.day(12): self.ambiguous(),
            self.day(11): self.confirmed_crossing(),
        })
        closure = self.tick(connection)["proposals"][0]
        self.assertEqual(closure["kind"], "investigation:leaf_wetness_proxy:closure")
        self.assertIn("no proposo cap sensor", closure["message"])
        self.assertFalse(closure["requires_confirmation"])
        self.assertEqual(
            MODULE.proposal_by_id(connection, opened["id"])["status"], "completed",
        )
        self.assertEqual(self.tick(connection)["proposals"], [])

    def test_a_refusal_is_echoed_to_the_research_engine(self):
        """The farmer answers on Telegram; the engine must still hear it."""
        self.write_series(overrides={
            self.day(30): self.ambiguous(),
            self.day(12): self.ambiguous(),
        })
        connection = self.connection()
        proposal = self.tick(connection)["proposals"][0]
        research_dir = self.root / "research"
        result = MODULE.mode_decision(connection, {
            "proposal_id": proposal["id"],
            "decision": "rejected",
            "note": "ara no",
            "research_state_dir": str(research_dir),
        })
        echo = result["research_feedback"]
        self.assertTrue(echo["mirrored"], echo)
        self.assertEqual(echo["subject"], "vineyard:field_1")
        self.assertEqual(echo["analysis"], "leaf_wetness_proxy")
        stored = sqlite3.connect(research_dir / "research.db").execute(
            "SELECT subject, analysis, decision, source FROM decisions"
        ).fetchall()
        self.assertEqual(
            stored, [("vineyard:field_1", "leaf_wetness_proxy", "rejected",
                      "proactive-field-agent")],
        )

    def test_a_missing_research_engine_does_not_break_the_decision(self):
        self.write_series(overrides={
            self.day(30): self.ambiguous(),
            self.day(12): self.ambiguous(),
        })
        connection = self.connection()
        proposal = self.tick(connection)["proposals"][0]
        with mock.patch.dict(sys.modules, {"engine": None}):
            result = MODULE.mode_decision(connection, {
                "proposal_id": proposal["id"],
                "decision": "rejected",
                "research_state_dir": str(self.root / "research"),
            })
        self.assertEqual(result["status"], "success")
        self.assertFalse(result["research_feedback"]["mirrored"])
        self.assertEqual(
            MODULE.proposal_by_id(connection, proposal["id"])["status"], "rejected",
        )

    def test_investigation_reply_routes_to_the_option_choice_not_to_a_disease_record(self):
        self.write_series(overrides={
            self.day(30): self.ambiguous(),
            self.day(12): self.ambiguous(),
        })
        connection = self.connection()
        proposal = self.tick(connection)["proposals"][0]
        context = MODULE.mode_proposal_context(connection, {
            "raw_text": f"PF-{proposal['id']}: la primera",
        })
        self.assertEqual(context["status"], "success")
        self.assertFalse(context["written"])
        self.assertEqual(context["next_route"], "proactive-field-agent")
        self.assertEqual(context["next_mode"], "record_decision")
        self.assertEqual(context["investigation"]["topic"], "leaf_wetness_proxy")
        self.assertIn("same_day_canopy_check", context["investigation"]["options"])
        # A later tick drops the spent hardware option from the finding, but the
        # reply must still resolve against the options that were actually sent.
        self.tick(connection)
        later = MODULE.mode_proposal_context(connection, {
            "raw_text": f"PF-{proposal['id']}: la segona",
        })
        self.assertEqual(
            later["investigation"]["options"], context["investigation"]["options"],
        )

    def test_wet_leaf_confirmation_becomes_evidence_and_closes_source_review(self):
        self.write_black_rot_stub()
        self.write_series(rh95_hours=0, overrides={
            self.day(30): self.ambiguous(potential=118.0, primary=44.0),
            self.day(12): self.ambiguous(potential=96.0, primary=31.0),
        })
        connection = self.connection()
        first = self.tick(connection)
        proposal = first["proposals"][0]
        MODULE.mark_proposal_notified(connection, proposal["id"])
        legacy = MODULE.create_proposal(connection, {
            "field_id": "field_1",
            "kind": "leaf_wetness_research",
            "target": "farmer",
            "priority": 72,
            "title": "legacy wetness question",
            "message": "legacy wetness question",
            "rationale": "pre-investigation alias",
            "evidence": [],
            "confidence": 0.5,
            "requires_confirmation": True,
            "cooldown_days": 21,
        })
        MODULE.mark_proposal_notified(connection, legacy["id"])
        request = first["research_request"]
        self.assertIsNotNone(request)

        result = MODULE.mode_decision(connection, {
            **self.params(),
            "proposal_id": proposal["id"],
            "decision": "accepted",
            "option_id": "same_day_canopy_check",
            "leaf_wet": True,
            "note": "Sí. Les fulles són mullades.",
            "observed_at": f"{self.day(12)}T05:30:00+00:00",
        })

        self.assertEqual(result["status"], "success")
        self.assertNotEqual(result["observed_at"], result["recorded_at"])
        self.assertTrue(result["model_refresh"]["ok"])
        self.assertTrue(result["field_evidence"]["wet"])
        self.assertTrue(result["field_evidence"]["written_to_model_database"])
        self.assertEqual(result["autonomous_follow_up"]["verdict"], "resolved_local")
        self.assertTrue(result["must_send_exactly"])
        self.assertIn("Humectació confirmada", result["send_text"])
        self.assertIn("Tanco aquesta pregunta", result["send_text"])
        findings = result["autonomous_follow_up"]["findings"]
        self.assertEqual(findings["farmer_wet_confirmations"], 1)
        self.assertEqual(findings["farmer_observation_comparisons"][0]["max_humidity"], 93.0)
        self.assertIn(request["id"], result["retired_research_requests"])
        status = connection.execute(
            "SELECT status FROM research_requests WHERE id=?", (request["id"],)
        ).fetchone()[0]
        self.assertEqual(status, "resolved_by_field_evidence")
        stored = sqlite3.connect(self.repo / "goidanich.db").execute(
            "SELECT wet, source, recorded_at FROM leaf_wetness_observations WHERE field_id='field_1'"
        ).fetchone()
        self.assertEqual(stored[:2], (1, "farmer_confirmed"))
        self.assertTrue(stored[2])
        fact_row = connection.execute(
            "SELECT value_json FROM facts WHERE predicate='leaf_wetness_observation'"
        ).fetchone()
        fact_value = json.loads(fact_row["value_json"])
        self.assertEqual(fact_value["observed_at"], f"{self.day(12)}T05:30:00+00:00")
        self.assertTrue(fact_value["recorded_at"])

        self.assertEqual(
            connection.execute(
                "SELECT status FROM proposals WHERE id=?", (proposal["id"],)
            ).fetchone()[0],
            "completed",
        )
        self.assertEqual(
            connection.execute(
                "SELECT status FROM proposals WHERE id=?", (legacy["id"],)
            ).fetchone()[0],
            "completed",
        )
        self.assertEqual(self.tick(connection)["proposals"], [])

    def test_tick_recovers_a_pre_fix_farmer_wetness_decision(self):
        self.write_series(overrides={
            self.day(12): self.ambiguous(potential=96.0, primary=31.0),
        })
        connection = self.connection()
        proposal = self.tick(connection)["proposals"][0]
        MODULE.mark_proposal_notified(connection, proposal["id"])
        connection.execute(
            "INSERT INTO decisions(proposal_id,decision,note,source,created_at) "
            "VALUES(?,?,?,?,?)",
            (
                proposal["id"], "accepted", "Sí, les fulles són mullades",
                "farmer", f"{self.day(12)}T05:30:00+00:00",
            ),
        )
        connection.execute(
            "UPDATE proposals SET status='accepted' WHERE id=?", (proposal["id"],)
        )
        connection.commit()

        tick = self.tick(connection)
        self.assertEqual(len(tick["recovered_farmer_evidence"]), 1)
        self.assertTrue(tick["recovered_farmer_evidence"][0]["wet"])
        stored = sqlite3.connect(self.repo / "goidanich.db").execute(
            "SELECT wet FROM leaf_wetness_observations WHERE field_id='field_1'"
        ).fetchone()
        self.assertEqual(stored, (1,))
        second = self.tick(connection)
        self.assertEqual(second["recovered_farmer_evidence"], [])


class WetnessPersistenceAndRoutingRegressionTest(InvestigationTestCase):
    def test_negative_humides_answer_is_not_wet(self):
        for text in (
            "No, estan humides", "no estan humides", "Les fulles no estan humides",
            "No, estan humedas", "mullat? no", "ni humides", "mai humit",
            "nunca humedo", "tampoc humides", "tampoco humedas",
            "aren't wet", "isn't wet", "sense fulles humides",
        ):
            with self.subTest(text=text):
                self.assertFalse(MODULE.leaf_wetness_reply(text))

    def test_wetness_parser_forms_negation_scope_and_fail_closed(self):
        for text in (
            "humit", "humits", "humida", "humides", "húmedo", "humeda",
            "humedos", "humedas", "wet, sense pluja", "humides sense pluja",
            "sense pluja, humides", "sin lluvia, mojadas",
            "wet, no doubt", "sense dubte estan humides", "sí", "yes",
        ):
            with self.subTest(wet=text):
                self.assertTrue(MODULE.leaf_wetness_reply(text))
        for text in ("dry", "sec", "seques", "seco", "secas", "les fulles estan seques", "no"):
            with self.subTest(dry=text):
                self.assertIs(MODULE.leaf_wetness_reply(text), False)
        for text in (
            "sec, no", "dry? no", "no estan seques", "not dry", "isn't dry",
            "mullat i sec", "no estan humides i seques", "sec? no",
            "humitat", "molta humedad",
        ):
            with self.subTest(ambiguous=text):
                self.assertIsNone(MODULE.leaf_wetness_reply(text))

    def test_wetness_observation_preserves_local_calendar_date(self):
        self.write_black_rot_stub()
        self.write_series(overrides={self.day(12): self.ambiguous()})
        connection = self.connection()
        proposal = self.tick(connection)["proposals"][0]
        local = f"{self.day(12)}T00:30:00+02:00"
        result = MODULE.mode_decision(connection, {
            **self.params(),
            "proposal_id": proposal["id"],
            "decision": "accepted",
            "option_id": "same_day_canopy_check",
            "leaf_wet": True,
            "note": "Sí, mullades",
            "observed_at": local,
        })
        self.assertEqual(result["status"], "success", result)
        self.assertEqual(result["observed_at"], local)
        comparisons = result["autonomous_follow_up"]["findings"][
            "farmer_observation_comparisons"
        ]
        self.assertEqual(comparisons[0]["observed_at"], local)
        self.assertTrue(comparisons[0]["model_row_available"])
        self.assertEqual(comparisons[0]["max_humidity"], 93.0)
        fact = connection.execute(
            "SELECT value_json FROM facts WHERE predicate='leaf_wetness_observation'"
        ).fetchone()
        self.assertEqual(json.loads(fact["value_json"])["observed_at"], local)

    def test_missing_field_database_leaves_wetness_proposal_retryable(self):
        self.write_series(overrides={
            self.day(30): self.ambiguous(),
            self.day(12): self.ambiguous(),
        })
        connection = self.connection()
        proposal = self.tick(connection)["proposals"][0]
        self.write_black_rot_stub()
        missing_repo = self.root / "missing-field-repo"
        result = MODULE.mode_decision(connection, {
            **self.params(repo_path=str(missing_repo)),
            "proposal_id": proposal["id"],
            "decision": "accepted",
            "option_id": "same_day_canopy_check",
            "leaf_wet": True,
            "note": "Sí, mullades",
        })
        self.assertEqual(result["status"], "error")
        self.assertFalse(result["written"])
        self.assertEqual(
            MODULE.proposal_by_id(connection, proposal["id"])["status"], "pending",
        )
        self.assertFalse(connection.execute("SELECT * FROM decisions").fetchall())
        self.assertFalse(connection.execute(
            "SELECT * FROM facts WHERE predicate='leaf_wetness_observation'"
        ).fetchall())

    def test_failed_black_rot_rerun_keeps_proposal_pending(self):
        self.write_series(overrides={
            self.day(30): self.ambiguous(),
            self.day(12): self.ambiguous(),
        })
        connection = self.connection()
        proposal = self.tick(connection)["proposals"][0]
        result = MODULE.mode_decision(connection, {
            **self.params(),
            "proposal_id": proposal["id"],
            "decision": "accepted",
            "option_id": "same_day_canopy_check",
            "leaf_wet": True,
            "note": "Sí, mullades",
        })
        self.assertEqual(result["status"], "error")
        self.assertIn("pending for retry", result["message"])
        self.assertEqual(
            MODULE.proposal_by_id(connection, proposal["id"])["status"], "pending",
        )
        self.assertTrue(result["field_evidence"]["written_to_model_database"])
        self.assertFalse(result["model_refresh"]["ok"])
        self.assertFalse(connection.execute("SELECT * FROM decisions").fetchall())

    def test_invalid_observed_at_is_rejected_without_writing(self):
        self.write_series(overrides={
            self.day(30): self.ambiguous(),
            self.day(12): self.ambiguous(),
        })
        connection = self.connection()
        proposal = self.tick(connection)["proposals"][0]
        result = MODULE.mode_decision(connection, {
            **self.params(),
            "proposal_id": proposal["id"],
            "decision": "accepted",
            "option_id": "same_day_canopy_check",
            "leaf_wet": True,
            "observed_at": "not-a-date",
        })
        self.assertEqual(result["status"], "confirmation_required")
        self.assertIn("valid observed_at", result["missing"])
        self.assertEqual(
            MODULE.proposal_by_id(connection, proposal["id"])["status"], "pending",
        )

    def test_resolved_investigation_supersedes_pending_proposal(self):
        self.write_series(overrides={
            self.day(30): self.ambiguous(),
            self.day(12): self.ambiguous(),
        })
        connection = self.connection()
        proposal = self.tick(connection)["proposals"][0]
        self.field_db.execute("DELETE FROM black_rot_daily_predictions")
        self.field_db.commit()
        self.write_series(overrides={
            self.day(30): self.ambiguous(),
            self.day(29): self.confirmed_crossing(),
            self.day(12): self.ambiguous(),
            self.day(11): self.confirmed_crossing(),
        })
        second = self.tick(connection)
        self.assertEqual(second["proposals"], [])
        stored = MODULE.proposal_by_id(connection, proposal["id"])
        self.assertEqual(stored["status"], "completed")
        self.assertEqual(stored["delivery_status"], "superseded")

    def test_delivery_skips_proposal_whose_investigation_is_no_longer_latest(self):
        self.write_series(overrides={
            self.day(30): self.ambiguous(),
            self.day(12): self.ambiguous(),
        })
        connection = self.connection()
        proposal = self.tick(connection)["proposals"][0]
        self.field_db.execute("DELETE FROM black_rot_daily_predictions")
        self.field_db.commit()
        self.write_series(overrides={
            self.day(30): self.ambiguous(),
            self.day(29): self.confirmed_crossing(),
            self.day(12): self.ambiguous(),
            self.day(11): self.confirmed_crossing(),
        })
        profile = MODULE.field_profiles(str(self.repo))[0]
        MODULE.run_field_investigations(connection, profile, str(self.repo))
        result = MODULE.queue_proposal(connection, proposal, str(self.state), 70, mock.Mock())
        self.assertEqual(result["status"], "skipped")
        self.assertIn("no longer current", result["reason"])
        self.assertEqual(
            MODULE.proposal_by_id(connection, proposal["id"])["delivery_status"],
            "superseded",
        )

    def test_humidity_driven_coverage_does_not_claim_rain(self):
        self.write_series(overrides={
            self.day(20): self.ambiguous(),
            self.day(19): {
                "infection_index": 140.0,
                "potential_infection_index": 160.0,
                "rain": 0.0,
                "rain_wet_hours": 0,
                "humidity_wet_hours": 14,
                "infection_event": 1,
            },
        })
        connection = self.connection()
        result = self.tick(connection)
        finding = self.investigation(result, "leaf_wetness_proxy")
        self.assertEqual(finding["verdict"], "not_material")
        self.assertEqual(finding["findings"]["uncertain_days_covered_by_rain"], 0)
        self.assertEqual(finding["findings"]["uncertain_days_covered_by_humidity"], 1)
        rendered = INVESTIGATIONS.render_report("ca", "Camp Nord", finding)
        self.assertIn("per humitat", rendered["message"])
        self.assertNotIn("senyal confirmat de pluja", rendered["message"])


class PeerAndCalibrationInvestigationTest(InvestigationTestCase):
    def add_peer_signal(self, days_ago=2, latitude=41.315, longitude=1.705,
                        disease="black_rot"):
        self.field_db.execute(
            """
            CREATE TABLE IF NOT EXISTS peer_signals(
                timestamp TEXT, peer_id TEXT, signal_type TEXT, value REAL,
                metadata TEXT, disease_id TEXT
            )
            """
        )
        moment = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days_ago)
        self.field_db.execute(
            "INSERT INTO peer_signals(timestamp, peer_id, signal_type, value, metadata, disease_id)"
            " VALUES(?,?,?,?,?,?)",
            (
                moment.isoformat(), "agent_granada_01", "contagion", 3.0,
                json.dumps({
                    "latitude": latitude, "longitude": longitude,
                    "event_type": "disease", "board_id": "La Granada",
                }),
                disease,
            ),
        )
        self.field_db.commit()

    def test_nearby_confirmation_asks_for_an_inspection_not_a_purchase(self):
        self.write_series()
        self.add_peer_signal()
        connection = self.connection()
        result = self.tick(connection)
        finding = self.investigation(result, "peer_signal_divergence")
        self.assertEqual(finding["verdict"], "material_unresolved")
        proposal = result["proposals"][0]
        self.assertEqual(proposal["kind"], "investigation:peer_signal_divergence")
        message = proposal["message"]
        self.assertIn("La Granada", message)
        self.assertIn("km", message)
        self.assertIn("no confirma res aquí", message)
        self.assertIn("inspecció dirigida", message)
        self.assertNotIn("sensor", message.lower())
        self.assertIn("No proposo comprar res", message)

    def test_a_treatment_is_not_counted_as_a_confirmed_inspection(self):
        self.write_series()
        self.add_peer_signal()
        connection = self.connection()
        occurred = (MODULE.utcnow() - dt.timedelta(hours=1)).isoformat()
        connection.execute(
            "INSERT INTO operations(event_id, field_id, disease_id, operation_type, "
            "occurred_at, payload_json, source_ref, created_at) VALUES(?,?,?,?,?,?,?,?)",
            (
                "op-treatment", "field_1", "black_rot", "treatment", occurred,
                "{}", "test", occurred,
            ),
        )
        connection.commit()
        result = self.tick(connection)
        finding = self.investigation(result, "peer_signal_divergence")
        self.assertEqual(finding["verdict"], "material_unresolved")
        self.assertIsNone(finding["findings"]["recent_local_inspection"])
        self.assertEqual(result["proposals"][0]["kind"], "investigation:peer_signal_divergence")

    def test_missing_local_model_does_not_claim_agreement(self):
        self.write_series()
        self.add_peer_signal()
        connection = self.connection()
        profile = MODULE.field_profiles(str(self.repo))[0]
        observations = [
            item for item in MODULE.latest_observations(connection, "field_1")
            if item["kind"] != "disease_state:black_rot"
        ]
        records = MODULE.run_field_investigations(
            connection, profile, str(self.repo), observations=observations,
        )
        finding = [item for item in records if item["topic"] == "peer_signal_divergence"][0]
        self.assertEqual(finding["verdict"], "not_material")
        self.assertEqual(finding["headline"]["reason"], "local_model_unavailable")
        rendered = INVESTIGATIONS.render_report("en", "Camp Nord", finding)
        self.assertIn("No local model state", rendered["message"])
        self.assertNotIn("now agree", rendered["message"])

    def test_a_distant_signal_does_not_generate_a_message(self):
        self.write_series()
        self.add_peer_signal(latitude=41.60, longitude=2.10)
        connection = self.connection()
        result = self.tick(connection)
        finding = self.investigation(result, "peer_signal_divergence")
        self.assertEqual(finding["verdict"], "not_material")
        self.assertEqual(result["proposals"], [])

    def test_a_confirmed_inspection_closes_the_peer_alert(self):
        self.write_series()
        self.add_peer_signal()
        connection = self.connection()
        opened = self.tick(connection)["proposals"][0]
        MODULE.mark_proposal_notified(connection, opened["id"])
        occurred = (MODULE.utcnow() - dt.timedelta(hours=1)).isoformat()
        connection.execute(
            """
            INSERT INTO operations(
                event_id, field_id, disease_id, operation_type, occurred_at,
                payload_json, source_ref, created_at
            ) VALUES(?,?,?,?,?,?,?,?)
            """,
            (
                "op-inspection", "field_1", "black_rot", "clean_inspection",
                occurred, "{}", "test", occurred,
            ),
        )
        connection.commit()
        closure = self.tick(connection)["proposals"][0]
        self.assertEqual(
            closure["kind"], "investigation:peer_signal_divergence:closure",
        )
        self.assertIn("inspecció confirmada posterior", closure["message"])
        self.assertEqual(
            MODULE.proposal_by_id(connection, opened["id"])["status"], "completed",
        )

    def test_clean_inspections_make_the_board_propose_fewer_alerts(self):
        self.write_series()
        connection = self.connection()
        self.tick(connection)
        now = MODULE.utcnow()
        for index in range(5):
            sent = (now - dt.timedelta(days=30 - index * 5)).isoformat()
            connection.execute(
                """
                INSERT INTO proposals(
                    field_id, kind, target, priority, title, message, rationale,
                    evidence_json, confidence, requires_confirmation, status,
                    dedupe_key, cooldown_until, notified_at, created_at, updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    "field_1", "field_check", "farmer", 90, "alert", "alert", "alert",
                    "[]", 0.9, 1, "notified", f"alert-{index}", None, sent, sent, sent,
                ),
            )
            occurred = (now - dt.timedelta(days=29 - index * 5)).isoformat()
            connection.execute(
                """
                INSERT INTO operations(
                    event_id, field_id, disease_id, operation_type, occurred_at,
                    payload_json, source_ref, created_at
                ) VALUES(?,?,?,?,?,?,?,?)
                """,
                (
                    f"op-{index}", "field_1", "powdery_mildew", "clean_inspection",
                    occurred, "{}", "test", occurred,
                ),
            )
        connection.commit()
        profile = MODULE.field_profiles(str(self.repo))[0]
        records = MODULE.run_field_investigations(connection, profile, str(self.repo))
        finding = [item for item in records if item["topic"] == "alert_calibration"][0]
        self.assertEqual(finding["verdict"], "material_unresolved")
        self.assertEqual(finding["findings"]["clean_inspections"], 5)
        candidates = MODULE.investigation_candidates(connection, profile, records)
        calibration = [
            item for item in candidates
            if item["kind"] == "investigation:alert_calibration"
        ][0]
        self.assertIn("5 inspeccions netes", calibration["message"])
        self.assertIn("pujar el llindar d'avís", calibration["message"])
        self.assertNotIn("sensor", calibration["message"].lower())

    def calibration_alerts(self, connection, delivery_status="", count=5, start=30):
        now = MODULE.utcnow()
        for index in range(count):
            sent = (now - dt.timedelta(days=start - index * 5)).isoformat()
            connection.execute(
                """
                INSERT INTO proposals(
                    field_id, kind, target, priority, title, message, rationale,
                    evidence_json, confidence, requires_confirmation, status,
                    dedupe_key, cooldown_until, notified_at, delivery_status,
                    created_at, updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    "field_1", "field_check", "farmer", 90, "alert", "alert", "alert",
                    "[]", 0.9, 1, "notified", f"calibration-alert-{delivery_status}-{index}",
                    None, sent, delivery_status, sent, sent,
                ),
            )
            occurred = (now - dt.timedelta(days=start - 1 - index * 5)).isoformat()
            connection.execute(
                """
                INSERT INTO operations(
                    event_id, field_id, disease_id, operation_type, occurred_at,
                    payload_json, source_ref, created_at
                ) VALUES(?,?,?,?,?,?,?,?)
                """,
                (
                    f"calibration-op-{delivery_status}-{index}", "field_1",
                    "powdery_mildew", "clean_inspection",
                    occurred, "{}", "test", occurred,
                ),
            )
        connection.commit()

    def test_covered_alerts_do_not_calibrate_the_threshold(self):
        self.write_series()
        connection = self.connection()
        self.calibration_alerts(connection, delivery_status="covered")
        profile = MODULE.field_profiles(str(self.repo))[0]
        records = MODULE.run_field_investigations(connection, profile, str(self.repo))
        self.assertEqual(
            [item for item in records if item["topic"] == "alert_calibration"], [],
        )

    def test_raised_threshold_is_not_reproposed_from_older_alerts(self):
        self.write_series()
        connection = self.connection()
        self.calibration_alerts(connection)
        profile = MODULE.field_profiles(str(self.repo))[0]
        records = MODULE.run_field_investigations(connection, profile, str(self.repo))
        candidates = MODULE.investigation_candidates(connection, profile, records)
        calibration = [
            item for item in candidates
            if item["kind"] == "investigation:alert_calibration"
        ][0]
        proposal = MODULE.create_proposal(connection, calibration)
        result = MODULE.mode_decision(connection, {
            **self.params(), "proposal_id": proposal["id"],
            "decision": "accepted", "option_id": "raise_alert_threshold",
            "note": "raise it",
        })
        self.assertEqual(result["status"], "success", result)
        thresholds = MODULE.field_alert_thresholds(connection, "field_1")
        self.assertTrue(thresholds["raised"])
        self.assertTrue(thresholds["updated_at"])
        rerun = MODULE.run_field_investigations(connection, profile, str(self.repo))
        self.assertEqual(
            [item for item in rerun if item["topic"] == "alert_calibration"], [],
        )

    def test_non_finite_values_and_non_object_json_columns_are_rejected(self):
        with self.assertRaises(ValueError):
            INVESTIGATIONS.json_text({"value": float("nan")})
        self.assertEqual(INVESTIGATIONS.as_float("nan"), 0.0)
        self.assertEqual(INVESTIGATIONS.as_float("inf"), 0.0)
        self.assertEqual(INVESTIGATIONS.as_float("-inf"), 0.0)
        self.assertEqual(INVESTIGATIONS.as_float(float("nan"), None), None)
        self.assertEqual(INVESTIGATIONS.as_float("2.5"), 2.5)
        self.assertEqual(INVESTIGATIONS.as_int("inf"), 0)
        self.assertEqual(INVESTIGATIONS.as_int("nan"), 0)
        self.assertEqual(INVESTIGATIONS.as_int(3.0), 3)
        finding = INVESTIGATIONS.investigation_dict({
            "headline_json": "[]",
            "findings_json": "[]",
            "limitations_json": "{}",
            "options_json": "null",
            "evidence_json": '"text"',
            "internal_actions_json": "{bad",
        })
        self.assertEqual(finding["headline"], {})
        self.assertEqual(finding["findings"], {})
        for key in ("limitations", "options", "evidence", "internal_actions"):
            self.assertEqual(finding[key], [])


class InvestigationModeTest(InvestigationTestCase):
    def test_investigate_mode_reports_method_sample_and_limits_without_notifying(self):
        self.write_series(overrides={
            self.day(30): self.ambiguous(),
            self.day(12): self.ambiguous(),
        })
        connection = self.connection()
        MODULE.mode_observe(connection, self.params(), create=False)
        result = MODULE.mode_investigate(connection, self.params())
        self.assertEqual(result["status"], "success")
        wetness = [
            item for item in result["investigations"]
            if item["topic"] == "leaf_wetness_proxy"
        ][0]
        self.assertEqual(wetness["sample_size"], SERIES_DAYS)
        self.assertIn("Compared the confirmed VitiMeteo infection index", wetness["method"])
        self.assertTrue(wetness["limitations"])
        self.assertEqual(wetness["findings"]["unresolved_days"], 2)
        self.assertNotIn("proposal", result)

    def test_self_test_reports_which_investigation_sources_exist(self):
        self.write_series()
        connection = self.connection()
        result = MODULE.mode_self_test(connection, self.params())
        sources = result["checks"]["investigation_sources"]
        self.assertTrue(sources["black_rot_daily_predictions"])
        self.assertTrue(sources["upper_bound_index"])
        self.assertFalse(sources["peer_signals"])
        self.assertIn("leaf_wetness_proxy", result["checks"]["investigation_topics"])


if __name__ == "__main__":
    unittest.main()
