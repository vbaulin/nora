<p align="center">
  <img src="assets/readme/hero.svg" width="100%" alt="nora: run experiments, notice change, and investigate local observations">
</p>

<p align="center">
  <a href="go.mod"><img alt="Go 1.21" src="https://img.shields.io/badge/Go-1.21-0b1410?style=flat-square&logo=go&logoColor=72d99b"></a>
  <a href="https://wiki.sipeed.com/hardware/en/lichee/RV_Nano/1_intro.html"><img alt="RISC-V SG2002" src="https://img.shields.io/badge/RISC--V-SG2002-0b1410?style=flat-square&logo=riscv&logoColor=72d99b"></a>
  <a href="https://vbaulin.github.io/nora/"><img alt="Guided tutorial" src="https://img.shields.io/badge/tutorial-build_your_first_observer-173e2a?style=flat-square"></a>
  <a href="docs/applications/automatic-lab-experiments.md"><img alt="Application examples" src="https://img.shields.io/badge/examples-field_%2B_lab-173e2a?style=flat-square"></a>
</p>

# nora: Autonomous Scientific Research Orchestrator

**Keep an experiment running, and keep learning from it.** Nora connects
instruments, analysis tools and human observations in a persistent research
loop. It executes measurement sequences, discovers patterns in recorded
signals, investigates candidate relationships and keeps the results ready for
the next study.

An experiment becomes a continuing body of knowledge: images with their
measurements, questions with their analyses, and findings with the observations
that produced them. You can follow that work through PicoClaw's web interface,
chat or an application's Telegram companion.

The research architecture is general; its current hardware implementation is
for the **LicheeRV Nano (SG2002, 256 MB RAM)**. The Go executor and Python
research engine run on this board, alongside the connected instruments.
Application packs add the vocabulary and methods of a laboratory, machine or
field study. Vineyard Guard is one deployed example.

