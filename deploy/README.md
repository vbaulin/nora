# Running nora off the board

The executor is one static Go binary with no CGO, and the research engine is
standard-library Python. Neither needs the LicheeRV Nano. The same tree runs on
a laptop for development and on a cloud VM for experiments whose data arrives
over the network instead of over I2C.

## What changes, and what does not

| | LicheeRV Nano | Laptop | Cloud VM |
|---|---|---|---|
| Task executor | yes | yes | yes |
| Research engine and analyses | yes | yes | yes |
| Domain packs and adapters | yes | yes | yes |
| Camera, NPU/TPU, I2C, GPIO, ADC, audio | yes | no | no |
| Where measurements come from | attached sensors | files you provide | APIs, uploads, a database |

Skills that talk to peripherals declare `requires_hardware: true`. Off-board
they are skipped with a stated reason instead of failing inside a driver:

```text
⏭️  Step observe_scene skipped (1/1): requires board hardware (camera, NPU,
    I2C, GPIO, or audio capture); none present on this host
```

Set `NORA_HARDWARE=1` to force them to run anyway when devices are passed
through, or `NORA_HARDWARE=0` to force the skip on a board. The systemd units
read these settings from `/opt/nora/nora.env`.

## Build

The build target is the only thing that changes between hosts:

```bash
# cloud VM, x86_64
GOOS=linux GOARCH=amd64 CGO_ENABLED=0 go build -o nora main.go

# cloud VM, ARM (Oracle Cloud Ampere A1, AWS Graviton, Raspberry Pi)
GOOS=linux GOARCH=arm64 CGO_ENABLED=0 go build -o nora main.go

# LicheeRV Nano
GOOS=linux GOARCH=riscv64 CGO_ENABLED=0 go build -o nora main.go

# your own machine, for development
go build -o nora main.go
```

## Layout

The executor finds `skills/` and `tasks/` next to the binary before it looks at
any absolute path, so a self-contained directory is all a host needs:

```text
/opt/nora/
  nora                 # the binary
  program.yaml         # shipped in the image; a fallback is used when missing
  nora.env             # optional environment file loaded by both units
  skills/              # the skills this host should have
  tasks/               # task YAML
  state/               # state.json, results.tsv, experiments.jsonl, research/
  monitors/            # monitor journals
```

Copy only the skills the host can actually use. A cloud VM wants
`research_agent`, `monitor_summary`, `validate_skill`, and whatever domain pack
and adapter you run; it has no use for `capture_image`.

Both systemd units define the `/opt/nora` defaults with `Environment=` and then
load `/opt/nora/nora.env` through `EnvironmentFile=-/opt/nora/nora.env`, so
values in `nora.env` override those defaults. Start from
`deploy/cloud.env.example` and keep the file mode `0600` if you add
`NORA_API_TOKEN`. The defaults are `NORA_STATE_DIR=/opt/nora/state`,
`NORA_EVIDENCE_JOURNAL=/opt/nora/state/experiments.jsonl`, and
`NORA_JOURNAL_DIRS=/opt/nora/monitors`, and both units allow writes under
`/opt/nora/state` and `/opt/nora/monitors` (`ReadWritePaths`). Because
`ProtectSystem=strict` leaves every other path read-only and `ProtectHome=true`
hides `/root` and `/home`, relocating any of those paths in `nora.env`
requires updating `ReadWritePaths=` in both units (for example through a
systemd drop-in) to include the new state, monitors, and evidence-journal
locations.

## Systemd

```bash
sudo useradd --system --home /opt/nora --shell /usr/sbin/nologin nora
sudo install -d -o nora -g nora /opt/nora/state /opt/nora/monitors
sudo install -o nora -g nora -m 0600 deploy/cloud.env.example /opt/nora/nora.env
sudo cp deploy/nora.service /etc/systemd/system/
sudo systemctl enable --now nora
journalctl -u nora -f
```

The unit runs unprivileged with a read-only root, a private `/tmp`, and no new
privileges, and restarts after any exit so the autonomous loop recovers. It
writes executor state, results, and the evidence journal under
`/opt/nora/state` rather than the read-only install directory.

## Unattended Research

The executor service runs tasks. The following separate timer runs the
research engine over their recorded measurements, even without PicoClaw or an
application installed:

```bash
sudo install -d -o nora -g nora /opt/nora/state/research /opt/nora/monitors /opt/nora/packs
sudo cp deploy/nora-research.service deploy/nora-research.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now nora-research.timer
sudo systemctl start nora-research.service
journalctl -u nora-research.service -n 20
systemctl list-timers nora-research.timer
```

Every fifteen minutes, it attempts up to three questions with a 20-second
cooperative analysis budget. A 120-second service timeout also stops a stuck
child process. Systemd serializes this service, so a slow cycle does not create
overlapping copies. The service loads `/opt/nora/nora.env` like the executor
and shares `/opt/nora/state/experiments.jsonl` with it. Research state is kept
in `<NORA_STATE_DIR>/research` (`/opt/nora/state/research` by default); new
measurements belong in `/opt/nora/monitors`. The timer adds a randomized delay
and replays missed runs after downtime.

Read the findings at any time:

```bash
sudo -u nora /usr/bin/python3 /opt/nora/skills/research_agent/run.py \
  --mode=findings --state-dir=/opt/nora/state/research --pack-dirs=/opt/nora/packs
```

An empty packs directory runs only the generic analyses. Install a domain pack
under `/opt/nora/packs/<application>/pack.py` to add scientific context. Results
are structured local records; configure an application adapter when they
should become human messages. No Telegram credentials, Supabase project, or
Goidanich repository are required by this service.

The BusyBox vineyard boards already schedule research through
`vineyard_guard_tick.sh`. Do not add this timer or a second research task to
those boards. On another non-systemd executor, use the bounded example in
`tasks/029_autonomous_research_cycle.yaml`: its source paths target the board,
so adjust them for the host (the container image already rewrites them under
`/opt/nora`) and set `status: pending` when starting the study.

## Container

```bash
podman build -f deploy/Containerfile -t nora:latest .
mkdir -p state monitors
podman run --rm --read-only --tmpfs /tmp \
  --cap-drop=ALL --security-opt=no-new-privileges \
  --env-file deploy/cloud.env.example \
  -v ./state:/opt/nora/state:Z \
  -v ./monitors:/opt/nora/monitors:Z \
  nora:latest
```

The image is Python-based rather than `scratch`: the executor is static, but
the skills it runs are Python scripts, so the runtime needs an interpreter. It
ships `program.yaml` and the off-board defaults, and writes state, results, and
the evidence journal under `/opt/nora/state`; mount that path (and
`/opt/nora/monitors` for incoming journals) to keep progress across runs. It
also copies `tasks/029_autonomous_research_cycle.yaml` and rewrites its board
paths at build time to `/opt/nora/state/research`, `/opt/nora/monitors`, and
`/opt/nora/state/experiments.jsonl`, so the task shipped in the image matches
the container layout and the research service's state root.

## Oracle Cloud (Ampere A1, always-free tier)

1. Create an `Ubuntu 22.04` ARM instance (`VM.Standard.A1.Flex`, 1 OCPU / 6 GB
   is ample; the whole runtime idles well under 100 MB).
2. Build for `linux/arm64` as above and copy the tree to `/opt/nora`.
3. `sudo apt install python3` — the skills need nothing else.
4. Install `/opt/nora/nora.env` from `deploy/cloud.env.example`, install the
   systemd unit, and enable it.
5. Confirm the engine came up:

   ```bash
   printf '%s' '{"mode":"self_test"}' | /opt/nora/skills/research_agent/run.sh
   ```

By default the executor's MCP listener binds `127.0.0.1:9600` and the
federated HTTP listener binds `127.0.0.1:9601`, so the default layout needs no
inbound firewall rule. If you override `NORA_MCP_LISTEN` or
`NORA_FEDERATED_LISTEN` with a non-loopback address, the executor refuses to
start unless `NORA_API_TOKEN` is set; clients must then include that token in
the MCP JSON request (`"token"`) or as `Authorization: Bearer <token>` for
federated HTTP. Keep the listeners on loopback or behind a restricted security
group, and never expose them without a long random token.

## What still assumes the board

- The PicoClaw gateway binary and its Telegram route are deployed separately
  and are RISC-V builds today.
- `native_compile` expects the LicheeRV toolchain at a fixed path.
- The Vineyard Guard application's `board/scripts/sync_vineyard_board.sh` deploys to a board over SSH and is not a
  cloud installer.

None of these are needed to run experiments and research their results.
