#!/bin/sh
# Set the hardware SDK environment verified for LicheeRV Nano
export LD_LIBRARY_PATH=/root/libs_patch/tpu_sdk_libs:/root/libs_patch/lib:/root/libs_patch/middleware_v2:/root/libs_patch/middleware_v2_3rd:/root/libs_patch:/root/libs_patch/opencv:/lib:/lib64

exec python3 - <<'PY'
import json
import math
import os
import re
import stat
import subprocess
import sys

MODEL = os.environ.get("SKILL_MODEL_PATH", "/root/models/yolov8n_coco_320.cvimodel")
IMAGE = os.environ.get("SKILL_IMAGE_PATH", "/tmp/capture.jpg")
THRESH_RAW = os.environ.get("SKILL_THRESHOLD", "0.5")

LEGACY_MEDIA_FILES = (
    "/tmp/capture.jpg",
    "/tmp/test_photo.jpg",
    "/tmp/test_capture.jpg",
    "/tmp/sync_frame.jpg",
    "/tmp/frame.jpg",
    "/tmp/vision_sync.jpg",
)
LEGACY_MEDIA_DIRS = ("/tmp/observations",)
MODEL_DIRS = (
    "/root/models",
    "/root/libs_patch",
    "/root/cvitek-tdl-sdk-sg200x/cvimodel",
)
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


def model_roots():
    return resolve_roots(media_roots() + list(MODEL_DIRS) + split_env("NORA_MODEL_DIRS"))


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


threshold = None
if re.fullmatch(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?", THRESH_RAW):
    threshold = float(THRESH_RAW)
if threshold is None or not math.isfinite(threshold):
    emit({"status": "error", "message": "SKILL_THRESHOLD must be a finite ASCII number", "threshold": THRESH_RAW}, 1)

model_real = confined(MODEL, model_roots())
if model_real is None:
    emit({"status": "error", "message": "SKILL_MODEL_PATH is outside allowed model roots", "model_path": MODEL}, 1)
if not os.path.isfile(model_real):
    emit({"status": "error", "message": "model file not found", "model_path": MODEL}, 1)

image_real = confined(IMAGE, media_roots(), LEGACY_MEDIA_FILES)
if image_real is None:
    emit({"status": "error", "message": "SKILL_IMAGE_PATH is outside allowed media roots", "image_path": IMAGE}, 1)
if not os.path.isfile(image_real):
    emit({"status": "error", "message": "image file not found", "image_path": IMAGE}, 1)

candidates = [
    "/root/libs_patch/bin/sample_yolov8",
    "/root/libs_patch/bin/cvi_tdl_yolo",
    "/usr/bin/sample_yolov8",
    "/usr/bin/cvi_tdl_yolo",
]
binary = ""
for path in candidates:
    if os.path.isfile(path) and os.access(path, os.X_OK):
        binary = path
        break
if not binary:
    emit({"status": "error", "message": "Native YOLO binary not found in SDK paths"}, 1)

try:
    proc = subprocess.run(
        [binary, model_real, image_real, format(threshold, ".17g")],
        capture_output=True,
        text=True,
        errors="replace",
        timeout=55,
    )
except Exception as exc:
    emit({"status": "error", "message": f"Native detector could not be run: {exc}", "binary": binary}, 1)

if proc.returncode != 0:
    emit({
        "status": "error",
        "message": "Native detector failed",
        "binary": binary,
        "returncode": proc.returncode,
        "stdout": proc.stdout[-500:],
        "stderr": proc.stderr[-500:],
    }, 1)

raw = proc.stdout.strip()


def parse_json_output(text):
    try:
        value = json.loads(text)
        if isinstance(value, (dict, list)):
            return value
    except Exception:
        pass
    for opener, closer in (("{", "}"), ("[", "]")):
        start = text.find(opener)
        end = text.rfind(closer)
        if start >= 0 and end > start:
            try:
                value = json.loads(text[start:end + 1])
                if isinstance(value, (dict, list)):
                    return value
            except Exception:
                pass
    return None


parsed = parse_json_output(raw)
if parsed is None:
    emit({
        "status": "error",
        "message": "Native detector output was not valid JSON",
        "binary": binary,
        "raw_output": raw[-500:],
    }, 1)

if isinstance(parsed, list):
    payload = {
        "status": "success",
        "detections": parsed,
        "count": len(parsed),
        "backend": "native",
        "binary": binary,
    }
else:
    payload = dict(parsed)
    payload.setdefault("status", "success")
    payload.setdefault("backend", "native")
    payload.setdefault("binary", binary)

code = 1 if payload.get("status") in ("error", "failed", "partial", "partial_success") else 0
emit(payload, code)
PY
