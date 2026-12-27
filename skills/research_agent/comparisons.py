"""Comparative studies: periods, sites, and the causes of a difference.

The analyses in ``analyses.py`` ask whether one series behaves oddly. These ask
what a person asks next, and what a study report is made of:

* ``period_comparison``: how does this month compare with the previous month,
  and with the same days in earlier seasons? Does a pattern persist?
* ``explain_difference``: two sides (two sites, two periods of one site, or a
  record and an independent recomputation of it) differ in how often an
  outcome occurred. Was either record incomplete? Which conditions differed,
  and how much of the gap does each of them account for?
* ``daily_completeness``: does a record that should cover every hour of every
  day actually do so?

All three are domain-neutral. A pack supplies the sources, thresholds, labels
and the conditions worth testing as causes; the engine supplies the method.

Explanations are statements about the records, not forecasts. The trusted way
to read a cause is a replay: the pack supplies the second side recomputed with
one condition taken from the first, and the share of the gap that replay closes
is that condition's contribution. An outcome that builds up over days cannot
be explained from the days on which a condition held, so the same-day
substitution is kept only for outcomes with no replay, and only when the
condition points the way it is declared to and rests on enough days.
"""

import calendar
import datetime as dt
import math

import analyses
import engine


MIN_PERIOD_DAYS = 7
MIN_COMPARISON_DAYS = 10
PERSISTENT_SHARE = 0.9
INCOMPLETE_SHARE = 0.2
EXPLAINED_SHARE = 0.5
# Against three seasons an ordinary year is the highest or the lowest of them
# half of the time. "Anomaly" needs enough seasons to know the spread, and a
# value well outside it.
MIN_ANOMALY_SEASONS = 8
ANOMALY_Z = 3.0
# A same-day rate read from fewer days than this is an anecdote.
MIN_CONDITION_DAYS = 5
# A month differs materially when the gap is at least this many days and this
# share of the month.
MIN_PERIOD_GAP_DAYS = 5
PERIOD_GAP_SHARE = 0.25
REPLAY_COVERAGE = 0.9
OPERATORS = {
    ">=": lambda value, threshold: value >= threshold,
    ">": lambda value, threshold: value > threshold,
    "<=": lambda value, threshold: value <= threshold,
    "<": lambda value, threshold: value < threshold,
}


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

def as_day(value):
    if isinstance(value, dt.date):
        return value
    try:
        return dt.date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def month_start(day):
    return day.replace(day=1)


def month_end(day):
    return day.replace(day=calendar.monthrange(day.year, day.month)[1])


def previous_month(day):
    return month_start(month_start(day) - dt.timedelta(days=1))


def shift_years(day, years):
    try:
        return day.replace(year=day.year + years)
    except ValueError:  # 29 February
        return day.replace(year=day.year + years, day=28)


def days_between(first, last):
    day = first
    while day <= last:
        yield day
        day += dt.timedelta(days=1)


def rounded(value, digits=1):
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return round(number, digits)


def _int_param(value, default, minimum=None):
    number = engine.as_int(value, default)
    if number is None:
        number = default
    if minimum is not None:
        number = max(minimum, number)
    return number


def _float_param(value, default, minimum=None, maximum=None):
    number = engine.as_float(value, default)
    if number is None:
        number = default
    if minimum is not None:
        number = max(minimum, number)
    if maximum is not None:
        number = min(maximum, number)
    return number


def daily_values(ctx, source, key, time_key=None, statistic="max"):
    """{date: value} for one column of one declared source."""
    if not source or not key:
        return {}
    records = analyses.load_records(source, ctx.get("limits"))
    time_key = time_key or source.get("time_column")
    daily = analyses.daily_series(records, key, time_key, statistic or "max")
    today = (ctx.get("now") or engine.utcnow()).date()
    values = {}
    for day, value in daily.items():
        parsed = as_day(day)
        if parsed is not None and parsed <= today and value is not None:
            number = engine.as_float(value)
            if number is not None:
                values[parsed] = number
    return values


def readings_hours(ctx, source, time_key=None, first=None, last=None,
                   report_truncated=False):
    """{date: distinct clock hours with a reading} from raw readings.

    A bounded calendar window is read through the window reader so a long
    journal or table is not silently reduced to its tail. When
    ``report_truncated`` is true the result is ``(hours, truncated)``.
    """
    source = source or {}
    time_key = time_key or source.get("time_column")
    if first is not None and last is not None:
        records, truncated = analyses.load_window_records(
            ctx, source, first, last, time_key,
        )
    else:
        records = analyses.load_records(source, ctx.get("limits"))
        truncated = False
    hours = {}
    for record in records:
        moment = analyses.record_moment(record, time_key)
        if moment is None:
            continue
        if first is not None and moment.date() < first:
            continue
        if last is not None and moment.date() > last:
            continue
        hours.setdefault(moment.date(), set()).add(moment.hour)
    return (hours, truncated) if report_truncated else hours


def hit(value, threshold, op=">="):
    if value is None or threshold is None:
        return False
    value = engine.as_float(value)
    threshold = engine.as_float(threshold)
    if value is None or threshold is None:
        return False
    return OPERATORS.get(op, OPERATORS[">="])(value, threshold)


def measure_window(values, first, last, measure, threshold=None, op=">="):
    """Summarise one window of a daily series with one named measure."""
    window = [values[day] for day in days_between(first, last) if day in values]
    calendar_days = (last - first).days + 1
    summary = {
        "start": first.isoformat(),
        "end": last.isoformat(),
        "days": len(window),
        "calendar_days": calendar_days,
        "coverage": rounded(len(window) / calendar_days, 3) if calendar_days else 0.0,
        "value": None,
        "share": None,
        "mean": rounded(sum(window) / len(window), 2) if window else None,
        "max": rounded(max(window), 2) if window else None,
    }
    if not window:
        return summary
    if measure == "days_at_or_above":
        count = sum(1 for value in window if hit(value, threshold, op))
        summary["value"] = count
        summary["share"] = rounded(count / len(window), 3)
    elif measure == "sum":
        summary["value"] = rounded(sum(window), 2)
        summary["share"] = rounded(sum(window) / len(window), 3)
    elif measure == "max":
        summary["value"] = rounded(max(window), 2)
    else:
        summary["value"] = summary["mean"]
    return summary


