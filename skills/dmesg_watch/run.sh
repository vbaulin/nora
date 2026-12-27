#!/bin/sh
# dmesg_watch/run.sh — Parse kernel messages for hardware diagnostics
# Environment inputs: SKILL_LINES, SKILL_FILTER

LINES="${SKILL_LINES:-30}"
FILTER="${SKILL_FILTER:-error|fail|warn|cvi|sensor}"

exec python3 - "$LINES" "$FILTER" <<'PY'
import json
import re
import subprocess
import sys

lines_raw, pattern = sys.argv[1], sys.argv[2]
try:
    lines = int(lines_raw)
except ValueError:
    print(json.dumps({"status": "error", "message": "lines must be a non-negative integer", "lines": lines_raw}))
    sys.exit(1)
if lines < 0:
    print(json.dumps({"status": "error", "message": "lines must be a non-negative integer", "lines": lines_raw}))
    sys.exit(1)

try:
    proc = subprocess.run(["dmesg"], capture_output=True, text=True, errors="replace", timeout=5)
except Exception as exc:
    print(json.dumps({"status": "error", "message": f"dmesg failed: {exc}"}))
    sys.exit(1)
if proc.returncode != 0:
    print(json.dumps({
        "status": "error",
        "message": "dmesg failed",
        "returncode": proc.returncode,
        "stderr": proc.stderr[-500:],
    }))
    sys.exit(1)

try:
    rx = re.compile(pattern, re.IGNORECASE)
except re.error as exc:
    print(json.dumps({"status": "error", "message": f"invalid filter: {exc}", "filter": pattern}))
    sys.exit(1)

all_lines = proc.stdout.splitlines()
selected = all_lines[-lines:] if lines else []
matched = [line for line in selected if rx.search(line)]
errors = sum(1 for line in matched if re.search(r"error", line, re.IGNORECASE))
warnings = sum(1 for line in matched if re.search(r"warn", line, re.IGNORECASE))
cvi_msgs = sum(1 for line in matched if re.search(r"cvi", line, re.IGNORECASE))
print(json.dumps({
    "status": "success",
    "total_matches": len(matched),
    "errors": errors,
    "warnings": warnings,
    "cvitek_messages": cvi_msgs,
    "recent_lines": "|".join(matched[-5:]),
}))
PY
