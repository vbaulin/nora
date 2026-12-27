#!/bin/sh
# Set Gold Standard Environment for Compiling
export TOOLCHAIN=/root/licheerv-toolchain/riscv64-linux-musl-x86_64/bin
export PATH="$PATH:$TOOLCHAIN"
export LD_LIBRARY_PATH=/root/libs_patch/tpu_sdk_libs:/root/libs_patch/lib:/root/libs_patch/middleware_v2:/root/libs_patch/middleware_v2_3rd:/root/libs_patch:/root/libs_patch/opencv:/lib:/lib64

exec python3 - <<'PY'
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile

SOURCE = os.environ.get("SKILL_SOURCE_FILE", "/tmp/skill.cpp")
OUTPUT = os.environ.get("SKILL_OUTPUT_BIN", "/tmp/skill.bin")
LIBS = os.environ.get("SKILL_LIBS", "-lcvi_tdl -lcvi_ive_tpu -lcviruntime")
TOOLCHAIN = os.environ.get("TOOLCHAIN", "/root/licheerv-toolchain/riscv64-linux-musl-x86_64/bin")
COMPILE_TIMEOUT = 90

LEGACY_SOURCES = ("/tmp/skill.cpp",)
LEGACY_OUTPUTS = ("/tmp/skill.bin",)

SYSTEM_ALIASES = set()
for _alias, _target in (("/tmp", "/private/tmp"), ("/var", "/private/var")):
    try:
        if os.path.islink(_alias) and os.path.realpath(_alias) == _target:
            SYSTEM_ALIASES.add(_alias)
    except OSError:
        pass


def emit(payload, code):
    print(json.dumps(payload, allow_nan=False))
    sys.exit(code)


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


def approved_roots():
    resolved = []
    raw_roots = []
    for var in ("NORA_TRUSTED_ROOTS", "NORA_MEDIA_DIRS", "NORA_MEDIA_DIR", "NORA_CAPTURE_DIR"):
        raw_roots.extend(split_env(var))
    state_dir = os.environ.get("NORA_STATE_DIR", "").strip()
    if state_dir:
        raw_roots.append(os.path.join(state_dir, "media"))
    raw_roots.append("/tmp/nora")
    for root in raw_roots:
        real = sanitize_root(root)
        if real and real not in resolved:
            resolved.append(real)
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


def legacy_targets(paths):
    allowed = set()
    for item in paths:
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


def check_lexical(raw, label):
    if not isinstance(raw, str) or not raw or any(ch in raw for ch in ("\x00", "\n", "\r")):
        emit({"status": "error", "message": f"{label} must be a non-empty single-line path"}, 1)
    if not os.path.isabs(raw) or ".." in raw.split("/"):
        emit({"status": "error", "message": f"{label} must be an absolute path without '..'"}, 1)
    if raw.endswith("/") or os.path.basename(raw) in ("", ".", ".."):
        emit({"status": "error", "message": f"{label} must name a file path"}, 1)
    return raw


def find_root(real_path, roots):
    for root in roots:
        try:
            if os.path.commonpath([real_path, root]) == root:
                return root
        except ValueError:
            continue
    return None


def resolve_confined(raw, label, legacy_paths):
    check_lexical(raw, label)
    normalized = os.path.normpath(raw)
    if has_symlink_component(normalized):
        emit({
            "status": "error",
            "message": f"{label} must not be a symlink or contain symlinked components",
            "label": raw,
        }, 1)
    try:
        real = os.path.realpath(normalized)
    except OSError as exc:
        emit({"status": "error", "message": f"Could not resolve {label}: {exc}"}, 1)
    roots = approved_roots()
    if real in roots:
        emit({
            "status": "error",
            "message": f"{label} must name a file below allowed build roots, not a root directory",
            "label": raw,
        }, 1)
    allowed = real in legacy_targets(legacy_paths)
    if not allowed:
        root = find_root(real, roots)
        allowed = root is not None and real != root
    if not allowed:
        emit({"status": "error", "message": f"{label} is outside allowed build roots", label: raw}, 1)
    if os.path.islink(raw):
        emit({"status": "error", "message": f"{label} must not be a symlink", label: raw}, 1)
    return real


source_real = resolve_confined(SOURCE, "source_file", LEGACY_SOURCES)
if not os.path.isfile(source_real):
    emit({"status": "error", "message": "Source file not found", "source_file": SOURCE}, 1)
try:
    if not stat.S_ISREG(os.stat(source_real).st_mode):
        emit({"status": "error", "message": "Source path must be a regular file", "source_file": SOURCE}, 1)
except OSError as exc:
    emit({"status": "error", "message": f"Could not stat source file: {exc}", "source_file": SOURCE}, 1)

