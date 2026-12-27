---
name: camera_init
exec_type: shell
command: ./run.sh
input_format: env
output_format: json
timeout: 30
requires_hardware: true
parameters:
  - name: method
    type: string
    default: "auto"
returns:
  - sensor_bound
  - video_device
  - method_used
  - status
---
# Camera Sensor Initialization
Initialize the CSI camera sensor on LicheeRV Nano by checking `/proc/cvitek/vi`
and optionally running a `sensor_test` binary.

Methods (`SKILL_METHOD` / `method`):

- `auto` (default): report success if the sensor is already bound; otherwise run
  the `sensor_test` binary if found, then re-check after a short delay.
- `sensor_test`: same as `auto` (sensor check, then `sensor_test` if available).
- `manual`: does not run `sensor_test`, perform an I2C probe, or reload drivers;
  it only re-checks whether the sensor is bound after a short delay and errors
  if it is still unbound.

The SDK `LD_LIBRARY_PATH` is prepended before invoking `sensor_test`, and its
output is discarded from stdout so the result is pure JSON. The actual
`sensor_test` binary path may vary per installation. Method must be `auto`,
`sensor_test` or `manual`; when initialization fails the skill returns
`status: "error"` with `sensor_bound: false` and exits nonzero.
