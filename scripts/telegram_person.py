#!/usr/bin/env python3
"""Give the person a device works for a chat of their own with its bot.

A device talks to people through its Telegram bot. The person it works for
(the grower of a vineyard, the master of a cellar) gets a private chat with
that bot: there they receive its messages and can answer it. Messages meant
for that person alone go to this chat and nowhere else, and a group is never
such a chat.

    telegram_person.py status
    telegram_person.py allow NAME        let this Telegram user talk to the bot
    telegram_person.py find              after they wrote to the bot: record their chat
    telegram_person.py set CHAT_ID       record their chat by its number
    telegram_person.py drop-groups       stop writing to group chats

The order for a new person: ``allow`` with their Telegram user name, restart
the gateway, ask them to open the bot and write to it once, then ``find``.

The settings stay on the device. This command prints how many chats are set,
never a number or a name, unless it has to ask which of several chats is meant.
"""

import argparse
import errno
import json
import os
import re
import stat
import sys
import tempfile
import time


HOME = os.environ.get("PICOCLAW_HOME", "/root/.picoclaw")
ENV_FILE = os.environ.get("TELEGRAM_ENV_FILE", os.path.join(HOME, "telegram.env"))
CONFIG_FILE = os.environ.get("PICOCLAW_CONFIG", os.path.join(HOME, "config.json"))
SESSIONS_DIR = os.environ.get("PICOCLAW_SESSIONS", os.path.join(HOME, "workspace", "sessions"))
PERSON_KEY = "TELEGRAM_PERSON_CHAT_ID"
DESTINATION_KEYS = ("TELEGRAM_CHAT_ID", "TELEGRAM_CHAT_IDS")
DIRECT_SESSION = re.compile(r"^agent_\w+_telegram_direct_(\d+)\.")
ENV_LINE = re.compile(r"^(\s*(?:export\s+)?)([A-Z0-9_]+)=(.*)$")


def private_chat(chat_id):
    """A person's own chat has a positive number; a group's is negative."""
    return bool(re.fullmatch(r"\d+", str(chat_id or "").strip()))


def split_ids(value):
    return [part for part in re.split(r"[\s,;]+", str(value or "").strip().strip("\"'")) if part]


def read_env(path=None):
    path = path or ENV_FILE
    try:
        with open(path, encoding="utf-8") as handle:
            return handle.read().splitlines()
    except FileNotFoundError:
        return []


def env_values(lines):
    values = {}
    for line in lines:
        match = ENV_LINE.match(line)
        if match and not line.lstrip().startswith("#"):
            values[match.group(2)] = match.group(3).strip().strip("\"'")
    return values


def _validate_settings_source(path):
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise RuntimeError(f"settings file cannot be inspected: {path}: {exc}") from exc
    if stat.S_ISLNK(info.st_mode):
        raise RuntimeError(f"settings file must not be a symlink: {path}")
    if not stat.S_ISREG(info.st_mode):
        raise RuntimeError(f"settings file must be a regular file: {path}")
    return info


def _read_source_bytes(path):
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise RuntimeError(f"settings file must not be a symlink: {path}") from exc
        raise
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise RuntimeError(f"settings file must be a regular file: {path}")
        with os.fdopen(descriptor, "rb") as handle:
            descriptor = None
            return handle.read()
    finally:
        if descriptor is not None:
            os.close(descriptor)


def _fsync_directory(directory):
    try:
        descriptor = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError:
        return
    try:
        os.fsync(descriptor)
    except OSError:
        pass
    finally:
        os.close(descriptor)


def _write_backup(path, data):
    directory = os.path.dirname(os.path.abspath(path))
    prefix = f"{os.path.basename(path)}.bak.{time.strftime('%Y%m%d_%H%M%S')}."
    descriptor, backup = tempfile.mkstemp(prefix=prefix, dir=directory)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "wb") as handle:
            descriptor = None
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(backup, 0o600)
    except BaseException:
        if descriptor is not None:
            os.close(descriptor)
        try:
            os.unlink(backup)
        except OSError:
            pass
        raise
    return backup


def write_private(path, text):
    """Replace a settings file whole, readable by its owner only, keeping one 0600 copy of the old one."""
    path = os.fspath(path)
    if not path or "\x00" in path:
        raise RuntimeError("settings path must be a non-empty path")
    existing = _validate_settings_source(path)
    directory = os.path.dirname(os.path.abspath(path))
    try:
        dir_info = os.lstat(directory)
    except OSError as exc:
        raise RuntimeError(f"settings directory cannot be inspected: {directory}: {exc}") from exc
    if stat.S_ISLNK(dir_info.st_mode) or not stat.S_ISDIR(dir_info.st_mode):
        raise RuntimeError(f"settings directory must be a real directory: {directory}")
    if existing is not None:
        _write_backup(path, _read_source_bytes(path))
        _fsync_directory(directory)
    descriptor, temporary = tempfile.mkstemp(
        prefix=f".{os.path.basename(path)}.", suffix=".tmp", dir=directory,
    )
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            descriptor = None
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        temporary = None
    finally:
        if descriptor is not None:
            os.close(descriptor)
        if temporary is not None:
            try:
                os.unlink(temporary)
            except OSError:
                pass
    _fsync_directory(directory)


