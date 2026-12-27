#!/bin/sh
# run_yolo - Canonical Maix-Python YOLO orchestrator.
# Maix Python is the primary supported path for YOLOv8/YOLOv11-style
# .cvimodel inference. Native CVI/TDL binaries remain an optional fallback.
SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"

get_field() {
    printf '%s' "$INPUT" | python3 -c '
import json
import sys
key, default = sys.argv[1], sys.argv[2]
try:
    data = json.loads(sys.stdin.read())
except Exception:
    data = {}
if not isinstance(data, dict):
    data = {}
value = data.get(key)
if value is None:
    value = default
print(value)
' "$1" "$2" 2>/dev/null
}

json_status_is_success() {
    python3 -c '
import json
import sys
raw = sys.stdin.read()
data = None
try:
    data = json.loads(raw)
except Exception:
    start, end = raw.find("{"), raw.rfind("}")
    if start >= 0 and end > start:
        try:
            data = json.loads(raw[start:end + 1])
        except Exception:
            data = None
sys.exit(0 if isinstance(data, dict) and data.get("status") == "success" else 1)
' 2>/dev/null
}

write_success_output() {
    printf '%s' "$1" | python3 -c '
import os
import sys
import tempfile

raw = sys.stdin.read()
if not raw.strip():
    sys.exit(0)
try:
    fd, tmp = tempfile.mkstemp(prefix=".yolo_output.", dir="/tmp")
except OSError:
    sys.exit(0)
try:
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(raw if raw.endswith("\n") else raw + "\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, "/tmp/yolo_output.txt")
except OSError:
    try:
        os.unlink(tmp)
    except OSError:
        pass
' 2>/dev/null
}

# 1. Parse Input from stdin
INPUT=$(cat)
BACKEND=$(get_field backend maix)
MODEL_PATH=$(get_field model_path /root/models/yolov8n_coco_320.cvimodel)
IMAGE_PATH=$(get_field image_path /tmp/capture.jpg)
THRESHOLD=$(get_field threshold 0.5)
[ -n "$BACKEND" ] || BACKEND=maix
[ -n "$MODEL_PATH" ] || MODEL_PATH=/root/models/yolov8n_coco_320.cvimodel
[ -n "$IMAGE_PATH" ] || IMAGE_PATH=/tmp/capture.jpg
[ -n "$THRESHOLD" ] || THRESHOLD=0.5

case "$BACKEND" in
    maix|auto|native) ;;
    *)
        python3 - "$BACKEND" <<'PY'
import json
import sys
print(json.dumps({
    "status": "error",
    "message": "backend must be maix, auto, or native",
    "backend": sys.argv[1],
}))
PY
        exit 1
        ;;
esac

