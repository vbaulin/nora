"""The person a device works for has a chat of their own, and a group is never it."""

import importlib.util
import io
import json
import os
import stat
import sys
import tempfile
import time
import types
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]


def load(name):
    spec = importlib.util.spec_from_file_location(f"{name}_person_chat_test", ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


SENDER = load("telegram_outbox_sender")
CRON = load("vineyard_guard_cron")
PERSON = load("telegram_person")

OWNER, GROWER, GROUP = "1111", "4242", "-1007777"


def local(hour, minute):
    return time.mktime((2027, 1, 5, hour, minute, 0, 0, 0, -1))


class SenderTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.outbox = Path(self.temp.name)
        self.sent = []

        def fake_part(path, token, chat_id, part, method, fields, files, timeout):
            del path, token, part, method, files, timeout
            self.sent.append((chat_id, fields.get("text")))
            return {"ok": True}

        patcher = mock.patch.object(SENDER, "delivery_part", fake_part)
        patcher.start()
        self.addCleanup(patcher.stop)

    def payload(self, name="message", **more):
        path = self.outbox / f"{name}.json"
        path.write_text(json.dumps({
            "status": "pending", "message": "La web\n\nPoda: dia acordat, 5 de gener de 2027.",
            "telegram": {"method": "sendMessage"}, **more,
        }))
        return str(path)

    def person(self, chat_id=GROWER):
        return mock.patch.dict(os.environ, {"TELEGRAM_PERSON_CHAT_ID": chat_id})

    def test_a_group_is_never_a_persons_own_chat(self):
        for chat_id, private in ((GROWER, True), (" 4242 ", True), (GROUP, False), ("", False), (None, False), ("joan", False)):
            self.assertEqual(SENDER.private_chat(chat_id), private, chat_id)
        with self.person(GROUP):
            self.assertIsNone(SENDER.person_chat_id())
        with self.person():
            self.assertEqual(SENDER.person_chat_id(), GROWER)

    def test_a_message_for_the_person_goes_to_their_chat_and_to_nobody_else(self):
        path = self.payload(audience="person")
        with self.person():
            result = SENDER.send_payload_to_recipients(path, "token", [OWNER, GROUP, GROWER])
        self.assertEqual(result["status"], "sent")
        self.assertEqual([chat for chat, _text in self.sent], [GROWER])
        self.assertEqual(self.sent[0][1], "La web\n\nPoda: dia acordat, 5 de gener de 2027.")
        self.assertEqual(result["delivered_chat_ids"], [GROWER])

    def test_the_mark_is_read_from_the_meta_block_too(self):
        path = self.payload(meta={"audience": "person"})
        with self.person():
            SENDER.send_payload_to_recipients(path, "token", [OWNER, GROUP])
        self.assertEqual([chat for chat, _text in self.sent], [GROWER])

    def test_without_a_chat_of_their_own_such_a_message_goes_to_nobody(self):
        for chat_id in ("", GROUP):
            path = self.payload(f"message{len(chat_id)}", audience="person")
            with self.person(chat_id), self.assertRaisesRegex(RuntimeError, "person's own chat"):
                SENDER.send_payload_to_recipients(path, "token", [OWNER, GROUP])
            self.assertEqual(self.sent, [])
            self.assertEqual(json.loads(Path(path).read_text())["status"], "pending")

    def test_an_ordinary_message_still_goes_to_everybody_the_device_writes_to(self):
        path = self.payload()
        with self.person():
            SENDER.send_payload_to_recipients(path, "token", SENDER.resolve_recipients(
                OWNER, [None, SENDER.person_chat_id()], None, include_allow_from=False,
            ))
        self.assertEqual([chat for chat, _text in self.sent], [OWNER, GROWER])

    def test_a_message_that_names_its_hours_waits_for_them(self):
        held = {"send_window": ["08:00", "21:00"]}
        for clock, allowed in (((7, 59), False), ((8, 0), True), ((20, 59), True), ((21, 0), False), ((0, 30), False)):
            self.assertEqual(SENDER.within_send_window(held, local(*clock)), allowed, clock)
        night = {"meta": {"send_window": ["22:00", "06:00"]}}
        for clock, allowed in (((23, 0), True), ((5, 59), True), ((6, 0), False), ((12, 0), False)):
            self.assertEqual(SENDER.within_send_window(night, local(*clock)), allowed, clock)
        # No hours named, or hours nobody can read: it goes at once.
        for payload in ({}, {"send_window": "08:00-21:00"}, {"send_window": ["eight", "nine"]}, {"send_window": ["08:00"]}):
            self.assertTrue(SENDER.within_send_window(payload, local(3, 0)))

    def test_at_night_the_message_is_not_picked_and_in_the_morning_it_is(self):
        path = self.payload(audience="person", send_window=["08:00", "21:00"])
        with mock.patch.object(SENDER.time, "localtime", lambda now=None: time.struct_time((2027, 1, 5, 23, 10, 0, 1, 5, 0))):
            self.assertEqual(SENDER.select_gateway_batch(str(self.outbox)), ([], []))
            with self.person():
                SENDER.send_payload_to_recipients(path, "token", [OWNER])
            self.assertEqual(self.sent, [])
        with mock.patch.object(SENDER.time, "localtime", lambda now=None: time.struct_time((2027, 1, 6, 8, 5, 0, 2, 6, 0))):
            selected, _skipped = SENDER.select_gateway_batch(str(self.outbox))
            self.assertEqual([item[0] for item in selected], [path])
            with self.person():
                SENDER.send_payload_to_recipients(path, "token", [OWNER])
        self.assertEqual([chat for chat, _text in self.sent], [GROWER])


class MessagesDutyTest(unittest.TestCase):
    def run_duty(self, fetched, packaged=None, remembered=None):
        calls = []

        def site_messages(*arguments):
            calls.append(("site_messages", arguments))
            return fetched if arguments[0] == "--fetch" else (remembered or {"ok": True, "stdout": {"status": "ok"}})

        def notify(params):
            calls.append(("notify", params))
            return packaged or {"ok": True, "stdout": {"status": "success"}}

        output = io.StringIO()
        with mock.patch.object(CRON, "call_site_messages", site_messages), \
                mock.patch.object(CRON, "call_farmer_notify", notify), redirect_stdout(output):
            code = CRON.mode_messages(types.SimpleNamespace(outbox="/tmp/outbox"))
        return code, calls, output.getvalue()

    def fetched(self, **more):
        return {"ok": True, "stdout": {
            "status": "ok", "title": "La web", "language": "ca", "count": 2, "message_ids": ["id-1", "id-2"],
            "text": "Poda: dia acordat, 5 de gener de 2027.\n\nVerema de Trepat: dia acordat, 12 de setembre de 2027.",
            **more,
        }}

    def test_new_messages_are_packaged_for_the_persons_own_chat_and_marked(self):
        code, calls, output = self.run_duty(self.fetched())
        self.assertEqual(code, 0)
        self.assertEqual([name for name, _ in calls], ["site_messages", "notify", "site_messages"])
        params = calls[1][1]
        self.assertEqual(params["audience"], "person")
        self.assertEqual(params["send_window"], ["08:00", "21:00"])
        self.assertEqual(params["title"], "La web")
        self.assertEqual(params["message"], (
            "La web\n\nPoda: dia acordat, 5 de gener de 2027.\n\nVerema de Trepat: dia acordat, 12 de setembre de 2027."
        ))
        self.assertNotIn("delivery_group", params)
        self.assertEqual(calls[2][1], ("--handed-over", "id-1,id-2"))
        self.assertIn("2 message(s)", output)

    def test_nothing_new_or_no_key_is_silent(self):
        for stdout in ({"status": "no_key", "count": 0}, {"status": "ok", "count": 0, "message_ids": [], "text": ""}):
            code, calls, output = self.run_duty({"ok": True, "stdout": stdout})
            self.assertEqual((code, output), (0, ""))
            self.assertEqual([name for name, _ in calls], ["site_messages"])

    def test_a_fetch_that_failed_packages_nothing(self):
        code, calls, output = self.run_duty({"ok": False, "stdout": {"status": "failed", "error": "no line"}, "stderr": ""})
        self.assertEqual(code, 1)
        self.assertEqual([name for name, _ in calls], ["site_messages"])
        self.assertIn("could not be fetched", output)

    def test_a_message_that_could_not_be_packaged_is_fetched_again(self):
        code, calls, _output = self.run_duty(self.fetched(), packaged={"ok": False, "stdout": {}, "stderr": "disk full"})
        self.assertEqual(code, 1)
        # Not marked as handed over.
        self.assertEqual([name for name, _ in calls], ["site_messages", "notify"])

    def test_a_message_already_in_the_outbox_is_marked_and_not_sent_twice(self):
        code, calls, _output = self.run_duty(self.fetched(), packaged={"ok": True, "stdout": {"status": "skipped_duplicate"}})
        self.assertEqual(code, 0)
        self.assertEqual(calls[-1][1], ("--handed-over", "id-1,id-2"))


class SetupTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.env_file = self.root / "telegram.env"
        self.config = self.root / "config.json"
        self.sessions = self.root / "sessions"
        self.sessions.mkdir()
        self.env_file.write_text(f"TELEGRAM_BOT_TOKEN=123:secret\nexport TELEGRAM_CHAT_ID={OWNER}\nTELEGRAM_CHAT_IDS=\"{GROUP},{OWNER}\"\n")
        self.config.write_text(json.dumps({
            "version": 1, "channel_list": {"telegram": {"enabled": True, "allow_from": ["owner_name"], "settings": {"proxy": ""}}},
        }))
        for name, value in (("ENV_FILE", str(self.env_file)), ("CONFIG_FILE", str(self.config)), ("SESSIONS_DIR", str(self.sessions))):
            patcher = mock.patch.object(PERSON, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_command(self, *argv):
        output = io.StringIO()
        with redirect_stdout(output):
            PERSON.main(list(argv))
        return json.loads(output.getvalue()), output.getvalue()

    def chat(self, chat_id, hours_ago=0):
        path = self.sessions / f"agent_main_telegram_direct_{chat_id}.meta.json"
        path.write_text("{}")
        moment = time.time() - hours_ago * 3600
        os.utime(path, (moment, moment))

    def values(self):
        return PERSON.env_values(self.env_file.read_text().splitlines())

    def test_status_counts_and_shows_no_number_and_no_name(self):
        self.chat(OWNER)
        result, text = self.run_command("status")
        self.assertEqual(result, {
            "person_chat_set": False, "other_private_chats": 1, "group_chats": 1,
            "people_who_may_talk_to_the_bot": 1, "private_chats_opened_with_the_bot": 1,
        })
        for private in (OWNER, GROUP, "owner_name", "secret"):
            self.assertNotIn(private, text)

    def test_allow_adds_a_person_once_and_keeps_the_rest_of_the_settings(self):
        result, _ = self.run_command("allow", "@joan_vinyes")
        self.assertEqual((result["status"], result["people_who_may_talk_to_the_bot"]), ("allowed", 2))
        config = json.loads(self.config.read_text())
        self.assertEqual(config["channel_list"]["telegram"]["allow_from"], ["owner_name", "joan_vinyes"])
        self.assertEqual(config["channel_list"]["telegram"]["settings"], {"proxy": ""})
        self.assertEqual(config["version"], 1)
        self.assertEqual(stat.S_IMODE(self.config.stat().st_mode), 0o600)
        self.assertEqual(len(list(self.root.glob("config.json.bak.*"))), 1)
        again, _ = self.run_command("allow", "Joan_Vinyes")
        self.assertEqual(again["status"], "already_allowed")
        with self.assertRaises(SystemExit):
            self.run_command("allow", "not a name")

    def test_find_takes_the_one_new_private_chat(self):
        self.chat(OWNER)
        self.chat("9999", hours_ago=24 * 30)
        nobody, _ = self.run_command("find")
        self.assertEqual(nobody["status"], "nobody_yet")
        self.assertNotIn("TELEGRAM_PERSON_CHAT_ID", self.values())
        self.chat(GROWER, hours_ago=1)
        found, text = self.run_command("find")
        self.assertEqual(found, {"status": "set", "person_chat_set": True})
        self.assertNotIn(GROWER, text)
        values = self.values()
        self.assertEqual(values["TELEGRAM_PERSON_CHAT_ID"], GROWER)
        # The other lines are as they were.
        self.assertEqual((values["TELEGRAM_BOT_TOKEN"], values["TELEGRAM_CHAT_ID"]), ("123:secret", OWNER))
        self.assertIn(f"export TELEGRAM_CHAT_ID={OWNER}", self.env_file.read_text())
        self.assertEqual(stat.S_IMODE(self.env_file.stat().st_mode), 0o600)
        self.assertEqual(self.run_command("find")[0]["status"], "already_set")

    def test_find_asks_when_two_people_wrote(self):
        self.chat(GROWER)
        self.chat("5555")
        result, _ = self.run_command("find")
        self.assertEqual((result["status"], result["chats"]), ("several", [GROWER, "5555"]))
        self.assertNotIn("TELEGRAM_PERSON_CHAT_ID", self.values())
        self.run_command("set", "5555")
        self.assertEqual(self.values()["TELEGRAM_PERSON_CHAT_ID"], "5555")

    def test_a_group_cannot_be_set_as_the_persons_chat(self):
        with self.assertRaises(SystemExit):
            self.run_command("set", GROUP)
        self.assertNotIn("TELEGRAM_PERSON_CHAT_ID", self.values())

    def test_drop_groups_leaves_the_private_chats(self):
        result, _ = self.run_command("drop-groups")
        self.assertEqual(result, {"status": "dropped", "group_chats_dropped": 1})
        values = self.values()
        self.assertEqual((values["TELEGRAM_CHAT_ID"], values["TELEGRAM_CHAT_IDS"]), (OWNER, OWNER))
        self.assertEqual(values["TELEGRAM_BOT_TOKEN"], "123:secret")
        self.assertEqual(self.run_command("drop-groups")[0], {"status": "none", "group_chats_dropped": 0})
        self.env_file.write_text(f"TELEGRAM_CHAT_ID={GROUP}\nTELEGRAM_PERSON_CHAT_ID={GROWER}\n")
        self.run_command("drop-groups")
        self.assertEqual(self.values(), {"TELEGRAM_PERSON_CHAT_ID": GROWER})


if __name__ == "__main__":
    unittest.main()
