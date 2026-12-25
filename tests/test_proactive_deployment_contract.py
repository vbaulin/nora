import subprocess
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class ProactiveDeploymentContractTest(unittest.TestCase):
    def test_board_sync_enforces_skill_self_test_and_observe_gates(self):
        script = (ROOT / "scripts" / "sync_vineyard_board.sh").read_text(encoding="utf-8")
        self.assertIn('grep -q "proactive-field-agent" /tmp/skills.out', script)
        self.assertIn('"mode":"self_test"', script)
        self.assertIn('payload.get("installed") is not True', script)
        self.assertIn('"mode":"observe"', script)
        self.assertIn('proactive-field-agent evidence-only observe check failed', script)
        self.assertIn('proactive-field-agent:proactive_field_agent', script)

    def test_board_sync_copies_what_the_copied_field_programs_need(self):
        """The check of a shared model imports the aggregation program: a board
        that gets one without the other cannot run the check."""
        script = (ROOT / "scripts" / "sync_vineyard_board.sh").read_text(encoding="utf-8")
        for module in ("validate_shared_model.py", "federated_aggregate.py"):
            self.assertIn(f"    {module}", script)

    def test_board_sync_installs_the_domain_neutral_research_engine(self):
        script = (ROOT / "scripts" / "sync_vineyard_board.sh").read_text(encoding="utf-8")
        self.assertIn("research_agent", script)
        self.assertIn("research-agent:research_agent", script)
        self.assertIn('"research_agent": "research-agent"', script)

    def test_the_board_researches_through_the_idle_hours(self):
        """A board with a whole day of idle time should use more than an hour of it."""
        tick = (ROOT / "scripts" / "vineyard_guard_tick.sh").read_text(encoding="utf-8")
        self.assertIn("run_interval()", tick)
        self.assertIn("run_interval research 900", tick)
        # The research cycle must not compete with a duty or catch-up run.
        window = tick.index("run_interval research")
        guard = tick[:window]
        self.assertIn("075[0-9]|08[0-4][0-9]", guard)
        self.assertIn("170[0-9]|171[0-4]", guard)
        self.assertIn('daily_task_ran=0', guard)
        self.assertIn('if [ "$daily_task_ran" -eq 0 ]', guard)
        cron = (ROOT / "scripts" / "vineyard_guard_cron.py").read_text(encoding="utf-8")
        self.assertIn('"research"', cron)
        self.assertIn("def mode_research", cron)
        self.assertIn('"mode": "cycle"', cron)
        self.assertIn('payload.get("status") == "skipped"', cron)
        self.assertIn("evidence has not changed", cron)

    def test_daily_refresh_exposes_climate_to_autonomous_research(self):
        cron = (ROOT / "scripts" / "vineyard_guard_cron.py").read_text(encoding="utf-8")
        self.assertIn("def call_season_climate", cron)
        self.assertIn('"vineyard_season_climate"', cron)
        self.assertIn("research_metrics_written", cron)

    def test_scheduler_recovers_stale_locks_and_cleans_up_failures(self):
        tick = (ROOT / "scripts" / "vineyard_guard_tick.sh").read_text(encoding="utf-8")
        self.assertIn("acquire_lock()", tick)
        self.assertIn("release_lock()", tick)
        self.assertIn('kill -0 "$owner"', tick)
        self.assertIn('if "$@"; then', tick)

    def test_scheduler_catches_up_daily_refresh_and_alert_after_their_start_times(self):
        tick = (ROOT / "scripts" / "vineyard_guard_tick.sh").read_text(encoding="utf-8")
        self.assertIn("local_minute_of_day", tick)
        self.assertIn('"$local_minute_of_day" -ge 480', tick)
        self.assertIn('! done_stamp refresh && ! task_locked supabase', tick)
        # Base intervals as before; retry_wait lengthens them after each failure.
        self.assertIn('&& retry_due refresh "$(retry_wait refresh 900)"', tick)
        self.assertIn('"$local_minute_of_day" -ge 495', tick)
        self.assertIn('done_stamp refresh && ! task_locked refresh', tick)
        self.assertIn('! done_stamp alert && retry_due alert "$(retry_wait alert 300)"', tick)
        self.assertIn("daily_pipeline_locked()", tick)
        self.assertIn("if daily_pipeline_locked; then", tick)

    def test_supabase_scheduler_checks_the_structured_skill_status(self):
        cron = (ROOT / "scripts" / "vineyard_guard_cron.py").read_text(encoding="utf-8")
        wrapper = (ROOT / "skills" / "vineyard_disease_risk" / "run.sh").read_text(encoding="utf-8")
        self.assertIn('payload.get("status") != "success"', cron)
        self.assertIn('if status != "success":', wrapper)
        self.assertIn("sys.exit(1)", wrapper)

    def test_a_farmer_decision_reaches_the_research_engine(self):
        adapter = (ROOT / "skills" / "proactive_field_agent" / "run.py").read_text(encoding="utf-8")
        engine = (ROOT / "skills" / "research_agent" / "engine.py").read_text(encoding="utf-8")
        self.assertIn("def mirror_decision_to_research", adapter)
        self.assertIn("record_external_decision", adapter)
        self.assertIn("def record_external_decision", engine)
        # The echo must never be able to fail a decision the farmer already gave.
        self.assertIn("best effort", adapter.lower())

    def test_autonomous_research_cycle_task_is_generic_and_budgeted(self):
        task = (ROOT / "tasks" / "029_autonomous_research_cycle.yaml").read_text(encoding="utf-8")
        self.assertIn("skill_name: research_agent", task)
        self.assertIn("mode: cycle", task)
        self.assertIn("max_seconds", task)
        self.assertIn("interval_sec", task)
        # The generic cycle must not depend on any single domain.
        for domain_token in ("goidanich", "vineyard", "field_id", "disease"):
            self.assertNotIn(domain_token, task)

    def test_the_vineyard_pack_declares_parameters_not_analyses(self):
        pack = (ROOT / "skills" / "proactive_field_agent" / "pack.py").read_text(encoding="utf-8")
        self.assertIn('"analysis": "threshold_materiality"', pack)
        self.assertIn('"analysis": "ceiling_saturation"', pack)
        self.assertIn('"catalog_sources": catalog_sources', pack)
        self.assertNotIn('"series": ' + "declare_" + "series", pack)
        self.assertNotIn("night_" + "humidity", pack)
        self.assertNotIn("powdery_" + "risk:", pack)
        # A domain pack that ships its own analysis has broken the layering.
        self.assertNotIn('"analyses"', pack)

    def test_board_sync_installs_season_climate_skill_and_discovery_link(self):
        script = (ROOT / "scripts" / "sync_vineyard_board.sh").read_text(encoding="utf-8")
        self.assertIn("vineyard_season_climate", script)
        self.assertIn("vineyard-season-climate:vineyard_season_climate", script)

    def test_busybox_tick_runs_research_after_daily_alert_and_sends_outbox(self):
        script = (ROOT / "scripts" / "vineyard_guard_tick.sh").read_text(encoding="utf-8")
        alert = script.index("run_once alert")
        proactive = script.index('run_once proactive "$SCRIPT" proactive --research')
        sender = script.index('"$SENDER" --once')
        self.assertLess(alert, proactive)
        self.assertIn("done_stamp alert", script[alert:proactive])
        self.assertGreater(sender, 0)

    def test_board_shell_scripts_parse(self):
        proc = subprocess.run(
            [
                "sh",
                "-n",
                str(ROOT / "scripts" / "sync_vineyard_board.sh"),
                str(ROOT / "scripts" / "vineyard_guard_tick.sh"),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))


if __name__ == "__main__":
    unittest.main()
