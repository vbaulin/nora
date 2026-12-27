#!/bin/sh
# adc_read/run.sh
# SKILL_CHANNEL is provided by engine
# Mirrors the executor's board-specific SARADC path probing and echo-read protocol.
set -u

CH="${SKILL_CHANNEL:-0}"

fail() {
    python3 - "$1" "${CH:-}" <<'PY'
import json, sys
print(json.dumps({"error": sys.argv[1], "status": "failed", "channel": sys.argv[2]}))
PY
    exit 1
}

case "$CH" in
    ''|*[!0-9]*) fail "channel must be a non-negative integer" ;;
    0|[1-9]|[1-9][0-9]) ;;
    *) fail "channel is out of range" ;;
esac
[ "$CH" -le 63 ] || fail "channel is out of range"

PATH_FOUND=""
SPECIAL="/sys/class/cvi-saradc/cvi-saradc0/device/cv_saradc"
if [ -e "$SPECIAL" ]; then
    PATH_FOUND="$SPECIAL"
else
    CAND="/sys/devices/platform/soc/4410000.adc/cvi-adc/in_voltage${CH}_raw"
    if [ -e "$CAND" ]; then
        PATH_FOUND="$CAND"
    fi
fi

if [ -z "$PATH_FOUND" ]; then
    for CAND in \
        /sys/class/cvi-adc/cvi-adc*/in_voltage${CH}_raw \
        /sys/bus/iio/devices/iio:device*/in_voltage${CH}_raw \
        /sys/class/adc/*/in_voltage${CH}_raw; do
        if [ -e "$CAND" ]; then
            PATH_FOUND="$CAND"
            break
        fi
    done
fi

if [ -z "$PATH_FOUND" ]; then
    FALLBACK="/sys/bus/iio/devices/iio:device0/in_voltage${CH}_raw"
    if [ -e "$FALLBACK" ]; then
        PATH_FOUND="$FALLBACK"
    else
        fail "ADC device not found for channel ${CH} (probed cvi-saradc, cvi-adc, iio:device*)"
    fi
fi

exec python3 - "$CH" "$PATH_FOUND" <<'PY'
import fcntl
import json
import math
import os
import sys
import time

channel, path = sys.argv[1], sys.argv[2]
try:
    if os.path.basename(path) == "cv_saradc" or "cvi-saradc" in path:
        fd = os.open(path, os.O_RDWR)
        try:
            handle = os.fdopen(fd, "r+b", buffering=0)
        except Exception:
            os.close(fd)
            raise
        with handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            handle.write((channel + "\n").encode())
            time.sleep(0.025)
            handle.seek(0)
            raw = handle.read().decode("utf-8", "replace").strip()
        protocol = "echo-read-locked"
    else:
        with open(path, "r", encoding="utf-8") as handle:
            raw = handle.read().strip()
        protocol = "standard"
    if not raw:
        raise ValueError("empty ADC reading")
    try:
        raw_value = int(raw)
    except ValueError:
        try:
            raw_value = float(raw)
        except ValueError:
            raw_value = raw
        else:
            if not math.isfinite(raw_value):
                raise ValueError("ADC reading is not finite")
    print(json.dumps({
        "channel": int(channel),
        "raw_value": raw_value,
        "path": path,
        "protocol": protocol,
        "status": "success",
    }, allow_nan=False))
except Exception as exc:
    print(json.dumps({
        "error": f"failed to read ADC: {exc}",
        "status": "failed",
        "channel": channel,
        "path": path,
    }, allow_nan=False))
    sys.exit(1)
PY
