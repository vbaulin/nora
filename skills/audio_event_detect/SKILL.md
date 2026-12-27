---
name: audio_event_detect
exec_type: python
command: ./run.py
input_format: stdin
output_format: json
timeout: 20
requires_hardware: true
parameters:
  - name: audio_path
    type: string
    default: /tmp/capture.wav
  - name: threshold_rms
    type: float
    default: 600
returns:
  - status
  - event_detected
  - rms
  - peak
---
# audio_event_detect
Detects simple environmental audio events from a WAV file using RMS and peak amplitude.

Uses only the Python standard library (`wave`, `array`, `math`) and supports
8/16/24/32-bit PCM WAV files on Python 3.11 through 3.13 (no `audioop`).
`audio_path` must be absolute, contain no `..` traversal, and resolve under
symlink-free configured roots (`NORA_TRUSTED_ROOTS`, `NORA_MEDIA_DIRS`,
`NORA_MEDIA_DIR`, `NORA_CAPTURE_DIR`, `$NORA_STATE_DIR/media`), the fixed
symlink-free `/tmp/nora` root, or the exact legacy capture files
(`/tmp/capture.wav`, `/tmp/record.wav`, `/tmp/test_audio.wav`,
`/tmp/environment_event.wav`, `/tmp/audio.wav`, `/tmp/test_mic.wav`). `TMPDIR`
is never trusted; arbitrary `/tmp` files, root directory paths, symlinked
roots/components, and symlinked legacy files are rejected. Invalid or
non-finite thresholds, missing files or unreadable audio emit a JSON
`status: "error"` object and exit nonzero.
