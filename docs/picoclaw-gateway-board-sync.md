# PicoClaw Gateway Board Sync

This runbook records how the PicoClaw launcher, PicoClaw gateway, and
nano-os-agent skills are rebuilt and installed on the LicheeRV Nano board.

The central rule is that the web launcher and gateway must be built from a
compatible PicoClaw source tree. Updating only one side can make the webapp
show `500 no models configured`, make the gateway reject `config.json`, or
break `/api/pico/info` and `/ready`.

## Verified Board State

Pre-PR deployment snapshot (validated boards, recorded 2026-08-01):

```text
boards: two field boards on the local network
launcher: /opt/picoclaw/picoclaw-launcher
gateway: /opt/picoclaw/picoclaw
gateway version label: vineyard-guard-proactive-field-20260801.2
launcher version label: vineyard-guard-task-runner-20260612
launcher runtime UI: /runtime
launcher nano-os-agent UI: /nano-os-agent
launcher task compatibility route: /task-runner
nano one-shot executor: /root/nano-os-agent/nano-os-agent --once <task.yaml>
gateway checksum: 240231327d8119beb1353dbb37c61a49a76f0236f015eac502de5485acab7607
daily briefing skill checksum: d7b0c2a594394723e49a7879edb3384e060a7ea6b75d969cdb19091681b0707d
vineyard scheduler checksum: fc7ac7d95f0b846a078534cbabee87332a26ee6a6969a60d18130af3ea3ed58c
launcher checksum: 97a9f756b8d384ce0ab4dc464f6d966b79a8a781cd7916c5b95c4f71f72ad1c6
nano-os-agent checksum: c7ddc09b6d0e4dd7636a0726718b4a9ea4e37358cfea8e6e7ff06e3ed10a8415
dashboard password: <launcher-password>   (set on the board; not written in this repository)
gateway init timezone: TZ=Europe/Madrid
```

These checksums and version labels are a pre-PR deployment snapshot, not
expected outputs of this PR's patches or rebuilds. In particular `nano-os-agent`
and `skills/proactive_field_agent/run.py` changed in this PR; verify the
embedded version string and re-record checksums after installing a new build.

The three disease routes are independent:

```text
explicit downy request:  daily-vineyard-briefing mode=single_disease_report disease=downy_mildew
explicit powdery request: daily-vineyard-briefing mode=single_disease_report disease=powdery_mildew
explicit black-rot request: black-rot-risk mode=report disease=black_rot
```

Each route returns only its own disease text and PNG media. The daily scheduler
evaluates all three routes independently, then may aggregate their short
summaries into one board briefing. Only diseases that trigger their own alert
policy contribute plots to that scheduled notification.

Expected runtime checks:

```sh
wget -qO- http://127.0.0.1:18790/ready
tail -80 /tmp/picoclaw_gateway.log | grep "Channels enabled" | tail -1
```

Expected result:

```text
{"status":"ready", ...}
✓ Channels enabled: [pico telegram]
```

The currently verified boards use the BusyBox cron daemon to call a small
deterministic tick every five minutes:

```text
*/5 * * * * /root/.picoclaw/workspace/scripts/vineyard_guard_tick.sh
```

The tick calls `vineyard_guard_cron.py`, which refreshes and synchronizes
`downy_mildew`, `powdery_mildew`, and `black_rot` separately before composing
the daily board summary. It then runs `proactive-field-agent`: one morning
observe/propose cycle with at most one queued research query, and one evening
operation-ingestion cycle. Native PicoClaw jobs in `jobs.json` remain disabled
on these deployments to avoid duplicate Telegram deliveries.

On boards with more than two vineyard fields, the all-field cache refresh must
be split into single-field jobs. The Telegram summary should run after those
jobs and pass `cache_only=true`, so farmer chat does not regenerate plots and
cannot time out.

## Source Of Truth

- Platform skills live in this repository's `skills/` for versioning and
  review (`farmer_notify`, `observation_time`, `proactive_field_agent`,
  `research_agent`, and the general hardware/research skills).
- Application skills live in the Vineyard Guard application repository's
  `board/skills/` folder, not in this repository.