# 2. Maix Python is now the preferred working path.
if [ "$BACKEND" != "native" ]; then
    MAIX_LIB="/usr/lib/python3.11/site-packages/maix/dl_lib"
    OUT=$(printf '%s' "$INPUT" | env LD_LIBRARY_PATH="$MAIX_LIB:/usr/lib:/lib:/lib64" python3 "$SCRIPT_DIR/run.py" 2>&1)
    STATUS=$?
    if [ "$STATUS" -eq 0 ] && printf '%s' "$OUT" | json_status_is_success; then
        printf '%s\n' "$OUT"
        write_success_output "$OUT"
        exit 0
    fi
    if [ "$BACKEND" = "maix" ]; then
        ERR=$(printf '%s' "$OUT" | python3 -c '
import json
import sys

raw = sys.stdin.read()
status = int(sys.argv[1])
model_path, image_path = sys.argv[2], sys.argv[3]
data = None
try:
    data = json.loads(raw)
except Exception:
    start, end = raw.find("{"), raw.rfind("}")
    if start >= 0 and end > start:
        try:
            data = json.loads(raw[start:end + 1])
        except Exception:
            data = None
if isinstance(data, dict):
    payload = dict(data)
    if payload.get("status") != "error":
        payload["status"] = "error"
    payload.setdefault("backend", "maix_python")
    payload["returncode"] = status
    if "signal" not in payload:
        payload["signal"] = "SIGSEGV" if status in (139, -11) or "SIGSEGV" in raw else ""
    payload.setdefault("model_path", model_path)
    payload.setdefault("image_path", image_path)
else:
    payload = {
        "status": "error",
        "backend": "maix_python",
        "returncode": status,
        "signal": "SIGSEGV" if status in (139, -11) or "SIGSEGV" in raw else "",
        "message": raw[-1200:] or "maix yolo failed",
        "model_path": model_path,
        "image_path": image_path,
    }
print(json.dumps(payload))
' "$STATUS" "$MODEL_PATH" "$IMAGE_PATH")
        printf '%s\n' "$ERR"
        exit 1
    fi
fi

# 3. Optional native fallback for explicit backend=native or backend=auto.
export LD_LIBRARY_PATH=/root/libs_patch/tpu_sdk_libs:/root/libs_patch/lib:/root/libs_patch/middleware_v2:/root/libs_patch/middleware_v2_3rd:/root/libs_patch:/root/libs_patch/opencv:/lib:/lib64

BIN_PATH=$(command -v cvi_tdl_yolo 2>/dev/null || command -v sample_yolov8 2>/dev/null || command -v yolo_detect 2>/dev/null || true)

if [ -z "$BIN_PATH" ]; then
    for p in "/root/libs_patch/bin/sample_yolov8" \
             "/root/libs_patch/bin/cvi_tdl_yolo" \
             "/usr/bin/sample_yolov8" \
             "/usr/bin/cvi_tdl_yolo" \
             "/root/yolo_detect" \
             "/mnt/system/usr/bin/cvi_tdl_yolo"; do
        if [ -x "$p" ]; then
            BIN_PATH="$p"
            break
        fi
    done
fi

if [ -n "$BIN_PATH" ]; then
    NATIVE_OUT=$(NORA_YOLO_INPUT="$INPUT" python3 - "$SCRIPT_DIR" "$BIN_PATH" <<'PY'
import importlib.util
import json
import os
import subprocess
import sys

script_dir, binary = sys.argv[1], sys.argv[2]


def emit(payload, code):
    print(json.dumps(payload))
    sys.exit(code)


spec = importlib.util.spec_from_file_location(
    "run_yolo_module", os.path.join(script_dir, "run.py")
)
if spec is None or spec.loader is None:
    emit({"status": "error", "message": "could not load run_yolo validation module"}, 1)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)

raw = os.environ.get("NORA_YOLO_INPUT", "")
try:
    params = json.loads(raw)
except Exception as exc:
    emit({"status": "error", "message": f"invalid JSON input: {exc}"}, 1)
if not isinstance(params, dict):
    emit({"status": "error", "message": "input must be a JSON object"}, 1)
try:
    request = module.validate_request(params)
except module.RequestError as exc:
    emit({"status": "error", "message": str(exc), **exc.extra}, 1)
if request["capture"]:
    emit({
        "status": "error",
        "message": "native backend does not support capture=true",
        "backend": "native",
        "model_path": request["model_path"],
        "image_path": request["image_path"],
    }, 1)

if not (os.path.isfile(binary) and os.access(binary, os.X_OK)):
    emit({
        "status": "error",
        "message": "Native YOLO binary is not executable",
        "binary": binary,
    }, 1)

argv = [
    binary,
    request["model_real"],
    request["image_real"],
    format(request["threshold"], ".17g"),
]
try:
    proc = subprocess.run(
        argv,
        capture_output=True,
        text=True,
        errors="replace",
        timeout=30,
    )
except subprocess.TimeoutExpired:
    emit({"status": "error", "message": "Native YOLO detector timed out", "binary": binary}, 1)
except Exception as exc:
    emit({"status": "error", "message": f"Native YOLO detector could not be run: {exc}", "binary": binary}, 1)

if proc.returncode != 0:
    emit({
        "status": "error",
        "message": "Native YOLO detector failed",
        "backend": "native",
        "binary": binary,
        "returncode": proc.returncode,
        "model_path": request["model_path"],
        "image_path": request["image_path"],
        "stdout": proc.stdout[-500:],
        "stderr": proc.stderr[-500:],
    }, 1)

raw_output = proc.stdout.strip()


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


parsed = parse_json_output(raw_output)
if parsed is None:
    emit({
        "status": "error",
        "message": "Native YOLO detector output was not valid JSON",
        "backend": "native",
        "binary": binary,
        "raw_output": raw_output[-500:],
    }, 1)
if isinstance(parsed, list):
    payload = {
        "status": "success",
        "backend": "native",
        "constructor": "native",
        "model_family": request["model_family"],
        "model_path": request["model_path"],
        "image_path": request["image_path"],
        "detections": parsed,
        "count": len(parsed),
    }
    emit(payload, 0)
payload = dict(parsed)
payload.setdefault("status", "success")
payload.setdefault("backend", "native")
payload.setdefault("model_path", request["model_path"])
payload.setdefault("image_path", request["image_path"])
code = 1 if payload.get("status") in ("error", "failed", "partial", "partial_success") else 0
emit(payload, code)
PY
)
    NATIVE_STATUS=$?
    printf '%s\n' "$NATIVE_OUT"
    if [ "$NATIVE_STATUS" -eq 0 ]; then
        write_success_output "$NATIVE_OUT"
        exit 0
    fi
    exit 1
fi

python3 - "$BACKEND" "$MODEL_PATH" "$IMAGE_PATH" <<'PY'
import json
import sys
print(json.dumps({
    "status": "error",
    "message": "YOLO failed: Maix path failed and no native fallback succeeded",
    "backend": sys.argv[1],
    "model_path": sys.argv[2],
    "image_path": sys.argv[3],
}))
PY
exit 1
