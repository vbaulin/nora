---
name: audio_interaction
exec_type: shell
command: ./run.sh
input_format: env
output_format: json
timeout: 60
requires_hardware: true
parameters:
  - name: action
    type: string
    default: record
  - name: duration
    type: string
    default: 3
  - name: output_path
    type: string
    default: /tmp/record.wav
---
# Audio Interaction Skill
Handles audio recording and microphone configuration for the LicheeRV Nano.

## Usage
- **Record**: `action=record duration=5 output_path=/tmp/record.wav`
- **Background**: `action=record duration=0` starts `arecord` and records its PID
  in `<output_path>.pid`.
- **Stop**: `action=stop output_path=/tmp/record.wav` stops only a recorded
  `arecord` PID greater than 1 (the PID file is opened `O_RDONLY|O_NOFOLLOW`,
  `/proc/<pid>/cmdline` must have an `argv[0]` basename of `arecord`, and
  lookup failures fail closed) and refuses to kill other processes or pid 1.

`duration` must be an ASCII non-negative integer (`0` retains background
recording semantics). `output_path` must be absolute, contain no `..` traversal,
and stay under symlink-free configured media/capture roots
(`NORA_TRUSTED_ROOTS`, `NORA_MEDIA_DIRS`, `NORA_MEDIA_DIR`, `NORA_CAPTURE_DIR`,
`$NORA_STATE_DIR/media`), the fixed symlink-free `/tmp/nora` root, or the exact
legacy audio files (`/tmp/record.wav`, `/tmp/capture.wav`, `/tmp/test_audio.wav`,
`/tmp/environment_event.wav`, `/tmp/audio.wav`, `/tmp/test_mic.wav`); `TMPDIR`
is never trusted, and symlinked roots/components/legacy files, root directory
paths, symlinks, and arbitrary `/tmp` files are refused. Missing
subdirectories under approved roots are created without following symlinks;
background PID files must stay in the same approved location and must not be
symlinks. The skill checks `amixer` and `arecord` exit statuses, verifies a
non-empty RIFF/WAVE file before moving it into place, returns JSON-encoded
output, and exits nonzero on any error.
