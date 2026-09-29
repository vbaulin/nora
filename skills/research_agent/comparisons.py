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
Explanations are statements about the records, not forecasts: a condition
"accounts for" a gap when substituting one side's frequency of that condition
into the other side's own outcome rates closes the gap.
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
            values[parsed] = float(value)
    return values


def readings_hours(ctx, source, time_key=None):
    """{date: distinct clock hours with a reading} from raw readings."""
    records = analyses.load_records(source, ctx.get("limits"))
    time_key = time_key or source.get("time_column")
    hours = {}
    for record in records:
        moment = analyses.record_moment(record, time_key)
        if moment is None:
            continue
        hours.setdefault(moment.date(), set()).add(moment.hour)
    return hours


def hit(value, threshold, op=">="):
    if value is None or threshold is None:
        return False
    return OPERATORS.get(op, OPERATORS[">="])(float(value), float(threshold))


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
    season on record.
    """
    params = ctx.get("params") or {}
    source = params.get("source") or {}
    key = params.get("key")
    measure = str(params.get("measure") or "mean")
    threshold = engine.as_float(params.get("threshold"))
    op = str(params.get("op") or ">=")
    minimum_coverage = float(params.get("min_coverage") or 0.8)
    history_seasons = int(params.get("history_seasons") or 3)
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
        season_start = first.replace(month=int(params.get("season_start_month") or 1), day=1)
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
    metrics["patterns"] = patterns
    minimum_history = int(params.get("min_history_seasons") or 3)
    unusual = [
        item for item in patterns
        if item["kind"] in {"above_all_earlier", "below_all_earlier"}
        and item.get("seasons", 0) >= minimum_history
    ]
    material_change = engine.as_float(params.get("material_change"))
    if unusual and (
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


# ---------------------------------------------------------------------------
# explain_difference
# ---------------------------------------------------------------------------

def resolve_side_window(kind, anchor, minimum_days):
    """Calendar window for a side, relative to the anchor day of side one.

    Early in a month there is too little of it to compare, so month-based
    windows move back to the last complete month; season windows do not.
    """
    kind = str(kind or "current_month")
    first = month_start(anchor)
    if (anchor - first).days + 1 < minimum_days and not kind.startswith(
        ("season_to_date", "last_days:")
    ):
        anchor = first - dt.timedelta(days=1)
        first = month_start(anchor)
    if kind == "current_month":
        return first, anchor
    if kind == "previous_month":
        start = previous_month(first)
        return start, month_end(start)
    if kind.startswith("same_period_previous_year"):
        years = 1
        if ":" in kind:
            years = max(1, int(kind.split(":", 1)[1] or 1))
        return shift_years(first, -years), shift_years(anchor, -years)
    if kind.startswith("last_days:"):
        days = max(1, int(kind.split(":", 1)[1] or 30))
        return anchor - dt.timedelta(days=days - 1), anchor
    if kind.startswith("season_to_date"):
        start_mm_dd = kind.split(":", 1)[1] if ":" in kind else "01-01"
        start = dt.date.fromisoformat(f"{anchor.year}-{start_mm_dd}")
        if start > anchor:
            start = shift_years(start, -1)
        return start, anchor
    raise ValueError(f"unknown window: {kind}")


def side_coverage(ctx, side, coverage, first, last, compared=None):
    """Days of the window whose underlying record is incomplete.

    ``side["coverage"]`` is either a source (read with the shared ``coverage``
    settings) or its own ``{source, mode, key, min}`` specification, for two
    sides whose records are kept differently.
    """
    declared = side.get("coverage")
    if not declared:
        return None
    if isinstance(declared, dict) and isinstance(declared.get("source"), dict):
        coverage = dict(coverage, **{k: v for k, v in declared.items() if k != "source"})
        source = declared["source"]
    else:
        source = declared
    minimum = float(coverage.get("min") or 20)
    # Only the days that entered the comparison matter; a window may start
    # before either record does.
    checked = list(compared) if compared is not None else list(days_between(first, last))
    if str(coverage.get("mode") or "column") == "readings":
        hours = readings_hours(ctx, source, coverage.get("time_key"))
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
        "expected_hours": coverage.get("expected") or 24,
        "clock_hours_on_incomplete_days": (
            [clock[0], clock[-1]] if clock else None
        ),
    }


def attribute(driver, sides, outcome_days, condition_days, window_days):
    """How much of the outcome gap one condition accounts for.

    Side two keeps its own outcome rates with and without the condition, and
    is given side one's frequency of the condition. The share of the gap this
    substitution closes is the condition's contribution. It needs no model of
    the mechanism, only the two records.
    """
    first, second = sides
    n1 = len(window_days[first])
    n2 = len(window_days[second])
    met1 = sum(1 for day in window_days[first] if day in condition_days[first])
    met2 = sum(1 for day in window_days[second] if day in condition_days[second])
    rows = {}
    for side in sides:
        days = window_days[side]
        met = [day for day in days if day in condition_days[side]]
        unmet = [day for day in days if day not in condition_days[side]]
        rows[side] = {
            "condition_days": len(met),
            "outcome_when_met": rounded(
                sum(1 for day in met if day in outcome_days[side]) / len(met), 3,
            ) if met else None,
            "outcome_when_not_met": rounded(
                sum(1 for day in unmet if day in outcome_days[side]) / len(unmet), 3,
            ) if unmet else None,
        }
    pooled_met = [(side, day) for side in sides for day in window_days[side]
                  if day in condition_days[side]]
    pooled_unmet = [(side, day) for side in sides for day in window_days[side]
                    if day not in condition_days[side]]
    pooled_met_rate = (
        sum(1 for side, day in pooled_met if day in outcome_days[side]) / len(pooled_met)
        if pooled_met else 0.0
    )
    pooled_unmet_rate = (
        sum(1 for side, day in pooled_unmet if day in outcome_days[side]) / len(pooled_unmet)
        if pooled_unmet else 0.0
    )
    outcomes_total = sum(len([d for d in window_days[s] if d in outcome_days[s]]) for s in sides)
    with_condition = sum(
        1 for side in sides for day in window_days[side]
        if day in outcome_days[side] and day in condition_days[side]
    )
    r1 = rows[second]["outcome_when_met"]
    r0 = rows[second]["outcome_when_not_met"]
    r1 = pooled_met_rate if r1 is None else r1
    r0 = pooled_unmet_rate if r0 is None else r0
    observed1 = sum(1 for day in window_days[first] if day in outcome_days[first])
    observed2 = sum(1 for day in window_days[second] if day in outcome_days[second])
    gap = observed1 / n1 - observed2 / n2 if n1 and n2 else 0.0
    substituted = met1 / n1 if n1 else 0.0
    expected2 = r1 * substituted + r0 * (1.0 - substituted)
    explained = (expected2 - observed2 / n2) / gap if gap and n2 else None
    return {
        "name": driver.get("name"),
        "label": driver.get("label") or driver.get("name"),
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
        "explained_share": rounded(max(-1.0, min(2.0, explained)), 3) if explained is not None else None,
    }


def explain_difference(ctx):
    """Two sides differ in how often an outcome occurred. Why?

    Three explanations are examined, in order. A side whose underlying record
    is incomplete can differ for no reason in the world: the gap is reported as
    an artefact, quantified against an independent recomputation when the pack
    supplies one. Otherwise each declared condition is tested for how much of
    the gap it accounts for. A gap no condition accounts for is reported as
    unexplained rather than guessed at.
    """
    params = ctx.get("params") or {}
    outcome = params.get("outcome") or {}
    sides_spec = list(params.get("sides") or [])[:2]
    drivers = list(params.get("drivers") or [])
    coverage = params.get("coverage") or {}
    minimum_days = int(params.get("min_days") or MIN_COMPARISON_DAYS)
    label = str(outcome.get("label") or outcome.get("key") or "outcome")
    finding = analyses.base_finding(
        ctx, "explain_difference",
        ctx.get("claim") or f"{label} differs between two records",
        "Outcome days compared over matched windows; record completeness checked; "
        "each declared condition tested by substituting one side's frequency of the "
        "condition into the other side's outcome rates.",
        0, (sides_spec[0].get("outcome") if sides_spec else {}) or {},
        [
            "Contributions are computed from the two records over one window; a "
            "condition that accounts for a gap is a candidate cause, not a controlled test.",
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
    window_days = {}
    outcome_days = {}
    summaries = {}
    for name, side in zip(names, sides_spec):
        first, last = resolve_side_window(side.get("window"), anchor, minimum_days)
        windows[name] = (first, last)
        days = [day for day in days_between(first, last) if day in series[name]]
        window_days[name] = days
        outcome_days[name] = {day for day in days if hit(series[name][day], threshold, op)}
        summaries[name] = {
            "label": side.get("label") or name,
            "window": side.get("window") or "current_month",
            "start": first.isoformat(),
            "end": last.isoformat(),
            "days": len(days),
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
    share1 = summaries[first_name]["share"] or 0.0
    share2 = summaries[second_name]["share"] or 0.0
    n1 = len(window_days[first_name])
    gap_days = (share1 - share2) * n1
    metrics["gap_share"] = rounded(share1 - share2, 3)
    metrics["gap_days"] = rounded(gap_days, 1)
    minimum_gap = max(
        float(params.get("min_difference_days") or 4),
        float(params.get("min_difference_share") or 0.2) * n1,
    )
    # Completeness and an independent recomputation, for every side.
    completeness = {}
    references = {}
    for name, side in zip(names, sides_spec):
        first, last = windows[name]
        check = side_coverage(ctx, side, coverage, first, last, window_days[name])
        if check is not None:
            completeness[name] = check
        if side.get("reference_outcome"):
            reference = daily_values(
                ctx, side["reference_outcome"],
                side.get("reference_key") or outcome.get("key"),
                outcome.get("time_key"), outcome.get("daily_statistic") or "max",
            )
            days = [day for day in days_between(first, last) if day in reference]
            count = sum(1 for day in days if hit(reference[day], threshold, op))
            references[name] = {
                "label": side.get("reference_label") or "independent recomputation",
                "days": len(days),
                "outcome_days": count,
                "share": rounded(count / len(days), 3) if days else None,
            }
    if completeness:
        metrics["completeness"] = completeness
    if references:
        metrics["references"] = references
    if abs(gap_days) < minimum_gap:
        metrics["cause"] = "no_material_difference"
        finding.update({"verdict": engine.VERDICT_NOT_MATERIAL, "confidence": 0.75})
        return finding
    incomplete = [
        name for name, check in completeness.items()
        if float(check.get("incomplete_share") or 0.0) >= INCOMPLETE_SHARE
    ]
    attributions = []
    for driver in drivers:
        condition = driver.get("condition") or {}
        condition_days = {}
        means = {}
        for name, side in zip(names, sides_spec):
            source = (side.get("drivers") or {}).get(driver.get("name"))
            values = daily_values(
                ctx, source, driver.get("key"), driver.get("time_key"),
                driver.get("daily_statistic") or "max",
            )
            if condition:
                condition_days[name] = {
                    day for day in window_days[name]
                    if hit(values.get(day), condition.get("value"), condition.get("op") or ">=")
                }
            present = [values[day] for day in window_days[name] if day in values]
            means[name] = rounded(sum(present) / len(present), 2) if present else None
        if condition:
            item = attribute(driver, names, outcome_days, condition_days, window_days)
        else:
            item = {"name": driver.get("name"), "label": driver.get("label") or driver.get("name"),
                    "unit": driver.get("unit"), "direction": driver.get("direction")}
        item["means"] = means
        attributions.append(item)
    attributions.sort(key=lambda item: -(item.get("explained_share") or -9))
    metrics["drivers"] = attributions
    if incomplete:
        metrics["cause"] = "incomplete_record"
        metrics["incomplete_sides"] = incomplete
    elif attributions and (attributions[0].get("explained_share") or 0) >= EXPLAINED_SHARE:
        metrics["cause"] = "conditions"
    else:
        metrics["cause"] = "unexplained"
    # A pack may offer a person choices only for some causes: a board that finds
    # its own record incomplete should say so; a small disagreement between two
    # complete computations is its own business.
    option_causes = params.get("option_causes")
    offer = option_causes is None or metrics["cause"] in set(option_causes)
    finding.update({
        "verdict": engine.VERDICT_MATERIAL,
        "confidence": 0.8 if metrics["cause"] != "unexplained" else 0.5,
        # The explanation changes the message; the numbers inside it do not.
        "headline": {"cause": metrics["cause"], "sides": names},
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
    window_days = int(params.get("window_days") or 45)
    minimum = float(params.get("min_hours") or 20)
    recent = int(params.get("exclude_recent_days") or 1)
    today = (ctx.get("now") or engine.utcnow()).date()
    last = today - dt.timedelta(days=recent)
    first = last - dt.timedelta(days=window_days - 1)
    hours = readings_hours(ctx, source, params.get("time_key"))
    season = params.get("season_months")
    days = [
        day for day in days_between(first, last)
        if not season or day.month in {int(month) for month in season}
    ]
    finding = analyses.base_finding(
        ctx, "daily_completeness",
        ctx.get("claim") or "a daily record is missing hours",
        f"Counted distinct clock hours with a reading on each of {len(days)} days.",
        len(days), source,
        ["Hours are counted in the record's own clock; a reading every hour is expected."],
        (first.isoformat(), last.isoformat()),
    )
    if not days:
        finding.update({"verdict": engine.VERDICT_INSUFFICIENT, "confidence": 0.1})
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
        best >= int(params.get("material_run_days") or 3)
        or len(incomplete) / len(days) >= float(params.get("material_share") or INCOMPLETE_SHARE)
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
