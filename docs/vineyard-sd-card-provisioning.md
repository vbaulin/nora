# Vineyard Board And SD-Card Provisioning

## Scope

`scripts/provision_vineyard_sd.py` creates Vineyard Guard identity and field
configuration on an existing LicheeRV Nano Linux root filesystem. It is safe
for an offline-mounted SD card because it does not partition, format, or edit
the boot filesystem.

The provisioner writes:

```text
/root/.picoclaw/workspace/goidanich/agent_config.yaml
/root/.picoclaw/workspace/goidanich/board_manifest.json
/root/.picoclaw/board_inventory.json
```

`agent_config.yaml` is the runtime configuration. `board_manifest.json`
preserves the operator input. `board_inventory.json` is a compact,
non-secret provenance record for diagnostics and the web UI.

## Required Evidence

Every field requires:

| Property | Reason |
|---|---|
| unique field id | local database, reports, and Supabase agent identity |
| display name and location | farmer-facing reports |
| latitude and longitude | forecast, nearest-station, neighbours, and SIGPAC |
| variety | disease-model training context |
| planting year or vine age | disease-model training context |

The following should be recorded when known:

| Property | Use |
|---|---|
| management | organic, conventional, regenerative, or another explicit regime |
| water management and irrigation | dryland/irrigated context |
| station code | observed meteorology; it is independent of SIGPAC |
| municipality identifiers | Meteocat and administrative lookup |
| training system and row orientation | canopy and sensor interpretation |
| phenology dates | seasonal model gates and berry susceptibility |
| grapevine black-rot inoculum status | separates weather suitability for *Guignardia bidwellii* from field disease evidence |
| secondary bunch-rot evidence | records concerns such as *Aspergillus* separately from the black-rot model |
| leaf-wetness sensor | determines whether grapevine black-rot wetness is measured or proxied |
| other sensors | hardware capability inventory |

Do not invent absent values. Use `not_reported` only after an explicit review
of regional or field records found no report; this still does not assert
biological absence. Use `unknown` when presence has not been assessed. A
farmer's or expert's lack of personal observation is provenance, not a regional
absence assessment, and therefore remains `unknown`.
Secondary bunch rots must be recorded under their own metadata and must never
set `black_rot_inoculum_present`.

## Manifest

Start from:

```bash
cp config/vineyard-board.example.json /tmp/my-board.json
```

The file conforms to
[`config/vineyard-board.schema.json`](../config/vineyard-board.schema.json).
Use a different `board.id` for every physical board and a different `field.id`
for every logical field. The provisioner generates UUIDv5 values with the same
namespaces used by Goidanich:

```text
board UUID = uuid5(DNS, "goidanich-board:<board.id>")
field UUID = uuid5(DNS, "goidanich:<field.id>")
```

This makes repeated provisioning idempotent while preventing a cloned SD card
from impersonating the source board after its manifest is changed.

## SIGPAC Resolution

The official MAPA/FEGA WMS publishes the queryable
`AU.Sigpac:recinto` layer. The lookup utility sends an OGC WMS 1.3.0
`GetFeatureInfo` request in `CRS:84`:

```bash
python3 scripts/sigpac_lookup.py \
  --latitude 41.2 \
  --longitude 1.5 \
  --expected-use-code VI \
  --strict
```

For a vineyard, `VI` is the expected SIGPAC use code. The returned record can
contain:

- province and municipality codes/names;
- aggregate, zone, polygon, parcel, and recinto;
- SIGPAC use;
- surface in hectares;
- slope;
- irrigation coefficient;
- admissibility/incidents;
- region;
- altitude;
- a direct official-viewer URL.

A point close to a border may return more than one recinto. The lookup selects
one record only when exactly one candidate matches the expected use code.
Otherwise it returns `ambiguous`, `not_found`, or `use_code_mismatch`.
`--require-sigpac` converts any unresolved field into a provisioning error.
When an expected-use filter selects one result from several spatial
candidates, the inventory retains every candidate and sets
`review_required=true`.

The WMS data are orientative and non-binding according to MAPA. Retain the
service endpoint and retrieval timestamp, and verify parcel identity against
the competent authority's official record.

Official sources:

