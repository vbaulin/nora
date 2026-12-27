---
name: npu_inspect
exec_type: shell
command: ./run.sh
input_format: env
output_format: json
timeout: 10
requires_hardware: true
parameters:
  - name: model_path
    type: string
    default: ""
---
# NPU Information
Checks for Cvitek/Sophgo TPU device and logs driver status.
Useful for verifying that the NPU is ready for inference. Output is JSON-encoded
with `status` `available`, `missing` or `error`.

`SKILL_MODEL_PATH` may be set to a `.cvimodel` under the allowed model roots
(`/root/models`, `/root/models_for_benchmark`, `/root/libs_patch`,
`/root/cvitek-tdl-sdk-sg200x/cvimodel`, `/tmp/nora`, or `NORA_MODEL_DIRS`).
When set, the skill validates the file and runs `cvimodel_tool -i <model>`.
An invalid/out-of-root model path or a failed probe returns `status: "error"`
and exits nonzero.
