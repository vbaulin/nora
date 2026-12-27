"""Relationships inside one experiment, and tests on observations made later.

``lagged_association`` in ``analyses.py`` works on days and needs a month of
them. An experiment on a bench may last an afternoon. This module adds:

* ``timed_association``: do two channels of a running experiment change
  together, or one before the other, on the experiment's own sampling step?
* ``confirm_association``: does a relationship found earlier hold on
  observations made after it was found?

A search over many channels finds some relationships by chance. The second
test is what separates those from the ones worth building on. When a search
finds a relationship, the engine freezes the pair, the lag, the direction and
the required number of observations, and waits for new ones. The outcome is
decided once, on that first new sample.
"""

import datetime as dt
import math
import time

import analyses
import engine

MIN_STEP_PAIRS = 40
MAX_LAG_STEPS = 12
# From twice a day upwards the daily analysis is the right one.
MAX_STEP_SECONDS = 12 * 3600
STEP_ALPHA = 0.01
CONFIRM_ALPHA = 0.05
MIN_CONFIRM_PAIRS = 30
MAX_CONFIRM_PAIRS = 200
# A confirmation reads a time-filtered slice after the discovery, bounded by
# bytes rather than by a fixed row count that breaks at subdaily cadence.
CONFIRM_MAX_BYTES = 16 * 1024 * 1024
CONFIRMABLE = ("lagged_association", "timed_association")
# A day number far from the ends of the calendar, for the shared statistics
# helper that expects dates.
_EPOCH_DAY = 1


def typical_step(moments):
    ordered = sorted(moment.timestamp() for moment in moments)
    gaps = [later - earlier for earlier, later in zip(ordered, ordered[1:]) if later > earlier]
    return analyses.median(gaps) if gaps else 0.0


def channel_points(ctx, spec, after=None):
    """The timed numeric observations of one channel, oldest first."""
    time_key = spec.get("time_key") or (spec.get("source") or {}).get("time_column")
    points = []
    for record in analyses.observed_records(ctx, spec):
        moment = analyses.record_moment(record, time_key)
        value = analyses.pluck(record, spec.get("key"))
        if moment is None or isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        if not math.isfinite(value) or (after is not None and moment <= after):
            continue
        points.append((moment, float(value)))
    points.sort(key=lambda item: item[0])
    return points


