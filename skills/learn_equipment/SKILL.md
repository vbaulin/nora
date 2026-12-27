---
name: learn_equipment
exec_type: shell
command: ./run.sh
input_format: stdin
output_format: json
timeout: 600
description: "Find connected instruments, learn by experiment to read and control them, save each as a skill, and take readings."
parameters:
  - name: mode
    type: string
    default: find
  - name: equipment
    type: string
  - name: candidate_path
    type: string
  - name: control
    type: object
  - name: observe
    type: object
  - name: settle_seconds
    type: number
  - name: max_experiments
    type: integer
  - name: serial_ports
    type: string
  - name: table_dirs
    type: string
returns:
  - status
  - found
  - results
  - learned
---
# Learn equipment

Nora runs a series of experiments on a device until it can use it reliably,
and saves the result as a skill that every later experiment can call.

| `mode` | What it does |
|---|---|
| `find` | Lists connected instruments. |
| `learn` | Tries ways to read each new instrument until one passes every check twice in a row. Saves `read_<name>`. |
| `control` | Varies one setting, predicts each result before measuring it, and stops when the predictions are right. Saves `set_<name>`. |
| `observe` | Takes one reading of every learned instrument into its journal. |
| `round` | `learn` for what is new, `observe`, and one cycle of the research engine. This is the mode to schedule. |
| `list` | Learned skills, and devices that still need a reader. |

## Learning to read

| Connection | What is tried |
|---|---|
| Linux driver (industrial I/O, hardware monitor, 1-Wire, thermal) | the files of the driver, with the units of the kernel |
| USB serial port | five speeds, and JSON, `name: value` or plain columns |
| I2C | SHT3x, SHT4x and AHT20, recognised by the checksum of their answer |
| Table written by the instrument's software | CSV files in `table_dirs`; each new row keeps its own time |

A series is twelve readings. It passes when nine in ten arrive, every channel
is present each time, and the values are physically possible. The saved skill
states the range, noise and smallest step that were seen.

## A device without a built-in reader

`learn` reports it under `needs_a_reader`, with its address and the parts that
use that address. Then:

1. Find the manual of the device.
2. Write a reader in a draft folder: `SKILL.md`, and `run.sh` that prints the
   values as one JSON object.
3. Call `learn` with `candidate_path`. The answer lists the problems in words.
4. Correct the draft and call again. When two series pass, the skill is
   installed. After eight failed drafts, ask a person to look at the device.

The draft is copied to a read-only snapshot and validated before it is run.
Symlinks, special files, `__pycache__` and bytecode caches are refused. If any
file in the snapshot changes while it is being tested, the draft is rejected
and the changed code is never installed; the validated snapshot is installed
atomically instead. The candidate runs with scrubbed environment variables,
CPU/memory/file/process limits, a timeout, and a process scan that refuses new
sessions or other surviving children it leaves behind.

Read only. A reader that writes settings to a device belongs under `control`.

## Learning to control

```json
{"mode": "control", "name": "set_brightness",
 "control": {"skill": "pwm_control", "params": {"channel": "0"},
             "parameter": "duty_cycle",
             "min": 0, "max": 1000000, "rest": 0, "whole_numbers": true},
 "observe": {"skill": "adc_read", "params": {"channel": "1"},
             "key": "raw_value"},
 "settle_seconds": 1}
```

The person in charge of the equipment gives `min`, `max` and `rest`. Nora never
leaves that range, and puts the control back to `rest` at the end, also after an
error. With `whole_numbers`, the range is narrowed inward to the whole numbers
inside it (`ceil(min)` to `floor(max)`); if there are fewer than two whole
numbers, or `rest` rounds outside that range, learning stops before touching the
control. A rounded setting is checked again against the range before it is
sent, and is refused if rounding would leave it. Never invent a safe range: ask
for it.

The first five experiments cover the range in random order. Each later one is
predicted first and goes where the response is known least. The skill is saved
after three correct predictions in a row and one old setting that still gives
its old value. Otherwise the answer says why: no effect, not repeatable, or not
predictable within `max_experiments`.

The learned skill takes a `target` value or a `setting`:

```json
{"target": 1200}
```

## Where things are kept

Learned skills are beside this one, each with `equipment.json` and
`experiments.jsonl`. All experiments, also the failed ones, are in
`experiments.jsonl` of the state folder. Journals go to the folder that the
research engine reads.

Writes are confined to the configured trusted roots: `skills_dir` is
`NORA_SKILLS_DIR` (default beside this skill), `state_dir` is
`NORA_EQUIPMENT_DIR`, otherwise `NORA_STATE_DIR/equipment` (default
`/tmp/nora/equipment`), and `journal_dir` is the first directory of
`NORA_JOURNAL_DIRS` (separated by comma or the platform path separator;
default `/tmp/monitors`). The skill folder, `/tmp/nora`, `/tmp/monitors` and
`/root/.picoclaw/workspace` are always trusted; `NORA_TRUSTED_ROOTS` may add
other roots. A `nora`-prefixed simulation `root` directly inside `/tmp` trusts
only that simulation tree. Symlinked state, journal and
skill paths, intermediate
symlinks inside a trusted root (even across `/tmp` and `/private/tmp` aliases),
and `..` traversal, are refused. A draft `candidate_path` may be read from
anywhere, but it is copied into the trusted state folder before validation.
Executing a candidate requires real privilege separation (the executor must
run as root to drop to an unprivileged account, or the tree must be a `/tmp/nora`
simulation root). On a non-root deployment, candidate execution fails closed
unless the operator explicitly sets `NORA_LEARN_ALLOW_UNSANDBOXED=1` for
trusted drafts.
