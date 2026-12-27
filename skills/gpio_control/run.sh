#!/bin/sh
# gpio_control/run.sh — GPIO read/write via sysfs
# Environment inputs: SKILL_PIN, SKILL_DIRECTION, SKILL_VALUE
set -u

PIN="${SKILL_PIN:-504}"
DIR="${SKILL_DIRECTION:-in}"
VAL="${SKILL_VALUE:-}"
GPIO_ROOT="/sys/class/gpio"

fail() {
    python3 - "$1" "${PIN:-}" <<'PY'
import json, sys
print(json.dumps({"status": "error", "error": sys.argv[1], "pin": sys.argv[2]}))
PY
    exit 1
}

realpath_of() {
    python3 - "$1" <<'PY'
import os, sys
print(os.path.realpath(sys.argv[1]))
PY
}

check_gpio_path() {
    target="$1"
    label="$2"
    real="$(realpath_of "$target")" || fail "${label} could not be resolved"
    case "$real" in
        /sys/devices/*|/sys/class/gpio|/sys/class/gpio/*) ;;
        *) fail "${label} must resolve under /sys/devices or /sys/class/gpio" ;;
    esac
}

case "$PIN" in
    ''|*[!0-9]*) fail "pin must be a non-negative integer" ;;
    0|[1-9]|[1-9][0-9]|[1-9][0-9][0-9]|[1-9][0-9][0-9][0-9]) ;;
    *) fail "pin is out of range" ;;
esac
[ "$PIN" -le 4095 ] || fail "pin is out of range"

case "$DIR" in
    in|out) ;;
    *) fail "direction must be in or out" ;;
esac

if [ "$DIR" = "out" ]; then
    case "$VAL" in
        0|1) ;;
        *) fail "value must be 0 or 1 for an output pin" ;;
    esac
fi

GPIO_PATH="${GPIO_ROOT}/gpio${PIN}"
if [ -e "$GPIO_ROOT" ] || [ -L "$GPIO_ROOT" ]; then
    check_gpio_path "$GPIO_ROOT" "GPIO root"
fi
if [ -L "$GPIO_PATH" ]; then
    check_gpio_path "$GPIO_PATH" "gpio path"
fi

# Export pin if not already exported
if [ ! -d "$GPIO_PATH" ]; then
    if [ ! -d "$GPIO_ROOT" ]; then
        fail "GPIO sysfs is not available"
    fi
    if [ -L "${GPIO_ROOT}/export" ]; then
        fail "GPIO export path must not be a symlink"
    fi
    if ! printf '%s\n' "$PIN" > "${GPIO_ROOT}/export" 2>/dev/null; then
        fail "pin export failed"
    fi
    i=0
    while [ ! -d "$GPIO_PATH" ] && [ "$i" -lt 10 ]; do
        sleep 0.1
        i=$((i + 1))
    done
fi

if [ ! -d "$GPIO_PATH" ]; then
    fail "pin export failed"
fi
check_gpio_path "$GPIO_PATH" "gpio path"
if [ -L "${GPIO_PATH}/direction" ] || [ -L "${GPIO_PATH}/value" ]; then
    fail "gpio attribute must not be a symlink"
fi

if ! printf '%s\n' "$DIR" > "${GPIO_PATH}/direction" 2>/dev/null; then
    fail "failed to write direction"
fi

if [ "$DIR" = "out" ]; then
    if ! printf '%s\n' "$VAL" > "${GPIO_PATH}/value" 2>/dev/null; then
        fail "failed to write value"
    fi
fi

ACTUAL="$(cat "${GPIO_PATH}/value" 2>/dev/null)" || fail "failed to read value"
case "$ACTUAL" in
    0|1) ;;
    *) fail "unexpected value read from gpio" ;;
esac

if [ "$DIR" = "out" ] && [ "$ACTUAL" != "$VAL" ]; then
    fail "value readback did not match"
fi

printf '{"status":"ok","pin":"%s","direction":"%s","value":"%s"}\n' "$PIN" "$DIR" "$ACTUAL"
