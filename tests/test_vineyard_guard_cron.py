import importlib.util
import io
import json
from contextlib import redirect_stdout
import sys
import types
import unittest
from pathlib import Path
from unittest import mock


MODULE_PATH = Path(__file__).resolve().parents[1] / "scripts" / "vineyard_guard_cron.py"
SPEC = importlib.util.spec_from_file_location("vineyard_guard_cron", MODULE_PATH)
MODULE = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = MODULE
SPEC.loader.exec_module(MODULE)


class VineyardGuardCronTest(unittest.TestCase):
    def test_research_errors_survive_the_scheduler_log(self):
        args = types.SimpleNamespace(journal_dirs="/tmp/monitors", research_max_questions=3,
                                     research_max_seconds=20)
        result = {"ok": True, "stdout": {"status": "success", "investigated": [
            {"analysis": "baseline_deviation", "verdict": "insufficient_data", "error": "budget exhausted"}
        ]}}
        output = io.StringIO()
        with mock.patch.object(MODULE, "call_research", return_value=result), redirect_stdout(output):
            code = MODULE.mode_research(args)
        self.assertEqual(code, 1)
        summary = json.loads(output.getvalue().splitlines()[-1])
        self.assertEqual(summary["investigated"][0]["error"], "budget exhausted")

    def test_quiet_research_is_successful_without_writes(self):
        args = types.SimpleNamespace(journal_dirs="/tmp/monitors", research_max_questions=3,
                                     research_max_seconds=20)
        result = {"ok": True, "stdout": {"status": "skipped", "wrote": False}}
        with mock.patch.object(MODULE, "call_research", return_value=result), redirect_stdout(io.StringIO()):
            self.assertEqual(MODULE.mode_research(args), 0)

    def test_missing_executable_is_a_structured_failure(self):
        result = MODULE.run_json(["/definitely/missing/vineyard-skill"])
        self.assertFalse(result["ok"])
        self.assertEqual(result["returncode"], 127)
        self.assertIn("cannot execute", result["stderr"])

    def test_season_climate_uses_the_packaged_shell_entrypoint(self):
        with mock.patch.object(MODULE, "run_json", return_value={"ok": True}) as run:
            MODULE.call_season_climate({"mode": "report"})
        self.assertTrue(run.call_args.args[0][0].endswith("vineyard_season_climate/run.sh"))

    def test_daily_refresh_trains_downy_and_powdery_after_cache_refresh(self):
        args = types.SimpleNamespace(
            days=31,
            high_threshold=70,
            watch_threshold=50,
            delta_threshold=15,
        )
        success = {"ok": True, "stdout": {"status": "success"}}
        with mock.patch.object(MODULE, "refresh_forecast_once", return_value={"ok": True}), mock.patch.object(
            MODULE, "configured_fields", return_value=["field_1"]
        ), mock.patch.object(
            MODULE, "call_daily", return_value=success
        ) as daily, mock.patch.object(
            MODULE, "call_black_rot", return_value=success
        ), mock.patch.object(
            MODULE, "call_season_climate",
            return_value={
                "ok": True,
                "stdout": {"status": "success", "research_metrics_written": 18},
            },
        ) as climate, mock.patch.object(
            MODULE,
            "train_personalized_models",
            return_value={
                "ok": True,
                "models": [
                    {"field": "field_1", "disease": "downy_mildew", "trained": False},
                    {"field": "field_1", "disease": "powdery_mildew", "trained": False},
                ],
                "failures": [],
            },
        ) as train:
            status = MODULE.mode_refresh(args)

        self.assertEqual(status, 0)
        self.assertEqual(daily.call_count, 2)
        climate.assert_called_once()
        self.assertEqual(climate.call_args.args[0]["field"], "all")
        train.assert_called_once()
        self.assertEqual(train.call_args.args[0], ["field_1"])

    def test_a_field_whose_refresh_fails_does_not_keep_the_other_fields_from_training(self):
        args = types.SimpleNamespace(
            days=31, high_threshold=70, watch_threshold=50, delta_threshold=15,
        )
        success = {"ok": True, "stdout": {"status": "success"}}
        failure = {"ok": False, "returncode": 1, "stderr": "database disk image is malformed", "stdout": {}}

        def daily(params):
            return failure if (params["field"], params["disease"]) == ("field_2", "powdery_mildew") else success

        output = io.StringIO()
        with mock.patch.object(MODULE, "refresh_forecast_once", return_value={"ok": True}), \
                mock.patch.object(MODULE, "configured_fields", return_value=["field_1", "field_2", "field_3"]), \
                mock.patch.object(MODULE, "call_daily", side_effect=daily) as called, \
                mock.patch.object(MODULE, "call_black_rot", return_value=success), \
                mock.patch.object(
                    MODULE, "call_season_climate", return_value={"ok": True, "stdout": {"status": "success"}},
                ), mock.patch.object(
                    MODULE, "train_personalized_models",
                    return_value={"ok": True, "models": [], "failures": []},
                ) as train, redirect_stdout(output):
            status = MODULE.mode_refresh(args)

        # Every field was refreshed in turn, whatever happened to the second.
        self.assertEqual(called.call_count, 6)
        # The run is tried again for the field that failed ...
        self.assertEqual(status, 1)
        # ... and the fields that did refresh are trained meanwhile.
        train.assert_called_once()
        self.assertEqual(train.call_args.args[0], ["field_1", "field_3"])
        report = json.loads(output.getvalue().splitlines()[-1])
        self.assertEqual(report["trained_fields"], ["field_1", "field_3"])
        self.assertEqual([item["field"] for item in report["failures"]], ["field_2"])

    def refresh(self, forecast, daily=None, fields=("field_1", "field_2"), training=None):
        args = types.SimpleNamespace(days=31, high_threshold=70, watch_threshold=50, delta_threshold=15)
        success = {"ok": True, "stdout": {"status": "success"}}
        output = io.StringIO()
        with mock.patch.object(MODULE, "refresh_forecast_once", return_value=forecast), \
                mock.patch.object(MODULE, "configured_fields", return_value=list(fields)), \
                mock.patch.object(MODULE, "call_daily", side_effect=daily or (lambda params: success)) as called, \
                mock.patch.object(MODULE, "call_black_rot", return_value=success), \
                mock.patch.object(MODULE, "call_season_climate", return_value=success), \
                mock.patch.object(
                    MODULE, "train_personalized_models",
                    return_value=training or {"ok": True, "models": [], "failures": []},
                ) as train, redirect_stdout(output):
            status = MODULE.mode_refresh(args)
        return status, output.getvalue(), called, train

    def test_a_forecast_that_broke_for_one_field_does_not_stop_the_refresh_of_the_fields(self):
        forecast = {"ok": False, "returncode": 1, "stderr": "", "stdout": {"ok": True, "fields": {
            "field_1": {"ok": True, "fetched": 16},
            "field_2": {"ok": False, "broke": True, "error": "OperationalError: database is locked"},
        }}}
        status, printed, called, train = self.refresh(forecast)
        # Both fields are refreshed and trained; the run is tried again for the forecast.
        self.assertEqual((status, called.call_count), (1, 4))
        self.assertEqual(train.call_args.args[0], ["field_1", "field_2"])
        report = json.loads(printed.splitlines()[-1])
        self.assertEqual(report["forecast_failures"], [
            {"field": "field_2", "forecast": "OperationalError: database is locked"},
        ])
        self.assertEqual(report["failures"], [])

    def test_a_forecast_run_that_stored_nothing_still_stops_the_refresh(self):
        for forecast in (
            {"ok": False, "returncode": 1, "stderr": "Traceback ...", "stdout": {}},
            {"ok": False, "returncode": 1, "stderr": "", "stdout": {"fields": {"field_1": {"ok": False}}}},
            {"ok": False, "returncode": 1, "stderr": "", "stdout": "not json"},
        ):
            status, printed, called, train = self.refresh(forecast)
            self.assertEqual((status, called.call_count), (1, 0))
            train.assert_not_called()
            self.assertIn("forecast refresh failed", printed)

    def test_the_reason_a_field_failed_survives_a_long_report(self):
        long = "x" * 9000
        failure = {"ok": False, "returncode": 1, "stderr": "database disk image is malformed", "stdout": {}}

        def daily(params):
            return failure if (params["field"], params["disease"]) == ("field_5", "downy_mildew") else \
                {"ok": True, "stdout": {"status": "success"}}

        status, printed, _, _ = self.refresh(
            {"ok": True}, daily=daily, fields=[f"field_{n}" for n in range(1, 6)],
            training={"ok": False, "models": [], "failures": [
                {"field": f"field_{n}", "stderr": long} for n in range(1, 5)
            ]},
        )
        self.assertEqual(status, 1)
        line = printed.splitlines()[-1]
        self.assertLessEqual(len(line), 4000)
        self.assertIn("database disk image is malformed", line)
        self.assertLess(line.index("field_5"), line.index("training_failures"))

    def test_when_every_field_fails_nothing_is_trained(self):
        args = types.SimpleNamespace(
            days=31, high_threshold=70, watch_threshold=50, delta_threshold=15,
        )
        failure = {"ok": False, "returncode": 1, "stderr": "no weather", "stdout": {}}
        with mock.patch.object(MODULE, "refresh_forecast_once", return_value={"ok": True}), \
                mock.patch.object(MODULE, "configured_fields", return_value=["field_1"]), \
                mock.patch.object(MODULE, "call_daily", return_value=failure), \
                mock.patch.object(MODULE, "call_black_rot", return_value=failure), \
                mock.patch.object(
                    MODULE, "call_season_climate", return_value={"ok": True, "stdout": {"status": "success"}},
                ), mock.patch.object(MODULE, "train_personalized_models") as train, \
                redirect_stdout(io.StringIO()):
            self.assertEqual(MODULE.mode_refresh(args), 1)
        train.assert_not_called()

    def test_climate_research_failure_does_not_block_disease_alert_cache(self):
        args = types.SimpleNamespace(
            days=31, high_threshold=70, watch_threshold=50, delta_threshold=15,
        )
        success = {"ok": True, "stdout": {"status": "success"}}
        with mock.patch.object(MODULE, "refresh_forecast_once", return_value={"ok": True}), \
                mock.patch.object(MODULE, "configured_fields", return_value=["field_1"]), \
                mock.patch.object(MODULE, "call_daily", return_value=success), \
                mock.patch.object(MODULE, "call_black_rot", return_value=success), \
                mock.patch.object(
                    MODULE, "call_season_climate",
                    return_value={"ok": False, "returncode": 1, "stdout": {}},
                ), mock.patch.object(
                    MODULE, "train_personalized_models",
                    return_value={"ok": True, "models": [], "failures": []},
                ):
            status = MODULE.mode_refresh(args)

        self.assertEqual(status, 0)

    def test_supabase_cycle_syncs_three_diseases_then_validates_released_models(self):
        sync = {"ok": True, "stdout": {"status": "success"}}
        with mock.patch.object(MODULE, "call_vineyard_risk", return_value=sync) as call, mock.patch.object(
            MODULE, "configured_fields", return_value=["field_1"]
        ), mock.patch.object(
            MODULE,
            "validate_shared_models",
            return_value={
                "ok": True,
                "results": [
                    {"field": "field_1", "disease": "downy_mildew", "status": "success"}
                ],
                "failures": [],
            },
        ) as validate:
            status = MODULE.mode_supabase(types.SimpleNamespace())

        self.assertEqual(status, 0)
        self.assertEqual(call.call_count, 3)
        self.assertEqual(
            [item.args[0]["SKILL_DISEASE"] for item in call.call_args_list],
            ["downy_mildew", "powdery_mildew", "black_rot"],
        )
        validate.assert_called_once_with(["field_1"])

    def test_black_rot_near_saturation_watch_is_an_alert(self):
        skill_result = {
            "ok": True,
            "stdout": {
                "status": "success",
                "language": "ca",
                "daily_summary": "vigilància d'humectació",
                "media": [{"path": "/tmp/black.png", "field": "field_1", "disease": "black_rot"}],
                "field_reports": [{
                    "status": "success",
                    "field": "field_1",
                    "send_text": "possible humectació",
                    "latest": {
                        "black_rot_infection_index": 0.0,
                        "black_rot_wetness_uncertain_watch": 1,
                        "black_rot_inoculum_status": "present",
                    },
                    "forecast_prediction": {},
                }],
            },
        }
        args = types.SimpleNamespace(days=31)
        with mock.patch.object(MODULE, "call_black_rot", return_value=skill_result):
            payload = MODULE.black_rot_alert_payload(args)
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["has_alert"])
        self.assertEqual(payload["send_text"], "vigilància d'humectació")
        self.assertEqual(payload["alert_fields"], ["field_1"])
        self.assertEqual(len(payload["media"]), 1)

    def test_black_rot_multifield_alert_uses_one_board_summary(self):
        skill_result = {
            "ok": True,
            "stdout": {
                "status": "success",
                "language": "ca",
                "daily_summary": "resum únic de cinc camps",
                "media": [],
                "field_reports": [
                    {
                        "status": "success",
                        "field": f"field_{number}",
                        "send_text": "bloc duplicat La Granada",
                        "latest": {
                            "black_rot_infection_index": 0.0,
                            "black_rot_inoculum_status": "present",
                        },
                        "forecast_prediction": {"first_infection_day": "2026-07-15"},
                    }
                    for number in range(1, 6)
                ],
            },
        }
        args = types.SimpleNamespace(days=31)
        with mock.patch.object(MODULE, "call_black_rot", return_value=skill_result):
            payload = MODULE.black_rot_alert_payload(args)
        self.assertTrue(payload["has_alert"])
        self.assertEqual(payload["send_text"], "resum únic de cinc camps")
        self.assertNotIn("bloc duplicat", payload["send_text"])
        self.assertEqual(len(payload["alert_fields"]), 5)

    def test_black_rot_weather_signal_is_alert_without_documented_inoculum(self):
        skill_result = {
            "ok": True,
            "stdout": {
                "status": "success",
                "language": "ca",
                "daily_summary": "vigilància científica, sense presència documentada",
                "media": [{"path": "/tmp/black.png", "field": "field_1", "disease": "black_rot"}],
                "field_reports": [{
                    "status": "success",
                    "field": "field_1",
                    "latest": {
                        "black_rot_infection_index": 105.0,
                        "black_rot_inoculum_status": "not_reported",
                    },
                    "forecast_prediction": {"first_infection_day": "2026-08-02"},
                }],
            },
        }
        args = types.SimpleNamespace(days=31)
        with mock.patch.object(MODULE, "call_black_rot", return_value=skill_result):
            payload = MODULE.black_rot_alert_payload(args)
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["has_alert"])
        self.assertEqual(payload["alert_fields"], ["field_1"])
        self.assertEqual(len(payload["media"]), 1)
        self.assertTrue(payload["include_daily_summary"])

    def test_no_disease_summary_is_sent_outside_the_growing_season(self):
        season = {"ok": True, "stdout": {
            "status": "success", "active": False, "known": True,
            "start": "2026-04-01", "end": "2026-09-30",
        }}
        args = types.SimpleNamespace(days=31, outbox="/tmp/test-outbox")
        for mode in (MODULE.mode_alert, MODULE.mode_black_rot):
            output = io.StringIO()
            with mock.patch.object(MODULE, "call_proactive", return_value=season) as asked, \
                    mock.patch.object(MODULE, "call_daily") as daily, \
                    mock.patch.object(MODULE, "call_black_rot") as black, \
                    mock.patch.object(MODULE, "call_farmer_notify") as notify, redirect_stdout(output):
                status = mode(args)
            self.assertEqual(status, 0)
            self.assertEqual(asked.call_args.args[0]["mode"], "season")
            self.assertEqual(asked.call_args.args[0]["lead_days"], MODULE.SEASON_FORECAST_LEAD_DAYS)
            daily.assert_not_called()
            black.assert_not_called()
            notify.assert_not_called()
            self.assertIn("Outside the growing season (2026-04-01 to 2026-09-30)", output.getvalue())

    def test_a_season_check_that_fails_does_not_silence_warnings(self):
        for answer in (
            {"ok": False, "stdout": {}, "stderr": "cannot execute"},
            {"ok": True, "stdout": {"status": "error", "error": "no configured fields found"}},
            {"ok": True, "stdout": {"raw_stdout": "not json"}},
        ):
            with mock.patch.object(MODULE, "call_proactive", return_value=answer):
                self.assertTrue(MODULE.board_season(7)["active"])
                self.assertFalse(MODULE.out_of_season("disease summary"))

    def test_daily_alert_evaluates_three_diseases_and_packages_once(self):
        def daily(params):
            disease = params["disease"]
            return {
                "ok": True,
                "stdout": {
                    "status": "success",
                    "disease": disease,
                    "send_text": disease,
                    "has_alert": disease == "powdery_mildew",
                    "language": "ca",
                    "media": ([{
                        "type": "photo",
                        "path": "/tmp/powdery.png",
                        "disease": disease,
                    }] if disease == "powdery_mildew" else []),
                },
            }

        black = {
            "ok": True,
            "send_text": "black_rot",
            "has_alert": False,
            "include_daily_summary": False,
            "language": "ca",
            "media": [],
        }
        args = types.SimpleNamespace(
            days=31,
            high_threshold=70,
            watch_threshold=50,
            delta_threshold=15,
            outbox="/tmp/test-outbox",
        )
        with mock.patch.object(MODULE, "call_daily", side_effect=daily) as call_daily, mock.patch.object(
            MODULE, "black_rot_alert_payload", return_value=black
        ) as call_black, mock.patch.object(
            MODULE, "call_farmer_notify", return_value={"ok": True, "stdout": {}}
        ) as notify:
            status = MODULE.mode_alert(args)

        self.assertEqual(status, 0)
        self.assertEqual(call_daily.call_count, 2)
        self.assertEqual(
            {call.args[0]["disease"] for call in call_daily.call_args_list},
            {"downy_mildew", "powdery_mildew"},
        )
        self.assertTrue(all(call.args[0]["mode"] == "single_disease_report" for call in call_daily.call_args_list))
        self.assertTrue(all(call.args[0]["notify_mode"] == "risk_only" for call in call_daily.call_args_list))
        call_black.assert_called_once()
        notify.assert_called_once()
        package = notify.call_args.args[0]
        self.assertEqual(package["alert_diseases"], ["powdery_mildew"])
        self.assertEqual({item["disease"] for item in package["media"]}, {"powdery_mildew"})
        self.assertIn("downy_mildew", package["message"])
        self.assertIn("powdery_mildew", package["message"])
        self.assertNotIn("black_rot", package["message"])

    def test_proactive_cycle_uses_deterministic_skill_and_threshold(self):
        args = types.SimpleNamespace(
            proactive_notify_threshold=75,
            research=True,
        )
        skill_result = {
            "ok": True,
            "stdout": {
                "status": "success",
                "fields": ["field_1"],
                "observations": {"seen": 3, "inserted": 3},
                "operations": {"available": True, "inserted": 1},
                "proposals": [{"id": 7, "field_id": "field_1", "kind": "field_check"}],
                "notification": {"status": "success"},
                "research": {"status": "success"},
            },
        }
        with mock.patch.object(MODULE, "call_proactive", return_value=skill_result) as call:
            status = MODULE.mode_proactive(args)
        self.assertEqual(status, 0)
        params = call.call_args.args[0]
        self.assertEqual(params["mode"], "tick")
        self.assertTrue(params["notify"])
        self.assertTrue(params["research"])
        self.assertEqual(params["notify_threshold"], 75)


if __name__ == "__main__":
    unittest.main()
