#!/usr/bin/env python3
"""Deterministic Telegram sender for picoClaw outbox packages.

This bypasses any LLM rewriting. It reads farmer_notify JSON files and sends
exactly the declared Telegram payload.
"""

import argparse
import datetime as dt
import errno
import fcntl
import json
import mimetypes
import os
import re
import socket
import sqlite3
import stat
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from contextlib import closing, contextmanager
from pathlib import Path


MAX_ATTACHMENT_BYTES = 50 * 1024 * 1024
MAX_MEDIA_GROUP = 10
PRIVATE_FILE_MODE = 0o600
PRIVATE_DIR_MODE = 0o700
HELD_PART_STATES = frozenset({"inflight", "uncertain", "permanent_error"})
MEDIA_GROUP_TYPES = frozenset({"photo", "video", "audio", "document"})
PROPOSAL_DB_SUFFIXES = frozenset({".db", ".sqlite", ".sqlite3"})
DELIVERY_JSON_SUFFIX = ".json"
WORKSPACE_MEDIA_DIRS = frozenset({"results", "artifacts"})
SENSITIVE_MEDIA_SUFFIXES = frozenset({
    ".db", ".db-wal", ".db-shm", ".db-journal",
    ".sqlite", ".sqlite3", ".sqlite-wal", ".sqlite-shm", ".sqlite-journal",
    ".sqlite3-wal", ".sqlite3-shm", ".sqlite3-journal", ".sql",
    ".json", ".jsonl", ".ndjson",
    ".yaml", ".yml", ".env", ".toml", ".ini", ".conf", ".cfg",
    ".py", ".pyc", ".pyo", ".sh", ".bash", ".zsh", ".fish", ".pl", ".rb", ".php",
    ".js", ".mjs", ".cjs", ".jsx", ".go", ".rs", ".c", ".h", ".cc", ".cpp",
    ".hpp", ".java", ".kt", ".lua",
    ".pem", ".key", ".crt", ".cer", ".der", ".p12", ".pfx", ".jks", ".ppk",
    ".gpg", ".asc", ".token", ".secret", ".log",
})
SENSITIVE_MEDIA_NAMES = frozenset({
    ".env", "nora.env", "program.yaml", "agent_config.yaml", "equipment.json",
    "proactive_field.db", "proposals.db", "config", "configuration",
    ".netrc", ".npmrc", ".pypirc", ".htpasswd", ".gitconfig",
    ".bash_history", ".zsh_history", "authorized_keys", "known_hosts",
    "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519", "shadow", "passwd", "sudoers",
})
_EXTRA_TRUSTED_ROOTS = []


def _real_path(value):
    return Path(os.path.realpath(os.path.abspath(os.path.expanduser(str(value)))))


def _is_within(path, root):
    try:
        Path(path).relative_to(Path(root))
        return True
    except ValueError:
        return False


def _append_root(roots, value):
    if not value:
        return
    try:
        root = _real_path(value)
    except (OSError, ValueError):
        return
    if root == Path("/"):
        return
    if root not in roots:
        roots.append(root)


def _split_env_paths(name):
    raw = os.environ.get(name) or ""
    parts = raw.replace(",", os.pathsep).split(os.pathsep)
    return [part.strip() for part in parts if part.strip()]


def _configured_state_roots():
    roots = []
    for key in ("NORA_STATE_DIR", "SKILL_STATE_DIR", "PICOCLAW_STATE_DIR"):
        for raw in _split_env_paths(key):
            _append_root(roots, raw)
    home = os.environ.get("PICOCLAW_HOME") or "/root/.picoclaw"
    _append_root(roots, Path(home) / "workspace" / "proactive_field")
    _append_root(roots, "/root/.picoclaw/workspace/proactive_field")
    _append_root(roots, "/opt/nora/state")
    return roots


def _configured_workspace_roots():
    roots = []
    home = os.environ.get("PICOCLAW_HOME") or "/root/.picoclaw"
    _append_root(roots, Path(home) / "workspace")
    _append_root(roots, "/root/.picoclaw/workspace")
    return roots


def _configured_outbox_roots(source_path=None):
    roots = []
    for raw in _EXTRA_TRUSTED_ROOTS:
        _append_root(roots, raw)
    for raw in _split_env_paths("NORA_OUTBOX_DIR"):
        _append_root(roots, raw)
    outbox_values = _split_env_paths("PICOCLAW_OUTBOX")
    for raw in outbox_values or ["/tmp/picoclaw_outbox"]:
        _append_root(roots, raw)
    if source_path is not None:
        _append_root(roots, Path(os.path.abspath(str(source_path))).parent)
    unsafe = _unsafe_outbox_roots()
    return [root for root in roots if root not in unsafe]


def _configured_trusted_roots():
    roots = list(_configured_outbox_roots())
    for root in _configured_state_roots():
        if root not in roots:
            roots.append(root)
    for raw in _split_env_paths("NORA_TRUSTED_ROOTS"):
        _append_root(roots, raw)
    return roots


def _delivery_json_roots(source_path=None):
    roots = list(_configured_outbox_roots(source_path))
    for state in _configured_state_roots():
        _append_root(roots, state / "delivery")
    return roots


def _approved_media_roots(source_path=None, candidate=None):
    roots = list(_configured_outbox_roots(source_path))
    for name in ("NORA_MEDIA_DIR", "NORA_MEDIA_DIRS", "NORA_CAPTURE_DIR"):
        for raw in _split_env_paths(name):
            _append_root(roots, raw)
    for state in _configured_state_roots():
        for sub in ("media", "capture", "delivery"):
            _append_root(roots, state / sub)
    for raw in (
        "/tmp/nora", "/tmp/observations", "/tmp/monitors", "/opt/nora/monitors",
    ):
        _append_root(roots, raw)
    tmp = tempfile.gettempdir()
    for name in ("nora", "observations", "monitors"):
        _append_root(roots, Path(tmp) / name)
    if candidate is not None:
        workspace_root, _anchor = _workspace_media_match(candidate)
        if workspace_root is not None:
            _append_root(roots, workspace_root)
    return roots


def _workspace_media_match(candidate):
    if not isinstance(candidate, (str, os.PathLike)):
        return None, None
    text = os.fspath(candidate)
    if not text or "\x00" in text:
        return None, None
    try:
        real = _real_path(text)
    except (OSError, ValueError):
        return None, None
    for workspace in _configured_workspace_roots():
        if not _is_within(real, workspace):
            continue
        try:
            relative = real.relative_to(workspace)
        except ValueError:
            continue
        for index, part in enumerate(relative.parts[:-1]):
            if part in WORKSPACE_MEDIA_DIRS:
                return workspace.joinpath(*relative.parts[:index + 1]), workspace
    return None, None


def _register_trusted_root(value):
    root = _real_path(value)
    if root not in _EXTRA_TRUSTED_ROOTS:
        _EXTRA_TRUSTED_ROOTS.append(root)
    return root


