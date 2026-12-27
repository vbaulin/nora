---
name: tpu_pose
exec_type: shell
command: ./run.sh
input_format: env
output_format: json
timeout: 60
requires_hardware: true
---
# TPU Pose Estimation

**Not implemented.** `run_yolo` returns only object-detection boxes and has no
pose keypoint decoder, so this skill no longer forwards pose models through
generic YOLO detection and pretends boxes are keypoints. It returns
`status: "error"` (`error: "not_implemented"`) with no keypoints and exits
nonzero. Do not use it for gesture, fall or movement analysis until a pose
post-processing implementation exists.

### Inputs (currently unused)
*   `SKILL_MODEL_PATH`: Path to the pose .cvimodel (e.g., yolov8_pose.cvimodel)
*   `SKILL_IMAGE_PATH`: Path to the image (Default: /tmp/capture.jpg)
