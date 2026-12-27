#!/bin/sh
# Template for TPU Math/FFT Skill
# Requires a compiled binary that links libcvimath.so

SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"

export LD_LIBRARY_PATH=/root/libs_patch/tpu_sdk_libs:/root/libs_patch/lib:/root/libs_patch/middleware_v2:/root/libs_patch/middleware_v2_3rd:/root/libs_patch:/root/libs_patch/opencv:/lib:/lib64

exec python3 - "$SCRIPT_DIR" <<'PY'
import json
import os
import re
import stat
import subprocess
import sys

SCRIPT_DIR = sys.argv[1]
INPUT = os.environ.get("SKILL_INPUT_FILE", "/tmp/signal.raw")
N_RAW = os.environ.get("SKILL_N", "1024")
BINARY = os.path.join(SCRIPT_DIR, "native_fft")

LEGACY_MEDIA_FILES = (
    "/tmp/signal.raw",
    "/tmp/capture.jpg",
    "/tmp/test_photo.jpg",
    "/tmp/test_capture.jpg",
    "/tmp/sync_frame.jpg",
    "/tmp/frame.jpg",
    "/tmp/vision_sync.jpg",
)
LEGACY_MEDIA_DIRS = ("/tmp/observations",)
SYSTEM_ALIASES = set()
for _alias, _target in (("/tmp", "/private/tmp"), ("/var", "/private/var")):
    try:
        if (
            os.path.islink(_alias)
            and os.path.isdir(_target)
            and not os.path.islink(_target)
            and os.path.realpath(_alias) == _target
            and os.readlink(_alias) in (_target, _target.lstrip("/"))
        ):
            SYSTEM_ALIASES.add(_alias)
    except OSError:
        pass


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


def emit(payload, code):
    print(json.dumps(payload))
    sys.exit(code)


def split_env(name):
    value = os.environ.get(name, "")
    return [part.strip() for part in value.replace(",", os.pathsep).split(os.pathsep) if part.strip()]


def resolve_roots(values):
    resolved = []
    for value in values:
        real = sanitize_root(value)
        if real and real not in resolved:
            resolved.append(real)
    return resolved


def configured_roots():
    values = []
    for env_name in ("NORA_TRUSTED_ROOTS", "NORA_MEDIA_DIRS", "NORA_MEDIA_DIR", "NORA_CAPTURE_DIR"):
        values.extend(split_env(env_name))
    state_dir = os.environ.get("NORA_STATE_DIR", "").strip()
    if state_dir:
        values.append(os.path.join(state_dir, "media"))
    values.append("/tmp/nora")
    return resolve_roots(values)


def media_roots():
    return resolve_roots(configured_roots() + list(LEGACY_MEDIA_DIRS))


def safe_ascii_path(path):
    if not isinstance(path, str) or not path or not path.isascii():
        return False
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in path):
        return False
    if not os.path.isabs(path) or ".." in path.split("/"):
        return False
    return not os.path.basename(path).startswith("-")


def confined(path, allowed, legacy_files=()):
    if not safe_ascii_path(path) or path.endswith("/"):
        return None
    normalized = os.path.normpath(path)
    if os.path.basename(normalized) in ("", ".", ".."):
        return None
    if has_symlink_component(normalized):
        return None
    try:
        real = os.path.realpath(normalized)
    except OSError:
        return None
    legacy = {os.path.normpath(item) for item in legacy_files}
    if normalized in legacy:
        if os.path.islink(normalized):
            return None
        try:
            if os.path.isdir(normalized):
                return None
        except OSError:
            return None
        return normalized
    for root in allowed:
        try:
            if os.path.commonpath([real, root]) == root and real != root:
                return real
        except ValueError:
            continue
    return None


if not (os.path.isfile(BINARY) and os.access(BINARY, os.X_OK)):
    emit({
        "status": "not_implemented",
        "message": "Native FFT binary is not shipped with this skill; compile/install native_fft before using tpu_fft",
        "binary": BINARY,
        "input_file": INPUT,
        "n": N_RAW,
    }, 1)

if not re.fullmatch(r"[0-9]+", N_RAW) or int(N_RAW) <= 0:
    emit({"status": "error", "message": "SKILL_N must be a positive ASCII integer", "n": N_RAW}, 1)

input_real = confined(INPUT, media_roots(), LEGACY_MEDIA_FILES)
if input_real is None:
    emit({"status": "error", "message": "input_file is outside allowed media roots", "input_file": INPUT}, 1)
if not os.path.isfile(input_real):
    emit({"status": "error", "message": "input file not found", "input_file": INPUT}, 1)
if not os.access(input_real, os.R_OK):
    emit({"status": "error", "message": "input file is not readable", "input_file": INPUT}, 1)

try:
    proc = subprocess.run(
        [BINARY, input_real, str(int(N_RAW))],
        capture_output=True,
        text=True,
        errors="replace",
        timeout=9,
    )
except Exception as exc:
    emit({"status": "error", "message": f"native_fft could not be run: {exc}", "binary": BINARY}, 1)
if proc.returncode != 0:
    emit({
        "status": "error",
        "message": "native_fft failed",
        "returncode": proc.returncode,
        "stdout": proc.stdout[-500:],
        "stderr": proc.stderr[-500:],
    }, 1)

raw = proc.stdout.strip()
try:
    parsed = json.loads(raw)
except Exception:
    emit({"status": "error", "message": "native_fft output was not valid JSON", "raw_output": raw[-500:]}, 1)
if isinstance(parsed, list):
    payload = {"status": "success", "result": parsed}
elif isinstance(parsed, dict):
    payload = dict(parsed)
    payload.setdefault("status", "success")
else:
    emit({"status": "error", "message": "native_fft output was not a JSON object or array"}, 1)
code = 1 if payload.get("status") in ("error", "failed", "partial", "partial_success") else 0
emit(payload, code)
PY
