#!/bin/sh
BASE_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
SKILLS_DIR="$(dirname "$BASE_DIR")"

MODEL="${SKILL_MODEL_PATH:-/root/models/retinaface_320.cvimodel}"
IMAGE="${SKILL_IMAGE_PATH:-/tmp/capture.jpg}"
THRESHOLD="${SKILL_THRESHOLD:-0.5}"

fail() {
    python3 - "$1" <<'PY'
import json
import sys
print(json.dumps({"status": "error", "message": sys.argv[1]}))
PY
    exit 1
}

THRESHOLD_NUM=$(python3 - "$THRESHOLD" <<'PY'
import math
import re
import sys

raw = sys.argv[1]
if not re.fullmatch(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?", raw):
    sys.exit(1)
value = float(raw)
if not math.isfinite(value):
    sys.exit(1)
print(format(value, ".17g"))
PY
) || fail "threshold must be a finite ASCII number"

if [ -x "$SKILLS_DIR/run_tdl_detection/run.sh" ]; then
    PAYLOAD=$(python3 - "$MODEL" "$IMAGE" "$THRESHOLD_NUM" <<'PY'
import json
import sys
print(json.dumps({
    "mode": "fd",
    "model_path": sys.argv[1],
    "image_path": sys.argv[2],
    "threshold": float(sys.argv[3]),
}))
PY
) || fail "could not build TDL payload"
    printf '%s' "$PAYLOAD" | "$SKILLS_DIR/run_tdl_detection/run.sh"
elif [ -x "$SKILLS_DIR/run_yolo/run.sh" ]; then
    PAYLOAD=$(python3 - "$MODEL" "$IMAGE" "$THRESHOLD_NUM" <<'PY'
import json
import sys
print(json.dumps({
    "backend": "maix",
    "model_family": "auto",
    "model_path": sys.argv[1],
    "image_path": sys.argv[2],
    "threshold": float(sys.argv[3]),
}))
PY
) || fail "could not build YOLO payload"
    printf '%s' "$PAYLOAD" | "$SKILLS_DIR/run_yolo/run.sh"
else
    fail "run_tdl_detection and run_yolo skills are not available"
fi
