---
name: native_compile
exec_type: shell
command: ./run.sh
input_format: env
output_format: json
timeout: 120
parameters:
  - name: source_file
    type: string
    default: /tmp/skill.cpp
  - name: output_bin
    type: string
    default: /tmp/skill.bin
  - name: libs
    type: string
    default: "-lcvi_tdl -lcvi_ive_tpu -lcviruntime"
---
# Native C++ Compiler Skill
Compiles C++ source code directly on the LicheeRV Nano using the verified SDK toolchain.

### Inputs
*   `SKILL_SOURCE_FILE`: Path to the .cpp source (Default: /tmp/skill.cpp)
*   `SKILL_OUTPUT_BIN`: Path for the resulting binary (Default: /tmp/skill.bin)
*   `SKILL_LIBS`: Additional libraries to link (e.g., -lcvitdl -lopencv_core)

### Path confinement and build safety
- Source and output paths must be absolute, contain no `..` traversal, and
  resolve under symlink-free configured build roots (`NORA_TRUSTED_ROOTS`,
  `NORA_MEDIA_DIR(S)`, `NORA_CAPTURE_DIR`, `NORA_STATE_DIR/media`), the fixed
  symlink-free `/tmp/nora` root, or the exact legacy `/tmp/skill.cpp` /
  `/tmp/skill.bin` filenames. Arbitrary `/tmp` paths are rejected; `TMPDIR` is
  never trusted, and `/tmp/nora` itself must not be a symlink (the platform
  `/tmp -> /private/tmp` alias is handled).
- Symlinked roots/components/inputs/targets/legacy files, paths equal to an
  approved root directory, directories as output files, and identical source
  and output paths are rejected.
- The compiler and `SKILL_LIBS` are validated before any output directory is
  created; `SKILL_LIBS` may only contain `-l<library>` linker flags.
- Compilation has a 90 second timeout, writes to a private staging directory in
  the validated output parent, and atomically installs the resulting executable;
  existing outputs are untouched on failure.

### Use Case
Allows the autonomous agent to "learn" new hardware capabilities by compiling C++ SDK examples on-the-fly.