def comparable(summary, minimum_coverage):
    return bool(summary and summary.get("days")) and (
        float(summary.get("coverage") or 0.0) >= minimum_coverage
    )


def rate(summary):
    """A value comparable across windows of different length."""
    if summary.get("share") is not None:
        return float(summary["share"])
    return summary.get("value")


# ---------------------------------------------------------------------------
# period_comparison
# ---------------------------------------------------------------------------

def period_comparison(ctx):
    """This month against the previous month and the same days in earlier seasons.

    The current window runs from the first of the month to the latest day with
    data; earlier seasons are compared on the same calendar days, so a month in
    progress is never set against a complete one. Rates (share of days, amount
    per day) are compared, counts are reported. A pattern is named only when the
    record shows it: an indicator high on nearly every day for consecutive
    months, an outcome absent all season, or a value beyond every earlier
    season on record. Being beyond a few earlier seasons is reported as that
    fact; it is an anomaly, and material, only against enough seasons and
    well outside their spread.
    """
    params = ctx.get("params") or {}
    source = params.get("source") or {}
    key = params.get("key")
    measure = str(params.get("measure") or "mean")
    threshold = engine.as_float(params.get("threshold"))
    op = str(params.get("op") or ">=")
    minimum_coverage = _float_param(params.get("min_coverage"), 0.8)
    history_seasons = _int_param(params.get("history_seasons"), 12, 0)
    label = str(params.get("label") or key or "series")
    values = daily_values(
        ctx, source, key, params.get("time_key"), params.get("daily_statistic") or "max",
    )
    finding = analyses.base_finding(
        ctx, "period_comparison",
        ctx.get("claim") or f"how {label} this month compares with earlier periods",
        "Monthly windows of the daily series compared with the previous month and "
        "with the same calendar days in earlier seasons.",
        len(values), source,
        [
            "A comparison describes the record; it does not by itself say why periods differ.",
        ],
    )
    finding["metrics"] = {
        "label": label, "key": key, "measure": measure, "threshold": threshold, "op": op,
        "unit": params.get("unit"), "evidence_kind": params.get("evidence_kind"),
        "study": params.get("study"), "entity": params.get("entity"),
        "entity_label": params.get("entity_label"),
    }
    if not values:
        finding.update({
            "verdict": engine.VERDICT_INSUFFICIENT, "confidence": 0.1,
            "open_question": "which records would cover this series",
        })
        return finding
    anchor = max(values)
    if params.get("anchor_day"):
        anchor = min(anchor, as_day(params["anchor_day"]) or anchor)
    window = str(params.get("window") or "month")
    season = window.startswith("season_to_date")
    if season:
        # The season so far against the same span of earlier seasons.
        first, anchor = resolve_side_window(window, anchor, MIN_PERIOD_DAYS)
        month_to_date = False
    else:
        first = month_start(anchor)
        month_to_date = True
        if (anchor - first).days + 1 < MIN_PERIOD_DAYS:
            # Too early in the month to say anything about it: study the last one.
            anchor = first - dt.timedelta(days=1)
            first = month_start(anchor)
            month_to_date = anchor != month_end(anchor)
    current = measure_window(values, first, anchor, measure, threshold, op)
    if season:
        previous = {"days": 0}
        previous_first = first
    else:
        previous_first = previous_month(first)
        previous = measure_window(
            values, previous_first, month_end(previous_first), measure, threshold, op,
        )
    earlier = []
    for years in range(1, history_seasons + 1):
        summary = measure_window(
            values, shift_years(first, -years), shift_years(anchor, -years),
            measure, threshold, op,
        )
        summary["season"] = first.year - years
        if summary["days"]:
            earlier.append(summary)
    months = []
    cursor = month_start(shift_years(first, -1))
    while cursor <= first and not season:
        end = min(month_end(cursor), anchor)
        summary = measure_window(values, cursor, end, measure, threshold, op)
        if summary["days"]:
            summary["period"] = cursor.strftime("%Y-%m")
            months.append(summary)
        cursor = month_start(month_end(cursor) + dt.timedelta(days=1))
    finding["window_start"] = first.isoformat()
    finding["window_end"] = anchor.isoformat()
    finding["sample_size"] = current["days"]
    comparable_earlier = [item for item in earlier if comparable(item, minimum_coverage)]
    metrics = finding["metrics"]
    metrics.update({
        "period": first.strftime("%Y-%m"),
        "window": window,
        "month_to_date": month_to_date,
        "current": current,
        "previous": dict(previous, period=previous_first.strftime("%Y-%m")),
        "earlier_seasons": earlier,
        "months": months,
    })
    if not comparable(current, minimum_coverage) or current["days"] < MIN_PERIOD_DAYS:
        finding.update({
            "verdict": engine.VERDICT_INSUFFICIENT, "confidence": 0.2,
            "open_question": "which days of this month are missing from the record",
        })
        return finding
    current_rate = rate(current)
    if not season and comparable(previous, minimum_coverage):
        metrics["change_vs_previous"] = rounded(current_rate - rate(previous), 3)
    if comparable_earlier:
        last_year = comparable_earlier[0] if comparable_earlier[0]["season"] == first.year - 1 else None
        if last_year is not None:
            metrics["change_vs_last_year"] = rounded(current_rate - rate(last_year), 3)
        history = [rate(item) for item in comparable_earlier]
        metrics["history"] = {
            "seasons": len(history),
            "min": rounded(min(history), 3),
            "max": rounded(max(history), 3),
            "mean": rounded(sum(history) / len(history), 3),
        }
    patterns = []
    if measure == "days_at_or_above":
        streak = []
        for summary in reversed(months):
            if summary["days"] < MIN_PERIOD_DAYS or not comparable(summary, minimum_coverage):
                break
            if float(summary.get("share") or 0.0) >= PERSISTENT_SHARE:
                streak.append(summary["period"])
            else:
                break
        if len(streak) >= 2:
            patterns.append({
                "kind": "persistent_high", "months": len(streak), "since": streak[-1],
            })
        season_month = _int_param(params.get("season_start_month"), 1, 1)
        if season_month > 12:
            season_month = 1
        season_start = first.replace(month=season_month, day=1)
        if season_start > first:
            # A season that begins later in the calendar year (November to
            # February) started in the previous year when the anchor is early.
            season_start = shift_years(season_start, -1)
        season = [
            summary for summary in months
            if summary["period"] >= season_start.strftime("%Y-%m")
        ]
        if season and all(int(summary.get("value") or 0) == 0 for summary in season):
            patterns.append({"kind": "absent_this_season", "months": len(season)})
    history = metrics.get("history") or {}
    if history.get("seasons", 0) >= 1:
        if current_rate > float(history["max"]):
            patterns.append({"kind": "above_all_earlier", "seasons": history["seasons"]})
        elif current_rate < float(history["min"]):
            patterns.append({"kind": "below_all_earlier", "seasons": history["seasons"]})
    anomaly = seasonal_anomaly(
        current_rate, [rate(item) for item in comparable_earlier], measure,
        current["days"], params,
    )
    if anomaly:
        metrics["anomaly"] = anomaly
        patterns.append(dict(anomaly, kind="anomaly"))
    metrics["patterns"] = patterns
    material_change = engine.as_float(params.get("material_change"))
    if anomaly and (
        material_change is None
        or abs(current_rate - float(history.get("mean") or 0.0)) >= material_change
    ):
        finding.update({
            "verdict": engine.VERDICT_MATERIAL, "confidence": 0.7,
            "open_question": params.get("open_question")
            or f"what made {label} unlike the {history['seasons']} earlier seasons",
            "options": params.get("options") or [],
        })
        return finding
    finding.update({"verdict": engine.VERDICT_RESOLVED, "confidence": 0.8})
    return finding


