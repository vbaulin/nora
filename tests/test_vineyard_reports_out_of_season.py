"""What a grower is told when asking for a disease report outside the season.

Outside a field's season the application keeps the weather and calculates no
disease model. A report asked for then is not a fault and not a cache that is
on its way: the grower is told so in plain words.
"""

import importlib.util
import io
import json
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock


def load(name, relative):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).resolve().parents[1] / relative)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


BRIEFING = load("briefing_out_of_season", "skills/daily_vineyard_briefing/run.py")
BLACK_ROT = load("black_rot_out_of_season", "skills/black_rot_risk/run.py")

SEASON = {"start": "2026-04-01", "end": "2026-09-30"}
ANSWER = {
    "status": "success", "active": False, "known": True, "start": "2026-04-01", "end": "2026-09-30",
    "fields": {"field_1": dict(SEASON), "field_2": {"start": "2026-04-01", "end": "2026-10-20"}},
}
WEATHER_ONLY = {"status": "success", "result": {"stdout": {
    "ok": True, "weather_only": True, "season": dict(SEASON), "fill_gaps": {"ok": True},
}}}


class BriefingOutOfSeasonTest(unittest.TestCase):
    def test_the_fields_at_rest_are_those_outside_their_own_season_on_the_reports_day(self):
        with mock.patch.object(BRIEFING, "call_skill", return_value=ANSWER) as asked:
            self.assertEqual(sorted(BRIEFING.fields_at_rest({"end": "2026-12-25"})), ["field_1", "field_2"])
            self.assertEqual(asked.call_args.args[0], "proactive_field_agent")
            self.assertEqual(asked.call_args.args[1]["mode"], "season")
            self.assertEqual(asked.call_args.args[1]["today"], "2026-12-25")
            self.assertEqual(sorted(BRIEFING.fields_at_rest({"end": "2026-10-10"})), ["field_1"])
            self.assertEqual(BRIEFING.fields_at_rest({"end": "2026-07-10"}), {})
            # The season's last day is reported on the morning after it.
            self.assertEqual(BRIEFING.fields_at_rest({"end": "2026-09-30"}), {})

    def test_a_season_that_cannot_be_told_puts_no_field_at_rest(self):
        for answer in (
            {"status": "error", "message": "skill missing"},
            {"status": "success", "active": True, "known": False},
            {"status": "success", "active": False, "known": True},
            {"status": "success", "known": True, "fields": {"field_1": {"start": "spring", "end": "autumn"}}},
        ):
            with mock.patch.object(BRIEFING, "call_skill", return_value=answer):
                self.assertEqual(BRIEFING.fields_at_rest({"end": "2026-12-25"}), {}, answer)
        with mock.patch.object(BRIEFING, "call_skill", side_effect=OSError("cannot execute")):
            self.assertEqual(BRIEFING.fields_at_rest({"end": "2026-12-25"}), {})

    def test_a_field_at_rest_is_answered_without_a_refresh(self):
        params = {"field": "field_1", "disease": "downy_mildew", "language": "en", "resting_fields": {"field_1": SEASON}}
        with mock.patch.object(BRIEFING, "cached_dashboard") as cache, \
                mock.patch.object(BRIEFING, "update_dashboard_files") as refresh, \
                mock.patch.object(BRIEFING, "run_board_prediction") as predict:
            report = BRIEFING.standard_report(params)
        for step in (cache, refresh, predict):
            step.assert_not_called()
        self.assertEqual(report["status"], "out_of_season")
        self.assertEqual(
            report["send_text"],
            "No disease risk is calculated outside the growing season (2026-04-01 / 2026-09-30). "
            "The weather is still recorded for the next season.",
        )
        self.assertFalse(report["has_alert"])
        self.assertEqual((report["media"], report["attachments"]), ([], []))
        self.assertTrue(report["must_send_text"])
        # It is no report that is on its way: the field is not told as "not updated".
        self.assertFalse(BRIEFING.report_has_incomplete_cache(report))

    def test_the_applications_own_word_that_the_day_is_outside_the_season_is_told(self):
        params = {"field": "field_1", "disease": "powdery_mildew", "language": "ca"}
        with mock.patch.object(BRIEFING, "cached_dashboard", return_value=None), \
                mock.patch.object(BRIEFING, "update_dashboard_files", return_value=WEATHER_ONLY), \
                mock.patch.object(BRIEFING, "run_board_prediction") as predict:
            report = BRIEFING.standard_report(params)
        predict.assert_not_called()
        self.assertEqual(report["status"], "out_of_season")
        self.assertEqual(
            report["send_text"],
            "Fora del període vegetatiu (2026-04-01 / 2026-09-30) no es calcula el risc de malalties. "
            "Les dades meteorològiques es continuen registrant per a la temporada vinent.",
        )

    def test_a_refresh_that_kept_the_weather_alone_is_not_marked_as_failed(self):
        with mock.patch.object(BRIEFING, "call_skill", return_value=json.loads(json.dumps(WEATHER_ONLY))), \
                mock.patch.object(BRIEFING, "store_field_cache") as store:
            result = BRIEFING.update_dashboard_files({"field": "field_1", "disease": "downy_mildew", "repo_path": "/x"})
        self.assertEqual(result["status"], "success")
        self.assertNotIn("message", result)
        self.assertEqual((result["field"], result["disease"]), ("field_1", "downy_mildew"))
        store.assert_not_called()

    def run_main(self, params, season=ANSWER, fields=("field_1", "field_2")):
        output = io.StringIO()
        with mock.patch.object(sys, "stdin", io.StringIO(json.dumps(params))), \
                mock.patch.object(BRIEFING, "call_skill", return_value=season) as asked, \
                mock.patch.object(BRIEFING, "configured_fields", return_value=list(fields)), \
                mock.patch.object(BRIEFING, "standard_report", return_value={"status": "success"}) as report, \
                mock.patch.object(BRIEFING, "both_disease_report", return_value={"status": "success"}) as both, \
                redirect_stdout(output):
            BRIEFING.main()
        return json.loads(output.getvalue()), asked, report, both

    def test_a_report_asked_for_in_winter_says_that_the_season_is_over(self):
        for mode in ("both_disease_report", "daily_briefing", "standard_report", "single_disease_report"):
            said, _, report, both = self.run_main({"mode": mode, "end": "2026-12-25", "language": "es", "disease": "downy_mildew"})
            self.assertEqual(said["status"], "out_of_season", mode)
            self.assertEqual(said["mode"], mode)
            # The board's season: from the first field's start to the last one's end.
            self.assertEqual(
                said["send_text"],
                "Fuera del periodo vegetativo (2026-04-01 / 2026-10-20) no se calcula el riesgo de enfermedades. "
                "Los datos meteorológicos se siguen registrando para la próxima temporada.",
            )
            report.assert_not_called()
            both.assert_not_called()

    def test_in_the_season_the_report_is_made_as_before(self):
        said, _, report, _ = self.run_main({"mode": "standard_report", "field": "field_1", "end": "2026-07-10"})
        self.assertEqual(said, {"status": "success"})
        self.assertEqual(report.call_args.args[0]["resting_fields"], {})
        # One field of the board at rest: the report is made, and that field is known to rest.
        said, _, report, _ = self.run_main({"mode": "standard_report", "end": "2026-10-10"})
        self.assertEqual(said, {"status": "success"})
        self.assertEqual(sorted(report.call_args.args[0]["resting_fields"]), ["field_1"])

    def test_the_schedulers_own_refresh_is_not_held_back(self):
        said, asked, report, _ = self.run_main(
            {"mode": "standard_report", "field": "field_1", "end": "2026-12-25", "force_refresh": True},
        )
        self.assertEqual(said, {"status": "success"})
        asked.assert_not_called()
        report.assert_called_once()


