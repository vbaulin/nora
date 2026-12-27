#!/bin/sh
# Environment inputs: SKILL_IMAGE_PATH, SKILL_MODEL_PATH
exec python3 - <<'PY'
import json
import os
import stat
import sys

IMAGE_PATH = os.environ.get("SKILL_IMAGE_PATH", "/tmp/capture.jpg")
MODEL_PATH = os.environ.get("SKILL_MODEL_PATH", "").strip()
MAX_IMAGE_BYTES = 50 * 1024 * 1024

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


def confined(path, allowed, legacy_files=()):
    if not isinstance(path, str) or not path or any(ch in path for ch in ("\x00", "\n", "\r")):
        return None
    if not os.path.isabs(path) or ".." in path.split("/") or path.endswith("/"):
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
    if real in allowed:
        return None
    for root in allowed:
        try:
            if os.path.commonpath([real, root]) == root and real != root:
                return real
        except ValueError:
            continue
    return None


def fail(status, message, **extra):
    payload = {"status": status, "message": message, "image_path": IMAGE_PATH, "model_path": MODEL_PATH or "none"}
    payload.update(extra)
    print(json.dumps(payload))
    sys.exit(1)


image_real = confined(IMAGE_PATH, media_roots(), LEGACY_MEDIA_FILES)
if image_real is None:
    fail("error", "image_path is outside allowed media roots")
if not os.path.isfile(image_real):
    fail("error", "image not found")
image_size = os.path.getsize(image_real)
if image_size == 0:
    fail("error", "image file is empty")
if image_size > MAX_IMAGE_BYTES:
    fail("error", "image file is too large", size=image_size, max_bytes=MAX_IMAGE_BYTES)

if not MODEL_PATH:
    fail("error", "model_path is required")
model_real = confined(MODEL_PATH, model_roots())
if model_real is None:
    fail("error", "model_path is outside allowed model roots")
if not os.path.isfile(model_real):
    fail("error", "model not found")
model_size = os.path.getsize(model_real)
if model_size == 0:
    fail("error", "model file is empty")

print(json.dumps({
    "status": "unsupported",
    "message": "TPU feature extraction is not implemented: no TPU inference backend is available in this skill; refusing to fabricate an embedding",
    "image_path": IMAGE_PATH,
    "model_path": MODEL_PATH,
    "model_present": True,
    "image_size": image_size,
    "model_size": model_size,
}))
sys.exit(1)
PY