def _unsafe_outbox_roots():
    roots = set()

    def add(value):
        if not value:
            return
        try:
            roots.add(_real_path(value))
        except (OSError, ValueError):
            return

    for value in (
        "/", "/bin", "/boot", "/dev", "/etc", "/home", "/Library", "/lib",
        "/lib64", "/opt", "/private", "/root", "/sbin", "/System", "/tmp",
        "/usr", "/var", "/Users",
    ):
        add(value)
    add(tempfile.gettempdir())
    add(os.environ.get("HOME"))
    picoclaw_home = os.environ.get("PICOCLAW_HOME") or "/root/.picoclaw"
    add(picoclaw_home)
    add("/root/.picoclaw")
    add(Path(picoclaw_home) / "workspace")
    add("/root/.picoclaw/workspace")
    for key in ("NORA_STATE_DIR", "SKILL_STATE_DIR", "PICOCLAW_STATE_DIR"):
        add(os.environ.get(key))
    add("/opt/nora")
    add("/opt/nora/state")
    add(Path(__file__).resolve().parents[1])
    return roots


def _resolve_outbox_root(value):
    if not isinstance(value, str) or not value.strip():
        raise RuntimeError("outbox must be a non-empty path")
    if "\x00" in value:
        raise RuntimeError("outbox contains an invalid character")
    raw = Path(os.path.expanduser(value.strip()))
    if not raw.is_absolute():
        raw = Path.cwd() / raw
    raw_text = os.path.abspath(str(raw))
    try:
        info = os.lstat(raw_text)
    except FileNotFoundError as exc:
        raise RuntimeError(f"outbox missing: {value}") from exc
    except OSError as exc:
        raise RuntimeError(f"outbox cannot be inspected: {value}: {exc}") from exc
    if stat.S_ISLNK(info.st_mode):
        raise RuntimeError(f"outbox must not be a symlink: {value}")
    if not stat.S_ISDIR(info.st_mode):
        raise RuntimeError(f"outbox is not a directory: {value}")
    if info.st_uid != os.geteuid():
        raise RuntimeError(f"outbox must be owned by the current user: {value}")
    if info.st_mode & 0o022:
        raise RuntimeError(f"outbox must not be group/world writable: {value}")
    real = _real_path(raw_text)
    if real in _unsafe_outbox_roots():
        raise RuntimeError(f"outbox must not be a shared or special directory: {value}")
    return real


def _validate_path_text(value, label):
    if not isinstance(value, str) or not value.strip():
        raise RuntimeError(f"{label} must be a non-empty path")
    if "\x00" in value:
        raise RuntimeError(f"{label} contains an invalid character")
    path = Path(value)
    if not path.is_absolute():
        raise RuntimeError(f"{label} must be an absolute path: {value}")
    if ".." in path.parts:
        raise RuntimeError(f"{label} must not contain '..': {value}")
    return path


def _reject_symlink_components(raw_path, real_root, label):
    raw = Path(raw_path)
    root = Path(real_root)
    parts = raw.parts
    root_parts = root.parts
    if len(parts) >= len(root_parts) and parts[:len(root_parts)] == root_parts:
        prefix_len = len(root_parts)
    else:
        # The caller may have addressed the trusted root through an alias
        # (for example /tmp on a system where it links to /private/tmp).
        # Find the shortest lexical prefix that resolves to the root, then
        # walk the remaining components without following symlinks.
        prefix_len = None
        for index in range(1, len(parts) + 1):
            if _real_path(Path(*parts[:index])) == root:
                prefix_len = index
                break
        if prefix_len is None:
            return
    current = Path(*parts[:prefix_len])
    for part in parts[prefix_len:]:
        current = current / part
        try:
            info = os.lstat(current)
        except OSError:
            return
        if stat.S_ISLNK(info.st_mode):
            raise RuntimeError(f"{label} must not contain symlinks: {current}")


def _trusted_path(value, roots, label, require_exists=False, require_regular=True):
    raw = _validate_path_text(value, label)
    try:
        info = os.lstat(raw)
    except FileNotFoundError:
        info = None
    except OSError as exc:
        raise RuntimeError(f"{label} cannot be inspected: {raw}: {exc}") from exc
    if info is not None:
        if stat.S_ISLNK(info.st_mode):
            raise RuntimeError(f"{label} must not be a symlink: {raw}")
        if require_regular and not stat.S_ISREG(info.st_mode):
            raise RuntimeError(f"{label} must be a regular file: {raw}")
    elif require_exists:
        raise RuntimeError(f"{label} does not exist: {raw}")
    real = _real_path(raw)
    matched = next((root for root in roots if _is_within(real, root)), None)
    if matched is None:
        raise RuntimeError(f"{label} is outside trusted roots: {raw}")
    _reject_symlink_components(raw, matched, label)
    if require_exists and not real.exists():
        raise RuntimeError(f"{label} does not exist: {raw}")
    return real


def _delivery_roots(source_path=None):
    # Database roots come only from configured environment/state/outbox paths
    # and the directory of the outbox file being read; payload fields never
    # extend them.
    roots = list(_configured_trusted_roots())
    if source_path is not None:
        root = _real_path(Path(os.path.abspath(str(source_path))).parent)
        if root not in _unsafe_outbox_roots() and root not in roots:
            roots.append(root)
    return roots


def _trusted_json_path(value, roots, label, require_exists=False):
    real = _trusted_path(
        value, roots, label, require_exists=require_exists, require_regular=True,
    )
    if Path(real).suffix.lower() != DELIVERY_JSON_SUFFIX:
        raise RuntimeError(f"{label} must be a JSON file: {value}")
    return real


def _validated_proposal_db(value, roots):
    database = _trusted_path(
        value, roots, "delivery.proposal_db", require_exists=True, require_regular=True,
    )
    if (
        database.name.startswith(".")
        or database.suffix.lower() not in PROPOSAL_DB_SUFFIXES
    ):
        raise RuntimeError(
            f"delivery.proposal_db must be a database file (.db/.sqlite): {value}"
        )
    try:
        info = os.lstat(database)
    except OSError as exc:
        raise RuntimeError(f"delivery.proposal_db cannot be inspected: {value}: {exc}") from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise RuntimeError(f"delivery.proposal_db must be a regular file: {value}")
    return database


def _delivery_proposal_id(payload):
    delivery = payload.get("delivery")
    if not isinstance(delivery, dict):
        return None
    proposal_id = delivery.get("proposal_id")
    if isinstance(proposal_id, bool) or not isinstance(proposal_id, int):
        return None
    return proposal_id