- [MAPA SIGPAC WMS catalogue](https://www.mapa.gob.es/es/cartografia-y-sig/ide/directorio_datos_servicios/agricultura/servicios-wms-sigpac/wms_sigpac)
- [SIGPAC viewer manual](https://sigpac.mapa.gob.es/fega/visor/help/Manual%20de%20Usuario.html)
- [MAPA WMS service conditions](https://www.mapa.gob.es/es/cartografia-y-sig/ide/directorio_datos_servicios/caracteristicas_wms)

## Offline SD-Card Workflow

1. Mount the Linux rootfs partition. Do not use the boot partition as
   `--rootfs`. The script requires Linux `/etc` and `/root` directories and
   rejects a boot-only volume.
2. Preview the generated configuration:

   ```bash
   python3 scripts/provision_vineyard_sd.py \
     --manifest /tmp/my-board.json \
     --rootfs /Volumes/rootfs \
     --dry-run
   ```

3. Resolve SIGPAC and write:

   ```bash
   python3 scripts/provision_vineyard_sd.py \
     --manifest /tmp/my-board.json \
     --rootfs /Volumes/rootfs \
     --fetch-sigpac \
     --require-sigpac
   ```

4. If replacing an existing configuration, use `--force`. The previous
   `agent_config.yaml` is copied to a timestamped `.bak` file first.
5. Unmount the card cleanly before removing it.

The SIGPAC request needs host Internet access. For a fully offline workflow,
place a reviewed reference in each field's `sigpac.reference` block. The
provisioner then records it without a network request.

## Live-Board Workflow

On the board:

```bash
python3 /root/nano-os-agent/scripts/provision_vineyard_sd.py \
  --manifest /root/board.json \
  --rootfs / \
  --fetch-sigpac \
  --require-sigpac \
  --force
```

Restart Vineyard Guard only after reviewing the generated configuration.
Then verify that all fields parse:

```bash
cd /root/.picoclaw/workspace/goidanich
python3 -c 'from field_config import load_board_and_fields; c,b,f=load_board_and_fields(); print(b["id"], [x["id"] for x in f])'
```

Connect the board after provisioning, so that it gets its key and its fields
are registered: see the next section. Do not place the Supabase service-role
key on the board.

## From The Base System To A Connected Board

`scripts/init_vineyard_board.py` does everything the two repositories can do
for a board that already has the base system of
[INSTALL_BOARD.md](../INSTALL_BOARD.md) and answers over ssh. It needs this
repository and a goidanich checkout on the same computer.

The vineyard gets its place in the shared database first: on the website, or
from the person who looks after the database. That step gives one **setup
number**: 24 digits, valid once. Then:

```bash
python3 scripts/init_vineyard_board.py \
  --board root@192.168.1.50 \
  --config /path/to/agent_config.yaml \
  --setup-number 0000-0000-0000-0000-0000-0000
```

`--config` takes a configuration written by goidanich's setup wizard.
`--manifest /tmp/my-board.json` takes a manifest instead and runs the
provisioner on it. `--goidanich` names the goidanich checkout when it is not
`../goidanich`. `SSH_OPTIONS` is passed to ssh and scp, as in
`scripts/sync_vineyard_board.sh`. `--dry-run` looks at the board and stops
before changing it.

The steps, in order:

1. The configuration is read on this computer. Every field must name a weather
   station (`station_code`): the board reads no weather for a field without
   one. The setup wizard fills it in when the form is saved online. For a
   manifest, find it with `python3 stations.py --nearest LATITUDE LONGITUDE`
   in goidanich.
2. The board is looked at. It must have `python3`, PyYAML and
   `/usr/sbin/crond`. A board that already has a vineyard configuration is left
   as it is; update such a board with `scripts/sync_vineyard_board.sh`.
3. The folders are created and the configuration is copied.
4. The address of the shared database and its public key are written into the
   board's `.env`, taken from the `.env` of the goidanich checkout. Both are
   the same for every board. A line the board already has is kept. A secret or
   service-role key is refused.
5. `scripts/sync_vineyard_board.sh` copies the code of both repositories and
   installs the five-minute schedule.
6. The board reads its configuration with its own code.
7. With `--setup-number`, the board makes its own key, registers it with the
   number, takes over the identity the database has for it, and registers its
   fields. The key is made on the board and stays there. This computer never
   sees it.

The command prints one JSON report. If a step fails, the report says which one
and why, and the same command can be run again, also with a corrected
configuration. Without `--setup-number` the board is ready but not connected:
run the command again with the number, or type the number into the setup
wizard on the board.

Not done by this command, because it is in neither repository:

- The base system, described in the next section. The command reports which
  of the agent's programs are missing and goes on. The schedule and the models
  are Python and do not use them; answering in the chat does.
- `/root/.picoclaw/telegram.env` with the bot token and the chat. Without it
  the board sends no messages.
- `METEOCAT_API_KEY` in the board's `.env`, if there is one. Without it
  forecasts come from Open-Meteo.
- Wi-Fi.

## What The Card Needs First

`scripts/init_vineyard_board.py` starts from a board that runs and answers
over ssh. This is what the two working boards have underneath, read from both
on 2026-12-25. They are alike in every point below.

In the system image, nothing to install:

- The image is Sipeed's `maixcam-2026-04-07-maixpy-v4.12.5` (Buildroot
  2023.11.2, Linux 5.10). It uses 4 GB of a 32 GB card.
- Python 3.11.6 with PyYAML 6.0.1, `requests`, `numpy`, `sqlite3` and `ssl`.
- BusyBox `crond`, the clock from the network, and `sshd`.

Written by hand on each card:

- Wi-Fi: `wifi.ssid`, `wifi.pass` and an empty `wifi.sta` on the boot
  partition.
- The ssh key of the computer that sets the board up.
- `/root/.picoclaw/config.json`, `/root/.picoclaw/.security.yml` and
  `/root/.picoclaw/telegram.env`. They hold keys: see Secrets.

Built from source and copied to the board:

- `/opt/picoclaw/picoclaw` (the chat gateway) and
  `/opt/picoclaw/picoclaw-launcher`, with links in `/usr/bin`: sipeed/picoclaw
  with the patches in `patches/`, as
  [picoclaw-gateway-board-sync.md](picoclaw-gateway-board-sync.md) describes.
- `/root/nano-os-agent/nano-os-agent`: this repository, as
  [INSTALL_BOARD.md](../INSTALL_BOARD.md) describes.

Installed by `scripts/sync_vineyard_board.sh`, so by the one command too:

- The screen app in `/opt/app_picoclaw` (from `pico/`), the skills, the
  scheduler scripts and goidanich's models.
- The boot scripts `S32vineyard_guard_crond` and `S96picoclaw_skill_mounts`.

On the two boards and in no repository:

- The boot scripts `S95picoclaw_ip_notify`, `S97picoclaw_gateway`,
  `S98picoclaw_launcher`, `S99picoclaw_app` and `S99vineyard_guard_crond`.
  `S98picoclaw_launcher` holds the launcher's access token.
- `/root/.picoclaw/workspace/scripts/picoclaw_ip_notify.py`, which sends the
  board's address to the chat when it changes.

What follows from this, not yet tried on a blank card: the image, Wi-Fi and
an ssh key are enough for the one command to give a board that reads weather,
runs the models and publishes to the shared database. Messages need
`telegram.env`. Answering in the chat needs the three programs, their boot
scripts and `config.json`.

## Secrets

The manifest and inventory contain no Telegram token or Supabase credential.
The provisioner rejects common secret-key fields if they are embedded in the
manifest.
The secrets of a board live in two files, both with mode `0600`:

```text
/root/.picoclaw/workspace/goidanich/.env
/root/.picoclaw/telegram.env
```

Do not copy a `.env` from one board to another. Its `BOARD_KEY` is the board's
own: the board makes it when it is connected with its setup number, and the
database accepts each key for one board only. The project address and the
publishable/anon key in the same file are the same for every board, and
`scripts/init_vineyard_board.py` writes them. `telegram.env` is written by
hand. Never commit either file.

## Grapevine Black-Rot Sensor Consequence

The *Guignardia bidwellii* black-rot model requires leaf wetness. If the inventory says that no
leaf-wetness sensor is installed, Vineyard Guard labels rain or `RH >=95%` as a
proxy and treats `RH 90-<95%` only as an uncertainty watch. SIGPAC parcel
attributes do not resolve this measurement limitation.

This sensor rule does not apply automatically to secondary bunch rots caused
by *Aspergillus*, *Penicillium*, or other opportunistic fungi. Those conditions
need a separately selected and validated model.