def set_env(lines, key, value):
    """The lines with ``key`` set to ``value``; a value of None removes the line."""
    out, done = [], False
    for line in lines:
        match = ENV_LINE.match(line)
        if match and match.group(2) == key and not line.lstrip().startswith("#"):
            if value is not None and not done:
                out.append(f"{match.group(1)}{key}={value}")
            done = True
            continue
        out.append(line)
    if value is not None and not done:
        out.append(f"{key}={value}")
    return out


def save_env(lines, path=None):
    write_private(path or ENV_FILE, "\n".join(lines) + "\n")


def telegram_channel(config):
    for key in ("channel_list", "channels"):
        channels = config.get(key)
        if isinstance(channels, dict) and isinstance(channels.get("telegram"), dict):
            return channels["telegram"]
    return None


def allowed(channel):
    value = (channel or {}).get("allow_from")
    return [str(item) for item in value] if isinstance(value, list) else split_ids(value)


# A chat counts as newly opened when it was written in during the last day.
NEW_CHAT_SECONDS = 24 * 3600


def direct_chats(sessions_dir=None, since=None):
    """The private chats people have opened with the bot, by their numbers.

    With ``since``, only the chats written in after that moment.
    """
    sessions_dir = sessions_dir or SESSIONS_DIR
    try:
        names = os.listdir(sessions_dir)
    except FileNotFoundError:
        return []
    chats = set()
    for name in names:
        match = DIRECT_SESSION.match(name)
        if not match:
            continue
        try:
            fresh = since is None or os.path.getmtime(os.path.join(sessions_dir, name)) >= since
        except OSError:
            continue
        if fresh:
            chats.add(match.group(1))
    return sorted(chats)


def status():
    values = env_values(read_env())
    destinations = [item for key in DESTINATION_KEYS for item in split_ids(values.get(key))]
    try:
        with open(CONFIG_FILE, encoding="utf-8") as handle:
            people = allowed(telegram_channel(json.load(handle)))
    except (OSError, ValueError):
        people = []
    return {
        "person_chat_set": private_chat(values.get(PERSON_KEY)),
        "other_private_chats": sum(1 for item in set(destinations) if private_chat(item) and item != values.get(PERSON_KEY)),
        "group_chats": sum(1 for item in set(destinations) if not private_chat(item)),
        "people_who_may_talk_to_the_bot": len(people),
        "private_chats_opened_with_the_bot": len(direct_chats()),
    }


def allow(name):
    name = str(name).strip().lstrip("@")
    if not re.fullmatch(r"[A-Za-z0-9_]{3,64}", name):
        raise SystemExit("Give the Telegram user name, for example joan_vinyes, or the user's number.")
    with open(CONFIG_FILE, encoding="utf-8") as handle:
        config = json.load(handle)
    channel = telegram_channel(config)
    if channel is None:
        raise SystemExit(f"{CONFIG_FILE} has no Telegram channel; set the bot up first.")
    people = allowed(channel)
    if name.lower() in {item.lstrip("@").lower() for item in people}:
        return {"status": "already_allowed", "people_who_may_talk_to_the_bot": len(people)}
    channel["allow_from"] = [*people, name]
    write_private(CONFIG_FILE, json.dumps(config, indent=2, ensure_ascii=False) + "\n")
    return {
        "status": "allowed",
        "people_who_may_talk_to_the_bot": len(people) + 1,
        "next": "Restart the gateway, ask them to open the bot and write to it once, then run: telegram_person.py find",
    }


def set_person(chat_id):
    chat_id = str(chat_id).strip()
    if not private_chat(chat_id):
        raise SystemExit("That is not a person's own chat. A group has a negative number and cannot be used here.")
    save_env(set_env(read_env(), PERSON_KEY, chat_id))
    return {"status": "set", "person_chat_set": True}


def find():
    values = env_values(read_env())
    known = {item for key in DESTINATION_KEYS for item in split_ids(values.get(key))}
    if private_chat(values.get(PERSON_KEY)):
        return {"status": "already_set", "person_chat_set": True}
    # Only somebody who wrote during the last day: a chat left over from an
    # earlier trial must not become the person's chat by accident.
    new = [chat for chat in direct_chats(since=time.time() - NEW_CHAT_SECONDS) if chat not in known]
    if not new:
        return {
            "status": "nobody_yet",
            "next": "Nobody new wrote to the bot during the last day. Check that they are allowed and the gateway was restarted.",
        }
    if len(new) > 1:
        # The one case where numbers are shown: somebody has to choose.
        return {"status": "several", "chats": new, "next": "Choose one: telegram_person.py set CHAT_ID"}
    return set_person(new[0])


def drop_groups():
    lines = read_env()
    values = env_values(lines)
    dropped = 0
    for key in DESTINATION_KEYS:
        if key not in values:
            continue
        kept = [item for item in split_ids(values[key]) if private_chat(item)]
        dropped += len(split_ids(values[key])) - len(kept)
        lines = set_env(lines, key, ",".join(kept) if kept else None)
    if dropped:
        save_env(lines)
    return {"status": "dropped" if dropped else "none", "group_chats_dropped": dropped}


def main(argv=None):
    parser = argparse.ArgumentParser(description="The own chat of the person this device works for.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("status")
    commands.add_parser("allow").add_argument("name")
    commands.add_parser("find")
    commands.add_parser("set").add_argument("chat_id")
    commands.add_parser("drop-groups")
    args = parser.parse_args(argv)
    if args.command == "allow":
        result = allow(args.name)
    elif args.command == "set":
        result = set_person(args.chat_id)
    else:
        result = {"status": status, "find": find, "drop-groups": drop_groups}[args.command]()
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
