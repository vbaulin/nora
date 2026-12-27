---
name: run_yolo
exec_type: shell
command: ./run.sh
input_format: stdin
output_format: json
timeout: 60
requires_hardware: true
parameters:
  - name: model_path
    type: string
    default: "/root/models/yolov8n_coco_320.cvimodel"
  - name: image_path
    type: string
    default: "/tmp/capture.jpg"
  - name: threshold
    type: float
    default: 0.5
  - name: model_family
    type: string
    default: auto
  - name: backend
    type: string
    default: maix
  - name: capture
    type: boolean
    default: false
  - name: width
    type: integer
    default: 320
  - name: height
    type: integer
    default: 240
  - name: iou
    type: number
    default: 0.45
---
# YOLO Object Detection

Canonical board skill for YOLO object detection through Maix Python.

Maix Python is the primary supported path now. Use this skill for YOLOv8,
YOLOv11, and compatible `.cvimodel` files converted for the SG2002/Maix runtime.
The skill initializes the YOLO model before the camera so NPU/model memory is
reserved before image buffers.

## Inputs

- `model_path`: `.cvimodel` path. Examples:
  - `/root/models/yolov8n_coco_320.cvimodel`
  - `/root/models/yolo11n_coco_320.cvimodel`
  - `/root/models/yolov11n_coco_320.cvimodel`
- `model_family`: `auto`, `yolov8`, or `yolov11`. `auto` tries YOLO11/YOLOv11,
  YOLOv8, then generic YOLO constructors exposed by `maix.nn`.
- `backend`: `maix`, `auto`, or `native`.
  - `maix`: use Maix Python only.
  - `auto`: try Maix Python first, then native CVI/TDL-style binary fallback.
  - `native`: skip Maix and try native binary discovery.
- `image_path`: image input path (or capture output path when `capture` is
  truthy). Must be an absolute ASCII path under the configured media roots
  (`NORA_TRUSTED_ROOTS`, `NORA_MEDIA_DIRS`, `NORA_MEDIA_DIR`, `NORA_CAPTURE_DIR`,
  `$NORA_STATE_DIR/media`), `/tmp/nora`, the legacy capture files
  (`/tmp/capture.jpg`, `/tmp/test_photo.jpg`, `/tmp/test_capture.jpg`,
  `/tmp/sync_frame.jpg`, `/tmp/frame.jpg`, `/tmp/vision_sync.jpg`), or
  `/tmp/observations`. Symlink components and `..` traversal are rejected.
- `model_path`: `.cvimodel` path under the same media roots plus `/root/models`,
  `/root/models_for_benchmark`, `/root/libs_patch`,
  `/root/cvitek-tdl-sdk-sg200x/cvimodel`, or directories in `NORA_MODEL_DIRS`.
  Must resolve to an existing regular file.
- `threshold`: finite confidence threshold.
- `iou`: finite NMS IoU threshold.
- `width` / `height`: positive ASCII integers.
- `capture`: when false (default), `image_path` must already exist as a regular
  image file; the skill never falls back to opening the camera implicitly. When
  truthy, the captured frame may only be written to an approved media path.

## Output

Returns JSON with:

- `status`
- `backend`
- `constructor`
- `model_family`
- `model_path`
- `image_path`
- `detections`
- `count`

## Errors and exit codes
- Error results are JSON-encoded and exit nonzero, including maix failures,
  missing model/image load errors and total fallback failure.
- Boolean-like string values for `capture` (e.g. `"false"`) are parsed as
  booleans instead of being treated as truthy.
- Malformed JSON, non-object JSON, invalid numeric parameters, non-finite
  thresholds/IoUs, traversals/symlinks, or paths outside the allowed roots emit
  JSON errors and exit nonzero.
- On success only, the result is atomically written to `/tmp/yolo_output.txt`
  via a private temporary file; error runs never overwrite that file and a
  symlink at the destination is replaced rather than followed.
- The native fallback validates the same inputs, invokes the fixed detector via
  a safe argument vector with a numeric threshold and timeout, and requires JSON
  output.

## Operational Notes

- This is the route picoClaw should use for YOLO. Do not run `cvi_tdl_yolo`,
  `sample_yolov8`, or direct `.cvimodel` commands from picoClaw shell.
- The camera is opened at 320x240 with `buff_num=2` to reduce memory pressure on
  the LicheeRV Nano.
- `run_tdl_detection` and `run_opencv_detection` remain useful specialized
  fallback/research skills, but they do not replace this canonical YOLO skill.
