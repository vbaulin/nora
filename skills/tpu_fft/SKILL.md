---
name: tpu_fft
exec_type: shell
command: ./run.sh
input_format: env
output_format: json
timeout: 10
requires_hardware: true
parameters:
  - name: input_file
    type: string
    default: /tmp/signal.raw
  - name: n
    type: string
    default: "1024"
returns:
  - status
  - message
---
# TPU-Accelerated FFT

**Not ready in this repository.** The skill requires a compiled
`native_fft` executable linked against `libcvimath.so`, but no binary, source
or build recipe is shipped. Until an operator installs an executable
`native_fft` beside `run.sh`, the skill returns `status: "not_implemented"`
with a `message` and exits nonzero instead of failing ambiguously.

### Inputs
*   `SKILL_INPUT_FILE`: Path to raw signal data (Default: /tmp/signal.raw).
    Must be an absolute ASCII path under configured media roots or the exact
    legacy signal/capture files; traversal, symlink escapes and option-like
    values are rejected.
*   `SKILL_N`: FFT size (Default: 1024), positive ASCII integer (`[0-9]+`).

When a `native_fft` binary is installed, inputs are validated (positive ASCII N,
confined readable input file), its exit status is checked, and non-JSON output
is reported as an error with a nonzero exit code. The binary is invoked with a
safe argument vector and a timeout. When the binary is missing, the skill still
returns the documented `status: "not_implemented"` JSON with a nonzero exit.

### Use Case
Audio spectrum analysis, motor vibration monitoring, or real-time signal filtering.
Offloading FFT to the TPU frees up the RISC-V core for logic and control.