def season_report(disease, field):
    """A field's report as the skill makes it in the season."""
    latest = {"field_id": field, "day": "2026-10-09", "station": "D9", "baseline_risk": 22.0, "rossi_risk": 3.0,
              "powdery_risk": 12.0, "powdery_pmi": 5.0}
    state = {"history": [latest], "forecast": [{
        "day": "2026-10-10", "goidanich_daily_projection": 25.0, "rossi_projection": 2.0,
        "powdery_projection": 10.0, "forecast_rain": 0.0,
    }]}
    return {
        "status": "success", "mode": "standard_report", "field": field, "disease": disease,
        "dashboard_state": state, "send_text": f"full {disease} report", "attachments": [], "media": [],
        "telegram": {"method": "sendMessage"},
    }


class WholeBoardReportTest(unittest.TestCase):
    """A report over the whole board, with fields at rest."""

    LABELS = {"field_1": "North", "field_2": "South"}

    def board(self, standard_report, params):
        with mock.patch.object(BRIEFING, "configured_fields", return_value=["field_1", "field_2"]), \
                mock.patch.object(BRIEFING, "configured_field_label", side_effect=lambda repo, field: self.LABELS[field]), \
                mock.patch.object(BRIEFING, "preferred_language", return_value="en"), \
                mock.patch.object(BRIEFING, "evaluate_single_disease_alert", return_value={"notify": False}), \
                mock.patch.object(BRIEFING, "call_skill", return_value={"status": "success", "alert": {"notify": False}}), \
                mock.patch.object(BRIEFING, "standard_report", side_effect=standard_report) as made:
            result = getattr(BRIEFING, params["mode"])(params)
        return result, [(call.args[0]["field"], call.args[0]["disease"]) for call in made.call_args_list]

    @staticmethod
    def said_by_the_application(params):
        """The season was not told beforehand: the application answers for each field."""
        return BRIEFING.out_of_season_report(params, SEASON)

    def test_a_board_wholly_at_rest_is_no_board_without_alerts(self):
        for mode, disease in (("single_disease_report", "downy_mildew"), ("both_disease_report", "")):
            result, _ = self.board(self.said_by_the_application, {
                "mode": mode, "disease": disease, "send_low_summary": True, "notify_mode": "risk_only",
            })
            self.assertEqual(result["status"], "out_of_season", mode)
            self.assertEqual(result["mode"], mode)
            self.assertEqual(
                result["send_text"],
                "No disease risk is calculated outside the growing season (2026-04-01 / 2026-09-30). "
                "The weather is still recorded for the next season.",
            )
            self.assertNotIn("without alerts", result["send_text"])
            self.assertFalse(result["has_alert"])

    def test_a_field_at_rest_is_left_out_of_the_count_and_named(self):
        def standard_report(params):
            if params["field"] == "field_1":
                return BRIEFING.out_of_season_report(params, SEASON)
            return season_report(params["disease"], params["field"])

        for resting in ({"field_1": SEASON}, {}):
            # Known beforehand from the field agent, or said by the application on the way.
            result, made = self.board(standard_report, {
                "mode": "single_disease_report", "disease": "downy_mildew", "send_low_summary": True,
                "notify_mode": "risk_only", "package_notification": False, "resting_fields": dict(resting),
            })
            self.assertEqual(result["status"], "success", resting)
            self.assertEqual(result["fields"], ["field_2"])
            self.assertEqual((result["ok_fields"], result["cache_missing_fields"]), (["field_2"], []))
            self.assertEqual(result["fields_at_rest"], ["field_1"])
            self.assertIn("Checked 1 field: 0 with alerts, 1 without alerts", result["send_text"])
            self.assertTrue(result["send_text"].endswith(
                "North: No disease risk is calculated outside the growing season (2026-04-01 / 2026-09-30). "
                "The weather is still recorded for the next season."
            ))
            self.assertEqual(result["send_text"].count("North:"), 1)
            if resting:
                self.assertEqual(made, [("field_2", "downy_mildew")])

    def test_one_field_asked_about_both_diseases_is_answered_once(self):
        result, made = self.board(self.said_by_the_application, {"mode": "both_disease_report", "field": "field_1"})
        self.assertEqual((result["status"], result["mode"], result["field"]), ("out_of_season", "both_disease_report", "field_1"))
        self.assertEqual(made, [("field_1", "downy_mildew")])


