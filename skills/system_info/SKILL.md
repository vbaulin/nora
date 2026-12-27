---
name: system_info
exec_type: shell
command: ./run.sh
input_format: env
output_format: json
timeout: 15
returns:
  - cpu_temp_c
  - ram_free_mb
  - ram_total_mb
  - disk_free_mb
  - uptime_seconds
  - kernel
  - modules_loaded
  - network_interfaces
  - load_avg
---
# System Information Collector
Collects comprehensive system state for hardware monitoring.
Returns JSON (always all fields) with CPU temperature, RAM usage, disk space,
uptime, kernel, loaded modules, network state and load average. Missing sysfs or
tool output falls back to zero/`unknown` values and all strings are
JSON-encoded.