output_real = resolve_confined(OUTPUT, "output_bin", LEGACY_OUTPUTS)
if output_real == source_real:
    emit({"status": "error", "message": "Output binary must differ from source file", "binary": OUTPUT}, 1)
if os.path.lexists(output_real):
    try:
        info = os.lstat(output_real)
    except OSError as exc:
        emit({"status": "error", "message": f"Could not inspect output binary: {exc}", "binary": OUTPUT}, 1)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        emit({"status": "error", "message": "Output binary must be a regular file path", "binary": OUTPUT}, 1)

try:
    extra_libs = shlex.split(LIBS)
except ValueError as exc:
    emit({"status": "error", "message": f"Invalid SKILL_LIBS value: {exc}", "libs": LIBS}, 1)
for token in extra_libs:
    if not re.fullmatch(r"-l[A-Za-z0-9_+.\-]+", token):
        emit({
            "status": "error",
            "message": "SKILL_LIBS may only contain -l<library> flags",
            "libs": LIBS,
            "rejected": token,
        }, 1)

compiler = os.path.join(TOOLCHAIN, "g++")
if not (os.path.isfile(compiler) and os.access(compiler, os.X_OK)):
    compiler = shutil.which("g++")
if not compiler:
    emit({"status": "error", "message": "No C++ compiler found in toolchain or system PATH"}, 1)

output_parent = os.path.dirname(output_real)
if not ensure_dir_no_symlinks(output_parent):
    emit({"status": "error", "message": "Could not create output directory safely", "binary": OUTPUT}, 1)
if not os.path.isdir(output_parent):
    emit({"status": "error", "message": "Output directory is not a directory", "binary": OUTPUT}, 1)
if has_symlink_component(OUTPUT):
    emit({"status": "error", "message": "output_bin must not be a symlink or contain symlinked components", "binary": OUTPUT}, 1)
try:
    if os.path.realpath(os.path.normpath(OUTPUT)) != output_real:
        emit({"status": "error", "message": "Output directory changed during validation", "binary": OUTPUT}, 1)
except OSError as exc:
    emit({"status": "error", "message": f"Could not resolve output binary: {exc}", "binary": OUTPUT}, 1)

staging_dir = None
try:
    try:
        staging_dir = tempfile.mkdtemp(prefix=".native_compile_", dir=output_parent)
        staged_output = os.path.join(staging_dir, "output.bin")
    except OSError as exc:
        emit({"status": "error", "message": f"Could not create build staging directory: {exc}", "binary": OUTPUT}, 1)

    args = [
        compiler, source_real, "-o", staged_output,
        "-I/root/opencv-mobile-4.10.0-licheerv-nano/include/opencv4/",
        "-I/root/libs_patch/include",
        "-L/root/libs_patch/lib",
        "-L/root/libs_patch/tpu_sdk_libs",
        "-L/root/libs_patch/middleware_v2",
    ] + extra_libs + ["-lpthread", "-ldl"]

    try:
        proc = subprocess.run(
            args,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=COMPILE_TIMEOUT,
        )
    except subprocess.TimeoutExpired as exc:
        detail = exc.stderr or exc.stdout or ""
        if isinstance(detail, bytes):
            detail = detail.decode("utf-8", "replace")
        emit({
            "status": "error",
            "message": "Compilation timed out",
            "timeout": COMPILE_TIMEOUT,
            "detail": detail[-1000:],
        }, 1)
    except OSError as exc:
        emit({"status": "error", "message": f"Could not run compiler: {exc}"}, 1)
    if proc.returncode != 0:
        emit({
            "status": "error",
            "message": "Compilation failed",
            "returncode": proc.returncode,
            "detail": (proc.stderr or proc.stdout)[-1000:],
        }, 1)

    try:
        info = os.lstat(staged_output)
    except OSError as exc:
        emit({"status": "error", "message": f"Compiler produced no output binary: {exc}"}, 1)
    if not stat.S_ISREG(info.st_mode) or info.st_size <= 0:
        emit({"status": "error", "message": "Compiler produced no usable output binary"}, 1)

    try:
        os.chmod(staged_output, 0o700)
        if os.path.lexists(output_real):
            info = os.lstat(output_real)
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
                emit({"status": "error", "message": "Output binary must be a regular file path", "binary": OUTPUT}, 1)
        os.replace(staged_output, output_real)
    except OSError as exc:
        emit({"status": "error", "message": f"Could not install output binary: {exc}", "binary": OUTPUT}, 1)

    emit({"status": "ok", "binary": OUTPUT}, 0)
finally:
    if staging_dir:
        shutil.rmtree(staging_dir, ignore_errors=True)
PY
