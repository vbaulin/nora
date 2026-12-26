---
title: Build an Application for Your Domain
summary: Add subjects, scientific questions, models, and human knowledge without changing the general experiment engine.
order: 8
eyebrow: Chapter 8
---

# Build an Application for Your Domain

> **Where the code is.** Vineyard Guard is an application built on Nora. Its skills, its scheduler and
> its board set-up scripts live in the application's own repository, in its `board/` folder, not in this
> one. The paths named below (`skills/...`, `scripts/...`) are paths inside that folder. Nora supplies the
> general parts: the task executor, the research agent, the proactive field agent, the notifier and the chat app.

An application makes Nora useful to a particular community. It names the
subjects that matter, connects trusted models and measurements, and explains a
finding in the language of the people who can act on it. You add this knowledge
without rewriting the experiment runner or the research engine.

This chapter uses two small additions: a **pack**, which tells the research
engine which recurring scientific questions matter in a domain, and an
**adapter**, which delivers a finding to a person and records the answer.

![Four layers: the engine holds the analyses, a pack declares questions as parameters, an adapter speaks to a person, and the private application holds models and data](../../assets/readme/domain-layers.svg)

Vineyard Guard is the worked example. It is a complete application, not the
definition of nora.

## Start with subjects and questions

The vineyard's canopy-wetness question looked domain-specific: a black-rot
infection index derived from rain and humidity, with an upper bound that
assumes near-saturated air also wets the leaves. Underneath, it is the shape
`threshold_materiality` already answers: two estimates of one quantity around
a decision threshold.

So the vineyard pack contains no analysis code at all. From
`skills/proactive_field_agent/pack.py`:

```python
{
    "subject": f"vineyard:{field_id}",
    "claim": "the unmeasured canopy-wetness assumption changes a black-rot decision",
    "analysis": "threshold_materiality",
    "params": {
        "source": black_rot_source(repo, field_id, [
            "infection_index", "potential_infection_index", "measured_wet_hours",
        ]),
        "lower_key": "infection_index",
        "upper_key": "potential_infection_index",
        "threshold": 85.0,
        "resolved_key": "measured_wet_hours",
        "coverage_tolerance": 2,
    },
}
```

The second vineyard question, whether the station serving a field can ever
reach the 95% humidity criterion the model depends on, is `ceiling_saturation`
with `criterion: 95.0`. The third, whether the board's alerts are earning their
interruptions, is `outcome_calibration` over its own proposals and the farmer's
confirmed outcomes.

A pack is one `pack.py` in a directory the engine scans:

```python
PACK = {
    "name": "my_domain",
    "questions": declare_questions,             # required in practice
    "journal_dirs": ["/tmp/monitors/my_domain"],  # optional
    "analyses": {"my_analysis": my_callable},     # optional, if a shape is genuinely new
    "calibration_sources": calibration_sources,   # optional
}
```

By default the engine scans the sibling skill directories, so installing a
domain skill registers its pack. A pack that raises on import is reported and
skipped: one broken domain must not stop the board from researching the others.

Verify yours is loaded:

```bash
printf '%s' '{"mode":"self_test"}' | ./skills/research_agent/run.sh
```

`checks.packs` lists what was found and `checks.pack_errors` explains what was
not.

## Write the scientific questions before the adapter

Before parameterising anything, write the question in one sentence and say what
would change if the answer went either way. If nothing changes, it is not a
research question and the board should not spend its idle time on it.

Reach for a new analysis only when the shape is genuinely new. In practice most
domain questions are one of: two estimates around a threshold, a channel
against a limit, two sources that should agree, predictions against outcomes, a
source that stopped, a level that moved.

## Connect findings to the people who know the context

The engine returns `reportable` findings and stops. An adapter decides who
hears about it, in what language, and how the answer comes back.

Vineyard Guard's adapter is `proactive-field-agent`. It:

- phrases a finding in the farmer's configured language, with its numbers;
- orders the options by cost, free first, hardware last and never alone;
- sends through the existing Telegram outbox with a `PF-<id>` reference;
- routes the reply back to a decision, never to a silent action;
- treats a refusal as an answer that closes the subject for the season.

A bench rig might print to a dashboard, open a ticket, or write a file. The
method is the same: state the numbers, order the options by cost, and accept
"nothing for now".

### The difference this makes

The same board, the same watch flag, before and after the research step.

Before, a question dressed as a purchase:

```text
The data are compatible with a wet canopy, but no sensor confirms it. I propose
comparing a leaf-wetness sensor before treating this proxy as an operational
alert. Should I investigate it?
```

After, the board did the investigating first:

```text
Camp Nord: before writing to you I analysed 60 modelled days (2026-05-02 to
2026-06-30). On 2 days humidity sat between 90% and 95% without rain. 2 days
remain unresolved (upper bound reaches 118 degree-hours against 40 confirmed,
threshold 85): 2026-05-31, 2026-06-18. In addition, across 60 days the station
never recorded a single hour at or above 95% humidity despite 12 hours between
90% and 95%: that points at the model threshold for this station rather than an
isolated event. What I cannot settle from my own data is whether those 90-95%
hours wet the canopy, or whether the 95% threshold is unreachable here.
Options, cheapest first: 1) on a flagged morning, check whether the leaves are
wet at first light (three observations calibrate this field's threshold);
2) install a leaf-wetness sensor if you want a permanent answer; it is not
needed to carry on. Which would you like to start with? If none of them suit
you now, reply "none" and I will close it.
```

Same signal. The first message asks the farmer to fund the board's curiosity.
The second reports a study, admits its limit, and puts the free option first;
and if the ambiguity had never crossed the threshold, there would have been no
message at all.

### Studies the board keeps current

Goidanich's `season_history.py` rebuilds every season, the current one
included, from observed weather through the same model code. It covers the
board's own station and one or more public comparison stations
(`research.comparison_stations` in `agent_config.yaml`), writes to a separate
`season_history.db`, and takes one station-season per idle step. The pack
declares standing studies over that dataset:

- disease pressure and weather this month, against the previous month and the
  same days of earlier seasons, and season to date;
- this site against a nearby public station and this season against the last
  one, over the season and month by month;
- the board's own risk record against a recomputation from the complete public
  record, with a check of the hours stored for every day.

For the second group, `season_history.py` also stores replays: the station
recomputed with this field's run of favourable hours, with its heat days, with
its wetness, and so on, one condition at a time. The engine reads the cause of
a difference from those. The recomputation uses weather alone, so the pack
tells the engine about treatments and leaf-wetness confirmations the grower
reported; a sprayed field whose index was reset is not reported as a fault.

Each week during the season the adapter sends a research notebook built from
these results. It goes out only when its data reaches further than the last
one, so nothing is repeated after the season ends. A material explained
difference is sent when it is found, with its cause:

```text
Research finding: powdery mildew, Avgvstvs Forum against la Granada

What I found: powdery mildew high-risk days by month (here / la Granada):
April 4/21; May 17/17; June 30/17; July 31/21; August 31/31; September 30/30.
Total: 143 / 137.

June (30 / 17): recomputing the other station with the consecutive hours at
21-29 °C from here gives 30 days instead of 17: that accounts for practically
all of the difference (days with 6 or more consecutive hours at 21-29 °C: 24
here and 14 there).

How I know: I run the model again changing one condition at a time.
```

A reply, yes or no, is recorded against that finding and the study carries
on. The same conclusion is not sent again; a new cause or a new month is. A
message nobody answers stops blocking later findings after two weeks.

### Outside the growing season

The disease models describe a crop in leaf. In December a "high" powdery index
or a ripening summary says nothing about a dormant vine, so outside the season
the adapter calculates no disease model and sends no disease message. Each
field's season comes from the application's own definition (Goidanich's
`season_gate.py`: 1 April to 30 September unless the field metadata says
otherwise). The board is in season while any of its fields is.

The daily refresh follows each field's own season (the `season` mode returns
every field's window under `fields`):

- while yesterday, the day the refresh brings the record up to, is a day of
  the field's season, the refresh is the full one: the forecast, reports for
  the three diseases, and training. The season's last day is refreshed on the
  morning after it, like any day;
- otherwise the field repository's refresh is run once for the field, and it
  keeps the weather the next season needs and calculates no model. No
  forecast, no report, no black-rot run, no training. Nothing of the finished
  season is calculated again: hours the archive completes or corrects later
  are stored, and the season's model rows stay as its last refresh left them.

The daily disease summary and the black-rot alert tell what the morning's
refresh calculated. They are made on a day of a field's season whose yesterday
was one too: from the season's second day to its last. On its first morning
no day of the season has been recorded yet, and the log says that the first
summary is made the next day.

