#!/bin/sh

BASE_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
OUTPUT_DIR="${SKILL_OUTPUT_DIR:-/tmp/nora/observations}"
LABEL="${SKILL_LABEL:-scene}"
MODEL_PATH="${SKILL_MODEL_PATH:-/root/models/yolov8n_coco_320.cvimodel}"
THRESHOLD="${SKILL_THRESHOLD:-0.5}"
TS="$(date +%Y%m%d_%H%M%S)_$$"
SAFE_LABEL="$(printf '%s' "$LABEL" | tr -c 'A-Za-z0-9_-' '_')"
IMAGE_PATH="${OUTPUT_DIR}/${SAFE_LABEL}_${TS}.jpg"

umask 077
TEMP_DIR=""
STAGE_PATH=""

cleanup() {
    if [ -n "$STAGE_PATH" ]; then
        rm -f "$STAGE_PATH" 2>/dev/null || true
    fi
    if [ -n "$TEMP_DIR" ]; then
        rm -rf "$TEMP_DIR"
    fi
}
trap cleanup EXIT

fail() {
    python3 - "$1" <<'PY'
import json
import sys
print(json.dumps({"status": "error", "message": sys.argv[1]}))
PY
    exit 1
}

case "$THRESHOLD" in
    ''|*[!0-9.]*|*.*.*|.)
        fail "threshold must be numeric"
        ;;
esac

# Validate the requested output directory against explicit configured/legacy
# capture roots. The child trusted roots are built only from those approved
# roots (never from dirname of an untrusted path).
VALIDATION=$(python3 - "$OUTPUT_DIR" <<'PY'
import json
import os
import secrets
import stat
import sys

raw = sys.argv[1]
LEGACY_DIRS = ("/tmp/observations",)
SYSTEM_ALIASES = set()
for _alias, _target in (("/tmp", "/private/tmp"), ("/var", "/private/var")):
    try:
        if os.path.islink(_alias) and os.path.realpath(_alias) == _target:
            SYSTEM_ALIASES.add(_alias)
    except OSError:
        pass


def fail(message):
    print(json.dumps({"status": "error", "message": message, "output_dir": raw}, allow_nan=False))
    sys.exit(1)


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
    raw_roots.extend(LEGACY_DIRS)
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


if not isinstance(raw, str) or not raw or any(ch in raw for ch in ("\x00", "\n", "\r")):
    fail("output_dir must be a non-empty single-line path")
if not os.path.isabs(raw) or ".." in raw.split("/"):
    fail("output_dir must be an absolute path without '..'")
normalized = os.path.normpath(raw)
if normalized == "/":
    fail("output_dir is outside allowed capture roots")
if has_symlink_component(normalized):
    fail("output_dir must not contain symlink components")
try:
    real = os.path.realpath(normalized)
except OSError as exc:
    fail(f"could not resolve output_dir: {exc}")

roots = approved_roots()
legacy_roots = set()
for item in LEGACY_DIRS:
    real_legacy = sanitize_root(item)
    if real_legacy:
        legacy_roots.add(real_legacy)
matched = None
for root in roots:
    try:
        if os.path.commonpath([real, root]) == root:
            matched = root
            break
    except ValueError:
        continue
if matched is None:
    fail("output_dir is outside allowed capture roots")
if real in roots and real not in legacy_roots:
    fail("output_dir must name a directory below capture roots, not a root directory")
if os.path.lexists(normalized):
    info = os.lstat(normalized)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        fail("output_dir must be a directory and not a symlink")
if not ensure_dir_no_symlinks(real):
    fail("could not create output directory safely")
if has_symlink_component(normalized):
    fail("output_dir must not contain symlink components")
try:
    if os.path.realpath(normalized) != real:
        fail("output_dir changed during validation")
except OSError as exc:
    fail(f"could not resolve output_dir: {exc}")
if not os.path.isdir(normalized):
    fail("output_dir must be a directory")

stage_path = ""
for _ in range(16):
    candidate = os.path.join(real, f".observe_stage.{os.getpid()}.{secrets.token_hex(6)}.jpg")
    if not os.path.lexists(candidate):
        stage_path = candidate
        break
if not stage_path:
    fail("could not allocate capture staging path")
print(os.pathsep.join(roots))
print(stage_path)
PY
) || {
    if [ -n "$VALIDATION" ]; then
        printf '%s\n' "$VALIDATION"
    else
        fail "output_dir validation failed"
    fi
    exit 1
}

CHILD_TRUSTED_ROOTS=$(printf '%s\n' "$VALIDATION" | sed -n '1p')
STAGE_PATH=$(printf '%s\n' "$VALIDATION" | sed -n '2p')
if [ -z "$STAGE_PATH" ]; then
    fail "could not allocate capture staging path"
fi

TEMP_DIR="$(mktemp -d /tmp/observe_scene.XXXXXX)" || fail "could not create temporary directory"
chmod 700 "$TEMP_DIR" 2>/dev/null || true
CAPTURE_JSON="$(mktemp "$TEMP_DIR/capture.XXXXXX")" || fail "could not create temporary capture file"
YOLO_JSON="$(mktemp "$TEMP_DIR/yolo.XXXXXX")" || fail "could not create temporary yolo file"
COLOR_JSON="$(mktemp "$TEMP_DIR/color.XXXXXX")" || fail "could not create temporary color file"
chmod 600 "$CAPTURE_JSON" "$YOLO_JSON" "$COLOR_JSON" 2>/dev/null || true

