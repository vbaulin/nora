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
    +%H%M) echo 0900 ;;
    +%Y-%m-%d) echo 2026-09-09 ;;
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


if __name__ == "__main__":
    unittest.main()
