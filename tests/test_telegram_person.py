from __future__ import annotations

import importlib.util
import json
import os
import stat
import sys
import time
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "telegram_person.py"


def load_person():
    spec = importlib.util.spec_from_file_location("telegram_person_test", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def configure_paths(person, monkeypatch, tmp_path: Path):
    env_file = tmp_path / "telegram.env"
    config_file = tmp_path / "config.json"
    sessions = tmp_path / "sessions"
    monkeypatch.setattr(person, "ENV_FILE", str(env_file))
    monkeypatch.setattr(person, "CONFIG_FILE", str(config_file))
    monkeypatch.setattr(person, "SESSIONS_DIR", str(sessions))
    return env_file, config_file, sessions


def test_allow_adds_user_to_telegram_allow_from(tmp_path: Path, monkeypatch) -> None:
    person = load_person()
    _env, config, _sessions = configure_paths(person, monkeypatch, tmp_path)
    config.write_text(
        json.dumps(
            {"channels": {"telegram": {"allow_from": ["alice", "12345"], "token": "t"}}}
        ),
        encoding="utf-8",
    )

    result = person.allow("@bob")

    assert result["status"] == "allowed"
    assert result["people_who_may_talk_to_the_bot"] == 3
    saved = json.loads(config.read_text(encoding="utf-8"))
    assert saved["channels"]["telegram"]["allow_from"] == ["alice", "12345", "bob"]
    assert saved["channels"]["telegram"]["token"] == "t"
    assert stat.S_IMODE(config.stat().st_mode) == 0o600
    backups = list(tmp_path.glob("config.json.bak.*"))
    assert backups
    assert all(stat.S_IMODE(backup.stat().st_mode) == 0o600 for backup in backups)
    assert person.allow("ALICE")["status"] == "already_allowed"
    assert person.allow("bob")["status"] == "already_allowed"

    with pytest.raises(SystemExit):
        person.allow("not a valid name")
    with pytest.raises(SystemExit):
        person.allow("ab")


def test_allow_requires_telegram_channel(tmp_path: Path, monkeypatch) -> None:
    person = load_person()
    _env, config, _sessions = configure_paths(person, monkeypatch, tmp_path)
    config.write_text(json.dumps({"channels": {}}), encoding="utf-8")
    with pytest.raises(SystemExit):
        person.allow("farmer_joe")


def test_find_records_single_new_private_chat(tmp_path: Path, monkeypatch) -> None:
    person = load_person()
    env_file, _config, sessions = configure_paths(person, monkeypatch, tmp_path)
    env_file.write_text("TELEGRAM_CHAT_ID=999\n# keep this comment\nOTHER=1\n", encoding="utf-8")
    sessions.mkdir()
    (sessions / "agent_main_telegram_direct_555.json").write_text("{}", encoding="utf-8")
    (sessions / "agent_main_telegram_group_-100.json").write_text("{}", encoding="utf-8")

    result = person.find()

    assert result == {"status": "set", "person_chat_set": True}
    lines = env_file.read_text(encoding="utf-8").splitlines()
    assert "TELEGRAM_PERSON_CHAT_ID=555" in lines
    assert "TELEGRAM_CHAT_ID=999" in lines
    assert "# keep this comment" in lines
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
    backups = list(tmp_path.glob("telegram.env.bak.*"))
    assert backups
    assert all(stat.S_IMODE(backup.stat().st_mode) == 0o600 for backup in backups)
    assert person.find()["status"] == "already_set"


def test_find_refuses_ambiguous_or_stale_or_known_chats(tmp_path: Path, monkeypatch) -> None:
    person = load_person()
    env_file, _config, sessions = configure_paths(person, monkeypatch, tmp_path)
    env_file.write_text("TELEGRAM_CHAT_ID=777\n", encoding="utf-8")
    sessions.mkdir()

    assert person.find()["status"] == "nobody_yet"

    old = sessions / "agent_main_telegram_direct_111.json"
    old.write_text("{}", encoding="utf-8")
    stale = time.time() - person.NEW_CHAT_SECONDS - 3600
    os.utime(old, (stale, stale))
    assert person.find()["status"] == "nobody_yet"

    (sessions / "agent_main_telegram_direct_777.json").write_text("{}", encoding="utf-8")
    assert person.find()["status"] == "nobody_yet"

    (sessions / "agent_main_telegram_direct_222.json").write_text("{}", encoding="utf-8")
    (sessions / "agent_main_telegram_direct_333.json").write_text("{}", encoding="utf-8")
    result = person.find()
    assert result["status"] == "several"
    assert result["chats"] == ["222", "333"]
    assert "TELEGRAM_PERSON_CHAT_ID" not in env_file.read_text(encoding="utf-8")


def test_set_person_rejects_groups(tmp_path: Path, monkeypatch) -> None:
    person = load_person()
    env_file, _config, _sessions = configure_paths(person, monkeypatch, tmp_path)
    env_file.write_text("OTHER=1\n", encoding="utf-8")
    with pytest.raises(SystemExit):
        person.set_person("-100123")
    assert env_file.read_text(encoding="utf-8") == "OTHER=1\n"

    result = person.set_person("4242")
    assert result["status"] == "set"
    values = person.env_values(person.read_env())
    assert values["TELEGRAM_PERSON_CHAT_ID"] == "4242"
    assert values["OTHER"] == "1"


def test_drop_groups_removes_only_negative_chat_ids(tmp_path: Path, monkeypatch) -> None:
    person = load_person()
    env_file, _config, _sessions = configure_paths(person, monkeypatch, tmp_path)
    env_file.write_text(
        "# destinations\n"
        "TELEGRAM_PERSON_CHAT_ID=123\n"
        "TELEGRAM_CHAT_ID=456\n"
        "TELEGRAM_CHAT_IDS=\"789,-1001,-1002,  42\"\n"
        "OTHER_VAR=keep\n",
        encoding="utf-8",
    )

    result = person.drop_groups()

    assert result == {"status": "dropped", "group_chats_dropped": 2}
    text = env_file.read_text(encoding="utf-8")
    assert "# destinations" in text
    assert "OTHER_VAR=keep" in text
    values = person.env_values(person.read_env())
    assert values["TELEGRAM_PERSON_CHAT_ID"] == "123"
    assert values["TELEGRAM_CHAT_ID"] == "456"
    assert values["TELEGRAM_CHAT_IDS"] == "789,42"
    assert person.drop_groups() == {"status": "none", "group_chats_dropped": 0}

    env_file.write_text("TELEGRAM_CHAT_IDS=-1,-2\n", encoding="utf-8")
    assert person.drop_groups() == {"status": "dropped", "group_chats_dropped": 2}
    assert "TELEGRAM_CHAT_IDS" not in person.env_values(person.read_env())


def test_status_reports_counts_without_leaking_ids(tmp_path: Path, monkeypatch) -> None:
    person = load_person()
    env_file, config, sessions = configure_paths(person, monkeypatch, tmp_path)
    env_file.write_text(
        "TELEGRAM_PERSON_CHAT_ID=111\n"
        "TELEGRAM_CHAT_ID=111,222\n"
        "TELEGRAM_CHAT_IDS=-333,444\n",
        encoding="utf-8",
    )
    config.write_text(
        json.dumps({"channel_list": {"telegram": {"allow_from": ["alice", "bob"]}}}),
        encoding="utf-8",
    )
    sessions.mkdir()
    (sessions / "agent_main_telegram_direct_111.json").write_text("{}", encoding="utf-8")
    (sessions / "agent_main_telegram_direct_222.json").write_text("{}", encoding="utf-8")

    result = person.status()

    assert result == {
        "person_chat_set": True,
        "other_private_chats": 2,
        "group_chats": 1,
        "people_who_may_talk_to_the_bot": 2,
        "private_chats_opened_with_the_bot": 2,
    }
    assert "111" not in json.dumps(result)
    assert "333" not in json.dumps(result)


def test_write_private_rejects_symlink_target_and_ignores_predictable_paths(
    tmp_path: Path, monkeypatch,
) -> None:
    person = load_person()
    env_file, _config, _sessions = configure_paths(person, monkeypatch, tmp_path)
    victim = tmp_path / "victim.txt"
    victim.write_text("ORIGINAL", encoding="utf-8")
    env_file.symlink_to(victim)
    with pytest.raises(RuntimeError):
        person.set_person("4242")
    assert victim.read_text(encoding="utf-8") == "ORIGINAL"
    assert env_file.is_symlink()
    assert not list(tmp_path.glob("telegram.env.bak.*"))
    assert not list(tmp_path.glob(".*.tmp"))

    env_file.unlink()
    env_file.write_text("KEEP=1\n", encoding="utf-8")
    victim2 = tmp_path / "victim2.txt"
    victim2.write_text("SAFE", encoding="utf-8")
    predictable_new = tmp_path / "telegram.env.new"
    predictable_new.symlink_to(victim2)
    monkeypatch.setattr(person.time, "strftime", lambda _fmt: "20261227_000000")
    predictable_backup = tmp_path / "telegram.env.bak.20261227_000000"
    predictable_backup.symlink_to(victim2)
    assert person.set_person("4242")["status"] == "set"
    assert victim2.read_text(encoding="utf-8") == "SAFE"
    assert predictable_new.is_symlink()
    assert predictable_backup.is_symlink()
    values = person.env_values(person.read_env())
    assert values["TELEGRAM_PERSON_CHAT_ID"] == "4242"
    assert values["KEEP"] == "1"
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
    backups = [path for path in tmp_path.glob("telegram.env.bak.*") if not path.is_symlink()]
    assert len(backups) == 1
    assert stat.S_IMODE(backups[0].stat().st_mode) == 0o600
    assert backups[0].read_text(encoding="utf-8") == "KEEP=1\n"
    assert not list(tmp_path.glob(".telegram.env.*.tmp"))

    directory = tmp_path / "settings-dir"
    directory.mkdir()
    with pytest.raises(RuntimeError):
        person.write_private(str(directory), "text")
    assert directory.is_dir()