def seasonal_anomaly(current, history, measure, days, params):
    """Is the current value far outside what earlier seasons showed?

    Returns ``None`` unless there are enough seasons, the value lies beyond all
    of them, and its distance from their mean is large against their spread
    (allowing for the spread itself being an estimate from few seasons).
    """
    minimum = _int_param(params.get("min_anomaly_seasons"), MIN_ANOMALY_SEASONS, 2)
    if current is None or len(history) < max(2, minimum):
        return None
    if min(history) <= current <= max(history):
        return None
    mean = sum(history) / len(history)
    variance = sum((value - mean) ** 2 for value in history) / (len(history) - 1)
    # A record that never varied gives no scale. One day's worth of a count, or
    # a twentieth of the usual level, is the least that counts as a difference.
    floor = (1.0 / days) if measure == "days_at_or_above" and days else abs(mean) * 0.05
    spread = max(math.sqrt(variance), floor, 1e-9)
    score = (current - mean) / (spread * math.sqrt(1.0 + 1.0 / len(history)))
    threshold_z = _float_param(params.get("anomaly_z"), ANOMALY_Z, 0.0)
    if abs(score) < threshold_z:
        return None
    return {
        "direction": "above" if score > 0 else "below",
        "seasons": len(history), "z": rounded(score, 2),
    }


# ---------------------------------------------------------------------------
# explain_difference
# ---------------------------------------------------------------------------

def resolve_side_window(kind, anchor, minimum_days):
    """Calendar window for a side, relative to the anchor day of side one.

    Early in a month there is too little of it to compare, so every month-based
    window (current, previous, same period last year) is resolved from the
    same effective month: the last complete one. That keeps a current-vs-
    previous comparison distinct and keeps a same-period-last-year window the
    same length as the current one. Explicit day/season windows still end at
    the original anchor.
    """
    kind = str(kind or "current_month")
    first = month_start(anchor)
    minimum = _int_param(minimum_days, MIN_COMPARISON_DAYS, 1)
    month_based = (
        kind == "current_month"
        or kind == "previous_month"
        or kind.startswith("same_period_previous_year")
    )
    effective_first = first
    effective_anchor = anchor
    if month_based and (anchor - first).days + 1 < minimum:
        effective_anchor = first - dt.timedelta(days=1)
        effective_first = month_start(effective_anchor)
    if kind == "current_month":
        return effective_first, effective_anchor
    if kind == "previous_month":
        start = previous_month(effective_first)
        return start, month_end(start)
    if kind.startswith("same_period_previous_year"):
        years = 1
        if ":" in kind:
            raw_years = engine.as_int(kind.split(":", 1)[1] or 1, 1)
            years = max(1, raw_years or 1)
        return (
            shift_years(effective_first, -years),
            shift_years(effective_anchor, -years),
        )
    if kind.startswith("last_days:"):
        raw_days = engine.as_int(kind.split(":", 1)[1] or 30, 30)
        days = max(1, raw_days or 30)
        return anchor - dt.timedelta(days=days - 1), anchor
    if kind.startswith("season_to_date"):
        start_mm_dd = kind.split(":", 1)[1] if ":" in kind else "01-01"
        try:
            start = dt.date.fromisoformat(f"{anchor.year}-{start_mm_dd}")
        except ValueError:
            raise ValueError(f"unknown window: {kind}")
        if start > anchor:
            start = shift_years(start, -1)
        return start, anchor
    raise ValueError(f"unknown window: {kind}")