[Follow the tutorial](https://vbaulin.github.io/nora/) ·
[Try a data experiment](#try-the-research-engine) ·
[Explore applications](docs/applications)

<p align="center">
  <a href="INSTALL_BOARD.md"><img src="assets/readme/licheerv-nano.jpg" width="640" alt="LicheeRV Nano hardware with a CSI camera and antenna, beside a pen and coin for scale"></a>
  <br>
  <sub>LicheeRV Nano: the board used for Nora's current implementation. See the board setup guide to build your own.</sub>
</p>

## Try the Research Engine

First complete the [LicheeRV Nano setup](INSTALL_BOARD.md). Then run this
example in the board's SSH terminal. It uses Python 3 and a short synthetic
measurement journal to demonstrate channel discovery, pattern detection and
the stored investigation.

```bash
cd /root/nano-os-agent

mkdir -p /tmp/nora-demo/monitors
python3 - <<'PY'
import datetime as dt
import json
import random

random.seed(1)
now = dt.datetime.now(dt.timezone.utc)
rows = [
    {
        "timestamp": (now - dt.timedelta(minutes=(48 - i) * 30)).isoformat(),
        "lux": min(100.0, round(random.gauss(86, 15), 1)),
        "temp_c": round(21 + random.gauss(0, 0.4), 2),
    }
    for i in range(48)
]
open("/tmp/nora-demo/monitors/light_probe.jsonl", "w").write(
    "\n".join(json.dumps(row) for row in rows)
)
PY

printf '%s' '{"mode":"cycle","state_dir":"/tmp/nora-demo/state","journal_dirs":"/tmp/nora-demo/monitors","pack_dirs":[]}' \
  | ./skills/research_agent/run.sh
```

The light readings repeatedly reach their upper limit. Nora identifies this
from the values themselves; `lux` is discovered from the journal. Selected
fields from the result:

```json
{
  "status": "success",
  "raised": ["lux piles up against 100 instead of passing it"],
  "investigated": [{
    "subject": "light_probe",
    "analysis": "ceiling_saturation",
    "sample_size": 48,
    "verdict": "material_unresolved"
  }]
}
```

Read the stored investigation:

```bash
printf '%s' '{"mode":"findings","state_dir":"/tmp/nora-demo/state","pack_dirs":[]}' \
  | ./skills/research_agent/run.sh
```

Connect your own JSONL journals or SQLite sources to study changes, compare
periods and explore time-lagged relationships. On the board, use the
[research task](tasks/029_autonomous_research_cycle.yaml) or the application's
existing schedule for recurring studies. Developers can also run the synthetic
journal example from a local checkout to test the analysis code.

## What Keeps Working Between Visits

Nora combines repeatable execution with a research queue that persists across
runs. Each cycle has a work budget, and newly discovered questions receive
time alongside recurring studies.

| Capability | What you get |
|---|---|
| Experiment execution | Ordered measurements, repeated sampling, retries and checks, with images and other outputs recorded together. |
| Pattern discovery | Candidate questions generated from numeric channels, changes in their values and relationships across time. |
| Continuing investigation | Local comparisons and eligible wider-window follow-ups performed on schedule. |
| Comparative studies | Each month compared with the previous one and the same days of earlier seasons, one site with another month by month, and each difference explained: an incomplete record first, then the conditions that close the gap when the model is replayed with them. |
| Experimental memory | Methods, findings, previous decisions and confirmed observations available to subsequent studies. |
| Reusable skills | Camera, audio, sensor, inference and analysis tools, plus a draft-and-test workflow for extending them. |
| Human interaction | Current results through chat and the dashboard; application summaries and focused questions through Telegram. |

You set the experiment and its operating conditions. The executor carries out
the measurements, while the research engine examines the accumulating record.
An application supplies scientific interpretation and selects what to share
with the person responsible for the work.

<p align="center">
  <picture>
    <source media="(max-width: 600px)" srcset="assets/readme/research-loop-mobile.svg">
    <img src="assets/readme/research-loop.svg" width="100%" alt="Observations lead to questions, analysis and stored findings; focused human questions return new evidence to the research loop">
  </picture>
</p>

## More Time for Science

A long experiment includes hours of repeated acquisition and comparison.
Nora lets a small team maintain that continuity: a teaching laboratory can
replay a complete study, an environmental station can examine its own history,
and a grower can contribute field observations between visits by a specialist.

The reusable skill interface makes each successful integration useful to the
next experiment. A sensor decoder, image-analysis routine or measurement
sequence becomes part of the local toolkit. Records stay with the instrument;
network services add remote reasoning, collaboration and delivery.

This is the practical purpose of nora: make sustained observation and
investigation part of everyday scientific equipment, accessible to small
laboratories, classrooms and field teams.

## From Instruments to Findings

PicoClaw provides language and tool selection. The `nano-os-agent` executor
runs the declared procedure. The research engine studies its outputs, and
application packs connect the results to the subject being investigated.

<p align="center">
  <picture>
    <source media="(max-width: 600px)" srcset="assets/readme/evidence-loop-mobile.svg">
    <img src="assets/readme/evidence-loop.svg" width="100%" alt="Select an instrument skill, execute the procedure, record measurements, check the result and plan the next step">
  </picture>
</p>

The components share files and structured results. A new application can add
data sources, units, analyses and result explanations through the
[research pack interface](skills/research_agent/SKILL.md). The core data
experiment above uses an empty pack list; installing a domain pack extends it
with that application's knowledge.

## Your First Physical Experiment

On the LicheeRV Nano, a YAML task describes the measurement and the expected
result. This example calls the installed environment-snapshot skill:

```yaml
- id: environmental_snapshot
  name: "Environmental snapshot"
  priority: 1
  status: pending
  steps:
    - id: read_environment
      action: call_skill
      parameters:
        skill_name: sensor_fusion_snapshot
      expect:
        status: success
      timeout: 20
      max_retries: 1
      on_fail: block
```

```bash
/root/nano-os-agent/nano-os-agent --once environmental_snapshot.yaml
tail -1 /root/nano-os-agent/experiments.jsonl
```

Add a `repeat` block for a time series. Add a later step to capture an image
after a sound event. Reference a previous result with `${step_id.field}` to
pass measurements between steps. The
[task tutorial](docs/proactive-agent/02-task-contract.md) walks through these
patterns.

Cross-compile the executor on your development computer for the LicheeRV Nano:

```bash
GOOS=linux GOARCH=riscv64 CGO_ENABLED=0 go build -o nano-os-agent main.go
```

The board provides CSI imaging, audio,
I2C and NPU capabilities. Choose skills for the devices connected to your
instrument and set sampling intervals and process budgets for its workload.
The research engine uses standard-library Python.

## Teach Nora a New Instrument

Skills give an instrument a vocabulary that grows with its experiments.
PicoClaw can inspect the available tools and draft a new capability. The
executor provides the validation and promotion workflow that turns that draft
into a reusable skill.

```text
discover device -> draft skill -> test measurements -> promote capability
                                                        |
                     future experiments <---------------+
```

For an I2C sensor, begin with a bus inventory, identify its documentation, and
draft a reader with explicit units and expected values. Build validation
tasks for repeated readings, device availability and resource use. The
[skill lifecycle chapter](docs/proactive-agent/03-skill-lifecycle.md) follows
the process from a first draft to a shared capability.

<p align="center">
  <img src="images/Nano-os-Agent.jpg" width="760" alt="Nora as a compact scientific companion beside instruments, samples and field observations">
  <br>
  <sub>A persistent companion for experiments in the laboratory and in the field.</sub>
</p>

## Choose an Application

The application guides provide procedures and task patterns to adapt to your
instruments:

- [Microscope timelapse](docs/applications/microscope-timelapse.md): follow morphology, object counts, focus and illumination over time.
- [Laboratory experiments](docs/applications/automatic-lab-experiments.md): combine timed images, reaction endpoints and control measurements.
- [Fermentation](docs/applications/wine-fermentation-monitor.md): relate temperature, audio activity and manual measurements across a batch.
- [Machine health](docs/applications/machine-health-monitor.md): study gauges, status lights and changes in sound or vibration.
- [Environmental observation](docs/applications/environmental-event-sentinel.md): connect sensor journals with sound and image records.
- [Dataset construction](docs/applications/automatic-dataset-builder.md): collect samples, request labels and evaluate model versions.

The [application atlas](docs/applications) also includes robotics and plant
research. Each guide identifies the skills and measurements used by its
experiment.

## In the Field: Vineyard Guard

Vineyard Guard applies nora to an entire growing season. Each field has an
identity, weather history, disease reports, plots and a record of operations.
Scheduled updates support a daily Telegram briefing, with disease-specific
plots selected by the alert policy. Grower replies add dated observations and
confirmed treatment records. Outside the growing season the briefing, the
disease alerts, the questions about the models and the calculation of the
disease models stop; the weather the next season needs, the studies and
synchronization continue.

The seasonal climate skill brings a longer view: rainfall received, daytime
maxima, night-time minima, day-night temperature range, humidity and solar
exposure. Matched periods place a field's recent conditions alongside the
preceding month and previous year. These records support investigations of
fruit development and field conditions, as well as disease monitoring.

A season history recomputes earlier seasons, and a nearby public weather
station, through the board's own disease models. The board compares disease
pressure and weather month by month and season by season, and against the
nearby site. It reads the cause of a difference by replaying the model with
one condition swapped at a time. A weekly research notebook reports the
results during the season. A material finding is sent when it is found, with
its cause. For example, one board found that its own weather record had kept
only the night hours of each day, so it had underestimated powdery mildew
risk.

Nearby boards exchange selected signals and model contributions through the
application's shared database. Goidanich supplies the vineyard models as a
separate application repository; nora supplies execution, research and the
human conversation.

[Explore Vineyard Guard](VINEYARD_GUARD.md) or
[build the application step by step](docs/proactive-agent/08-vineyard-guard.md).

## Continue Building

Start with the [guided tutorial](https://vbaulin.github.io/nora/) or its
[single-page edition](docs/tutorial-proactive-field-companion.md). For a
deployment on the LicheeRV Nano, follow [board installation](INSTALL_BOARD.md) and
[working with instruments](HARDWARE_BOUNDARY.md). The
[development and deployment guide](deploy/README.md) covers host-side testing
and research service setup.

Contribute an instrument skill, a reproducible analysis, an application pack
or a worked experiment. The
[autonomous research development plan](docs/autonomous-research-roadmap.md)
sets out the next steps for evidence acquisition, prospective studies and
publication of findings.

| Path | Contents |
|---|---|
| [`main.go`](main.go) | Experiment executor, MCP tools and task state. |
| [`program.yaml`](program.yaml) | Operator-defined goals, metrics and operating settings. |
| [`skills/`](skills) | Instrument capabilities, research analyses and application adapters. |
| [`tasks/`](tasks) | Experiments and templates to activate. |
| [`pico/`](pico) | PicoClaw launcher and web integration. |
| [`scripts/`](scripts) | Installation, scheduling and board synchronization. |

README design follows [beautify-github-readme](https://github.com/oil-oil/beautify-github-readme).
The tutorial structure draws on
[PocketFlow Tutorial Codebase Knowledge](https://github.com/The-Pocket/PocketFlow-Tutorial-Codebase-Knowledge).
