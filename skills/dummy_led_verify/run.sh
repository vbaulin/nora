#!/bin/sh
# Software smoke-test stub for the auto-skill discovery system. It never
# claims to access or verify LED hardware.
printf '%s\n' '{"status": "ok", "simulated": true, "hardware_verified": false, "led_state": "not-controlled", "message": "dummy_led_verify is a software smoke-test stub; no LED hardware was accessed"}'
exit 0
