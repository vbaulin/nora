import datetime as dt
import importlib.util
import sys
import unittest
from pathlib import Path
from unittest import mock


MODULE_PATH = Path(__file__).resolve().parents[1] / "pico" / "picoclaw.py"
SPEC = importlib.util.spec_from_file_location("picoclaw_proactive_router", MODULE_PATH)
MODULE = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = MODULE
SPEC.loader.exec_module(MODULE)


def tearDownModule():
    sys.modules.pop(SPEC.name, None)


class PicoclawProactiveRoutingTest(unittest.TestCase):
    def test_status_refreshes_evidence_before_reading_memory(self):
        with mock.patch.object(MODULE, "_run_skill", side_effect=[
            {"status": "success", "mode": "tick"},
            {"status": "success", "mode": "status", "facts": []},
        ]) as run_skill:
            result = MODULE._proactive_preflight("Què ha après la placa sobre el camp?")

        self.assertEqual(result["route"], "status")
        self.assertEqual(run_skill.call_count, 2)
        self.assertEqual(run_skill.call_args_list[0].args[1]["mode"], "tick")
        self.assertEqual(run_skill.call_args_list[1].args[1]["mode"], "status")

    def test_a_bare_answer_to_a_pending_question_is_routed_deterministically(self):
        """The board asked; this is the answer; no model should have to guess.

        A real board looped eight times on "Si. Están mojados", exhausted its
        tool budget, and delivered the runtime diagnostic to the farmer.
        """
        with mock.patch.object(MODULE, "_run_skill", side_effect=[
            {"stdout": {"proposal": {"id": 25, "kind": "investigation:leaf_wetness_proxy"}}},
            {"status": "success", "mode": "proposal_context", "written": False},
        ]) as run_skill:
            result = MODULE._proactive_preflight("Si. Están mojados")

        self.assertIsNotNone(result)
        self.assertEqual(result["route"], "proposal_context")
        self.assertEqual(run_skill.call_count, 2)
        next_params = run_skill.call_args_list[0].args[1]
        self.assertEqual(next_params["mode"], "next_proposal")
        self.assertTrue(next_params["only_notified"])
        params = run_skill.call_args.args[1]
        self.assertEqual(params["mode"], "proposal_context")
        self.assertEqual(params["raw_text"], "Si. Están mojados")

    def test_wet_leaf_answer_is_persisted_without_an_llm_round_trip(self):
        with mock.patch.object(MODULE, "_run_skill", side_effect=[
            {"stdout": {"proposal": {"id": 25, "kind": "investigation:leaf_wetness_proxy"}}},
            {
                "status": "success", "mode": "proposal_context", "proposal_id": 25,
                "investigation": {
                    "topic": "leaf_wetness_proxy",
                    "options": ["same_day_canopy_check", "leaf_wetness_sensor"],
                },
            },
            {
                "status": "success", "mode": "record_decision", "proposal_id": 25,
                "field_evidence": {"wet": True, "written_to_model_database": True},
                "autonomous_follow_up": {"verdict": "resolved_local"},
            },
        ]) as run_skill:
            result = MODULE._proactive_preflight("Si. Están mojados")

        self.assertEqual(result["route"], "record_investigation_observation")
        self.assertEqual(run_skill.call_count, 3)
        recorded = run_skill.call_args_list[2].args[1]
        self.assertEqual(recorded["mode"], "record_decision")
        self.assertEqual(recorded["proposal_id"], 25)
        self.assertEqual(recorded["option_id"], "same_day_canopy_check")
        self.assertTrue(recorded["leaf_wet"])
        self.assertEqual(recorded["note"], "Si. Están mojados")
        self.assertNotIn("observed_at", recorded)

    def test_a_bare_answer_with_nothing_pending_is_left_alone(self):
        with mock.patch.object(MODULE, "_run_skill", return_value={"stdout": {"proposal": None}}):
            self.assertIsNone(MODULE._proactive_preflight("Si. Están mojados"))

    def test_a_long_request_is_not_mistaken_for_an_answer(self):
        self.assertFalse(MODULE._looks_like_answer_text(
            "Si us plau expliqueu-me quin risc de mildiu tenim aquesta setmana "
            "i quin producte hauria d'aplicar al camp nord"
        ))

    def test_answers_are_recognised_in_the_three_board_languages(self):
        for answer in (
            "Si. Están mojados", "Sí, mullats", "yes, wet",
            "no", "cap", "ninguna", "fals avís", "falsa alarma",
            "la primera", "d'acord",
        ):
            self.assertTrue(
                MODULE._looks_like_answer_text(answer), f"{answer!r} should read as an answer",
            )

    def test_general_operation_is_drafted_not_written(self):
        with mock.patch.object(MODULE, "_run_skill", return_value={
            "status": "confirmation_required",
            "missing": ["field", "date/time"],
            "written": False,
        }) as run_skill:
            result = MODULE._proactive_preflight("Hem fet la poda avui")

        self.assertEqual(result["route"], "draft_operation")
        params = run_skill.call_args.args[1]
        self.assertEqual(params["mode"], "draft_operation")
        self.assertFalse(params["confirmed"])

    def test_proposal_decision_uses_explicit_reference(self):
        with mock.patch.object(MODULE, "_run_skill", return_value={
            "status": "success", "proposal_id": 42, "decision": "deferred",
        }) as run_skill:
            result = MODULE._proactive_preflight("PF-42: ho deixem per més tard")

        self.assertEqual(result["route"], "record_decision")
        params = run_skill.call_args.args[1]
        self.assertEqual(params["proposal_id"], 42)
        self.assertEqual(params["decision"], "deferred")

    def test_negated_acceptance_fails_closed_to_proposal_context(self):
        with mock.patch.object(MODULE, "_run_skill", return_value={
            "status": "confirmation_required", "proposal_id": 42,
        }) as run_skill:
            result = MODULE._proactive_preflight("PF-42: no accepto")

        self.assertEqual(result["route"], "proposal_context")
        params = run_skill.call_args.args[1]
        self.assertEqual(params["mode"], "proposal_context")
        self.assertNotIn("decision", params)

    def test_conflicting_decision_cues_are_not_persisted(self):
        with mock.patch.object(MODULE, "_run_skill", return_value={
            "status": "confirmation_required", "proposal_id": 42,
        }) as run_skill:
            result = MODULE._proactive_preflight("PF-42: accepto, però més tard")

        self.assertEqual(result["route"], "proposal_context")
        self.assertEqual(run_skill.call_args.args[1]["mode"], "proposal_context")

    def test_proposal_outcome_is_resolved_before_any_decision_write(self):
        with mock.patch.object(MODULE, "_run_skill", return_value={
            "status": "success", "proposal_id": 42,
            "next_route": "farmer-feedback-capture",
        }) as run_skill:
            result = MODULE._proactive_preflight("PF-42: cap símptoma")

        self.assertEqual(result["route"], "proposal_context")
        self.assertEqual(run_skill.call_args.args[1]["mode"], "proposal_context")

    def test_explicit_rejection_is_recorded(self):
        with mock.patch.object(MODULE, "_run_skill", return_value={
            "status": "success", "proposal_id": 42, "decision": "rejected",
        }) as run_skill:
            result = MODULE._proactive_preflight("PF-42: rebutjo la proposta")

        self.assertEqual(result["route"], "record_decision")
        self.assertEqual(run_skill.call_args.args[1]["decision"], "rejected")
        self.assertEqual(run_skill.call_args.args[1]["note"], "PF-42: rebutjo la proposta")

    def test_all_decision_kinds_preserve_the_farmers_exact_note(self):
        cases = (
            ("PF-42: accepto, gràcies", "accepted"),
            ("PF-42: rebutjo la proposta", "rejected"),
            ("PF-42: ho deixem per més tard", "deferred"),
            ("PF-42: corregeixo, era el camp sud", "corrected"),
        )
        for text, expected_decision in cases:
            with self.subTest(text=text):
                with mock.patch.object(MODULE, "_run_skill", return_value={
                    "status": "success", "proposal_id": 42, "decision": expected_decision,
                }) as run_skill:
                    result = MODULE._proactive_preflight(text)
                self.assertEqual(result["route"], "record_decision")
                params = run_skill.call_args.args[1]
                self.assertEqual(params["decision"], expected_decision)
                self.assertEqual(params["note"], text)

    def test_wetness_reply_with_explicit_observation_time_passes_observed_at(self):
        with mock.patch.object(MODULE, "_run_skill", side_effect=[
            {"stdout": {"proposal": {"id": 25, "kind": "investigation:leaf_wetness_proxy"}}},
            {
                "status": "success", "mode": "proposal_context", "proposal_id": 25,
                "investigation": {
                    "topic": "leaf_wetness_proxy",
                    "options": ["same_day_canopy_check", "leaf_wetness_sensor"],
                },
            },
            {
                "status": "success", "mode": "record_decision", "proposal_id": 25,
                "field_evidence": {"wet": True, "written_to_model_database": True},
            },
        ]) as run_skill:
            result = MODULE._proactive_preflight("Ahir al matí estaven mullades")

        self.assertEqual(result["route"], "record_investigation_observation")
        recorded = run_skill.call_args_list[2].args[1]
        self.assertEqual(recorded["decision"], "accepted")
        self.assertTrue(recorded["leaf_wet"])
        self.assertIn("observed_at", recorded)
        observed_date = dt.datetime.fromisoformat(recorded["observed_at"])
        self.assertEqual(observed_date.date(), (dt.datetime.now().astimezone().date() - dt.timedelta(days=1)))
        self.assertEqual(observed_date.hour, 7)

    def test_observed_at_parser_handles_explicit_years_future_dates_and_word_boundaries(self):
        fixed_now = dt.datetime(2026, 12, 26, 17, 0, tzinfo=dt.timezone.utc)
        self.assertEqual(
            MODULE._extract_observed_at("25 de desembre de 2025 estaven humides", now=fixed_now),
            "2025-12-25T12:00:00+00:00",
        )
        self.assertEqual(
            MODULE._extract_observed_at("30 de desembre estaven humides", now=fixed_now),
            "2025-12-30T12:00:00+00:00",
        )
        self.assertEqual(
            MODULE._extract_observed_at("December 25, 2025 humides", now=fixed_now),
            "2025-12-25T12:00:00+00:00",
        )
        self.assertIsNone(
            MODULE._extract_observed_at("2027-01-01 estaven humides", now=fixed_now)
        )
        self.assertIsNone(
            MODULE._extract_observed_at("5 de gener de 2027 estaven humides", now=fixed_now)
        )
        self.assertIsNone(
            MODULE._extract_observed_at("avui a les 20:00 estaven humides", now=fixed_now)
        )
        self.assertEqual(
            MODULE._extract_observed_at("2026-12-20 unitat de mostra", now=fixed_now),
            "2026-12-20T12:00:00+00:00",
        )
        self.assertEqual(
            MODULE._extract_observed_at("2026-12-20 a la nit", now=fixed_now),
            "2026-12-20T21:00:00+00:00",
        )
        offset_now = dt.datetime(
            2026, 12, 26, 17, 0, tzinfo=dt.timezone(dt.timedelta(hours=2)),
        )
        self.assertEqual(
            MODULE._extract_observed_at("ahir al matí", now=offset_now),
            "2026-12-25T07:00:00+02:00",
        )

    def test_wetness_parser_handles_contractions_and_unrelated_negations(self):
        for text in (
            "aren't wet",
            "isn't wet",
            "the leaves don't look wet",
            "les fulles no estan humides",
        ):
            with self.subTest(text=text):
                self.assertFalse(MODULE._leaf_wetness_answer(text))
        for text in ("wet, no doubt", "mullat, sens dubte", "wet, isn't it?"):
            with self.subTest(text=text):
                self.assertTrue(MODULE._leaf_wetness_answer(text))
        for text in (
            "sense pluja, humides",
            "sin lluvia, mojadas",
            "humit",
            "humida",
            "humits",
            "humedo",
            "humeda",
            "humedos",
        ):
            with self.subTest(text=text):
                self.assertTrue(MODULE._leaf_wetness_answer(text))
        self.assertIsNone(MODULE._leaf_wetness_answer("sec? no"))
        self.assertIsNone(MODULE._leaf_wetness_answer("aren't dry"))
        self.assertIsNone(MODULE._leaf_wetness_answer("wet and dry"))
        self.assertIsNone(MODULE._leaf_wetness_answer("no doubt, wet and dry"))
        self.assertIsNone(MODULE._leaf_wetness_answer("humitat alta"))

    def test_wetness_not_stored_is_reported_and_not_routed_as_stored(self):
        cases = (
            {"status": "error", "error": "database unavailable"},
            {"status": "success", "written": False},
            {"status": "success", "field_evidence": {"wet": True}},
            {
                "status": "success",
                "field_evidence": {"wet": True, "written_to_model_database": False},
            },
            {
                "status": "error", "returncode": 3,
                "stdout": {"status": "success", "written": True},
            },
        )
        for record_result in cases:
            with self.subTest(result=record_result):
                with mock.patch.object(MODULE, "_run_skill", side_effect=[
                    {"stdout": {"proposal": {"id": 25, "kind": "investigation:leaf_wetness_proxy"}}},
                    {
                        "status": "success", "mode": "proposal_context", "proposal_id": 25,
                        "investigation": {
                            "topic": "leaf_wetness_proxy",
                            "options": ["same_day_canopy_check", "leaf_wetness_sensor"],
                        },
                    },
                    record_result,
                ]) as run_skill:
                    result = MODULE._proactive_preflight("Si. Están mojados")
                self.assertEqual(result["route"], "proposal_context")
                self.assertIs(result["wetness_stored"], False)
                self.assertEqual(run_skill.call_count, 3)
                self.assertTrue(any(
                    item.get("wetness_stored") is False
                    or item.get("status") == "error"
                    for item in result["results"]
                ))

    def test_observed_at_parser_handles_explicit_dates_and_ignores_plain_answers(self):
        fixed_now = dt.datetime(2026, 12, 26, 17, 0, tzinfo=dt.timezone.utc)
        self.assertEqual(
            MODULE._extract_observed_at("Ahir al matí estaven mullades", now=fixed_now),
            "2026-12-25T07:00:00+00:00",
        )
        self.assertEqual(
            MODULE._extract_observed_at("2026-12-20 06:45 humides", now=fixed_now),
            "2026-12-20T06:45:00+00:00",
        )
        self.assertEqual(
            MODULE._extract_observed_at("25 de desembre estaven humides", now=fixed_now),
            "2026-12-25T12:00:00+00:00",
        )
        self.assertIsNone(MODULE._extract_observed_at("Si. Están mojados", now=fixed_now))

    def test_wetness_parser_handles_negated_humides_and_fails_closed_on_mixed_text(self):
        for text in (
            "No, estan humides",
            "no estan humides",
            "Les fulles no estan humides",
            "No, estan mullades",
            "no están húmedas",
        ):
            with self.subTest(text=text):
                self.assertFalse(MODULE._leaf_wetness_answer(text))
        for text in ("Si, estan humides", "Sí, están húmedas", "Estan mullades"):
            with self.subTest(text=text):
                self.assertTrue(MODULE._leaf_wetness_answer(text))
        for text in (
            "Les fulles estan humides i seques",
            "no estan humides ni seques",
            "no estan seques",
        ):
            with self.subTest(text=text):
                self.assertIsNone(MODULE._leaf_wetness_answer(text))

    def test_wetness_parser_handles_trailing_negations_and_humides_forms(self):
        for text in (
            "mullat? no",
            "mullades? no",
            "estan mullades, no",
            "Estan humides? No",
            "humides no",
            "No, estan humedas",
            "húmedas? no",
            "están húmedas, no",
            "no, no està mullat",
        ):
            with self.subTest(text=text):
                self.assertFalse(MODULE._leaf_wetness_answer(text))
        for text in ("mullat", "Estan humides", "Sí, están húmedas"):
            with self.subTest(text=text):
                self.assertTrue(MODULE._leaf_wetness_answer(text))
        for text in (
            "mullat i sec? no",
            "Estan humides i seques, no",
            "no estan humides ni seques",
        ):
            with self.subTest(text=text):
                self.assertIsNone(MODULE._leaf_wetness_answer(text))

    def test_trailing_negated_wet_answer_is_not_persisted_as_wet(self):
        with mock.patch.object(MODULE, "_run_skill", side_effect=[
            {"stdout": {"proposal": {"id": 25, "kind": "investigation:leaf_wetness_proxy"}}},
            {
                "status": "success", "mode": "proposal_context", "proposal_id": 25,
                "investigation": {
                    "topic": "leaf_wetness_proxy",
                    "options": ["same_day_canopy_check", "leaf_wetness_sensor"],
                },
            },
            {
                "status": "success", "mode": "record_decision", "proposal_id": 25,
                "field_evidence": {"wet": False, "written_to_model_database": True},
                "autonomous_follow_up": {"verdict": "resolved_local"},
            },
        ]) as run_skill:
            result = MODULE._proactive_preflight("mullat? no")

        self.assertEqual(result["route"], "record_investigation_observation")
        recorded = run_skill.call_args_list[2].args[1]
        self.assertEqual(recorded["mode"], "record_decision")
        self.assertFalse(recorded["leaf_wet"])
        self.assertEqual(recorded["note"], "mullat? no")

    def test_nondecision_proposal_reply_resolves_context_instead_of_memory(self):
        with mock.patch.object(MODULE, "_run_skill", return_value={
            "status": "success",
            "proposal_id": 17,
            "next_route": "proactive-field-agent",
            "next_mode": "draft_operation",
            "written": False,
        }) as run_skill:
            result = MODULE._proactive_preflight(
                "PF-17: el vigor sembla equilibrat"
            )

        self.assertEqual(result["route"], "proposal_context")
        params = run_skill.call_args.args[1]
        self.assertEqual(params["mode"], "proposal_context")
        self.assertEqual(params["raw_text"], "PF-17: el vigor sembla equilibrat")

    def test_treatment_feedback_is_not_a_general_operation(self):
        self.assertFalse(MODULE._general_field_operation_intent_text(
            "He aplicat coure contra el míldiu"
        ))
        self.assertIsNone(MODULE._proactive_preflight(
            "He aplicat coure contra el míldiu"
        ))

    def test_current_evidence_guard_accepts_proactive_skill(self):
        response = MODULE.PicoResponse(tool_calls=[
            MODULE.ToolCall(name="proactive-field-agent", args='{"mode":"status"}')
        ])
        self.assertTrue(MODULE._has_current_vineyard_skill_call(response))


if __name__ == "__main__":
    unittest.main()
