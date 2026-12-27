#!/bin/sh

emit_json() {
    python3 - "$@" <<'PY'
import json
import sys

payload = {"status": sys.argv[1]}
args = sys.argv[2:]
for index in range(0, len(args) - 1, 2):
    payload[args[index]] = args[index + 1]
print(json.dumps(payload))
PY
}

log() {
    printf '%s\n' "$*" >&2
}

normalize_uint() {
    value="$1"
    case "$value" in
        ''|*[!0123456789]*)
            return 1
            ;;
    esac
    while :; do
        case "$value" in
            0?*) value="${value#0}" ;;
            *) break ;;
        esac
    done
    [ -n "$value" ] || value=0
    printf '%s' "$value"
}

run_bounded() {
    if command -v timeout >/dev/null 2>&1; then
        timeout 5 "$@" >/dev/null 2>&1
    else
        python3 - "$@" >/dev/null 2>&1 <<'PY'
import subprocess
import sys

try:
    proc = subprocess.run(sys.argv[1:], timeout=5)
    sys.exit(proc.returncode)
except subprocess.TimeoutExpired:
    sys.exit(124)
except Exception:
    sys.exit(125)
PY
    fi
}

TIMESTAMP_RAW="${SKILL_TIMESTAMP:-}"

# 1. Manual Sync (Priority)
if [ -n "$TIMESTAMP_RAW" ]; then
    if ! TIMESTAMP=$(normalize_uint "$TIMESTAMP_RAW"); then
        emit_json error method manual message "timestamp must be numeric epoch seconds" timestamp "$TIMESTAMP_RAW"
        exit 1
    fi
    log "Setting time to manual timestamp: $TIMESTAMP"
    if ! date -s "@$TIMESTAMP" >/dev/null 2>&1; then
        emit_json error method manual message "date -s failed" timestamp "$TIMESTAMP"
        exit 1
    fi
    ACTUAL_RAW=$(date +%s 2>/dev/null || true)
    if ! ACTUAL=$(normalize_uint "$ACTUAL_RAW"); then
        emit_json error method manual message "could not verify clock after date -s" timestamp "$TIMESTAMP"
        exit 1
    fi
    DIFF=$((ACTUAL - TIMESTAMP))
    if [ "$DIFF" -lt 0 ]; then
        DIFF=$(( -DIFF ))
    fi
    if [ "$DIFF" -gt 60 ]; then
        emit_json error method manual message "clock did not reach requested timestamp" timestamp "$TIMESTAMP" actual_epoch "$ACTUAL"
        exit 1
    fi
    emit_json success method manual time "$(date)" epoch "$ACTUAL"
    exit 0
fi

# 2. Network Sync (NTP)
log "Attempting network time sync..."
SYNC_METHOD=""
if command -v ntpdate >/dev/null 2>&1; then
    if run_bounded ntpdate -u pool.ntp.org; then
        SYNC_METHOD="ntpdate"
    fi
fi
if [ -z "$SYNC_METHOD" ] && command -v chronyc >/dev/null 2>&1; then
    if run_bounded chronyc makestep; then
        SYNC_METHOD="chronyc"
    fi
fi

if [ -n "$SYNC_METHOD" ]; then
    emit_json success method network tool "$SYNC_METHOD" time "$(date)"
    exit 0
fi

emit_json failed method network message "No network time source succeeded (ntpdate/chronyc unavailable or failed)" time "$(date 2>/dev/null || true)"
exit 1