def _validate_delivery(payload, source_path=None):
    if not isinstance(payload, dict):
        raise RuntimeError("payload must be a JSON object")
    delivery = payload.get("delivery")
    if delivery is None:
        return None
    if not isinstance(delivery, dict):
        raise RuntimeError("payload delivery must be an object")
    proposal_id = delivery.get("proposal_id")
    if isinstance(proposal_id, bool) or not isinstance(proposal_id, int):
        raise RuntimeError("payload delivery.proposal_id must be an integer")
    expires_at = delivery.get("expires_at")
    if isinstance(expires_at, bool) or not isinstance(expires_at, (int, float)):
        raise RuntimeError("payload delivery.expires_at must be a number")
    database = _validated_proposal_db(
        delivery.get("proposal_db"), _delivery_roots(source_path),
    )
    json_roots = _delivery_json_roots(source_path)
    durable = _trusted_json_path(
        delivery.get("durable_path"), json_roots, "delivery.durable_path",
        require_exists=False,
    )
    dispatch = delivery.get("dispatch_path")
    dispatch_text = None
    if dispatch is not None:
        dispatch_text = str(_trusted_json_path(
            dispatch, json_roots, "delivery.dispatch_path", require_exists=False,
        ))
    return {
        "durable_path": str(durable),
        "proposal_db": str(database),
        "proposal_id": proposal_id,
        "expires_at": float(expires_at),
        "dispatch_path": dispatch_text,
    }


def _reject_unsafe_file(path, label):
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise RuntimeError(f"{label} cannot be inspected: {path}: {exc}") from exc
    if stat.S_ISLNK(info.st_mode):
        raise RuntimeError(f"{label} must not be a symlink: {path}")
    if not stat.S_ISREG(info.st_mode):
        raise RuntimeError(f"{label} must be a regular file: {path}")


