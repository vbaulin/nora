#!/usr/bin/env python3
import collections
import json
import math
import os
import stat
import sys


LEGACY_JOURNAL_DIRS = ("/tmp/monitors", "/opt/nora/monitors")
SYSTEM_ALIASES = set()
for _alias, _target in (("/tmp", "/private/tmp"), ("/var", "/private/var")):
    try:
        if os.path.islink(_alias) and os.path.realpath(_alias) == _target:
            SYSTEM_ALIASES.add(_alias)
    except OSError:
        pass


def get_path(dct, path):
    cur = dct
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def numeric(v):
    if isinstance(v, bool) or v is None:
        return None
    try:
        value = float(v)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(value):
        return None
    return value


def reject_json_constant(token):
    raise ValueError(f"non-finite JSON constant: {token}")


def finite_json_float(text):
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("non-finite JSON number")
    return value


def parse_json_line(line):
    value = json.loads(
        line,
        parse_constant=reject_json_constant,
        parse_float=finite_json_float,
    )
    if not isinstance(value, dict):
        raise ValueError("JSON line is not an object")
    return value


def split_env(name):
    value = os.environ.get(name, "")
    return [part.strip() for part in value.replace(",", os.pathsep).split(os.pathsep) if part.strip()]


def has_symlink_component(path):
    current = "/"
    for part in [p for p in os.path.normpath(path).split("/") if p and p != "."]:
        current = os.path.join(current, part)
        if current in SYSTEM_ALIASES:
            continue
        try:
            info = os.lstat(current)
        except FileNotFoundError:
            return False
        except OSError:
            return True
        if stat.S_ISLNK(info.st_mode):
            return True
    return False


def sanitize_root(candidate):
    if not isinstance(candidate, str) or not candidate or any(ch in candidate for ch in ("\x00", "\n", "\r")):
        return None
    if not os.path.isabs(candidate) or ".." in candidate.split("/"):
        return None
    norm = os.path.normpath(candidate)
    if norm == "/" or has_symlink_component(norm):
        return None
    try:
        if os.path.lexists(norm) and not os.path.isdir(norm):
            return None
        return os.path.realpath(norm)
    except OSError:
        return None


def allowed_read_roots():
    resolved = []
    raw_roots = []
    for var in ("NORA_JOURNAL_DIRS", "NORA_TRUSTED_ROOTS"):
        raw_roots.extend(split_env(var))
    state_dir = os.environ.get("NORA_STATE_DIR", "").strip()
    if state_dir:
        raw_roots.append(os.path.join(state_dir, "media"))
    raw_roots.extend(LEGACY_JOURNAL_DIRS)
    for root in raw_roots:
        real = sanitize_root(root)
        if real and real not in resolved:
            resolved.append(real)
    return resolved


def is_confined(path, roots):
    if not isinstance(path, str) or not path or any(ch in path for ch in ("\x00", "\n", "\r")):
        return False
    if not os.path.isabs(path) or ".." in path.split("/"):
        return False
    normalized = os.path.normpath(path)
    if has_symlink_component(normalized):
        return False
    try:
        real = os.path.realpath(normalized)
    except OSError:
        return False
    if real in roots:
        return False
    for root in roots:
        try:
            if os.path.commonpath([real, root]) == root and real != root:
                return True
        except ValueError:
            continue
    return False


def fail(message, journal_path, **extra):
    payload = {"status": "error", "message": message, "journal_path": journal_path}
    payload.update(extra)
    print(json.dumps(payload, allow_nan=False))
    sys.exit(1)


def main():
    try:
        params = json.load(
            sys.stdin,
            parse_constant=reject_json_constant,
            parse_float=finite_json_float,
        )
    except Exception:
        params = {}
    if not isinstance(params, dict):
        params = {}
    journal_path = params.get("journal_path", "/tmp/monitors/grape_growth.jsonl")
    tail_raw = params.get("tail", 200)
    try:
        if isinstance(tail_raw, bool):
            raise ValueError("boolean is not an integer")
        tail = int(tail_raw)
    except (TypeError, ValueError):
        fail("tail must be a non-negative integer", journal_path, tail=tail_raw)
    if tail < 0:
        fail("tail must be a non-negative integer", journal_path, tail=tail)

    if not isinstance(journal_path, str) or not journal_path:
        fail("journal_path must be a non-empty string", journal_path)
    if not is_confined(journal_path, allowed_read_roots()):
        fail("journal path is outside allowed read roots", journal_path)
    if not os.path.isfile(journal_path):
        fail("journal not found", journal_path)

    rows = []
    if tail > 0:
        parsed = collections.deque(maxlen=tail)
        try:
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(os.path.normpath(journal_path), flags)
            with os.fdopen(fd, encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        value = parse_json_line(line)
                    except Exception:
                        continue
                    if isinstance(value, dict):
                        parsed.append(value)
        except OSError as exc:
            fail(f"could not read journal: {exc}", journal_path)
        rows = list(parsed)

    fields = {
        "object_count": "result.object_count",
        "green_ratio": "result.color.green_ratio",
        "purple_ratio": "result.color.purple_ratio",
        "yellow_ratio": "result.color.yellow_ratio",
        "brown_ratio": "result.color.brown_ratio",
        "ripeness_estimate": "result.color.ripeness_estimate",
        "stress_estimate": "result.color.stress_estimate",
    }
    trends = {}
    for name, path in fields.items():
        series = [numeric(get_path(row, path)) for row in rows]
        series = [v for v in series if v is not None]
        if not series:
            continue
        trends[name] = {
            "first": series[0],
            "last": series[-1],
            "min": min(series),
            "max": max(series),
            "delta": series[-1] - series[0],
            "samples": len(series),
        }

    print(json.dumps({
        "status": "success",
        "journal_path": journal_path,
        "count": len(rows),
        "first_timestamp": rows[0].get("timestamp") if rows else None,
        "last_timestamp": rows[-1].get("timestamp") if rows else None,
        "trends": trends,
    }, allow_nan=False))


if __name__ == "__main__":
    main()