def side_coverage(ctx, side, coverage, first, last, compared=None):
    """Days of the window whose underlying record is incomplete.

    ``side["coverage"]`` is either a source (read with the shared ``coverage``
    settings) or its own ``{source, mode, key, min}`` specification, for two
    sides whose records are kept differently. Every calendar day of the window
    is checked, so a day that vanished from the outcome series is still a
    missing day rather than an absent denominator.
    """
    declared = side.get("coverage")
    if not declared:
        return None
    if isinstance(declared, dict) and isinstance(declared.get("source"), dict):
        coverage = dict(coverage, **{k: v for k, v in declared.items() if k != "source"})
        source = declared["source"]
    else:
        source = declared
    minimum = _float_param(coverage.get("min"), 20.0, 0.0)
    checked = list(days_between(first, last))
    truncated = False
    if str(coverage.get("mode") or "column") == "readings":
        hours, truncated = readings_hours(
            ctx, source, coverage.get("time_key"), first, last, report_truncated=True,
        )
        if truncated:
            if hours:
                # Earlier days are unknown because the read was cut short, not
                # because the record lacked them.
                earliest = min(hours)
                checked = [day for day in checked if day >= earliest]
            else:
                checked = []
        per_day = {day: len(hours.get(day, ())) for day in checked}
        clock = sorted({hour for day in per_day for hour in hours.get(day, ())
                        if per_day[day] < minimum})
    else:
        values = daily_values(ctx, source, coverage.get("key"), coverage.get("time_key"),
                              coverage.get("daily_statistic") or "max")
        per_day = {day: values.get(day, 0.0) for day in checked}
        clock = []
    incomplete = sorted(day for day, value in per_day.items() if float(value or 0) < minimum)
    total = len(per_day)
    covered = [float(value or 0) for value in per_day.values()]
    return {
        "days": total,
        "incomplete_days": len(incomplete),
        "incomplete_share": rounded(len(incomplete) / total, 3) if total else 0.0,
        "first_incomplete": incomplete[0].isoformat() if incomplete else None,
        "last_incomplete": incomplete[-1].isoformat() if incomplete else None,
        "median_hours": rounded(sorted(covered)[len(covered) // 2], 1) if covered else None,
        "expected_hours": _float_param(coverage.get("expected"), 24.0, 0.0),
        "read_truncated": truncated,
        "clock_hours_on_incomplete_days": (
            [clock[0], clock[-1]] if clock else None
        ),
    }


def attribute(driver, sides, outcome_days, condition_days, window_days):
    """Same-day substitution: how much of the gap one condition accounts for.

    Side two keeps its own outcome rates with and without the condition and is
    given side one's frequency of it. This reads a cause correctly only when
    the outcome of a day depends on that day's condition. It is refused when
    the condition is more frequent on the side it is declared to work against,
    or when a rate would rest on fewer than ``MIN_CONDITION_DAYS`` days.
    """
    first, second = sides
    n1 = len(window_days[first])
    n2 = len(window_days[second])
    met1 = sum(1 for day in window_days[first] if day in condition_days[first])
    met2 = sum(1 for day in window_days[second] if day in condition_days[second])
    rows = {}
    strata = {}
    for side in sides:
        days = window_days[side]
        met = [day for day in days if day in condition_days[side]]
        unmet = [day for day in days if day not in condition_days[side]]
        strata[side] = (met, unmet)
        rows[side] = {
            "condition_days": len(met),
            "outcome_when_met": rounded(
                sum(1 for day in met if day in outcome_days[side]) / len(met), 3,
            ) if met else None,
            "outcome_when_not_met": rounded(
                sum(1 for day in unmet if day in outcome_days[side]) / len(unmet), 3,
            ) if unmet else None,
        }
    pooled_met = [(side, day) for side in sides for day in strata[side][0]]
    pooled_unmet = [(side, day) for side in sides for day in strata[side][1]]

    outcomes_total = sum(len([d for d in window_days[s] if d in outcome_days[s]]) for s in sides)
    with_condition = sum(
        1 for side in sides for day in window_days[side]
        if day in outcome_days[side] and day in condition_days[side]
    )
    observed1 = sum(1 for day in window_days[first] if day in outcome_days[first])
    observed2 = sum(1 for day in window_days[second] if day in outcome_days[second])
    gap = observed1 / n1 - observed2 / n2 if n1 and n2 else 0.0
    rejected = None
    rates = []
    for own, pooled in ((strata[second][0], pooled_met), (strata[second][1], pooled_unmet)):
        if len(own) >= MIN_CONDITION_DAYS:
            rates.append(sum(1 for day in own if day in outcome_days[second]) / len(own))
        elif not own and not pooled:
            # The condition never held (or always held) on either side: that
            # stratum carries no weight in the substitution below.
            rates.append(0.0)
        else:
            # The target side's rate must rest on its own days. Pooling the
            # other side's outcomes into this rate would explain the gap with
            # the other side's record, not with this condition.
            rejected = "too_few_days"
            rates.append(0.0)
    difference = (met1 / n1 - met2 / n2) if n1 and n2 else 0.0
    declared = str(driver.get("direction") or "")
    if rejected is None and gap and difference and (
        (declared == "raises" and difference * gap < 0)
        or (declared == "lowers" and difference * gap > 0)
    ):
        # More frequent on the side it is supposed to work against.
        rejected = "direction"
    explained = None
    if rejected is None and gap and n1 and n2:
        substituted = met1 / n1
        expected2 = rates[0] * substituted + rates[1] * (1.0 - substituted)
        explained = rounded(max(-1.0, min(2.0, (expected2 - observed2 / n2) / gap)), 3)
    return {
        "name": driver.get("name"),
        "label": driver.get("label") or driver.get("name"),
        "method": "same_day",
        "condition": driver.get("condition"),
        "direction": driver.get("direction"),
        "unit": driver.get("unit"),
        "sides": rows,
        "condition_share": {
            first: rounded(met1 / n1, 3) if n1 else None,
            second: rounded(met2 / n2, 3) if n2 else None,
        },
        # Share of all outcome days on which the condition held. Near one
        # means the outcome practically never occurred without it.
        "necessity": rounded(with_condition / outcomes_total, 3) if outcomes_total else None,
        "explained_share": explained,
        **({"rejected": rejected} if rejected else {}),
    }


def month_periods(first, last):
    periods = []
    cursor = first
    while cursor <= last:
        end = min(month_end(cursor), last)
        periods.append((cursor, end))
        cursor = end + dt.timedelta(days=1)
    return periods


def load_driver_evidence(ctx, drivers, names, sides_spec):
    """Read once everything the attribution of each condition needs."""
    replays = sides_spec[1].get("counterfactuals") or {}
    evidence = []
    for driver in drivers:
        name = driver.get("name")
        values = {}
        for side_name, side in zip(names, sides_spec):
            source = (side.get("drivers") or {}).get(name)
            values[side_name] = daily_values(
                ctx, source, driver.get("key"), driver.get("time_key"),
                driver.get("daily_statistic") or "max",
            ) if source else {}
        replay = None
        if replays.get(name):
            replay = daily_values(
                ctx, replays[name], driver.get("replay_key") or "value", None, "max",
            )
        evidence.append({"driver": driver, "values": values, "replay": replay})
    return evidence


def attribute_days(evidence, names, days, outcome_days, threshold, op, replay_ok):
    """Contribution of every condition to the gap over one set of days."""
    first, second = names
    n1, n2 = len(days[first]), len(days[second])
    observed = {
        name: sum(1 for day in days[name] if day in outcome_days[name]) for name in names
    }
    gap = observed[first] / n1 - observed[second] / n2 if n1 and n2 else 0.0
    items = []
    for item in evidence:
        driver = item["driver"]
        condition = driver.get("condition") or {}
        means = {}
        condition_days = {}
        for name in names:
            values = item["values"].get(name) or {}
            present = [values[day] for day in days[name] if day in values]
            means[name] = rounded(sum(present) / len(present), 2) if present else None
            if condition:
                condition_days[name] = {
                    day for day in days[name]
                    if hit(values.get(day), condition.get("value"), condition.get("op") or ">=")
                }
        entry = {
            "name": driver.get("name"), "label": driver.get("label") or driver.get("name"),
            "unit": driver.get("unit"), "direction": driver.get("direction"),
        }
        if item["replay"] is not None:
            series = item["replay"]
            covered = [day for day in days[second] if day in series]
            entry["method"] = "replay"
            if condition:
                entry["sides"] = {
                    name: {"condition_days": len(condition_days[name])} for name in names
                }
            if not replay_ok or not covered or len(covered) < REPLAY_COVERAGE * n2:
                entry.update({"explained_share": None, "rejected": "replay_unavailable"})
            else:
                replayed = sum(1 for day in covered if hit(series[day], threshold, op))
                own = sum(1 for day in covered if day in outcome_days[second])
                entry["counterfactual_days"] = replayed
                entry["explained_share"] = rounded(max(-1.0, min(2.0, (
                    (replayed - own) / len(covered)) / gap)), 3) if gap else None
        elif condition:
            entry.update(attribute(driver, names, outcome_days, condition_days, days))
        entry["means"] = means
        items.append(entry)
    items.sort(key=lambda entry: -(
        entry["explained_share"] if entry.get("explained_share") is not None else -9
    ))
    return items, observed, gap


def explained_cause(items):
    if items and (items[0].get("explained_share") or 0) >= EXPLAINED_SHARE:
        return "conditions"
    return "unexplained"


def known_event_days(ctx, spec, first, last):
    """Days, in or shortly before a window, of events known to change one side."""
    source = spec.get("source") or {}
    records = analyses.load_records(source, ctx.get("limits"))
    time_key = spec.get("time_key") or source.get("time_column")
    start = first - dt.timedelta(days=_int_param(spec.get("lookback_days"), 0, 0))
    days = set()
    for record in records:
        moment = analyses.record_moment(record, time_key)
        if moment is not None and start <= moment.date() <= last:
            days.add(moment.date())
    return sorted(days)


def explain_difference(ctx):
    """Two sides differ in how often an outcome occurred. Why?

    Explanations are examined in order. A side whose underlying record is
    incomplete can differ for no reason in the world: the gap is reported as an
    artefact. Events one side is known to include and the other not (declared
    by the pack) come next. Otherwise each declared condition is tested for how
    much of the gap it accounts for, by replay where the pack supplies one. A
    gap nothing accounts for is reported as unexplained rather than guessed at.

    With ``breakdown: "month"`` the window is also examined month by month, so
    opposite differences that cancel over a season are still found, and each
    material month carries its own causes.
    """
    params = ctx.get("params") or {}
    outcome = params.get("outcome") or {}
    sides_spec = list(params.get("sides") or [])[:2]
    drivers = list(params.get("drivers") or [])
    coverage = params.get("coverage") or {}
    minimum_days = _int_param(params.get("min_days"), MIN_COMPARISON_DAYS, 1)
    label = str(outcome.get("label") or outcome.get("key") or "outcome")
    finding = analyses.base_finding(
        ctx, "explain_difference",
        ctx.get("claim") or f"{label} differs between two records",
        "Outcome days compared over matched windows and by month; record completeness "
        "checked; each declared condition tested by replaying the second side with the "
        "first side's condition, or by same-day substitution where no replay exists.",
        0, (sides_spec[0].get("outcome") if sides_spec else {}) or {},
        [
            "A replay swaps one condition at a time; conditions that only act together "
            "can each account for the whole gap, or for none of it.",
        ],
    )
    if len(sides_spec) != 2:
        raise ValueError("explain_difference needs exactly two sides")
    names = [str(side.get("name") or f"side_{index + 1}") for index, side in enumerate(sides_spec)]
    threshold = engine.as_float(outcome.get("threshold"))
    op = str(outcome.get("op") or ">=")
    series = {}
    for name, side in zip(names, sides_spec):
        series[name] = daily_values(
            ctx, side.get("outcome"), side.get("outcome_key") or outcome.get("key"),
            outcome.get("time_key"), outcome.get("daily_statistic") or "max",
        )
    if not series[names[0]]:
        finding.update({
            "verdict": engine.VERDICT_INSUFFICIENT, "confidence": 0.1,
            "metrics": {"label": label, "reason": "first side has no data"},
        })
        return finding
    anchor = max(series[names[0]])
    if params.get("anchor_day"):
        anchor = min(anchor, as_day(params["anchor_day"]) or anchor)
    windows = {}
    shifts = {}
    for name, side in zip(names, sides_spec):
        first, last = resolve_side_window(side.get("window"), anchor, minimum_days)
        # The same span of another year: last season day for day.
        shifts[name] = _int_param(side.get("shift_years"), 0)
        if shifts[name]:
            first, last = shift_years(first, shifts[name]), shift_years(last, shifts[name])
        windows[name] = (first, last)
    present = {
        name: [day for day in days_between(*windows[name]) if day in series[name]]
        for name in names
    }
    window_days = {name: list(days) for name, days in present.items()}
    outcome_days = {
        name: {day for day in days if hit(series[name][day], threshold, op)}
        for name, days in window_days.items()
    }
    effective_first = {}
    summaries = {}
    for name, side in zip(names, sides_spec):
        first, last = windows[name]
        # Coverage is measured against the declared window, including its
        # leading days. Deriving the start from observed rows would hide a
        # missing prefix, especially in a disjoint-year season comparison.
        start = first
        calendar_days = list(days_between(start, last))
        days = present[name]
        effective_first[name] = start
        summaries[name] = {
            "label": side.get("label") or name,
            "window": side.get("window") or "current_month",
            "start": first.isoformat(),
            "end": last.isoformat(),
            "evaluated_start": start.isoformat(),
            "days": len(days),
            "calendar_days": len(calendar_days),
            "missing_days": len(calendar_days) - len(days),
            "coverage": rounded(len(days) / len(calendar_days), 3) if calendar_days else 0.0,
            "outcome_days": len(outcome_days[name]),
            "share": rounded(len(outcome_days[name]) / len(days), 3) if days else None,
        }
    first_name, second_name = names
    metrics = {
        "label": label,
        "study": params.get("study"),
        "outcome_key": outcome.get("key"),
        "threshold": threshold,
        "op": op,
        "evidence_kind": params.get("evidence_kind"),
        "comparison": params.get("comparison") or "sites",
        "sides": summaries,
    }
    finding["metrics"] = metrics
    finding["window_start"] = min(item[0] for item in windows.values()).isoformat()
    finding["window_end"] = max(item[1] for item in windows.values()).isoformat()
    finding["sample_size"] = sum(len(days) for days in window_days.values())
    if min(len(days) for days in window_days.values()) < minimum_days:
        finding.update({
            "verdict": engine.VERDICT_INSUFFICIENT, "confidence": 0.2,
            "open_question": "which days are missing from one of the two records",
        })
        return finding
    # Completeness and an independent recomputation, for every side.
    completeness = {}
    references = {}
    for name, side in zip(names, sides_spec):
        first, last = windows[name]
        check = side_coverage(
            ctx, side, coverage, effective_first[name], last,
        )
        if check is not None:
            completeness[name] = check
        if side.get("reference_outcome"):
            reference = daily_values(
                ctx, side["reference_outcome"],
                side.get("reference_key") or outcome.get("key"),
                outcome.get("time_key"), outcome.get("daily_statistic") or "max",
            )
            ref_days = [day for day in days_between(first, last) if day in reference]
            count = sum(1 for day in ref_days if hit(reference[day], threshold, op))
            observed_hits_by_day = {
                day: hit(series[name][day], threshold, op) for day in window_days[name]
            }
            observed_day_set = set(window_days[name])
            matched = [day for day in ref_days if day in observed_hits_by_day]
            matched_observed = [observed_hits_by_day[day] for day in matched]
            matched_reference = [
                hit(reference[day], threshold, op) for day in matched
            ]
            observed_hits = sum(matched_observed)
            reference_hits = sum(matched_reference)
            missed = [
                day.isoformat() for day, observed_hit, reference_hit in zip(
                    matched, matched_observed, matched_reference,
                )
                if observed_hit and not reference_hit
            ]
            extra = [
                day.isoformat() for day, observed_hit, reference_hit in zip(
                    matched, matched_observed, matched_reference,
                )
                if reference_hit and not observed_hit
            ]
            unmatched_reference = [
                day.isoformat() for day in ref_days if day not in observed_day_set
            ]
            unmatched_observed = [
                day.isoformat() for day in sorted(observed_day_set)
                if day not in reference
            ]
            reference_share = (
                rounded(reference_hits / len(matched), 3) if matched else None
            )
            observed_share = (
                rounded(observed_hits / len(matched), 3) if matched else None
            )
            consistent = (
                bool(matched)
                and observed_hits == reference_hits
                and not missed
                and not extra
                and not unmatched_reference
                and not unmatched_observed
            )
            references[name] = {
                "label": side.get("reference_label") or "independent recomputation",
                "days": len(matched),
                "outcome_days": reference_hits,
                "share": reference_share,
                "reference_days": len(ref_days),
                "reference_available_outcome_days": count,
                "matched_days": len(matched),
                "observed_outcome_days": observed_hits,
                "reference_outcome_days": reference_hits,
                "observed_share": observed_share,
                "reference_share": reference_share,
                "outcome_days_difference": observed_hits - reference_hits,
                "share_difference": (
                    rounded(observed_share - reference_share, 3)
                    if observed_share is not None and reference_share is not None else None
                ),
                "missed_days": missed,
                "extra_days": extra,
                "unmatched_reference_days": unmatched_reference,
                "unmatched_observed_days": unmatched_observed,
                "consistent": consistent,
            }
    if completeness:
        metrics["completeness"] = completeness
    if references:
        metrics["references"] = references
    minimum_coverage = _float_param(params.get("min_coverage"), 0.8)
    low_coverage = [
        name for name in names
        if float(summaries[name].get("coverage") or 0.0) < minimum_coverage
    ]
    if low_coverage:
        metrics["cause"] = "incomplete_coverage"
        metrics["low_coverage_sides"] = low_coverage
        finding.update({
            "verdict": engine.VERDICT_INSUFFICIENT, "confidence": 0.2,
            "metrics": metrics,
            "headline": {"low_coverage": low_coverage},
            "open_question": "which days are missing from one of the two records",
        })
        return finding
    share1 = summaries[first_name]["share"] or 0.0
    share2 = summaries[second_name]["share"] or 0.0
    n1 = len(window_days[first_name])
    gap_days = (share1 - share2) * n1
    metrics["gap_share"] = rounded(share1 - share2, 3)
    metrics["gap_days"] = rounded(gap_days, 1)
    minimum_gap = max(
        _float_param(params.get("min_difference_days"), 4.0, 0.0),
        _float_param(params.get("min_difference_share"), 0.2, 0.0) * n1,
    )
    # Month by month: differences of opposite sign cancel over a season.
    periods = []
    if str(params.get("breakdown") or "") == "month":
        delta = shifts[second_name] - shifts[first_name]
        minimum_period_gap = _float_param(
            params.get("min_period_difference_days"), float(MIN_PERIOD_GAP_DAYS), 0.0,
        )
        for start, end in month_periods(*windows[first_name]):
            other_start, other_end = shift_years(start, delta), shift_years(end, delta)
            days = {
                first_name: [d for d in window_days[first_name] if start <= d <= end],
                second_name: [
                    d for d in window_days[second_name] if other_start <= d <= other_end
                ],
            }
            counts = {
                name: sum(1 for day in days[name] if day in outcome_days[name]) for name in names
            }
            size1, size2 = len(days[first_name]), len(days[second_name])
            period_gap = (
                (counts[first_name] / size1 - counts[second_name] / size2) * size1
                if size1 and size2 else 0.0
            )
            periods.append({
                "period": start.strftime("%Y-%m"),
                "start": start.isoformat(), "end": end.isoformat(),
                "sides": {
                    name: {"days": len(days[name]), "outcome_days": counts[name]}
                    for name in names
                },
                "gap_days": rounded(period_gap, 1),
                "material": bool(
                    min(size1, size2) >= MIN_PERIOD_DAYS
                    and abs(period_gap) >= max(minimum_period_gap, PERIOD_GAP_SHARE * size1)
                ),
                "_days": days,
            })
    material_periods = [period for period in periods if period["material"]]
    overall_material = abs(gap_days) >= minimum_gap
    if not overall_material and not material_periods:
        for period in periods:
            period.pop("_days", None)
        if periods:
            metrics["periods"] = periods
        metrics["cause"] = "no_material_difference"
        finding.update({"verdict": engine.VERDICT_NOT_MATERIAL, "confidence": 0.75})
        return finding
    incomplete = [
        name for name, check in completeness.items()
        if float(check.get("incomplete_share") or 0.0) >= INCOMPLETE_SHARE
    ]
    # A replay is trusted only if replaying a side with its own conditions
    # gives back that side's record.
    replays = sides_spec[1].get("counterfactuals") or {}
    replay_ok = True
    if replays.get("self"):
        own = daily_values(ctx, replays["self"], "value", None, "max")
        covered = [day for day in window_days[second_name] if day in own]
        replay_ok = bool(covered) and len(covered) >= REPLAY_COVERAGE * len(
            window_days[second_name]
        ) and all(
            hit(own[day], threshold, op) == (day in outcome_days[second_name])
            for day in covered
        )
        metrics["replay_consistent"] = replay_ok
    evidence = load_driver_evidence(ctx, drivers, names, sides_spec)
    attributions = []
    if overall_material:
        attributions, _, _ = attribute_days(
            evidence, names, window_days, outcome_days, threshold, op, replay_ok,
        )
        metrics["drivers"] = attributions
    for period in periods:
        days = period.pop("_days")
        if not period["material"]:
            continue
        items, _, _ = attribute_days(
            evidence, names, days, outcome_days, threshold, op, replay_ok,
        )
        period["drivers"] = items[:3]
        period["cause"] = explained_cause(items)
    if periods:
        metrics["periods"] = periods
        metrics["material_periods"] = [
            f"{period['period']}{'+' if period['gap_days'] > 0 else '-'}"
            for period in material_periods
        ]
    known = []
    for spec in params.get("known_events") or []:
        days = known_event_days(ctx, spec, *windows[first_name])
        if days:
            known.append({
                "name": spec.get("name"), "label": spec.get("label") or spec.get("name"),
                "count": len(days), "first_day": days[0].isoformat(),
                "last_day": days[-1].isoformat(),
            })
    if known:
        metrics["known_events"] = known
    mismatched_references = [
        name for name, reference in references.items() if not reference.get("consistent")
    ]
    if incomplete:
        metrics["cause"] = "incomplete_record"
        metrics["incomplete_sides"] = incomplete
    elif known:
        metrics["cause"] = "known_events"
    elif mismatched_references:
        metrics["cause"] = "recomputation_mismatch"
        metrics["recomputation_mismatch_sides"] = mismatched_references
    elif overall_material:
        metrics["cause"] = explained_cause(attributions)
    else:
        metrics["cause"] = (
            "conditions" if any(period.get("cause") == "conditions" for period in material_periods)
            else "unexplained"
        )
    # A pack may offer a person choices only for some causes: a board that finds
    # its own record incomplete should say so; a small disagreement between two
    # complete computations is its own business.
    option_causes = params.get("option_causes")
    offer = option_causes is None or metrics["cause"] in set(option_causes)
    finding.update({
        "verdict": engine.VERDICT_MATERIAL,
        "confidence": 0.8 if metrics["cause"] != "unexplained" else 0.5,
        # The explanation changes the message; the numbers inside it do not.
        "headline": {
            "cause": metrics["cause"], "sides": names,
            "periods": metrics.get("material_periods") or [],
        },
        "open_question": params.get("open_question")
        or f"whether the difference in {label} is visible in the field",
        "options": (params.get("options") or []) if offer else [],
    })
    return finding


# ---------------------------------------------------------------------------
# daily_completeness
# ---------------------------------------------------------------------------

def daily_completeness(ctx):
    """Does a record meant to cover every hour of the day actually do so?

    A day stored while its source was still publishing it keeps only its first
    hours. Nothing downstream fails: models read the night as the whole day.
    The most recent days are excluded, because they may still be arriving.
    """
    params = ctx.get("params") or {}
    source = params.get("source") or {}
    window_days = _int_param(params.get("window_days"), 45, 1)
    minimum = _float_param(params.get("min_hours"), 20.0, 0.0)
    recent = _int_param(params.get("exclude_recent_days"), 1, 0)
    today = (ctx.get("now") or engine.utcnow()).date()
    last = today - dt.timedelta(days=recent)
    first = last - dt.timedelta(days=window_days - 1)
    season = params.get("season_months")
    if isinstance(season, (list, tuple, set)):
        season = {
            month for month in (engine.as_int(value, None) for value in season)
            if month is not None and 1 <= month <= 12
        }
    elif season in (None, ""):
        season = None
    else:
        month = engine.as_int(season, None)
        season = {month} if month is not None and 1 <= month <= 12 else None
    all_days = [
        day for day in days_between(first, last)
        if not season or day.month in season
    ]
    hours, truncated = readings_hours(
        ctx, source, params.get("time_key"), first, last, report_truncated=True,
    )
    if truncated and hours:
        # The read reached only the tail of the window. Days before the oldest
        # record we actually read are unknown, not empty.
        earliest = min(hours)
        days = [day for day in all_days if day >= earliest]
    elif truncated:
        days = []
    else:
        days = all_days
    finding = analyses.base_finding(
        ctx, "daily_completeness",
        ctx.get("claim") or "a daily record is missing hours",
        f"Counted distinct clock hours with a reading on each of {len(days)} days.",
        len(days), source,
        ["Hours are counted in the record's own clock; a reading every hour is expected."],
        (first.isoformat(), last.isoformat()),
    )
    if not days:
        finding.update({
            "verdict": engine.VERDICT_INSUFFICIENT, "confidence": 0.1,
            "metrics": {
                "days": 0, "window_days": len(all_days),
                "read_truncated": truncated,
                "reason": (
                    "the source read was truncated before the window"
                    if truncated else "no days in the window"
                ),
            },
            "headline": {"read_truncated": truncated},
        })
        return finding
    per_day = {day: len(hours.get(day, ())) for day in days}
    incomplete = [day for day in days if per_day[day] < minimum]
    run = best = 0
    run_end = best_end = None
    for day in days:
        if per_day[day] < minimum:
            run += 1
            run_end = day
            if run > best:
                best, best_end = run, run_end
        else:
            run = 0
    clock = sorted({hour for day in incomplete for hour in hours.get(day, ())})
    typical = sorted(per_day[day] for day in incomplete)
    finding["metrics"] = {
        "label": params.get("label") or analyses.source_label(source),
        "days": len(days),
        "read_truncated": truncated,
        "window_start": (days[0].isoformat() if truncated else first.isoformat()),
        "incomplete_days": len(incomplete),
        "empty_days": sum(1 for day in incomplete if per_day[day] == 0),
        "incomplete_share": rounded(len(incomplete) / len(days), 3),
        "longest_run_days": best,
        "longest_run_start": (
            (best_end - dt.timedelta(days=best - 1)).isoformat() if best_end else None
        ),
        "longest_run_end": best_end.isoformat() if best_end else None,
        "typical_hours_on_incomplete_days": typical[len(typical) // 2] if typical else None,
        "clock_hours_on_incomplete_days": [clock[0], clock[-1]] if clock else None,
        "min_hours": minimum,
    }
    material = (
        best >= _int_param(params.get("material_run_days"), 3, 1)
        or len(incomplete) / len(days) >= _float_param(
            params.get("material_share"), INCOMPLETE_SHARE, 0.0,
        )
    )
    if material:
        finding.update({
            "verdict": engine.VERDICT_MATERIAL, "confidence": 0.9,
            "headline": {"incomplete": True},
            "open_question": params.get("open_question")
            or "whether the missing hours can be recovered from the source",
            "options": params.get("options") or [],
        })
    else:
        finding.update({
            "verdict": engine.VERDICT_NOT_MATERIAL, "confidence": 0.8,
            "headline": {"incomplete": False},
        })
    return finding


ANALYSES = {
    "period_comparison": period_comparison,
    "explain_difference": explain_difference,
    "daily_completeness": daily_completeness,
}

analyses.BUILTIN_ANALYSES.update(ANALYSES)
