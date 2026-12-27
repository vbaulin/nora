#!/bin/sh
# npu-pipeline/run.sh — Lean Binary Wrapper (Streaming)
# Usage: SKILL_RTSP_URL=rtsp://... SKILL_MODEL_PATH=/root/models/yolov8n.cvimodel ./run.sh
#
# The executable is fixed and is never selected by caller parameters. Arguments
# are passed directly to the binary (no shell), validated, and the process is
# checked for liveness before reporting success.

set -u

BIN="/usr/bin/npu_pipeline"
URL="${SKILL_RTSP_URL:-rtsp://127.0.0.1:8554/live}"
MODEL="${SKILL_MODEL_PATH:-/root/models/yolov8n.cvimodel}"
MODEL_ROOT="/root/models"

# Keep the NPU runtime usable when the wrapper is invoked standalone.
SDK_LIBS="/root/libs_patch/tpu_sdk_libs:/root/libs_patch/lib:/root/libs_patch/middleware_v2:/root/libs_patch/middleware_v2_3rd:/root/libs_patch:/root/libs_patch/opencv:/lib:/lib64"
if [ -n "${LD_LIBRARY_PATH:-}" ]; then
    export LD_LIBRARY_PATH="${SDK_LIBS}:${LD_LIBRARY_PATH}"
else
    export LD_LIBRARY_PATH="${SDK_LIBS}"
fi

json_error() {
    python3 - "$1" "${2:-}" <<'PY'
import json, sys
payload = {"status": "error", "message": sys.argv[1]}
if len(sys.argv) > 2 and sys.argv[2]:
    payload["log"] = sys.argv[2][-2000:]
print(json.dumps(payload))
PY
}

if [ ! -x "$BIN" ] || [ -L "$BIN" ]; then
    json_error "Hardware pipeline binary not found at $BIN."
    exit 1
fi

exec python3 - "$BIN" "$URL" "$MODEL" "$MODEL_ROOT" <<'PY'
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time

binary, url, model, model_root = sys.argv[1:5]

def fail(message, log=""):
    payload = {"status": "error", "message": message}
    if log:
        payload["log"] = log[-2000:]
    print(json.dumps(payload))
    raise SystemExit(1)

if not re.fullmatch(r"rtsp://[A-Za-z0-9._~:/?#\[\]@!$&'()*+,;=%-]+", url):
    fail("rtsp_url must be a safe rtsp:// URL without whitespace or control characters")
if "\x00" in model or not os.path.isabs(model):
    fail("model_path must be an absolute path under /root/models")

root_path = os.path.normpath(model_root)
model_path = os.path.normpath(model)
if model_path == root_path or not model_path.startswith(root_path + os.sep):
    fail("model_path must be a regular file under /root/models")
relative = os.path.relpath(model_path, root_path)
parts = [part for part in relative.split(os.sep) if part]
if not parts or any(part in (".", "..") for part in parts):
    fail("model_path must be a regular file under /root/models")

# Walk the lexical path from the model root and reject symlinks at any level.
if os.path.islink(root_path):
    fail("model_path must not contain symlinks")
try:
    root_info = os.lstat(root_path)
except OSError as exc:
    fail(f"model file {model_path} not found: {exc.strerror or exc}")
if not stat.S_ISDIR(root_info.st_mode):
    fail("model_path must be a regular file under /root/models")
current = root_path
for index, part in enumerate(parts):
    current = os.path.join(current, part)
    try:
        info = os.lstat(current)
    except OSError as exc:
        fail(f"model file {model_path} not found: {exc.strerror or exc}")
    if stat.S_ISLNK(info.st_mode):
        fail("model_path must not contain symlinks")
    if index < len(parts) - 1:
        if not stat.S_ISDIR(info.st_mode):
            fail("model_path must be a regular file under /root/models")
    elif not stat.S_ISREG(info.st_mode):
        fail("model_path must be a regular file under /root/models")

log_path = None
try:
    fd, log_path = tempfile.mkstemp(prefix="npu_pipeline_", suffix=".log")
    try:
        os.fchmod(fd, 0o600)
        log_handle = os.fdopen(fd, "ab")
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        raise
    with log_handle:
        try:
            process = subprocess.Popen(
                [binary, url, model_path],
                stdin=subprocess.DEVNULL,
                stdout=log_handle,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                close_fds=True,
            )
        except OSError as exc:
            fail(f"could not start pipeline binary: {exc}")
    time.sleep(0.2)
    returncode = process.poll()
    if returncode is not None:
        log = ""
        try:
            read_fd = os.open(log_path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            with os.fdopen(read_fd, "r", encoding="utf-8", errors="replace") as handle:
                log = handle.read()
        except OSError:
            log = ""
        fail(f"pipeline binary exited immediately with code {returncode}", log)
    print(json.dumps({"status": "running", "pid": process.pid, "url": url}))
finally:
    if log_path and os.path.lexists(log_path):
        try:
            os.unlink(log_path)
        except OSError:
            pass
PY
