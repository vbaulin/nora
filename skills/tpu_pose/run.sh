#!/bin/sh
# tpu_pose is not implemented: no pose keypoint decoder exists in this repository.
exec python3 - <<'PY'
import json
import os
import sys

print(json.dumps({
    "status": "error",
    "error": "not_implemented",
    "message": "tpu_pose is not implemented: run_yolo only returns object-detection boxes and cannot decode pose keypoints",
    "model_path": os.environ.get("SKILL_MODEL_PATH", "/root/models/yolov8_pose_320.cvimodel"),
    "image_path": os.environ.get("SKILL_IMAGE_PATH", "/tmp/capture.jpg"),
}))
sys.exit(1)
PY