- Board canonical runtime skills live in `/root/nano-os-agent/skills/`.
- PicoClaw discovers skills under `/root/.picoclaw/workspace/skills/`.
- Do not maintain independent copied skills on the board. Use bind mounts from
  `/root/nano-os-agent/skills/<skill>` to
  `/root/.picoclaw/workspace/skills/<skill>`.

The board init script is:

```sh
/etc/init.d/S96picoclaw_skill_mounts
```

It must run before the PicoClaw gateway. It bind-mounts the platform and
application skills installed on the board.

Platform skills shipped in this repository:

```text
farmer_notify
observation_time
proactive_field_agent
research_agent
```

Vineyard Guard application skills to bind from the application repository's
`board/skills/` folder when installed:

```text
daily_vineyard_briefing
vineyard_disease_risk
risk_alert_policy
farmer_report_compose
farmer_feedback_capture
report_guard
vineyard_guard_scheduler
vineyard_model_explainer
black_rot_risk
```

Use underscore directory names on disk when the nano-os-agent skill directory
already uses them. Inside each `SKILL.md`, `name:` must be hyphenated, for
example `daily-vineyard-briefing`.

## PicoClaw Source Patches

The current combined patch is
`patches/sipeed-picoclaw-task-runner-tool-first.patch`. It supersedes the two
historical patches below and already contains their hunks; use it for a fresh
rebuild.

The historical source patch for the Vineyard Guard PicoClaw gateway runtime is
`patches/sipeed-picoclaw-structured-telegram.patch` (superseded). It is
intentionally small. Its purpose is to make Telegram and Pico channel turns
tool-first for board/vineyard requests:

1. Force vineyard requests through the appropriate skill instead of session
   memory.
2. Preserve structured delivery envelopes from skills.
3. Prevent raw JSON dumps to Telegram.
4. Preserve photo/media attachments.
5. Keep `/ready` accurate after gateway startup.

Do not replace this with broad application rewrites for the field board. The
SG2002 board has limited RAM and should run stripped, static RISC-V binaries.

The historical source patch for the launcher runtime page is
`patches/sipeed-picoclaw-runtime-dashboard.patch` (superseded). It adds:

- authenticated `GET /api/runtime/status`;
- compatibility `GET /api/vineyard-guard/status`;
- `/runtime` webapp route;
- platform cards for PicoClaw Gateway and nano-os-agent;
- an Apps section where Vineyard Guard is active only when the private
  Goidanich checkout exists;
- extension slots for future apps such as AdBlock.

The current combined source patch for the tool-first gateway and Task Runner UI
is `patches/sipeed-picoclaw-task-runner-tool-first.patch`. It adds:

- stricter board evidence requirements for chat and Telegram;
- a finalization guard that refuses board/vineyard/hardware answers when no
  current tool/skill evidence was collected in the turn;
- treatment-advice routing that checks current Vineyard Guard state without
  sending full reports unless requested;
- explicit downy- and powdery-mildew routing through
  `daily-vineyard-briefing mode=single_disease_report`, with only the requested
  disease text and media returned;
- explicit black-rot routing through `black-rot-risk`, with only black-rot
  report text and media returned for black-rot plot requests, while unknown
  inoculum never suppresses a threshold signal;
- an ambiguity guard for unqualified `podridura negra` / `podredumbre negra`:
  the gateway asks whether the farmer means *Guignardia bidwellii* or a
  secondary bunch rot before any model runs;
- native `proactive-field-agent` routes for current field memory, bounded web
  research, `PF-*` proposal decisions, multilingual inspection outcomes, and
  confirmation-first general field operations; `proposal_context` resolves an
  outcome to exactly one field/disease or asks rather than guessing;
- word-boundary matching for treatment lot numbers, so the word `plot` is not
  misclassified as farmer feedback;
- authenticated `GET /api/task-runner/status`;
- authenticated `POST /api/task-runner/tasks/run`;
- authenticated artifact serving and deletion for allowed task/result
  directories;
- `/nano-os-agent` webapp route with nano task inventory, safe one-shot run
  controls, recent run logs, rendered Markdown previews, file deletion, and
  daily/background artifacts;
- `/task-runner` compatibility route for existing links.

## Rebuild From Upstream

Use a throwaway upstream checkout:

```sh
NORA=/path/to/your/nora   # this repository
WORK=/private/tmp/sipeed-picoclaw-rebuild
rm -rf "$WORK"
git clone https://github.com/sipeed/picoclaw "$WORK"
cd "$WORK"
git checkout 49183d7e8daed0dba89ddbb6fcb60089401d9680
git apply "$NORA/patches/sipeed-picoclaw-task-runner-tool-first.patch"
```

The patch is tested against upstream commit
`49183d7e8daed0dba89ddbb6fcb60089401d9680` (2026-07-23). The task-runner
patch already contains the runtime dashboard and the agent-side
structured-delivery changes (and the structured-Telegram changes). Do not apply
`sipeed-picoclaw-structured-telegram.patch` or
`sipeed-picoclaw-runtime-dashboard.patch` afterwards: those are historical and
superseded, and applying them would duplicate hunks and fail.

Do not edit or downgrade upstream `go.mod`. Its pinned Go toolchain is part of
the tested source. Use `GOTOOLCHAIN=auto` on the build host so Go downloads the
exact toolchain when it is not already installed.

Build the launcher frontend/backend:

```sh
cd "$WORK/web/frontend"
pnpm install --frozen-lockfile   # Node 22 on PATH
pnpm build:backend

cd "$WORK"
GOTOOLCHAIN=auto CGO_ENABLED=0 GOOS=linux GOARCH=riscv64 \
  go build -v -tags goolm,stdjson -ldflags "-s -w" \
  -o /private/tmp/picoclaw-launcher-riscv64 ./web/backend
```

Build the gateway:

```sh
cd "$WORK"
go run scripts/copydir.go workspace cmd/picoclaw/internal/onboard/workspace
VERSION=vineyard-guard-proactive-field-20260801.2
GOTOOLCHAIN=auto CGO_ENABLED=0 GOOS=linux GOARCH=riscv64 \
  go build -v -tags goolm,stdjson \
  -ldflags "-s -w -X github.com/sipeed/picoclaw/pkg/config.Version=$VERSION" \
  -o /private/tmp/picoclaw-gateway-riscv64 ./cmd/picoclaw
```

The pre-PR verified deployed build is a stripped, statically linked RISC-V ELF
executable:

```text
/private/tmp/picoclaw-gateway-riscv64  240231327d8119beb1353dbb37c61a49a76f0236f015eac502de5485acab7607
```

The 2026-08-01 build is a 34 MB RISC-V `rva20u64` static executable built
with embedded version `vineyard-guard-proactive-field-20260801.2`. This build
also makes proactive proposal decisions fail closed: negated, conflicting, or
field-outcome replies resolve proposal context and cannot be persisted as an
acceptance.

This pre-PR checksum was verified after installation on both boards (2026-08-01).
Rebuilds may legitimately have a different checksum; verify the embedded
version string and rerun the tests before installation.

Build nano-os-agent from this repository when the web Task Runner is required:

```sh
cd "$NORA"
GOCACHE=/private/tmp/go-build-cache GOMODCACHE=/private/tmp/go-mod-cache \
  CGO_ENABLED=0 GOOS=linux GOARCH=riscv64 GOTOOLCHAIN=auto \
  go build -v -ldflags "-s -w" \
  -o /private/tmp/nano-os-agent-riscv64 ./main.go
```

## Deploy To Board

The current deployment key is:

```text
/private/tmp/picoclaw_board_ed25519
```

Install the launcher:

```sh
scp -i /private/tmp/picoclaw_board_ed25519 \
  /private/tmp/picoclaw-launcher-riscv64 \
  root@BOARD_IP:/tmp/picoclaw-launcher-riscv64

ssh -i /private/tmp/picoclaw_board_ed25519 root@BOARD_IP '
set -e
TS=$(date +%Y%m%d_%H%M%S)
/etc/init.d/S98picoclaw_launcher stop 2>/dev/null || true
cp /opt/picoclaw/picoclaw-launcher /opt/picoclaw/picoclaw-launcher.bak.$TS
cp /tmp/picoclaw-launcher-riscv64 /opt/picoclaw/picoclaw-launcher
chmod +x /opt/picoclaw/picoclaw-launcher
/etc/init.d/S98picoclaw_launcher start
'
```

Install the gateway:

```sh
scp -i /private/tmp/picoclaw_board_ed25519 \
  /private/tmp/picoclaw-gateway-riscv64 \
  root@BOARD_IP:/tmp/picoclaw-gateway-riscv64

ssh -i /private/tmp/picoclaw_board_ed25519 root@BOARD_IP '
set -e
TS=$(date +%Y%m%d_%H%M%S)
/etc/init.d/S97picoclaw_gateway stop 2>/dev/null || true
cp /opt/picoclaw/picoclaw /opt/picoclaw/picoclaw.bak.$TS
cp /tmp/picoclaw-gateway-riscv64 /opt/picoclaw/picoclaw
chmod +x /opt/picoclaw/picoclaw
/etc/init.d/S30picoclaw_skill_mounts restart 2>/dev/null || true
/etc/init.d/S97picoclaw_gateway start
'
```

Install nano-os-agent together with the matching gateway and launcher when
using `/task-runner`:

```sh
scp -i /private/tmp/picoclaw_board_ed25519 \
  /private/tmp/nano-os-agent-riscv64 \
  root@BOARD_IP:/tmp/nano-os-agent-riscv64

ssh -i /private/tmp/picoclaw_board_ed25519 root@BOARD_IP '
set -e
TS=$(date +%Y%m%d_%H%M%S)
cp /root/nano-os-agent/nano-os-agent /root/nano-os-agent/nano-os-agent.bak.$TS 2>/dev/null || true
cp /tmp/nano-os-agent-riscv64 /root/nano-os-agent/nano-os-agent
chmod +x /root/nano-os-agent/nano-os-agent
'
```

After copying the repository runtime, run the application's own sync script (for Vineyard Guard, `board/scripts/sync_vineyard_board.sh` in its repository).
The sync now has three mandatory proactive-field gates and exits nonzero when
any of them fails:

1. PicoClaw `skills list` must expose `proactive-field-agent` under its
   hyphenated skill name.
2. `mode=self_test` must report `installed=true`. Its separate
   `operational_ready` value may remain false only when the daily disease cache
   is stale or incomplete and therefore requires the normal refresh cycle.
3. An evidence-only `mode=observe notify=false` call must discover at least one
   configured field and complete successfully.

These checks do not send Telegram messages or create farmer decisions. A live
acceptance test still requires the next deterministic morning/evening tick,
one resulting outbox package, successful Telegram delivery, and a confirmed
`PF-<id>` reply routed back through `proposal_context`.

For reliable autonomous web research, create a board-local credential file
that is never copied into the repository:

```sh
install -m 600 /dev/null /root/.picoclaw/search.env
printf '%s\n' 'TAVILY_API_KEY=<key>' >> /root/.picoclaw/search.env
# Or use BRAVE_SEARCH_API_KEY instead.
```

The proactive skill reads only those two whitelisted key names. Its self-test
reports `tavily`, `brave`, or `duckduckgo_html_or_lite_fallback` as provider
names and never returns the key values. The keyless path retries the same
bounded query against DuckDuckGo Lite when the HTML endpoint returns a
challenge page or no parseable results.

Pre-PR deployed checksums (recorded 2026-08-01 before this PR's audit fixes;
rebuilds will differ for the changed `nano-os-agent` and
`proactive_field_agent/run.py`):

```text
/root/nano-os-agent/nano-os-agent  c7ddc09b6d0e4dd7636a0726718b4a9ea4e37358cfea8e6e7ff06e3ed10a8415
/opt/picoclaw/picoclaw           240231327d8119beb1353dbb37c61a49a76f0236f015eac502de5485acab7607
/root/nano-os-agent/skills/proactive_field_agent/run.py  ce8127ae4e411ab0209d9b7a5696a22fd3611175ca31e10cecab5c3e70363acf
/opt/picoclaw/picoclaw-launcher  97a9f756b8d384ce0ab4dc464f6d966b79a8a781cd7916c5b95c4f71f72ad1c6
```

## Telegram Credential Compatibility

Current PicoClaw reads the Telegram token from
`PICOCLAW_CHANNELS_TELEGRAM_TOKEN` or
`channel_list.telegram.settings.token`. Older board images store:

```text
/root/.picoclaw/telegram.env
TELEGRAM_BOT_TOKEN=...
TELEGRAM_CHAT_ID=...
```

