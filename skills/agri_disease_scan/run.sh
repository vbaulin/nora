#!/bin/sh
BASE_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
SKILLS_DIR="$(dirname "$BASE_DIR")"

MODEL="${SKILL_MODEL_PATH:-/root/models/agri_disease_yolo_320.cvimodel}"
IMAGE="${SKILL_IMAGE_PATH:-/tmp/capture.jpg}"
THRESHOLD="${SKILL_THRESHOLD:-0.4}"
FAMILY="${SKILL_MODEL_FAMILY:-auto}"

if [ ! -x "$SKILLS_DIR/run_yolo/run.sh" ]; then
    echo '{"status":"error","message":"run_yolo skill is not available"}'
    exit 1
fi

PAYLOAD=$(python3 - "$FAMILY" "$MODEL" "$IMAGE" "$THRESHOLD" <<'PY'
import json
import math
import os
import re
import stat
import sys

family, model, image, threshold_raw = sys.argv[1:5]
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


def fail(message, **extra):
    payload = {"status": "error", "message": message}
    payload.update(extra)
    print(json.dumps(payload))
    sys.exit(1)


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


if not re.fullmatch(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?", threshold_raw):
    fail("threshold must be a finite ASCII number", threshold=threshold_raw)
try:
    threshold = float(threshold_raw)
except ValueError:
    fail("threshold must be a finite ASCII number", threshold=threshold_raw)
if not math.isfinite(threshold):
    fail("threshold must be a finite number", threshold=threshold_raw)

if not isinstance(family, str) or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", family):
    fail("model_family must be a simple ASCII identifier", model_family=family)

model_real = confined(model, model_roots())
if model_real is None:
    fail("model_path is outside allowed model roots", model_path=model)
if not os.path.isfile(model_real):
    fail(f"model not found: {model}", model_path=model)

image_real = confined(image, media_roots(), LEGACY_MEDIA_FILES)
if image_real is None:
    fail("image_path is outside allowed media roots", image_path=image)
if not os.path.isfile(image_real):
    fail(f"image not found: {image}", image_path=image)

print(json.dumps({
    "backend": "maix",
    "model_family": family,
    "model_path": model_real,
    "image_path": image_real,
    "threshold": threshold,
}))
PY
) || {
    if [ -n "$PAYLOAD" ]; then
        printf '%s\n' "$PAYLOAD"
    else
        echo '{"status":"error","message":"invalid agri_disease_scan inputs"}'
    fi
    exit 1
}
printf '%s' "$PAYLOAD" | "$SKILLS_DIR/run_yolo/run.sh"
