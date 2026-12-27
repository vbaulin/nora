---
name: time_sync
exec_type: shell
command: ./run.sh
input_format: env
output_format: json
timeout: 30
parameters:
  - name: timestamp
    type: string
    default: ""
returns:
  - status
  - method
  - time
---
# time_sync
Synchronizes the system clock using NTP (if online) or a provided manual epoch
timestamp. Prevents logs and experiments from being timestamped in 1970.

- `SKILL_TIMESTAMP` (optional) must be numeric epoch seconds. The skill checks
  `date -s` exit status and verifies the clock reached the requested timestamp.
- Without a timestamp, `ntpdate` or `chronyc` is attempted and its exit status
  decides success; a year greater than 1970 is not treated as proof of sync.
- Diagnostics go to stderr only; stdout is pure JSON.
- Failures emit `status: "failed"`/`"error"` and exit nonzero.
