#!/bin/sh
# npu_inspect/run.sh — Check NPU status using native tools
# Usage: SKILL_MODEL_PATH=/path/to/model.cvimodel ./run.sh
exec python3 - <<'PY'
import json
import os
import shutil
import stat
import subprocess
import sys

TPU_DEV = "/dev/cvitpu0"
LD_LIBRARY_PATH = "/root/libs_patch/tpu_sdk_libs:/root/libs_patch/lib:/root/libs_patch/middleware_v2:/root/libs_patch/middleware_v2_3rd:/root/libs_patch:/root/libs_patch/opencv:/lib:/lib64"
MODEL_DIRS = (
    "/root/models",
    "/root/models_for_benchmark",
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


def model_roots():
    values = []
    for env_name in ("NORA_TRUSTED_ROOTS", "NORA_MEDIA_DIRS", "NORA_MEDIA_DIR", "NORA_CAPTURE_DIR"):
        values.extend(split_env(env_name))
    state_dir = os.environ.get("NORA_STATE_DIR", "").strip()
    if state_dir:
        values.append(os.path.join(state_dir, "media"))
    values.append("/tmp/nora")
    values.extend(MODEL_DIRS)
    values.extend(split_env("NORA_MODEL_DIRS"))
    return resolve_roots(values)


def confined_model_path(path):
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
    for root in model_roots():
        try:
            if os.path.commonpath([real, root]) == root and real != root:
                return real
        except ValueError:
            continue
    return None


def emit(payload, code):
    print(json.dumps(payload))
    sys.exit(code)


base = {
    "device": TPU_DEV,
    "libs": LD_LIBRARY_PATH,
}

model_path = os.environ.get("SKILL_MODEL_PATH", "").strip()
resolved = None
if model_path:
    resolved = confined_model_path(model_path)
    if resolved is None:
        emit({**base, "status": "error", "probe": "N/A", "error": "model_path is outside allowed model roots"}, 1)
    if not os.path.isfile(resolved):
        emit({**base, "status": "error", "probe": "N/A", "error": "model_path not found"}, 1)
    if os.path.getsize(resolved) == 0:
        emit({**base, "status": "error", "probe": "N/A", "error": "model_path is empty"}, 1)

if not os.path.exists(TPU_DEV):
    emit({**base, "status": "missing", "probe": "N/A"}, 0)

if not resolved:
    emit({**base, "status": "available", "probe": "N/A"}, 0)

tool = shutil.which("cvimodel_tool") or "/usr/bin/cvimodel_tool"
if not os.path.isfile(tool) or not os.access(tool, os.X_OK):
    emit({**base, "status": "error", "probe": "N/A", "error": "cvimodel_tool not found"}, 1)

try:
    env = os.environ.copy()
    env["LD_LIBRARY_PATH"] = LD_LIBRARY_PATH
    env["SDK_PATCH"] = "/root/libs_patch"
    proc = subprocess.run(
        [tool, "-i", resolved],
        capture_output=True,
        text=True,
        errors="replace",
        timeout=5,
        env=env,
    )
except Exception as exc:
    emit({**base, "status": "error", "probe": f"probe failed: {exc}"}, 1)

output = (proc.stdout + "\n" + proc.stderr).splitlines()
lines = [
    line.strip() for line in output
    if any(token in line for token in ("Chip", "Version", "Output")) and line.strip()
]
probe = " ".join(lines)

if proc.returncode != 0:
    detail = " ".join(line.strip() for line in output if line.strip())[-500:]
    emit({
        **base,
        "status": "error",
        "probe": probe or "N/A",
        "returncode": proc.returncode,
        "error": f"cvimodel_tool failed with exit code {proc.returncode}" + (f": {detail}" if detail else ""),
    }, 1)

emit({**base, "status": "available", "probe": probe or "N/A"}, 0)
PY