The deterministic Vineyard Guard sender delivers to `TELEGRAM_CHAT_ID` and to
numeric Telegram users listed in the channel's `allow_from` configuration. In
a direct Telegram conversation, the user id is also the chat id; therefore the
same allow-list that authorizes a farmer to use the bot also authorizes daily
proactive reports to that farmer. A configured negative chat id remains the
group destination, and the direct recipients are added rather than replacing
the group.

Additional explicit recipients can be configured without changing PicoClaw's
channel allow-list:

```text
TELEGRAM_CHAT_IDS=551729816,-1001234567890
```

Set `PICOCLAW_TELEGRAM_INCLUDE_ALLOW_FROM=false` only when scheduled reports
must be restricted to the explicit `TELEGRAM_CHAT_ID`/`TELEGRAM_CHAT_IDS`
destinations. The sender records successful delivery per chat, so retrying one
failed destination does not duplicate messages in destinations that already
accepted the report.

For each scheduled Vineyard Guard cycle, the sender selects the consolidated
fleet overview when it exists. That overview includes the relevant plot media;
per-field detail packages from the same cycle are retained as on-demand
artifacts and are not pushed as additional Telegram messages.

The board init script `/etc/init.d/S97picoclaw_gateway` must source
`telegram.env` and export the new variable:

```sh
if [ -f /root/.picoclaw/telegram.env ]; then
    . /root/.picoclaw/telegram.env
    if [ -n "$TELEGRAM_BOT_TOKEN" ] && [ -z "$PICOCLAW_CHANNELS_TELEGRAM_TOKEN" ]; then
        export PICOCLAW_CHANNELS_TELEGRAM_TOKEN="$TELEGRAM_BOT_TOKEN"
    fi
fi
```

Without this compatibility export, gateway restarts can silently start only the
Pico channel, while Telegram appears configured in `config.json`.

## WhatsApp Channel Setup

WhatsApp is not a drop-in Telegram clone. Telegram bot delivery only needs a
bot token and chat id. Official WhatsApp delivery requires a WhatsApp Business
Cloud API account, a phone number id, an access token, and usually an approved
message template for proactive scheduled alerts.

Use this order when enabling the native WhatsApp channel on a board:

1. In Meta Business / WhatsApp Cloud API, create or select the WhatsApp app and
   phone number.
2. Record the phone number id, access token, business account id if required by
   the PicoClaw channel panel, and a webhook verify token.
3. In the PicoClaw web dashboard, enable the WhatsApp channel and enter those
   credentials in the native WhatsApp channel settings.
4. Configure the webhook callback URL shown by the PicoClaw WhatsApp channel
   panel. The callback must be reachable from Meta; a LAN-only board address is
   not sufficient for inbound WhatsApp messages.
5. Restart the gateway and verify the runtime log contains WhatsApp in the
   active channel list.
6. Send a real inbound WhatsApp message to the configured business number and
   confirm the gateway receives it before relying on scheduled alerts.

For Vineyard Guard, scheduled reports currently use the Telegram-specific
outbox sender:

```text
/root/.picoclaw/workspace/scripts/telegram_outbox_sender.py
```

Therefore WhatsApp chat activation alone is not enough for daily Vineyard Guard
alerts unless the native PicoClaw WhatsApp channel consumes the structured
`send_text` / `attachments` / `media` payload directly. If it does not, add a
separate WhatsApp outbox sender or replace the sender with a generic channel
sender that supports both:

```text
pending JSON -> Telegram Bot API
pending JSON -> WhatsApp Cloud API
```

Keep Telegram and WhatsApp channel names explicit in scheduler jobs. Existing
Telegram jobs use:

```json
"channel": "picoclaw_telegram"
```

A WhatsApp job should use the channel name expected by the gateway, for example:

```json
"channel": "picoclaw_whatsapp"
```

Do not commit WhatsApp tokens, phone number ids, webhook tokens, or recipient
numbers to the repository. Store them in the board PicoClaw config or a local
env file owned by root.

## Authenticated Webapp Checks

After the launcher password is set, protected APIs return `401` until a
session cookie is obtained. Use this check on the board:

