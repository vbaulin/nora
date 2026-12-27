---
name: local_learn
exec_type: python
command: ./run.py
input_format: stdin
output_format: json
timeout: 60
---
# On-Device Local Learning
Trains a nearest-centroid classifier on TPU-extracted features and writes a
JSON model.

### Inputs (JSON)
*   `samples`: List of feature vectors extracted by `tpu_feature_extract`.
*   `labels`: Corresponding labels for the samples.
*   `save_path`: Path to save the trained "Memory" (Default:
    `/tmp/nora/local_learn/models/local_learn_model.json`).

### Use Case
"Autonomous Training": You show the camera a healthy leaf and a diseased leaf multiple times. This skill "learns" the difference on-the-fly without needing a GPU server.
