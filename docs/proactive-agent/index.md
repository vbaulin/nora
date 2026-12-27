---
title: Research automation for the laboratory and the field
summary: Nora learns your equipment, runs experiments on schedule, finds questions in the data and tests the answers on new observations.
order: 0
eyebrow: nora
---

# Research automation for the laboratory and the field

Suppose you need to follow a sample for three days, a fermentation for two
weeks, a machine through hundreds of cycles, or a vineyard through a growing
season. The measurements have to be repeated reliably and kept with their
context. Someone has to look at them, notice a change, find out what caused it
and decide what to measure next.

Nora takes over this work. It is a program that runs on a small computer beside
your instruments, on a laptop or on a server. You connect the equipment and say
what may be done with it. Nora learns to use it, measures day and night,
studies the results and tells you what it found. You decide what the results
mean and what to do.

Measuring and analysis run without a language model and without internet. A chat
assistant, PicoClaw, can be added to plan experiments and explain results.

## How Nora Works

Nora repeats five steps. Each one uses the result of the step before.

<picture>
  <source media="(max-width: 600px)" srcset="../../assets/readme/research-loop-mobile.svg">
  <img src="../../assets/readme/research-loop.svg" alt="Learn equipment, measure, ask, test, confirm on new data, and start again">
</picture>

1. **Learn equipment.** Nora tries out a connected device until it can use it
   reliably. What it learned is saved as a *skill*, a small program that every
   later experiment can call.
2. **Measure.** An experiment file says which skills to use, how often and for
   how long. Each reading is saved with its time and source.
3. **Ask.** Nora searches the saved readings for something worth studying: a
   level that moved, a sensor that stopped, two signals that change together.
   Each becomes a question.
4. **Test.** A statistical analysis checks whether the effect is larger than
   chance would give.
5. **Confirm.** A relationship that passes is tested once more, on readings
   taken after it was found. The notebook records whether it held.

Then the loop continues with the new readings. When an answer needs your eyes or
your decision, Nora asks you.

## How Nora Learns Equipment

There are two things to learn about a device: how to read it, and how to
control it.

**Reading an instrument.** Nora finds what is connected and tries the ways it
knows to read it: the files of a driver, the speeds and formats of a serial
port, the commands of common sensors, the tables written by laboratory
software. A way counts as learned when two series of readings in a row are
complete and physically possible.

**Controlling a device.** You name the setting, its safe range and the
measurement to watch. Nora changes the setting step by step and learns how the
measurement responds. This is a run with a simulated lamp and a light meter:

<picture>
  <source media="(max-width: 600px)" srcset="../../assets/readme/learning-mobile.svg">
  <img src="../../assets/readme/learning.svg" alt="Light against lamp power: each later measurement was predicted first, and the predictions lie close to the measurements">
</picture>

Each green dot is one experiment: Nora set the lamp to a power and measured the
light. The first five spread over the whole range and give a first curve. From
then on, Nora writes down what it expects *before* it measures. That is the open
circle. Where circle and dot meet, the prediction was right.

After three right predictions, Nora repeats an earlier setting to see that the
lamp still behaves the same. Then it saves the skill `set_light`. From now on
you, or another experiment, can ask for 500 lux and Nora sets the power.

If the setting has no clear effect, or the response keeps changing, Nora says so
and saves nothing. The learning has been tested with simulated instruments so
far. [Chapter 3](03-skill-lifecycle.md) has the details.

## How Nora Finds and Tests a Question

Once readings are saved, Nora compares every signal with its own past and with
the other signals. In this example a reactor writes three signals: the power of
its heater, its temperature and the speed of its stirrer. Nora was not told how
they are connected.

<picture>
  <source media="(max-width: 600px)" srcset="../../assets/readme/relationship-mobile.svg">
  <img src="../../assets/readme/relationship.svg" alt="Peaks in heater power are followed by peaks in temperature three samples later">
</picture>

The upper line is the heater power, the lower line the temperature. The dashed
arrows show what Nora found: each peak of the heater comes back as a peak of
the temperature three samples later. The stirrer showed no such link.