def binned(points, step, origin):
    """Mean value in each sampling step, by step number."""
    bins = {}
    for moment, value in points:
        bins.setdefault(int((moment.timestamp() - origin) // step), []).append(value)
    return {index: sum(values) / len(values) for index, values in bins.items()}


def changes(series):
    """Change since the previous step. A gap never becomes one long change."""
    return {index: value - series[index - 1]
            for index, value in series.items() if index - 1 in series}


def aligned(first, second, lag):
    """Pairs of (first at i - lag, second at i), with the step numbers."""
    steps = sorted(index for index in second if index - lag in first)
    return steps, [first[index - lag] for index in steps], [second[index] for index in steps]


def effective_pairs(left, right, steps):
    base = steps[0] - _EPOCH_DAY
    days = [dt.date.fromordinal(index - base).isoformat() for index in steps]
    return analyses.serial_effective_sample_size(left, right, days)


def duration_words(seconds):
    seconds = float(seconds)
    for size, name in ((86400, "day"), (3600, "hour"), (60, "minute")):
        if seconds >= size:
            amount = round(seconds / size, 1)
            return f"{amount:g} {name}{'' if amount == 1 else 's'}"
    seconds = round(seconds, 1)
    return f"{seconds:g} second{'' if seconds == 1 else 's'}"


def timed_association(ctx):
    """Do two channels of one experiment change together or in sequence?"""
    params = ctx.get("params") or {}
    first_spec, second_spec = params.get("driver") or {}, params.get("response") or {}
    minimum = engine.as_int(params.get("min_pairs"), MIN_STEP_PAIRS)
    if minimum is None or minimum < 1:
        minimum = MIN_STEP_PAIRS
    first_points, second_points = channel_points(ctx, first_spec), channel_points(ctx, second_spec)
    names = analyses.series_label(first_spec), analyses.series_label(second_spec)
    finding = analyses.base_finding(
        ctx, "timed_association", ctx.get("claim") or f"{names[0]} and {names[1]} change together",
        f"Compared the changes of {names[0]} and {names[1]} from one sampling step to the next, "
        f"at delays up to {MAX_LAG_STEPS} steps either way, requiring the same direction in both "
        "halves of the record.",
        min(len(first_points), len(second_points)), first_spec.get("source") or {},
        [
            "A relationship is not a cause: both channels may follow something else.",
            "Changes are compared, so a slow drift shared by both channels does not count.",
            "The significance level is divided by the number of delays tried, and the sample "
            "size is reduced for serial dependence. This is an approximation.",
        ],
    )

    def undecided(reason, **metrics):
        finding.update({
            "verdict": engine.VERDICT_INSUFFICIENT, "confidence": 0.2,
            "metrics": dict(metrics, reason=reason), "headline": {"reason": reason},
        })
        return finding

    if min(len(first_points), len(second_points)) < minimum:
        return undecided("not enough observations yet", minimum=minimum)
    step = max(typical_step([m for m, _ in points]) for points in (first_points, second_points))
    if step <= 0:
        return undecided("the observations carry no usable time step")
    if step > MAX_STEP_SECONDS:
        return undecided("sampled too slowly for a step-by-step comparison")
    origin = min(first_points[0][0], second_points[0][0]).timestamp()
    first = changes(binned(first_points, step, origin))
    second = changes(binned(second_points, step, origin))

    results = []
    lags = range(-MAX_LAG_STEPS, MAX_LAG_STEPS + 1)
    for lag in lags:
        steps, left, right = aligned(first, second, lag)
        if len(steps) < minimum:
            continue
        rho = analyses.spearman(left, right)
        if rho is None:
            continue
        half = len(steps) // 2
        halves = [analyses.spearman(left[part], right[part])
                  for part in (slice(None, half), slice(half, None))]
        results.append({
            "lag_steps": lag, "pairs": len(steps), "rho": round(rho, 4),
            "p_value": analyses.correlation_p_value(rho, effective_pairs(left, right, steps)),
            "persistent": all(value is not None and value * rho > 0 for value in halves),
        })
    if not results:
        return undecided("the two channels do not overlap long enough", minimum=minimum)
    corrected = STEP_ALPHA / len(lags)
    surviving = [item for item in results if item["p_value"] <= corrected
                 and abs(item["rho"]) >= analyses.MIN_ABS_RHO and item["persistent"]]
    best = max(surviving or results, key=lambda item: abs(item["rho"]))
    leader, follower = names if best["lag_steps"] >= 0 else names[::-1]
    delay = abs(best["lag_steps"]) * step
    finding["sample_size"] = best["pairs"]
    finding["window_start"] = max(first_points[0][0], second_points[0][0]).isoformat()
    finding["window_end"] = min(first_points[-1][0], second_points[-1][0]).isoformat()
    finding["metrics"] = {
        "step_seconds": step, "delays_tried": len(lags), "corrected_alpha": corrected,
        "strongest_lag_steps": best["lag_steps"], "strongest_rho": best["rho"],
        "strongest_p_value": best["p_value"], "delay_seconds": delay,
        "leader": leader, "follower": follower,
    }
    if not surviving:
        finding.update({"verdict": engine.VERDICT_NOT_MATERIAL, "confidence": 0.7,
                        "headline": {"surviving": 0}})
        return finding
    direction = "in the same direction" if best["rho"] > 0 else "in the opposite direction"
    place = ""
    if leader.rpartition(" in ")[2] == follower.rpartition(" in ")[2] and " in " in leader:
        place = f" in {leader.rpartition(' in ')[2]}"  # name a shared journal once
        leader, follower = leader[:-len(place)], follower[:-len(place)]
    relation = (f"{leader} and {follower} change together{place}, {direction}" if not best["lag_steps"]
                else f"{follower} follows {leader} after {duration_words(delay)}{place}, {direction}")
    finding["metrics"]["relation"] = relation
    finding.update({
        "verdict": engine.VERDICT_MATERIAL, "confidence": 0.5,
        "headline": {"lag_steps": best["lag_steps"], "up": best["rho"] > 0},
        "open_question": f"whether this holds on new observations: {relation}",
        "options": [{"id": "vary_and_observe", "cost": "low",
                     "params": {"vary": leader, "observe": follower}}],
    })
    return finding


def required_pairs(rho):
    """New pairs needed to see this strength again nine times out of ten."""
    # One-sided test at CONFIRM_ALPHA. The factor covers the serial dependence
    # that differencing introduces, for which the test halves the sample.
    value = engine.as_float(rho)
    if value is None:
        return MIN_CONFIRM_PAIRS
    strength = math.atanh(min(0.99, max(0.05, abs(value))))
    return int(min(MAX_CONFIRM_PAIRS, max(
        MIN_CONFIRM_PAIRS, math.ceil(2 * (((1.645 + 1.282) / strength) ** 2 + 3)),
    )))


def confirmation_params(question, finding, now=None):
    """Freeze what was found, so that later data can only pass or fail it."""
    metrics = finding.get("metrics") or {}
    params = question.get("params") or {}
    rho = engine.as_float(metrics.get("strongest_rho"))
    if rho is None or not params.get("driver") or not params.get("response"):
        return None
    driver, response = dict(params["driver"]), dict(params["response"])
    if question["analysis"] == "timed_association":
        step = engine.as_float(metrics.get("step_seconds"))
        lag = engine.as_int(metrics.get("strongest_lag_steps"))
    else:
        step = 86400.0
        lag = engine.as_int(metrics.get("strongest_lag_days"))
        if metrics.get("driver_hours"):
            driver["hours"] = metrics["driver_hours"]
    if step is None or step <= 0 or lag is None:
        return None
    return {
        "driver": driver, "response": response,
        "step_seconds": step, "lag_steps": lag, "expected_rho": rho,
        "relation": metrics.get("relation") or finding.get("claim"),
        "found_at": (now or engine.utcnow()).isoformat(),
        "required_pairs": required_pairs(rho),
        "original_question": int(question["id"]),
        # Look again after about a tenth of the wait, at least once a day.
        "min_interval_seconds": min(86400.0, step * required_pairs(rho) / 10),
    }


def open_confirmation(connection, question, finding, now=None):
    """Queue the test on later observations, once for each discovery."""
    if question.get("analysis") not in CONFIRMABLE \
            or finding.get("verdict") != engine.VERDICT_MATERIAL:
        return None
    origin = f"confirm:{question['id']}"
    if connection.execute("SELECT 1 FROM questions WHERE origin=?", (origin,)).fetchone():
        return None
    params = confirmation_params(question, finding, now)
    if params is None:
        return None
    return engine.open_question(
        connection, question["subject"],
        f"holds on new observations: {params['relation']}",
        "confirm_association", params, source=engine.SOURCE_SIGNAL,
        origin=origin, priority=60,
    )


def confirm_association(ctx):
    """Test a frozen relationship on observations made after it was found."""
    params = ctx.get("params") or {}
    found_at = engine.parse_moment(params.get("found_at"))
    if found_at is None:
        raise ValueError("a confirmation needs the time of the discovery")
    step = engine.as_float(params.get("step_seconds"))
    lag = engine.as_int(params.get("lag_steps"))
    expected = engine.as_float(params.get("expected_rho"))
    needed = engine.as_int(params.get("required_pairs"))
    if step is None or step <= 0:
        raise ValueError("a confirmation needs a finite positive step")
    if lag is None:
        raise ValueError("a confirmation needs a finite lag")
    if expected is None:
        raise ValueError("a confirmation needs a finite expected correlation")
    if needed is None or needed < 1:
        raise ValueError("a confirmation needs a positive required_pairs count")
    daily = step == 86400.0
    now = ctx.get("now") or engine.utcnow()
    today = now.date() if isinstance(now, dt.datetime) else now
    series = []
    for name in ("driver", "response"):
        spec = dict(params[name])
        source = dict(spec.get("source") or {})
        kind = str(source.get("kind") or "journal")
        # Only observations recorded after the discovery count, so the read is
        # time-filtered instead of capped by a fixed number of tail rows.
        source["not_before"] = found_at.isoformat()
        if kind == "sqlite":
            source["limit"] = None
        else:
            source.pop("max_lines", None)
            source["max_bytes"] = max(
                engine.as_int(source.get("max_bytes"), 0) or 0, CONFIRM_MAX_BYTES,
            )
        spec["source"] = source
        if daily:
            # The first whole day after the discovery is the first new day,
            # and today's still-partial day never decides the test.
            series.append({
                dt.date.fromisoformat(day).toordinal(): value
                for day, value in analyses.load_daily(ctx, spec).items()
                if found_at.date().isoformat() < day < today.isoformat()
            })
        else:
            series.append(binned(channel_points(ctx, spec, after=found_at), step,
                                 found_at.timestamp()))
    steps, left, right = aligned(changes(series[0]), changes(series[1]), lag)
    finding = analyses.base_finding(
        ctx, "confirm_association", ctx.get("claim") or "a relationship holds on new observations",
        f"Tested the relationship found on {found_at.date().isoformat()}, with its delay and "
        f"direction fixed, on the first {needed} pairs of changes observed after that.",
        min(len(steps), needed), (params["driver"].get("source") or {}),
        ["Holding on new observations does not make a relationship a cause."],
    )
    metrics = {"found_at": params["found_at"], "required_pairs": needed,
               "expected_rho": expected, "lag_steps": lag, "step_seconds": step}
    if len(steps) < needed:
        finding.update({
            "verdict": engine.VERDICT_INSUFFICIENT, "confidence": 0.2,
            "metrics": dict(metrics, new_pairs=len(steps)), "headline": {"waiting": True},
        })
        return finding
    steps, left, right = steps[:needed], left[:needed], right[:needed]
    rho = analyses.spearman(left, right)
    # One-sided: the direction was fixed when the relationship was found.
    p_value = 1.0 if rho is None or rho * expected <= 0 else \
        analyses.correlation_p_value(rho, effective_pairs(left, right, steps)) / 2
    held = p_value <= CONFIRM_ALPHA and abs(rho) >= abs(expected) / 2
    finding.update({
        "verdict": engine.VERDICT_RESOLVED if held else engine.VERDICT_NOT_MATERIAL,
        "confidence": 0.8,
        "metrics": dict(metrics, new_pairs=needed, p_value=p_value,
                        observed_rho=None if rho is None else round(rho, 4)),
        "headline": {"held": held},
    })
    return finding


def settle_original(connection, question, finding):
    """A relationship that failed on new data stops being an open finding."""
    if question.get("analysis") != "confirm_association" \
            or finding.get("verdict") != engine.VERDICT_NOT_MATERIAL:
        return
    original = engine.as_int(
        (question.get("params") or {}).get("original_question"), 0,
    ) or 0
    connection.execute(
        "UPDATE findings SET status='refuted', updated_at=? WHERE question_id=? AND status='open'",
        (engine.iso_now(), original),
    )
    engine.mark_question(connection, original, status=engine.QUESTION_CLOSED)
    connection.commit()


def notebook(connection):
    """What was asked, found, confirmed and withdrawn, as a page to read."""
    pages = {"Confirmed on new observations": [], "Found, being tested on new observations": [],
             "Did not hold": [], "Other findings": [], "Being studied": []}
    waiting = {}
    for question in engine.list_questions(connection, limit=500):
        finding = engine.current_finding_row(connection, question["id"])
        finding = engine.finding_dict(finding) if finding is not None else None
        verdict, metrics = (finding or {}).get("verdict"), (finding or {}).get("metrics") or {}
        if question["analysis"] == "confirm_association":
            relation = question["params"]["relation"]
            if verdict == engine.VERDICT_RESOLVED:
                pages["Confirmed on new observations"].append(
                    f"{relation} ({metrics['new_pairs']} new pairs, rank correlation {metrics['observed_rho']:.2f})")
            elif verdict == engine.VERDICT_NOT_MATERIAL:
                pages["Did not hold"].append(f"{relation} ({metrics['new_pairs']} new pairs)")
            else:
                pages["Found, being tested on new observations"].append(
                    f"{relation} ({metrics.get('new_pairs', 0)} of {question['params']['required_pairs']} new pairs)")
            waiting[question["params"]["original_question"]] = True
        elif question["status"] == engine.QUESTION_OPEN or verdict == engine.VERDICT_MATERIAL:
            if question["analysis"] == "coverage_gaps" and verdict != engine.VERDICT_MATERIAL:
                continue
            place = "Other findings" if verdict == engine.VERDICT_MATERIAL else "Being studied"
            pages[place].append((question["id"], question["claim"]))
    lines = ["# Research notebook", ""]
    for title, entries in pages.items():
        entries = [entry[1] if isinstance(entry, tuple) else entry for entry in entries
                   if not (isinstance(entry, tuple) and entry[0] in waiting)]
        if entries:
            lines += [f"## {title}", ""] + [f"- {entry}" for entry in entries] + [""]
    return "\n".join(lines)


def scan_running_experiments(connection, context, limits=None):
    """Pair the channels of running experiments that overlap in time."""
    limits = dict(engine.DEFAULT_BUDGET, **(limits or {}))
    deadline = limits.get("deadline_monotonic")
    deadline_value = None if deadline is None else engine.as_float(deadline)
    max_checks = engine.as_int(
        context.get("max_pair_checks") or limits.get("max_pair_checks") or 2000,
        2000,
    )
    if max_checks is None or max_checks < 0:
        max_checks = 2000

    def expired():
        if deadline is None:
            return False
        if deadline_value is None:
            return True
        return time.monotonic() >= deadline_value

    if expired():
        return []
    channels = []
    for path in analyses.journal_paths(
        context.get("journal_dirs"),
        engine.as_int(limits.get("max_files"), 12) or 12,
    ):
        records = analyses.read_journal(
            path, max_lines=engine.as_int(limits.get("max_lines"), 400) or 400,
        )
        moments = [m for m in (analyses.record_moment(r) for r in records) if m]
        if len(moments) < MIN_STEP_PAIRS or not 0 < typical_step(moments) <= MAX_STEP_SECONDS:
            continue
        source = {"kind": "journal", "path": str(path), "label": path.name}
        if analyses.effective_provenance(source, analyses.declared_provenance(context)) \
                not in analyses.OBSERVATION_KINDS:
            continue
        for key in analyses.numeric_keys(records):
            values = [value for _, value in analyses.numeric_series(records, key)]
            if len(values) < MIN_STEP_PAIRS or analyses.mad(values) <= 0:
                continue
            channels.append({
                "name": f"{path.stem}.{key}", "subject": path.stem, "source": source, "key": key,
                "label": f"{key.split('.')[-1]} in {path.stem}",
                "window": (min(moments), max(moments)),
            })
    raised = []
    budget = engine.as_int(
        context.get("max_new_pairs") or limits.get("max_new_pairs") or 2, 2,
    )
    if budget is None or budget < 0:
        budget = 0
    known = {row["fingerprint"] for row in connection.execute(
        "SELECT fingerprint FROM questions"
    )}
    checked = 0
    for index, second in enumerate(channels):
        for first in channels[:index]:
            if len(raised) >= budget or expired():
                return raised
            if min(first["window"][1], second["window"][1]) <= \
                    max(first["window"][0], second["window"][0]):
                continue
            params = {name: {key: channel[key] for key in ("source", "key", "label")}
                      for name, channel in (("driver", first), ("response", second))}
            # A growing record can show what a short one could not.
            params["min_interval_seconds"] = 3600
            claim = f"{first['label']} and {second['label']} are related"
            fingerprint = engine.question_fingerprint(
                second["subject"], "timed_association", params,
            )
            if fingerprint in known:
                continue
            if checked >= max_checks:
                return raised
            checked += 1
            question = engine.open_question(
                connection, second["subject"], claim, "timed_association", params,
                source=engine.SOURCE_SIGNAL,
                origin=f"timed:{first['name']}~{second['name']}", priority=45,
            )
            known.add(fingerprint)
            if question.get("created"):
                raised.append(question)
    return raised


ANALYSES = {"timed_association": timed_association, "confirm_association": confirm_association}
analyses.BUILTIN_ANALYSES.update(ANALYSES)
if scan_running_experiments not in analyses.BUILTIN_SCANNERS:
    analyses.BUILTIN_SCANNERS = analyses.BUILTIN_SCANNERS + (scan_running_experiments,)
