#!/bin/sh
exec python3 - <<'PY'
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile

OUT = os.environ.get("SKILL_OUTPUT", "/tmp/capture.jpg")
WIDTH = os.environ.get("SKILL_WIDTH", "1920")
HEIGHT = os.environ.get("SKILL_HEIGHT", "1080")
LD_LIBRARY_PATH = "/root/libs_patch/tpu_sdk_libs:/root/libs_patch/lib:/root/libs_patch/middleware_v2:/root/libs_patch/middleware_v2_3rd:/root/libs_patch:/root/libs_patch/opencv:/lib:/lib64"

LEGACY_IMAGE_FILES = (
    "/tmp/capture.jpg",
    "/tmp/test_photo.jpg",
    "/tmp/test_capture.jpg",
    "/tmp/sync_frame.jpg",
    "/tmp/frame.jpg",
)

SYSTEM_ALIASES = set()
for _alias, _target in (("/tmp", "/private/tmp"), ("/var", "/private/var")):
    try:
        if os.path.islink(_alias) and os.path.realpath(_alias) == _target:
            SYSTEM_ALIASES.add(_alias)
    except OSError:
        pass


def emit(status, **extra):
    payload = {"status": status}
    payload.update(extra)
    print(json.dumps(payload, allow_nan=False))
    sys.exit(0 if status == "ok" else 1)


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


def sanitize_root(raw):
    if not isinstance(raw, str) or not raw or any(ch in raw for ch in ("\x00", "\n", "\r")):
        return None
    if not os.path.isabs(raw) or ".." in raw.split("/"):
        return None
    norm = os.path.normpath(raw)
    if norm == "/" or has_symlink_component(norm):
        return None
    try:
        if os.path.lexists(norm) and not os.path.isdir(norm):
            return None
        return os.path.realpath(norm)
    except OSError:
        return None


def allowed_roots():
    resolved = []
    for var in ("NORA_TRUSTED_ROOTS", "NORA_MEDIA_DIRS", "NORA_MEDIA_DIR", "NORA_CAPTURE_DIR"):
        for raw in split_env(var):
            real = sanitize_root(raw)
            if real and real not in resolved:
                resolved.append(real)
    state_dir = os.environ.get("NORA_STATE_DIR", "").strip()
    if state_dir:
        real = sanitize_root(os.path.join(state_dir, "media"))
        if real and real not in resolved:
            resolved.append(real)
    fixed = sanitize_root("/tmp/nora")
    if fixed and fixed not in resolved:
        resolved.append(fixed)
    return resolved


def ensure_dir_no_symlinks(path):
    if not isinstance(path, str) or not os.path.isabs(path):
        return False
    current = "/"
    for part in [p for p in os.path.normpath(path).split("/") if p and p != "."]:
        current = os.path.join(current, part)
        try:
            info = os.lstat(current)
        except FileNotFoundError:
            try:
                os.mkdir(current, 0o700)
            except OSError:
                return False
            try:
                info = os.lstat(current)
            except OSError:
                return False
        except OSError:
            return False
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            return False
    return True


def legacy_targets():
    allowed = set()
    for item in LEGACY_IMAGE_FILES:
        norm = os.path.normpath(item)
        if has_symlink_component(norm):
            continue
        try:
            if os.path.isdir(norm):
                continue
            allowed.add(os.path.realpath(norm))
        except OSError:
            continue
    return allowed


def confined_target(path):
    if not isinstance(path, str) or not path or any(ch in path for ch in ("\x00", "\n", "\r")):
        return None
    if not os.path.isabs(path) or ".." in path.split("/") or path.endswith("/"):
        return None
    absolute = os.path.normpath(path)
    base = os.path.basename(absolute)
    if base in ("", ".", ".."):
        return None
    if has_symlink_component(absolute):
        return None
    try:
        real_target = os.path.realpath(absolute)
    except OSError:
        return None
    roots = allowed_roots()
    if real_target in roots:
        return None
    if real_target in legacy_targets():
        parent = os.path.dirname(absolute)
        if has_symlink_component(parent) or not os.path.isdir(parent):
            return None
        if os.path.lexists(absolute):
            try:
                info = os.lstat(absolute)
            except OSError:
                return None
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
                return None
        return absolute
    matched = None
    for root in roots:
        try:
            if os.path.commonpath([real_target, root]) == root:
                matched = root
                break
        except ValueError:
            continue
    if matched is None or real_target == matched:
        return None
    if not ensure_dir_no_symlinks(os.path.dirname(real_target)):
        return None
    if has_symlink_component(absolute):
        return None
    try:
        if os.path.realpath(absolute) != real_target:
            return None
    except OSError:
        return None
    if not os.path.isdir(os.path.dirname(absolute)):
        return None
    if os.path.lexists(absolute):
        try:
            info = os.lstat(absolute)
        except OSError:
            return None
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            return None
    return absolute


if (
    not re.fullmatch(r"[0-9]+", WIDTH or "")
    or not re.fullmatch(r"[0-9]+", HEIGHT or "")
    or int(WIDTH) <= 0
    or int(HEIGHT) <= 0
):
    emit("error", message="width and height must be positive integers", width=WIDTH, height=HEIGHT)

target = confined_target(OUT)
if target is None:
    emit("error", message="output path is outside allowed media roots", path=OUT)

env = os.environ.copy()
env["LD_LIBRARY_PATH"] = LD_LIBRARY_PATH


def attempt(binary, make_args, label):
    if not (os.path.isfile(binary) and os.access(binary, os.X_OK)):
        return None, "not found or not executable"
    tmpdir = tempfile.mkdtemp(prefix=".fast_capture_", dir=os.path.dirname(target))
    tmp_out = os.path.join(tmpdir, "frame.jpg")
    try:
        proc = subprocess.run([binary] + make_args(tmp_out), capture_output=True, text=True, env=env, timeout=25)
        if proc.returncode != 0:
            return None, f"{label} failed with exit {proc.returncode}"
        if not os.path.isfile(tmp_out) or os.path.getsize(tmp_out) == 0:
            return None, f"{label} did not create a non-empty output file"
        try:
            os.replace(tmp_out, target)
        except OSError as exc:
            return None, f"could not move captured frame into place: {exc}"
        return os.path.getsize(target), None
    except Exception as exc:
        return None, f"{label} failed: {exc}"
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


size, error = attempt(
    "/root/sensor_test",
    lambda out: ["-c", "0", "-o", out, "-w", WIDTH, "-h", HEIGHT],
    "sensor_test",
)
if error is None:
    emit("ok", path=target, size=size, binary="/root/sensor_test")

size, error2 = attempt("/usr/bin/sample_vi", lambda out: [out], "sample_vi")
if error2 is None:
    emit("ok", path=target, size=size, binary="/usr/bin/sample_vi")

if error == "not found or not executable" and error2 == "not found or not executable":
    emit("error", message="No native capture binary found")
emit("error", message="Native capture failed", sensor_test=error, sample_vi=error2)
PY
