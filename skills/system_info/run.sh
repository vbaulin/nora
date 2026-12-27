#!/bin/sh
# system_info/run.sh — Collect system vitals as JSON
# No dependencies beyond busybox / standard Linux tools and python3 for JSON encoding

set -e

normalize_signed_int() {
    value="$1"
    sign=""
    case "$value" in
        -*) sign="-"; value="${value#-}" ;;
    esac
    case "$value" in
        ''|*[!0123456789]*)
            printf '0'
            return 0
            ;;
    esac
    while :; do
        case "$value" in
            0?*) value="${value#0}" ;;
            *) break ;;
        esac
    done
    [ -n "$value" ] || value=0
    if [ "$value" = "0" ]; then
        sign=""
    fi
    printf '%s%s' "$sign" "$value"
}

# CPU temperature (millidegrees → degrees)
TEMP_RAW=$(cat /sys/class/thermal/thermal_zone0/temp 2>/dev/null || true)
TEMP_RAW=$(printf '%s' "$TEMP_RAW" | tr -d ' \t\r\n')
TEMP_RAW=$(normalize_signed_int "$TEMP_RAW")
CPU_TEMP=$((TEMP_RAW / 1000))

# Memory
MEM_TOTAL=$(awk '/MemTotal/{print int($2/1024)}' /proc/meminfo 2>/dev/null || true)
case "$MEM_TOTAL" in
    ''|*[!0123456789]*)
        MEM_TOTAL=0
        ;;
esac
MEM_FREE=$(awk '/MemAvailable/{print int($2/1024)}' /proc/meminfo 2>/dev/null || true)
if [ -z "$MEM_FREE" ]; then
    MEM_FREE=$(awk '/MemFree/{print int($2/1024)}' /proc/meminfo 2>/dev/null || true)
fi
case "$MEM_FREE" in
    ''|*[!0123456789]*)
        MEM_FREE=0
        ;;
esac

# Disk
DISK_FREE=$(df -P -m / 2>/dev/null | awk 'NR==2{print $4}' || true)
case "$DISK_FREE" in
    ''|*[!0123456789]*)
        DISK_FREE=0
        ;;
esac

# Uptime
UPTIME=$(awk '{printf "%d", $1}' /proc/uptime 2>/dev/null || true)
case "$UPTIME" in
    ''|*[!0123456789]*)
        UPTIME=0
        ;;
esac

# Kernel
KERNEL=$(uname -r 2>/dev/null || echo unknown)

# Modules count
MODULES=$(cat /proc/modules 2>/dev/null | wc -l | tr -d ' ' || true)
case "$MODULES" in
    ''|*[!0123456789]*)
        MODULES=0
        ;;
esac

# Network interfaces
NET_IFS=$(ip -o addr show 2>/dev/null | awk '{printf "%s:%s ", $2, $4}' || true)
[ -n "$NET_IFS" ] || NET_IFS="unknown"

# Load average
LOAD=$(cat /proc/loadavg 2>/dev/null | awk '{print $1}' || true)
[ -n "$LOAD" ] || LOAD="unknown"

python3 - "$CPU_TEMP" "$MEM_TOTAL" "$MEM_FREE" "$DISK_FREE" "$UPTIME" "$KERNEL" "$MODULES" "$NET_IFS" "$LOAD" <<'PY'
import json
import sys

cpu_temp, mem_total, mem_free, disk_free, uptime, kernel, modules, net_ifs, load = sys.argv[1:10]
print(json.dumps({
    "cpu_temp_c": int(cpu_temp),
    "ram_total_mb": int(mem_total),
    "ram_free_mb": int(mem_free),
    "disk_free_mb": int(disk_free),
    "uptime_seconds": int(uptime),
    "kernel": kernel,
    "modules_loaded": int(modules),
    "network_interfaces": net_ifs,
    "load_avg": load,
}))
PY
