---
name: dummy_led_verify
exec_type: shell
command: ./run.sh
input_format: env
output_format: json
timeout: 10
requires_hardware: false
---
# dummy_led_verify
A software-only smoke-test stub that verifies the agent's auto-skill system.
It does not access or verify LED hardware and reports `hardware_verified: false`.