CAPTURE_PAYLOAD=$(python3 - "$STAGE_PATH" <<'PY'
import json
import sys
print(json.dumps({"output_path": sys.argv[1]}))
PY
) || fail "could not build capture payload"
printf '%s' "$CAPTURE_PAYLOAD" | env -u NORA_MEDIA_DIRS -u NORA_MEDIA_DIR -u NORA_CAPTURE_DIR -u NORA_OUTBOX_DIR -u PICOCLAW_OUTBOX -u NORA_STATE_DIR -u TMPDIR -u TEMP -u TMP NORA_TRUSTED_ROOTS="$CHILD_TRUSTED_ROOTS" python3 "$BASE_DIR/../capture_image/run.py" > "$CAPTURE_JSON" 2>&1
CAPTURE_STATUS=$?

CAPTURE_OK=0
if [ "$CAPTURE_STATUS" -eq 0 ] && python3 - "$CAPTURE_JSON" <<'PY'
import json
import sys
raw = open(sys.argv[1], errors="ignore").read()
start, end = raw.find("{"), raw.rfind("}")
if start < 0 or end <= start:
    sys.exit(1)
try:
    data = json.loads(raw[start:end + 1])
except Exception:
    sys.exit(1)
sys.exit(0 if isinstance(data, dict) and data.get("status") == "success" else 1)
PY
then
    CAPTURE_OK=1
fi

if [ "$CAPTURE_OK" -eq 1 ]; then
    if ! python3 - "$STAGE_PATH" "$IMAGE_PATH" "$CAPTURE_JSON" <<'PY'
import json
import os
import stat
import sys

stage, target, capture_json = sys.argv[1], sys.argv[2], sys.argv[3]
try:
    normalized = os.path.normpath(target)
    install_path = os.path.join(os.path.dirname(os.path.normpath(stage)), os.path.basename(normalized))
    if os.path.islink(install_path):
        raise ValueError("image_path must not be a symlink")
    if os.path.lexists(install_path):
        info = os.lstat(install_path)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("image_path must be a regular file path")
    os.replace(stage, install_path)
except Exception as exc:
    with open(capture_json, "w", encoding="utf-8") as handle:
        json.dump({
            "status": "error",
            "message": f"could not install captured image: {exc}",
        }, handle, allow_nan=False)
    sys.exit(1)
PY
    then
        CAPTURE_OK=0
    else
        STAGE_PATH=""
    fi
fi

if [ "$CAPTURE_OK" -eq 1 ]; then
    YOLO_PAYLOAD=$(python3 - "$IMAGE_PATH" "$MODEL_PATH" "$THRESHOLD" <<'PY'
import json
import sys
print(json.dumps({
    "image_path": sys.argv[1],
    "model_path": sys.argv[2],
    "threshold": float(sys.argv[3]),
}))
PY
) || fail "could not build YOLO payload"
    printf '%s' "$YOLO_PAYLOAD" | "$BASE_DIR/../run_yolo/run.sh" > "$YOLO_JSON" 2>&1
    if [ -f "$BASE_DIR/../agri_color_index/run.py" ]; then
        COLOR_PAYLOAD=$(python3 - "$IMAGE_PATH" <<'PY'
import json
import sys
print(json.dumps({"image_path": sys.argv[1]}))
PY
) || fail "could not build color payload"
        printf '%s' "$COLOR_PAYLOAD" | python3 "$BASE_DIR/../agri_color_index/run.py" > "$COLOR_JSON" 2>&1
    else
        printf '{"status":"skipped","message":"agri_color_index unavailable"}' > "$COLOR_JSON"
    fi
else
    printf '{"status":"skipped","message":"capture failed"}' > "$YOLO_JSON"
    printf '{"status":"skipped","message":"capture failed"}' > "$COLOR_JSON"
fi

python3 - "$CAPTURE_JSON" "$YOLO_JSON" "$COLOR_JSON" "$IMAGE_PATH" "$LABEL" <<'PY'
import json
import sys
import time


def load(path):
    try:
        raw = open(path, errors="ignore").read()
        start = raw.find("{")
        end = raw.rfind("}")
        if start >= 0 and end > start:
            try:
                value = json.loads(raw[start:end + 1])
                if isinstance(value, dict):
                    return value
            except Exception:
                pass
        return {"status": "error", "message": raw[-400:]}
    except Exception as exc:
        return {"status": "error", "message": str(exc)}


capture = load(sys.argv[1])
yolo = load(sys.argv[2])
color = load(sys.argv[3])
if capture.get("status") == "success":
    capture["path"] = sys.argv[4]
capture_ok = capture.get("status") == "success"
yolo_ok = yolo.get("status") == "success"
if capture_ok and yolo_ok:
    status = "success"
elif capture_ok:
    status = "partial"
else:
    status = "error"
print(json.dumps({
    "status": status,
    "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    "label": sys.argv[5],
    "image_path": sys.argv[4],
    "capture": capture,
    "yolo": yolo,
    "color": color,
    "object_count": yolo.get("count", 0) if isinstance(yolo, dict) else 0
}))
sys.exit(0 if status == "success" else 1)
PY
