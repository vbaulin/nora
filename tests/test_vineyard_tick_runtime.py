import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class VineyardTickRuntimeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.state = self.root / "goidanich/results"
        self.state.mkdir(parents=True)
        scripts = self.root / "scripts"
        scripts.mkdir()
        self.commands = self.root / "commands"
        self.executable(scripts / "vineyard_guard_cron.py", """#!/bin/sh
echo "$*" >> "$TEST_COMMANDS"
exit "${TEST_EXIT:-0}"
""")
        self.executable(scripts / "telegram_outbox_sender.py", """#!/bin/sh
echo delivery >> "$TEST_COMMANDS"
""")
        self.executable(scripts / "date", """#!/bin/sh
case "$1" in
    +%H%M) echo "${TEST_HM:-0900}" ;;
    +%Y-%m-%d) echo "${TEST_DATE:-2026-09-09}" ;;
    +%s) echo "${TEST_EPOCH:-1788944400}" ;;
    *) echo 2026-09-09T09:00:00+02:00 ;;
esac
""")
        env_file = self.root / "telegram.env"
        env_file.touch()
        outbox = self.root / "outbox"
        outbox.mkdir()
        (outbox / "pending.json").write_text(json.dumps({"status": "pending"}))
        self.env = dict(os.environ, PICOCLAW_WORKSPACE=str(self.root),
                        VINEYARD_CRON_LOG=str(self.root / "cron.log"),
                        TELEGRAM_ENV_FILE=str(env_file), PICOCLAW_OUTBOX_DIR=str(outbox),
                        TEST_COMMANDS=str(self.commands), PATH=str(scripts) + os.pathsep + os.environ["PATH"])

    def executable(self, path, text):
        path.write_text(text)
        path.chmod(0o755)

    def tick(self):
        result = subprocess.run(["sh", str(ROOT / "scripts/vineyard_guard_tick.sh")],
                                env=self.env, capture_output=True, text=True, timeout=10)
        commands = self.commands.read_text().splitlines() if self.commands.exists() else []
        return result, commands

    def lock(self, task, pid):
        path = self.state / f".cron_{task}.lock"
        path.mkdir()
        (path / "pid").write_text(str(pid))
        return path

    def test_failed_refresh_still_delivers_pending_messages_and_cleans_locks(self):
        self.env["TEST_EXIT"] = "3"
        result, commands = self.tick()
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertEqual(commands, ["refresh", "delivery"])
        self.assertFalse(list(self.state.glob("*.lock")))
        self.assertFalse(list(self.state.glob("*.done")))
        # The retry interval prevents another heavy refresh on the next tick.
        result, commands = self.tick()
        self.assertEqual(commands.count("refresh"), 1)

    def test_dead_refresh_owner_does_not_block_recovery(self):
        self.lock("refresh", 2147483647)
        result, commands = self.tick()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(commands, ["refresh", "delivery"])
        self.assertTrue((self.state / ".cron_refresh_2026-09-09.done").exists())
        self.assertFalse((self.state / ".cron_refresh.lock").exists())

    def test_live_research_does_not_overlap_daily_refresh(self):
        self.lock("research", os.getpid())
        result, commands = self.tick()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(commands, ["delivery"])

    def test_concurrent_tick_does_not_duplicate_work_or_delivery(self):
        lock = self.lock("tick", os.getpid())
        result, commands = self.tick()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(commands, [])
        self.assertTrue(lock.exists())

    def test_research_failure_does_not_drop_pending_messages(self):
        for task in ("supabase", "refresh", "alert", "proactive"):
            (self.state / f".cron_{task}_2026-09-09.done").touch()
        self.env["TEST_EXIT"] = "4"
        result, commands = self.tick()
        self.assertEqual(result.returncode, 4, result.stderr)
        self.assertEqual(commands, ["research", "delivery"])
        self.assertFalse((self.state / ".cron_research.last").exists())

    def test_successful_research_records_success_and_waits_full_interval(self):
        for task in ("supabase", "refresh", "alert", "proactive"):
            (self.state / f".cron_{task}_2026-09-09.done").touch()
        result, commands = self.tick()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(commands, ["research", "delivery"])
        marker = self.state / ".cron_research.last"
        self.assertTrue(marker.exists(), "Successful research must update .last, not only .attempt")
        self.assertEqual(marker.read_text().strip(), "1788944400")

        self.env["TEST_EPOCH"] = "1788945000"
        result, commands = self.tick()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(commands.count("research"), 1)

        self.env["TEST_EPOCH"] = "1788945300"
        result, commands = self.tick()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(commands.count("research"), 2)
        self.assertEqual(marker.read_text().strip(), "1788945300")

    def test_idle_tick_between_research_cycles_builds_season_history(self):
        for task in ("supabase", "refresh", "alert", "proactive"):
            (self.state / f".cron_{task}_2026-09-09.done").touch()
        result, commands = self.tick()
        self.assertEqual(commands, ["research", "delivery"])
        # Research is not due again for 15 minutes; the next idle tick takes
        # one history step instead, never both in one tick.
        self.env["TEST_EPOCH"] = "1788944700"
        result, commands = self.tick()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(commands, ["research", "delivery", "history", "delivery"])
        self.assertEqual((self.state / ".cron_history.last").read_text().strip(), "1788944700")
        # History is not due for another half hour, research is.
        self.env["TEST_EPOCH"] = "1788945300"
        result, commands = self.tick()
        self.assertEqual(commands[-2:], ["research", "delivery"])
        self.assertEqual(commands.count("history"), 1)

    def daily_duties_done(self):
        for task in ("supabase", "refresh", "alert", "proactive"):
            (self.state / f".cron_{task}_2026-09-09.done").touch()

    def test_the_websites_messages_are_fetched_for_a_person_with_a_chat_of_their_own(self):
        self.daily_duties_done()
        Path(self.env["TELEGRAM_ENV_FILE"]).write_text("TELEGRAM_BOT_TOKEN=x\nTELEGRAM_PERSON_CHAT_ID=4242\n")
        result, commands = self.tick()
        self.assertEqual(result.returncode, 0, result.stderr)
        # One short request, in place of this tick's idle duty.
        self.assertEqual(commands, ["messages", "delivery"])
        # Not again within the half hour: the next tick goes back to research.
        result, commands = self.tick()
        self.assertEqual(commands, ["messages", "delivery", "research", "delivery"])

    def test_without_a_chat_of_their_own_nothing_is_fetched(self):
        self.daily_duties_done()
        for content in ("", "TELEGRAM_CHAT_ID=4242\nTELEGRAM_CHAT_IDS=-100777\n", "TELEGRAM_PERSON_CHAT_ID=\n",
                        "TELEGRAM_PERSON_CHAT_ID=-100777\n", "# TELEGRAM_PERSON_CHAT_ID=4242\n"):
            Path(self.env["TELEGRAM_ENV_FILE"]).write_text(content)
            result, commands = self.tick()
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn("messages", commands, content)

    def test_the_websites_messages_are_not_fetched_at_night(self):
        self.daily_duties_done()
        (self.state / ".cron_proactive_evening_2026-09-09.done").touch()
        Path(self.env["TELEGRAM_ENV_FILE"]).write_text("TELEGRAM_PERSON_CHAT_ID=4242\n")
        for clock in ("2100", "2330", "0000", "0745"):
            self.env["TEST_HM"] = clock
            result, commands = self.tick()
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn("messages", commands, clock)
        self.env["TEST_HM"] = "2055"
        result, commands = self.tick()
        self.assertIn("messages", commands)

    def test_nothing_runs_while_the_clock_is_unset(self):
        # A board that booted without a network still believes it is 1970.
        self.env["TEST_DATE"] = "1970-01-15"
        result, commands = self.tick()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(commands, [])
        self.assertFalse(list(self.state.glob(".cron_*")))

    def test_a_failing_refresh_waits_longer_after_every_failure(self):
        self.env["TEST_EXIT"] = "3"
        start = 1788944400
        ran = []
        for minutes in (0, 15, 30, 45, 60, 75, 90, 105, 120, 135, 150, 165, 180, 195, 210):
            self.env["TEST_EPOCH"] = str(start + minutes * 60)
            before = self.commands.read_text().count("refresh") if self.commands.exists() else 0
            self.tick()
            if self.commands.read_text().count("refresh") > before:
                ran.append(minutes)
        # 15 minutes after the first failure, 30 after the second, then 1 h, 2 h:
        # four tries in three and a half hours where there used to be fifteen.
        self.assertEqual(ran, [0, 15, 45, 105])
        self.assertEqual((self.state / ".cron_refresh.failures").read_text().split()[1], "4")
        # A success clears the count.
        self.env["TEST_EXIT"] = "0"
        self.env["TEST_EPOCH"] = str(start + 400 * 60)
        self.tick()
        self.assertFalse((self.state / ".cron_refresh.failures").exists())

    def test_logs_in_tmp_are_cut_back_and_old_outbox_files_dropped(self):
        log = Path(self.env["VINEYARD_CRON_LOG"])
        log.write_text("".join(f"line {index} {'x' * 120}\n" for index in range(30000)))
        gateway = self.root / "gateway.log"
        gateway.write_text("".join(f"ERR lookup api.telegram.org {index}\n" for index in range(200000)))
        ip_outbox = self.root / "ip_outbox"
        ip_outbox.mkdir()
        outbox = Path(self.env["PICOCLAW_OUTBOX_DIR"])
        week_old = 1788944400 - 9 * 86400
        for path in (ip_outbox / "old_ip_update.json", outbox / "old_briefing.png"):
            path.write_text("old")
            os.utime(path, (week_old, week_old))
        recent = ip_outbox / "recent_ip_update.json"
        recent.write_text("recent")
        self.env.update(PICOCLAW_GATEWAY_LOG=str(gateway), PICOCLAW_IP_OUTBOX_DIR=str(ip_outbox))
        self.lock("tick", os.getpid())  # even while a long duty holds the tick
        result, commands = self.tick()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(commands, [])
        self.assertLess(log.stat().st_size, 400 * 1024)
        self.assertTrue(log.read_text().rstrip().endswith("line 29999 " + "x" * 120))
        self.assertEqual(len(gateway.read_text().splitlines()), 2000)
        self.assertFalse((ip_outbox / "old_ip_update.json").exists())
        self.assertFalse((outbox / "old_briefing.png").exists())
        self.assertTrue(recent.exists())
        self.assertTrue((outbox / "pending.json").exists())
        # Hourly: a second tick five minutes later leaves a regrown log alone.
        log.write_text("".join(f"line {index} {'x' * 120}\n" for index in range(30000)))
        self.env["TEST_EPOCH"] = "1788944700"
        self.tick()
        self.assertGreater(log.stat().st_size, 2 * 1024 * 1024)


if __name__ == "__main__":
    unittest.main()
