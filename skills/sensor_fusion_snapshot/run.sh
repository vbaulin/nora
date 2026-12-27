#!/bin/sh

run_with_timeout() {
    seconds="$1"
    shift
    if command -v timeout >/dev/null 2>&1; then
        timeout "$seconds" "$@"
    else
        python3 - "$seconds" "$@" <<'PY'
import subprocess
import sys

try:
    proc = subprocess.run(
        sys.argv[2:],
        timeout=float(sys.argv[1]),
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
except Exception:
    sys.exit(124)
sys.stdout.buffer.write(proc.stdout)
sys.exit(proc.returncode)
PY
    fi
}

TEMP="unknown"
for t in /sys/class/thermal/thermal_zone*/temp; do
  if [ -f "$t" ]; then
    TEMP="$(cat "$t" 2>/dev/null | head -n 1)"
    break
  fi
done

MEM_AVAIL="$(awk '/MemAvailable:/ {print $2}' /proc/meminfo 2>/dev/null || true)"
VIDEO_COUNT="$(ls /dev/video* 2>/dev/null | wc -l | tr -d ' ')"
I2C_COUNT="unknown"
if command -v i2cdetect >/dev/null 2>&1; then
  I2C_OUTPUT="$(run_with_timeout 5 i2cdetect -y -r 1 2>/dev/null || true)"
  I2C_COUNT="$(printf '%s\n' "$I2C_OUTPUT" | awk '
    /^[ \t]*[0-9a-fA-F][0-9a-fA-F]:/ {
      sub(/^[ \t]*[0-9a-fA-F][0-9a-fA-F]:/, "")
      for (i = 1; i <= NF; i++) {
        if ($i ~ /^[0-9a-fA-F][0-9a-fA-F]$/) count++
      }
    }
    END { print count + 0 }
  ')"
fi
RECENT_DMESG="$(run_with_timeout 5 dmesg 2>/dev/null | tail -n 5 | tr '\n' ' ' || true)"
TIMESTAMP="$(date -Iseconds 2>/dev/null || date)"

python3 - "$TIMESTAMP" "$TEMP" "${MEM_AVAIL:-unknown}" "$VIDEO_COUNT" "$I2C_COUNT" "$RECENT_DMESG" <<'PY'
import json
import sys

timestamp, temp, mem_avail, video_count, i2c_count, recent_dmesg = sys.argv[1:7]
print(json.dumps({
    "status": "success",
    "timestamp": timestamp,
    "temperature_raw": temp,
    "mem_available_kb": mem_avail,
    "video_device_count": video_count,
    "i2c_device_count": i2c_count,
    "recent_dmesg": recent_dmesg,
}))
PY
