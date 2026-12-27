---
name: tpu_feature_extract
exec_type: shell
command: ./run.sh
input_format: env
output_format: json
timeout: 30
requires_hardware: true
parameters:
  - name: image_path
    type: string
    default: /tmp/capture.jpg
  - name: model_path
    type: string
returns:
  - status
  - message
---
# TPU Feature Extractor

**Not implemented in this repository.** No TPU embedding backend is shipped,
so the skill refuses to fabricate a hash or synthetic vector as an embedding.
When called with a valid image and model it returns `status: "unsupported"` with
no `embedding`/`dimension` fields and exits nonzero.

### Inputs
*   `SKILL_IMAGE_PATH`: Path to image (Default: /tmp/capture.jpg)
*   `SKILL_MODEL_PATH`: Path to an embedding model (e.g., mobilenet_v2_embedding.cvimodel)

### Path confinement
- Image paths must be absolute, contain no `..` traversal, and resolve under
  symlink-free configured roots (`NORA_TRUSTED_ROOTS`, `NORA_MEDIA_DIRS`,
  `NORA_MEDIA_DIR`, `NORA_CAPTURE_DIR`, `$NORA_STATE_DIR/media`), the fixed
  symlink-free `/tmp/nora` root, the symlink-free legacy `/tmp/observations`
  directory, or the exact legacy capture files (`/tmp/capture.jpg`,
  `/tmp/test_photo.jpg`, `/tmp/test_capture.jpg`, `/tmp/sync_frame.jpg`,
  `/tmp/frame.jpg`, `/tmp/vision_sync.jpg`). `TMPDIR` is never trusted;
  arbitrary `/tmp` files, root directory paths, symlinked roots/components,
  and symlinked legacy files are rejected (the platform `/tmp -> /private/tmp`
  alias is handled).
- Model paths must resolve under those media roots plus symlink-free
  `/root/models`, `/root/libs_patch`,
  `/root/cvitek-tdl-sdk-sg200x/cvimodel`, or directories in `NORA_MODEL_DIRS`.
- Missing/empty files or paths escaping those roots return `status: "error"`
  with a nonzero exit code. Images larger than 50 MiB are rejected.
