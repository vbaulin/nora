#!/bin/sh
# vision_state_sync - current camera -> Maix YOLO skill chain.
# This deliberately avoids v4l2/ffmpeg/direct NPU commands.

BASE_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
SKILLS_DIR="$(dirname "$BASE_DIR")"
IMAGE="${SKILL_IMAGE_PATH:-/tmp/nora/vision_sync.jpg}"
MODEL="${SKILL_MODEL_PATH:-/root/models/yolov8n_coco_320.cvimodel}"
THRESHOLD="${SKILL_THRESHOLD:-0.5}"
FAMILY="${SKILL_MODEL_FAMILY:-auto}"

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

if [ ! -f "$SKILLS_DIR/capture_image/run.py" ]; then
    fail "capture_image skill runner missing"
fi
if [ ! -x "$SKILLS_DIR/run_yolo/run.sh" ]; then
    fail "run_yolo skill runner missing"
fi

# Validate the requested capture output against explicit configured/legacy
# capture roots. The child trusted roots are built only from those approved
# roots (never from dirname of an untrusted path).
VALIDATION=$(python3 - "$IMAGE" <<'PY'
import json
import os
import secrets
import stat
import sys

raw = sys.argv[1]
LEGACY_FILES = (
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


def fail(message):
    print(json.dumps({"status": "error", "message": message, "image_path": raw}, allow_nan=False))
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
    for root in raw_roots:
        real = sanitize_root(root)
        if real and real not in resolved:
            resolved.append(real)
    return resolved


def legacy_targets():
    allowed = set()
    for item in LEGACY_FILES:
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


def find_root(real_path, roots):
    for root in roots:
        try:
            if os.path.commonpath([real_path, root]) == root:
                return root
        except ValueError:
            continue
    return None


if not isinstance(raw, str) or not raw or any(ch in raw for ch in ("\x00", "\n", "\r")):
    fail("image_path must be a non-empty single-line path")
if not os.path.isabs(raw) or ".." in raw.split("/"):
    fail("image_path must be an absolute path without '..'")
if raw.endswith("/"):
    fail("image_path must name a file, not a directory")
normalized = os.path.normpath(raw)
if os.path.basename(normalized) in ("", ".", ".."):
    fail("image_path must name a file")
if has_symlink_component(normalized):
    fail("image_path must not contain symlink components")
try:
    real = os.path.realpath(normalized)
except OSError as exc:
    fail(f"could not resolve image_path: {exc}")

roots = approved_roots()
legacy = legacy_targets()
is_legacy = real in legacy
if real in roots:
    fail("image_path must name a file below capture roots, not a root directory")
if not is_legacy and find_root(real, roots) is None:
    fail("image_path is outside allowed capture roots")
if os.path.lexists(normalized):
    info = os.lstat(normalized)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        fail("image_path must be a regular file path")

stage_path = ""
if not is_legacy:
    parent = os.path.dirname(real)
    base = os.path.basename(real)
    for _ in range(16):
        candidate = os.path.join(parent, f".{base}.{os.getpid()}.{secrets.token_hex(6)}.stage.jpg")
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
        fail "image_path validation failed"
    fi
    exit 1
}

CHILD_TRUSTED_ROOTS=$(printf '%s\n' "$VALIDATION" | sed -n '1p')
STAGE_PATH=$(printf '%s\n' "$VALIDATION" | sed -n '2p')
if [ -n "$STAGE_PATH" ]; then
    CAPTURE_TARGET="$STAGE_PATH"
else
    CAPTURE_TARGET="$IMAGE"
fi

TEMP_DIR="$(mktemp -d /tmp/vision_state_sync.XXXXXX)" || fail "could not create temporary directory"
chmod 700 "$TEMP_DIR" 2>/dev/null || true
CAPTURE_JSON="$(mktemp "$TEMP_DIR/capture.XXXXXX")" || fail "could not create temporary capture file"
YOLO_JSON="$(mktemp "$TEMP_DIR/yolo.XXXXXX")" || fail "could not create temporary yolo file"
chmod 600 "$CAPTURE_JSON" "$YOLO_JSON" 2>/dev/null || true

CAPTURE_PAYLOAD=$(python3 - "$CAPTURE_TARGET" <<'PY'
import json
import sys
print(json.dumps({"output_path": sys.argv[1]}))
PY
) || fail "could not build capture payload"
printf '%s' "$CAPTURE_PAYLOAD" | env -u NORA_MEDIA_DIRS -u NORA_MEDIA_DIR -u NORA_CAPTURE_DIR -u NORA_OUTBOX_DIR -u PICOCLAW_OUTBOX -u NORA_STATE_DIR -u TMPDIR -u TEMP -u TMP NORA_TRUSTED_ROOTS="$CHILD_TRUSTED_ROOTS" python3 "$SKILLS_DIR/capture_image/run.py" > "$CAPTURE_JSON" 2>&1
CAPTURE_EXIT=$?

CAPTURE_STATUS=$(python3 - "$CAPTURE_JSON" "$CAPTURE_EXIT" <<'PY'
import json
import sys
raw = open(sys.argv[1], errors="ignore").read()
if int(sys.argv[2]) != 0:
    print("error")
    sys.exit(0)
start, end = raw.find("{"), raw.rfind("}")
if start >= 0 and end > start:
    try:
        print(json.loads(raw[start:end + 1]).get("status", "error"))
    except Exception:
        print("error")
else:
    print("error")
PY
)

if [ "$CAPTURE_STATUS" != "success" ]; then
    python3 - "$CAPTURE_JSON" "$CAPTURE_EXIT" <<'PY'
import json
import sys
raw = open(sys.argv[1], errors="ignore").read()
print(json.dumps({
    "status": "error",
    "stage": "capture",
    "returncode": int(sys.argv[2]),
    "message": raw[-1000:],
}, allow_nan=False))
PY
    exit 1
fi

if [ -n "$STAGE_PATH" ]; then
    python3 - "$STAGE_PATH" "$IMAGE" <<'PY'
import json
import os
import stat
import sys

stage, target = sys.argv[1], sys.argv[2]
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
    print(json.dumps({
        "status": "error",
        "stage": "capture",
        "message": f"could not install captured image: {exc}",
    }, allow_nan=False))
    sys.exit(1)
PY
    if [ $? -ne 0 ]; then
        exit 1
    fi
    STAGE_PATH=""
fi

YOLO_PAYLOAD=$(python3 - "$IMAGE" "$MODEL" "$THRESHOLD" "$FAMILY" <<'PY'
import json
import sys
print(json.dumps({
    "image_path": sys.argv[1],
    "model_path": sys.argv[2],
    "threshold": float(sys.argv[3]),
    "model_family": sys.argv[4],
    "backend": "maix",
    "capture": False,
}))
PY
) || fail "could not build YOLO payload"
printf '%s' "$YOLO_PAYLOAD" | "$SKILLS_DIR/run_yolo/run.sh" > "$YOLO_JSON" 2>&1
YOLO_EXIT=$?

python3 - "$CAPTURE_JSON" "$YOLO_JSON" "$IMAGE" "$YOLO_EXIT" <<'PY'
import json
import sys


def load(path):
    raw = open(path, errors="ignore").read()
    start, end = raw.find("{"), raw.rfind("}")
    if start >= 0 and end > start:
        try:
            value = json.loads(raw[start:end + 1])
            if isinstance(value, dict):
                return value
        except Exception:
            pass
    return {"status": "error", "message": raw[-1000:]}


capture = load(sys.argv[1])
yolo = load(sys.argv[2])
yolo_exit = int(sys.argv[4])
if capture.get("status") == "success":
    capture["path"] = sys.argv[3]
status = (
    "success"
    if capture.get("status") == "success"
    and yolo_exit == 0
    and yolo.get("status") == "success"
    else "partial"
)
print(json.dumps({
    "status": status,
    "image_path": sys.argv[3],
    "capture": capture,
    "yolo": yolo,
    "object_count": yolo.get("count", 0) if isinstance(yolo, dict) else 0,
}))
sys.exit(0 if status == "success" else 1)
PY