The ripening-conditions summary and the questions about the models (leaf
wetness, a model that looks wrong) are not asked outside the season, and any
of them still waiting in the queue is closed as `out_of_season`. The season
history, the research studies and the synchronization with the shared
database run all year. An investigation the grower asks for is always
answered.

A grower who asks for a disease report outside the season is told so in their
language, with the season's dates, by `daily_vineyard_briefing` and
`black_rot_risk` (status `out_of_season`): it is not a fault, and not a
report that is on its way.

A season that cannot be told (no definition, an unreadable one) switches
nothing off: every field is refreshed in full and the messages go out. With a
field agent that tells the board's season and no field's own, every field is
refreshed in full and the messages follow the board's season. A field
repository that does not know the off-season step calculates its models as
before, and the log says so. The field repository reads a field's season
itself, and it is the one that calculates: where it answers that a day is
outside the season and the scheduler read it as inside, its answer is
followed, the weather is kept, and nothing is tried again.

```json
{"mode":"season"}
```

returns the window and whether the board is inside it. A board whose season
definition cannot be read behaves as in season: an unreadable file must not
silence a warning.

## What Vineyard Guard adds beyond the pack

- field definitions and stable covariates from YAML;
- current dashboard state and PNG evidence for independent disease families;
- fresh daily cache and regeneration rules;
- farmer-facing report and alert policy;
- catalog-checked treatment and inspection capture;
- treatment and operation history;
- Supabase board, field, neighbour, event, and model synchronization;
- proposals grounded in released field evidence.

The private Goidanich repository supplies the disease models and the local
field database. nora supplies the executor, the skills, and the research
engine. Neither defines the other; see
[REPO_BOUNDARY.md](https://github.com/vbaulin/nora/blob/main/REPO_BOUNDARY.md).

## Why copy the example manifest?

The repository file
[`config/vineyard-board.example.json`](https://github.com/vbaulin/nora/blob/main/config/vineyard-board.example.json)
is a generic, version-controlled template. It should remain free of a real
farm's GPS coordinates, identities, private notes, and credentials.

For a disposable tutorial run:

```bash
cp config/vineyard-board.example.json /tmp/my-board.json
```

Edit `/tmp/my-board.json`, not the template. This avoids leaking deployment
identity, creating accidental Git changes, or cloning one board's UUID inputs
onto another board. For a persistent operator manifest, store it outside the
checkout, for example `$HOME/.config/nano-os-agent/boards/my-board.json`.

## Provision a field identity

```bash
python3 scripts/provision_vineyard_sd.py \
  --manifest /tmp/my-board.json \
  --rootfs /Volumes/rootfs \
  --fetch-sigpac \
  --require-sigpac
```

The provisioner validates that the target is a Linux root filesystem, creates
stable board and field identities, requires critical variety/age parameters,
records language and timezone, and can retain official SIGPAC lookup
provenance. It refuses to overwrite an existing configuration unless the
operator explicitly uses the force path, which first creates a backup.

## Observe before proposing

A scheduled proactive cycle is deterministic:

```json
{"mode":"tick","notify":true,"research":false}
```

The adapter reads fresh disease artifacts, confirmed operations, farmer
feedback, and released nano-os-agent results. It creates no more than one new
proposal per field. A proposal can ask for scouting, a missing protection
record, a stable field parameter, or a choice between the options of a finished
investigation.

It cannot apply a treatment.

## Confirm informal feedback

Suppose a farmer replies:

```text
PF-12: no symptoms; sulfur was applied yesterday.
```

The system first resolves `PF-12` without writing. Disease inspection and
treatment content is then sent to `farmer-feedback-capture` with
`confirmed=false`. The farmer receives a structured draft containing the field,
disease, date, product/catalog match, dose, area, water volume, and method.
Missing values become explicit questions. Only a corrected and confirmed second
call writes locally and synchronizes the event.

General operations such as pruning, mowing, soil work, irrigation,
fertilization, cover-crop work, harvest, planting, or sensor installation use
the adapter's separate draft/confirm operation route.

## Independent disease evidence

Downy mildew, powdery mildew, and grapevine black rot are separate model
families with separate caches, plots, and thresholds. The adapter keeps them
independent so a signal in one is never presented as evidence about another,
the same discipline the research engine applies to a subject and its analyses.

You have now seen the whole path: a deterministic executor, a skill lifecycle,
released evidence, one confirmable proposal, an engine that researches on idle
time, and a domain that plugs into it with parameters. Build the next pack for
your own instrument.