class BlackRotOutOfSeasonTest(unittest.TestCase):
    FIELDS = [{"id": "field_1", "name": "North"}, {"id": "field_2", "name": "South"}]

    def report(self, refresh, state=None, lang="ca", rest=None, **asked):
        output = io.StringIO()
        code = 0
        with mock.patch.object(BLACK_ROT, "load_params", return_value={"mode": "report", **asked}), \
                mock.patch.object(BLACK_ROT, "fields_at_rest", return_value=rest or {}), \
                mock.patch.object(BLACK_ROT, "repo_path", return_value="/x"), \
                mock.patch.object(BLACK_ROT, "configured_fields", return_value=self.FIELDS), \
                mock.patch.object(BLACK_ROT, "latest_observed_day", return_value="2026-12-25"), \
                mock.patch.object(BLACK_ROT, "language", return_value=lang), \
                mock.patch.object(BLACK_ROT, "refresh", side_effect=refresh), \
                mock.patch.object(BLACK_ROT, "current_state", side_effect=state or (lambda path, today: None)), \
                mock.patch.object(BLACK_ROT, "message_for", return_value="report of the field"), \
                mock.patch.object(BLACK_ROT, "daily_summary_for", return_value="summary"), \
                redirect_stdout(output):
            try:
                BLACK_ROT.main()
            except SystemExit as stop:
                code = stop.code
        return json.loads(output.getvalue()), code

    @staticmethod
    def weather_only(repo, field_id, days, today, skip_forecast=False):
        return {"ok": True, "stderr": "", "output": {"ok": True, "weather_only": True, "season": dict(SEASON)}}

    def test_in_winter_the_grower_is_told_that_no_risk_is_calculated(self):
        said, code = self.report(self.weather_only)
        self.assertEqual(code, 0)
        self.assertEqual(said["status"], "out_of_season")
        text = (
            "Fora del període vegetatiu (2026-04-01 / 2026-09-30) no es calcula el risc de malalties. "
            "Les dades meteorològiques es continuen registrant per a la temporada vinent."
        )
        self.assertEqual((said["send_text"], said["daily_summary"]), (text, text))
        self.assertEqual({item["status"] for item in said["field_reports"]}, {"out_of_season"})
        self.assertEqual(said["media"], [])
        self.assertFalse(said["must_attach_image"])

    def test_a_refresh_that_failed_is_still_a_failure(self):
        failed = lambda *args, **kwargs: {"ok": False, "stderr": "no answer", "output": {"ok": False, "weather_only": True}}
        said, code = self.report(failed)
        self.assertEqual((said["status"], code), ("error", 1))
        self.assertEqual({item["status"] for item in said["field_reports"]}, {"error"})

    def test_a_field_in_its_season_is_reported_and_the_one_at_rest_is_named(self):
        calls = []

        def state(path, today):
            calls.append(path)
            if "field_2" in path:
                return {"plot_path": "/x/plot.png", "latest": {}, "forecast_prediction": {}}
            return None

        said, code = self.report(self.weather_only, state=state, lang="en")
        self.assertEqual((said["status"], code), ("success", 0))
        self.assertEqual(
            said["send_text"],
            "report of the field\n\nNorth: No disease risk is calculated outside the growing season "
            "(2026-04-01 / 2026-09-30). The weather is still recorded for the next season.",
        )
        self.assertEqual([item["status"] for item in said["field_reports"]], ["out_of_season", "success"])


