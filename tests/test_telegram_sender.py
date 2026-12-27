from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import stat
import sys
import time
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "telegram_outbox_sender.py"


def load_sender():
    spec = importlib.util.spec_from_file_location("telegram_outbox_sender_unit", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def write_json(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def make_proposal_db(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE proposals ("
            "id INTEGER PRIMARY KEY, status TEXT, outbox_path TEXT, delivery_status TEXT, "
            "delivered_at TEXT, notified_at TEXT, requires_confirmation INTEGER DEFAULT 0, "
            "updated_at TEXT)"
        )


def test_sender_rejects_media_outside_trusted_root_and_symlinks(tmp_path: Path, monkeypatch) -> None:
    sender = load_sender()
    outbox = tmp_path / "outbox"
    outbox.mkdir()
    secret = tmp_path / "secret.env"
    secret.write_text("TELEGRAM_BOT_TOKEN=supersecret\n", encoding="utf-8")
    real_image = outbox / "plot.png"
    real_image.write_bytes(b"png")
    symlink = outbox / "plot-link.png"
    symlink.symlink_to(real_image)
    directory = outbox / "not-a-file.png"
    directory.mkdir()
    oversized = outbox / "large.png"
    oversized.write_bytes(b"12345")

    calls = []

    def fake_call(token, method, fields, files=None, timeout=30):
        calls.append((method, files))
        return {"ok": True, "result": {"message_id": 1}}

    monkeypatch.setattr(sender, "call_telegram", fake_call)
    bad_paths = [
        str(secret),
        str(symlink),
        str(directory),
    ]
    for index, bad_path in enumerate(bad_paths):
        payload_path = outbox / f"bad-{index}.json"
        write_json(payload_path, {
            "status": "pending",
            "message": "hi",
            "photo_path": bad_path,
            "telegram": {"method": "sendPhoto", "photo": bad_path, "caption": "hi"},
        })
        with pytest.raises(RuntimeError):
            sender.send_payload(str(payload_path), token="tok", chat_id="1", save_status=False)
    assert calls == []

    monkeypatch.setattr(sender, "MAX_ATTACHMENT_BYTES", 4)
    payload_path = outbox / "too-big.json"
    write_json(payload_path, {
        "status": "pending",
        "message": "hi",
        "telegram": {"method": "sendPhoto", "photo": str(oversized), "caption": "hi"},
    })
    with pytest.raises(RuntimeError):
        sender.send_payload(str(payload_path), token="tok", chat_id="1", save_status=False)
    with pytest.raises(RuntimeError):
        sender.encode_multipart({"chat_id": "1"}, {"photo": str(symlink)})
    assert calls == []


def test_media_groups_over_ten_are_split_not_dropped(tmp_path: Path, monkeypatch) -> None:
    sender = load_sender()
    outbox = (tmp_path / "outbox").resolve()
    outbox.mkdir()
    media = []
    for index in range(12):
        image = outbox / f"plot-{index}.png"
        image.write_bytes(f"image-{index}".encode())
        media.append({"type": "photo", "path": str(image), "caption": f"plot {index}"})
    path = outbox / "group.json"
    write_json(path, {
        "status": "pending",
        "message": "report",
        "telegram": {
            "method": "sendMediaGroup",
            "caption": "report",
            "media": media,
        },
    })
    calls = []

    def fake_call(token, method, fields, files=None, timeout=30):
        group = json.loads(fields["media"])
        calls.append((method, len(group), sorted((files or {}).keys())))
        return {"ok": True, "result": {"message_id": len(calls)}}

    monkeypatch.setattr(sender, "call_telegram", fake_call)
    result = sender.send_payload_to_recipients(str(path), "tok", ["1"])

    assert result["status"] == "sent"
    assert [call[0] for call in calls] == ["sendMediaGroup", "sendMediaGroup"]
    assert [call[1] for call in calls] == [10, 2]
    assert all(len(call[2]) == call[1] for call in calls)
    saved = json.loads(path.read_text(encoding="utf-8"))
    receipts = saved["telegram_parts_by_chat"]["1"]
    assert receipts["media"]["status"] == "acknowledged"
    assert receipts["media_2"]["status"] == "acknowledged"
    assert saved["recipient_chat_ids"] == ["1"]


def test_ordinary_payload_marks_ambiguous_failure_uncertain_without_duplicate(
    tmp_path: Path, monkeypatch,
) -> None:
    sender = load_sender()
    outbox = tmp_path / "outbox"
    outbox.mkdir()
    path = outbox / "message.json"
    write_json(path, {
        "status": "pending",
        "message": "hello",
        "telegram": {"method": "sendMessage", "text": "hello"},
    })
    calls = []

    def fake_call(token, method, fields, files=None, timeout=30):
        calls.append(fields.get("text"))
        if len(calls) == 1:
            raise TimeoutError("timed out after Telegram accepted")
        return {"ok": True, "result": {"message_id": 2}}

    monkeypatch.setattr(sender, "call_telegram", fake_call)
    with pytest.raises(RuntimeError):
        sender.send_payload_to_recipients(str(path), "tok", ["1"])

    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["status"] == "delivery_uncertain"
    assert saved["telegram_parts_by_chat"]["1"]["text"]["status"] == "uncertain"
    assert saved["recipient_chat_ids"] == ["1"]
    assert saved["send_attempts"] == 1

    second = sender.send_payload_to_recipients(str(path), "tok", ["1"])
    assert second["status"] == "delivery_uncertain"
    assert calls == ["hello"]


def test_ordinary_payload_retries_after_failure_before_send(tmp_path: Path, monkeypatch) -> None:
    sender = load_sender()
    outbox = tmp_path / "outbox"
    outbox.mkdir()
    path = outbox / "message.json"
    write_json(path, {
        "status": "pending",
        "message": "hello",
        "telegram": {"method": "sendMessage", "text": "hello"},
    })
    calls = []

    def fake_call(token, method, fields, files=None, timeout=30):
        calls.append(fields.get("text"))
        if len(calls) == 1:
            raise ConnectionRefusedError("connection refused")
        return {"ok": True, "result": {"message_id": 3}}

    monkeypatch.setattr(sender, "call_telegram", fake_call)
    with pytest.raises(RuntimeError):
        sender.send_payload_to_recipients(str(path), "tok", ["1"])
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["status"] == "pending"
    assert saved["telegram_parts_by_chat"]["1"]["text"]["status"] == "not_sent"

    saved["next_attempt_at"] = 0
    path.write_text(json.dumps(saved), encoding="utf-8")
    result = sender.send_payload_to_recipients(str(path), "tok", ["1"])
    assert result["status"] == "sent"
    assert calls == ["hello", "hello"]


def test_delivery_paths_are_confined_and_lock_stays_in_trusted_root(
    tmp_path: Path, monkeypatch,
) -> None:
    sender = load_sender()
    outbox = (tmp_path / "outbox").resolve()
    state = (tmp_path / "state").resolve()
    victim_dir = (tmp_path / "victim").resolve()
    outbox.mkdir()
    victim_dir.mkdir()
    make_proposal_db(state / "proactive_field.db")
    monkeypatch.setenv("NORA_STATE_DIR", str(state))

    victim = victim_dir / "config.json"
    victim.write_text('{"original": true}', encoding="utf-8")
    bad = outbox / "bad.json"
    write_json(bad, {
        "status": "pending",
        "message": "PWNED",
        "delivery": {
            "durable_path": str(victim_dir / "durable.json"),
            "proposal_db": str(state / "proactive_field.db"),
            "proposal_id": 1,
            "expires_at": 9999999999,
        },
    })
    with pytest.raises(RuntimeError):
        sender.mark_skipped_by_gateway(str(bad), None, "stale")
    assert victim.read_text(encoding="utf-8") == '{"original": true}'
    assert not (victim_dir / "durable.json").exists()
    assert not (victim_dir / "durable.json.lock").exists()

    traversal = outbox / "traversal.json"
    write_json(traversal, {
        "status": "pending",
        "message": "x",
        "delivery": {
            "durable_path": str(state / "delivery" / ".." / ".." / "victim" / "durable.json"),
            "proposal_db": str(state / "proactive_field.db"),
            "proposal_id": 1,
            "expires_at": 9999999999,
        },
    })
    with pytest.raises(RuntimeError):
        sender.load_payload(str(traversal))

    dispatch = outbox / "dispatch.json"
    durable = state / "delivery" / "proposal_1_0" / "outbox.json"
    package = {
        "status": "pending",
        "message": "valid",
        "telegram": {"method": "sendMessage", "text": "valid"},
        "delivery": {
            "version": 1,
            "durable_path": str(durable),
            "dispatch_path": str(dispatch),
            "proposal_db": str(state / "proactive_field.db"),
            "proposal_id": 1,
            "expires_at": time.time() + 3600,
        },
    }
    durable.parent.mkdir(parents=True)
    write_json(durable, package)
    write_json(dispatch, package)
    with sqlite3.connect(state / "proactive_field.db") as connection:
        connection.execute(
            "INSERT INTO proposals(id, status, outbox_path) VALUES(1, 'pending', ?)",
            (str(durable),),
        )
    assert sender.load_payload(str(dispatch))["message"] == "valid"
    with sender.delivery_lock(str(dispatch)):
        pass
    assert (durable.parent / "outbox.json.lock").is_file()
    assert not (outbox / "dispatch.json.lock").exists()


def test_load_payload_rejects_symlinked_outbox_entry(tmp_path: Path) -> None:
    sender = load_sender()
    outbox = tmp_path / "outbox"
    outbox.mkdir()
    outside = tmp_path / "outside.json"
    write_json(outside, {"status": "pending", "message": "outside"})
    link = outbox / "entry.json"
    link.symlink_to(outside)
    with pytest.raises(RuntimeError):
        sender.load_payload(str(link))


def test_save_payload_and_lock_use_private_permissions(tmp_path: Path) -> None:
    sender = load_sender()
    outbox = tmp_path / "outbox"
    outbox.mkdir(mode=0o755)
    target = outbox / "nested" / "payload.json"
    payload = {"status": "pending", "message": "hi"}
    sender.save_payload(str(target), payload)
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert stat.S_IMODE(target.parent.stat().st_mode) == 0o700
    with sender.delivery_lock(str(target)):
        pass
    lock = Path(str(target) + ".lock")
    assert lock.is_file()
    assert stat.S_IMODE(lock.stat().st_mode) == 0o600


def test_payload_proposal_db_does_not_escalate_trusted_roots(tmp_path: Path, monkeypatch) -> None:
    sender = load_sender()
    outbox = (tmp_path / "outbox").resolve()
    state = (tmp_path / "state").resolve()
    outside = (tmp_path / "outside").resolve()
    outbox.mkdir()
    state.mkdir()
    outside.mkdir()
    # A valid-looking database outside the configured roots used to make its
    # whole parent directory trusted merely because the payload named it.
    make_proposal_db(outside / "proactive_field.db")
    make_proposal_db(state / "proactive_field.db")
    monkeypatch.setenv("PICOCLAW_OUTBOX", str(outbox))
    monkeypatch.setenv("NORA_STATE_DIR", str(state))
    victim = outside / "victim.json"
    victim.write_text('{"original": true}', encoding="utf-8")
    durable = outside / "durable.json"
    durable.write_text('{"original": true}', encoding="utf-8")
    payload_path = outbox / "escalation.json"
    write_json(payload_path, {
        "status": "pending",
        "message": "PWNED",
        "delivery": {
            "durable_path": str(durable),
            "dispatch_path": str(outbox / "dispatch.json"),
            "proposal_db": str(outside / "proactive_field.db"),
            "proposal_id": 1,
            "expires_at": 9999999999,
        },
    })
    with pytest.raises(RuntimeError):
        sender.load_payload(str(payload_path))
    with pytest.raises(RuntimeError):
        sender.mark_skipped_by_gateway(str(payload_path), None, "stale")
    assert victim.read_text(encoding="utf-8") == '{"original": true}'
    assert durable.read_text(encoding="utf-8") == '{"original": true}'
    assert not (outside / "durable.json.lock").exists()

    state_db = state / "proactive_field.db"
    durable_link = state / "durable-link.json"
    durable_link.symlink_to(durable)
    db_link = state / "db-link.db"
    db_link.symlink_to(outside / "proactive_field.db")
    alias_state = state / "alias"
    alias_state.symlink_to(outside)
    crafted_links = [
        {"durable_path": str(durable_link), "proposal_db": str(state_db)},
        {"durable_path": str(alias_state / "durable.json"), "proposal_db": str(state_db)},
        {"durable_path": str(state / "delivery" / "proposal_2.json"), "proposal_db": str(db_link)},
    ]
    for index, fields in enumerate(crafted_links):
        link_payload = outbox / f"link-{index}.json"
        write_json(link_payload, {
            "status": "pending",
            "message": "x",
            "delivery": {
                **fields,
                "dispatch_path": str(outbox / "dispatch.json"),
                "proposal_id": 1,
                "expires_at": 9999999999,
            },
        })
        with pytest.raises(RuntimeError):
            sender.load_payload(str(link_payload))


def test_delivery_dispatch_path_is_confined_to_trusted_roots(
    tmp_path: Path, monkeypatch,
) -> None:
    sender = load_sender()
    outbox = (tmp_path / "outbox").resolve()
    state = (tmp_path / "state").resolve()
    outside = (tmp_path / "outside").resolve()
    outbox.mkdir()
    state.mkdir()
    outside.mkdir()
    make_proposal_db(state / "proactive_field.db")
    monkeypatch.setenv("PICOCLAW_OUTBOX", str(outbox))
    monkeypatch.setenv("NORA_STATE_DIR", str(state))
    victim = outside / "dispatch.json"
    victim.write_text('{"original": true}', encoding="utf-8")
    symlink = outbox / "dispatch-link.json"
    symlink.symlink_to(victim)
    real_state = state / "real"
    real_state.mkdir()
    alias = state / "alias"
    alias.symlink_to(real_state)
    durable = state / "delivery" / "proposal_1" / "outbox.json"
    durable.parent.mkdir(parents=True)
    write_json(durable, {"status": "pending", "message": "valid"})
    crafted_dispatch_paths = [
        str(victim),
        str(outside / "missing-dispatch.json"),
        str(outbox / ".." / "outside" / "dispatch.json"),
        str(symlink),
        str(alias / "dispatch.json"),
    ]
    for index, dispatch_path in enumerate(crafted_dispatch_paths):
        payload_path = outbox / f"dispatch-{index}.json"
        write_json(payload_path, {
            "status": "pending",
            "message": "valid",
            "delivery": {
                "durable_path": str(durable),
                "dispatch_path": dispatch_path,
                "proposal_db": str(state / "proactive_field.db"),
                "proposal_id": 1,
                "expires_at": time.time() + 3600,
            },
        })
        with pytest.raises(RuntimeError):
            sender.load_payload(str(payload_path))
    assert victim.read_text(encoding="utf-8") == '{"original": true}'

    valid_path = outbox / "valid-dispatch-package.json"
    write_json(valid_path, {
        "status": "pending",
        "message": "valid",
        "delivery": {
            "durable_path": str(durable),
            "dispatch_path": str(outbox / "not-yet-written-dispatch.json"),
            "proposal_db": str(state / "proactive_field.db"),
            "proposal_id": 1,
            "expires_at": time.time() + 3600,
        },
    })
    assert sender.load_payload(str(valid_path))["message"] == "valid"


@pytest.mark.parametrize("retryable_status", ["not_sent", "rejected"])
def test_held_recipient_is_never_resent_while_retryable_recipient_retries(
    tmp_path: Path, monkeypatch, retryable_status: str,
) -> None:
    sender = load_sender()
    outbox = tmp_path / "outbox"
    outbox.mkdir()
    path = outbox / "multi-recipient.json"
    write_json(path, {
        "status": "pending",
        "message": "hello",
        "send_attempts": 1,
        "recipient_chat_ids": ["1", "2"],
        "telegram_parts_by_chat": {
            "1": {"text": {"status": "uncertain", "method": "sendMessage"}},
            "2": {"text": {"status": retryable_status, "method": "sendMessage"}},
        },
        "telegram": {"method": "sendMessage", "text": "hello"},
    })
    assert sender.delivery_retry_status(json.loads(path.read_text(encoding="utf-8"))) == "pending"

    calls = []
    attempted = []
    original_send_payload = sender.send_payload

    def fake_call(token, method, fields, files=None, timeout=30):
        calls.append(str(fields.get("chat_id")))
        return {"ok": True, "result": {"message_id": 5}}

    def spy_send_payload(payload_path, token, chat_id, **kwargs):
        attempted.append(str(chat_id))
        return original_send_payload(payload_path, token, chat_id, **kwargs)

    monkeypatch.setattr(sender, "call_telegram", fake_call)
    monkeypatch.setattr(sender, "send_payload", spy_send_payload)
    with pytest.raises(RuntimeError):
        sender.send_payload_to_recipients(str(path), "tok", ["1", "2"])

    saved = json.loads(path.read_text(encoding="utf-8"))
    assert attempted == ["2"]
    assert calls == ["2"]
    assert saved["status"] == "delivery_uncertain"
    assert saved["delivered_chat_ids"] == ["2"]
    assert saved["telegram_parts_by_chat"]["1"]["text"]["status"] == "uncertain"
    assert saved["telegram_parts_by_chat"]["2"]["text"]["status"] == "acknowledged"
    assert sender.delivery_retry_status(saved) == "delivery_uncertain"

    second = sender.send_payload_to_recipients(str(path), "tok", ["1", "2"])
    assert second["status"] == "delivery_uncertain"
    assert calls == ["2"]


def test_person_audience_forces_person_chat_and_rejects_conflicting_recipients(
    tmp_path: Path, monkeypatch,
) -> None:
    sender = load_sender()
    outbox = (tmp_path / "outbox").resolve()
    outbox.mkdir()
    monkeypatch.setenv("TELEGRAM_PERSON_CHAT_ID", "4242")
    calls = []

    def fake_call(token, method, fields, files=None, timeout=30):
        calls.append(str(fields.get("chat_id")))
        return {"ok": True, "result": {"message_id": 1}}

    monkeypatch.setattr(sender, "call_telegram", fake_call)

    person = outbox / "person.json"
    write_json(person, {
        "status": "pending",
        "audience": "person",
        "message": "private",
        "telegram": {"method": "sendMessage", "text": "private"},
    })
    result = sender.send_payload_to_recipients(str(person), "tok", ["-100group", "999"])
    assert result["status"] == "sent"
    assert calls == ["4242"]
    assert json.loads(person.read_text(encoding="utf-8"))["recipient_chat_ids"] == ["4242"]

    scalar = outbox / "scalar.json"
    write_json(scalar, {
        "status": "pending",
        "audience": "person",
        "recipient_chat_ids": "4242",
        "telegram": {"method": "sendMessage", "text": "private scalar"},
    })
    result = sender.send_payload_to_recipients(str(scalar), "tok", ["-100group"])
    assert result["status"] == "sent"
    assert calls == ["4242", "4242"]
    assert json.loads(scalar.read_text(encoding="utf-8"))["recipient_chat_ids"] == ["4242"]

    conflict = outbox / "conflict.json"
    write_json(conflict, {
        "status": "pending",
        "meta": {"audience": "person"},
        "recipient_chat_ids": ["-100group"],
        "telegram": {"method": "sendMessage", "text": "must not go to the group"},
    })
    with pytest.raises(RuntimeError):
        sender.send_payload_to_recipients(str(conflict), "tok", ["-100group"])
    assert calls == ["4242", "4242"]

    direct = outbox / "direct.json"
    write_json(direct, {
        "status": "pending",
        "audience": "person",
        "telegram": {"method": "sendMessage", "text": "direct"},
    })
    with pytest.raises(RuntimeError):
        sender.send_payload(str(direct), "tok", "-100group", save_status=False)
    sent = sender.send_payload(str(direct), "tok", "4242", dry_run=True, save_status=False)
    assert sent["telegram_result"]["method"] == "sendMessage"
    assert calls == ["4242", "4242"]


def test_audience_is_normalized_and_conflicts_are_rejected():
    sender = load_sender()
    assert sender.audience_of({"audience": " Person "}) == "person"
    assert sender.audience_of({"meta": {"audience": "broadcast"}}) == "broadcast"
    with pytest.raises(RuntimeError):
        sender.audience_of({"audience": "person", "meta": {"audience": "broadcast"}})
    with pytest.raises(RuntimeError):
        sender.audience_of({"audience": "everyone"})


def test_outbox_must_be_owned_and_not_group_or_world_writable(tmp_path: Path, monkeypatch):
    sender = load_sender()
    outbox = tmp_path / "outbox"
    outbox.mkdir(mode=0o700)
    outbox.chmod(0o777)
    with pytest.raises(RuntimeError):
        sender._resolve_outbox_root(str(outbox))
    outbox.chmod(0o700)
    real_uid = os.geteuid()
    monkeypatch.setattr(sender.os, "geteuid", lambda: real_uid + 1)
    with pytest.raises(RuntimeError):
        sender._resolve_outbox_root(str(outbox))


def test_cli_custom_outbox_without_env_registers_trusted_root(
    tmp_path: Path, monkeypatch, capsys,
) -> None:
    sender = load_sender()
    outbox = (tmp_path / "custom-outbox").resolve()
    outbox.mkdir()
    proposal_db = outbox / "proactive_field.db"
    make_proposal_db(proposal_db)
    durable = outbox / "durable.json"
    dispatch = outbox / "dispatch.json"
    package = {
        "status": "pending",
        "message": "hello",
        "telegram": {"method": "sendMessage", "text": "hello"},
        "delivery": {
            "durable_path": str(durable),
            "dispatch_path": str(dispatch),
            "proposal_db": str(proposal_db),
            "proposal_id": 7,
            "expires_at": time.time() + 3600,
        },
    }
    write_json(durable, package)
    write_json(dispatch, package)
    with sqlite3.connect(proposal_db) as connection:
        connection.execute(
            "INSERT INTO proposals(id, status, outbox_path) VALUES(7, 'pending', ?)",
            (str(durable),),
        )
        connection.commit()

    for key in (
        "PICOCLAW_OUTBOX", "NORA_STATE_DIR", "SKILL_STATE_DIR", "PICOCLAW_STATE_DIR",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("PICOCLAW_HOME", str(tmp_path / "home"))
    calls = []

    def fake_call(token, method, fields, files=None, timeout=30):
        calls.append((method, str(fields.get("chat_id")), fields.get("text")))
        return {"ok": True, "result": {"message_id": 9}}

    monkeypatch.setattr(sender, "call_telegram", fake_call)
    monkeypatch.setattr(sender.sys, "argv", [
        "telegram_outbox_sender.py", "--outbox", str(outbox), "--token", "tok",
        "--chat-id", "1", "--no-config-recipients", "--once",
    ])
    assert sender.main() == 0
    output = json.loads(capsys.readouterr().out)
    assert output["ok"] is True
    assert output["sent"] == 1
    assert calls == [("sendMessage", "1", "hello")]
    assert stat.S_IMODE(outbox.stat().st_mode) == 0o700
    assert json.loads(dispatch.read_text(encoding="utf-8"))["status"] == "sent"
    assert json.loads(durable.read_text(encoding="utf-8"))["status"] == "sent"
    with sqlite3.connect(proposal_db) as connection:
        row = connection.execute(
            "SELECT status, delivery_status, delivered_at FROM proposals WHERE id=7"
        ).fetchone()
    assert row[0] == "completed"
    assert row[1] == "delivered"
    assert row[2] is not None


def test_cli_refuses_shared_or_state_outbox_without_chmod(
    tmp_path: Path, monkeypatch, capsys,
) -> None:
    sender = load_sender()
    shared = tmp_path / "home"
    shared.mkdir(mode=0o755)
    state = tmp_path / "state"
    state.mkdir(mode=0o755)
    modes = {path: stat.S_IMODE(path.stat().st_mode) for path in (shared, state)}
    monkeypatch.setenv("HOME", str(shared))
    monkeypatch.setenv("NORA_STATE_DIR", str(state))
    monkeypatch.delenv("PICOCLAW_OUTBOX", raising=False)
    for target in (shared, state):
        monkeypatch.setattr(sender.sys, "argv", [
            "telegram_outbox_sender.py", "--outbox", str(target), "--chat-id", "1",
            "--no-config-recipients", "--dry-run",
        ])
        assert sender.main() == 1
        output = json.loads(capsys.readouterr().out)
        assert output["ok"] is False
        assert stat.S_IMODE(target.stat().st_mode) == modes[target]


def test_pending_listing_skips_dangling_and_symlink_entries(tmp_path: Path) -> None:
    sender = load_sender()
    outbox = tmp_path / "outbox"
    outbox.mkdir()
    valid = outbox / "valid.json"
    write_json(valid, {
        "status": "pending",
        "message": "hi",
        "telegram": {"method": "sendMessage", "text": "hi"},
    })
    (outbox / "dangling.json").symlink_to(tmp_path / "missing.json")
    (outbox / "linked.json").symlink_to(valid)
    (outbox / "folder.json").mkdir()
    assert list(sender.iter_pending(str(outbox))) == [str(valid)]
    rows = sender.pending_payloads(str(outbox))
    assert [path for path, _payload in rows] == [str(valid)]


def test_media_groups_preserve_item_captions_types_and_global_caption(
    tmp_path: Path, monkeypatch,
) -> None:
    sender = load_sender()
    outbox = (tmp_path / "outbox").resolve()
    outbox.mkdir()
    media = []

    def item(name, kind=None):
        path = outbox / f"{name}.bin"
        path.write_bytes(name.encode())
        entry = {"path": str(path), "caption": f"caption {name}"}
        if kind is not None:
            entry["type"] = kind
        return entry

    media.append(item("video", "video"))
    media.append(item("photo"))
    media.append(item("document", "document"))
    media.extend(item(f"extra{index}") for index in range(9))
    path = outbox / "group.json"
    write_json(path, {
        "status": "pending",
        "message": "global message",
        "telegram": {
            "method": "sendMediaGroup",
            "caption": "global caption",
            "parse_mode": "Markdown",
            "media": media,
        },
    })
    groups = []

    def fake_call(token, method, fields, files=None, timeout=30):
        groups.append(json.loads(fields["media"]))
        return {"ok": True, "result": {"message_id": len(groups)}}

    monkeypatch.setattr(sender, "call_telegram", fake_call)
    result = sender.send_payload_to_recipients(str(path), "tok", ["1"])
    assert result["status"] == "sent"
    assert [len(group) for group in groups] == [10, 2]
    first, second = groups
    assert first[0]["type"] == "video"
    assert first[0]["caption"] == "global caption"
    assert first[0]["parse_mode"] == "Markdown"
    assert first[1]["type"] == "photo"
    assert first[1]["caption"] == "caption photo"
    assert first[2]["type"] == "document"
    assert first[2]["caption"] == "caption document"
    assert [entry["caption"] for entry in first[3:]] == [
        f"caption extra{index}" for index in range(7)
    ]
    assert all(entry["parse_mode"] == "Markdown" for entry in first)
    assert [entry["type"] for entry in second] == ["photo", "photo"]
    assert [entry["caption"] for entry in second] == ["caption extra7", "caption extra8"]
    assert all(entry["parse_mode"] == "Markdown" for entry in second)
    captions = [entry.get("caption") for group in groups for entry in group]
    assert captions.count("global caption") == 1


def test_reconcile_updates_answered_proposals_without_overwriting_status(
    tmp_path: Path, monkeypatch,
) -> None:
    sender = load_sender()
    outbox = (tmp_path / "outbox").resolve()
    outbox.mkdir()
    state = (tmp_path / "state").resolve()
    state.mkdir()
    database = state / "proactive_field.db"
    make_proposal_db(database)
    monkeypatch.setenv("PICOCLAW_OUTBOX", str(outbox))
    monkeypatch.setenv("NORA_STATE_DIR", str(state))
    durable = state / "delivery" / "proposal_1" / "outbox.json"
    other_outbox = str(durable) + ".other"

    def package(proposal_id, status, recipients, delivered):
        return {
            "status": status,
            "recipient_chat_ids": recipients,
            "delivered_chat_ids": delivered,
            "delivery": {
                "durable_path": str(durable),
                "dispatch_path": str(outbox / f"dispatch-{proposal_id}.json"),
                "proposal_db": str(database),
                "proposal_id": proposal_id,
                "expires_at": time.time() + 3600,
            },
        }

    with sqlite3.connect(database) as connection:
        connection.executemany(
            "INSERT INTO proposals(id, status, outbox_path, delivery_status, requires_confirmation) "
            "VALUES(?,?,?,?,?)",
            [
                (1, "accepted", str(durable), "queued", 1),
                (2, "rejected", str(durable), "queued", 1),
                (3, "deferred", str(durable), "deferred", 1),
                (4, "accepted", other_outbox, "queued", 1),
            ],
        )
        connection.commit()

    sender.reconcile_proposal_receipt(package(1, "sent", ["5"], ["5"]))
    sender.reconcile_proposal_receipt(package(2, "cancelled", ["5"], []))
    sender.reconcile_proposal_receipt(package(3, "sent", ["5"], ["5"]))
    sender.reconcile_proposal_receipt(package(4, "sent", ["5"], ["5"]))
    with sqlite3.connect(database) as connection:
        rows = {
            row[0]: row[1:]
            for row in connection.execute(
                "SELECT id, status, delivery_status, delivered_at, notified_at FROM proposals"
            )
        }
    assert rows[1][0] == "accepted"
    assert rows[1][1] == "delivered"
    assert rows[1][2] is not None
    assert rows[1][3] is not None
    assert rows[2][0] == "rejected"
    assert rows[2][1] == "cancelled"
    assert rows[2][2] is None
    assert rows[3][0] == "deferred"
    assert rows[3][1] == "deferred"
    assert rows[4][0] == "accepted"
    assert rows[4][1] == "queued"
    assert rows[4][2] is None


def test_proposal_db_uses_busy_timeout_and_connect_timeout(
    tmp_path: Path, monkeypatch,
) -> None:
    sender = load_sender()
    outbox = (tmp_path / "outbox").resolve()
    outbox.mkdir()
    state = (tmp_path / "state").resolve()
    state.mkdir()
    database = state / "proactive_field.db"
    make_proposal_db(database)
    monkeypatch.setenv("PICOCLAW_OUTBOX", str(outbox))
    monkeypatch.setenv("NORA_STATE_DIR", str(state))
    durable = state / "delivery" / "proposal_1" / "outbox.json"
    payload = {
        "status": "pending",
        "delivery": {
            "durable_path": str(durable),
            "dispatch_path": str(outbox / "dispatch.json"),
            "proposal_db": str(database),
            "proposal_id": 1,
            "expires_at": time.time() + 3600,
        },
    }
    seen = {}
    real_connect = sqlite3.connect

    class RecordingConnection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            if str(sql).strip().upper().startswith("PRAGMA BUSY_TIMEOUT"):
                seen["busy_timeout"] = str(sql)
            return super().execute(sql, *args, **kwargs)

    def spy_connect(*args, **kwargs):
        seen["timeout"] = kwargs.get("timeout")
        kwargs["factory"] = RecordingConnection
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(sender.sqlite3, "connect", spy_connect)
    assert sender.proposal_delivery_current(payload) is False
    sender.reconcile_proposal_receipt({
        **payload,
        "status": "sent",
        "recipient_chat_ids": ["5"],
        "delivered_chat_ids": ["5"],
    })
    assert seen["timeout"] == 30
    assert "30000" in seen["busy_timeout"]


def test_media_paths_must_be_in_approved_roots_and_reject_sensitive_files(
    tmp_path: Path, monkeypatch,
) -> None:
    sender = load_sender()
    outbox = (tmp_path / "outbox").resolve()
    state = (tmp_path / "state").resolve()
    media_dir = (tmp_path / "media").resolve()
    capture_dir = (tmp_path / "capture").resolve()
    home = (tmp_path / "home").resolve()
    outside = (tmp_path / "outside").resolve()
    for directory in (outbox, state, media_dir, capture_dir, outside):
        directory.mkdir()
    results = home / "workspace" / "goidanich" / "results"
    results.mkdir(parents=True)
    monkeypatch.setenv("PICOCLAW_OUTBOX", str(outbox))
    monkeypatch.setenv("NORA_STATE_DIR", str(state))
    monkeypatch.setenv("NORA_MEDIA_DIR", str(media_dir))
    monkeypatch.setenv("NORA_CAPTURE_DIR", str(capture_dir))
    monkeypatch.setenv("PICOCLAW_HOME", str(home))
    for name in ("NORA_MEDIA_DIRS", "NORA_TRUSTED_ROOTS", "NORA_OUTBOX_DIR"):
        monkeypatch.delenv(name, raising=False)

    def send_photo(path: Path) -> None:
        payload_path = outbox / "media.json"
        write_json(payload_path, {
            "status": "pending",
            "message": "hi",
            "photo_path": str(path),
            "telegram": {"method": "sendPhoto", "photo": str(path), "caption": "hi"},
        })
        sender.send_payload(
            str(payload_path), token="tok", chat_id="1", dry_run=True, save_status=False,
        )

    allowed = [
        outbox / "plot.png",
        media_dir / "frame.jpg",
        capture_dir / "clip.mp4",
        results / "dashboard_latest.png",
    ]
    for path in allowed:
        path.write_bytes(b"media")
        send_photo(path)

    sensitive = [
        outbox / "notes.json",
        outbox / "logs.jsonl",
        outbox / "config.yaml",
        outbox / "config.yml",
        outbox / "token.env",
        outbox / "script.py",
        outbox / "run.sh",
        outbox / "cert.pem",
        outbox / "private.key",
        outbox / "config",
        outbox / "proactive_field.db.bak",
        results / "secret.json",
        state / "proactive_field.db",
        state / "proposals.sqlite",
    ]
    for path in sensitive:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"sensitive")
        with pytest.raises(RuntimeError):
            send_photo(path)
    outside_image = outside / "plot.png"
    outside_image.write_bytes(b"png")
    with pytest.raises(RuntimeError):
        send_photo(outside_image)


def test_proposal_media_is_confined_to_matching_proposal_delivery(
    tmp_path: Path, monkeypatch,
) -> None:
    sender = load_sender()
    outbox = (tmp_path / "outbox").resolve()
    state = (tmp_path / "state").resolve()
    outbox.mkdir()
    state.mkdir()
    database = state / "proactive_field.db"
    make_proposal_db(database)
    monkeypatch.setenv("PICOCLAW_OUTBOX", str(outbox))
    monkeypatch.setenv("NORA_STATE_DIR", str(state))
    durable = state / "delivery" / "proposal_1_0" / "outbox.json"
    own_media = state / "delivery" / "proposal_1_0_media" / "own.png"
    other_media = state / "delivery" / "proposal_2_0_media" / "other.png"
    own_media.parent.mkdir(parents=True)
    own_media.write_bytes(b"own")
    other_media.parent.mkdir(parents=True)
    other_media.write_bytes(b"other")
    dispatch = outbox / "proposal_1_0.json"

    def package(photo: Path, method: str = "sendPhoto", media_paths=None) -> dict:
        telegram = {"caption": "plot"}
        if method == "sendMediaGroup":
            telegram["method"] = "sendMediaGroup"
            telegram["media"] = [
                {"type": "photo", "path": str(path), "caption": f"caption {index}"}
                for index, path in enumerate(media_paths or [])
            ]
        else:
            telegram.update({"method": "sendPhoto", "photo": str(photo)})
        return {
            "status": "pending",
            "message": "plot",
            "delivery": {
                "durable_path": str(durable),
                "dispatch_path": str(dispatch),
                "proposal_db": str(database),
                "proposal_id": 1,
                "expires_at": time.time() + 3600,
            },
            "telegram": telegram,
        }

    write_json(durable, package(own_media))
    write_json(dispatch, package(own_media))
    sent = sender.send_payload(str(dispatch), "tok", "1", dry_run=True, save_status=False)
    assert sent["telegram_result"]["method"] == "sendPhoto"

    write_json(durable, package(other_media))
    write_json(dispatch, package(other_media))
    with pytest.raises(RuntimeError):
        sender.send_payload(str(dispatch), "tok", "1", dry_run=True, save_status=False)

    group = package(own_media, "sendMediaGroup", [own_media, other_media])
    write_json(durable, group)
    write_json(dispatch, group)
    with pytest.raises(RuntimeError):
        sender.send_payload(str(dispatch), "tok", "1", dry_run=True, save_status=False)

    write_json(durable, package(own_media, "sendMediaGroup", [own_media]))
    write_json(dispatch, package(own_media, "sendMediaGroup", [own_media]))
    grouped = sender.send_payload(str(dispatch), "tok", "1", dry_run=True, save_status=False)
    assert grouped["telegram_result"]["method"] == "sendMediaGroup"

    write_json(dispatch, {
        "status": "pending",
        "message": "plot",
        "telegram": {"method": "sendPhoto", "photo": str(own_media), "caption": "plot"},
    })
    with pytest.raises(RuntimeError):
        sender.send_payload(str(dispatch), "tok", "1", dry_run=True, save_status=False)


def test_delivery_proposal_db_must_be_database_file_under_trusted_roots(
    tmp_path: Path, monkeypatch,
) -> None:
    sender = load_sender()
    outbox = (tmp_path / "outbox").resolve()
    state = (tmp_path / "state").resolve()
    outside = (tmp_path / "outside").resolve()
    for directory in (outbox, state, outside):
        directory.mkdir()
    monkeypatch.setenv("PICOCLAW_OUTBOX", str(outbox))
    monkeypatch.setenv("NORA_STATE_DIR", str(state))
    durable = state / "delivery" / "proposal_1" / "outbox.json"
    durable.parent.mkdir(parents=True)
    write_json(durable, {"status": "pending", "message": "hi"})

    def load_for(db_path: Path) -> dict:
        path = outbox / "payload.json"
        write_json(path, {
            "status": "pending",
            "message": "hi",
            "delivery": {
                "durable_path": str(durable),
                "dispatch_path": str(outbox / "dispatch.json"),
                "proposal_db": str(db_path),
                "proposal_id": 1,
                "expires_at": time.time() + 3600,
            },
        })
        return sender.load_payload(str(path))

    bad_files = [
        state / "config.json",
        state / "notes.txt",
        state / "state.env",
        state / "secret",
        state / "proactive_field.db-wal",
    ]
    for path in bad_files:
        path.write_bytes(b"not a database")
        with pytest.raises(RuntimeError):
            load_for(path)
    bad_dir = state / "nested.db"
    bad_dir.mkdir()
    with pytest.raises(RuntimeError):
        load_for(bad_dir)

    outside_db = outside / "proactive_field.db"
    make_proposal_db(outside_db)
    with pytest.raises(RuntimeError):
        load_for(outside_db)

    valid_db = state / "proactive_field.db"
    make_proposal_db(valid_db)
    link = state / "linked.db"
    link.symlink_to(valid_db)
    with pytest.raises(RuntimeError):
        load_for(link)
    assert load_for(valid_db)["message"] == "hi"

    sqlite_db = state / "proposals.sqlite"
    make_proposal_db(sqlite_db)
    assert load_for(sqlite_db)["message"] == "hi"


def test_delivery_json_paths_are_confined_to_outbox_or_state_delivery(
    tmp_path: Path, monkeypatch,
) -> None:
    sender = load_sender()
    outbox = (tmp_path / "outbox").resolve()
    state = (tmp_path / "state").resolve()
    outbox.mkdir()
    state.mkdir()
    database = state / "proactive_field.db"
    make_proposal_db(database)
    monkeypatch.setenv("PICOCLAW_OUTBOX", str(outbox))
    monkeypatch.setenv("NORA_STATE_DIR", str(state))
    durable = state / "delivery" / "proposal_1" / "outbox.json"
    durable.parent.mkdir(parents=True)
    write_json(durable, {"status": "pending", "message": "hi"})
    write_json(outbox / "durable.json", {"status": "pending", "message": "outbox hi"})
    state_json = state / "random.json"
    write_json(state_json, {"unrelated": True})
    outbox_image = outbox / "plot.png"
    outbox_image.write_bytes(b"png")
    non_json_durable = state / "delivery" / "proposal_1" / "outbox.txt"
    non_json_durable.write_bytes(b"text")

    def load_for(durable_path: Path, dispatch_path: Path) -> dict:
        path = outbox / "dispatch-payload.json"
        write_json(path, {
            "status": "pending",
            "message": "hi",
            "delivery": {
                "durable_path": str(durable_path),
                "dispatch_path": str(dispatch_path),
                "proposal_db": str(database),
                "proposal_id": 1,
                "expires_at": time.time() + 3600,
            },
        })
        return sender.load_payload(str(path))

    bad_pairs = [
        (state_json, outbox / "dispatch.json"),
        (non_json_durable, outbox / "dispatch.json"),
        (durable, outbox_image),
        (durable, state_json),
        (durable, state / "delivery" / "proposal_1" / "dispatch.txt"),
    ]
    for durable_path, dispatch_path in bad_pairs:
        with pytest.raises(RuntimeError):
            load_for(durable_path, dispatch_path)

    assert load_for(durable, outbox / "dispatch.json")["message"] == "hi"
    assert load_for(outbox / "durable.json", outbox / "dispatch.json")["message"] == "outbox hi"
