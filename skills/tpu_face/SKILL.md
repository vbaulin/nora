---
name: tpu_face
exec_type: shell
command: ./run.sh
input_format: env
output_format: json
timeout: 60
requires_hardware: true
parameters:
  - name: model_path
    type: string
    default: /root/models/retinaface_320.cvimodel
  - name: image_path
    type: string
    default: /tmp/capture.jpg
  - name: threshold
    type: string
    default: "0.5"
returns:
  - status
---
# TPU Face Detection
High-speed face and landmark detection using the native NPU.

### Inputs
*   `SKILL_MODEL_PATH`: Path to RetinaFace .cvimodel
*   `SKILL_IMAGE_PATH`: Path to image (Default: /tmp/capture.jpg)
*   `SKILL_THRESHOLD`: Finite numeric threshold (Default: 0.5)

Payloads are JSON-encoded and the exit status of the selected detection skill is
propagated; invalid thresholds or missing runners exit nonzero with JSON error.
`SKILL_THRESHOLD` is validated as a finite ASCII number and forwarded as the
`threshold` field to `run_tdl_detection` (or `run_yolo` fallback), which applies
the model/image path confinement and returns the JSON response. Missing or
non-regular model/image files and paths outside the approved roots therefore
fail in JSON with a nonzero exit code.

### Use Case
Identifying human presence, estimating focus/attention, or preparing crops for face recognition.