def _read_json_file(path, label="payload"):
    return_path = os.path.abspath(str(path))
    _reject_unsafe_file(return_path, label)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(return_path, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise RuntimeError(f"{label} must not be a symlink: {return_path}") from exc
        raise
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise RuntimeError(f"{label} must be a regular file: {return_path}")
        with os.fdopen(descriptor, "r", encoding="utf-8") as handle:
            descriptor = None
            payload = json.load(handle)
    finally:
        if descriptor is not None:
            os.close(descriptor)
    if not isinstance(payload, dict):
        raise RuntimeError(f"{label} must contain a JSON object: {return_path}")
    return payload


def _ensure_private_parent(destination):
    parent = Path(os.path.abspath(destination)).parent
    missing = []
    probe = parent
    while not os.path.lexists(probe):
        missing.append(probe)
        next_probe = probe.parent
        if next_probe == probe:
            break
        probe = next_probe
    try:
        existing = os.lstat(probe)
    except FileNotFoundError:
        existing = None
    if existing is not None:
        if stat.S_ISLNK(existing.st_mode) or not stat.S_ISDIR(existing.st_mode):
            raise RuntimeError(f"parent path is not a safe directory: {probe}")
    for component in reversed(missing):
        try:
            os.mkdir(component, PRIVATE_DIR_MODE)
        except FileExistsError:
            info = os.lstat(component)
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
                raise RuntimeError(f"parent path is not a safe directory: {component}")
        else:
            os.chmod(component, PRIVATE_DIR_MODE)
    return parent


def _write_json_atomic(destination, payload):
    destination = os.path.abspath(str(destination))
    _reject_unsafe_file(destination, "payload destination")
    parent = _ensure_private_parent(destination)
    tmp = f"{destination}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(tmp, flags, PRIVATE_FILE_MODE)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            descriptor = None
            json.dump(payload, handle, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, destination)
        os.chmod(destination, PRIVATE_FILE_MODE)
        directory = os.open(str(parent), os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    except BaseException:
        if descriptor is not None:
            os.close(descriptor)
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def split_recipient_values(value):
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        recipients = []
        for item in value:
            recipients.extend(split_recipient_values(item))
        return recipients
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return [str(int(value))]
    return [part for part in re.split(r"[\s,;]+", str(value).strip()) if part]


def _normalize_chat_ids(value, label="recipient_chat_ids"):
    if value is None:
        return []
    if isinstance(value, bool):
        raise RuntimeError(f"{label} must be a chat id or a list of chat ids")
    if isinstance(value, int):
        values = [str(value)]
    elif isinstance(value, str):
        values = split_recipient_values(value)
    elif isinstance(value, (list, tuple)):
        values = []
        for item in value:
            if isinstance(item, bool) or not isinstance(item, (str, int)):
                raise RuntimeError(f"{label} must be a list of chat ids")
            values.extend(split_recipient_values(item))
    else:
        raise RuntimeError(f"{label} must be a chat id or a list of chat ids")
    normalized = []
    seen = set()
    for item in values:
        text = str(item).strip()
        if not text or text in seen:
            continue
        seen.add(text)
        normalized.append(text)
    return normalized


def _safe_chat_ids(value):
    try:
        return _normalize_chat_ids(value)
    except RuntimeError:
        return []


def telegram_channel_configs(config):
    configs = []
    for key in ("channel_list", "channels"):
        channels = config.get(key)
        if isinstance(channels, dict):
            telegram = channels.get("telegram")
            if isinstance(telegram, dict):
                configs.append(telegram)
        elif isinstance(channels, list):
            for item in channels:
                if not isinstance(item, dict):
                    continue
                name = str(item.get("name") or item.get("type") or "").lower()
                if "telegram" in name:
                    configs.append(item)
    return configs


def configured_direct_recipients(config_path):
    try:
        with open(config_path, "r", encoding="utf-8") as handle:
            config = json.load(handle)
    except (OSError, ValueError, TypeError):
        return []
    recipients = []
    for channel in telegram_channel_configs(config):
        settings = channel.get("settings") if isinstance(channel.get("settings"), dict) else {}
        for value in (channel.get("allow_from"), settings.get("allow_from")):
            for recipient in split_recipient_values(value):
                # In a direct Telegram chat the numeric user id is also the chat id.
                # Usernames are valid allow-list entries but are not reliable proactive
                # destinations, so only numeric ids are inferred from allow_from.
                if re.fullmatch(r"\d+", recipient):
                    recipients.append(recipient)
    return recipients


def resolve_recipients(chat_id=None, chat_ids=None, config_path=None, include_allow_from=True):
    recipients = []
    recipients.extend(split_recipient_values(chat_id))
    recipients.extend(split_recipient_values(chat_ids))
    if include_allow_from and config_path:
        recipients.extend(configured_direct_recipients(config_path))
    unique = []
    seen = set()
    for recipient in recipients:
        normalized = str(recipient).strip()
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        unique.append(normalized)
    return unique


PERSON = "person"


def private_chat(chat_id):
    """Whether a chat is one person's own chat with the bot.

    Telegram numbers a person's chat with a positive number, and a group, a
    supergroup or a channel with a negative one.
    """
    return bool(re.fullmatch(r"\d+", str(chat_id or "").strip()))


def person_chat_id():
    """The own chat of the person this device works for, or None.

    The grower of a vineyard, the master of a cellar. It is one line in the
    Telegram settings of the device, TELEGRAM_PERSON_CHAT_ID, and never a group.
    """
    chat_id = str(os.environ.get("TELEGRAM_PERSON_CHAT_ID") or "").strip()
    return chat_id if private_chat(chat_id) else None


def audience_of(payload):
    values = []
    if payload.get("audience") is not None:
        values.append(payload.get("audience"))
    meta = payload.get("meta") if isinstance(payload.get("meta"), dict) else {}
    if meta.get("audience") is not None:
        values.append(meta.get("audience"))
    normalized = set()
    for value in values:
        if not isinstance(value, str):
            raise RuntimeError("audience must be 'person' or 'broadcast'")
        value = value.strip().lower()
        if not value:
            continue
        if value not in {"person", "broadcast"}:
            raise RuntimeError(f"unsupported audience: {value!r}")
        normalized.add(value)
    if len(normalized) > 1:
        raise RuntimeError("conflicting audience markers in payload and meta")
    return next(iter(normalized), "")


def recipients_for(payload, recipients):
    """Who a payload goes to.

    A payload marked for the person goes to that person's own chat and to
    nobody else, whoever else the device writes to. Without such a chat it
    goes to nobody.
    """
    if audience_of(payload) != PERSON:
        return recipients
    chat_id = person_chat_id()
    return [chat_id] if chat_id else []


def minutes_of(clock):
    hours, minutes = str(clock).strip().split(":", 1)
    return int(hours) * 60 + int(minutes)


def within_send_window(payload, now=None):
    """Whether the local hour allows sending a payload that names its hours.

    ``send_window`` is two local times, for example ["08:00", "21:00"]. A
    payload without one may go at any hour, and so may one whose window cannot
    be read: a message must not be lost to a slip in its own header.
    """
    window = payload.get("send_window") or (payload.get("meta") or {}).get("send_window")
    if not isinstance(window, (list, tuple)) or len(window) != 2:
        return True
    try:
        start, end = minutes_of(window[0]), minutes_of(window[1])
    except ValueError:
        return True
    moment = time.localtime(now)
    minute = moment.tm_hour * 60 + moment.tm_min
    return start <= minute < end if start <= end else minute >= start or minute < end


def _read_media_bytes(path):
    path_text = os.path.abspath(str(path))
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path_text, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise RuntimeError(f"media path must not be a symlink: {path_text}") from exc
        raise
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise RuntimeError(f"media path must be a regular file: {path_text}")
        if info.st_size > MAX_ATTACHMENT_BYTES:
            raise RuntimeError(
                f"media file is too large ({info.st_size} bytes, limit {MAX_ATTACHMENT_BYTES}): {path_text}"
            )
        with os.fdopen(descriptor, "rb") as handle:
            descriptor = None
            data = handle.read(MAX_ATTACHMENT_BYTES + 1)
    finally:
        if descriptor is not None:
            os.close(descriptor)
    if len(data) > MAX_ATTACHMENT_BYTES:
        raise RuntimeError(f"media file is too large (limit {MAX_ATTACHMENT_BYTES}): {path_text}")
    return data


def encode_multipart(fields, files):
    boundary = "----picoclaw-" + uuid.uuid4().hex
    body = bytearray()
    for name, value in fields.items():
        body.extend(f"--{boundary}\r\n".encode())
        body.extend(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode())
        body.extend(str(value).encode())
        body.extend(b"\r\n")
    for name, path in files.items():
        filename = os.path.basename(path)
        content_type = mimetypes.guess_type(path)[0] or "application/octet-stream"
        data = _read_media_bytes(path)
        body.extend(f"--{boundary}\r\n".encode())
        body.extend(
            f'Content-Disposition: form-data; name="{name}"; filename="{filename}"\r\n'.encode()
        )
        body.extend(f"Content-Type: {content_type}\r\n\r\n".encode())
        body.extend(data)
        body.extend(b"\r\n")
    body.extend(f"--{boundary}--\r\n".encode())
    return bytes(body), f"multipart/form-data; boundary={boundary}"


def call_telegram(token, method, fields, files=None, timeout=30):
    url = f"https://api.telegram.org/bot{token}/{method}"
    files = files or {}
    if files:
        body, content_type = encode_multipart(fields, files)
        request = urllib.request.Request(url, data=body, headers={"Content-Type": content_type})
    else:
        body = urllib.parse.urlencode(fields).encode()
        request = urllib.request.Request(url, data=body)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8", "replace"))


def call_telegram_json(token, method, payload, timeout=30):
    url = f"https://api.telegram.org/bot{token}/{method}"
    body = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8", "replace"))


def load_payload(path):
    source = os.path.abspath(str(path))
    payload = _read_json_file(source, "payload")
    delivery = _validate_delivery(payload, source_path=source)
    durable = delivery["durable_path"] if delivery else None
    if durable and durable != _real_path(source):
        payload = _read_json_file(durable, "durable payload")
        # Keep the originally named outbox file as the source root: a durable
        # copy lives under the state root, while dispatch_path lives in the
        # outbox the caller loaded.
        _validate_delivery(payload, source_path=source)
    return payload


def save_payload(path, payload):
    source = os.path.abspath(str(path))
    delivery = _validate_delivery(payload, source_path=source)
    destinations = []
    if delivery:
        destinations.append(delivery["durable_path"])
    destinations.append(source)
    unique = []
    seen = set()
    for destination in destinations:
        if destination not in seen:
            seen.add(destination)
            unique.append(destination)
    for destination in unique:
        _write_json_atomic(destination, payload)


@contextmanager
def delivery_lock(path):
    source = os.path.abspath(str(path))
    payload = load_payload(source)
    delivery = _validate_delivery(payload, source_path=source)
    lock_base = delivery["durable_path"] if delivery else os.path.realpath(source)
    lock_path = lock_base + ".lock"
    _reject_unsafe_file(lock_path, "lock file")
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(lock_path, flags, PRIVATE_FILE_MODE)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise RuntimeError(f"lock file must not be a symlink: {lock_path}") from exc
        raise
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise RuntimeError(f"lock file must be a regular file: {lock_path}")
        os.fchmod(descriptor, PRIVATE_FILE_MODE)
        with os.fdopen(descriptor, "a+") as handle:
            descriptor = None
            fcntl.flock(handle, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)
    finally:
        if descriptor is not None:
            os.close(descriptor)


def _open_proposal_db(delivery):
    database = Path(delivery["proposal_db"]).as_uri() + "?mode=rw"
    connection = sqlite3.connect(database, uri=True, timeout=30)
    try:
        connection.execute("PRAGMA busy_timeout=30000")
    except Exception:
        connection.close()
        raise
    return connection


def proposal_delivery_current(payload, source_path=None):
    delivery = _validate_delivery(payload, source_path=source_path)
    if not delivery:
        return True
    with closing(_open_proposal_db(delivery)) as connection:
        row = connection.execute(
            "SELECT status, outbox_path FROM proposals WHERE id=?",
            (delivery["proposal_id"],),
        ).fetchone()
    return bool(row and row[0] == "pending" and row[1] == delivery["durable_path"])


def reconcile_proposal_receipt(payload, source_path=None):
    delivery = _validate_delivery(payload, source_path=source_path)
    if not delivery:
        return
    status = payload.get("status")
    recipients = set(_safe_chat_ids(payload.get("recipient_chat_ids")))
    delivered = set(_safe_chat_ids(payload.get("delivered_chat_ids")))
    complete = status == "sent" and bool(recipients) and recipients <= delivered
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    with closing(_open_proposal_db(delivery)) as connection, connection:
        connection.execute("PRAGMA synchronous=FULL")
        if complete:
            connection.execute(
                "UPDATE proposals SET "
                "delivery_status=CASE WHEN status='deferred' AND COALESCE(delivery_status,'')='deferred' "
                "THEN delivery_status ELSE 'delivered' END, "
                "delivered_at=COALESCE(delivered_at, ?), notified_at=COALESCE(notified_at, ?), "
                "status=CASE WHEN status='pending' THEN "
                "CASE WHEN requires_confirmation=1 THEN 'notified' ELSE 'completed' END "
                "ELSE status END, updated_at=? "
                "WHERE id=? AND outbox_path=? "
                "AND status IN ('pending','notified','accepted','rejected','deferred','corrected') "
                "AND COALESCE(delivery_status,'')<>'delivered'",
                (now, now, now, delivery["proposal_id"], delivery["durable_path"]),
            )
        elif status != "sent":
            connection.execute(
                "UPDATE proposals SET delivery_status=?, updated_at=? "
                "WHERE id=? AND outbox_path=? "
                "AND status IN ('pending','notified','accepted','rejected','deferred','corrected') "
                "AND COALESCE(delivery_status,'') NOT IN ('delivered','deferred') "
                "AND COALESCE(delivery_status,'')<>?",
                (status, now, delivery["proposal_id"], delivery["durable_path"], status),
            )


def delivery_due(payload):
    return float(payload.get("next_attempt_at") or 0) <= time.time() and within_send_window(payload)


def failed_before_send(error):
    reason = error.reason if isinstance(error, urllib.error.URLError) else error
    return isinstance(reason, (socket.gaierror, ConnectionRefusedError)) or (
        isinstance(reason, OSError)
        and reason.errno in {errno.ECONNREFUSED, errno.ENETUNREACH, errno.EHOSTUNREACH}
    )


def _part_states(parts):
    if not isinstance(parts, dict):
        return set()
    states = set()
    for part in parts.values():
        if isinstance(part, dict) and isinstance(part.get("status"), str):
            states.add(part["status"])
    return states


def delivery_retry_status(payload):
    parts_by_chat = payload.get("telegram_parts_by_chat")
    if not isinstance(parts_by_chat, dict):
        parts_by_chat = {}
    recipients = set(_safe_chat_ids(payload.get("recipient_chat_ids")))
    delivered = set(_safe_chat_ids(payload.get("delivered_chat_ids")))
    if recipients:
        outstanding = recipients - delivered
        retryable = any(
            not HELD_PART_STATES.intersection(_part_states(parts_by_chat.get(chat)))
            for chat in outstanding
        )
    else:
        # Without a stored recipient list, any held part still blocks automatic
        # retry; otherwise ordinary payloads could be duplicated after a lost reply.
        retryable = not any(
            HELD_PART_STATES.intersection(_part_states(parts_by_chat.get(chat)))
            for chat in parts_by_chat
        )
    states = set()
    for chat_parts in parts_by_chat.values():
        states.update(_part_states(chat_parts))
    attempts = payload.get("send_attempts", 0)
    if attempts >= 8:
        if states & {"inflight", "uncertain"}:
            return "delivery_uncertain"
        return "delivery_failed"
    if retryable:
        return "pending"
    # Only held/uncertain recipients remain: keep the uncertainty visible so
    # they are not retried in a loop.
    if states & {"inflight", "uncertain"}:
        return "delivery_uncertain"
    if "permanent_error" in states:
        return "delivery_failed"
    return "pending"


def _reject_sensitive_media(real, label, raw):
    name = Path(real).name
    lowered = name.lower()
    if not lowered or lowered.startswith(".") or lowered in SENSITIVE_MEDIA_NAMES:
        raise RuntimeError(f"{label} must not be a hidden or sensitive file: {raw}")
    parts = lowered.split(".")
    forbidden = [
        f".{part}" for part in parts[1:] if f".{part}" in SENSITIVE_MEDIA_SUFFIXES
    ]
    if forbidden:
        raise RuntimeError(
            f"{label} has a forbidden file type ({forbidden[-1]}): {raw}"
        )


def _reject_cross_proposal_media(real, proposal_id, label):
    target = Path(real)
    for state in _configured_state_roots():
        delivery_root = _real_path(state / "delivery")
        if not _is_within(target, delivery_root):
            continue
        try:
            relative = target.relative_to(delivery_root)
        except ValueError:
            continue
        first = relative.parts[0] if relative.parts else ""
        prefix = f"proposal_{proposal_id}" if proposal_id is not None else None
        if prefix and (first == prefix or first.startswith(prefix + "_")):
            return
        if proposal_id is None:
            raise RuntimeError(
                f"{label} is inside a proposal delivery directory without a delivery: {real}"
            )
        raise RuntimeError(f"{label} belongs to a different proposal: {real}")


def _validated_media_path(path, roots, label="media path", proposal_id=None):
    real = _trusted_path(path, roots, label, require_exists=True, require_regular=True)
    workspace_root, workspace_anchor = _workspace_media_match(path)
    if (
        workspace_root is not None
        and workspace_anchor is not None
        and _is_within(real, workspace_root)
    ):
        _reject_symlink_components(_validate_path_text(path, label), workspace_anchor, label)
    _reject_sensitive_media(real, label, path)
    _reject_cross_proposal_media(real, proposal_id, label)
    try:
        info = os.lstat(real)
    except OSError as exc:
        raise RuntimeError(f"{label} cannot be inspected: {path}: {exc}") from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise RuntimeError(f"{label} must be a regular file: {path}")
    if info.st_size > MAX_ATTACHMENT_BYTES:
        raise RuntimeError(
            f"{label} is too large ({info.st_size} bytes, limit {MAX_ATTACHMENT_BYTES}): {path}"
        )
    return str(real)


def delivery_part(path, token, chat_id, part, method, fields, files, timeout):
    payload = load_payload(path)
    receipts = payload.setdefault("telegram_parts_by_chat", {})
    if not isinstance(receipts, dict):
        receipts = {}
        payload["telegram_parts_by_chat"] = receipts
    chat_receipts = receipts.setdefault(str(chat_id), {})
    if not isinstance(chat_receipts, dict):
        chat_receipts = {}
        receipts[str(chat_id)] = chat_receipts
    previous = chat_receipts.get(part)
    if not isinstance(previous, dict):
        previous = {}
    if previous.get("status") == "acknowledged":
        return previous["result"]
    if previous.get("status") in HELD_PART_STATES:
        raise RuntimeError("delivery part requires review; it will not be resent automatically")
    if payload.get("delivery") and not proposal_delivery_current(payload, source_path=path):
        raise RuntimeError("proposal is no longer pending")
    chat_receipts[part] = {"status": "inflight", "method": method}
    save_payload(path, payload)
    try:
        result = call_telegram(token, method, fields, files, timeout=timeout)
    except urllib.error.HTTPError as exc:
        # An explicit Telegram rejection is distinguishable from a lost reply.
        try:
            result = json.loads(exc.read().decode("utf-8"))
        except (ValueError, OSError):
            result = {}
        if result.get("ok") is not False or exc.code >= 500:
            chat_receipts[part]["status"] = "uncertain"
            save_payload(path, payload)
            raise
    except Exception as exc:
        chat_receipts[part]["status"] = "not_sent" if failed_before_send(exc) else "uncertain"
        save_payload(path, payload)
        raise
    if result.get("ok") is True:
        chat_receipts[part] = {"status": "acknowledged", "method": method, "result": result}
        save_payload(path, payload)
        return result
    code = int(result.get("error_code") or 0)
    chat_receipts[part] = {
        "status": "rejected" if code == 429 else "permanent_error",
        "method": method, "result": result,
    }
    if code == 429:
        retry_after = max(300, int((result.get("parameters") or {}).get("retry_after") or 0))
        payload["next_attempt_at"] = time.time() + retry_after
    save_payload(path, payload)
    raise RuntimeError(f"Telegram rejected delivery part (code {code})")


def send_payload(path, token, chat_id, dry_run=False, timeout=90, save_status=True):
    payload = load_payload(path)
    if audience_of(payload) == PERSON:
        person = person_chat_id()
        if not person or str(chat_id).strip() != person:
            raise RuntimeError("this message is for the person's own chat, and cannot be sent elsewhere")
    if payload.get("delivery") and save_status and not dry_run:
        return send_payload_to_recipients(path, token, [chat_id], timeout=timeout)
    telegram = payload.get("telegram") or {}
    method = telegram.get("method") or ("sendPhoto" if payload.get("photo_path") else "sendMessage")
    caption = telegram.get("caption") or payload.get("message") or ""
    photo = telegram.get("photo") or payload.get("photo_path") or payload.get("attachment_path")
    media = telegram.get("media") or payload.get("media") or payload.get("attachments") or []
    if "text_after_photo" in telegram:
        text_after_photo = telegram.get("text_after_photo") or ""
    elif "text_after_photo" in payload:
        text_after_photo = payload.get("text_after_photo") or ""
    else:
        text_after_photo = ""
    proposal_id = _delivery_proposal_id(payload)

    def validate_media(value, label):
        return _validated_media_path(
            value,
            _approved_media_roots(source_path=path, candidate=value),
            label,
            proposal_id=proposal_id,
        )

    results = []

    if method == "sendMediaGroup" and media:
        usable = []
        for item in media:
            item_path = item.get("path") if isinstance(item, dict) else str(item)
            if not item_path:
                continue
            usable.append((item, validate_media(item_path, "media item path")))
        if not usable:
            raise RuntimeError(f"{path}: sendMediaGroup requested but no usable media paths are present")
        groups = [
            usable[start:start + MAX_MEDIA_GROUP]
            for start in range(0, len(usable), MAX_MEDIA_GROUP)
        ]
        for group_index, group_items in enumerate(groups, start=1):
            part_name = "media" if group_index == 1 else f"media_{group_index}"
            group = []
            files = {}
            for index, (item, item_path) in enumerate(group_items):
                attach_name = f"photo{index}"
                item_type = item.get("type") if isinstance(item, dict) else None
                if not isinstance(item_type, str):
                    item_type = ""
                item_type = item_type.strip().lower()
                if item_type not in MEDIA_GROUP_TYPES:
                    item_type = "photo"
                media_item = {
                    "type": item_type,
                    "media": f"attach://{attach_name}",
                }
                item_caption = item.get("caption") if isinstance(item, dict) else ""
                if not isinstance(item_caption, str):
                    item_caption = ""
                if group_index == 1 and index == 0:
                    chosen_caption = caption or item_caption
                else:
                    chosen_caption = item_caption
                if chosen_caption:
                    media_item["caption"] = chosen_caption
                    if telegram.get("parse_mode"):
                        media_item["parse_mode"] = telegram["parse_mode"]
                group.append(media_item)
                files[attach_name] = item_path
            fields = {"chat_id": chat_id, "media": json.dumps(group)}
            if dry_run:
                result = {
                    "ok": True, "dry_run": True, "method": "sendMediaGroup",
                    "media_count": len(group), "group": group_index,
                }
            else:
                result = delivery_part(
                    path, token, chat_id, part_name, "sendMediaGroup", fields, files, timeout,
                )
            results.append(result)
        if text_after_photo:
            fields = {"chat_id": chat_id, "text": text_after_photo}
            if telegram.get("parse_mode"):
                fields["parse_mode"] = telegram["parse_mode"]
            if dry_run:
                followup = {"ok": True, "dry_run": True, "method": "sendMessage", "text_after_photo": True}
            else:
                followup = delivery_part(path, token, chat_id, "text", "sendMessage", fields, None, timeout)
            results.append(followup)
    elif method == "sendPhoto":
        if not photo:
            raise RuntimeError(f"{path}: sendPhoto requested but no photo path is present")
        photo_path = validate_media(photo, "photo path")
        fields = {"chat_id": chat_id, "caption": caption}
        if telegram.get("parse_mode"):
            fields["parse_mode"] = telegram["parse_mode"]
        if dry_run:
            result = {"ok": True, "dry_run": True, "method": "sendPhoto", "photo": photo}
        else:
            result = delivery_part(
                path, token, chat_id, "media", "sendPhoto", fields, {"photo": photo_path}, timeout,
            )
        results.append(result)
        if text_after_photo and text_after_photo != caption:
            fields = {"chat_id": chat_id, "text": text_after_photo}
            if telegram.get("parse_mode"):
                fields["parse_mode"] = telegram["parse_mode"]
            if dry_run:
                followup = {"ok": True, "dry_run": True, "method": "sendMessage", "text_after_photo": True}
            else:
                followup = delivery_part(path, token, chat_id, "text", "sendMessage", fields, None, timeout)
            results.append(followup)
    else:
        text = telegram.get("text") or payload.get("message") or caption
        fields = {"chat_id": chat_id, "text": text}
        if telegram.get("parse_mode"):
            fields["parse_mode"] = telegram["parse_mode"]
        if dry_run:
            result = {"ok": True, "dry_run": True, "method": "sendMessage"}
        else:
            result = delivery_part(path, token, chat_id, "text", "sendMessage", fields, None, timeout)
        results.append(result)

    if not dry_run and save_status:
        payload = load_payload(path)
        payload["status"] = "sent" if all(result.get("ok") for result in results) else "error"
        payload["telegram_result"] = results[0] if len(results) == 1 else results
        save_payload(path, payload)
    else:
        payload["telegram_result"] = results[0] if len(results) == 1 else results
    return payload


def send_payload_to_recipients(path, token, recipients, dry_run=False, timeout=90):
    if dry_run:
        return _send_payload_to_recipients(path, token, recipients, True, timeout)
    with delivery_lock(path):
        payload = load_payload(path)
        if payload.get("status") == "sent":
            reconcile_proposal_receipt(payload, source_path=path)
            return payload
        if payload.get("status") != "pending" or not delivery_due(payload):
            return payload
        if payload.get("delivery"):
            if not proposal_delivery_current(payload, source_path=path):
                payload["status"] = "cancelled"
            elif time.time() >= float(payload["delivery"]["expires_at"]):
                payload["status"] = "expired"
            if payload["status"] != "pending":
                save_payload(path, payload)
                reconcile_proposal_receipt(payload, source_path=path)
                return payload
        try:
            result = _send_payload_to_recipients(path, token, recipients, False, timeout)
        except Exception as exc:
            record_send_error(path, None, exc)
            raise
        reconcile_proposal_receipt(result, source_path=path)
        return result


def _send_payload_to_recipients(path, token, recipients, dry_run=False, timeout=90):
    payload = load_payload(path)
    audience = audience_of(payload)
    stored_recipients = _normalize_chat_ids(payload.get("recipient_chat_ids"))
    if audience == PERSON:
        person = person_chat_id()
        if not person:
            raise RuntimeError("this message is for the person's own chat, and none is set on this device")
        if stored_recipients and stored_recipients != [person]:
            raise RuntimeError(
                "this message is for the person's own chat, but the payload lists other recipients"
            )
        recipients = [person]
        if payload.get("recipient_chat_ids") != recipients:
            payload["recipient_chat_ids"] = recipients
            if not dry_run:
                save_payload(path, payload)
    elif stored_recipients:
        recipients = stored_recipients
    else:
        recipients = _normalize_chat_ids(recipients, "recipients")
        if not recipients:
            raise RuntimeError("no Telegram recipients configured")
        payload["recipient_chat_ids"] = recipients
        if not dry_run:
            save_payload(path, payload)
    delivered = set(_safe_chat_ids(payload.get("delivered_chat_ids")))
    delivery_results = list(payload.get("telegram_results_by_chat") or [])
    attempted = []
    failures = []
    parts_by_chat = payload.get("telegram_parts_by_chat")
    if not isinstance(parts_by_chat, dict):
        parts_by_chat = {}
    for chat_id in recipients:
        chat_id = str(chat_id)
        if chat_id in delivered:
            continue
        if not dry_run and HELD_PART_STATES.intersection(
            _part_states(parts_by_chat.get(chat_id))
        ):
            failures.append(
                f"delivery to chat {chat_id} requires review; it will not be resent automatically"
            )
            continue
        try:
            result_payload = send_payload(
                path, token, chat_id, dry_run=dry_run, timeout=timeout, save_status=False,
            )
        except Exception as exc:
            failures.append(str(exc))
            continue
        attempted.append(chat_id)
        if dry_run:
            continue
        telegram_result = result_payload.get("telegram_result")
        telegram_results = telegram_result if isinstance(telegram_result, list) else [telegram_result]
        if not telegram_results or not all(
            isinstance(result, dict) and result.get("ok") is True for result in telegram_results
        ):
            failures.append(f"Telegram rejected scheduled delivery to chat {chat_id}")
            continue
        delivered.add(chat_id)
        delivery_results.append({"chat_id": chat_id, "result": telegram_result})
        payload = load_payload(path)
        payload["status"] = "pending"
        payload["delivered_chat_ids"] = sorted(delivered)
        payload["telegram_results_by_chat"] = delivery_results
        save_payload(path, payload)
    if failures:
        raise RuntimeError("; ".join(failures))
    if dry_run:
        payload["dry_run_recipients"] = attempted
        return payload
    payload = load_payload(path)
    payload["status"] = "sent"
    payload["delivered_chat_ids"] = sorted(delivered)
    payload["telegram_results_by_chat"] = delivery_results
    payload.pop("last_error", None)
    save_payload(path, payload)
    return payload


def record_send_error(path, payload, error):
    # Reload: the caller's snapshot predates acknowledgements from earlier chats.
    payload = load_payload(path)
    if payload.get("status") == "sent":
        return
    payload["status"] = "pending"
    payload["send_attempts"] = int(payload.get("send_attempts") or 0) + 1
    payload["last_error"] = str(error)
    payload["last_attempt_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    payload["next_attempt_at"] = max(
        float(payload.get("next_attempt_at") or 0),
        time.time() + min(21600, 300 * 2 ** min(payload["send_attempts"] - 1, 7)),
    )
    payload["status"] = delivery_retry_status(payload)
    save_payload(path, payload)
    reconcile_proposal_receipt(payload, source_path=path)


def payload_created_timestamp(path, payload):
    created_at = payload.get("created_at")
    if created_at:
        try:
            created = dt.datetime.fromisoformat(str(created_at).replace("Z", "+00:00"))
            if created.tzinfo is None:
                created = created.replace(tzinfo=dt.timezone.utc)
            return created.timestamp()
        except ValueError:
            pass
    return os.path.getmtime(path)


def skip_stale_pending(outbox, max_age_hours, dry_run=False):
    if max_age_hours <= 0:
        return []
    cutoff = time.time() - (max_age_hours * 3600)
    skipped = []
    for path, payload in pending_payloads(outbox):
        if payload_created_timestamp(path, payload) >= cutoff:
            continue
        reason = f"pending payload older than {max_age_hours:g} hours"
        if dry_run:
            skipped.append({"path": path, "reason": reason, "dry_run": True})
        else:
            mark_skipped_by_gateway(path, payload, reason)
            skipped.append({"path": path, "reason": reason})
    return skipped


def _outbox_json_paths(outbox):
    entries = []
    for name in os.listdir(outbox):
        if not name.endswith(".json"):
            continue
        path = os.path.join(outbox, name)
        try:
            info = os.lstat(path)
        except OSError:
            continue
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            continue
        entries.append((path, info.st_mtime))
    entries.sort(key=lambda item: item[1], reverse=True)
    return [path for path, _mtime in entries]


def iter_pending(outbox):
    for path in _outbox_json_paths(outbox):
        try:
            payload = load_payload(path)
        except Exception:
            continue
        if payload.get("status") == "pending" and delivery_due(payload):
            yield path


def pending_payloads(outbox, due_only=False):
    rows = []
    for path in _outbox_json_paths(outbox):
        try:
            payload = load_payload(path)
        except Exception:
            continue
        if payload.get("status") == "pending" and (not due_only or delivery_due(payload)):
            rows.append((path, payload))
    return rows


def role_of(payload):
    return payload.get("dispatch_role") or (payload.get("meta") or {}).get("dispatch_role") or ""


def delivery_group_of(payload):
    return payload.get("delivery_group") or (payload.get("meta") or {}).get("delivery_group") or ""


def mark_skipped_by_gateway(path, payload, reason):
    with delivery_lock(path):
        payload = load_payload(path)
        if payload.get("status") != "pending":
            return
        payload["status"] = "expired" if payload.get("delivery") else "skipped_by_gateway"
        payload["gateway_reason"] = reason
        save_payload(path, payload)
        reconcile_proposal_receipt(payload, source_path=path)


def select_gateway_batch(outbox):
    pending = pending_payloads(outbox, due_only=True)
    if not pending:
        return [], []
    grouped = [(path, payload) for path, payload in pending if delivery_group_of(payload)]
    if not grouped:
        return [pending[0]], []
    group = delivery_group_of(grouped[0][1])
    batch = [(path, payload) for path, payload in pending if delivery_group_of(payload) == group]
    latest_mtime = max(os.path.getmtime(path) for path, _payload in batch)
    fresh_cutoff = latest_mtime - int(os.environ.get("PICOCLAW_OUTBOX_RUN_WINDOW_SECONDS", "600"))
    stale = [
        (path, payload, "stale pending payload from earlier run in same delivery group")
        for path, payload in batch
        if os.path.getmtime(path) < fresh_cutoff
    ]
    batch = [
        (path, payload)
        for path, payload in batch
        if os.path.getmtime(path) >= fresh_cutoff
    ]
    role_order = {"fleet_overview": 0, "field_alert": 1, "single_report": 2}
    selected = [
        item for item in batch
        if role_of(item[1]) in {"fleet_overview", "field_alert", "single_report"}
    ]
    overview_items = [item for item in selected if role_of(item[1]) == "fleet_overview"]
    if overview_items:
        selected = overview_items
        selected_paths = {path for path, _payload in selected}
        skipped = [
            (path, payload, "scheduled alert group: sent consolidated vineyard overview only")
            for path, payload in batch
            if path not in selected_paths
        ]
        skipped.extend(stale)
        return selected, skipped
    selected.sort(key=lambda item: (role_order.get(role_of(item[1]), 99), os.path.getmtime(item[0])))
    if not selected:
        selected = [batch[0]]
    selected_paths = {path for path, _payload in selected}
    skipped = [
        (path, payload, "delivery group has fleet overview/alert selection")
        for path, payload in batch
        if path not in selected_paths
    ]
    skipped.extend(stale)
    return selected, skipped


def main():
    parser = argparse.ArgumentParser(description="Send picoClaw Telegram outbox without LLM rewriting.")
    parser.add_argument("--outbox", default=os.environ.get("PICOCLAW_OUTBOX", "/tmp/picoclaw_outbox"))
    parser.add_argument("--token", default=os.environ.get("TELEGRAM_BOT_TOKEN"))
    parser.add_argument("--chat-id", default=os.environ.get("TELEGRAM_CHAT_ID"))
    parser.add_argument("--chat-ids", default=os.environ.get("TELEGRAM_CHAT_IDS"))
    parser.add_argument(
        "--config",
        default=os.environ.get("PICOCLAW_CONFIG")
        or os.path.join(os.environ.get("PICOCLAW_HOME", "/root/.picoclaw"), "config.json"),
    )
    parser.add_argument(
        "--no-config-recipients",
        action="store_true",
        help="do not add numeric Telegram allow_from users as direct recipients",
    )
    parser.add_argument("--once", action="store_true", help="send only the first pending payload")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--timeout",
        type=int,
        default=int(os.environ.get("PICOCLAW_TELEGRAM_TIMEOUT_SECONDS", "90")),
        help="Telegram HTTP timeout in seconds",
    )
    parser.add_argument(
        "--max-age-hours",
        type=float,
        default=float(os.environ.get("PICOCLAW_OUTBOX_MAX_PENDING_AGE_HOURS", "18")),
        help="skip pending Vineyard Guard payloads older than this; 0 disables",
    )
    args = parser.parse_args()
    include_allow_from = not args.no_config_recipients and os.environ.get(
        "PICOCLAW_TELEGRAM_INCLUDE_ALLOW_FROM", "true"
    ).lower() not in {"0", "false", "no"}
    recipients = resolve_recipients(
        args.chat_id,
        [args.chat_ids, person_chat_id()],
        args.config,
        include_allow_from=include_allow_from,
    )

    try:
        outbox_root = _resolve_outbox_root(args.outbox)
    except RuntimeError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}))
        return 1
    _EXTRA_TRUSTED_ROOTS.clear()
    _register_trusted_root(outbox_root)
    args.outbox = str(outbox_root)
    try:
        os.chmod(outbox_root, PRIVATE_DIR_MODE)
    except OSError:
        pass
    if not recipients:
        print(json.dumps({
            "ok": False,
            "error": "no Telegram recipients configured; set TELEGRAM_PERSON_CHAT_ID, TELEGRAM_CHAT_ID/TELEGRAM_CHAT_IDS or numeric allow_from",
        }))
        return 1
    if not args.dry_run and not args.token:
        print(json.dumps({"ok": False, "error": "TELEGRAM_BOT_TOKEN is required"}))
        return 1

    sent = []
    errors = []
    skipped = skip_stale_pending(args.outbox, args.max_age_hours, args.dry_run)
    if args.once:
        selected, skipped_items = select_gateway_batch(args.outbox)
        for path, payload, reason in skipped_items:
            if args.dry_run:
                skipped.append({"path": path, "reason": reason, "dry_run": True})
            else:
                mark_skipped_by_gateway(path, payload, reason)
                skipped.append({"path": path, "reason": reason})
        for path, _payload in selected:
            try:
                result = send_payload_to_recipients(
                    path, args.token, recipients, args.dry_run, timeout=args.timeout
                )
                if args.dry_run or result.get("status") == "sent":
                    sent.append(result)
            except Exception as exc:
                errors.append({"path": path, "error": str(exc)})
    else:
        for path in iter_pending(args.outbox):
            try:
                result = send_payload_to_recipients(
                    path, args.token, recipients, args.dry_run, timeout=args.timeout
                )
                if args.dry_run or result.get("status") == "sent":
                    sent.append(result)
            except Exception as exc:
                errors.append({"path": path, "error": str(exc)})
    print(json.dumps({
        "ok": not errors,
        "sent": len(sent),
        "recipient_count": len(recipients),
        "skipped": skipped,
        "errors": errors,
    }, indent=2))
    return 0 if not errors else 2


if __name__ == "__main__":
    sys.exit(main())
