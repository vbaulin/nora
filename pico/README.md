# picoClaw handheld app

This directory is the MaixPy handheld client for the picoClaw gateway, not the
launcher or web backend. It drives the board's ST7789 LCD, keys, LED and
microphone/ASR, and talks to the gateway over `ws://127.0.0.1:18790/pico/ws`.
The launcher, runtime dashboard and task-runner patches live in `patches/`; see
`docs/picoclaw-gateway-board-sync.md`.

## Files

- `main.py` — board entry point and voice/display loop.
- `ui.py` — LCD rendering and animations.
- `config.py` — display, GPIO, font and audio defaults.
- `picoclaw.py` — gateway WebSocket client, local skill execution and deterministic
  proactive-field routing.
- `img/icon.png` — home-screen icon declared in `app.yaml`.
- `app.yaml` — MaixPy app manifest; lists every Python module and `img/`.
- `requirements.txt` — Python packages not supplied by the board firmware.

## Hardware / firmware modules (not vendored)

`main.py` imports `maix`, `st7789`, `key`, `led`, `asr` and `numpy`. On the
supported Sipeed board these are supplied by the MaixPy firmware/board app
runtime together with `/maixapp/share/font/SourceHanSansCN-Regular.otf`.
They are hardware-specific board APIs and are intentionally not fabricated or
vendored in this repository. Install the board MaixPy image that provides them
before packaging `app.yaml` as a MaixPy app. Off-board, only `picoclaw.py`,
`config.py` and the skill/WebSocket client logic can be imported and tested.

## Python dependencies

`pico/picoclaw.py` imports `websockets` (declared in `requirements.txt`) and
supports Python 3.9+ via postponed annotations. `PyYAML` is optional; when
installed it is used to parse `.security.yml`, otherwise a strict built-in
parser handles the pico token layout. Install on the board with:

```sh
pip install -r pico/requirements.txt
```

The board image for the supported LicheeRV Nano deployment ships Python 3.11;
the virtual bench and research skills support Python 3.9+.

## Gateway authentication and identity check

The gateway compares the WebSocket bearer token exactly against its configured
raw pico token (upstream `sipeed/picoclaw` commit
`49183d7e8daed0dba89ddbb6fcb60089401d9680`). The client resolves the raw token
in this order:

1. `PICOCLAW_CHANNELS_PICO_TOKEN` environment variable (upstream name)
2. `PICO_TOKEN` environment variable (legacy name)
3. `channels.pico.token` / `channel_list.pico.settings.token` in `.security.yml`

Before sending the bearer token, `picoclaw.py` verifies that the listener on the
gateway port matches the running gateway: the PID file
(`/root/.picoclaw/.picoclaw.pid`) must be a regular file owned by the gateway
user and not group/world-writable, name a live picoClaw process, `/health`
must report that same PID (and nonce/start-time metadata when the gateway
exposes it), and on Linux the process must own the exact listening socket for
the host, address family and port. Verification fails closed when `/proc` or
`/proc/net/tcp` is unavailable, and the client refuses to send credentials.

## Runtime files

Debug snapshots, gateway logs, executor task files and other runtime state use a
private directory (`$PICOCLAW_RUNTIME_DIR`, else `$XDG_RUNTIME_DIR/picoclaw`,
else `~/.cache/picoclaw`) created with mode 0700; files are written with mode
0600 and `O_NOFOLLOW` so fixed `/tmp` paths and symlink attacks are avoided.
Overrides `PICOCLAW_DEBUG_CONTEXT`, `PICOCLAW_DEBUG_STARTUP`,
`PICOCLAW_GATEWAY_LOG` and `PICOCLAW_TASK_DIR` are supported for deployments
that provide their own private directory.

Skill subprocesses run outside the asyncio event loop, receive only a scrubbed
environment (never gateway tokens or API secrets), and are killed as a process
tree including `setsid` descendants when a timeout or task cancellation fires.
Their frontmatter
timeouts are clamped to `PICOCLAW_SKILL_TIMEOUT_MAX_SECONDS` (default 60 s), and
stdout/stderr are bounded to `PICOCLAW_SKILL_OUTPUT_MAX_BYTES` per stream
(default 65536 bytes) with an explicit truncation marker.