```sh
python3 - <<'PY'
import json, urllib.request, http.cookiejar
base = "http://127.0.0.1:18800"
jar = http.cookiejar.CookieJar()
opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
login = urllib.request.Request(
    base + "/api/auth/login",
    data=json.dumps({"password": "<launcher-password>"}).encode(),
    headers={"Content-Type": "application/json"},
    method="POST",
)
print("login", opener.open(login, timeout=5).status)
for path in [
    "/api/gateway/status",
    "/api/models",
    "/api/pico/info",
    "/api/system/version",
    "/api/task-runner/status",
]:
    data = opener.open(base + path, timeout=5).read()
    print(path, "OK", len(data))
PY
```

Expected:

```text
login 200
/api/gateway/status OK ...
/api/models OK ...
/api/pico/info OK ...
/api/system/version OK ...
/api/task-runner/status OK ...
```

Check the board runtime page/API:

```sh
python3 - <<'PY'
import json, urllib.request, http.cookiejar
base = "http://127.0.0.1:18800"
jar = http.cookiejar.CookieJar()
opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
login = urllib.request.Request(
    base + "/api/auth/login",
    data=json.dumps({"password": "<launcher-password>"}).encode(),
    headers={"Content-Type": "application/json"},
    method="POST",
)
opener.open(login, timeout=5).read()
data = json.load(opener.open(base + "/api/runtime/status", timeout=10))
print(sorted(data["platform"].keys()))
print(sorted(data["apps"].keys()))
print(data["platform"]["picoclaw_gateway"]["telegram"]["active"])
print(data["apps"]["vineyard_guard"]["app"]["available"])
PY
```

Expected:

```text
['nano_os_agent', 'picoclaw_gateway']
['available_slots', 'vineyard_guard']
True
True
```

Check the Task Runner page/API:

```sh
python3 - <<'PY'
import json, urllib.request, http.cookiejar
base = "http://127.0.0.1:18800"
jar = http.cookiejar.CookieJar()
opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
login = urllib.request.Request(
    base + "/api/auth/login",
    data=json.dumps({"password": "<launcher-password>"}).encode(),
    headers={"Content-Type": "application/json"},
    method="POST",
)
opener.open(login, timeout=5).read()
data = json.load(opener.open(base + "/api/task-runner/status", timeout=10))
print(data["executor"]["runnable"])
print(data["tasks"]["count"])
print(data["artifacts"]["count"])
print(data["background_operations"]["enabled"])
PY
```

Expected on the validated board:

```text
True
22
40
3
```

The canonical browser route is:

```text
http://BOARD_IP:18800/nano-os-agent
```

The page should render `.md` artifacts in the preview panel. The `Raw` button is
only for opening the original file representation.

Verified UI screenshot:

![nano-os-agent Task Runner Markdown preview](assets/picoclaw-nano-agent-md-preview.png)

## Config Compatibility

This gateway build rejects unknown config fields. If startup fails with unknown
fields, remove only unsupported keys from `/root/.picoclaw/config.json` after a
timestamped backup.

Known fields removed during recovery:

```text
channels
session.dm_scope
tools.web.kagi
```

If startup fails with `model identifier must not contain //`, the model entry
has a URL in the `model` field. Move the URL to `api_base` and keep `model` as
a model identifier.

## Vineyard Telegram Rule

For risk/report/plot/forecast/mildew requests:

- use `daily-vineyard-briefing`;
- use fresh cached `dashboard_state`, `dashboard_report`, and PNG files when
  they are current for today;
- regenerate once only when cache files or model layers are stale/missing;
- send the mildiu and oïdi plots for generic high-risk or requested full
  reports;
- for an explicit black-rot, `Guignardia`, or `Bidwellii` request, use
  `black-rot-risk` and attach only its returned black-rot PNG files;
- send one concise daily summary when risk is low;
- never paste raw JSON to Telegram;
- do not use session memory as a risk source.

For farmer feedback or treatment:

- call `farmer-feedback-capture` with `confirmed=false`;
- ask the farmer to confirm/correct the structured draft in the same language;
- only after explicit confirmation call it again with `confirmed=true`;
- the confirmed write updates local DB/dashboard and pushes pending events to
  Supabase when Supabase config is present.

## Hardware Discovery Boundary

PicoClaw must not probe hardware directly from shell during normal operation.
All camera, TPU/NPU, audio, GPIO, PWM, ADC, and I2C actions must go through
nano-os-agent MCP tools, task YAML, or skills. See
`docs/picoclaw-nano-webapp-integration.md` for the webapp integration plan and
automatic hardware-discovery contract.
