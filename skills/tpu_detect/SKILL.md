---
name: tpu_detect
exec_type: shell
command: ./run.sh
input_format: env
output_format: json
timeout: 60
requires_hardware: true
parameters:
  - name: model_path
    type: string
    default: /root/models/yolov8n_coco_320.cvimodel
  - name: image_path
    type: string
    default: /tmp/capture.jpg
  - name: threshold
    type: string
    default: "0.5"
returns:
  - status
---
# TPU Native Detection Skill
Executes high-speed YOLOv8 detection using the Cvitek TDL SDK.

### Prerequisites
*   Executable native binary `sample_yolov8` or `cvi_tdl_yolo` in `/root/libs_patch/bin/` or `/usr/bin/`.
*   `.cvimodel` file at `SKILL_MODEL_PATH`.

### Inputs (Env)
*   `SKILL_MODEL_PATH`: Path to the .cvimodel (Default: /root/models/yolov8n_coco_320.cvimodel)
*   `SKILL_IMAGE_PATH`: Path to the image to analyze (Default: /tmp/capture.jpg)
*   `SKILL_THRESHOLD`: Finite numeric detection threshold (Default: 0.5)

### Output contract
The wrapper captures native detector stdout/stderr and returns pure JSON.
- Inputs must be absolute ASCII paths without `..` or symlink escapes:
  `SKILL_MODEL_PATH` must resolve under the configured model roots
  (`/root/models`, `/root/libs_patch`, `/root/cvitek-tdl-sdk-sg200x/cvimodel`,
  `NORA_MODEL_DIRS`, and configured media roots); `SKILL_IMAGE_PATH` must
  resolve under configured media roots or the exact legacy capture files.
  Missing/non-regular files and option-injection-style values are rejected.
- `SKILL_THRESHOLD` is validated as a finite ASCII number and passed to the
  detector in numeric form.
- Missing/non-executable native binaries, nonzero exits, timeouts and
  non-JSON/unsupported output produce `status: "error"` JSON with a nonzero
  exit code.
- Valid JSON object output is preserved; a JSON array is wrapped as
  `{"status": "success", "detections": [...], "count": N, "backend": "native"}`.
- Native error statuses propagate with a nonzero exit code.
