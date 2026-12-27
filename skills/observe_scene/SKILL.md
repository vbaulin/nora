---
name: observe_scene
exec_type: shell
command: ./run.sh
input_format: env
output_format: json
timeout: 90
requires_hardware: true
parameters:
  - name: output_dir
    type: string
    default: /tmp/nora/observations
  - name: label
    type: string
    default: scene
  - name: model_path
    type: string
    default: /root/models/yolov8n_coco_320.cvimodel
  - name: threshold
    type: float
    default: 0.5
returns:
  - status
  - image_path
  - yolo
  - color
---
# observe_scene
Composite camera + TPU + color observation.

This is intended for long-running local monitoring tasks where picoClaw should
request one high-level action and let the board collect compact JSON evidence.

Status is `success` only when capture and YOLO inference both succeed;
capture failure yields `status: "error"`, YOLO failure yields
`status: "partial"`, and both exit nonzero. Input payloads are JSON-encoded so
paths/labels with quotes or backslashes cannot corrupt or inject fields.

`output_dir` is confined to symlink-free configured capture/media roots
(`NORA_TRUSTED_ROOTS`, `NORA_MEDIA_DIR(S)`, `NORA_CAPTURE_DIR`,
`NORA_STATE_DIR/media`), the fixed symlink-free `/tmp/nora` root, or the legacy
`/tmp/observations` directory (the only approved path allowed to equal its
root). `TMPDIR` is never trusted, and traversal, symlinked roots/components,
approved root directory paths other than `/tmp/observations`, and arbitrary
`/tmp` directories are rejected. Missing subdirectories under approved roots are created without
following symlinks, and `/tmp/nora` itself must not be a symlink (the platform
`/tmp -> /private/tmp` alias is handled). Each capture is staged to a unique
temporary path and atomically replaced into the final `image_path`, so repeated
runs and custom paths under `/tmp/nora/media` work safely; the child capture
skill receives `NORA_TRUSTED_ROOTS` containing only approved roots. Internal
capture/YOLO/color handoff files are created with `mktemp` (0600) in a private
temporary directory and removed on exit.
