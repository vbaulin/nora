#!/bin/sh
# pwm_control/run.sh
# Params: SKILL_CHANNEL, SKILL_PERIOD, SKILL_DUTY_CYCLE, SKILL_ENABLE
set -u

CH="${SKILL_CHANNEL:-0}"
PERIOD="${SKILL_PERIOD:-1000000}"
DUTY="${SKILL_DUTY_CYCLE:-500000}"
ENABLE="${SKILL_ENABLE:-1}"

CHIP="/sys/class/pwm/pwmchip0"

fail() {
    python3 - "$1" "${CH:-}" <<'PY'
import json, sys
print(json.dumps({"status": "failed", "error": sys.argv[1], "channel": sys.argv[2]}))
PY
    exit 1
}

realpath_of() {
    python3 - "$1" <<'PY'
import os, sys
print(os.path.realpath(sys.argv[1]))
PY
}

check_pwm_path() {
    target="$1"
    label="$2"
    real="$(realpath_of "$target")" || fail "${label} could not be resolved"
    case "$real" in
        /sys/devices/*|/sys/class/pwm|/sys/class/pwm/*) ;;
        *) fail "${label} must resolve under /sys/devices or /sys/class/pwm" ;;
    esac
}

case "$CH" in
    ''|*[!0-9]*) fail "channel must be a non-negative integer" ;;
    0|[1-9]|[1-9][0-9]) ;;
    *) fail "channel is out of range" ;;
esac
[ "$CH" -le 63 ] || fail "channel is out of range"

for VALUE in "$PERIOD" "$DUTY" "$ENABLE"; do
    case "$VALUE" in
        ''|*[!0-9]*) fail "period, duty_cycle and enable must be non-negative integers" ;;
    esac
    [ "${#VALUE}" -le 10 ] || fail "numeric value is out of range"
done
case "$PERIOD" in
    0|[1-9]*) ;;
    *) fail "period is out of range" ;;
esac
case "$DUTY" in
    0|[1-9]*) ;;
    *) fail "duty_cycle is out of range" ;;
esac
case "$ENABLE" in
    0|1) ;;
    *) fail "enable must be 0 or 1" ;;
esac
[ "$PERIOD" -ge 1 ] && [ "$PERIOD" -le 1000000000 ] || fail "period is out of range"
[ "$DUTY" -ge 0 ] && [ "$DUTY" -le 1000000000 ] || fail "duty_cycle is out of range"
[ "$DUTY" -le "$PERIOD" ] || fail "duty_cycle must not exceed period"

PWM_DIR="${CHIP}/pwm${CH}"
if [ -e "$CHIP" ] || [ -L "$CHIP" ]; then
    check_pwm_path "$CHIP" "PWM chip"
fi
if [ -L "$PWM_DIR" ]; then
    check_pwm_path "$PWM_DIR" "PWM channel"
fi

# 1. Export if needed
if [ ! -d "$PWM_DIR" ]; then
    if [ ! -d "$CHIP" ]; then
        fail "PWM sysfs is not available"
    fi
    if [ -L "${CHIP}/export" ]; then
        fail "PWM export path must not be a symlink"
    fi
    if ! printf '%s\n' "$CH" > "${CHIP}/export" 2>/dev/null; then
        fail "Failed to export PWM channel $CH"
    fi
    i=0
    while [ ! -d "$PWM_DIR" ] && [ "$i" -lt 10 ]; do
        sleep 0.1
        i=$((i + 1))
    done
fi

if [ ! -d "$PWM_DIR" ]; then
    fail "Failed to export PWM channel $CH"
fi
check_pwm_path "$PWM_DIR" "PWM channel"
for ATTR in period duty_cycle enable; do
    if [ -L "${PWM_DIR}/${ATTR}" ]; then
        fail "PWM attribute ${ATTR} must not be a symlink"
    fi
done

# 2. Configure: period first, then duty_cycle, then enable.
if ! printf '%s\n' "$PERIOD" > "${PWM_DIR}/period" 2>/dev/null; then
    fail "failed to write period"
fi
if ! printf '%s\n' "$DUTY" > "${PWM_DIR}/duty_cycle" 2>/dev/null; then
    fail "failed to write duty_cycle"
fi
if ! printf '%s\n' "$ENABLE" > "${PWM_DIR}/enable" 2>/dev/null; then
    fail "failed to write enable"
fi

ACTUAL_PERIOD="$(cat "${PWM_DIR}/period" 2>/dev/null)" || fail "failed to read period"
ACTUAL_DUTY="$(cat "${PWM_DIR}/duty_cycle" 2>/dev/null)" || fail "failed to read duty_cycle"
ACTUAL_ENABLE="$(cat "${PWM_DIR}/enable" 2>/dev/null)" || fail "failed to read enable"
[ "$ACTUAL_PERIOD" = "$PERIOD" ] || fail "period readback did not match"
[ "$ACTUAL_DUTY" = "$DUTY" ] || fail "duty_cycle readback did not match"
[ "$ACTUAL_ENABLE" = "$ENABLE" ] || fail "enable readback did not match"

printf '{"channel":%s,"period":%s,"duty_cycle":%s,"enabled":%s,"status":"success"}\n' \
    "$CH" "$PERIOD" "$DUTY" "$ENABLE"
