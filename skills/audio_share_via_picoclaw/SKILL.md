---
name: audio_share_via_picoclaw
exec_type: shell
command: ./run.sh
input_format: env
output_format: json
timeout: 10
returns:
  - status
  - message
  - note
---
# audio_share_via_picoclaw

Placeholder fallback for when local board audio capture is unavailable and
picoClaw should coordinate audio sharing from the host-side environment.

This skill does not capture, store or share audio itself. It returns
`status: "unsupported"` and exits nonzero; the response is not evidence that
audio was captured or sent.
