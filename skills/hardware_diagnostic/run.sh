#!/bin/sh

# Diagnostic script for LicheeRV Nano SDK
# Checks for libraries and SDR firmware
exec python3 - <<'PY'
import json
import os
import sys

try:
    libraries = {}
    for lib in ("libcvikernel.so", "libcvimath.so", "libcviruntime.so"):
        present = os.path.isfile(f"/lib/{lib}") or os.path.isfile(f"/lib64/{lib}")
        libraries[lib] = "found" if present else "missing"
    libraries["check"] = "complete"
    firmware = []
    if os.path.isdir("/mnt/cfg/param"):
        for name in sorted(os.listdir("/mnt/cfg/param")):
            if "cvi_sdr" in name or "bin" in name:
                firmware.append(name)
    print(json.dumps({
        "status": "ok",
        "libraries": libraries,
        "firmware": firmware,
    }))
except Exception as exc:
    print(json.dumps({"status": "error", "message": str(exc)}))
    sys.exit(1)
PY
