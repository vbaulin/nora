# Completing the Autonomous Research Loop

Development plan, 9 September 2026. The items below describe proposed changes.

Nora already executes experiments, discovers numeric channels, generates
candidate questions and runs bounded analyses. The next step is to make a
study progress from its first question through evidence acquisition,
prospective testing and a useful result for its user.

The research engine should own that progression. Application packs supply
scientific methods, terminology and interpretation. This keeps the same
orchestrator useful for instrument monitoring, laboratory experiments and
field studies.

## 1. Give Each Study a Persistent Plan

Represent a study as linked stages:

```text
question -> collect evidence -> analyse -> test on new observations
         -> interpret -> publish result -> follow up
```

Each stage should record its inputs, selected skill, expected output,
dependencies, attempt count, resource budget and completion evidence. A
restarted process resumes the next stage. A delayed network request leaves
the study waiting for that input while other studies continue.

The current [cycle](../skills/research_agent/engine.py) schedules an analysis
selected from the installed registry. Its automatic continuation widens a
first-pass finding when `deeper_analysis` is its sole option. Default
relationship findings offer several options, so their next study currently
depends on a decision call. The
[measurement draft](../skills/research_agent/engine.py) also remains a template
until it is activated.

Introduce a deployment policy for automatic, read-only research work:
retrieval, calculation, literature comparison and reanalysis of incoming
observations. Physical procedures follow their configured approval policy.
Store the policy decision with each stage, so a study can continue after a
single initial instruction.

Reuse the existing SQLite state, task queue and bounded research cycles.
Invoke the configured language model when a stage needs planning or
interpretation, and record that output for reuse. This keeps the orchestration
compatible with the reference board's process and memory budgets.

**Completion test:** a discovered relationship starts an eligible follow-up,
survives a restart and records its result, with one execution per stage.

## 2. Acquire the Evidence a Question Needs

A missing input should become a specific acquisition task: source, subject,
variables, units, period and minimum coverage. Match it to the installed skill
catalogue, reuse a matching artifact, and fetch the remaining observations.

The current [baseline study](../skills/proactive_field_agent/pack.py) asks for
three previous seasonal periods, but its refresh specification requests a
current-season report. Add explicit historical requests for matched calendar
windows and cache them by station, period and variables. Fields sharing a
station can reuse the same weather acquisition while keeping their biological
observations separate.

Keep acquisition and analysis budgets separate. Historical downloads can
resume across cycles; local calculations can complete while the network is
quiet. Report source-adapter errors in study state so they lead to retries or
an alternative source. Today, several callbacks in
[`build_context`](../skills/research_agent/run.py) convert exceptions to empty
catalogues, which obscures the reason a study has lost its inputs.

**Completion test:** starting with current-season data alone, a study requests
the required earlier periods, resumes after a simulated timeout, and performs
the comparison when coverage is sufficient.

## 3. Turn Literature into a Testable Method

The current [literature route](../skills/proactive_field_agent/run.py) marks a
request complete when search sources arrive. Its synthesis stores source
metadata, observations and fixed contextual text.

Split that route into source collection, document reading, evidence extraction
and local comparison. Extract the measured variables, units, population,
conditions, equations and reported results, with citations to the supporting
passages. Connect those claims to the study's local measurements.

Use PicoClaw's configured model to propose the next calculation as structured
skill calls. Validate the selected capability and inputs, execute the plan,
and return the measured result to the model for interpretation. Source
content is research material; the deployment's tool permissions remain the
authority for execution.

For a new analytical method, use the existing draft-skill lifecycle: generate
the method, test it against reference cases, and promote it under the
deployment's policy. The analysis registry then grows with successful studies.

**Completion test:** a study retrieves a source, extracts a cited method,
compares it with local observations and stores a conclusion with reproducible
calculation outputs. Collecting URLs completes the retrieval stage.

## 4. Test Discoveries on New Observations

The current `default_measurement_spec` reruns the original `question_id`.
Although its task is named a prospective check, its parameters contain no
discovery cutoff or separate evaluation window.

Freeze a discovery record containing its time boundary, selected variables,
lag, transformation and evaluation criterion. Evaluate the resulting
candidate against observations acquired after that boundary. Keep the
discovery and evaluation datasets distinct, including any lagged labels or
overlapping observation windows.

Use repeated confirmations to rank candidates for later prediction. Run
further tests when evidence changes; preserve negative results and the reason
a candidate was retired.

**Completion test:** changing the original discovery data leaves the frozen
evaluation sample unchanged. A candidate that fits historical data but fails
on later observations remains an unsuccessful candidate.

## 5. Publish Findings as Well as Questions

Separate a study's scientific result from its request for human input. The
current [proactive selector](../skills/proactive_field_agent/run.py) selects
open `material_unresolved` findings with a human-action option. Its separate
climate summary provides applied context, but a completed research conclusion
has no general publication route.

Add a publication record for each selected result: subject, finding,
comparison period, effect size, interpretation, source artifacts and next
step. An application renderer turns that record into the user's language and
the relevant scientific vocabulary. A result can be worth sharing even when
the next study is already running automatically.

Reuse the durable outbox and per-recipient receipts. Deduplicate by study,
result version and recipient. Group related field results, attach the
relevant plot, and keep technical execution details in the dashboard.

Update the gateway and application instructions with the same distinction:
completed results are publications; unresolved requests for field knowledge
are questions. Both have their own delivery criteria and cadence.

**Completion test:** an informative completed study produces one localized
message. A restart preserves its delivery state. A question is sent when a
specific human observation is the remaining input.

## 6. Measure Whether Learning Improves the Experiment

Separate successful execution from scientific support for a hypothesis.
[`scoreExperiment`](../main.go) currently treats increasing numeric metrics as
improvements, and `logExperiment` maps a `keep` verdict to a confirmed
hypothesis. Each experiment needs explicit metric direction, target ranges,
controls and evidence criteria appropriate to its question.

Application models should have a candidate lifecycle: fit, evaluate against
new observations, compare with the current model, then promote the selected
version. Keep model selection, performance measurements and the reason for
promotion together. Shared models use the same lifecycle, with contributor
identities and evaluation periods attached to their scores.

**Completion test:** a faster execution with worse measurement error remains a
scientifically unsuccessful experiment. A model candidate replaces the active
version after meeting the declared evaluation criteria.

## Implementation Order

1. Correct prospective evaluation and application model selection.
2. Introduce persistent study stages and automatic read-only follow-ups.
3. Connect missing-input tasks to existing acquisition skills.
4. Add completed-result publication using the current delivery system.
5. Build document-to-method extraction and local source comparison.
6. Extend scientific scoring and model promotion with prospective evidence.

Judge progress by completed studies: how many acquired their required inputs,
produced a reproducible conclusion, passed a later test, and delivered a
useful result. The intended demonstration is a complete study progressing
across several scheduled cycles, rather than a single successful tool call.