if __name__ == "__main__":
    unittest.main()

    def test_a_stored_report_is_not_given_as_the_answer_for_a_field_at_rest(self):
        # The newest stored hour is the season's last, and a report of that
        # day is stored: it is of another day than the one asked about.
        refreshed, read = [], []
        stored = lambda path, today: read.append(path) or {"plot_path": "/x/plot.png", "latest": {}, "forecast_prediction": {}}
        said, code = self.report(
            lambda *args, **kwargs: refreshed.append(args) or {"ok": True, "output": {}},
            state=stored, rest={"field_1": dict(SEASON), "field_2": dict(SEASON)},
        )
        self.assertEqual((said["status"], code), ("out_of_season", 0))
        self.assertEqual((refreshed, read), ([], []))
        self.assertEqual(said["media"], [])
        self.assertIn("(2026-04-01 / 2026-09-30)", said["send_text"])

    def test_the_season_is_asked_for_the_calendar_day_not_for_the_newest_stored_hour(self):
        asked = []
        with mock.patch.object(BLACK_ROT, "load_params", return_value={"mode": "report"}), \
                mock.patch.object(BLACK_ROT, "repo_path", return_value="/x"), \
                mock.patch.object(BLACK_ROT, "configured_fields", return_value=self.FIELDS), \
                mock.patch.object(BLACK_ROT, "latest_observed_day", return_value="2026-09-30"), \
                mock.patch.object(BLACK_ROT, "language", return_value="en"), \
                mock.patch.object(BLACK_ROT, "fields_at_rest", side_effect=lambda repo, day: asked.append(day) or {
                    "field_1": dict(SEASON), "field_2": dict(SEASON)}), \
                redirect_stdout(io.StringIO()):
            BLACK_ROT.main()
        self.assertEqual(asked, [BLACK_ROT.dt.date.today().isoformat()])

    def test_the_schedulers_own_refresh_is_not_asked_about_the_season(self):
        said, code = self.report(
            self.weather_only, rest=None, force_refresh=True,
        )
        self.assertEqual((said["status"], code), ("out_of_season", 0))

    def test_the_field_agents_answer_tells_which_fields_rest(self):
        answer = json.dumps({"status": "success", "known": True, "fields": {
            "field_1": dict(SEASON), "field_2": {"start": "2026-04-01", "end": "2026-12-31"}}})
        with mock.patch.object(BLACK_ROT.subprocess, "run", return_value=mock.Mock(stdout=answer)):
            self.assertEqual(BLACK_ROT.fields_at_rest("/x", "2026-12-26"), {"field_1": dict(SEASON)})
        with mock.patch.object(BLACK_ROT.subprocess, "run", return_value=mock.Mock(stdout="not an answer")):
            self.assertEqual(BLACK_ROT.fields_at_rest("/x", "2026-12-26"), {})


class RiskModesOutOfSeasonTest(unittest.TestCase):
    def test_the_risk_and_alert_policy_modes_pass_the_same_gate_as_the_reports(self):
        for mode in ("get_current_risk", "evaluate_alert_policy", "package_farmer_alert"):
            self.assertIn(mode, BRIEFING.SEASON_REPORT_MODES)