With many signals, some pairs look related by chance. So Nora treats this first
result as a question. It fixes the delay of three samples and the direction,
waits for new readings, and repeats the test on them alone. Here it held on 30
new pairs of changes, and the notebook lists it as confirmed. A relationship
that does not hold is withdrawn.

What you gain is a short list of tested relationships, with the numbers behind
each. A relationship shows what to try next. To show a cause, let Nora change
the heater itself, as with the lamp above.
[Chapter 6](06-research-and-adaptation.md) has the details.

## A Day with Nora

```text
08:00  The scheduled measurements are complete.
08:02  New values and images are saved.
08:03  The research engine compares them with earlier records.
08:04  Ordinary variation is stored.
14:20  One signal changes and stays changed.
14:21  Related signals and recent operations are checked.
14:22  The cause is open, and it matters for the next experiment.
14:23  You receive one question with the measurements.
14:41  You answer in your own words and confirm the record.
14:42  The next experiment is queued.
```

Nora raises the question when the data show it. You decide what the result
means and what is done.

## Where It Helps

The same five steps serve different studies. The left column is the subject, the
middle one the work that Nora does, and the right one what stays with you.

| Situation | Work Nora takes over | What you decide |
|---|---|---|
| **Microscope** | Capture, focus check, segmentation, growth metrics, denser sampling after change | What a morphology means |
| **Fermentation** | Temperature, image and audio trends, batch comparison, missing-sample detection | Manual density result, intervention, batch interpretation |
| **Machine** | Startup sequence, indicator reading, audio or vibration baseline, repeat measurement | Safety decision, maintenance authorization |
| **Field station** | Weather, canopy images, model runs, plots, cross-field comparison | Scouting result, operation, local agronomic context |
| **Uploaded dataset** | Schema discovery, anomaly screening, baseline comparison, candidate relationships | Study design, external validity, causal interpretation |

## Try It

Python 3.9 or later on macOS or Linux is enough for the simulated bench. The
example simulates a bench with a lamp, a light meter and a reactor, and takes
about a minute.

```bash
git clone https://github.com/vbaulin/nora.git
cd nora
python3 examples/virtual_bench.py
```

Example output (random values vary between runs):

```text
1. Nora experiments with the lamp and the light meter
   learned after 10 experiments, saved as the skill set_light
   asked for 500 lux: power 33.2, measured 505 lux
2. The reactor is connected and runs
   learned to read it: heater_w, stirrer_rpm, temperature
   question: heater_w in read_reactor and stirrer_rpm in read_reactor are related
   question: heater_w in read_reactor and temperature in read_reactor are related
   question: stirrer_rpm in read_reactor and temperature in read_reactor are related
3. The notebook

## Confirmed on new observations

- temperature follows heater_w after 0.3 seconds in read_reactor,
  in the same direction (30 new pairs, rank correlation 0.96)
```

The first part is the lamp from above: ten experiments, a saved skill, and a
request for 500 lux. The second part is the reactor: Nora learns to read its
table. The third part is the notebook, with the one relationship that was
confirmed on new readings.

## Study a Record of Your Own

The research engine reads any file with times and numbers. This example writes
a short record of a light sensor and lets Nora study it.

