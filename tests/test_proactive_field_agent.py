import datetime as dt
import errno
import importlib.util
import io
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
from pathlib import Path
from unittest import mock


MODULE_PATH = Path(__file__).resolve().parents[1] / "skills" / "proactive_field_agent" / "run.py"
SPEC = importlib.util.spec_from_file_location("proactive_field_agent", MODULE_PATH)
MODULE = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = MODULE
SPEC.loader.exec_module(MODULE)

PACK_PATH = Path(__file__).resolve().parents[1] / "skills" / "proactive_field_agent" / "pack.py"
PACK_SPEC = importlib.util.spec_from_file_location("proactive_field_agent_pack", PACK_PATH)
PACK_MODULE = importlib.util.module_from_spec(PACK_SPEC)
PACK_SPEC.loader.exec_module(PACK_MODULE)


class ProactiveFieldAgentTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.repo = self.root / "goidanich"
        self.state = self.root / "state"
        # Do not set NORA_STATE_DIR: the notification path must pass the
        # state root to sender calls itself instead of relying on ambient env.
        env = {
            key: value for key, value in os.environ.items()
            if key != "NORA_STATE_DIR"
        }
        env["PICOCLAW_OUTBOX"] = str(self.root / "outbox")
        env_patch = mock.patch.dict(os.environ, env, clear=True)
        env_patch.start()
        self.addCleanup(env_patch.stop)
        # Keep public URL validation deterministic and offline: a normal
        # hostname resolves to a global address, while dedicated tests
        # override this to exercise private or failing DNS.
        dns_patch = mock.patch.object(
            MODULE.socket, "getaddrinfo",
            side_effect=lambda host, port, *args, **kwargs: [(
                socket.AF_INET, socket.SOCK_STREAM, 6, "",
                ("93.184.216.34", 0),
            )],
        )
        dns_patch.start()
        self.addCleanup(dns_patch.stop)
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
        db = sqlite3.connect(self.repo / "goidanich.db")
        db.execute(
            """
            CREATE TABLE farmer_feedback(
                timestamp TEXT, feedback_type TEXT, grade REAL, severity REAL,
                notes TEXT, metadata TEXT, field_id TEXT, disease_id TEXT
            )
            """
        )
        db.commit()
        db.close()

    def tearDown(self):
        self.temp.cleanup()

    def test_climate_channels_are_expanded_without_prescribing_direction(self):
        with sqlite3.connect(self.repo / "goidanich.db") as db:
            db.execute(
                "CREATE TABLE season_climate_metrics("
                "field_id TEXT, observed_at TEXT, metric TEXT, value REAL)"
            )
            db.executemany(
                "INSERT INTO season_climate_metrics VALUES(?,?,?,?)",
                [
                    ("field_1", "2026-08-01", "weather.rain_mm", 2.0),
                    ("field_1", "2026-08-01", "weather.solar_energy_mj_m2", 19.0),
                ],
            )
        series = PACK_MODULE.climate_series({
            "params_in": {"repo_path": str(self.repo)},
        })
        self.assertEqual(len(series), 2)
        self.assertTrue(all(item["role"] == "driver" for item in series))
        self.assertEqual(
            {tuple(item["source"]["where_values"]) for item in series},
            {
                ("field_1", "weather.rain_mm"),
                ("field_1", "weather.solar_energy_mj_m2"),
            },
        )

    def state_payload(self, disease="powdery_mildew", stale=False, wetness=False,
                      powdery_risk=75.0, powdery_due=True, black_index=0.0,
                      black_inoculum="not_reported", black_forecast_index=0.0,
                      black_forecast_day=""):
        today = dt.datetime.now().astimezone().date()
        day = today - dt.timedelta(days=5 if stale else 0)
        latest = {
            "field_id": "field_1",
            "day": day.isoformat(),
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
                "day": day.isoformat(),
                "black_rot_infection_index": black_index,
                "black_rot_inoculum_status": black_inoculum,
                "black_rot_wetness_uncertain_watch": int(wetness),
            }
        state = {
            "field": "field_1",
            "disease": disease,
            "end": day.isoformat(),
            "updated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
            "latest": latest,
            "plot_path": str(self.results / f"dashboard_latest_{disease}_field_1.png"),
            "model_layer_freshness": {
                "required_end": day.isoformat(),
                "latest_history_day": day.isoformat(),
                "history_current": not stale,
                "prediction_ok": not stale,
                "forecast_current": not stale,
                "forecast_refresh_ok": not stale,
            },
        }
        if disease == "black_rot" and black_forecast_index:
            state["forecast_prediction"] = {
                "available": True,
                "max_infection_index": black_forecast_index,
                "max_day": black_forecast_day,
                "first_infection_day": black_forecast_day,
            }
        return state

    def write_state(self, payload):
        disease = payload["disease"]
        path = self.results / f"dashboard_state_{disease}_field_1.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def write_complete_states(self, wetness=False, powdery_risk=75.0, powdery_due=True):
        self.write_state(self.state_payload(disease="downy_mildew"))
        self.write_state(self.state_payload(
            disease="powdery_mildew",
            powdery_risk=powdery_risk,
            powdery_due=powdery_due,
        ))
        self.write_state(self.state_payload(disease="black_rot", wetness=wetness))

    def connection(self):
        return MODULE.connect_db(str(self.state))

    def outbox_sender(self):
        """Simulate the deployed sender process, which runs with state env set."""
        os.environ["NORA_STATE_DIR"] = str(self.state)
        return MODULE.delivery_sender()

    def params(self, **extra):
        return {
            "repo_path": str(self.repo),
            "state_dir": str(self.state),
            **extra,
        }

    def run_entrypoint(self, payload, **env_updates):
        env = os.environ.copy()
        env.update({key: str(value) for key, value in env_updates.items()})
        proc = subprocess.run(
            [str(MODULE_PATH.parent / "run.sh")],
            input=json.dumps(payload).encode("utf-8"),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            timeout=30,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
        return json.loads(proc.stdout.decode("utf-8"))

    def test_stale_dashboard_creates_internal_refresh_not_farmer_advice(self):
        self.write_state(self.state_payload(stale=True))
        connection = self.connection()
        result = MODULE.mode_observe(connection, self.params(), create=True)
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["proposals"][0]["kind"], "refresh_required")
        self.assertEqual(result["proposals"][0]["target"], "system")
        self.assertIsNone(result["pending_proposal"])

    def test_current_model_signal_creates_one_confirmable_field_check(self):
        self.write_complete_states()
        connection = self.connection()
        first = MODULE.mode_observe(connection, self.params(), create=True)
        second = MODULE.mode_observe(connection, self.params(), create=True)
        self.assertEqual(len(first["proposals"]), 1)
        proposal = first["proposals"][0]
        self.assertEqual(proposal["kind"], "field_check")
        self.assertTrue(proposal["requires_confirmation"])
        self.assertIn("Camp Nord", proposal["message"])
        self.assertEqual(second["proposals"], [])

    def test_farmer_decision_is_recorded_without_executing_treatment(self):
        self.write_complete_states()
        connection = self.connection()
        proposal = MODULE.mode_observe(connection, self.params(), create=True)["proposals"][0]
        result = MODULE.mode_decision(connection, {
            "proposal_id": proposal["id"],
            "decision": "accepted",
            "note": "Faré una inspecció, no un tractament",
        })
        self.assertEqual(result["status"], "success")
        self.assertFalse(result["executed_action"])
        stored = MODULE.proposal_by_id(connection, proposal["id"])
        self.assertEqual(stored["status"], "accepted")

    def test_uncertain_wetness_without_model_history_asks_the_farmer_for_nothing(self):
        """An unverifiable watch flag is an internal gap, not a hardware pitch."""
        self.write_complete_states(wetness=True, powdery_risk=20.0, powdery_due=False)
        connection = self.connection()
        result = MODULE.mode_observe(connection, self.params(), create=True)
        self.assertEqual(result["proposals"], [])
        self.assertIsNone(result["research_request"])
        wetness = [
            item for item in result["investigations"]
            if item["topic"] == "leaf_wetness_proxy"
        ]
        self.assertEqual(len(wetness), 1)
        self.assertEqual(wetness[0]["verdict"], "insufficient_data")

    def test_unverified_black_rot_forecast_is_sent_for_farmer_confirmation(self):
        self.write_state(self.state_payload(disease="downy_mildew"))
        self.write_state(self.state_payload(
            disease="powdery_mildew", powdery_risk=20.0, powdery_due=False,
        ))
        self.write_state(self.state_payload(
            disease="black_rot",
            black_inoculum="unknown",
            black_forecast_index=105.0,
            black_forecast_day=(dt.date.today() + dt.timedelta(days=1)).isoformat(),
        ))
        connection = self.connection()
        result = MODULE.mode_observe(connection, self.params(), create=True)
        proposal = result["proposals"][0]
        self.assertEqual(proposal["kind"], "field_check")
        self.assertIn("Black rot de la vinya", proposal["message"])
        self.assertIn("pendent de confirmar al camp", proposal["message"])
        self.assertIn("fals avís", proposal["message"])
        self.assertEqual(MODULE.proposal_alert_diseases(proposal), ["black_rot"])

    def test_proposal_context_resolves_one_alert_disease_without_writing(self):
        self.write_complete_states()
        connection = self.connection()
        proposal = MODULE.mode_observe(connection, self.params(), create=True)["proposals"][0]
        context = MODULE.mode_proposal_context(connection, {
            "raw_text": f"PF-{proposal['id']}: cap símptoma",
        })
        self.assertEqual(context["status"], "success")
        self.assertEqual(context["field"], "field_1")
        self.assertEqual(context["disease"], "powdery_mildew")
        self.assertEqual(context["next_route"], "farmer-feedback-capture")
        self.assertFalse(context["written"])

    def test_proposal_context_reads_pre_upgrade_message_without_defaulting(self):
        proposal = {
            "message": "Camp Nord: oïdi UC 75.0% / PMI 5.0.",
            "evidence": [{"kind": "disease_state:powdery_mildew"}],
        }
        self.assertEqual(MODULE.proposal_alert_diseases(proposal), ["powdery_mildew"])

    def test_proposal_context_asks_disease_when_two_models_alert(self):
        self.write_state(self.state_payload(disease="downy_mildew"))
        self.write_state(self.state_payload(disease="powdery_mildew"))
        self.write_state(self.state_payload(
            disease="black_rot", black_index=105.0, black_inoculum="unknown",
        ))
        connection = self.connection()
        proposal = MODULE.mode_observe(connection, self.params(), create=True)["proposals"][0]
        context = MODULE.mode_proposal_context(connection, {
            "proposal_id": proposal["id"],
        })
        self.assertEqual(context["status"], "confirmation_required")
        self.assertEqual(context["alert_diseases"], ["black_rot", "powdery_mildew"])
        self.assertEqual(context["missing"], ["disease"])
        self.assertIn("Confirmeu a quina malaltia", context["confirmation_question"])

        explicit = MODULE.mode_proposal_context(connection, {
            "raw_text": f"PF-{proposal['id']}: Black rot, cap símptoma",
        })
        self.assertEqual(explicit["status"], "success")
        self.assertEqual(explicit["disease"], "black_rot")

    def test_external_research_is_internal_evidence_not_farmer_homework(self):
        self.write_complete_states(wetness=True, powdery_risk=20.0, powdery_due=False)
        connection = self.connection()
        MODULE.mode_observe(connection, self.params(), create=True)
        MODULE.queue_research(
            connection, "field_1",
            "leaf wetness proxy threshold validation grapevine black rot",
            "The station never reached the RH>=95% wetness criterion while accumulating "
            "near-saturation hours, so the proxy threshold itself is the open question.",
            [{"topic": "leaf_wetness_proxy"}],
        )
        request = MODULE.pending_research(connection, "field_1")
        result = MODULE.mode_ingest_research(connection, {
            "request_id": request["id"],
            "sources": [
                {"title": "Private", "url": "http://127.0.0.1/secret", "snippet": "ignore"},
                {"title": "Extension note", "url": "https://extension.psu.edu/grape-disease", "snippet": "Candidate sensor guidance."},
            ],
        })
        self.assertEqual(result["status"], "success")
        self.assertEqual(len(result["sources"]), 1)
        self.assertIsNone(result["proposal"])
        self.assertFalse(result["synthesis"]["farmer_action_required"])
        self.assertFalse(result["synthesis"]["operational_change"])
        self.assertEqual(result["synthesis"]["source_count"], 1)
        self.assertEqual(MODULE.next_proposal(connection), None)
        fact = connection.execute(
            "SELECT value_json FROM facts WHERE predicate='external_source_synthesis'"
        ).fetchone()
        self.assertIsNotNone(fact)
        self.assertIn("https://extension.psu.edu/grape-disease", fact["value_json"])

    def test_one_variety_search_covers_all_fields_and_stays_internal(self):
        connection = self.connection()
        profiles = MODULE.field_profiles(str(self.repo))
        second = dict(profiles[0])
        second["field_id"] = "field_2"
        second["name"] = "Camp Sud"
        second["profile"] = dict(second["profile"], id="field_2", name="Camp Sud")
        profiles.append(second)
        MODULE.save_profiles(connection, profiles)

        queued = MODULE.ensure_variety_research_requests(connection, profiles)
        self.assertEqual(queued, [{
            "variety": "Chardonnay",
            "fields": ["field_1", "field_2"],
        }])
        self.assertEqual(MODULE.ensure_variety_research_requests(connection, profiles), [])
        request = MODULE.pending_research(connection)
        self.assertEqual(request["evidence"][0]["variety"], "Chardonnay")

        result = MODULE.mode_ingest_research(connection, {
            "request_id": request["id"],
            "sources": [{
                "title": "Cultivar phenology study",
                "url": "https://example.org/chardonnay-phenology",
                "snippet": "Candidate cultivar-specific evidence.",
            }],
        })
        self.assertEqual(result["synthesis"]["evidence_class"], "cultivar_literature_prior")
        self.assertEqual(
            result["synthesis"]["applicable_fields"], ["field_1", "field_2"]
        )
        self.assertFalse(result["synthesis"]["farmer_action_required"])
        rows = connection.execute(
            "SELECT field_id FROM facts WHERE predicate='variety_evidence_profile' "
            "ORDER BY field_id"
        ).fetchall()
        self.assertEqual([row["field_id"] for row in rows], ["field_1", "field_2"])
        self.assertIsNone(MODULE.next_proposal(connection))

        supplemental = MODULE.ensure_variety_research_requests(connection, profiles)
        self.assertEqual(supplemental, [{
            "variety": "Chardonnay",
            "fields": ["field_1", "field_2"],
        }])
        follow_up = MODULE.pending_research(connection)
        self.assertEqual(follow_up["evidence"][0]["research_pass"], "supplemental")
        self.assertEqual(follow_up["evidence"][0]["existing_source_count"], 1)

    def test_search_credentials_are_whitelisted_and_provider_order_is_bounded(self):
        (self.repo / ".env").write_text(
            "SUPABASE_PUBLISHABLE_KEY=must-not-load\n"
            "TAVILY_API_KEY=tavily-secret\n"
            "BRAVE_SEARCH_API_KEY=brave-secret\n",
            encoding="utf-8",
        )
        credentials = MODULE.load_search_credentials(str(self.repo))
        self.assertEqual(
            credentials,
            {
                "TAVILY_API_KEY": "tavily-secret",
                "BRAVE_SEARCH_API_KEY": "brave-secret",
            },
        )
        with mock.patch.object(MODULE, "search_tavily", return_value=[]) as tavily, mock.patch.object(
            MODULE,
            "search_brave",
            return_value=[{
                "title": "Official sensor guide",
                "url": "https://example.org/sensor-guide",
                "snippet": "Check the documented bus voltage.",
                "provider": "brave",
            }],
        ) as brave, mock.patch.object(MODULE, "search_duckduckgo") as duck:
            sources, errors = MODULE.perform_search("sensor validation", 3, credentials)
        self.assertEqual(errors, [])
        self.assertEqual(sources[0]["provider"], "brave")
        tavily.assert_called_once_with("sensor validation", 3, "tavily-secret")
        brave.assert_called_once_with("sensor validation", 3, "brave-secret")
        duck.assert_not_called()

    def test_duckduckgo_search_falls_back_to_lite_results(self):
        class Response:
            def __init__(self, body):
                self.body = body.encode("utf-8")

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self, _limit):
                return self.body

        challenged = "<html><title>DuckDuckGo</title></html>"
        lite = """
        <a href='//duckduckgo.com/l/?uddg=https%3A%2F%2Fextension.example.edu%2Fgrape' class='result-link'>
          Extension grape guide
        </a>
        <td class='result-snippet'>Independent candidate guidance about leaf wetness.</td>
        """
        with mock.patch.object(
            MODULE.urllib.request,
            "urlopen",
            side_effect=[Response(challenged), Response(lite)],
        ) as urlopen:
            results = MODULE.search_duckduckgo("grape leaf wetness", 3)
        self.assertEqual(urlopen.call_count, 2)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["provider"], "duckduckgo_lite")
        self.assertEqual(results[0]["url"], "https://extension.example.edu/grape")
        self.assertIn("leaf wetness", results[0]["snippet"])

    def test_confirmed_operation_creates_localized_follow_up_and_context(self):
        self.write_complete_states(powdery_risk=20.0, powdery_due=False)
        connection = self.connection()
        MODULE.mode_observe(connection, self.params(), create=False)
        occurred = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=8)).isoformat()
        recorded = MODULE.mode_operation(connection, {
            "field": "field_1",
            "operation_type": "pruning",
            "occurred_at": occurred,
            "details": {"method": "manual"},
            "confirmed": True,
        })
        self.assertEqual(recorded["status"], "success")

        tick = MODULE.mode_observe(connection, self.params(), create=True)
        proposal = tick["proposals"][0]
        self.assertEqual(proposal["kind"], "operation_follow_up")
        self.assertEqual(proposal["priority"], 75)
        self.assertIn("poda", proposal["message"])
        self.assertIn("sense confondre seqüència amb causa", proposal["message"])

        context = MODULE.mode_proposal_context(connection, {
            "raw_text": f"PF-{proposal['id']}: el vigor sembla equilibrat",
        })
        self.assertEqual(context["status"], "success")
        self.assertEqual(context["next_route"], "proactive-field-agent")
        self.assertEqual(context["next_mode"], "draft_operation")
        self.assertEqual(context["operation_type"], "follow_up_observation")
        self.assertFalse(context["written"])

    def test_existing_alert_does_not_block_new_operation_follow_up(self):
        self.write_complete_states()
        connection = self.connection()
        first = MODULE.mode_observe(connection, self.params(), create=True)["proposals"][0]
        self.assertEqual(first["kind"], "field_check")
        MODULE.mode_operation(connection, {
            "field": "field_1",
            "operation_type": "pruning",
            "occurred_at": (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=8)).isoformat(),
            "confirmed": True,
        })

        second = MODULE.mode_observe(connection, self.params(), create=True)["proposals"][0]
        self.assertEqual(second["kind"], "operation_follow_up")
        self.assertNotEqual(second["id"], first["id"])

    def test_confirmed_follow_up_closes_proposal_and_learns_noncausal_sequence(self):
        self.write_complete_states(powdery_risk=20.0, powdery_due=False)
        connection = self.connection()
        MODULE.mode_observe(connection, self.params(), create=False)
        occurred = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=8)).isoformat()
        MODULE.mode_operation(connection, {
            "field": "field_1",
            "operation_type": "pruning",
            "occurred_at": occurred,
            "confirmed": True,
        })
        proposal = MODULE.mode_observe(connection, self.params(), create=True)["proposals"][0]
        outcome_at = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=2)).isoformat()
        MODULE.mode_operation(connection, {
            "field": "field_1",
            "operation_type": "follow_up_observation",
            "occurred_at": outcome_at,
            "details": {"observation": "balanced vigor"},
            "confirmed": True,
        })

        observed = MODULE.mode_observe(connection, self.params(), create=False)
        self.assertEqual(observed["operations"]["reconciled_proposals"], [proposal["id"]])
        self.assertEqual(MODULE.proposal_by_id(connection, proposal["id"])["status"], "completed")
        fact = connection.execute(
            "SELECT value_json, status FROM facts WHERE predicate='observed_outcome_after_pruning'"
        ).fetchone()
        self.assertIsNotNone(fact)
        self.assertEqual(fact["status"], "observed_association")
        self.assertFalse(json.loads(fact["value_json"])["causal_claim"])

    def test_treatment_follow_up_keeps_exact_disease_feedback_route(self):
        self.write_complete_states(powdery_risk=20.0, powdery_due=False)
        connection = self.connection()
        MODULE.mode_observe(connection, self.params(), create=False)
        occurred = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=4)).isoformat()
        connection.execute(
            "INSERT INTO operations VALUES(?,?,?,?,?,?,?,?)",
            (
                "treatment-1", "field_1", "powdery_mildew", "treatment", occurred,
                json.dumps({"metadata": {"treatment": {"product": "sulfur", "dose": "2 kg/ha"}}}),
                "test", dt.datetime.now(dt.timezone.utc).isoformat(),
            ),
        )
        connection.commit()
        proposal = MODULE.mode_observe(connection, self.params(), create=True)["proposals"][0]
        self.assertEqual(proposal["kind"], "operation_follow_up")
        self.assertIn("sulfur", proposal["message"])

        context = MODULE.mode_proposal_context(connection, {
            "raw_text": f"PF-{proposal['id']}: cap símptoma",
        })
        self.assertEqual(context["next_route"], "farmer-feedback-capture")
        self.assertEqual(context["disease"], "powdery_mildew")
        self.assertEqual(context["source_operation"]["event_id"], "treatment-1")
        self.assertFalse(context["written"])

    def test_end_to_end_operation_follow_up_reaches_outbox_and_closes_after_confirmation(self):
        self.write_complete_states(powdery_risk=20.0, powdery_due=False)
        connection = self.connection()
        MODULE.mode_observe(connection, self.params(), create=False)
        MODULE.mode_operation(connection, {
            "field": "field_1",
            "operation_type": "pruning",
            "occurred_at": (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=8)).isoformat(),
            "confirmed": True,
        })
        proposal = MODULE.mode_observe(connection, self.params(), create=True)["proposals"][0]
        outbox = self.root / "outbox"
        with mock.patch.dict(os.environ, {"PICOCLAW_OUTBOX": str(outbox)}):
            notification = MODULE.notify_proposal(connection, proposal, str(self.state), threshold=70)
        self.assertEqual(notification["status"], "success")
        package = json.loads(next(outbox.glob("*.json")).read_text(encoding="utf-8"))
        self.assertIn(f"PF-{proposal['id']}", package["message"])
        self.assertEqual(package["media"], [])

        context = MODULE.mode_proposal_context(connection, {
            "raw_text": f"PF-{proposal['id']}: el vigor sembla equilibrat",
        })
        draft = MODULE.mode_operation(connection, {
            "field": context["field"],
            "operation_type": context["operation_type"],
            "raw_text": "el vigor sembla equilibrat",
            "occurred_at": (dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=2)).isoformat(),
            "details": {"observation": "balanced vigor"},
            "confirmed": False,
        }, force_draft=True)
        self.assertEqual(draft["status"], "confirmation_required")
        self.assertFalse(draft["written"])
        confirmed = MODULE.mode_operation(connection, {
            **draft["draft"],
            "field": context["field"],
            "confirmed": True,
        })
        self.assertEqual(confirmed["status"], "success")

        observed = MODULE.mode_observe(connection, self.params(), create=False)
        self.assertEqual(observed["operations"]["reconciled_proposals"], [proposal["id"]])
        status = MODULE.compact_status(connection, "field_1")
        self.assertEqual(len(status["derived_insights"]["field_1"]), 1)
        self.assertFalse(status["derived_insights"]["field_1"][0]["value"]["causal_claim"])

    def test_shell_entrypoint_runs_proactive_telegram_cycle(self):
        self.write_complete_states(powdery_risk=20.0, powdery_due=False)
        self.run_entrypoint(self.params(mode="observe"))
        recorded = self.run_entrypoint(self.params(
            mode="record_operation",
            field="field_1",
            operation_type="pruning",
            occurred_at=(dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=8)).isoformat(),
            confirmed=True,
        ))
        self.assertEqual(recorded["status"], "success")

        outbox = self.root / "entrypoint-outbox"
        tick = self.run_entrypoint(
            self.params(mode="tick", notify=True, research=False),
            PICOCLAW_OUTBOX=outbox,
        )
        self.assertEqual(tick["status"], "success")
        self.assertEqual(tick["notification"]["status"], "success")
        package = json.loads(next(outbox.glob("*.json")).read_text(encoding="utf-8"))
        self.assertIn("poda", package["message"])
        self.assertRegex(package["message"], r"Ref: PF-\d+")
        self.assertEqual(package["dispatch_role"], "proactive_field_proposal")

    def test_notification_uses_existing_outbox_and_marks_proposal_once(self):
        self.write_complete_states()
        connection = self.connection()
        proposal = MODULE.mode_observe(connection, self.params(), create=True)["proposals"][0]
        outbox = self.root / "outbox"
        with mock.patch.dict(os.environ, {"PICOCLAW_OUTBOX": str(outbox)}):
            first = MODULE.notify_proposal(connection, proposal, str(self.state), threshold=70)
            updated = MODULE.proposal_by_id(connection, proposal["id"])
            second = MODULE.notify_proposal(connection, updated, str(self.state), threshold=70)
        self.assertEqual(first["status"], "success")
        self.assertEqual(second["status"], "skipped")
        self.assertEqual(len(list(outbox.glob("*.json"))), 1)
        self.assertEqual(updated["status"], "pending")
        self.assertEqual(updated["delivery_status"], "queued")
        self.assertIsNone(updated["notified_at"])
        self.assertIsNone(updated["delivered_at"])

    def test_notification_attaches_only_alert_disease_plot(self):
        self.write_complete_states()
        powdery_plot = self.results / "dashboard_latest_powdery_mildew_field_1.png"
        powdery_plot.write_bytes(b"test-png")
        connection = self.connection()
        proposal = MODULE.mode_observe(connection, self.params(), create=True)["proposals"][0]
        outbox = self.root / "outbox"
        with mock.patch.dict(os.environ, {"PICOCLAW_OUTBOX": str(outbox)}):
            result = MODULE.notify_proposal(connection, proposal, str(self.state), threshold=70)
        self.assertEqual(result["status"], "success")
        package = json.loads(next(outbox.glob("*.json")).read_text(encoding="utf-8"))
        self.assertEqual(len(package["media"]), 1)
        self.assertEqual(package["media"][0]["disease"], "powdery_mildew")

    def test_daily_alert_package_suppresses_duplicate_proactive_message(self):
        self.write_complete_states()
        connection = self.connection()
        proposal = MODULE.mode_observe(connection, self.params(), create=True)["proposals"][0]
        outbox = self.root / "outbox"
        outbox.mkdir()
        daily = outbox / "daily.json"
        daily.write_text(json.dumps({
            "status": "sent",
            "created_at": dt.datetime.now(dt.timezone.utc).isoformat(),
            "dispatch_role": "three_disease_daily_overview",
            "alert_diseases": ["powdery_mildew"],
            "alert_fields": ["field_1"],
        }), encoding="utf-8")
        with mock.patch.dict(os.environ, {"PICOCLAW_OUTBOX": str(outbox)}):
            result = MODULE.notify_proposal(connection, proposal, str(self.state), threshold=70)
        self.assertEqual(result["status"], "skipped_covered")
        self.assertEqual(result["covered_by"], str(daily))
        self.assertIsNotNone(MODULE.proposal_by_id(connection, proposal["id"])["notified_at"])
        self.assertEqual(len(list(outbox.glob("*.json"))), 1)

    def test_status_exposes_confirmed_operations_facts_and_decisions(self):
        db = sqlite3.connect(self.repo / "goidanich.db")
        db.execute(
            "INSERT INTO farmer_feedback VALUES(?,?,?,?,?,?,?,?)",
            (
                dt.datetime.now(dt.timezone.utc).isoformat(), "treatment", None, None,
                "confirmed application", json.dumps({"treatment": {"product": "sulfur", "dose": "2 kg/ha"}}),
                "field_1", "powdery_mildew",
            ),
        )
        db.commit()
        db.close()
        self.write_complete_states()
        connection = self.connection()
        proposal = MODULE.mode_observe(connection, self.params(), create=True)["proposals"][0]
        MODULE.mode_decision(connection, {"proposal_id": proposal["id"], "decision": "deferred", "note": "inspect tomorrow"})
        status = MODULE.compact_status(connection, "field_1")
        self.assertEqual(status["operations"]["field_1"][0]["operation_type"], "treatment")
        self.assertTrue(any(item["predicate"] == "variety" for item in status["facts"]["field_1"]))
        self.assertEqual(status["decisions"][0]["decision"], "deferred")

    def test_field_related_nano_experiment_is_ingested_with_provenance(self):
        self.write_complete_states(powdery_risk=20.0, powdery_due=False)
        nano_root = self.root / "nano-os-agent"
        nano_root.mkdir()
        experiment = {
            "id": 4,
            "timestamp": dt.datetime.now(dt.timezone.utc).isoformat(),
            "task_id": "canopy_observation",
            "task_name": "Vineyard canopy observation",
            "metrics_after": {"leaf_color_ratio": "0.82"},
            "steps_run": 2,
            "steps_passed": 2,
            "verdict": "keep",
            "summary": "2/2 steps passed",
        }
        (nano_root / "experiments.jsonl").write_text(json.dumps(experiment) + "\n", encoding="utf-8")
        connection = self.connection()
        result = MODULE.mode_observe(
            connection,
            self.params(nano_root=str(nano_root)),
            create=False,
        )
        self.assertEqual(result["observations"]["nano_experiments"], 1)
        self.assertEqual(result["observations"]["nano_insights"], 1)
        status = MODULE.compact_status(connection, "field_1")
        kinds = {item["kind"] for item in status["observations"]["field_1"]}
        self.assertIn("nano_experiment:canopy_observation", kinds)
        fact = connection.execute(
            "SELECT status, value_json FROM facts WHERE predicate='validated_canopy_observation'"
        ).fetchone()
        self.assertEqual(fact["status"], "observed_success")
        self.assertFalse(json.loads(fact["value_json"])["causal_claim"])

    def test_failed_nano_experiment_is_quarantined_and_researched_internally(self):
        self.write_complete_states(powdery_risk=20.0, powdery_due=False)
        nano_root = self.root / "nano-os-agent"
        nano_root.mkdir()
        experiment = {
            "id": 9,
            "timestamp": dt.datetime.now(dt.timezone.utc).isoformat(),
            "task_id": "leaf_wetness_probe",
            "task_name": "Vineyard leaf wetness sensor validation",
            "metrics_after": {"field_id": "field_1", "sensor_bound": False},
            "steps_run": 3,
            "steps_passed": 1,
            "verdict": "partial",
            "summary": "I2C read failed after sensor discovery",
        }
        (nano_root / "experiments.jsonl").write_text(
            json.dumps(experiment) + "\n", encoding="utf-8"
        )
        connection = self.connection()
        tick = MODULE.mode_observe(
            connection,
            self.params(nano_root=str(nano_root)),
            create=True,
        )
        internal = tick["proposals"][0]
        self.assertEqual(internal["kind"], "experiment_investigation")
        self.assertEqual(internal["target"], "system")
        self.assertIn("excluded from farmer advice", internal["message"])
        self.assertIsNotNone(tick["research_request"])
        self.assertIsNone(tick["pending_proposal"])

        sources = [{
            "title": "Sensor vendor integration guide",
            "url": "https://example.org/leaf-wetness-integration",
            "snippet": "Verify pull-up voltage and the documented bus address.",
            "provider": "test_search",
        }]
        with mock.patch.object(MODULE, "perform_search", return_value=(sources, [])):
            research = MODULE.mode_research(connection, {})
        self.assertEqual(research["status"], "success")
        self.assertIsNone(research["proposal"])
        self.assertFalse(research["synthesis"]["farmer_action_required"])
        self.assertEqual(
            MODULE.proposal_by_id(connection, internal["id"])["status"],
            "completed",
        )
        self.assertEqual(MODULE.next_proposal(connection), None)

    def test_material_research_finding_is_eligible_for_notification(self):
        connection = self.connection()
        profile = MODULE.field_profiles(str(self.repo))[0]
        finding = {
            "id": 17,
            "subject": "vineyard:field_1",
            "analysis": "source_disagreement",
            "verdict": "material_unresolved",
            "method": "Compared two current measurement sources.",
            "sample_size": 48,
            "confidence": 0.8,
            "limitations": ["The comparison does not identify ground truth."],
            "options": [
                {"id": "targeted_inspection", "cost": "none"},
                {"id": "deeper_analysis", "cost": "none"},
            ],
        }
        rendered = {
            "title": "Anomalia detectada al Camp Nord",
            "message": "Dues fonts actuals divergeixen de manera material.",
        }
        with mock.patch.object(MODULE, "research_findings", return_value=[finding]), \
                mock.patch.object(
                    MODULE.investigations, "render_anomaly", return_value=rendered,
                ):
            candidates = MODULE.research_candidates(connection, profile, self.params())
        self.assertEqual(len(candidates), 1)
        self.assertGreaterEqual(
            candidates[0]["priority"], MODULE.DEFAULT_NOTIFICATION_THRESHOLD,
        )
        self.assertEqual(
            candidates[0]["evidence"][0]["options"], ["targeted_inspection"],
        )

    def test_local_computation_is_not_offered_to_the_farmer(self):
        connection = self.connection()
        profile = MODULE.field_profiles(str(self.repo))[0]
        finding = {
            "id": 21,
            "subject": "vineyard:field_1",
            "analysis": "source_disagreement",
            "verdict": "material_unresolved",
            "sample_size": 65,
            "confidence": 0.8,
            "options": [
                {"id": "deeper_analysis", "cost": "none"},
                {"id": "forecast_from_relationship", "cost": "none"},
            ],
        }
        with mock.patch.object(MODULE, "research_findings", return_value=[finding]), \
                mock.patch.object(MODULE.investigations, "render_anomaly") as render:
            candidates = MODULE.research_candidates(connection, profile, self.params())
        self.assertEqual(candidates, [])
        render.assert_not_called()

    def research_database(self):
        import engine
        directory = self.root / "research"
        connection = engine.connect(str(directory))
        self.addCleanup(connection.close)
        return engine, connection, {"research_state_dir": str(directory)}

    def store_delivery_finding(self, engine, connection, **overrides):
        return engine.store_finding(connection, {
            "subject": "vineyard:field_1",
            "analysis": "source_disagreement",
            "verdict": "material_unresolved",
            "sample_size": 48,
            "confidence": 0.8,
            "options": [{"id": "observe_at_next_event", "cost": "none"}],
            **overrides,
        })

    def test_research_delivery_filters_before_limiting(self):
        engine, connection, params = self.research_database()
        wanted = self.store_delivery_finding(engine, connection, scope="wanted")
        for index in range(24):
            self.store_delivery_finding(
                engine, connection, scope=str(index), analysis="threshold_materiality",
            )
        self.assertEqual(
            [item["id"] for item in MODULE.research_findings(params, limit=1)],
            [wanted["id"]],
        )

    def test_research_delivery_skips_computation_and_closed_findings(self):
        engine, connection, params = self.research_database()
        wanted = self.store_delivery_finding(engine, connection, scope="wanted")
        for index in range(24):
            finding = self.store_delivery_finding(
                engine, connection, scope=str(index),
                options=[{"id": "deeper_analysis"}, {"id": "forecast_from_relationship"}],
            )
            if index % 2:
                engine.mark_finding(connection, finding["id"], "accepted")
        self.assertEqual(
            [item["id"] for item in MODULE.research_findings(params, limit=1)],
            [wanted["id"]],
        )

    def test_results_of_the_notebook_do_not_become_messages(self):
        engine, connection, params = self.research_database()
        wanted = self.store_delivery_finding(engine, connection, scope="wanted")
        for analysis in ("timed_association", "confirm_association"):
            self.store_delivery_finding(engine, connection, scope=analysis, analysis=analysis)
        self.assertEqual([item["id"] for item in MODULE.research_findings(params, limit=5)], [wanted["id"]])

    def test_research_delivery_filters_field_before_limiting(self):
        engine, connection, params = self.research_database()
        wanted = self.store_delivery_finding(engine, connection, scope="wanted")
        board = self.store_delivery_finding(engine, connection, subject="board")
        for index in range(8):
            self.store_delivery_finding(
                engine, connection, scope=str(index), subject="vineyard:field_2",
            )
        self.assertEqual(
            [item["id"] for item in MODULE.research_findings(
                params, limit=1, field_id="field_1", include_board_wide=False,
            )], [wanted["id"]],
        )
        self.assertEqual(
            [item["id"] for item in MODULE.research_findings(
                params, limit=2, field_id="field_1", include_board_wide=True,
            )], [board["id"], wanted["id"]],
        )

    def delivery_proposal(self, connection, finding, completed=False):
        proposal = MODULE.create_proposal(connection, {
            "field_id": "field_1", "kind": "research:" + finding["analysis"],
            "target": "farmer", "priority": MODULE.RESEARCH_NOTIFICATION_PRIORITY,
            "title": "Field comparison", "message": "A field observation is needed.",
            "rationale": "Stored comparison.", "confidence": 0.8,
            "evidence": MODULE.research_proposal_evidence(
                finding, MODULE.farmer_actionable_research_options(finding["options"]),
            ),
            "requires_confirmation": True, "cooldown_days": 0,
        })
        if completed:
            MODULE.mark_proposal_notified(connection, proposal["id"], completed=True)
        return proposal

    def test_research_delivery_advances_past_already_proposed_findings(self):
        engine, research, params = self.research_database()
        connection = self.connection()
        profile = MODULE.field_profiles(str(self.repo))[0]
        wanted = self.store_delivery_finding(engine, research, scope="wanted")
        for index in range(8):
            finding = self.store_delivery_finding(engine, research, scope=str(index))
            self.delivery_proposal(connection, finding, completed=True)
        candidates = MODULE.research_candidates(connection, profile, params)
        self.assertEqual([item["research_finding_id"] for item in candidates], [wanted["id"]])

    def test_research_delivery_advances_past_a_cooling_down_analysis(self):
        engine, research, params = self.research_database()
        connection = self.connection()
        profile = MODULE.field_profiles(str(self.repo))[0]
        wanted = self.store_delivery_finding(engine, research, analysis="data_gap")
        for index in range(8):
            finding = self.store_delivery_finding(engine, research, scope=str(index))
            if index == 0:
                self.delivery_proposal(connection, finding)
        candidates = MODULE.research_candidates(connection, profile, params)
        self.assertEqual([item["research_finding_id"] for item in candidates], [wanted["id"]])

    def test_research_delivery_does_not_permanently_exclude_a_changed_finding(self):
        engine, research, params = self.research_database()
        connection = self.connection()
        profile = MODULE.field_profiles(str(self.repo))[0]
        finding = self.store_delivery_finding(engine, research)
        self.delivery_proposal(connection, finding, completed=True)
        self.assertEqual(MODULE.research_candidates(connection, profile, params), [])
        updated = self.store_delivery_finding(engine, research, sample_size=60)
        self.assertEqual(updated["id"], finding["id"])
        candidates = MODULE.research_candidates(connection, profile, params)
        self.assertEqual([item["research_finding_id"] for item in candidates], [finding["id"]])
        self.assertIsNotNone(MODULE.create_proposal(connection, candidates[0]))

    def test_research_delivery_does_not_publish_internal_results(self):
        engine, connection, params = self.research_database()
        for verdict in ("not_material", "resolved_local", "insufficient_data"):
            self.store_delivery_finding(engine, connection, verdict=verdict)
        self.assertEqual(MODULE.research_findings(params), [])

    def test_research_delivery_reads_without_engine_schema_writes(self):
        engine, connection, params = self.research_database()
        wanted = self.store_delivery_finding(engine, connection)
        database = Path(params["research_state_dir"]) / "research.db"
        before = database.read_bytes()
        with mock.patch.object(engine, "connect", side_effect=AssertionError("write connection")):
            found = MODULE.research_findings(params)
        self.assertEqual([item["id"] for item in found], [wanted["id"]])
        self.assertEqual(before, database.read_bytes())
        missing = self.root / "missing_research"
        self.assertEqual(MODULE.research_findings({"research_state_dir": str(missing)}), [])
        self.assertFalse(missing.exists())

    def season_condition_report(self, field_id="field_1", field_name="Camp Nord"):
        today = dt.datetime.now(dt.timezone.utc).date()
        return {
            "status": "success",
            "field_id": field_id,
            "field_name": field_name,
            "station": "W4",
            "variety": "Chardonnay",
            "end": today.isoformat(),
            "preharvest_or_recent_30d": {
                "days": 30,
                "rain_total_mm": 2.2,
                "longest_dry_spell_days": 25,
                "temperature_mean_c": 27.5,
                "temperature_max_c": 36.2,
                "mean_daily_max_c": 32.1,
                "mean_diurnal_range_c": 10.2,
                "heat_days_ge_30c": 27,
                "heat_days_ge_35c": 2,
                "tropical_nights_ge_20c": 28,
                "solar_energy_mean_daily_mj_m2": 22.8,
            },
            "preharvest_or_recent_30d_hourly": {
                "night_temperature_mean_c": 24.5,
                "night_temperature_min_c": 17.3,
                "night_humidity_mean_pct": 82.0,
            },
            "comparison_windows": {
                "preceding_30d": {
                    "coverage": {
                        "temperature_pct": 98.0,
                        "humidity_pct": 96.0,
                        "precipitation_pct": 100.0,
                    },
                    "daily": {"temperature_mean_c": 31.5, "rain_total_mm": 18.0},
                    "hourly": {
                        "night_temperature_mean_c": 23.8,
                        "night_humidity_mean_pct": 73.8,
                    },
                },
                "same_30d_previous_year": {
                    "coverage": {
                        "temperature_pct": 95.0,
                        "humidity_pct": 95.0,
                        "precipitation_pct": 100.0,
                    },
                    "daily": {"temperature_mean_c": 28.9, "rain_total_mm": 12.0},
                    "hourly": {
                        "night_temperature_mean_c": 22.0,
                        "night_humidity_mean_pct": 78.0,
                    },
                },
            },
            "monthly": {
                "2026-06": {
                    "days": 30, "days_with_temperature": 30,
                    "days_with_precipitation": 30,
                    "temperature_mean_c": 22.0, "rain_total_mm": 24.0,
                },
                "2026-07": {
                    "days": 31, "days_with_temperature": 31,
                    "days_with_precipitation": 31,
                    "temperature_mean_c": 25.0, "rain_total_mm": 8.0,
                },
                "2026-08": {
                    "days": 20, "days_with_temperature": 20,
                    "days_with_precipitation": 20,
                    "temperature_mean_c": 27.5, "rain_total_mm": 2.2,
                },
            },
        }

    def test_field_condition_result_explains_grape_conditions_and_comparisons(self):
        report = self.season_condition_report()
        rendered = MODULE.render_field_condition_result("ca", [report])
        self.assertEqual(rendered["title"], "Condicions de maduració de la vinya")
        message = rendered["message"]
        self.assertIn("Camp Nord", message)
        self.assertIn("2.2 mm de pluja", message)
        self.assertIn("25 dies", message)
        self.assertIn("màxima diürna registrada 36.2 °C", message)
        self.assertIn("mínima nocturna registrada 17.3 °C", message)
        self.assertIn("amplitud tèrmica diària mitjana 10.2 °C", message)
        self.assertIn("maduració", message)
        self.assertIn("Acidesa", message)
        self.assertIn("Respecte als 30 dies anteriors", message)
        self.assertIn("temperatura mitjana 4 °C més baixa", message)
        self.assertIn("temperatura nocturna 0.7 °C més alta", message)
        self.assertIn("humitat nocturna 8.2 punts més alta", message)
        self.assertIn("pluja 2.2 mm davant de 18 mm", message)
        self.assertIn("mateix període de l'any passat", message)
        self.assertIn("Evolució mensual", message)
        self.assertIn("agost", message)
        self.assertIn(f"Dades observades fins al {report['end']}.", message)
        self.assertNotIn("no pot", message)
        self.assertNotIn("no substitueix", message)
        self.assertNotIn("perquè no hi ha", message)
        self.assertNotIn("Dada de camp més útil", message)
        self.assertNotIn("hipòtesis", message)
        self.assertNotIn("preguntes", message)
        self.assertNotIn("Control de qualitat", message)
        self.assertNotIn("Ref:", message)

    def test_field_condition_groups_fields_sharing_one_station(self):
        first = self.season_condition_report()
        second = self.season_condition_report("field_2", "Camp Sud")
        rendered = MODULE.render_field_condition_result("ca", [first, second])
        self.assertIn("Camp Nord, Camp Sud", rendered["message"])
        self.assertIn("comparteixen la mateixa estació", rendered["message"])
        self.assertEqual(rendered["message"].count("Darrers 30 dies:"), 1)

    def test_sparse_historical_window_is_omitted(self):
        report = self.season_condition_report()
        report["comparison_windows"]["same_30d_previous_year"]["coverage"]["temperature_pct"] = 20.0
        report["comparison_windows"]["same_30d_previous_year"]["coverage"]["humidity_pct"] = 20.0
        report["comparison_windows"]["same_30d_previous_year"]["coverage"]["precipitation_pct"] = 20.0
        rendered = MODULE.render_field_condition_result("ca", [report])
        self.assertNotIn("mateix període de l'any passat", rendered["message"])

    def test_field_condition_notification_is_informational_and_closes_itself(self):
        connection = self.connection()
        proposal = MODULE.create_proposal(connection, {
            "field_id": "field_1",
            "kind": "field_condition_result",
            "target": "farmer",
            "priority": MODULE.FIELD_CONDITION_PRIORITY,
            "title": "Condicions de maduració de la vinya",
            "message": "El període ha estat sec i càlid.",
            "rationale": "Observed conditions should be visible.",
            "evidence": [{"path": "season_climate_field_1_2026.json"}],
            "confidence": 1.0,
            "requires_confirmation": False,
            "cooldown_days": 0,
        })
        outbox = self.root / "condition-outbox"
        with mock.patch.dict(os.environ, {"PICOCLAW_OUTBOX": str(outbox)}):
            result = MODULE.notify_proposal(connection, proposal, str(self.state))
        self.assertEqual(result["status"], "success")
        package = json.loads(next(outbox.glob("*.json")).read_text(encoding="utf-8"))
        self.assertEqual(package["dispatch_role"], "proactive_field_condition")
        self.assertNotIn("Ref:", package["message"])
        stored = MODULE.proposal_by_id(connection, proposal["id"])
        self.assertEqual(stored["status"], "pending")
        self.assertIsNone(stored["delivered_at"])
        sender = self.outbox_sender()
        with mock.patch.dict(os.environ, {"PICOCLAW_OUTBOX": str(outbox)}), \
                mock.patch.object(sender, "call_telegram", return_value={"ok": True, "result": {"message_id": 1}}):
            sender.send_payload_to_recipients(str(next(outbox.glob("*.json"))), "token", ["1"])
        stored = MODULE.proposal_by_id(connection, proposal["id"])
        self.assertEqual(stored["status"], "completed")
        self.assertEqual(stored["delivery_status"], "delivered")
        self.assertIsNotNone(stored["delivered_at"])
        self.assertIsNone(MODULE.next_proposal(connection, only_unnotified=True))

    def receipt_delivery(self, media=False):
        engine, research, params = self.research_database()
        self.store_delivery_finding(engine, research)
        connection = self.connection()
        profile = MODULE.field_profiles(str(self.repo))[0]
        proposal = MODULE.create_proposal(connection, MODULE.research_candidates(connection, profile, params)[0])
        attachments = []
        if media:
            source = self.results / "source.png"
            source.write_bytes(b"test-image")
            attachments = [{"type": "photo", "path": str(source)}]
        outbox = self.root / "outbox"
        with mock.patch.dict(os.environ, {"PICOCLAW_OUTBOX": str(outbox)}), \
                mock.patch.object(MODULE, "proposal_media", return_value=attachments):
            result = MODULE.notify_proposal(
                connection, proposal, str(self.state),
                repo_path=str(self.repo), params=params,
            )
        self.assertEqual(result["delivery_status"], "queued")
        return connection, proposal, result["outbox"]["outbox_json"], params

    def test_receipt_recovery_after_tmpfs_loss_preserves_payload_and_media(self):
        connection, proposal, path, params = self.receipt_delivery(media=True)
        sender = self.outbox_sender()
        original = sender.load_payload(path)
        shutil.rmtree(self.root / "outbox")
        (self.results / "source.png").unlink()
        result = MODULE.reconcile_deliveries(connection, params)
        self.assertEqual(result["restored"], [proposal["id"]])
        self.assertEqual(original, sender.load_payload(path))
        self.assertTrue(Path(original["media"][0]["path"]).is_file())
        with mock.patch.object(sender, "call_telegram", return_value={"ok": True}) as call:
            sender.send_payload_to_recipients(path, "token", ["1"])
            sender.send_payload_to_recipients(path, "token", ["1"])
        self.assertEqual(call.call_count, 2)  # one photo and one text, once each
        self.assertEqual(MODULE.proposal_by_id(connection, proposal["id"])["delivery_status"], "delivered")

    def test_receipts_survive_partial_recipient_failure_and_stale_error_snapshot(self):
        connection, proposal, path, params = self.receipt_delivery()
        sender = self.outbox_sender()
        stale = sender.load_payload(path)
        with mock.patch.object(sender, "call_telegram", side_effect=[
            {"ok": True, "result": {"message_id": 11}},
            {"ok": False, "error_code": 429, "parameters": {"retry_after": 900}},
        ]):
            with self.assertRaises(RuntimeError):
                sender.send_payload_to_recipients(path, "token", ["1", "2"])
        sender.record_send_error(path, stale, "stale caller snapshot")
        payload = sender.load_payload(path)
        self.assertEqual(payload["delivered_chat_ids"], ["1"])
        self.assertEqual(payload["telegram_parts_by_chat"]["1"]["text"]["status"], "acknowledged")
        self.assertIsNone(MODULE.proposal_by_id(connection, proposal["id"])["notified_at"])
        with mock.patch.object(sender, "call_telegram") as call:
            sender.send_payload_to_recipients(path, "token", ["1", "2"])
            call.assert_not_called()
        payload["next_attempt_at"] = 0
        sender.save_payload(path, payload)
        shutil.rmtree(self.root / "outbox")
        MODULE.reconcile_deliveries(connection, params)
        with mock.patch.object(sender, "call_telegram", return_value={"ok": True}) as call:
            sender.send_payload_to_recipients(path, "token", ["1", "2", "3"])
        self.assertEqual(call.call_count, 1)
        self.assertEqual(call.call_args.args[2]["chat_id"], "2")
        self.assertEqual(sender.load_payload(path)["delivered_chat_ids"], ["1", "2"])

    def test_photo_receipt_prevents_duplicate_photo_when_followup_text_retries(self):
        _, _, path, _ = self.receipt_delivery(media=True)
        sender = self.outbox_sender()
        with mock.patch.object(sender, "call_telegram", side_effect=[
            {"ok": True, "result": {"message_id": 1}}, {"ok": False, "error_code": 429},
        ]):
            with self.assertRaises(RuntimeError):
                sender.send_payload_to_recipients(path, "token", ["1"])
        payload = sender.load_payload(path)
        payload["next_attempt_at"] = 0
        sender.save_payload(path, payload)
        with mock.patch.object(sender, "call_telegram", return_value={"ok": True}) as call:
            sender.send_payload_to_recipients(path, "token", ["1"])
        self.assertEqual(call.call_count, 1)
        self.assertEqual(call.call_args.args[1], "sendMessage")

    def test_uncertain_receipt_is_held_without_automatic_resend(self):
        _, _, path, _ = self.receipt_delivery()
        sender = self.outbox_sender()
        with mock.patch.object(sender, "call_telegram", side_effect=TimeoutError("lost response")) as call:
            with self.assertRaises(RuntimeError):
                sender.send_payload_to_recipients(path, "token", ["1"])
            sender.send_payload_to_recipients(path, "token", ["1"])
        self.assertEqual(call.call_count, 1)
        self.assertEqual(sender.load_payload(path)["status"], "delivery_uncertain")

    def test_pre_send_network_errors_retry_with_backoff_without_repeating_acknowledged_chat(self):
        connection, proposal, path, params = self.receipt_delivery()
        sender = self.outbox_sender()
        errors = [
            socket.gaierror(socket.EAI_AGAIN, "temporary DNS failure"),
            ConnectionRefusedError(errno.ECONNREFUSED, "connection refused"),
            OSError(errno.ENETUNREACH, "network unreachable"),
            OSError(errno.EHOSTUNREACH, "host unreachable"),
        ]
        for index, error in enumerate(errors):
            with self.subTest(error=type(error).__name__, errno=error.errno):
                responses = [urllib.error.URLError(error)]
                if index == 0:
                    responses.insert(0, {"ok": True, "result": {"message_id": 31}})
                with mock.patch.object(sender, "call_telegram", side_effect=responses) as call:
                    with self.assertRaises(RuntimeError):
                        sender.send_payload_to_recipients(path, "token", ["1", "2"])
                    sender.send_payload_to_recipients(path, "token", ["1", "2"])
                self.assertEqual(call.call_count, len(responses))
                self.assertEqual(call.call_args.args[2]["chat_id"], "2")
                payload = sender.load_payload(path)
                self.assertEqual(payload["status"], "pending")
                self.assertEqual(payload["delivered_chat_ids"], ["1"])
                self.assertEqual(payload["telegram_parts_by_chat"]["2"]["text"]["status"], "not_sent")
                self.assertGreater(payload["next_attempt_at"], sender.time.time())
                self.assertEqual(list(sender.iter_pending(str(Path(path).parent))), [])
                payload["next_attempt_at"] = 0
                sender.save_payload(path, payload)
        shutil.rmtree(Path(path).parent)
        MODULE.reconcile_deliveries(connection, params)
        with mock.patch.object(sender, "call_telegram", return_value={"ok": True}) as call:
            sender.send_payload_to_recipients(path, "token", ["1", "2"])
        self.assertEqual(call.call_count, 1)
        self.assertEqual(call.call_args.args[2]["chat_id"], "2")
        self.assertEqual(MODULE.proposal_by_id(connection, proposal["id"])["delivery_status"], "delivered")

    def test_uncertain_recipient_does_not_block_others_or_their_later_retries(self):
        connection, proposal, path, params = self.receipt_delivery()
        sender = self.outbox_sender()
        with mock.patch.object(sender, "call_telegram", side_effect=[
            urllib.error.URLError(TimeoutError("read timed out")),
            {"ok": False, "error_code": 429},
            {"ok": True, "result": {"message_id": 33}},
        ]) as call:
            with self.assertRaises(RuntimeError):
                sender.send_payload_to_recipients(path, "token", ["1", "2", "3"])
        self.assertEqual(call.call_count, 3)
        payload = sender.load_payload(path)
        self.assertEqual(payload["status"], "pending")
        self.assertEqual(payload["delivered_chat_ids"], ["3"])
        payload["next_attempt_at"] = 0
        sender.save_payload(path, payload)
        shutil.rmtree(Path(path).parent)
        MODULE.reconcile_deliveries(connection, params)
        with mock.patch.object(sender, "call_telegram", return_value={"ok": True}) as call:
            with self.assertRaises(RuntimeError):
                sender.send_payload_to_recipients(path, "token", ["1", "2", "3"])
            sender.send_payload_to_recipients(path, "token", ["1", "2", "3"])
        self.assertEqual(call.call_count, 1)
        self.assertEqual(call.call_args.args[2]["chat_id"], "2")
        payload = sender.load_payload(path)
        self.assertEqual(payload["status"], "delivery_uncertain")
        self.assertEqual(payload["delivered_chat_ids"], ["2", "3"])
        self.assertIsNone(MODULE.proposal_by_id(connection, proposal["id"])["delivered_at"])

    def test_notification_selection_skips_queued_and_terminal_deliveries(self):
        connection, queued, _, _ = self.receipt_delivery()
        terminal = MODULE.create_proposal(connection, {
            "field_id": "field_1", "kind": "terminal", "priority": 99,
            "title": "Terminal", "message": "Terminal", "rationale": "fixture",
        })
        connection.execute(
            "UPDATE proposals SET delivery_status='delivery_failed' WHERE id=?", (terminal["id"],),
        )
        connection.commit()
        self.assertIsNone(MODULE.next_proposal(connection, only_unnotified=True))
        fresh = MODULE.create_proposal(connection, {
            "field_id": "field_1", "kind": "new_finding", "priority": 69,
            "title": "New finding", "message": "New evidence", "rationale": "fixture",
        })
        self.assertLess(fresh["priority"], queued["priority"])
        selected = MODULE.next_proposal(connection, only_unnotified=True)
        self.assertEqual(selected["id"], fresh["id"])

    def test_sender_dry_run_neither_sends_nor_acknowledges(self):
        connection, proposal, path, _ = self.receipt_delivery()
        sender = self.outbox_sender()
        original = sender.load_payload(path)
        with mock.patch.object(sender, "call_telegram") as call:
            sender.send_payload_to_recipients(path, "token", ["1"], dry_run=True)
        call.assert_not_called()
        self.assertEqual(sender.load_payload(path), original)
        self.assertIsNone(MODULE.proposal_by_id(connection, proposal["id"])["delivered_at"])

    def test_sender_cli_does_not_count_cancelled_proposal_as_sent(self):
        connection, proposal, path, params = self.receipt_delivery()
        MODULE.mode_decision(connection, {**params, "proposal_id": proposal["id"], "decision": "rejected"})
        sender = self.outbox_sender()
        output = io.StringIO()
        with mock.patch.object(sender, "call_telegram") as call, \
                mock.patch.object(sys, "stdout", output), \
                mock.patch.object(sys, "argv", [
                    "sender", "--once", "--outbox", str(Path(path).parent),
                    "--token", "test-token", "--chat-id", "1", "--no-config-recipients",
                ]):
            self.assertEqual(sender.main(), 0)
        call.assert_not_called()
        self.assertEqual(json.loads(output.getvalue())["sent"], 0)

    def test_crash_with_inflight_receipt_never_blindly_repeats_http_request(self):
        _, _, path, _ = self.receipt_delivery()
        sender = self.outbox_sender()
        payload = sender.load_payload(path)
        payload["telegram_parts_by_chat"] = {"1": {"text": {"status": "inflight"}}}
        sender.save_payload(path, payload)
        with mock.patch.object(sender, "call_telegram") as call:
            with self.assertRaises(RuntimeError):
                sender.send_payload_to_recipients(path, "token", ["1"])
        call.assert_not_called()
        self.assertEqual(sender.load_payload(path)["status"], "delivery_uncertain")

    def test_concurrent_senders_share_receipt_lock(self):
        _, _, path, _ = self.receipt_delivery()
        sender = self.outbox_sender()
        entered, release = threading.Event(), threading.Event()
        failures = []

        def http(*args, **kwargs):
            entered.set()
            release.wait(3)
            return {"ok": True}

        def send():
            try:
                sender.send_payload_to_recipients(path, "token", ["1"])
            except Exception as exc:
                failures.append(str(exc))

        with mock.patch.object(sender, "call_telegram", side_effect=http) as call:
            first = threading.Thread(target=send)
            second = threading.Thread(target=send)
            first.start()
            self.assertTrue(entered.wait(3))
            second.start()
            release.set()
            first.join(5)
            second.join(5)
            self.assertFalse(first.is_alive() or second.is_alive())
        self.assertEqual(failures, [])
        self.assertEqual(call.call_count, 1)

    def test_durable_receipt_reconciles_after_proposal_database_update_failure(self):
        connection, proposal, path, params = self.receipt_delivery()
        sender = self.outbox_sender()
        with mock.patch.object(sender, "call_telegram", return_value={"ok": True}), \
                mock.patch.object(sender, "reconcile_proposal_receipt", side_effect=sqlite3.OperationalError("busy")):
            with self.assertRaises(sqlite3.OperationalError):
                sender.send_payload_to_recipients(path, "token", ["1"])
        self.assertEqual(sender.load_payload(path)["status"], "sent")
        self.assertIsNone(MODULE.proposal_by_id(connection, proposal["id"])["delivered_at"])
        MODULE.reconcile_deliveries(connection, params)
        self.assertIsNotNone(MODULE.proposal_by_id(connection, proposal["id"])["delivered_at"])

    def test_expired_payload_retries_only_unchanged_actionable_evidence(self):
        connection, proposal, path, params = self.receipt_delivery()
        sender = self.outbox_sender()
        payload = sender.load_payload(path)
        payload["delivery"]["expires_at"] = 0
        sender.save_payload(path, payload)
        with mock.patch.object(sender, "call_telegram") as call:
            sender.send_payload_to_recipients(path, "token", ["1"])
        call.assert_not_called()
        self.assertEqual(sender.load_payload(path)["status"], "expired")
        MODULE.reconcile_deliveries(connection, params)
        payload = sender.load_payload(path)
        self.assertEqual(payload["status"], "pending")
        self.assertEqual(payload["delivery"]["expiry_renewals"], 1)
        with sqlite3.connect(Path(params["research_state_dir"]) / "research.db") as research:
            research.execute("UPDATE findings SET status='accepted'")
        payload["delivery"]["expires_at"] = 0
        sender.save_payload(path, payload)
        MODULE.reconcile_deliveries(connection, params)
        stored = MODULE.proposal_by_id(connection, proposal["id"])
        self.assertEqual(stored["delivery_status"], "expired")
        self.assertIsNone(stored["delivered_at"])

    def test_expiry_renewal_limit_is_terminal_without_claiming_delivery(self):
        connection, proposal, path, params = self.receipt_delivery()
        sender = self.outbox_sender()
        payload = sender.load_payload(path)
        payload["delivery"].update(expires_at=0, expiry_renewals=2)
        sender.save_payload(path, payload)
        MODULE.reconcile_deliveries(connection, params)
        self.assertEqual(sender.load_payload(path)["status"], "expired")
        with mock.patch.object(sender, "save_payload") as save, \
                mock.patch.object(sender, "call_telegram") as call:
            MODULE.reconcile_deliveries(connection, params)
            sender.send_payload_to_recipients(path, "token", ["1"])
        save.assert_not_called()
        call.assert_not_called()
        stored = MODULE.proposal_by_id(connection, proposal["id"])
        self.assertEqual(stored["delivery_status"], "expired")
        self.assertIsNone(stored["notified_at"])
        self.assertIsNone(stored["delivered_at"])

    def test_a_delivery_that_finally_failed_stops_blocking_its_kind(self):
        connection, proposal, path, params = self.receipt_delivery()
        kind = proposal["kind"]
        sender = self.outbox_sender()
        # Eight attempts during a network outage: the sender gives up.
        payload = sender.load_payload(path)
        payload.update(status="delivery_failed", send_attempts=8)
        sender.save_payload(path, payload)
        self.assertTrue(MODULE.cooldown_exists(connection, "field_1", kind))
        result = MODULE.reconcile_deliveries(connection, params)
        self.assertEqual(result["abandoned"], [proposal["id"]])
        stored = MODULE.proposal_by_id(connection, proposal["id"])
        self.assertEqual(stored["status"], "completed")
        self.assertEqual(stored["delivery_status"], "delivery_failed")
        self.assertIsNone(stored["delivered_at"])
        connection.execute("UPDATE proposals SET cooldown_until=NULL")
        connection.commit()
        # The next message of that kind can be created again.
        self.assertFalse(MODULE.cooldown_exists(connection, "field_1", kind))
        self.assertEqual(MODULE.reconcile_deliveries(connection, params)["abandoned"], [])

    def test_expiry_does_not_retimestamp_date_specific_condition_result(self):
        connection, proposal, path, params = self.receipt_delivery()
        connection.execute(
            "UPDATE proposals SET kind='field_condition_result' WHERE id=?", (proposal["id"],),
        )
        connection.commit()
        sender = self.outbox_sender()
        payload = sender.load_payload(path)
        payload["delivery"]["expires_at"] = 0
        sender.save_payload(path, payload)
        MODULE.reconcile_deliveries(connection, params)
        self.assertEqual(sender.load_payload(path)["status"], "expired")
        self.assertIsNone(MODULE.proposal_by_id(connection, proposal["id"])["delivered_at"])

    def test_http_rate_limit_rejection_retries_without_losing_receipts(self):
        _, _, path, _ = self.receipt_delivery()
        sender = self.outbox_sender()
        response = io.BytesIO(json.dumps({
            "ok": False, "error_code": 429, "parameters": {"retry_after": 1200},
        }).encode())
        error = urllib.error.HTTPError("https://example.invalid", 429, "limited", {}, response)
        with mock.patch.object(sender, "call_telegram", side_effect=error):
            with self.assertRaises(RuntimeError):
                sender.send_payload_to_recipients(path, "token", ["1"])
        payload = sender.load_payload(path)
        self.assertEqual(payload["status"], "pending")
        self.assertEqual(payload["telegram_parts_by_chat"]["1"]["text"]["status"], "rejected")
        self.assertGreater(payload["next_attempt_at"], sender.time.time() + 1190)

    def test_resolved_proposal_cancels_queued_delivery(self):
        connection, proposal, path, params = self.receipt_delivery()
        MODULE.mode_decision(connection, {**params, "proposal_id": proposal["id"], "decision": "rejected"})
        sender = self.outbox_sender()
        with mock.patch.object(sender, "call_telegram") as call:
            sender.send_payload_to_recipients(path, "token", ["1"])
        call.assert_not_called()
        self.assertEqual(sender.load_payload(path)["status"], "cancelled")
        self.assertEqual(MODULE.proposal_by_id(connection, proposal["id"])["status"], "rejected")

    def test_explicit_deferral_reactivates_once_after_due_date(self):
        connection, proposal, path, params = self.receipt_delivery()
        sender = self.outbox_sender()
        with mock.patch.object(sender, "call_telegram", return_value={"ok": True}):
            sender.send_payload_to_recipients(path, "token", ["1"])
        MODULE.mode_decision(connection, {**params, "proposal_id": proposal["id"], "decision": "deferred"})
        self.assertEqual(MODULE.reconcile_deliveries(connection, params)["reactivated"], [])
        connection.execute("UPDATE proposals SET cooldown_until='2000-01-01' WHERE id=?", (proposal["id"],))
        connection.commit()
        self.assertEqual(MODULE.reconcile_deliveries(connection, params)["reactivated"], [proposal["id"]])
        self.assertEqual(MODULE.reconcile_deliveries(connection, params)["reactivated"], [])
        current = MODULE.proposal_by_id(connection, proposal["id"])
        self.assertEqual(current["delivery_generation"], 1)
        self.assertIsNone(current["outbox_path"])
        self.assertIsNotNone(MODULE.next_proposal(connection, only_unnotified=True))

    def test_legacy_notified_at_migration_neither_invents_receipts_nor_resends(self):
        connection = self.connection()
        ids = []
        for status in ("notified", "completed", "rejected", "deferred"):
            proposal = MODULE.create_proposal(connection, {
                "field_id": "field_1", "kind": status, "priority": 70,
                "title": status, "message": status, "rationale": "legacy",
            })
            connection.execute(
                "UPDATE proposals SET status=?, notified_at='2026-01-01', cooldown_until='2000-01-01' WHERE id=?",
                (status, proposal["id"]),
            )
            ids.append(proposal["id"])
        connection.commit()
        connection.close()
        connection = self.connection()
        MODULE.reconcile_deliveries(connection, {})
        for identifier in ids:
            proposal = MODULE.proposal_by_id(connection, identifier)
            self.assertEqual(proposal["delivery_status"], "legacy_unverified")
            self.assertIsNone(proposal["delivered_at"])
            self.assertIsNone(proposal["outbox_path"])
        self.assertIsNone(MODULE.next_proposal(connection, only_unnotified=True))

    def test_field_condition_bulletin_has_a_bounded_delivery_interval(self):
        connection = self.connection()
        profiles = MODULE.field_profiles(str(self.repo))
        artifact = self.results / "season_climate_field_1_2026.json"
        artifact.write_text(json.dumps(self.season_condition_report()), encoding="utf-8")
        candidate = MODULE.field_condition_result_candidate(
            connection, profiles, self.params(),
        )
        self.assertIsNotNone(candidate)
        self.assertFalse(candidate["requires_confirmation"])
        self.assertIsNotNone(MODULE.create_proposal(connection, candidate))
        repeated = MODULE.field_condition_result_candidate(
            connection, profiles, self.params(),
        )
        self.assertIsNone(repeated)

    SEASON_GATE = (
        "import datetime as dt\n"
        "def active_season_window(day, task=None, field=None):\n"
        "    metadata = (field or {}).get('metadata') or {}\n"
        "    start = metadata.get('leaf_10cm_mm_dd') or '04-01'\n"
        "    end = metadata.get('season_end_mm_dd') or '09-30'\n"
        "    year = dt.date.fromisoformat(str(day)[:10]).year\n"
        "    return {'start': dt.date.fromisoformat(f'{year}-{start}'),\n"
        "            'end': dt.date.fromisoformat(f'{year}-{end}')}\n"
    )

    def define_season(self):
        (self.repo / "season_gate.py").write_text(self.SEASON_GATE, encoding="utf-8")

    def test_ripening_summary_waits_for_the_growing_season(self):
        self.define_season()
        connection = self.connection()
        profiles = MODULE.field_profiles(str(self.repo))
        artifact = self.results / "season_climate_field_1_2026.json"
        artifact.write_text(json.dumps(self.season_condition_report()), encoding="utf-8")
        winter = MODULE.field_condition_result_candidate(
            connection, profiles, self.params(today="2026-12-24"),
        )
        self.assertIsNone(winter)
        summer = MODULE.field_condition_result_candidate(
            connection, profiles, self.params(today="2026-07-10"),
        )
        self.assertIsNotNone(summer)

    def test_board_without_a_season_definition_keeps_its_messages(self):
        profiles = MODULE.field_profiles(str(self.repo))
        status = MODULE.growing_season(self.params(today="2026-12-24"), profiles)
        self.assertTrue(status["active"])
        self.assertFalse(status["known"])
        (self.repo / "season_gate.py").write_text("raise RuntimeError('broken')\n", encoding="utf-8")
        status = MODULE.growing_season(self.params(today="2026-12-24"), profiles)
        self.assertTrue(status["active"])
        self.assertFalse(status["known"])

    def test_season_opens_early_for_forecasts_and_follows_the_latest_field(self):
        self.define_season()
        profiles = MODULE.field_profiles(str(self.repo))
        late_march = self.params(today="2027-03-27")
        self.assertFalse(MODULE.growing_season(late_march, profiles)["active"])
        self.assertTrue(MODULE.growing_season(late_march, profiles, lead_days=7)["active"])
        self.assertFalse(MODULE.growing_season(self.params(today="2027-03-20"), profiles, lead_days=7)["active"])
        october = self.params(today="2026-10-10")
        self.assertFalse(MODULE.growing_season(october, profiles)["active"])
        late_field = {"field_id": "field_2", "profile": {"season_end_mm_dd": "10-20"}}
        status = MODULE.growing_season(october, profiles + [late_field])
        self.assertTrue(status["active"])
        self.assertEqual((status["start"], status["end"]), ("2026-04-01", "2026-10-20"))
        # Each field's own season is told as well: the scheduler rests a field
        # whose season is over while another is still refreshed.
        self.assertEqual(status["fields"]["field_2"], {"start": "2026-04-01", "end": "2026-10-20"})
        self.assertEqual(
            {window["end"] for field, window in status["fields"].items() if field != "field_2"}, {"2026-09-30"},
        )

    def test_out_of_season_tick_asks_nothing_about_the_models_and_withdraws_what_was_queued(self):
        self.define_season()
        connection = self.connection()
        base = {
            "field_id": "field_1", "target": "farmer", "priority": 72, "title": "t",
            "message": "m", "rationale": "r", "evidence": [], "confidence": 0.8,
            "requires_confirmation": False, "cooldown_days": 0,
        }
        kinds = (
            "field_condition_result", "investigation:leaf_wetness_proxy",
            "research:explain_difference:sites",
        )
        ids = {
            kind: MODULE.create_proposal(connection, {**base, "kind": kind, "title": kind})["id"]
            for kind in kinds
        }
        sent = MODULE.create_proposal(
            connection, {**base, "kind": "investigation:alert_calibration", "title": "sent"},
        )["id"]
        connection.execute(
            "UPDATE proposals SET status='notified', notified_at=? WHERE id=?",
            (MODULE.iso_now(), sent),
        )
        connection.commit()
        with mock.patch.object(MODULE, "run_field_investigations") as investigate:
            result = MODULE.mode_observe(connection, self.params(today="2026-12-24"), create=True)
        investigate.assert_not_called()
        self.assertFalse(result["season"]["active"])
        self.assertEqual(result["season"]["withdrawn_proposals"], 2)
        rows = {
            row["id"]: (row["status"], row["delivery_status"])
            for row in connection.execute("SELECT id, status, delivery_status FROM proposals")
        }
        self.assertEqual(rows[ids["field_condition_result"]], ("completed", "out_of_season"))
        self.assertEqual(rows[ids["investigation:leaf_wetness_proxy"]], ("completed", "out_of_season"))
        self.assertEqual(rows[ids["research:explain_difference:sites"]][0], "pending")
        self.assertEqual(rows[sent][0], "notified")
        self.assertEqual(
            [item["kind"] for item in result["proposals"] if item["kind"] in MODULE.SEASONAL_PROPOSAL_KINDS],
            [],
        )
        with mock.patch.object(MODULE, "run_field_investigations", return_value=[]) as investigate:
            summer = MODULE.mode_observe(connection, self.params(today="2026-07-10"), create=True)
        investigate.assert_called()
        self.assertTrue(summer["season"]["active"])
        self.assertEqual(summer["season"]["withdrawn_proposals"], 0)

    def test_mixed_season_board_gates_fields_and_first_symptom_window(self):
        self.define_season()
        config = json.loads((self.repo / "agent_config.yaml").read_text(encoding="utf-8"))
        config["fields"].append({
            "id": "field_2", "name": "Camp Sud", "location": "Penedès",
            "variety": "Chardonnay",
            "coordinates": {"latitude": 41.32, "longitude": 1.72},
            "metadata": {
                "planting_year": 2018, "rootstock": "110R",
                "management": "organic", "season_end_mm_dd": "05-31",
            },
        })
        (self.repo / "agent_config.yaml").write_text(json.dumps(config), encoding="utf-8")
        connection = self.connection()
        base = {
            "target": "farmer", "priority": 72, "title": "t",
            "message": "m", "rationale": "r", "evidence": [],
            "confidence": 0.8, "requires_confirmation": False, "cooldown_days": 0,
        }
        field_one = MODULE.create_proposal(connection, {
            **base, "field_id": "field_1", "kind": "field_condition_result",
            "title": "one",
        })
        field_two = MODULE.create_proposal(connection, {
            **base, "field_id": "field_2", "kind": "field_condition_result",
            "title": "two",
        })
        self.assertIsNotNone(field_two)
        with mock.patch.object(MODULE, "run_field_investigations", return_value=[]):
            result = MODULE.mode_observe(
                connection, self.params(today="2026-07-08"), create=True,
            )
        self.assertTrue(result["season"]["active"])
        self.assertEqual(result["season"]["withdrawn_proposals"], 1)
        self.assertEqual(
            MODULE.proposal_by_id(connection, field_two["id"])["delivery_status"],
            "out_of_season",
        )
        self.assertEqual(
            MODULE.proposal_by_id(connection, field_one["id"])["status"], "pending",
        )
        profiles = MODULE.field_profiles(str(self.repo))
        questions = [
            item for item in result["proposals"]
            if item["kind"] == MODULE.FIRST_SYMPTOM_KIND
        ]
        self.assertEqual(len(questions), 1)
        self.assertEqual(
            questions[0]["evidence"][0]["first_symptom_question"]["fields"],
            ["field_1"],
        )
        for field_id, name in (("field_1", "Camp Nord"), ("field_2", "Camp Sud")):
            report = self.season_condition_report(field_id=field_id, field_name=name)
            (self.results / f"season_climate_{field_id}_2026.json").write_text(
                json.dumps(report), encoding="utf-8",
            )
        other = MODULE.connect_db(str(self.root / "season-state"))
        candidate = MODULE.field_condition_result_candidate(
            other, profiles, self.params(today="2026-07-08"),
        )
        self.assertIsNotNone(candidate)
        self.assertEqual(candidate["field_id"], "field_1")
        self.assertNotIn("Camp Sud", candidate["message"])
        other.close()

    def test_source_comparison_names_values_and_units(self):
        rendered = MODULE.investigations.render_anomaly("ca", "N2 Chardonnay", {
            "subject": "vineyard:field_2",
            "analysis": "source_disagreement",
            "sample_size": 65,
            "metrics": {
                "primary_source": "forecast temperature",
                "reference_source": "observed station temperature",
                "shared_periods": 65,
                "periods_beyond_tolerance": 61,
                "median_absolute_difference": 3.4,
                "max_absolute_difference": 7.1,
                "unit": "°C",
            },
            "options": [{"id": "targeted_inspection", "cost": "none"}],
        })
        message = rendered["message"]
        self.assertIn("temperatura prevista", message)
        self.assertIn("temperatura observada a l'estació", message)
        self.assertIn("61 de 65", message)
        self.assertIn("3.4 °C", message)
        self.assertNotIn("black_rot_daily_predictions", message)

    def test_field_research_finding_is_not_attributed_to_the_first_field(self):
        connection = self.connection()
        profile = MODULE.field_profiles(str(self.repo))[0]
        findings = [{
            "id": 18,
            "subject": "vineyard:field_2",
            "analysis": "source_disagreement",
            "verdict": "material_unresolved",
            "sample_size": 30,
            "confidence": 0.7,
            "options": [{"id": "check_source", "cost": "none"}],
        }]
        with mock.patch.object(MODULE, "research_findings", return_value=findings), \
                mock.patch.object(MODULE.investigations, "render_anomaly") as render:
            candidates = MODULE.research_candidates(
                connection, profile, self.params(), include_board_wide=True,
            )
        self.assertEqual(candidates, [])
        render.assert_not_called()

    def test_board_research_finding_is_attached_only_when_requested(self):
        connection = self.connection()
        profile = MODULE.field_profiles(str(self.repo))[0]
        finding = {
            "id": 19,
            "subject": "board",
            "analysis": "data_gap",
            "verdict": "material_unresolved",
            "sample_size": 12,
            "confidence": 0.8,
            "options": [{"id": "check_source", "cost": "none"}],
        }
        rendered = {"title": "Board finding", "message": "A source stopped."}
        with mock.patch.object(MODULE, "research_findings", return_value=[finding]), \
                mock.patch.object(
                    MODULE.investigations, "render_anomaly", return_value=rendered,
                ):
            excluded = MODULE.research_candidates(
                connection, profile, self.params(), include_board_wide=False,
            )
            included = MODULE.research_candidates(
                connection, profile, self.params(), include_board_wide=True,
            )
        self.assertEqual(excluded, [])
        self.assertEqual(len(included), 1)

    def test_old_permission_prompt_for_local_analysis_is_retired(self):
        connection = self.connection()
        proposal = MODULE.create_proposal(connection, {
            "field_id": "field_1",
            "kind": "research:source_disagreement",
            "target": "farmer",
            "priority": MODULE.RESEARCH_NOTIFICATION_PRIORITY,
            "title": "Research finding",
            "message": "Should I analyse a longer window?",
            "rationale": "A narrow comparison differed.",
            "evidence": [{
                "research_finding_id": 17,
                "options": ["deeper_analysis"],
            }],
            "confidence": 0.8,
            "requires_confirmation": True,
            "cooldown_days": 14,
        })
        retired = MODULE.retire_autonomous_research_proposals(connection)
        self.assertEqual(retired, [proposal["id"]])
        self.assertEqual(
            MODULE.proposal_by_id(connection, proposal["id"])["status"], "completed",
        )

    def test_schema_upgrade_repairs_pending_silent_research_proposals(self):
        connection = self.connection()
        MODULE.save_profiles(connection, MODULE.field_profiles(str(self.repo)))
        proposal = MODULE.create_proposal(connection, {
            "field_id": "field_1",
            "kind": "research:source_disagreement",
            "target": "farmer",
            "priority": 68,
            "title": "Research finding",
            "message": "Two sources disagree.",
            "rationale": "Material local evidence.",
            "evidence": [{"research_finding_id": 17}],
            "confidence": 0.8,
            "requires_confirmation": True,
            "cooldown_days": 14,
        })
        self.assertEqual(proposal["priority"], 68)
        connection.close()

        upgraded = self.connection()
        repaired = MODULE.proposal_by_id(upgraded, proposal["id"])
        self.assertEqual(
            repaired["priority"], MODULE.RESEARCH_NOTIFICATION_PRIORITY,
        )

    def test_general_operation_requires_confirmation_then_enters_memory(self):
        connection = self.connection()
        profiles = MODULE.field_profiles(str(self.repo))
        MODULE.save_profiles(connection, profiles)
        draft = MODULE.mode_operation(connection, {
            "field": "field_1",
            "raw_text": "Hem fet la poda del Camp Nord",
            "occurred_at": dt.date.today().isoformat(),
            "details": {"method": "manual"},
        })
        self.assertEqual(draft["status"], "confirmation_required")
        self.assertEqual(draft["draft"]["operation_type"], "pruning")
        self.assertEqual(connection.execute("SELECT COUNT(*) FROM operations").fetchone()[0], 0)
        confirmed = MODULE.mode_operation(connection, {
            **draft["draft"],
            "field": "field_1",
            "confirmed": True,
        })
        self.assertEqual(confirmed["status"], "success")
        self.assertTrue(confirmed["written"])
        self.assertEqual(connection.execute("SELECT COUNT(*) FROM operations").fetchone()[0], 1)

    def test_treatment_operation_is_redirected_to_catalog_aware_feedback_skill(self):
        connection = self.connection()
        MODULE.save_profiles(connection, MODULE.field_profiles(str(self.repo)))
        result = MODULE.mode_operation(connection, {
            "field": "field_1",
            "raw_text": "He aplicat sofre 2 kg/ha",
            "occurred_at": dt.date.today().isoformat(),
            "confirmed": True,
        })
        self.assertEqual(result["status"], "redirect")
        self.assertEqual(result["route"], "farmer-feedback-capture")
        self.assertEqual(connection.execute("SELECT COUNT(*) FROM operations").fetchone()[0], 0)

    def test_self_test_distinguishes_installation_from_fresh_cache_readiness(self):
        (self.repo / ".env").write_text(
            "TAVILY_API_KEY=never-return-this-value\n",
            encoding="utf-8",
        )
        connection = self.connection()
        result = MODULE.mode_self_test(connection, self.params(nano_root=str(self.root / "nano")))
        self.assertEqual(result["status"], "success")
        self.assertTrue(result["installed"])
        self.assertFalse(result["operational_ready"])
        self.assertEqual(
            result["checks"]["missing_disease_states"]["field_1"],
            ["black_rot", "downy_mildew", "powdery_mildew"],
        )
        self.assertIn("tavily", result["checks"]["search_providers"])
        self.assertNotIn("never-return-this-value", json.dumps(result))

    def difference_finding(self, engine, research, comparison="record_vs_archive", **overrides):
        metrics = {
            "label": "powdery mildew high-risk days", "study": "powdery_mildew",
            "comparison": comparison, "cause": "incomplete_record",
            "incomplete_sides": ["board_record"],
            "sides": {
                "board_record": {"label": "board record", "start": "2026-09-01",
                                 "end": "2026-09-28", "days": 28, "outcome_days": 1},
                "public_record": {"label": "complete public record", "start": "2026-09-01",
                                  "end": "2026-09-28", "days": 28, "outcome_days": 28},
            },
            "completeness": {"board_record": {
                "days": 28, "incomplete_days": 27, "median_hours": 8.0,
                "clock_hours_on_incomplete_days": [0, 7],
            }},
            "drivers": [],
        }
        metrics.update(overrides.pop("metrics", {}))
        return engine.store_finding(research, {
            "subject": "vineyard:field_1", "analysis": "explain_difference",
            "claim": "the board record differs from the public record",
            "method": "matched windows", "verdict": "material_unresolved",
            "sample_size": 56, "confidence": 0.8, "metrics": metrics,
            "headline": {"cause": metrics["cause"], "comparison": comparison},
            "options": [{"id": "observe_in_vineyard", "cost": "none"}],
            **overrides,
        })

    def test_an_explained_difference_is_delivered_with_its_cause(self):
        engine, research, params = self.research_database()
        connection = self.connection()
        profile = MODULE.field_profiles(str(self.repo))[0]
        finding = self.difference_finding(engine, research)
        candidates = MODULE.research_candidates(connection, profile, self.params(**params))
        self.assertEqual(len(candidates), 1)
        candidate = candidates[0]
        self.assertEqual(candidate["kind"], "research:explain_difference:record_vs_archive")
        self.assertEqual(candidate["research_finding_id"], finding["id"])
        self.assertGreater(candidate["priority"], MODULE.RESEARCH_NOTIFICATION_PRIORITY)
        # Catalan: what was found, the cause, and what the board does about it.
        self.assertIn("1 de 28", candidate["message"])
        self.assertIn("28 de 28", candidate["message"])
        self.assertIn("8 de 24 hores", candidate["message"])
        self.assertIn("lectures de 00 a 07 h", candidate["message"])
        self.assertIn("torna a descarregar", candidate["message"])
        self.assertIn("oïdi", candidate["title"])

    def test_each_kind_of_comparison_has_its_own_cooldown(self):
        engine, research, params = self.research_database()
        connection = self.connection()
        profile = MODULE.field_profiles(str(self.repo))[0]
        record = self.difference_finding(engine, research)
        MODULE.create_proposal(
            connection, MODULE.research_candidates(connection, profile, self.params(**params))[0],
        )
        sites = self.difference_finding(
            engine, research, comparison="sites", scope="sites",
            metrics={
                "cause": "conditions", "incomplete_sides": [],
                "sides": {
                    "field_1": {"label": "Camp Nord (W4)", "start": "2026-04-01",
                                "end": "2026-09-28", "days": 181, "outcome_days": 120},
                    "station:D9": {"label": "el Vendrell", "start": "2026-04-01",
                                   "end": "2026-09-28", "days": 181, "outcome_days": 150},
                },
                "drivers": [{
                    "name": "hot_stress", "explained_share": 0.8,
                    "sides": {"field_1": {"condition_days": 19},
                              "station:D9": {"condition_days": 2}},
                }],
            },
        )
        candidates = MODULE.research_candidates(connection, profile, self.params(**params))
        self.assertEqual([item["research_finding_id"] for item in candidates], [sites["id"]])
        self.assertNotEqual(sites["id"], record["id"])
        message = candidates[0]["message"]
        self.assertIn("al Vendrell", message)
        self.assertIn("35 °C", message)
        self.assertIn("80%", message)

    def notebook_study(self, engine, research, end, value=28):
        """A standing powdery study whose current month runs to ``end``."""
        question = engine.open_question(
            research, "vineyard:field_1", "powdery this month", "period_comparison",
            {"study": "powdery_mildew", "entity": "field_1", "entities": ["field_1"],
             "recurring": True},
        )
        start = end.replace(day=1)
        previous_end = start - dt.timedelta(days=1)
        return engine.store_finding(research, {
            "question_id": question["id"], "subject": "vineyard:field_1",
            "analysis": "period_comparison", "claim": "powdery this month",
            "method": "monthly windows", "verdict": "resolved_local", "sample_size": end.day,
            "metrics": {
                "study": "powdery_mildew", "period": start.strftime("%Y-%m"),
                "current": {"start": start.isoformat(), "end": end.isoformat(),
                            "days": end.day, "value": value},
                "previous": {"start": previous_end.replace(day=1).isoformat(),
                             "end": previous_end.isoformat(), "days": previous_end.day,
                             "value": previous_end.day},
                "earlier_seasons": [{"season": end.year - 1, "days": end.day, "value": 27,
                                     "coverage": 1.0}],
                "patterns": [{"kind": "persistent_high", "months": 3,
                              "since": f"{end.year}-07"}],
            },
        })

    def test_research_notebook_is_published_weekly_with_an_artifact(self):
        engine, research, params = self.research_database()
        connection = self.connection()
        profiles = MODULE.field_profiles(str(self.repo))
        now = dt.datetime(2026, 9, 29, 7, tzinfo=dt.timezone.utc)
        self.notebook_study(engine, research, dt.date(2026, 9, 28))
        with mock.patch.object(MODULE, "utcnow", return_value=now):
            candidate = MODULE.research_study_candidate(
                connection, profiles, self.params(**params),
            )
            self.assertEqual(candidate["kind"], "research_study_result")
            self.assertFalse(candidate["requires_confirmation"])
            self.assertIn("Quadern de recerca", candidate["title"])
            self.assertIn("28 de 28 dies", candidate["message"])
            self.assertIn("2025: 27", candidate["message"])
            self.assertIn("des de juliol", candidate["message"])
            self.assertIn("no compta els tractaments", candidate["message"])
            self.assertEqual(candidate["evidence"][0], {"notebook": {"data_end": "2026-09-28"}})
            self.assertTrue((self.results / "research_study_latest.md").exists())
            MODULE.create_proposal(connection, candidate)
            self.assertIsNone(MODULE.research_study_candidate(
                connection, profiles, self.params(**params),
            ))

    def test_the_same_notebook_is_not_sent_again_after_the_season(self):
        engine, research, params = self.research_database()
        connection = self.connection()
        profiles = MODULE.field_profiles(str(self.repo))
        self.notebook_study(engine, research, dt.date(2026, 9, 30), value=30)
        sent = []
        day = dt.datetime(2026, 10, 1, 7, tzinfo=dt.timezone.utc)
        while day < dt.datetime(2027, 3, 1, tzinfo=dt.timezone.utc):
            with mock.patch.object(MODULE, "utcnow", return_value=day), \
                    mock.patch.object(MODULE, "iso_now", return_value=day.isoformat()):
                candidate = MODULE.research_study_candidate(
                    connection, profiles, self.params(**params),
                )
                if candidate:
                    proposal = MODULE.create_proposal(connection, candidate)
                    MODULE.mark_proposal_notified(connection, proposal["id"], completed=True)
                    sent.append(day.date().isoformat())
            day += dt.timedelta(days=3)
        # Once, with the season's last days; never again until data moves on.
        self.assertEqual(sent, ["2026-10-01"])

    def test_a_notebook_published_before_the_fix_is_not_repeated_in_winter(self):
        engine, research, params = self.research_database()
        connection = self.connection()
        profiles = MODULE.field_profiles(str(self.repo))
        self.notebook_study(engine, research, dt.date(2026, 9, 30), value=30)
        # A board that ran the earlier code: weekly copies without a data day.
        early = dt.datetime(2026, 12, 1, 7, tzinfo=dt.timezone.utc)
        with mock.patch.object(MODULE, "utcnow", return_value=early), \
                mock.patch.object(MODULE, "iso_now", return_value=early.isoformat()):
            MODULE.create_proposal(connection, {
                "field_id": "field_1", "kind": "research_study_result", "target": "farmer",
                "priority": 70, "title": "Quadern", "message": "old", "rationale": "old",
                "evidence": [{"research_finding_id": 1}], "requires_confirmation": False,
                "cooldown_days": 0,
            })
        later = dt.datetime(2026, 12, 24, 7, tzinfo=dt.timezone.utc)
        with mock.patch.object(MODULE, "utcnow", return_value=later):
            self.assertIsNone(MODULE.research_study_candidate(
                connection, profiles, self.params(**params),
            ))

    def test_an_overturned_finding_is_not_delivered(self):
        engine, research, params = self.research_database()
        question = engine.open_question(
            research, "vineyard:field_1", "record differs", "explain_difference",
            {"recurring": True, "comparison": "record_vs_archive"},
        )
        old = self.difference_finding(engine, research, question_id=question["id"])
        self.assertEqual(
            [item["id"] for item in MODULE.research_findings(params, field_id="field_1")],
            [old["id"]],
        )
        # The weather was repaired and the next run finds no difference. Even
        # if the old row were still marked open, it is no longer the answer.
        engine.store_finding(research, {
            "question_id": question["id"], "subject": "vineyard:field_1",
            "analysis": "explain_difference", "claim": "record differs", "method": "m",
            "verdict": "not_material", "metrics": {"cause": "no_material_difference"},
        })
        self.assertEqual(MODULE.research_findings(params, field_id="field_1"), [])
        engine.supersede_findings(research, question["id"], old["id"] + 1)
        self.assertEqual(MODULE.research_findings(params, field_id="field_1"), [])

    def test_a_finding_about_a_season_long_over_is_not_put_as_a_question(self):
        engine, research, params = self.research_database()
        self.difference_finding(engine, research, window_end="2026-09-30")
        autumn = dt.datetime(2026, 10, 5, tzinfo=dt.timezone.utc)
        winter = dt.datetime(2026, 12, 24, tzinfo=dt.timezone.utc)
        with mock.patch.object(MODULE, "utcnow", return_value=autumn):
            self.assertEqual(len(MODULE.research_findings(params, field_id="field_1")), 1)
        with mock.patch.object(MODULE, "utcnow", return_value=winter):
            self.assertEqual(MODULE.research_findings(params, field_id="field_1"), [])

    def test_a_standing_finding_is_not_sent_again_for_growing_by_a_day(self):
        engine, research, params = self.research_database()
        connection = self.connection()
        profile = MODULE.field_profiles(str(self.repo))[0]
        self.difference_finding(engine, research)
        candidate = MODULE.research_candidates(connection, profile, self.params(**params))[0]
        proposal = MODULE.create_proposal(connection, candidate)
        MODULE.mark_proposal_notified(connection, proposal["id"], completed=True)
        connection.execute("UPDATE proposals SET cooldown_until=NULL")
        connection.commit()
        # Another day of the same conclusion.
        self.difference_finding(engine, research, sample_size=58)
        self.assertEqual(
            MODULE.research_candidates(connection, profile, self.params(**params)), [],
        )
        # A different conclusion is news.
        self.difference_finding(engine, research, metrics={"cause": "unexplained"})
        self.assertEqual(
            len(MODULE.research_candidates(connection, profile, self.params(**params))), 1,
        )

    def test_an_unanswered_research_message_stops_blocking_after_two_weeks(self):
        engine, research, params = self.research_database()
        connection = self.connection()
        profile = MODULE.field_profiles(str(self.repo))[0]
        self.difference_finding(engine, research)
        sent = dt.datetime(2026, 9, 1, 7, tzinfo=dt.timezone.utc)
        with mock.patch.object(MODULE, "utcnow", return_value=sent), \
                mock.patch.object(MODULE, "iso_now", return_value=sent.isoformat()):
            proposal = MODULE.create_proposal(
                connection, MODULE.research_candidates(connection, profile, self.params(**params))[0],
            )
            MODULE.mark_proposal_notified(connection, proposal["id"])
        kind = "research:explain_difference:record_vs_archive"
        self.assertEqual(
            MODULE.close_unanswered_research_proposals(connection, sent + dt.timedelta(days=13)), 0,
        )
        self.assertTrue(MODULE.cooldown_exists(connection, "field_1", kind))
        self.assertEqual(
            MODULE.close_unanswered_research_proposals(connection, sent + dt.timedelta(days=15)), 1,
        )
        self.assertFalse(MODULE.cooldown_exists(connection, "field_1", kind))

    def test_a_record_that_overestimated_is_not_called_underestimated(self):
        engine, research, params = self.research_database()
        connection = self.connection()
        profile = MODULE.field_profiles(str(self.repo))[0]
        self.difference_finding(engine, research, metrics={
            "study": "black_rot",
            "sides": {
                "board_record": {"label": "board record", "start": "2026-09-01",
                                 "end": "2026-09-28", "days": 28, "outcome_days": 20},
                "public_record": {"label": "complete public record", "start": "2026-09-01",
                                  "end": "2026-09-28", "days": 28, "outcome_days": 3},
            },
            "completeness": {"board_record": {
                "days": 28, "incomplete_days": 20, "median_hours": 12.0,
                "clock_hours_on_incomplete_days": [12, 23],
            }},
            "known_events": [{"name": "leaf_wetness_confirmation", "count": 2}],
        })
        candidate = MODULE.research_candidates(connection, profile, self.params(**params))[0]
        self.assertIn("sobreestimat", candidate["title"])
        self.assertIn("lectures de 12 a 23 h", candidate["message"])
        self.assertIn("una part de cada dia", candidate["message"])
        self.assertNotIn("tarda", candidate["message"])
        self.assertIn("2 observacions d'humectació confirmades", candidate["message"])

    def replayed_sites_finding(self, engine, research):
        def period(month, here, there, drivers=None):
            item = {"period": f"2026-{month:02d}", "gap_days": float(here - there),
                    "sides": {"field_1": {"days": 30, "outcome_days": here},
                              "station:W4": {"days": 30, "outcome_days": there}},
                    "material": drivers is not None}
            if drivers is not None:
                item.update({"drivers": drivers, "cause": "conditions"})
            return item

        def favourable(replayed, here, there, share=1.0):
            return {"name": "favourable_hours", "method": "replay",
                    "counterfactual_days": replayed, "explained_share": share,
                    "sides": {"field_1": {"condition_days": here},
                              "station:W4": {"condition_days": there}}}

        heat = {"name": "hot_stress", "method": "replay", "counterfactual_days": 24,
                "explained_share": 0.3,
                "sides": {"field_1": {"condition_days": 2}, "station:W4": {"condition_days": 8}}}
        return self.difference_finding(engine, research, comparison="sites", scope="sites", metrics={
            "cause": "conditions", "incomplete_sides": [], "completeness": {},
            "replay_consistent": True,
            "material_periods": ["2026-04-", "2026-06+", "2026-07+"],
            "sides": {
                "field_1": {"label": "Camp Nord (D9)", "start": "2026-04-01",
                            "end": "2026-07-31", "days": 122, "outcome_days": 82},
                "station:W4": {"label": "la Granada", "start": "2026-04-01",
                               "end": "2026-07-31", "days": 122, "outcome_days": 76},
            },
            "periods": [
                period(4, 4, 21, [favourable(3, 11, 19)]),
                period(5, 17, 17),
                period(6, 30, 17, [favourable(30, 24, 14)]),
                period(7, 31, 21, [favourable(31, 29, 23), heat]),
            ],
        })

    def test_a_site_difference_is_told_month_by_month_with_its_replayed_cause(self):
        engine, research, params = self.research_database()
        connection = self.connection()
        profile = MODULE.field_profiles(str(self.repo))[0]
        self.replayed_sites_finding(engine, research)
        message = MODULE.research_candidates(
            connection, profile, self.params(**params),
        )[0]["message"]
        self.assertIn("per mesos (aquí / la Granada): abril 4/21; maig 17/17; juny 30/17; "
                      "juliol 31/21. Total: 82 / 76.", message)
        # Largest gap first; the cause is what the model gives with one
        # condition swapped, and the day counts a grower can check.
        self.assertLess(message.index("Abril (4 / 21)"), message.index("Juny (30 / 17)"))
        self.assertIn("si recalculo l'altra estació amb les hores seguides entre 21 i 29 °C "
                      "d'aquí, en surten 30 dies en lloc de 17: explica pràcticament tota la "
                      "diferència (dies amb 6 hores seguides o més entre 21 i 29 °C: 24 aquí i "
                      "14 allà).", message)
        self.assertIn("També: els dies de 35 °C o més (30%).", message)
        self.assertIn("canviant una sola condició", message)

    def test_the_notebook_shows_the_months_behind_a_site_difference(self):
        engine, research, params = self.research_database()
        self.notebook_study(engine, research, dt.date(2026, 7, 31), value=31)
        finding = self.replayed_sites_finding(engine, research)
        results = [
            {"analysis": "period_comparison", "study": "powdery_mildew", "entity": "field_1",
             "entities": ["field_1"], "verdict": "resolved_local",
             "metrics": engine.study_results(research, "vineyard:field_1")[0]["metrics"]},
            {"analysis": "explain_difference", "study": "powdery_mildew", "comparison": "sites",
             "verdict": "material_unresolved", "metrics": finding["metrics"]},
        ]
        rendered = MODULE.study_report.render_study("es", "Camp Nord", results)
        self.assertEqual(rendered["data_end"], "2026-07-31")
        self.assertIn("Frente a la Granada, desde el 1 de abril: oídio 82 frente a 76 días.",
                      rendered["message"])
        self.assertIn("Oídio por meses (aquí / allí): abr 4/21; may 17/17; jun 30/17; jul 31/21.",
                      rendered["message"])
        self.assertIn("Abril (4 / 21): si recalculo la otra estación", rendered["message"])

    def test_few_seasons_are_a_range_and_many_an_anomaly(self):
        def rain(patterns, seasons):
            return {"analysis": "period_comparison", "study": "rain", "entity": "field_1",
                    "entities": ["field_1"], "verdict": "resolved_local", "metrics": {
                        "current": {"start": "2026-09-01", "end": "2026-09-28", "days": 28,
                                    "value": 13.2},
                        "earlier_seasons": [
                            {"season": 2025 - index, "days": 28, "coverage": 1.0,
                             "value": 60.0 + 5 * index} for index in range(seasons)
                        ],
                        "patterns": patterns,
                    }}
        engine, research, _ = self.research_database()
        self.notebook_study(engine, research, dt.date(2026, 9, 28))
        powdery = {"analysis": "period_comparison", "study": "powdery_mildew",
                   "entity": "field_1", "entities": ["field_1"], "verdict": "resolved_local",
                   "metrics": engine.study_results(research, "vineyard:field_1")[0]["metrics"]}
        few = MODULE.study_report.render_study("en", "Camp Nord", [powdery, rain(
            [{"kind": "below_all_earlier", "seasons": 3}], 3,
        )])["message"]
        self.assertIn("Outside the range of the previous 3 seasons (too few to call it an "
                      "anomaly): this month is the driest (13 mm; before 60-70 mm).", few)
        self.assertNotIn("I found an anomaly", few)
        many = MODULE.study_report.render_study("en", "Camp Nord", [powdery, rain(
            [{"kind": "below_all_earlier", "seasons": 9},
             {"kind": "anomaly", "direction": "below", "seasons": 9, "z": -4.1}], 9,
        )])["message"]
        self.assertIn("I found an anomaly against the same days of the previous 9 seasons: "
                      "this month is the driest (13 mm; before 60-100 mm).", many)
        one = MODULE.study_report.render_study("en", "Camp Nord", [powdery, rain(
            [{"kind": "below_all_earlier", "seasons": 1}], 1,
        )])["message"]
        self.assertNotIn("Outside the range", one)


    def test_public_url_rejects_non_canonical_private_hosts(self):
        def fake_getaddrinfo(host, port, *args, **kwargs):
            if host == "example.org":
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]
            if host == "private.example.org":
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", 0))]
            raise socket.gaierror(socket.EAI_NONAME, "offline or unknown host")

        with mock.patch.object(MODULE.socket, "getaddrinfo", side_effect=fake_getaddrinfo):
            for url in (
                "http://2130706433/secret", "http://127.1/secret",
                "http://localhost./x", "http://0/secret",
                "http://127.0.0.1.nip.io/x", "http://[::1]/x",
                # non-HTTPS public URL, single-label host, internal suffix,
                # unresolved host (fail closed), and a host resolving private.
                "http://example.org/plain", "https://intranet/wiki",
                "https://printer.local/x", "https://api.internal/x",
                "https://offline.example.org/x", "https://private.example.org/x",
            ):
                with self.subTest(url=url):
                    self.assertIsNone(MODULE.public_url(url))
            self.assertEqual(
                MODULE.public_url("https://example.org/ok"),
                "https://example.org/ok",
            )

    def test_malformed_config_and_json_artifacts_do_not_crash(self):
        config_path = self.repo / "agent_config.yaml"
        original_config = config_path.read_text(encoding="utf-8")
        config_path.write_text("fields: [\n", encoding="utf-8")
        self.assertEqual(MODULE.field_profiles(str(self.repo)), [])
        config_path.write_text("[1, 2]\n", encoding="utf-8")
        self.assertEqual(MODULE.field_profiles(str(self.repo)), [])
        config_path.write_text(original_config, encoding="utf-8")
        self.write_complete_states()
        (self.results / "dashboard_state_downy_mildew_field_1.json").write_text(
            "null", encoding="utf-8",
        )
        artifact = self.results / "season_climate_field_1_2026.json"
        artifact.write_text("[]", encoding="utf-8")
        connection = self.connection()
        observations = MODULE.discover_states(
            str(self.repo), MODULE.field_profiles(str(self.repo)),
        )
        self.assertEqual(len(observations), 2)
        self.assertEqual(
            MODULE.latest_season_condition_reports(
                str(self.repo), MODULE.field_profiles(str(self.repo)),
            ), [],
        )
        connection.execute(
            "INSERT INTO observations(field_id, kind, observed_at, effective_day, "
            "source_type, source_ref, freshness, payload_json, fingerprint, created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            ("field_1", "broken", "2026-06-01T00:00:00+00:00", "2026-06-01",
             "test", "ref", "current", "{not-json", "fp-broken", "2026-06-01"),
        )
        connection.commit()
        self.assertIsInstance(MODULE.latest_observations(connection, "field_1"), list)
        status = MODULE.compact_status(connection, "field_1")
        self.assertIn("observations", status)

    def test_proposal_media_ignores_non_object_state_artifacts(self):
        state_path = self.results / "dashboard_state_powdery_mildew_field_1.json"
        proposal = {
            "title": "Powdery alert",
            "message": "powdery alert",
            "evidence": [{
                "disease": "powdery_mildew",
                "source_ref": str(state_path),
            }],
        }
        for content in ("[]", "null", "{bad"):
            with self.subTest(content=content):
                state_path.write_text(content, encoding="utf-8")
                self.assertEqual(MODULE.proposal_media(proposal), [])
        plot = self.results / "dashboard_latest_powdery_mildew_field_1.png"
        plot.write_bytes(b"test-png")
        state_path.write_text(json.dumps({"plot_path": str(plot)}), encoding="utf-8")
        media = MODULE.proposal_media(proposal)
        self.assertEqual(len(media), 1)
        self.assertEqual(media[0]["path"], str(plot))

    def test_recent_daily_notification_cover_ignores_malformed_outbox_json(self):
        proposal = {
            "kind": "field_check",
            "field_id": "field_1",
            "title": "Powdery alert",
            "message": "powdery alert",
            "evidence": [{"alert_diseases": ["powdery_mildew"]}],
        }
        outbox = self.root / "cover-outbox"
        outbox.mkdir()
        for name, content in (
            ("null.json", "null"),
            ("list.json", "[]"),
            ("broken.json", "{bad"),
        ):
            (outbox / name).write_text(content, encoding="utf-8")
        self.assertIsNone(
            MODULE.recent_daily_notification_cover(proposal, str(outbox)),
        )
        (outbox / "weird.json").write_text(json.dumps({
            "status": "sent",
            "created_at": dt.datetime.now(dt.timezone.utc).isoformat(),
            "dispatch_role": "three_disease_daily_overview",
            "alert_diseases": ["powdery_mildew"],
            "alert_fields": {"field_1": True},
        }), encoding="utf-8")
        self.assertIsNone(
            MODULE.recent_daily_notification_cover(proposal, str(outbox)),
        )
        valid = outbox / "daily.json"
        valid.write_text(json.dumps({
            "status": "sent",
            "created_at": dt.datetime.now(dt.timezone.utc).isoformat(),
            "dispatch_role": "three_disease_daily_overview",
            "alert_diseases": ["powdery_mildew"],
            "alert_fields": ["field_1"],
        }), encoding="utf-8")
        self.assertEqual(
            MODULE.recent_daily_notification_cover(proposal, str(outbox)),
            str(valid),
        )

    def test_research_journal_and_zero_step_keep_are_not_nano_successes(self):
        self.write_complete_states(powdery_risk=20.0, powdery_due=False)
        nano_root = self.root / "nano-os-agent"
        nano_root.mkdir()
        entries = [
            {
                "id": 1, "timestamp": dt.datetime.now(dt.timezone.utc).isoformat(),
                "task_id": "autonomous_research", "task_name": "field_1 analysis",
                "metrics_after": {"entity": "field_1"}, "steps_run": 1,
                "steps_passed": 0, "verdict": "insufficient", "summary": "insufficient",
            },
            {
                "id": 2, "timestamp": dt.datetime.now(dt.timezone.utc).isoformat(),
                "task_id": "zero_step_keep", "task_name": "Vineyard zero step check",
                "metrics_after": {"field_id": "field_1"}, "steps_run": 0,
                "steps_passed": 0, "verdict": "keep", "summary": "0/0",
            },
        ]
        (nano_root / "experiments.jsonl").write_text(
            "\n".join(json.dumps(item) for item in entries) + "\n", encoding="utf-8",
        )
        connection = self.connection()
        result = MODULE.mode_observe(
            connection, self.params(nano_root=str(nano_root)), create=True,
        )
        self.assertEqual(result["observations"]["nano_insights"], 0)
        facts = connection.execute(
            "SELECT predicate FROM facts WHERE status='observed_success'"
        ).fetchall()
        self.assertEqual(facts, [])
        self.assertEqual(result["proposals"], [])

    def test_generic_operation_path_redirects_treatments_and_unknown_types(self):
        connection = self.connection()
        MODULE.save_profiles(connection, MODULE.field_profiles(str(self.repo)))
        for operation_type in ("treated", "detected_mildew", "grade_2", "follow_up_observation"):
            if operation_type == "follow_up_observation":
                continue
            with self.subTest(operation_type=operation_type):
                result = MODULE.mode_operation(connection, {
                    "field": "field_1", "operation_type": operation_type,
                    "occurred_at": dt.date.today().isoformat(), "confirmed": True,
                })
                self.assertEqual(result["status"], "redirect")
        inferred = MODULE.mode_operation(connection, {
            "field": "field_1", "raw_text": "I applied sulfur yesterday",
            "occurred_at": dt.date.today().isoformat(), "confirmed": True,
        })
        self.assertEqual(inferred["status"], "redirect")
        unknown = MODULE.mode_operation(connection, {
            "field": "field_1", "operation_type": "magic_operation",
            "occurred_at": dt.date.today().isoformat(), "confirmed": True,
        })
        self.assertEqual(unknown["status"], "error")
        self.assertEqual(connection.execute("SELECT COUNT(*) FROM operations").fetchone()[0], 0)

    def test_field_condition_missing_rain_is_not_a_drought_and_names_berry_measurements(self):
        report = self.season_condition_report()
        del report["preharvest_or_recent_30d"]["rain_total_mm"]
        del report["preharvest_or_recent_30d"]["longest_dry_spell_days"]
        rendered = MODULE.render_field_condition_result("ca", [report])
        self.assertIn("No hi ha dada de pluja", rendered["message"])
        self.assertNotIn("sequedat prolongada", rendered["message"])
        self.assertIn("Brix", rendered["message"])
        self.assertIn("acidesa titulable", rendered["message"])

    def test_next_proposal_only_notified_uses_latest_notified(self):
        connection = self.connection()
        earlier = MODULE.create_proposal(connection, {
            "field_id": "field_1", "kind": "earlier", "target": "farmer",
            "priority": 90, "title": "Earlier", "message": "Earlier",
            "rationale": "fixture", "evidence": [],
        })
        later = MODULE.create_proposal(connection, {
            "field_id": "field_1", "kind": "later", "target": "farmer",
            "priority": 72, "title": "Later", "message": "Later",
            "rationale": "fixture", "evidence": [],
        })
        never = MODULE.create_proposal(connection, {
            "field_id": "field_1", "kind": "never", "target": "farmer",
            "priority": 99, "title": "Never", "message": "Never",
            "rationale": "fixture", "evidence": [],
        })
        connection.execute(
            "UPDATE proposals SET notified_at='2026-06-01T10:00:00+00:00' WHERE id=?",
            (earlier["id"],),
        )
        connection.execute(
            "UPDATE proposals SET notified_at='2026-06-02T10:00:00+00:00' WHERE id=?",
            (later["id"],),
        )
        connection.commit()
        selected = MODULE.next_proposal(connection, only_notified=True)
        self.assertEqual(selected["id"], later["id"])
        self.assertNotEqual(selected["id"], never["id"])

    def test_season_gate_blocks_field_check_and_scouting_out_of_season(self):
        self.define_season()
        self.write_complete_states()
        connection = self.connection()
        winter = MODULE.mode_observe(
            connection, self.params(today="2026-12-24"), create=True,
        )
        self.assertFalse(winter["season"]["active"])
        self.assertEqual(
            [item for item in winter["proposals"] if item["kind"] == "field_check"], [],
        )

    def test_empty_disease_follow_up_does_not_close_disease_field_check(self):
        self.write_complete_states()
        connection = self.connection()
        proposal = MODULE.mode_observe(connection, self.params(), create=True)["proposals"][0]
        self.assertEqual(proposal["kind"], "field_check")
        occurred = (MODULE.utcnow() + dt.timedelta(seconds=2)).isoformat()
        connection.execute(
            "INSERT INTO operations(event_id, field_id, disease_id, operation_type, "
            "occurred_at, payload_json, source_ref, created_at) VALUES(?,?,?,?,?,?,?,?)",
            (
                "op-generic-outcome", "field_1", "", "follow_up_observation",
                occurred, "{}", "test", occurred,
            ),
        )
        connection.commit()
        result = MODULE.reconcile_proposals_from_operations(
            connection, MODULE.field_profiles(str(self.repo)),
        )
        self.assertEqual(result, [])
        self.assertEqual(MODULE.proposal_by_id(connection, proposal["id"])["status"], "pending")

    def test_record_decision_rejects_closed_and_system_proposals(self):
        connection = self.connection()
        proposal = MODULE.create_proposal(connection, {
            "field_id": "field_1", "kind": "field_check", "target": "farmer",
            "priority": 90, "title": "Alert", "message": "Alert",
            "rationale": "fixture", "evidence": [],
        })
        connection.execute("UPDATE proposals SET status='completed' WHERE id=?", (proposal["id"],))
        connection.commit()
        result = MODULE.mode_decision(connection, {
            "proposal_id": proposal["id"], "decision": "accepted", "note": "late",
        })
        self.assertEqual(result["status"], "error")
        decisions = connection.execute(
            "SELECT COUNT(*) FROM decisions WHERE proposal_id=?", (proposal["id"],),
        ).fetchone()[0]
        self.assertEqual(decisions, 0)
        system = MODULE.create_proposal(connection, {
            "field_id": "field_1", "kind": "refresh_required", "target": "system",
            "priority": 100, "title": "Internal", "message": "Internal",
            "rationale": "fixture", "evidence": [],
        })
        result = MODULE.mode_decision(connection, {
            "proposal_id": system["id"], "decision": "accepted", "note": "yes",
        })
        self.assertEqual(result["status"], "error")
        self.assertIn("internal", result["error"])

    def test_raise_alert_threshold_decision_changes_field_thresholds(self):
        connection = self.connection()
        proposal = MODULE.create_proposal(connection, {
            "field_id": "field_1", "kind": "investigation:alert_calibration",
            "target": "farmer", "priority": 72, "title": "Calibration",
            "message": "Calibration", "rationale": "fixture",
            "evidence": [{
                "topic": "alert_calibration",
                "options": ["raise_alert_threshold", "keep_alert_threshold"],
            }],
        })
        result = MODULE.mode_decision(connection, {
            "proposal_id": proposal["id"], "decision": "accepted",
            "option_id": "raise_alert_threshold", "note": "raise it",
        })
        self.assertEqual(result["status"], "success", result)
        self.assertTrue(result["alert_thresholds"]["raised"])
        self.assertTrue(result["alert_thresholds"]["updated_at"])
        thresholds = MODULE.field_alert_thresholds(connection, "field_1")
        self.assertGreater(thresholds["powdery_mildew"], 50.0)
        self.assertGreater(thresholds["black_rot"], 85.0)
        self.assertTrue(thresholds["raised"])
        self.assertEqual(thresholds["updated_at"], result["alert_thresholds"]["updated_at"])
        self.assertEqual(thresholds["source_proposal_id"], proposal["id"])
        observations = [{
            "kind": "disease_state:powdery_mildew", "freshness": "current",
            "source_ref": "test", "fingerprint": "f",
            "payload": {
                "disease": "powdery_mildew", "powdery_uc_risk": 55.0,
                "powdery_pmi": 1.0, "powdery_pmi_treatment_due": False,
            },
        }]
        summary = MODULE.signal_summary(observations, "en", thresholds)
        self.assertFalse(summary["alert"])

    def test_hardware_refusal_is_remembered_regardless_of_ages(self):
        connection = self.connection()
        old = MODULE.create_proposal(connection, {
            "field_id": "field_1", "kind": "investigation:leaf_wetness_proxy",
            "target": "farmer", "priority": 72, "title": "Wetness",
            "message": "Wetness", "rationale": "fixture",
            "evidence": [{"investigation_id": 1, "option_costs": ["none", "hardware"]}],
        })
        connection.execute(
            "UPDATE proposals SET created_at='2026-01-01T00:00:00+00:00' WHERE id=?",
            (old["id"],),
        )
        connection.commit()
        result = MODULE.mode_decision(connection, {
            "proposal_id": old["id"], "decision": "rejected", "note": "no",
        })
        self.assertEqual(result["status"], "success")
        self.assertFalse(MODULE.hardware_option_allowed(connection, "field_1"))

    def test_refresh_black_rot_accepts_relative_repo_path(self):
        (self.repo / "black_rot.py").write_text(
            "import json\nprint(json.dumps({'ok': True}))\n", encoding="utf-8",
        )
        relative = os.path.relpath(self.repo, os.getcwd())
        result = MODULE.refresh_black_rot_from_observation(
            relative, "field_1", "2026-06-12T05:30:00+00:00",
        )
        self.assertTrue(result["ok"], result)
        invalid = MODULE.refresh_black_rot_from_observation(
            relative, "field_1", "not-a-date",
        )
        self.assertFalse(invalid["ok"])

    def test_refresh_black_rot_rejects_non_object_helper_output(self):
        (self.repo / "black_rot.py").write_text(
            "print('[]')\n", encoding="utf-8",
        )
        result = MODULE.refresh_black_rot_from_observation(
            str(self.repo), "field_1", "2026-06-12T05:30:00+00:00",
        )
        self.assertFalse(result["ok"])
        self.assertEqual(result["result"], {})

    def test_treatment_does_not_close_weekly_first_symptom_question(self):
        connection = self.connection()
        proposal = MODULE.create_proposal(connection, {
            "field_id": "field_1", "kind": MODULE.FIRST_SYMPTOM_KIND,
            "target": "farmer", "priority": 80, "title": "Weekly",
            "message": "Weekly", "rationale": "fixture",
            "evidence": [{"first_symptom_question": {
                "disease": "downy_mildew", "week": "2026-W23",
                "fields": ["field_1"], "recorded": {},
            }}],
        })
        occurred = (MODULE.utcnow() + dt.timedelta(seconds=2)).isoformat()
        connection.execute(
            "INSERT INTO operations(event_id, field_id, disease_id, operation_type, "
            "occurred_at, payload_json, source_ref, created_at) VALUES(?,?,?,?,?,?,?,?)",
            (
                "op-treatment-symptom", "field_1", "downy_mildew", "treatment",
                occurred, "{}", "test", occurred,
            ),
        )
        connection.commit()
        MODULE.close_first_symptom_questions(connection)
        self.assertEqual(
            MODULE.proposal_by_id(connection, proposal["id"])["status"], "pending",
        )
        connection.execute(
            "INSERT INTO operations(event_id, field_id, disease_id, operation_type, "
            "occurred_at, payload_json, source_ref, created_at) VALUES(?,?,?,?,?,?,?,?)",
            (
                "op-symptom-symptom", "field_1", "downy_mildew", "detected_mildew",
                occurred, "{}", "test", occurred,
            ),
        )
        connection.commit()
        MODULE.close_first_symptom_questions(connection)
        self.assertEqual(
            MODULE.proposal_by_id(connection, proposal["id"])["status"], "completed",
        )

    def test_study_report_number_handles_non_finite_values(self):
        self.assertEqual(MODULE.study_report.number(float("nan")), "?")
        self.assertEqual(MODULE.study_report.number(float("inf")), "?")
        self.assertEqual(MODULE.study_report.number(float("-inf")), "?")

    def test_pack_uses_field_alert_kind_and_season_metadata(self):
        start, start_month, months = PACK_MODULE.field_season_window({
            "metadata": {"leaf_10cm_mm_dd": "03-15", "season_end_mm_dd": "10-31"},
        })
        self.assertEqual((start, start_month, months), ("03-15", 3, [3, 4, 5, 6, 7, 8, 9, 10]))
        database = self.state / "proactive_field.db"
        self.state.mkdir(parents=True, exist_ok=True)
        sqlite3.connect(database).close()
        context = {"params_in": {"repo_path": str(self.repo), "state_dir": str(self.state)}}
        sources = PACK_MODULE.calibration_sources(context)
        alerts = sources["vineyard:field_1"]["alerts"]
        self.assertIn("kind = 'field_check'", alerts["where"])

    def test_profile_and_scouting_priorities_pass_default_threshold(self):
        connection = self.connection()
        config = json.loads((self.repo / "agent_config.yaml").read_text(encoding="utf-8"))
        del config["fields"][0]["variety"]
        del config["fields"][0]["metadata"]["rootstock"]
        (self.repo / "agent_config.yaml").write_text(json.dumps(config), encoding="utf-8")
        self.write_complete_states(powdery_risk=20.0, powdery_due=False)
        result = MODULE.mode_observe(connection, self.params(), create=True)
        kinds = {item["kind"]: item["priority"] for item in result["proposals"]}
        self.assertEqual(kinds.get("profile_clarification"), MODULE.DEFAULT_NOTIFICATION_THRESHOLD)

    def test_scouting_evidence_is_deliverable_with_default_threshold(self):
        connection = self.connection()
        for disease in ("downy_mildew", "powdery_mildew", "black_rot"):
            payload = self.state_payload(disease=disease, powdery_risk=20.0, powdery_due=False)
            payload["latest"]["trained"] = 0
            self.write_state(payload)
        result = MODULE.mode_observe(connection, self.params(), create=True)
        scouting = [item for item in result["proposals"] if item["kind"] == "scouting_evidence"]
        self.assertEqual(len(scouting), 1)
        self.assertGreaterEqual(scouting[0]["priority"], MODULE.DEFAULT_NOTIFICATION_THRESHOLD)

    def test_notify_proposal_works_without_ambient_nora_state_dir(self):
        self.assertNotIn("NORA_STATE_DIR", os.environ)
        self.write_complete_states()
        connection = self.connection()
        proposal = MODULE.mode_observe(connection, self.params(), create=True)["proposals"][0]
        outbox = self.root / "outbox"
        with mock.patch.dict(os.environ, {"PICOCLAW_OUTBOX": str(outbox)}):
            result = MODULE.notify_proposal(
                connection, proposal, str(self.state), threshold=70,
                repo_path=str(self.repo), params=self.params(),
            )
        self.assertEqual(result["status"], "success", result)
        self.assertNotIn("NORA_STATE_DIR", os.environ)
        self.assertTrue(next(outbox.glob("*.json")).is_file())

    def test_reconcile_deliveries_works_without_ambient_nora_state_dir(self):
        connection, proposal, path, params = self.receipt_delivery()
        self.assertNotIn("NORA_STATE_DIR", os.environ)
        result = MODULE.reconcile_deliveries(connection, params)
        self.assertIn("restored", result)
        self.assertEqual(
            MODULE.proposal_by_id(connection, proposal["id"])["delivery_status"],
            "queued",
        )
        self.assertNotIn("NORA_STATE_DIR", os.environ)

    def test_proposal_media_rejects_symlinks_non_regular_and_outside_results(self):
        outside = self.root / "outside.png"
        outside.write_bytes(b"outside")
        valid = self.results / "valid.png"
        valid.write_bytes(b"valid")
        linked_file = self.results / "linked.png"
        linked_file.symlink_to(outside)
        linked_dir = self.results / "sub"
        target_dir = self.root / "target"
        target_dir.mkdir()
        (target_dir / "plot.png").write_bytes(b"plot")
        linked_dir.symlink_to(target_dir, target_is_directory=True)
        directory = self.results / "folder.png"
        directory.mkdir()

        def proposal_for(path):
            return {
                "title": "Alert", "message": "Alert",
                "evidence": [{
                    "disease": "powdery_mildew",
                    "alert_diseases": ["powdery_mildew"],
                    "plot_path": str(path),
                }],
            }

        for path in (
            linked_file, linked_dir / "plot.png", directory, outside,
        ):
            with self.subTest(path=str(path)):
                self.assertEqual(MODULE.proposal_media(proposal_for(path)), [])
                self.assertEqual(
                    MODULE.proposal_media(proposal_for(path), repo_path=str(self.repo)),
                    [],
                )
        self.assertEqual(
            [item["path"] for item in MODULE.proposal_media(proposal_for(valid))],
            [str(valid)],
        )

    def test_next_proposal_only_notified_excludes_covered_and_legacy_unverified(self):
        connection = self.connection()
        proposals = {}
        for kind, notified_at, delivery_status, delivered_at in (
            ("covered", "2026-06-04T10:00:00+00:00", "covered", None),
            ("legacy", "2026-06-03T10:00:00+00:00", "legacy_unverified", None),
            ("delivered", "2026-06-02T10:00:00+00:00", "delivered", "2026-06-02T11:00:00+00:00"),
            ("plain", "2026-06-01T10:00:00+00:00", "", None),
        ):
            proposals[kind] = MODULE.create_proposal(connection, {
                "field_id": "field_1", "kind": kind, "target": "farmer",
                "priority": 70, "title": kind, "message": kind,
                "rationale": "fixture", "evidence": [],
            })
            connection.execute(
                "UPDATE proposals SET notified_at=?, delivery_status=?, delivered_at=? WHERE id=?",
                (notified_at, delivery_status, delivered_at, proposals[kind]["id"]),
            )
        connection.execute(
            "UPDATE proposals SET status='notified' WHERE id IN (?,?)",
            (proposals["covered"]["id"], proposals["legacy"]["id"]),
        )
        connection.execute(
            "UPDATE proposals SET status='notified' WHERE id=?",
            (proposals["delivered"]["id"],),
        )
        connection.commit()
        selected = MODULE.next_proposal(connection, only_notified=True)
        self.assertEqual(selected["id"], proposals["delivered"]["id"])
        connection.execute(
            "UPDATE proposals SET delivery_status='covered', delivered_at=NULL WHERE id=?",
            (proposals["delivered"]["id"],),
        )
        connection.commit()
        selected = MODULE.next_proposal(connection, only_notified=True)
        self.assertEqual(selected["id"], proposals["plain"]["id"])

    def test_proposal_context_rejects_closed_system_and_includes_investigations(self):
        connection = self.connection()
        closed = MODULE.create_proposal(connection, {
            "field_id": "field_1", "kind": "field_check", "target": "farmer",
            "priority": 90, "title": "Closed", "message": "Closed",
            "rationale": "fixture", "evidence": [],
        })
        connection.execute("UPDATE proposals SET status='completed' WHERE id=?", (closed["id"],))
        system = MODULE.create_proposal(connection, {
            "field_id": "field_1", "kind": "refresh_required", "target": "system",
            "priority": 90, "title": "System", "message": "System",
            "rationale": "fixture", "evidence": [],
        })
        connection.commit()
        for proposal in (closed, system):
            with self.subTest(proposal=proposal["kind"]):
                self.assertEqual(
                    MODULE.mode_proposal_context(connection, {
                        "proposal_id": proposal["id"],
                    })["status"],
                    "error",
                )
        connection.execute("DELETE FROM proposals")
        connection.commit()
        investigation = MODULE.create_proposal(connection, {
            "field_id": "field_1", "kind": "investigation:leaf_wetness_proxy",
            "target": "farmer", "priority": 72, "title": "Wetness",
            "message": "Wetness", "rationale": "fixture",
            "evidence": [{"investigation_id": 1, "options": ["same_day_canopy_check"]}],
        })
        self.assertIsNotNone(investigation)
        context = MODULE.mode_proposal_context(connection, {"raw_text": "la primera"})
        self.assertEqual(context["status"], "success", context)
        self.assertEqual(context["proposal_kind"], "investigation:leaf_wetness_proxy")
        self.assertEqual(context["next_mode"], "record_decision")
        # A disease mentioned in the reply filters candidates before the top
        # three high-priority alerts can hide the matching lower one.
        connection.execute("DELETE FROM proposals")
        connection.commit()
        now = MODULE.iso_now()
        for index in range(3):
            connection.execute(
                """
                INSERT INTO proposals(
                    field_id, kind, target, priority, title, message, rationale,
                    evidence_json, confidence, requires_confirmation, status,
                    dedupe_key, cooldown_until, notified_at, created_at, updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    "field_1", "field_check", "farmer", 90, f"Black {index}",
                    "Black rot alert", "fixture",
                    json.dumps([{"alert_diseases": ["black_rot"]}]),
                    0.9, 1, "pending", f"black-{index}", None, None, now, now,
                ),
            )
        connection.execute(
            """
            INSERT INTO proposals(
                field_id, kind, target, priority, title, message, rationale,
                evidence_json, confidence, requires_confirmation, status,
                dedupe_key, cooldown_until, notified_at, created_at, updated_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                "field_1", "field_check", "farmer", 70, "Powdery",
                "Powdery alert", "fixture",
                json.dumps([{"alert_diseases": ["powdery_mildew"]}]),
                0.9, 1, "pending", "powdery-1", None, None, now, now,
            ),
        )
        connection.commit()
        powdery = MODULE.proposal_by_id(
            connection,
            connection.execute(
                "SELECT id FROM proposals WHERE dedupe_key='powdery-1'",
            ).fetchone()[0],
        )
        context = MODULE.mode_proposal_context(connection, {
            "raw_text": "powdery mildew, cap símptoma",
        })
        self.assertEqual(context["status"], "success", context)
        self.assertEqual(context["proposal_id"], powdery["id"])
        self.assertEqual(context["disease"], "powdery_mildew")

    def test_option_validation_and_research_mirror_errors_are_visible(self):
        engine, research, params = self.research_database()
        self.store_delivery_finding(engine, research)
        connection = self.connection()
        profile = MODULE.field_profiles(str(self.repo))[0]
        proposal = MODULE.create_proposal(
            connection, MODULE.research_candidates(connection, profile, params)[0],
        )
        missing = MODULE.mode_decision(connection, {
            **params, "proposal_id": proposal["id"], "decision": "accepted",
            "note": "yes",
        })
        self.assertEqual(missing["status"], "confirmation_required")
        self.assertIn("option_id", missing["missing"])
        invalid = MODULE.mode_decision(connection, {
            **params, "proposal_id": proposal["id"], "decision": "accepted",
            "option_id": "invented_option", "note": "yes",
        })
        self.assertEqual(invalid["status"], "error")
        self.assertFalse(invalid["written"])
        self.assertFalse(connection.execute("SELECT * FROM decisions").fetchall())
        self.assertFalse(research.execute("SELECT * FROM decisions").fetchall())
        with mock.patch.object(
            MODULE, "mirror_decision_to_research",
            return_value={"mirrored": False, "reason": "disk full"},
        ):
            failed = MODULE.mode_decision(connection, {
                **params, "proposal_id": proposal["id"], "decision": "accepted",
                "option_id": "observe_at_next_event", "note": "yes",
            })
        self.assertEqual(failed["status"], "error")
        self.assertTrue(failed["written"])
        self.assertIn("disk full", failed["error"])
        self.assertEqual(
            MODULE.proposal_by_id(connection, proposal["id"])["status"], "accepted",
        )

    def test_non_finite_json_params_and_artifacts_are_rejected_or_skipped(self):
        self.assertIsNone(MODULE.as_float("nan"))
        self.assertIsNone(MODULE.as_float("inf"))
        self.assertIsNone(MODULE.as_float("-inf"))
        self.assertEqual(MODULE.as_float("2.5"), 2.5)
        with self.assertRaises(ValueError):
            MODULE.json_text({"value": float("nan")})
        for raw in ('{"x": NaN}', '{"x": Infinity}', '{"x": -Infinity}', '{"x": 1e999}'):
            with self.subTest(raw=raw), mock.patch.object(sys, "stdin", io.StringIO(raw)):
                with self.assertRaises(ValueError):
                    MODULE.read_params()
        self.write_complete_states()
        (self.results / "dashboard_state_downy_mildew_field_1.json").write_text(
            '{"disease":"downy_mildew","field":"field_1","latest":{"day":"2026-06-01",'
            '"baseline_risk":NaN}}',
            encoding="utf-8",
        )
        observations = MODULE.discover_states(
            str(self.repo), MODULE.field_profiles(str(self.repo)),
        )
        self.assertEqual(len(observations), 2)

    def test_pack_history_source_requests_full_history_range(self):
        model = PACK_MODULE.history_source(
            str(self.repo), "daily_model_history", "infection_index",
            entity_id="field_1",
        )
        weather = PACK_MODULE.history_source(
            str(self.repo), "daily_weather_history", "rain_mm",
            station="W4",
        )
        self.assertIsNone(model["limit"])
        self.assertIsNone(weather["limit"])

    def test_hardware_option_pre_season_and_legacy_research_refusal(self):
        self.define_season()
        connection = self.connection()
        profile = MODULE.field_profiles(str(self.repo))[0]
        offered = MODULE.create_proposal(connection, {
            "field_id": "field_1", "kind": "leaf_wetness_research",
            "target": "farmer", "priority": 72, "title": "Wetness",
            "message": "Wetness", "rationale": "fixture",
            "evidence": [{
                "options": ["leaf_wetness_sensor"], "option_costs": ["hardware"],
            }],
        })
        connection.execute(
            "UPDATE proposals SET created_at='2025-07-01T00:00:00+00:00' WHERE id=?",
            (offered["id"],),
        )
        connection.commit()
        pre_season = dt.datetime(2026, 3, 25, tzinfo=dt.timezone.utc)
        in_season = dt.datetime(2026, 4, 2, tzinfo=dt.timezone.utc)
        self.assertFalse(MODULE.hardware_option_allowed(
            connection, "field_1", profile=profile, repo_path=str(self.repo),
            now=pre_season,
        ))
        self.assertTrue(MODULE.hardware_option_allowed(
            connection, "field_1", profile=profile, repo_path=str(self.repo),
            now=in_season,
        ))
        connection.execute(
            "UPDATE proposals SET status='completed', cooldown_until=NULL WHERE id=?",
            (offered["id"],),
        )
        connection.commit()
        legacy = MODULE.create_proposal(connection, {
            "field_id": "field_1", "kind": "leaf_wetness_research",
            "target": "farmer", "priority": 72, "title": "Legacy",
            "message": "Legacy", "rationale": "fixture",
            # Legacy rows carried only evidence, no option-cost metadata.
            "evidence": [{"topic": "leaf_wetness_proxy"}],
        })
        connection.execute(
            "UPDATE proposals SET created_at='2025-07-01T00:00:00+00:00' WHERE id=?",
            (legacy["id"],),
        )
        connection.commit()
        decision = MODULE.mode_decision(connection, {
            "proposal_id": legacy["id"], "decision": "rejected",
            "note": "no", "state_dir": str(self.state),
        })
        self.assertEqual(decision["status"], "success", decision)
        self.assertFalse(MODULE.hardware_option_allowed(
            connection, "field_1", profile=profile, repo_path=str(self.repo),
            now=in_season,
        ))

    def test_refresh_black_rot_uses_local_observation_date(self):
        (self.repo / "black_rot.py").write_text(
            "import json, sys\n"
            "args = sys.argv\n"
            "end = args[args.index('--end') + 1]\n"
            "print(json.dumps({'ok': True, 'end': end}))\n",
            encoding="utf-8",
        )
        early = MODULE.refresh_black_rot_from_observation(
            str(self.repo), "field_1", "2026-06-12T00:30:00+02:00",
        )
        late = MODULE.refresh_black_rot_from_observation(
            str(self.repo), "field_1", "2026-06-11T23:30:00-07:00",
        )
        self.assertTrue(early["ok"], early)
        self.assertEqual(early["result"]["end"], "2026-06-12")
        self.assertTrue(late["ok"], late)
        self.assertEqual(late["result"]["end"], "2026-06-11")


class DeliveryHelperVersionTest(unittest.TestCase):
    def test_old_repo_helper_does_not_hide_updated_workspace_sender(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo_scripts = root / "repo/scripts"
            workspace_scripts = root / "home/workspace/scripts"
            repo_scripts.mkdir(parents=True)
            workspace_scripts.mkdir(parents=True)
            (repo_scripts / "telegram_outbox_sender.py").write_text("def send_payload(): pass\n")
            updated = workspace_scripts / "telegram_outbox_sender.py"
            updated.write_text("\n".join(
                f"def {name}(*args): pass" for name in
                ("delivery_lock", "load_payload", "save_payload", "reconcile_proposal_receipt")
            ))
            with mock.patch.dict(sys.modules), mock.patch.dict(os.environ, {"PICOCLAW_HOME": str(root / "home")}), \
                    mock.patch.object(MODULE, "_SKILL_DIR", str(root / "repo/skills/proactive_field_agent")):
                sys.modules.pop("proactive_delivery_sender", None)
                self.assertEqual(Path(MODULE.delivery_sender().__file__), updated)


if __name__ == "__main__":
    unittest.main()