```bash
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

The light values repeatedly reach 100. The engine identifies a possible
measurement ceiling:

Example response (values and scanned relationships vary between runs):

```json
{
  "status": "success",
  "raised": [
    "lux piles up against 100 instead of passing it",
    "lux in light_probe and temp_c in light_probe are related"
  ],
  "investigated": [{
    "subject": "light_probe",
    "analysis": "ceiling_saturation",
    "sample_size": 48,
    "verdict": "material_unresolved"
  }]
}
```

Nora found the `lux` values in the file and chose the analysis that fits
them. The temperature stayed level.

Read the results with `mode=notebook`. Keep the research running with the
[unattended research service](../../deploy/README.md#unattended-research).
Each cycle takes some of the waiting questions and some new ones. A person is
asked when an observation, an interpretation, or a change of procedure is
needed.

An application explains the findings in the language of its field and sends
them. The vineyard chapter shows this with Telegram.

## What a Small Computer Beside the Instrument Gives

Long studies need expert time, connected instruments and a network. A small
computer beside the instrument reduces all three:

- measurements are repeated where the sample is;
- compact journals keep months of measurements, and no language model is
  called for a sample;
- routine changes are checked before anybody is asked;
- confirmed human observations enter the same timeline as sensor and model
  results; and
- reusable skills reduce the cost of connecting the next instrument.

The accuracy is that of the connected instrument. The board follows the
method, keeps the records and prepares the next decision.

## The Parts of the System

```mermaid
flowchart LR
    Q["Question"] --> T["Repeatable experiment"]
    T --> I["Instrument or dataset"]
    I --> N["Local evidence notebook"]
    N --> R["Automatic investigation"]
    R --> F{"Finding changes a decision?"}
    F -->|no| N
    F -->|yes| H["Human question"]
    H --> D["Confirmed decision or observation"]
    D --> T
```

Nora uses four cooperating parts:

| Part | What you experience |
|---|---|
| **PicoClaw** | Chat, Telegram, model selection, skill discovery, explanations, and the web interface. |
| **nano-os-agent** | Runs the experiments, handles temporary failures, and records what happened. |
| **Research engine** | Finds questions in the records, tests them, and repeats the test on new observations. |
| **Application pack** | The scientific vocabulary, subject identities, models, and confirmation rules for your use case. |

## What the System Can Learn

| Learning process | What changes |
|---|---|
| **Evidence memory** | New measurements, images, task results, and confirmed observations join the subject's timeline. |
| **Research memory** | Supported findings and refuted candidate relationships affect what the engine investigates next. |
| **Sampling adaptation** | A declared policy changes sampling density or proposes a follow-up experiment within set limits. |
| **Equipment learning** | A series of experiments gives a tested skill to read an instrument or set a control. |
| **Model learning** | An application fits versioned parameters from labelled data and records local evaluation. |
| **Federated learning** | An application may exchange selected model updates while measurements remain local. |
| **Human correction** | A confirmed label or operation changes the evidence available to later analyses. |

A relationship in time shows what to test next. To show a cause, change one
condition in a controlled experiment.

## Where Nora Runs

| | Edge board | Laptop | Cloud VM |
|---|---|---|---|
| Experiment runner | yes | yes | yes |
| Research engine | yes | yes | yes |
| Application packs | yes | yes | yes |
| Camera, NPU, I2C, GPIO, audio | when attached | usually no | usually no |
| Typical evidence source | local instruments | files and development devices | APIs, uploads, databases |

The static Go executor builds for `riscv64`, `amd64`, and `arm64`. Skills
that need hardware identify that requirement and remain inactive on a host
without the device. The [off-board deployment guide](https://github.com/vbaulin/nora/blob/main/deploy/README.md)
covers systemd, containers, and cloud VMs.

## The Guide

1. [The parts of Nora](01-reasoning-and-execution.md): planning with a language model, and experiments that run without one.
2. [Turn a question into a repeatable experiment](02-task-contract.md): describe steps, expected results, retries, and local monitoring.
3. [Teach Nora a new instrument](03-skill-lifecycle.md): let Nora learn to read and control equipment, and reuse the skill.
4. [Keep records with their sources](04-evidence-release.md): source, age, uncertainty, and failed experiments.
5. [Ask a person when it matters](05-proactive-dialogue.md): one question with its measurements, and a reply in your own words.
6. [Find and test questions](06-research-and-adaptation.md): find patterns, confirm them on new data, and remember what did not hold.
7. [Run your first study](07-run-an-experiment.md): start on a laptop, move to a board, and read the results.
8. [Build an application for your domain](08-vineyard-guard.md): add your own subjects and questions; use Vineyard Guard as a complete field example.

### Method note

The chapter map uses the relationship-first approach of
[PocketFlow Tutorial Codebase Knowledge](https://github.com/The-Pocket/PocketFlow-Tutorial-Codebase-Knowledge).
The guide describes the current repository; application-specific skills and
setup scripts live in their own repositories.
