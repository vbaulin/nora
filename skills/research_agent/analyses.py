#!/usr/bin/env python3
"""Domain-neutral analyses and signal scanning for the nora research engine.

Every experiment nora runs leaves the same kind of trace: a JSONL journal of
timestamped records, or a table in a local database. These analyses work on
that trace and nothing else, so they apply equally to a canopy humidity series,
a microphone event count, an NPU latency benchmark, or a soil probe.

Each analysis answers one question and returns a finding with its method,
sample, verdict, limitations and options. None of them decide anything; they
report what the data can and cannot support.
"""

import datetime as dt
import json
import math
import os
import re
import sqlite3
import stat
import statistics
import subprocess
import tempfile
import time
from pathlib import Path

import engine

IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

MIN_SAMPLES = 12
NEAR_CRITERION_FRACTION = 0.95
LEVEL_SHIFT_MAD_MULTIPLE = 3.0
GAP_INTERVAL_MULTIPLE = 3.0
# When every timestamp is identical there is no interval to learn; this is the
# fallback cadence used to tell a stopped source from a fresh batch.
DEFAULT_INTERVAL_SECONDS = 3600.0
# Reading a whole evidence window is bounded by bytes, and the result says
# whether the bound was hit so callers never mistake truncation for absence.
WINDOW_MAX_BYTES = 8 * 1024 * 1024


def _finite_int(value, default, minimum=None):
    number = engine.as_int(value, default)
    if number is None:
        number = default
    if minimum is not None:
        number = max(minimum, number)
    return number


def _finite_float(value, default, minimum=None):
    number = engine.as_float(value, default)
    if number is None:
        number = default
    if minimum is not None:
        number = max(minimum, number)
    return number


# ---------------------------------------------------------------------------
# Reading evidence
# ---------------------------------------------------------------------------

def _decode_journal_lines(data, max_lines=None):
    records = []
    lines = data.decode("utf-8", "replace").splitlines()
    if max_lines is not None:
        limit = engine.as_int(max_lines, 0)
        if limit is None or limit <= 0:
            return []
        lines = lines[-limit:]
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            item = engine.json_loads(line)
        except ValueError:
            continue
        if isinstance(item, dict):
            records.append(item)
    return records


def read_journal(path, max_lines=400, max_bytes=256 * 1024):
    """Read the tail of a JSONL journal without loading the whole file."""
    lines_limit = engine.as_int(max_lines, 400)
    if lines_limit is not None and lines_limit <= 0:
        return []
    byte_limit = _finite_int(max_bytes, 256 * 1024, 0)
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - byte_limit))
            data = handle.read(byte_limit)
    except OSError:
        return []
    if size > byte_limit:
        data = data.split(b"\n", 1)[-1]
    return chronological(_decode_journal_lines(data, lines_limit))


def read_journal_window(path, not_before=None, not_after=None, max_bytes=WINDOW_MAX_BYTES,
                        time_key=None):
    """Read a bounded window of a JSONL journal.

    Returns ``(records, truncated)``. ``truncated`` is true only when the byte
    bound stopped the read before the window start; if the earliest decoded
    record reaches or precedes ``not_before``, the whole window is covered even
    though the file itself was larger than the byte bound.
    """
    byte_limit = _finite_int(max_bytes, WINDOW_MAX_BYTES, 0)
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - byte_limit))
            data = handle.read(byte_limit)
    except OSError:
        return [], False
    truncated = size > byte_limit
    if truncated:
        data = data.split(b"\n", 1)[-1]
    records = _decode_journal_lines(data)
    start = engine.parse_moment(not_before) if not_before is not None else None
    end = engine.parse_moment(not_after) if not_after is not None else None
    if truncated and start is not None:
        decoded = [
            moment for moment in (record_moment(record, time_key) for record in records)
            if moment is not None
        ]
        if decoded and min(decoded) <= start:
            truncated = False
    filtered = []
    for record in records:
        moment = record_moment(record, time_key)
        if moment is None:
            continue
        if start is not None and moment < start:
            continue
        if end is not None and moment > end:
            continue
        filtered.append(record)
    return chronological(filtered, time_key), truncated


def pluck(record, key):
    """Read a dotted key path out of a nested record."""
    current = record
    for part in str(key).split("."):
        if not isinstance(current, dict) or part not in current:
            return None
        current = current[part]
    return current


DEFAULT_TIME_KEYS = (
    "timestamp", "time", "observed_at", "occurred_at", "notified_at", "day", "date",
)


def record_moment(record, time_key=None):
    for key in ([time_key] if time_key else DEFAULT_TIME_KEYS):
        if not key:
            continue
        value = pluck(record, key)
        moment = engine.parse_moment(value) if value is not None else None
        if moment:
            return moment
    return None


def chronological(records, time_key=None):
    """Stable chronological order; records without a timestamp keep file order at the end."""
    decorated = []
    for index, record in enumerate(records):
        moment = record_moment(record, time_key)
        decorated.append((moment, index, record))
    timed = sorted(
        (item for item in decorated if item[0] is not None),
        key=lambda item: (item[0], item[1]),
    )
    untimed = [item for item in decorated if item[0] is None]
    return [item[2] for item in timed + untimed]


def _wall_moment(value):
    moment = engine.parse_moment(value)
    return moment.replace(tzinfo=None) if moment is not None else None


def read_sqlite(path, table, columns, time_column=None, limit=2000, where=None,
                where_values=(), not_after=None, not_before=None):
    """Read selected columns from a local table, with identifier validation.

    Time bounds are padded by one day in SQL and then checked on the wall
    clock, so a timestamp stored with a local offset can name a date inside
    the window while its UTC instant falls just outside it. The limit is
    applied after that check, never to rows the padding added.
    """
    names = [name for name in ([time_column] if time_column else []) + list(columns) if name]
    for name in [table] + names:
        if not IDENTIFIER.match(str(name)):
            raise ValueError(f"unsafe identifier: {name}")
    if not Path(path).exists():
        return []
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        available = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
        if not available:
            return []
        selected = [name for name in names if name in available]
        if not selected:
            return []
        query = f"SELECT {', '.join(selected)} FROM {table}"
        predicates = []
        bindings = list(where_values)
        if where:
            clauses = [item.strip() for item in re.split(r"\s+AND\s+", where, flags=re.I)]
            if not clauses or any(
                not re.fullmatch(
                    r"[A-Za-z_][A-Za-z0-9_]*\s*=\s*"
                    r"(?:\?|'[^']*'|-?\d+(?:\.\d+)?)",
                    item,
                )
                for item in clauses
            ):
                raise ValueError(f"unsafe filter: {where}")
            predicates.append(where)
        if not_before is not None:
            if not time_column or time_column not in available:
                return []
            moment = engine.parse_moment(not_before)
            lower = (moment - dt.timedelta(days=1)).isoformat() if moment else str(not_before)
            predicates.append(f"julianday({time_column}) >= julianday(?)")
            bindings.append(lower)
        if not_after is not None:
            if not time_column or time_column not in available:
                return []
            moment = engine.parse_moment(not_after)
            upper = (moment + dt.timedelta(days=1)).isoformat() if moment else str(not_after)
            predicates.append(f"julianday({time_column}) <= julianday(?)")
            bindings.append(upper)
        if predicates:
            query += " WHERE " + " AND ".join(predicates)
        has_time_bounds = not_before is not None or not_after is not None
        lower_wall = _wall_moment(not_before) if not_before is not None else None
        upper_wall = _wall_moment(not_after) if not_after is not None else None
        safe_limit = None
        if limit is not None:
            safe_limit = engine.as_int(limit, 2000)
            if safe_limit is None:
                safe_limit = 2000
            safe_limit = max(0, safe_limit)
        if safe_limit == 0:
            rows = []
        elif time_column and time_column in available:
            query += f" ORDER BY {time_column} DESC"
            if not has_time_bounds and safe_limit is not None:
                query += " LIMIT ?"
                bindings.append(safe_limit)
            cursor = connection.execute(query, bindings)
            if has_time_bounds:
                rows = []
                for row in cursor:
                    wall = _wall_moment(row[time_column])
                    if wall is None:
                        continue
                    if lower_wall is not None and wall < lower_wall:
                        continue
                    if upper_wall is not None and wall > upper_wall:
                        continue
                    rows.append(row)
                    if safe_limit is not None and len(rows) >= safe_limit:
                        break
            else:
                rows = cursor.fetchall()
            rows.reverse()
        else:
            if safe_limit is not None:
                query += " LIMIT ?"
                bindings.append(safe_limit)
            rows = connection.execute(query, bindings).fetchall()
    finally:
        connection.close()
    return [dict(row) for row in rows]


SKILL_ROOTS = (
    Path(__file__).resolve().parent.parent,
    Path("/root/.picoclaw/workspace/skills"),
    Path("/root/nano-os-agent/skills"),
)


def resolve_skill(name):
    """Find an installed skill by name. Names only: never a caller-supplied path."""
    if not IDENTIFIER.match(str(name or "").replace("-", "_")):
        raise ValueError(f"unsafe skill name: {name}")
    for root in SKILL_ROOTS:
        for candidate in (str(name), str(name).replace("-", "_")):
            runner = root / candidate / "run.sh"
            if runner.is_file():
                return runner
    return None


def run_skill(name, params=None, timeout=60):
    """Run an installed skill and return its JSON output.

    This is how research reaches work the board already knows how to do. A
    domain that has a skill for seasonal averages should not have that
    arithmetic reimplemented inside an analysis.
    """
    runner = resolve_skill(name)
    if runner is None:
        raise ValueError(f"skill not installed: {name}")
    timeout_value = _finite_float(timeout, 60.0, 0.001)
    proc = subprocess.run(
        [str(runner)],
        input=json.dumps(params or {}).encode("utf-8"),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        timeout=timeout_value, check=False,
    )
    if proc.returncode != 0:
        raise ValueError(
            f"skill {name} failed: {proc.stderr.decode('utf-8', 'replace')[:200]}"
        )
    try:
        return engine.json_loads(proc.stdout.decode("utf-8", "replace") or "{}")
    except ValueError as exc:
        raise ValueError(f"skill {name} returned no JSON: {exc}")


def read_json_files(pattern, limit=40):
    """Every JSON document matching a glob, as one record each.

    Artifacts a skill wrote over several seasons are a baseline nobody has to
    recompute.
    """
    records = []
    cap = _finite_int(limit, 40, 0)
    for path in sorted(Path().glob(pattern) if not os.path.isabs(pattern)
                       else Path(os.sep).glob(pattern.lstrip(os.sep)))[:cap]:
        try:
            loaded = engine.json_loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(loaded, dict):
            loaded.setdefault("artifact_path", str(path))
            records.append(loaded)
        elif isinstance(loaded, list):
            records.extend(item for item in loaded if isinstance(item, dict))
    return records


def load_records(source, limits=None):
    """Load records from a declared source.

    A source may name a JSONL journal, a local table, a glob of JSON
    artifacts, or an installed skill. It may also carry a `refresh` source that
    is run first, which is how a question keeps a skill's artifacts current
    before reading them.
    """
    limits = limits or {}
    source = source or {}
    deadline = limits.get("deadline_monotonic")
    deadline_value = None if deadline is None else engine.as_float(deadline)

    def remaining_timeout(requested):
        if deadline is None:
            value = engine.as_float(requested, 60.0)
            return max(0.001, value if value is not None else 60.0)
        if deadline_value is None:
            raise TimeoutError("research evidence budget exhausted")
        remaining = deadline_value - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("research evidence budget exhausted")
        value = engine.as_float(requested, 60.0)
        if value is None:
            value = 60.0
        return max(0.001, min(value, remaining))

    remaining_timeout(60)
    refresh = source.get("refresh")
    refresh_error = None
    if isinstance(refresh, dict):
        try:
            load_records(refresh, limits)
        except Exception as exc:
            remaining_timeout(60)
            refresh_error = f"{type(exc).__name__}: {exc}"[:300]
    kind = str(source.get("kind") or "journal")
    record_limit = source.get("limit") if "limit" in source else limits.get("limit")
    if record_limit is not None:
        record_limit = engine.as_int(record_limit, None)
    if kind == "skill":
        payload = run_skill(
            source.get("name"), source.get("params") or {},
            timeout=remaining_timeout(source.get("timeout") if source.get("timeout") is not None else 60),
        )
        if isinstance(payload, dict) and payload.get("status") in {"error", "failed"}:
            raise ValueError(f"evidence skill failed: {payload.get('error') or payload['status']}")
        records = pluck(payload, source["records_path"]) if source.get("records_path") else payload
        if isinstance(records, dict):
            records = [records]
        records = [item for item in (records or []) if isinstance(item, dict)]
    elif kind == "glob":
        cap = record_limit if record_limit is not None else 40
        records = read_json_files(source.get("pattern") or "", cap)
    elif kind == "journal":
        if source.get("not_before") is not None or source.get("not_after") is not None:
            records, _ = read_journal_window(
                source.get("path"),
                not_before=source.get("not_before"),
                not_after=source.get("not_after"),
                max_bytes=_finite_int(
                    source.get("max_bytes"), WINDOW_MAX_BYTES, 0,
                ),
                time_key=source.get("time_column") or source.get("time_key"),
            )
        else:
            records = read_journal(
                source.get("path"),
                max_lines=_finite_int(
                    source.get("max_lines") or limits.get("max_lines"),
                    400, 0,
                ),
                max_bytes=_finite_int(source.get("max_bytes"), 256 * 1024, 0),
            )
    elif kind == "sqlite":
        if "limit" in source and source.get("limit") is None:
            sqlite_limit = None
        else:
            sqlite_limit = _finite_int(
                source.get("limit") if source.get("limit") is not None else 2000,
                2000, 0,
            )
        records = read_sqlite(
            source.get("path"), source.get("table"), source.get("columns") or [],
            time_column=source.get("time_column"), limit=sqlite_limit,
            where=source.get("where"), where_values=source.get("where_values") or (),
            not_after=source.get("not_after"), not_before=source.get("not_before"),
        )
    elif kind == "inline":
        records = list(source.get("records") or [])
    else:
        raise ValueError(f"unsupported source kind: {kind}")
    if kind != "sqlite" and (
        source.get("not_before") is not None or source.get("not_after") is not None
    ) and kind != "journal":
        start = engine.parse_moment(source.get("not_before")) \
            if source.get("not_before") is not None else None
        end = engine.parse_moment(source.get("not_after")) \
            if source.get("not_after") is not None else None
        time_key = source.get("time_column") or source.get("time_key")
        records = [
            record for record in records
            if (moment := record_moment(record, time_key)) is not None
            and (start is None or moment >= start)
            and (end is None or moment <= end)
        ]
    records = chronological(records, source.get("time_column") or source.get("time_key"))
    if kind in {"skill", "inline"} and record_limit is not None:
        records = records[:max(0, record_limit)]
    if refresh_error:
        records = [dict(item, _research_refresh_error=refresh_error) for item in records]
    return records


def load_window_records(ctx, source, first_day, last_day, time_key=None):
    """Read records inside a calendar-day window; returns (records, truncated)."""
    source = dict(source or {})
    context = ctx or {}
    first_day = first_day if isinstance(first_day, dt.date) else dt.date.fromisoformat(str(first_day)[:10])
    last_day = last_day if isinstance(last_day, dt.date) else dt.date.fromisoformat(str(last_day)[:10])
    start = dt.datetime.combine(first_day, dt.time.min, tzinfo=dt.timezone.utc).isoformat()
    end = dt.datetime.combine(
        last_day + dt.timedelta(days=1), dt.time.min, tzinfo=dt.timezone.utc
    ).isoformat()
    refresh = source.get("refresh")
    if isinstance(refresh, dict):
        try:
            load_records(refresh, context.get("limits"))
        except Exception:
            pass
    kind = str(source.get("kind") or "journal")
    truncated = False
    column_time = time_key or source.get("time_column")
    if kind == "sqlite":
        records = read_sqlite(
            source.get("path"), source.get("table"), source.get("columns") or [],
            time_column=column_time, limit=None,
            where=source.get("where"), where_values=source.get("where_values") or (),
            not_before=start, not_after=end,
        )
    elif kind == "journal":
        records, truncated = read_journal_window(
            source.get("path"), not_before=start, not_after=end,
            max_bytes=_finite_int(source.get("max_bytes"), WINDOW_MAX_BYTES, 0),
            time_key=column_time,
        )
    elif kind == "inline":
        records = list(source.get("records") or [])
        start_moment, end_moment = engine.parse_moment(start), engine.parse_moment(end)
        records = [
            record for record in records
            if (moment := record_moment(record, column_time)) is not None
            and start_moment <= moment < end_moment
        ]
    else:
        windowed = dict(source, not_before=start, not_after=end)
        records = load_records(windowed, context.get("limits"))
    records = [
        record for record in records
        if (moment := record_moment(record, column_time)) is not None
        and moment.date() >= first_day and moment.date() <= last_day
    ]
    return records, truncated


def numeric_series(records, key, time_key=None):
    """Return [(moment_or_None, value)] for one numeric key, oldest first."""
    series = []
    for record in records:
        value = engine.as_float(pluck(record, key))
        if value is None:
            continue
        series.append((record_moment(record, time_key), value))
    timed = sorted(
        ((moment, index, value) for index, (moment, value) in enumerate(series)
         if moment is not None),
        key=lambda item: (item[0], item[1]),
    )
    untimed = [value for moment, value in series if moment is None]
    return [(moment, value) for moment, _, value in timed] + [(None, value) for value in untimed]


def source_label(source):
    return str((source or {}).get("label") or (source or {}).get("path") or "source")


def window_bounds(series):
    moments = [moment for moment, _ in series if moment]
    if not moments:
        return None, None
    return min(moments).isoformat(), max(moments).isoformat()


def median(values):
    return statistics.median(values) if values else 0.0


def mad(values):
    if not values:
        return 0.0
    centre = median(values)
    return median([abs(value - centre) for value in values])


def shift_test(values):
    """Compare the two halves of a series against their own internal spread.

    The spread has to be measured *within* each half. Taking it across the whole
    series lets a real shift inflate the very threshold meant to detect it, and
    the change disappears into its own evidence.
    """
    half = len(values) // 2
    first, second = values[:half], values[half:]
    if not first or not second:
        return None
    shift = median(second) - median(first)
    spread = max(mad(first), mad(second))
    if spread > 0:
        threshold = LEVEL_SHIFT_MAD_MULTIPLE * spread
        stable = False
    else:
        # Both halves are internally constant: any real step is a shift, but
        # keep a relative floor so float noise does not become a discovery.
        scale = max(abs(median(first)), abs(median(second)), 1e-9)
        threshold = 0.05 * scale
        stable = True
    return {
        "median_before": median(first),
        "median_after": median(second),
        "shift": shift,
        "within_half_spread": spread,
        "threshold": threshold,
        "stable_halves": stable,
        "significant": abs(shift) > threshold,
    }


def wall_test(values):
    """Is the top of this series a wall, or just the top of its range?

    A clipped channel piles up at its maximum: the top bucket holds far more
    samples than the one below it. A counter that happens to reach its highest
    value now and then has no such pile, and is not a finding.
    """
    finite = [engine.as_float(value) for value in values]
    values = [float(value) for value in finite if value is not None]
    if not values:
        return None
    top, bottom = max(values), min(values)
    if top <= bottom:
        return {"varies": False, "share": 1.0, "ratio": 0.0, "is_wall": False, "top": top}
    epsilon = (top - bottom) * 1e-3
    at_top = [value for value in values if value >= top - epsilon]
    below = [value for value in values if value < top - epsilon]
    second = max(below) if below else None
    at_second = [value for value in below if value >= second - epsilon] if below else []
    share = len(at_top) / len(values)
    ratio = len(at_top) / max(1, len(at_second))
    return {
        "varies": True,
        "top": top,
        "share": share,
        "ratio": ratio,
        "samples_at_top": len(at_top),
        "samples_at_next_level": len(at_second),
        # The pile-up ratio is what separates clipping from an ordinary maximum;
        # the share and count only keep a single stray sample from qualifying.
        "is_wall": ratio >= 3.0 and share >= 0.05 and len(at_top) >= 3,
    }


def base_finding(ctx, analysis, claim, method, series_length, source, limitations,
                 window=(None, None)):
    return {
        "subject": ctx.get("subject") or (ctx.get("question") or {}).get("subject") or "board",
        "analysis": analysis,
        "claim": claim,
        "method": method,
        "sample_size": series_length,
        "window_start": window[0],
        "window_end": window[1],
        "limitations": limitations,
        "evidence": [{"source": source_label(source)}],
        "options": [],
        "metrics": {},
    }


# ---------------------------------------------------------------------------
# Analyses
# ---------------------------------------------------------------------------

def threshold_materiality(ctx):
    """Does the uncertainty between a conservative and an upper-bound estimate
    ever cross a decision threshold, and was it resolved anyway?

    Many edge models carry two versions of the same quantity: what the evidence
    confirms, and what it could be if an unmeasured input were at its worst.
    The interesting question is never "are they different" but "did the
    difference ever change what someone would do".
    """
    params = ctx.get("params") or {}
    source = params.get("source") or {}
    records = load_records(source, ctx.get("limits"))
    lower_key = params.get("lower_key")
    upper_key = params.get("upper_key")
    threshold = engine.as_float(params.get("threshold"))
    if threshold is None or not lower_key or not upper_key:
        raise ValueError("threshold_materiality needs lower_key, upper_key and threshold")
    time_key = params.get("time_key")
    tolerance = max(0, _finite_int(params.get("coverage_tolerance"), 2))
    resolved_key = params.get("resolved_key")

    rows = []
    for record in records:
        lower = engine.as_float(pluck(record, lower_key))
        upper = engine.as_float(pluck(record, upper_key))
        if lower is None or upper is None:
            continue
        rows.append({
            "moment": record_moment(record, time_key),
            "lower": lower,
            "upper": upper,
            "resolved": bool(pluck(record, resolved_key)) if resolved_key else False,
        })
    timed = sorted(
        ((row, index) for index, row in enumerate(rows) if row["moment"] is not None),
        key=lambda item: (item[0]["moment"], item[1]),
    )
    untimed = [row for row in rows if row["moment"] is None]
    rows = [row for row, _ in timed] + untimed
    series = [(row["moment"], row["lower"]) for row in rows]
    limitations = [
        "The upper bound is a worst-case construction, not a measurement.",
        "This bounds the effect of the missing input; it does not supply it.",
    ]
    finding = base_finding(
        ctx, "threshold_materiality",
        ctx.get("claim") or "the unmeasured input changes a decision",
        f"Compared {lower_key} against {upper_key} around threshold {threshold:g} "
        f"over {len(rows)} records, then checked whether each ambiguous point was "
        f"already covered by a confirmed crossing within {tolerance} steps.",
        len(rows), source, limitations, window_bounds(series),
    )
    if len(rows) < MIN_SAMPLES:
        finding.update({
            "verdict": engine.VERDICT_INSUFFICIENT, "confidence": 0.2,
            "metrics": {"records": len(rows), "minimum": MIN_SAMPLES},
            "headline": {"records": len(rows)},
        })
        return finding

    crossing_indexes = [
        index for index, row in enumerate(rows) if row["lower"] >= threshold
    ]
    ambiguous = [
        index for index, row in enumerate(rows)
        if row["lower"] < threshold <= row["upper"]
    ]
    covered = [
        index for index in ambiguous
        if any(abs(index - other) <= tolerance for other in crossing_indexes)
    ]
    unresolved = [index for index in ambiguous if index not in covered]
    if any(row["resolved"] for row in rows):
        unresolved = [index for index in unresolved if not rows[index]["resolved"]]
    max_upper = max((rows[index]["upper"] for index in unresolved), default=0.0)
    max_lower = max((rows[index]["lower"] for index in unresolved), default=0.0)
    finding["metrics"] = {
        "records": len(rows),
        "threshold": threshold,
        "confirmed_crossings": len(crossing_indexes),
        "ambiguous_points": len(ambiguous),
        "ambiguous_covered_by_confirmed_crossing": len(covered),
        "unresolved_points": len(unresolved),
        "unresolved_at": [
            rows[index]["moment"].date().isoformat() if rows[index]["moment"] else index
            for index in unresolved[:10]
        ],
        "max_upper_bound": round(max_upper, 2),
        "max_confirmed_on_unresolved": round(max_lower, 2),
    }
    if not ambiguous:
        finding.update({
            "verdict": engine.VERDICT_NOT_MATERIAL, "confidence": 0.8,
            "headline": {"ambiguous": 0},
        })
        return finding
    if not unresolved:
        finding.update({
            "verdict": engine.VERDICT_NOT_MATERIAL, "confidence": 0.8,
            "headline": {"ambiguous": len(ambiguous), "unresolved": 0},
        })
        return finding
    finding.update({
        "verdict": engine.VERDICT_MATERIAL,
        "confidence": min(0.9, 0.4 + 0.1 * len(unresolved)),
        "headline": {"unresolved": len(unresolved)},
        "open_question": params.get("open_question")
        or f"whether {upper_key} reflects reality on the {len(unresolved)} unresolved points",
        "options": params.get("options") or [
            {"id": "observe_at_next_event", "cost": "none", "params": {}},
            {"id": "deeper_analysis", "cost": "none", "params": {}},
        ],
    })
    return finding


def ceiling_saturation(ctx):
    """Is a channel pinned at a bound, or never reaching a criterion it approaches?

    A sensor clipped at its range and a criterion that a site can never satisfy
    look identical in a report and mean opposite things. Both are worth knowing
    before anyone trusts a threshold built on that channel.
    """
    params = ctx.get("params") or {}
    source = params.get("source") or {}
    key = params.get("key")
    if not key:
        raise ValueError("ceiling_saturation needs a key")
    records = load_records(source, ctx.get("limits"))
    series = numeric_series(records, key, params.get("time_key"))
    values = [value for _, value in series]
    criterion = engine.as_float(params.get("criterion"))
    limitations = [
        "A channel that never reaches a criterion may reflect the site, the sensor, or the criterion.",
        "This analysis cannot distinguish a calibration fault from a real absence.",
    ]
    finding = base_finding(
        ctx, "ceiling_saturation",
        ctx.get("claim") or f"{key} never reaches its criterion",
        f"Reviewed {len(values)} values of {key}"
        + (f" against criterion {criterion:g}." if criterion is not None else " for a pinned upper bound."),
        len(values), source, limitations, window_bounds(series),
    )
    if len(values) < MIN_SAMPLES:
        finding.update({
            "verdict": engine.VERDICT_INSUFFICIENT, "confidence": 0.2,
            "metrics": {"samples": len(values), "minimum": MIN_SAMPLES},
            "headline": {"samples": len(values)},
        })
        return finding
    observed_max = max(values)
    if criterion is None:
        wall = wall_test(values) or {}
        finding["metrics"] = {
            "samples": len(values), "observed_max": round(observed_max, 4),
            "samples_at_top": wall.get("samples_at_top", 0),
            "samples_at_next_level": wall.get("samples_at_next_level", 0),
            "top_share": round(wall.get("share", 0.0), 3),
            "top_to_next_ratio": round(wall.get("ratio", 0.0), 2),
        }
        material = bool(wall.get("is_wall"))
        if not wall.get("varies"):
            finding["metrics"]["reason"] = (
                "the channel does not vary; this is a constant, not a range limit"
            )
        elif not material:
            finding["metrics"]["reason"] = (
                "the top value is the top of a range, not a pile-up against a limit"
            )
        finding.update({
            "verdict": engine.VERDICT_MATERIAL if material else engine.VERDICT_NOT_MATERIAL,
            "confidence": 0.6,
            "headline": {"wall": material},
            "open_question": "whether the channel is clipping at its range" if material else None,
            "options": (params.get("options") or [
                {"id": "check_source", "cost": "none", "params": {}},
                {"id": "deeper_analysis", "cost": "none", "params": {}},
            ]) if material else [],
        })
        return finding
    reached = [value for value in values if value >= criterion]
    approached = [
        value for value in values
        if criterion * NEAR_CRITERION_FRACTION <= value < criterion
    ]
    finding["metrics"] = {
        "samples": len(values),
        "criterion": criterion,
        "samples_at_or_above_criterion": len(reached),
        "samples_approaching_criterion": len(approached),
        "observed_max": round(observed_max, 4),
    }
    if reached:
        finding.update({
            "verdict": engine.VERDICT_NOT_MATERIAL, "confidence": 0.8,
            "headline": {"reached": len(reached)},
        })
        return finding
    if not approached:
        finding.update({
            "verdict": engine.VERDICT_NOT_MATERIAL, "confidence": 0.6,
            "headline": {"reached": 0, "approached": 0},
        })
        return finding
    finding.update({
        "verdict": engine.VERDICT_MATERIAL, "confidence": 0.7,
        "headline": {"reached": 0, "approached": len(approached)},
        "open_question": params.get("open_question")
        or f"whether the {criterion:g} criterion is reachable at this site at all",
        "options": params.get("options") or [
            {"id": "compare_second_source", "cost": "none", "params": {}},
            {"id": "deeper_analysis", "cost": "none", "params": {}},
        ],
    })
    return finding


def source_disagreement(ctx):
    """Do two sources that should agree actually agree?

    Used for a second station, a neighbouring board, a redundant sensor, or a
    model against a reference. Disagreement is reported as a rate and a
    magnitude, never as a claim about which source is right.
    """
    params = ctx.get("params") or {}
    primary = params.get("primary") or {}
    reference = params.get("reference") or {}
    key = params.get("key")
    reference_key = params.get("reference_key") or key
    tolerance = engine.as_float(params.get("tolerance"), 0.0)
    primary_records = load_records(primary, ctx.get("limits"))
    reference_records = load_records(reference, ctx.get("limits"))
    time_key = params.get("time_key")
    primary_name = source_label(primary)
    reference_name = source_label(reference)

    def by_day(records, value_key):
        buckets = {}
        for record in records:
            value = engine.as_float(pluck(record, value_key))
            moment = record_moment(record, time_key)
            if value is None or not moment:
                continue
            buckets.setdefault(moment.date().isoformat(), []).append(value)
        return {day: median(values) for day, values in buckets.items()}

    left = by_day(primary_records, key)
    right = by_day(reference_records, reference_key)
    shared = sorted(set(left) & set(right))
    limitations = [
        "Agreement between two sources does not make either one correct.",
        "Only overlapping periods are compared.",
    ]
    finding = base_finding(
        ctx, "source_disagreement",
        ctx.get("claim") or "two sources disagree beyond tolerance",
        f"Compared {primary_name} against {reference_name} on "
        f"{len(shared)} shared periods with tolerance {tolerance:g}.",
        len(shared), primary, limitations,
        (shared[0], shared[-1]) if shared else (None, None),
    )
    finding["evidence"] = [
        {"source": primary_name, "key": key},
        {"source": reference_name, "key": reference_key},
    ]
    if len(shared) < max(3, MIN_SAMPLES // 3):
        finding.update({
            "verdict": engine.VERDICT_INSUFFICIENT, "confidence": 0.2,
            "metrics": {"shared_periods": len(shared)},
            "headline": {"shared": len(shared)},
        })
        return finding
    differences = [left[day] - right[day] for day in shared]
    exceeding = [day for day, delta in zip(shared, differences) if abs(delta) > tolerance]
    finding["metrics"] = {
        "primary_source": primary_name,
        "reference_source": reference_name,
        "primary_key": key,
        "reference_key": reference_key,
        "unit": str(params.get("unit") or ""),
        "shared_periods": len(shared),
        "tolerance": tolerance,
        "periods_beyond_tolerance": len(exceeding),
        "median_difference": round(median(differences), 4),
        "median_absolute_difference": round(median([abs(value) for value in differences]), 4),
        "max_difference": round(max(differences, key=abs), 4),
        "max_absolute_difference": round(max(abs(value) for value in differences), 4),
        "first_beyond": exceeding[0] if exceeding else None,
    }
    share = len(exceeding) / len(shared)
    share_limit = _finite_float(params.get("disagreement_share_limit"), 0.2, 0.0)
    if share < share_limit:
        finding.update({
            "verdict": engine.VERDICT_NOT_MATERIAL, "confidence": 0.7,
            "headline": {"share": round(share, 2)},
        })
        return finding
    finding.update({
        "verdict": engine.VERDICT_MATERIAL, "confidence": 0.7,
        "headline": {"share": round(share, 2)},
        "open_question": params.get("open_question")
        or "which of the two sources reflects this site",
        "options": params.get("options") or [
            {"id": "observe_at_next_event", "cost": "none", "params": {}},
            {"id": "deeper_analysis", "cost": "none", "params": {}},
        ],
    })
    return finding


def outcome_calibration(ctx):
    """Do the board's own alerts match the outcomes that came back?

    This is how the agent audits itself. A run of negative outcomes is a result
    about the alerting threshold, and the correction it justifies is fewer
    interruptions, not a louder alarm.
    """
    params = ctx.get("params") or {}
    alerts = load_records(params.get("alerts") or {}, ctx.get("limits"))
    outcomes = load_records(params.get("outcomes") or {}, ctx.get("limits"))
    time_key = params.get("time_key")
    # Alerts and outcomes usually come from different tables, and therefore from
    # different timestamp columns.
    outcome_time_key = params.get("outcome_time_key") or time_key
    outcome_key = params.get("outcome_key") or "outcome"
    positive = {str(value).lower() for value in (params.get("positive_labels") or [])}
    negative = {str(value).lower() for value in (params.get("negative_labels") or [])}
    response_days = _finite_float(params.get("response_days"), 7.0, 0.0)

    alert_moments = sorted(
        moment for moment in (record_moment(record, time_key) for record in alerts) if moment
    )
    labelled = []
    for record in outcomes:
        moment = record_moment(record, outcome_time_key)
        label = str(pluck(record, outcome_key) or "").lower()
        if not moment or not label:
            continue
        if label in positive:
            labelled.append((moment, "positive"))
        elif label in negative:
            labelled.append((moment, "negative"))
    labelled.sort()

    used = set()
    matched = {"positive": 0, "negative": 0}
    for sent in alert_moments:
        for index, (moment, label) in enumerate(labelled):
            if index in used or moment < sent:
                continue
            if (moment - sent).days > response_days:
                continue
            used.add(index)
            matched[label] += 1
            break
    answered = matched["positive"] + matched["negative"]
    limitations = [
        "An unanswered alert counts as neither a hit nor a miss.",
        "A negative outcome calibrates this subject on that date only.",
    ]
    finding = base_finding(
        ctx, "outcome_calibration",
        ctx.get("claim") or "the alerting threshold is not earning its interruptions",
        f"Matched {len(alert_moments)} alerts against confirmed outcomes recorded "
        f"within {response_days:g} days.",
        answered, params.get("alerts") or {}, limitations,
        (
            alert_moments[0].isoformat() if alert_moments else None,
            alert_moments[-1].isoformat() if alert_moments else None,
        ),
    )
    finding["metrics"] = {
        "alerts_sent": len(alert_moments),
        "alerts_answered": answered,
        "confirmed": matched["positive"],
        "negative": matched["negative"],
        "response_days": response_days,
    }
    minimum = max(1, _finite_int(params.get("min_labels"), 4))
    if answered < minimum:
        finding.update({
            "verdict": engine.VERDICT_INSUFFICIENT, "confidence": 0.2,
            "headline": {"answered": answered},
        })
        return finding
    if matched["positive"] == 0:
        finding.update({
            "verdict": engine.VERDICT_MATERIAL,
            "confidence": min(0.9, 0.5 + 0.05 * matched["negative"]),
            "headline": {"answered": answered, "confirmed": 0},
            "open_question": params.get("open_question")
            or "how many alerts this subject should produce",
            "options": params.get("options") or [
                {"id": "raise_alert_threshold", "cost": "none", "params": {}},
                {"id": "keep_alert_threshold", "cost": "none", "params": {}},
            ],
        })
        return finding
    finding.update({
        "verdict": engine.VERDICT_NOT_MATERIAL, "confidence": 0.6,
        "headline": {"answered": answered, "confirmed": matched["positive"]},
    })
    return finding


def data_gap(ctx):
    """Did a source stop reporting, or thin out?

    Silence is the failure mode an unattended board is least likely to notice
    and most likely to misread as a quiet field.
    """
    params = ctx.get("params") or {}
    source = params.get("source") or {}
    records = load_records(source, ctx.get("limits"))
    moments = sorted(
        moment for moment in
        (record_moment(record, params.get("time_key")) for record in records)
        if moment
    )
    limitations = [
        "A gap in the journal may be a stopped sensor, a stopped task, or a cleared file.",
    ]
    finding = base_finding(
        ctx, "data_gap", ctx.get("claim") or "a source stopped reporting",
        f"Checked {len(moments)} timestamps for interval growth and a stale tail.",
        len(moments), source, limitations,
        (moments[0].isoformat(), moments[-1].isoformat()) if moments else (None, None),
    )
    if len(moments) < 3:
        finding.update({
            "verdict": engine.VERDICT_INSUFFICIENT, "confidence": 0.2,
            "metrics": {"records": len(moments)},
            "headline": {"records": len(moments)},
        })
        return finding
    intervals = [
        (later - earlier).total_seconds()
        for earlier, later in zip(moments, moments[1:])
        if (later - earlier).total_seconds() > 0
    ]
    typical = median(intervals) if intervals else 0.0
    now = ctx.get("now") or engine.utcnow()
    silence = (now - moments[-1]).total_seconds()
    configured = engine.as_float(params.get("expected_interval_seconds"))
    if configured is not None and configured > 0:
        expected = configured
    elif typical > 0:
        expected = typical
    else:
        # Identical timestamps carry no cadence; use a conservative default so
        # an old batch is still noticed as stale rather than called healthy.
        expected = DEFAULT_INTERVAL_SECONDS
    finding["metrics"] = {
        "records": len(moments),
        "typical_interval_seconds": round(typical, 1),
        "expected_interval_seconds": round(expected, 1),
        "interval_inferred": typical > 0,
        "seconds_since_last_record": round(silence, 1),
        "last_record_at": moments[-1].isoformat(),
    }
    if expected <= 0 or silence <= expected * GAP_INTERVAL_MULTIPLE:
        finding.update({
            "verdict": engine.VERDICT_NOT_MATERIAL, "confidence": 0.7,
            "headline": {"stale": False},
        })
        return finding
    finding.update({
        "verdict": engine.VERDICT_MATERIAL, "confidence": 0.8,
        "headline": {"stale": True},
        "open_question": params.get("open_question")
        or "whether the source stopped, or the experiment ended",
        "options": params.get("options") or [
            {"id": "check_source", "cost": "none", "params": {}},
        ],
    })
    return finding


def level_shift(ctx):
    """Did the level of a series change, beyond its own noise?

    Robust to outliers by construction: medians and median absolute deviation,
    so one bad frame or one dropped packet does not become a discovery.
    """
    params = ctx.get("params") or {}
    source = params.get("source") or {}
    key = params.get("key")
    if not key:
        raise ValueError("level_shift needs a key")
    records = load_records(source, ctx.get("limits"))
    series = numeric_series(records, key, params.get("time_key"))
    values = [value for _, value in series]
    limitations = [
        "A level shift is a change in the record, not an explanation for it.",
        "Concurrent changes in setup, weather or firmware are not controlled here.",
    ]
    finding = base_finding(
        ctx, "level_shift", ctx.get("claim") or f"the level of {key} changed",
        f"Compared the median of the first and second half of {len(values)} values of {key} "
        f"against {LEVEL_SHIFT_MAD_MULTIPLE:g} times the within-half median absolute deviation.",
        len(values), source, limitations, window_bounds(series),
    )
    if len(values) < MIN_SAMPLES:
        finding.update({
            "verdict": engine.VERDICT_INSUFFICIENT, "confidence": 0.2,
            "metrics": {"samples": len(values), "minimum": MIN_SAMPLES},
            "headline": {"samples": len(values)},
        })
        return finding
    test = shift_test(values)
    finding["metrics"] = {
        "samples": len(values),
        "median_before": round(test["median_before"], 4),
        "median_after": round(test["median_after"], 4),
        "shift": round(test["shift"], 4),
        "within_half_deviation": round(test["within_half_spread"], 6),
        "shift_threshold": round(test["threshold"], 6),
        "stable_halves": test["stable_halves"],
    }
    if not test["significant"]:
        finding.update({
            "verdict": engine.VERDICT_NOT_MATERIAL, "confidence": 0.6,
            "headline": {"shifted": False},
        })
        return finding
    finding.update({
        "verdict": engine.VERDICT_MATERIAL, "confidence": 0.7,
        "headline": {
            "shifted": True, "direction": "up" if test["shift"] > 0 else "down",
        },
        "open_question": params.get("open_question")
        or f"what changed around the middle of the {key} record",
        "options": params.get("options") or [
            {"id": "confirm_context_change", "cost": "none", "params": {}},
            {"id": "deeper_analysis", "cost": "none", "params": {}},
        ],
    })
    return finding


def haversine_km(first, second):
    try:
        lat1, lon1 = float(first[0]), float(first[1])
        lat2, lon2 = float(second[0]), float(second[1])
    except (TypeError, ValueError, IndexError):
        return None
    if not all(math.isfinite(value) for value in (lat1, lon1, lat2, lon2)):
        return None
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    delta_phi = math.radians(lat2 - lat1)
    delta_lambda = math.radians(lon2 - lon1)
    inner = (
        math.sin(delta_phi / 2) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(delta_lambda / 2) ** 2
    )
    return round(2 * 6371.0 * math.asin(min(1.0, math.sqrt(inner))), 3)


def neighbour_reports(ctx):
    """Do nearby reporters see something this board's own indicator does not?

    Generic over networks: peer boards on a farm, stations in an air-quality
    network, machines in a fleet. A neighbour's report is evidence about the
    neighbour. It raises the prior here; it confirms nothing here. The analysis
    says so in its limitations and asks for the one cheap local check.
    """
    params = ctx.get("params") or {}
    source = params.get("events") or {}
    origin = params.get("origin")
    records = load_records(source, ctx.get("limits"))
    window_days = _finite_float(params.get("window_days"), 14.0, 0.0)
    local_radius = _finite_float(params.get("local_radius_km"), 5.0, 0.0)
    regional_radius = _finite_float(params.get("regional_radius_km"), 15.0, 0.0)
    accepted = {
        str(value).lower() for value in (params.get("accepted_labels") or [])
    }
    label_key = params.get("label_key")
    metadata_key = params.get("metadata_key")
    now = ctx.get("now") or engine.utcnow()
    since = now - dt.timedelta(days=window_days)

    events = []
    for record in records:
        moment = record_moment(record, params.get("time_key"))
        if not moment or moment < since:
            continue
        if accepted and label_key:
            if str(pluck(record, label_key) or "").lower() not in accepted:
                continue
        metadata = {}
        if metadata_key:
            raw = pluck(record, metadata_key)
            if isinstance(raw, str):
                try:
                    metadata = json.loads(raw)
                except ValueError:
                    metadata = {}
            elif isinstance(raw, dict):
                metadata = raw
        latitude = pluck(record, "latitude")
        longitude = pluck(record, "longitude")
        if latitude is None and isinstance(metadata, dict):
            latitude = metadata.get("latitude")
            longitude = metadata.get("longitude")
        distance = haversine_km(origin, (latitude, longitude)) if origin else None
        if distance is None:
            distance = engine.as_float(pluck(record, "distance_km"), None)
        events.append({
            "day": moment.date().isoformat(),
            "reporter": str(
                pluck(record, params.get("reporter_key") or "peer_id")
                or (metadata.get("board_id") if isinstance(metadata, dict) else "")
                or "unknown"
            ),
            "distance_km": distance,
        })

    limitations = [
        "A neighbour's report is evidence about the neighbour, not about here; it raises the prior only.",
        "Distances come from reported coordinates and can be approximate.",
    ]
    finding = base_finding(
        ctx, "neighbour_reports",
        ctx.get("claim") or "nearby reporters see something this board does not",
        f"Compared {len(events)} located reports from the last {window_days:g} days "
        f"against the local indicator, using a {local_radius:g} km local radius.",
        len(events), source, limitations,
        (
            (min(item["day"] for item in events), max(item["day"] for item in events))
            if events else (None, None)
        ),
    )
    if not events:
        return None
    located = [item for item in events if item["distance_km"] is not None]
    if not located:
        finding.update({
            "verdict": engine.VERDICT_INSUFFICIENT, "confidence": 0.2,
            "metrics": {"reports": len(events), "reason": "no report carried a location"},
            "headline": {"reason": "unlocated"},
        })
        return finding
    nearest = min(item["distance_km"] for item in located)
    near = [item for item in located if item["distance_km"] <= local_radius]
    regional = [item for item in located if item["distance_km"] <= regional_radius]
    local_value = engine.as_float(params.get("local_value"))
    if local_value is None and params.get("local_source"):
        series = numeric_series(
            load_records(params["local_source"], ctx.get("limits")),
            params.get("local_key"), params.get("time_key"),
        )
        local_value = series[-1][1] if series else None
    threshold = engine.as_float(params.get("alert_threshold"))
    in_alert = (
        local_value is not None and threshold is not None and local_value >= threshold
    )
    finding["metrics"] = {
        "reports_in_window": len(events),
        "reports_located": len(located),
        "reports_within_local_radius": len(near),
        "reports_within_regional_radius": len(regional),
        "nearest_km": round(nearest, 1),
        "reporters": sorted({item["reporter"] for item in near}) or
                     sorted({item["reporter"] for item in located}),
        "first_day": min(item["day"] for item in located),
        "last_day": max(item["day"] for item in located),
        "local_value": local_value,
        "alert_threshold": threshold,
        "local_in_alert": in_alert,
        "local_radius_km": local_radius,
    }
    if not regional:
        finding.update({
            "verdict": engine.VERDICT_NOT_MATERIAL, "confidence": 0.6,
            "headline": {"reason": "outside_regional_radius"},
        })
        return finding
    if not near or in_alert:
        # Either nothing is close, or the local indicator already agrees. Both
        # are answers, and neither is worth an interruption.
        finding.update({
            "verdict": engine.VERDICT_NOT_MATERIAL, "confidence": 0.6,
            "headline": {"near": len(near), "agrees": in_alert},
        })
        return finding
    finding.update({
        "verdict": engine.VERDICT_MATERIAL, "confidence": 0.6,
        "headline": {"near": len(near), "nearest": round(nearest, 1)},
        "open_question": params.get("open_question")
        or "whether what the neighbours confirmed is already present here",
        "options": params.get("options") or [
            {"id": "targeted_inspection", "cost": "none", "params": {}},
            {"id": "share_peer_context", "cost": "none", "params": {}},
        ],
    })
    return finding


# ---------------------------------------------------------------------------
# Cross-series association
#
# The step from "run the registered analyses" to "form a hypothesis" is where
# an autonomous researcher starts inventing relationships nobody declared. That
# is exactly where one starts finding patterns in noise, so every guard here
# exists to make a negative result the easy outcome: detrending, a persistence
# requirement across halves, correction for the number of lags tried, a floor
# on sample size, and a memory of pairs already refuted.
# ---------------------------------------------------------------------------

MIN_ASSOCIATION_PAIRS = 30
DEFAULT_LAGS = (0, 1, 2, 3, 5, 7)
ASSOCIATION_ALPHA = 0.01
MIN_ABS_RHO = 0.35
# Projecting forward asks more of a relationship than describing it does.
MIN_FORECAST_RHO = 0.5
MIN_FORECAST_SAMPLES = 60


def rank(values):
    """Fractional ranks, ties averaged."""
    order = sorted(range(len(values)), key=lambda index: values[index])
    ranks = [0.0] * len(values)
    position = 0
    while position < len(order):
        stop = position
        while stop + 1 < len(order) and values[order[stop + 1]] == values[order[position]]:
            stop += 1
        shared = (position + stop) / 2.0 + 1.0
        for index in range(position, stop + 1):
            ranks[order[index]] = shared
        position = stop + 1
    return ranks


def spearman(left, right):
    """Rank correlation: no distributional assumption, robust to outliers."""
    if len(left) != len(right) or len(left) < 3:
        return None
    left_ranks, right_ranks = rank(left), rank(right)
    mean_left = sum(left_ranks) / len(left_ranks)
    mean_right = sum(right_ranks) / len(right_ranks)
    covariance = sum(
        (a - mean_left) * (b - mean_right) for a, b in zip(left_ranks, right_ranks)
    )
    spread_left = math.sqrt(sum((a - mean_left) ** 2 for a in left_ranks))
    spread_right = math.sqrt(sum((b - mean_right) ** 2 for b in right_ranks))
    if spread_left <= 0 or spread_right <= 0:
        return None
    return covariance / (spread_left * spread_right)


def correlation_p_value(rho, count):
    """Approximate two-sided Fisher tail, given an effective sample size."""
    if rho is None or count < 6:
        return 1.0
    bounded = max(-0.999999, min(0.999999, rho))
    z = math.atanh(bounded) * math.sqrt(count - 3)
    return math.erfc(abs(z) / math.sqrt(2.0))


def serial_effective_sample_size(left, right, days):
    """Conservative rank-autocorrelation penalty over at most 30 calendar lags.

    Absolute products cannot cancel positive variance inflation. The twofold
    floor also covers the dependence introduced by differencing white noise.
    This remains an approximation, not an exact test for arbitrary processes.
    """
    count = len(days)
    ordinals = [dt.date.fromisoformat(day).toordinal() for day in days]
    positions = {day: index for index, day in enumerate(ordinals)}
    centred = []
    for values in (left, right):
        ranks = rank(values)
        centre = sum(ranks) / count
        centred.append([value - centre for value in ranks])
    squares = [sum(value * value for value in values) for values in centred]
    inflation = 1.0
    for lag in range(1, min(30, count // 4) + 1):
        pairs = [(index, positions[day - lag]) for index, day in enumerate(ordinals)
                 if day - lag in positions]
        autocorrelations = [
            sum(values[i] * values[j] for i, j in pairs) / spread if spread else 0.0
            for values, spread in zip(centred, squares)
        ]
        inflation += 2.0 * abs(autocorrelations[0] * autocorrelations[1])
    return count / max(2.0, inflation)


def daily_differences(daily):
    """One-day changes only; missing dates never become longer increments."""
    changes = {}
    for day, value in daily.items():
        previous = (dt.date.fromisoformat(day) - dt.timedelta(days=1)).isoformat()
        if previous in daily:
            changes[day] = value - daily[previous]
    return changes


def difference(series):
    """First differences remove a shared trend or slow seasonal drift.

    Two series that both rise through a season correlate beautifully and mean
    nothing. Testing the day-to-day changes asks the sharper question: when the
    driver moves, does the response move afterwards?
    """
    return [later - earlier for earlier, later in zip(series, series[1:])]


def daily_window_series(records, key, time_key=None, hours=None, statistic="mean"):
    """Collapse an hourly series into one value per day for a window of hours.

    A window that wraps midnight belongs to the day it ends on, which is what
    "last night" means to the person reading the result.
    """
    buckets = {}
    try:
        start_hour, end_hour = (int(hours[0]), int(hours[1])) if hours else (0, 23)
    except (TypeError, ValueError, IndexError):
        start_hour, end_hour = 0, 23
    start_hour = max(0, min(24, start_hour))
    end_hour = max(0, min(24, end_hour))
    wraps = start_hour > end_hour
    for record in records:
        moment = record_moment(record, time_key)
        value = engine.as_float(pluck(record, key))
        if moment is None or value is None or not math.isfinite(value):
            continue
        hour = moment.hour
        inside = (hour >= start_hour or hour <= end_hour) if wraps else (
            start_hour <= hour <= end_hour
        )
        if not inside:
            continue
        day = moment.date()
        if wraps and hour >= start_hour:
            day = day + dt.timedelta(days=1)
        buckets.setdefault(day.isoformat(), []).append(value)
    reducer = {
        "mean": lambda values: sum(values) / len(values),
        "max": max,
        "min": min,
        "sum": sum,
        "median": median,
    }.get(statistic, lambda values: sum(values) / len(values))
    return {day: reducer(values) for day, values in buckets.items() if values}


def daily_series(records, key, time_key=None, statistic="mean"):
    """One value per day from records that may be hourly or already daily."""
    return daily_window_series(records, key, time_key, (0, 23), statistic)


def load_daily(ctx, spec):
    """Build a day -> value map from a declared series specification."""
    records = observed_records(ctx, spec)
    time_key = spec.get("time_key") or (spec.get("source") or {}).get("time_column")
    hours = spec.get("hours")
    statistic = spec.get("statistic") or "mean"
    if hours:
        daily = daily_window_series(
            records, spec.get("key"), time_key, tuple(hours), statistic,
        )
    else:
        daily = daily_series(records, spec.get("key"), time_key, statistic)
    today = (ctx.get("now") or engine.utcnow()).date().isoformat()
    return {day: value for day, value in daily.items() if day <= today}


OBSERVATION_KINDS = {"observed", "observation", "measured", "measurement"}
NON_OBSERVATION_KINDS = {"forecast", "predicted", "prediction", "modelled", "modeled",
                         "simulated", "simulation", "projection"}
PROVENANCE_COLUMNS = ("provenance", "evidence_kind", "source", "is_forecast", "is_prediction")


def source_provenance(source):
    explicit = source.get("provenance") or source.get("evidence_kind")
    if explicit:
        return str(explicit).lower()
    tokens = set(re.split(r"[^a-z]+", str(source.get("table") or "").lower()))
    if tokens & {"forecast", "forecasts", "projection", "projections"}:
        return "forecast"
    if tokens & {"prediction", "predictions", "simulation", "simulations"}:
        return "modelled"
    return "observed"


def observed_records(ctx, spec):
    """Read eligible observations, retaining row-level provenance for filtering."""
    source = dict(spec.get("source") or {})
    if source_provenance(source) not in OBSERVATION_KINDS:
        return []
    now = ctx.get("now") or engine.utcnow()
    if now.tzinfo is None:
        now = now.replace(tzinfo=dt.timezone.utc)
    time_key = spec.get("time_key") or source.get("time_column")
    if time_key:
        source["time_column"] = time_key
    if source.get("kind") == "sqlite":
        source["columns"] = list(dict.fromkeys(
            list(source.get("columns") or []) + list(PROVENANCE_COLUMNS)
        ))
        if time_key:
            existing = engine.parse_moment(source.get("not_after"))
            source["not_after"] = min(now, existing).isoformat() if existing else now.isoformat()
    records = []
    for record in load_records(source, ctx.get("limits")):
        moment = record_moment(record, time_key)
        if moment is None or moment > now or record.get("_research_refresh_error"):
            continue
        kind = record.get("provenance") or record.get("evidence_kind")
        if kind and str(kind).lower() not in OBSERVATION_KINDS:
            continue
        if str(record.get("source") or "").lower() in NON_OBSERVATION_KINDS:
            continue
        if any(str(record.get(key)).lower() in {"true", "1", "1.0", "yes"}
               for key in ("is_forecast", "is_prediction")):
            continue
        records.append(record)
    return records


def inferred_clock_windows(records, time_key=None):
    """Generate generic cyclic windows when a source has subdaily coverage.

    The windows are derived from temporal resolution only. They are not named
    day, night, shift, irrigation period, or any other domain interpretation.
    That interpretation belongs to a surviving result, after testing.
    """
    hours = sorted({
        moment.hour for moment in (record_moment(record, time_key) for record in records)
        if moment is not None
    })
    if len(hours) < 4:
        return []
    coverage = len(hours)
    widths = sorted({max(3, round(coverage / 4)), max(6, round(coverage / 2))})
    windows = []
    for width in widths:
        width = min(12, int(width))
        step = max(1, width // 2)
        for start in range(0, 24, step):
            end = (start + width - 1) % 24
            item = (start, end)
            if item not in windows:
                windows.append(item)
    return windows


def load_daily_variants(ctx, spec, adaptive=True):
    """Return labelled daily reductions, optionally discovering clock windows."""
    records = observed_records(ctx, spec)
    time_key = spec.get("time_key") or (spec.get("source") or {}).get("time_column")
    statistic = spec.get("statistic") or "mean"
    base_label = series_label(spec)
    today = (ctx.get("now") or engine.utcnow()).date().isoformat()

    def reduce_window(hours):
        daily = daily_window_series(records, spec.get("key"), time_key, hours, statistic)
        return {day: value for day, value in daily.items() if day <= today}

    variants = [{
        "daily": reduce_window((0, 23)),
        "label": base_label,
        "hours": None,
    }]
    if not adaptive or not spec.get("discover_time_windows") or spec.get("hours"):
        if spec.get("hours"):
            hours = tuple(spec["hours"])
            return [{
                "daily": reduce_window(hours),
                "label": base_label,
                "hours": list(hours),
            }]
        return variants
    for start, end in inferred_clock_windows(records, time_key):
        daily = reduce_window((start, end))
        if daily:
            variants.append({
                "daily": daily,
                "label": f"{start:02d}:00-{end:02d}:59 {base_label}",
                "hours": [start, end],
            })
    return variants


def series_label(spec):
    base = spec.get("label") or spec.get("key") or "series"
    window = spec.get("window_label")
    if window and window.lower() not in base.lower():
        return f"{window} {base}"
    return base


def lagged_association(ctx):
    """Does one series move before another, by a fixed number of days?

    This is the engine's hypothesis test rather than another fixed rule: any
    two daily series can be paired, and the honest answer is usually no.

    It reports precedence, never causation. A driver that leads a response by
    three days may share a cause with it, may be a proxy for it, or may be a
    coincidence that survived the guards.
    """
    params = ctx.get("params") or {}
    driver_spec = params.get("driver") or {}
    response_spec = params.get("response") or {}
    raw_lags = params.get("lags") or DEFAULT_LAGS
    if not isinstance(raw_lags, (list, tuple)):
        raise ValueError("association lags must be a list of nonnegative integers")
    lags = []
    for value in raw_lags:
        lag = engine.as_int(value, None)
        if lag is None or lag < 0 or lag > 365:
            raise ValueError(
                "association needs at most 32 nonnegative lags, each at most 365 days"
            )
        if lag not in lags:
            lags.append(lag)
    if len(lags) > 32:
        raise ValueError("association needs at most 32 nonnegative lags, each at most 365 days")
    minimum = max(1, _finite_int(params.get("min_pairs"), MIN_ASSOCIATION_PAIRS))
    alpha = _finite_float(params.get("alpha"), ASSOCIATION_ALPHA)
    if alpha <= 0:
        alpha = ASSOCIATION_ALPHA
    min_rho = _finite_float(params.get("min_abs_rho"), MIN_ABS_RHO, 0.0)

    limitations = [
        "Precedence is not causation: a leading series may share a cause with the response, or proxy for it.",
        "Each change requires consecutive calendar dates in its own series before lag alignment.",
        "One-day differences remove a shared linear trend, but not every seasonal or common driver.",
        "Candidate clock windows and lags were generated without domain labels and corrected jointly.",
        "Significance uses a conservative serial-dependence-adjusted effective sample size, not an exact null test.",
        "Only available observations are tested; forecast and modelled evidence need separate evaluation.",
    ]
    driver_variants = load_daily_variants(ctx, driver_spec, adaptive=True)
    # Direction is tested twice by the pair scanner. In one direction only the
    # putative driver receives adaptive windows, preventing a Cartesian search
    # over two clocks while still allowing either channel to lead.
    response_variants = load_daily_variants(ctx, response_spec, adaptive=False)
    driver_daily = max((item["daily"] for item in driver_variants), key=len, default={})
    response_daily = max((item["daily"] for item in response_variants), key=len, default={})
    finding = base_finding(
        ctx, "lagged_association",
        ctx.get("claim") or "one series precedes another",
        f"Tested whether {series_label(driver_spec)} precedes {series_label(response_spec)} "
        f"at lags {lags} days, on first differences, requiring the same direction in both "
        f"halves of the record.",
        0, driver_spec.get("source") or {}, limitations,
    )

    missing = [
        series_label(spec) for spec, daily in
        ((driver_spec, driver_daily), (response_spec, response_daily))
        if len(daily) < minimum
    ]
    if missing:
        finding.update({
            "verdict": engine.VERDICT_INSUFFICIENT,
            "confidence": 0.2,
            "sample_size": min(len(driver_daily), len(response_daily)),
            "metrics": {
                "driver_days": len(driver_daily),
                "response_days": len(response_daily),
                "minimum_days": minimum,
                "missing_measurement": missing,
            },
            "headline": {"missing": missing},
            "options": params.get("missing_options") or [],
            "open_question": params.get("missing_question"),
        })
        return finding

    results = []
    for driver_variant in driver_variants:
        for response_variant in response_variants:
            driver_daily = daily_differences(driver_variant["daily"])
            response_daily = daily_differences(response_variant["daily"])
            for lag in lags:
                days = sorted(set(response_daily) & {
                    (dt.date.fromisoformat(day) + dt.timedelta(days=lag)).isoformat()
                    for day in driver_daily
                })
                pairs = []
                for day in days:
                    driver_day = (
                        dt.date.fromisoformat(day) - dt.timedelta(days=lag)
                    ).isoformat()
                    if driver_day in driver_daily:
                        pairs.append((driver_daily[driver_day], response_daily[day]))
                if len(pairs) < minimum:
                    continue
                driver_values = [pair[0] for pair in pairs]
                response_values = [pair[1] for pair in pairs]
                rho = spearman(driver_values, response_values)
                if rho is None:
                    continue
                half = len(driver_values) // 2
                first = spearman(driver_values[:half], response_values[:half])
                second = spearman(driver_values[half:], response_values[half:])
                persistent = (
                    first is not None and second is not None
                    and (first > 0) == (second > 0) == (rho > 0)
                )
                effective = serial_effective_sample_size(driver_values, response_values, days)
                results.append({
                    "lag_days": lag,
                    "pairs": len(driver_values),
                    "rho": rho,
                    "p_value": correlation_p_value(rho, effective),
                    "effective_pairs": effective,
                    "first_half_rho": round(first, 3) if first is not None else None,
                    "second_half_rho": round(second, 3) if second is not None else None,
                    "persistent": persistent,
                    "driver": driver_variant["label"],
                    "driver_hours": driver_variant["hours"],
                    "response": response_variant["label"],
                    "response_hours": response_variant["hours"],
                })

    if not results:
        finding.update({
            "verdict": engine.VERDICT_INSUFFICIENT, "confidence": 0.2,
            "sample_size": 0,
            "metrics": {"reason": "no lag had enough overlapping days", "minimum_days": minimum},
            "headline": {"reason": "no_overlap"},
        })
        return finding

    comparisons = len(driver_variants) * len(response_variants) * len(lags)
    corrected = alpha / max(1, comparisons)
    surviving = [
        item for item in results
        if item["p_value"] <= corrected
        and abs(item["rho"]) >= min_rho
        and item["persistent"]
    ]
    best = max(surviving or results, key=lambda item: abs(item["rho"]))
    finding["sample_size"] = best["pairs"]
    finding["metrics"] = {
        "driver": best["driver"],
        "response": best["response"],
        "driver_hours": best["driver_hours"],
        "response_hours": best["response_hours"],
        "lags_tested": lags,
        "comparisons_tested": comparisons,
        "comparisons_evaluable": len(results),
        "corrected_alpha": corrected,
        "significance_method": "fisher_effective_n_absolute_rank_acf_30d_floor2",
        "minimum_abs_rho": min_rho,
        "by_lag": results,
        "strongest_lag_days": best["lag_days"],
        "strongest_rho": best["rho"],
        "surviving_lags": [item["lag_days"] for item in surviving],
    }
    if not surviving:
        finding.update({
            "verdict": engine.VERDICT_NOT_MATERIAL, "confidence": 0.7,
            "headline": {"surviving": 0},
        })
        return finding
    leading = max(surviving, key=lambda item: abs(item["rho"]))
    finding.update({
        "verdict": engine.VERDICT_MATERIAL,
        "confidence": min(0.8, 0.4 + 0.1 * len(surviving)),
        "headline": {
            "lag": leading["lag_days"],
            "direction": "up" if leading["rho"] > 0 else "down",
            "driver": leading["driver"],
            "response": leading["response"],
        },
        "open_question": params.get("open_question") or (
            f"whether {leading['driver']} is acting on "
            f"{leading['response']} {leading['lag_days']} days later, or both "
            "follow something else"
        ),
        "options": params.get("options") or [
            # A pattern found in the record that produced it has been described,
            # not confirmed. The cheapest honest next step is to say so and
            # offer to test it prospectively.
            {"id": "run_measurement_task", "cost": "none", "params": {}},
            # And once it holds, it can be pointed forwards.
            {"id": "forecast_from_relationship", "cost": "none", "params": {}},
            {"id": "deeper_analysis", "cost": "none", "params": {}},
        ],
    })
    return finding


def percentile(values, fraction):
    ordered = sorted(values)
    if not ordered:
        return None
    fraction = engine.as_float(fraction, 0.5)
    if fraction is None:
        fraction = 0.5
    fraction = max(0.0, min(1.0, fraction))
    position = max(0, min(len(ordered) - 1, int(round(fraction * (len(ordered) - 1)))))
    return ordered[position]


def relationship_forecast(ctx):
    """Say what is likely next, and why, from a relationship confirmed here.

    This is the step from understanding to anticipation. It never predicts from
    a bare correlation: the question carries the evidence of the relationship a
    person already confirmed — its lag, its strength, its sample — and the
    forecast repeats that evidence as its own reason.

    What it emits is a projection of one series from another, on this board's
    own record. It is not a measurement of the thing being predicted, and it is
    never a treatment instruction.
    """
    params = ctx.get("params") or {}
    driver_spec = params.get("driver") or {}
    lag = engine.as_int(params.get("lag_days"), 0) or 0
    evidence = params.get("relationship") or {}
    # A driver crosses its own 80th percentile on one day in five, so at that
    # level a warning fires most weeks and means nothing. Unusually high for
    # this site is what justifies interrupting somebody.
    high_fraction = engine.as_float(params.get("high_percentile"), 0.95)
    if high_fraction is None:
        high_fraction = 0.95
    high_fraction = max(0.0, min(1.0, high_fraction))
    lookback = max(0, _finite_int(params.get("lookback_days"), 3))
    # A warning that arrives on the day it predicts is not a warning.
    min_lead_days = _finite_int(params.get("min_lead_days"), 1)
    now = ctx.get("now") or engine.utcnow()
    today = now.date()

    daily = load_daily(ctx, driver_spec)
    days = sorted(daily)
    limitations = [
        "A projection from a relationship observed here, not a measurement of what is predicted.",
        "The relationship is precedence, not causation: both series may follow something else.",
        "It holds only while the conditions that produced the relationship still hold.",
    ]
    finding = base_finding(
        ctx, "relationship_forecast",
        ctx.get("claim") or "a confirmed relationship points at what comes next",
        f"Checked the last {lookback} days of {series_label(driver_spec)} against its own "
        f"{int(high_fraction * 100)}th percentile, and projected {lag} days forward using the "
        "relationship confirmed for this subject.",
        len(days), driver_spec.get("source") or {}, limitations,
        (days[0], days[-1]) if days else (None, None),
    )
    if len(days) < MIN_ASSOCIATION_PAIRS:
        finding.update({
            "verdict": engine.VERDICT_INSUFFICIENT, "confidence": 0.2,
            "metrics": {"days": len(days), "minimum": MIN_ASSOCIATION_PAIRS},
            "headline": {"days": len(days)},
        })
        return finding

    # Whether there is a basis to project from at all. A weak or thin
    # relationship is still worth understanding, and understanding is a
    # legitimate place to stop: the board keeps relating the two facts and
    # says nothing about the future.
    reported_rho = engine.as_float(evidence.get("rho"))
    strength = abs(reported_rho or 0.0)
    samples = max(0, engine.as_int(evidence.get("samples"), 0) or 0)
    min_strength = _finite_float(
        params.get("min_forecast_rho"), MIN_FORECAST_RHO, 0.0,
    )
    min_samples = max(0, _finite_int(
        params.get("min_forecast_samples"), MIN_FORECAST_SAMPLES,
    ))
    if strength < min_strength or samples < min_samples:
        finding.update({
            "verdict": engine.VERDICT_NOT_MATERIAL,
            "confidence": 0.5,
            "metrics": {
                "relationship_rho": reported_rho,
                "relationship_samples": samples,
                "minimum_rho": min_strength,
                "minimum_samples": min_samples,
                "reason": (
                    "the relationship is not strong enough or not observed on enough "
                    "days to project from; it stays an association, not a forecast"
                ),
            },
            "headline": {"unfounded": True},
        })
        return finding

    threshold = percentile(list(daily.values()), high_fraction)
    recent = [
        day for day in days
        if (today - dt.date.fromisoformat(day)).days <= lookback
        and (today - dt.date.fromisoformat(day)).days >= 0
    ]
    crossings = [day for day in recent if daily[day] >= threshold]
    finding["metrics"] = {
        "driver": series_label(driver_spec),
        "response": evidence.get("response"),
        "lag_days": lag,
        "high_threshold": round(threshold, 3) if threshold is not None else None,
        "high_percentile": high_fraction,
        "recent_days_checked": len(recent),
        "recent_crossings": crossings,
        "relationship_rho": reported_rho,
        "relationship_samples": samples,
        "confirmed_by_finding": engine.as_int(evidence.get("finding_id"), None),
    }
    if not crossings:
        finding.update({
            "verdict": engine.VERDICT_NOT_MATERIAL, "confidence": 0.7,
            "headline": {"crossing": None},
        })
        return finding

    crossed_on = max(crossings)
    predicted_day = (dt.date.fromisoformat(crossed_on) + dt.timedelta(days=lag)).isoformat()
    days_ahead = (dt.date.fromisoformat(predicted_day) - today).days
    if days_ahead < min_lead_days:
        # The crossing is real, but the day it points at has arrived or passed.
        # Reporting it now would be news about the past dressed as a warning.
        finding["metrics"].update({
            "crossed_on": crossed_on,
            "predicted_day": predicted_day,
            "days_ahead": days_ahead,
            "minimum_lead_days": min_lead_days,
        })
        finding.update({
            "verdict": engine.VERDICT_NOT_MATERIAL, "confidence": 0.6,
            "headline": {"predicted_day": predicted_day, "too_late": True},
        })
        return finding
    finding["metrics"].update({
        "crossed_on": crossed_on,
        "driver_value": round(daily[crossed_on], 3),
        "predicted_day": predicted_day,
        "days_ahead": days_ahead,
    })
    finding.update({
        "verdict": engine.VERDICT_MATERIAL,
        "confidence": min(0.75, abs(reported_rho)) if reported_rho is not None else 0.5,
        # One message per predicted day: the same crossing never re-reports.
        "headline": {"predicted_day": predicted_day},
        "open_question": params.get("open_question") or (
            f"whether {evidence.get('response') or 'the response'} actually rises around "
            f"{predicted_day}, which only a look at the field can settle"
        ),
        "options": params.get("options") or [
            {"id": "observe_at_next_event", "cost": "none", "params": {}},
            {"id": "keep_watching", "cost": "none", "params": {}},
        ],
    })
    return finding


def baseline_deviation(ctx):
    """Is the current period unusual against the periods that came before it?

    The comparison a person actually makes about weather: not "is it warm" but
    "is this season unlike the last several". Robust by construction — median
    and median absolute deviation — because a handful of seasons is a small
    sample and one extreme year must not set the expectation for the rest.

    Optional match_period_start_key matches both seasonal endpoints against
    current_period. require_coverage reads explicit dotted coverage_key(s),
    or all coverage.*_pct fields when none are specified.
    """
    params = ctx.get("params") or {}
    source = params.get("source") or {}
    key = params.get("key")
    period_key = params.get("period_key")
    if not key or not period_key:
        raise ValueError("baseline_deviation needs key and period_key")
    records = load_records(source, ctx.get("limits"))
    # A record often dates its period rather than naming it: period_slice takes
    # the leading characters, so an ISO end date becomes its year.
    period_slice = engine.as_int(params.get("period_slice"), None)
    observations = {}
    period_records = {}
    for record in records:
        period = pluck(record, period_key)
        value = engine.as_float(pluck(record, key))
        if period is None or value is None or not math.isfinite(value):
            continue
        label = str(period)[:period_slice] if period_slice and period_slice > 0 else str(period)
        observations[label] = value
        period_records[label] = record
    current_period = str(params.get("current_period") or max(observations, default=""))
    current_record = period_records.get(current_period) or {}
    start_key = params.get("match_period_start_key")
    end_key = params.get("match_period_end_key") or period_key
    require_coverage = bool(params.get("require_coverage"))
    minimum_coverage = _finite_float(params.get("min_coverage_pct"), 80.0)
    coverage_keys = params.get("coverage_keys") or ([params["coverage_key"]]
                                                 if params.get("coverage_key") else [])

    def month_day(record, path):
        moment = engine.parse_moment(pluck(record, path))
        return (moment.month, moment.day) if moment else None

    def compatible(record):
        if start_key:
            for path in (start_key, end_key):
                target = month_day(current_record, path)
                if target is None or month_day(record, path) != target:
                    return "unmatched_period"
        if require_coverage:
            status = params.get("required_status") or params.get("status") or "success"
            if record.get("status") != status:
                return "unsuccessful_period"
            if coverage_keys:
                values = [engine.as_float(pluck(record, key)) for key in coverage_keys]
            else:
                coverage = record.get("coverage") or {}
                values = [engine.as_float(value) for key, value in coverage.items()
                          if key.endswith("_pct")] if isinstance(coverage, dict) else []
            if not values or any(value is None or not math.isfinite(value)
                                 or value <= 0 or value < minimum_coverage for value in values):
                return "insufficient_coverage"
        return None

    excluded = {}
    for period, record in period_records.items():
        reason = compatible(record)
        if period > current_period:
            reason = "later_than_current_period"
        if period == current_period and record.get("_research_refresh_error"):
            reason = "current_refresh_failed"
        if reason:
            excluded[period] = reason
            observations.pop(period, None)
    periods = sorted(observations)
    minimum = max(1, _finite_int(params.get("min_baseline"), 3))
    limitations = [
        "A period unlike its predecessors is a description, not a cause.",
        "Comparability depends on the periods covering the same part of the season.",
    ]
    finding = base_finding(
        ctx, "baseline_deviation",
        ctx.get("claim") or f"the current {period_key} is unlike the ones before it",
        f"Compared {key} for the most recent {period_key} against the median and "
        f"median absolute deviation of the {max(0, len(periods) - 1)} earlier ones.",
        len(periods), source, limitations,
        (periods[0], periods[-1]) if periods else (None, None),
    )
    baseline = [observations[period] for period in periods if period < current_period]
    if current_period not in observations or len(baseline) < minimum:
        finding.update({
            "verdict": engine.VERDICT_INSUFFICIENT, "confidence": 0.2,
            "metrics": {
                "periods": len(periods), "baseline_periods": len(baseline),
                "minimum_baseline": minimum, "metric": key,
                "current_period": current_period, "excluded_periods": excluded,
            },
            "headline": {"baseline": len(baseline)},
        })
        return finding
    current = observations[current_period]
    centre = median(baseline)
    spread = mad(baseline)
    if spread > 0:
        deviations = abs(current - centre) / spread
        threshold = _finite_float(params.get("deviation_threshold"), 3.0)
        unusual = deviations > threshold
    else:
        scale = max(abs(centre), 1e-9)
        deviations = abs(current - centre) / scale
        threshold = _finite_float(params.get("relative_threshold"), 0.25)
        unusual = deviations > threshold
    finding["metrics"] = {
        "metric": key,
        "current_period": current_period,
        "current_value": round(current, 4),
        "baseline_periods": len(baseline),
        "baseline_median": round(centre, 4),
        "baseline_deviation": round(spread, 4),
        "distance_from_baseline": round(deviations, 2),
        "threshold": threshold,
        "direction": "above" if current > centre else "below",
        "period_values": {period: round(observations[period], 4) for period in periods},
        "excluded_periods": excluded,
    }
    if not unusual:
        finding.update({
            "verdict": engine.VERDICT_NOT_MATERIAL, "confidence": 0.6,
            "headline": {"unusual": False},
        })
        return finding
    finding.update({
        "verdict": engine.VERDICT_MATERIAL, "confidence": 0.7,
        "headline": {"unusual": True, "direction": finding["metrics"]["direction"]},
        "open_question": params.get("open_question")
        or f"what an unusual {key} means for what you should do differently",
        "options": params.get("options") or [
            {"id": "confirm_context_change", "cost": "none", "params": {}},
            {"id": "deeper_analysis", "cost": "none", "params": {}},
        ],
    })
    return finding


def coverage_gaps(ctx):
    """What does this board not know, and what single instrument would help most?

    Every other analysis attends to evidence that exists. This one attends to
    the shape of what is absent: questions the board has already framed and
    cannot answer because nothing here measures the thing they need.

    Reported once, as a register — not once per blocked question. A board that
    repeats "I cannot test this" every cycle has turned a gap into nagging.
    """
    connection = ctx.get("connection")
    if connection is None:
        raise ValueError("coverage_gaps needs the research database")
    rows = connection.execute(
        "SELECT id, subject, analysis, claim, metrics_json FROM findings "
        "WHERE verdict=? ORDER BY updated_at DESC LIMIT 200",
        (engine.VERDICT_INSUFFICIENT,),
    ).fetchall()
    missing = {}
    thin = []
    for row in rows:
        try:
            metrics = json.loads(row["metrics_json"])
        except (TypeError, ValueError):
            continue
        names = metrics.get("missing_measurement")
        if names:
            for name in (names if isinstance(names, list) else [names]):
                entry = missing.setdefault(str(name), {"blocks": [], "subjects": set()})
                entry["blocks"].append(row["claim"])
                entry["subjects"].add(row["subject"])
        elif metrics.get("reason") or metrics.get("minimum_days") or metrics.get("minimum"):
            thin.append({
                "claim": row["claim"], "analysis": row["analysis"],
                "reason": metrics.get("reason") or "not enough observations yet",
            })
    ranked = sorted(
        (
            {
                "measurement": name,
                "questions_unlocked": len(entry["blocks"]),
                "subjects": sorted(entry["subjects"]),
                "blocks": entry["blocks"][:5],
            }
            for name, entry in missing.items()
        ),
        key=lambda item: (-item["questions_unlocked"], item["measurement"]),
    )
    limitations = [
        "A gap is a description of this board's instruments, not of the field.",
        "Adding a measurement makes a question testable; it does not make the answer positive.",
    ]
    finding = base_finding(
        ctx, "coverage_gaps",
        ctx.get("claim") or "the board has framed questions it cannot measure",
        f"Reviewed {len(rows)} findings that could not run, and grouped them by the "
        "measurement each one would need.",
        len(rows), {"label": "the board's own record"}, limitations,
    )
    finding["metrics"] = {
        "findings_reviewed": len(rows),
        "missing_measurements": ranked,
        "questions_awaiting_more_data": thin[:10],
        "best_single_addition": ranked[0]["measurement"] if ranked else None,
        "questions_unlocked_by_it": ranked[0]["questions_unlocked"] if ranked else 0,
    }
    if not ranked:
        finding.update({
            "verdict": engine.VERDICT_NOT_MATERIAL, "confidence": 0.7,
            "headline": {"missing": 0},
        })
        return finding
    finding.update({
        "verdict": engine.VERDICT_MATERIAL,
        "confidence": 0.6,
        "headline": {
            "missing": len(ranked),
            "best": ranked[0]["measurement"],
        },
        "open_question": params_open_question(ctx) or (
            f"whether {ranked[0]['measurement']} is worth measuring here, which would "
            f"let me answer {ranked[0]['questions_unlocked']} question(s) I cannot answer now"
        ),
        "options": (ctx.get("params") or {}).get("options") or [
            {"id": "start_measurement", "cost": "low", "params": {}},
        ],
    })
    return finding


def params_open_question(ctx):
    return ((ctx.get("params") or {}).get("open_question")) or None


BUILTIN_ANALYSES = {
    "coverage_gaps": coverage_gaps,
    "threshold_materiality": threshold_materiality,
    "neighbour_reports": neighbour_reports,
    "baseline_deviation": baseline_deviation,
    "lagged_association": lagged_association,
    "relationship_forecast": relationship_forecast,
    "ceiling_saturation": ceiling_saturation,
    "source_disagreement": source_disagreement,
    "outcome_calibration": outcome_calibration,
    "data_gap": data_gap,
    "level_shift": level_shift,
}

# Comparative studies (periods, sites, causes of a difference) live in their own
# module and build on the helpers above, so they are registered once those exist.
import comparisons  # noqa: E402

# When ``comparisons`` is the module imported first it is still initialising
# here, and registers its analyses itself once it has defined them.
if hasattr(comparisons, "ANALYSES"):
    BUILTIN_ANALYSES.update(comparisons.ANALYSES)


# ---------------------------------------------------------------------------
# Scanning: turning signals and feedback into questions
# ---------------------------------------------------------------------------

def is_counter(values):
    """A row number or iteration index: whole numbers that go up by one."""
    if len(values) < 3 or any(value != int(value) for value in values):
        return False
    steps = [later - earlier for earlier, later in zip(values, values[1:])]
    return sum(1 for step in steps if step == 1) >= 0.9 * len(steps)


def numeric_keys(records, limit=8):
    """Measured numeric keys that appear in most records, most frequent first.

    The executor numbers the rows it writes. A row number is not a
    measurement, and a question about it would be a question about the clock.
    """
    counts = {}
    for record in records:
        for key, value in record.items():
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                continue
            counts[key] = counts.get(key, 0) + 1
        for key, value in record.items():
            if not isinstance(value, dict):
                continue
            for nested, inner in value.items():
                if isinstance(inner, bool) or not isinstance(inner, (int, float)):
                    continue
                counts[f"{key}.{nested}"] = counts.get(f"{key}.{nested}", 0) + 1
    threshold = max(2, len(records) // 2)
    ranked = sorted(
        (key for key, count in counts.items() if count >= threshold),
        key=lambda key: (-counts[key], key),
    )
    measured = []
    for key in ranked:
        values = [as_number for as_number in (pluck(record, key) for record in records)
                  if isinstance(as_number, (int, float)) and math.isfinite(as_number)]
        if not is_counter(values):
            measured.append(key)
        if len(measured) >= limit:
            break
    return measured


def journal_paths(directories, limit=12):
    limit = max(0, _finite_int(limit, 12, 0))
    if limit == 0:
        return []
    paths = []
    for directory in directories or []:
        base = Path(directory)
        if base.is_file():
            paths.append(base)
            continue
        if not base.is_dir():
            continue
        for path in sorted(base.glob("*.jsonl")):
            paths.append(path)
            if len(paths) >= limit:
                return paths
    return paths[:limit]


def scan_journals(connection, context, limits=None):
    """Raise questions from monitor journals the board already writes.

    The scan is deliberately shallow: it looks for the shapes worth a closer
    look and hands them to an analysis. It never concludes anything itself.
    """
    limits = dict(engine.DEFAULT_BUDGET, **(limits or {}))
    raised = []
    for path in journal_paths(
        context.get("journal_dirs"),
        _finite_int(limits.get("max_files"), 12, 0),
    ):
        records = read_journal(
            path, max_lines=_finite_int(limits.get("max_lines"), 400, 0),
        )
        if len(records) < 3:
            continue
        subject = path.stem
        source = {"kind": "journal", "path": str(path), "label": path.name}
        moments = sorted(
            moment for moment in (record_moment(record) for record in records) if moment
        )
        if len(moments) >= 3:
            intervals = [
                (later - earlier).total_seconds()
                for earlier, later in zip(moments, moments[1:])
                if (later - earlier).total_seconds() > 0
            ]
            typical = median(intervals) if intervals else 0.0
            expected = typical if typical > 0 else DEFAULT_INTERVAL_SECONDS
            now = context.get("now") or engine.utcnow()
            # A fast instrument may pause for some seconds between two cycles.
            quiet_after = max(60.0, expected * GAP_INTERVAL_MULTIPLE)
            if (now - moments[-1]).total_seconds() > quiet_after:
                raised.append(engine.open_question(
                    connection, subject,
                    f"{path.name} stopped reporting at its usual interval",
                    "data_gap", {"source": source}, source=engine.SOURCE_SIGNAL,
                    origin=str(path), priority=70,
                ))
        for key in numeric_keys(records):
            values = [value for _, value in numeric_series(records, key)]
            if len(values) < MIN_SAMPLES or mad(values) <= 0:
                # A channel that never moves carries no question worth an analysis.
                continue
            test = shift_test(values)
            if test and test["significant"]:
                raised.append(engine.open_question(
                    connection, subject,
                    f"the level of {key} changed during the recorded window",
                    "level_shift", {"source": source, "key": key},
                    source=engine.SOURCE_SIGNAL, origin=str(path), priority=60,
                ))
                continue
            wall = wall_test(values)
            if wall and wall["is_wall"]:
                raised.append(engine.open_question(
                    connection, subject,
                    f"{key} piles up against {wall['top']:g} instead of passing it",
                    "ceiling_saturation", {"source": source, "key": key},
                    source=engine.SOURCE_SIGNAL, origin=str(path), priority=55,
                ))
    return raised


def scan_feedback(connection, context, limits=None):
    """Raise questions from what the human said about earlier findings.

    Two refusals on the same subject are not stubbornness; they are evidence
    that the board is asking the wrong question or asking it too often.
    """
    # Decisions come from two places: findings this engine delivered, and
    # answers an adapter collected elsewhere and echoed back with a subject.
    rows = connection.execute(
        """
        SELECT COALESCE(f.subject, d.subject) AS subject,
               COALESCE(f.analysis, d.analysis) AS analysis,
               COUNT(*) AS declines
        FROM decisions d LEFT JOIN findings f ON f.id = d.finding_id
        WHERE d.decision IN ('rejected','corrected')
          AND COALESCE(f.subject, d.subject) IS NOT NULL
        GROUP BY 1, 2
        HAVING COUNT(*) >= 2
        """
    ).fetchall()
    raised = []
    for row in rows:
        calibration = (context.get("calibration_sources") or {}).get(row["subject"])
        if not calibration:
            continue
        raised.append(engine.open_question(
            connection, row["subject"],
            f"my {row['analysis']} reports are being declined; the reporting threshold may be wrong",
            "outcome_calibration", calibration,
            source=engine.SOURCE_FEEDBACK,
            origin=f"declines:{row['declines']}", priority=65,
        ))
    return raised


def journal_series(context, limits):
    """Numeric channels in monitor journals, usable as drivers or responses."""
    series = []
    for path in journal_paths(
        context.get("journal_dirs"),
        _finite_int(limits.get("max_files") or 12, 12, 0),
    ):
        records = read_journal(
            path, max_lines=_finite_int(limits.get("max_lines") or 400, 400, 0),
        )
        days = {moment.date() for moment in map(record_moment, records) if moment}
        if len(days) < MIN_ASSOCIATION_PAIRS:
            # Shorter records are compared step by step (see experiments.py).
            continue
        for key in numeric_keys(records, limit=4):
            values = [value for _, value in numeric_series(records, key)]
            if len(values) < MIN_ASSOCIATION_PAIRS or mad(values) <= 0:
                continue
            series.append({
                "name": f"{path.stem}.{key}",
                "role": "both",
                "subject": path.stem,
                "source": {"kind": "journal", "path": str(path), "label": path.name},
                "key": key,
                "label": f"{key} in {path.stem}",
            })
    return series


def _sqlite_sample(connection, table, limit):
    """Return a bounded table sample after validating its schema identifier."""
    if not IDENTIFIER.fullmatch(str(table or "")):
        return []
    limit = _finite_int(limit, 400, 1)
    try:
        try:
            bounds = connection.execute(
                f"SELECT MIN(rowid), MAX(rowid), COUNT(*) FROM {table}"
            ).fetchone()
        except sqlite3.Error:
            return [dict(row) for row in connection.execute(
                f"SELECT * FROM {table} LIMIT ?", (limit,),
            ).fetchall()]
        lower, upper, count = bounds[0], bounds[1], int(bounds[2] or 0)
        if count <= limit or lower is None or upper is None:
            rows = connection.execute(
                f"SELECT * FROM {table} LIMIT ?", (limit,),
            ).fetchall()
        else:
            # Indexed rowid slices preserve channels written in long blocks
            # without scanning through every preceding row as OFFSET does.
            slices = min(5, limit)
            per_slice = max(1, limit // slices)
            rows = []
            for index in range(slices):
                start = round(lower + index * (upper - lower) / max(1, slices - 1))
                rows.extend(connection.execute(
                    f"SELECT * FROM {table} WHERE rowid >= ? LIMIT ?",
                    (start, per_slice),
                ).fetchall())
    except sqlite3.Error:
        return []
    return [dict(row) for row in rows]


def _moment_column(rows, columns, time_column=None):
    """Prefer acquisition semantics; ambiguous clocks require explicit metadata."""
    acquisition = {
        "observed_at", "acquired_at", "measured_at", "sampled_at", "captured_at",
        "occurred_at", "captured", "sampled",
    }
    processing = {"updated_at", "created_at", "generated_at", "ingested_at", "processed_at"}
    if time_column:
        if time_column not in columns:
            return None, False
        columns = [time_column]
    ranked = []
    for column in columns:
        if not time_column and column.lower() in processing:
            continue
        values = [row.get(column) for row in rows if row.get(column) not in (None, "")]
        if not values:
            continue
        moments = [engine.parse_moment(value) for value in values]
        valid = [value for value in moments if value is not None]
        ratio = len(valid) / len(rows)
        distinct = len({value.isoformat() for value in valid})
        if ratio >= 0.8 and distinct >= min(4, len(valid)):
            priority = (3 if column.lower() in acquisition else
                        2 if column.lower() in {"timestamp", "time"} else
                        1 if column.lower() in DEFAULT_TIME_KEYS else 0)
            ranked.append((priority, column, valid))
    if not ranked:
        return None, False
    priority = max(item[0] for item in ranked)
    candidates = [item for item in ranked if item[0] == priority]
    if len(candidates) != 1:
        return None, False
    _, column, moments = candidates[0]
    clock_values = {(item.hour, item.minute, item.second) for item in moments}
    subdaily = len(clock_values) >= 4 and any(value != (0, 0, 0) for value in clock_values)
    return column, subdaily


def _column_profile(rows, column):
    values = [row.get(column) for row in rows if row.get(column) not in (None, "")]
    numeric = [engine.as_float(value) for value in values]
    numeric = [value for value in numeric if value is not None and math.isfinite(value)]
    counts = {}
    for value in values:
        marker = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
        counts[marker] = counts.get(marker, 0) + 1
    return {
        "values": values,
        "numeric": numeric,
        "numeric_ratio": len(numeric) / len(values) if values else 0.0,
        "distinct": len(counts),
        "counts": counts,
        "temporal_ratio": (
            sum(engine.parse_moment(value) is not None for value in values) / len(values)
            if values else 0.0
        ),
    }


def _category_values(rows, column, minimum):
    groups = {}
    originals = {}
    for row in rows:
        value = row.get(column)
        if value in (None, ""):
            continue
        marker = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
        groups[marker] = groups.get(marker, 0) + 1
        originals[marker] = value
    return [
        originals[marker] for marker, count in sorted(groups.items())
        if count >= minimum
    ]


def _read_catalog_cache(path):
    """Read a cache file without following symlinks."""
    if path.parent.is_symlink():
        return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(str(path), flags)
    except OSError:
        return None
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            return None
        with os.fdopen(descriptor, "r", encoding="utf-8") as handle:
            descriptor = None
            loaded = engine.json_loads(handle.read(16 * 1024 * 1024))
        return loaded if isinstance(loaded, dict) else None
    except (OSError, ValueError):
        return None
    finally:
        if descriptor is not None:
            try:
                os.close(descriptor)
            except OSError:
                pass


def _write_catalog_cache(path, payload):
    """Write a cache file atomically with a private, non-following create."""
    try:
        parent = path.parent
        if parent.is_symlink():
            return
        parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if path.is_symlink():
            return
        descriptor, temporary = tempfile.mkstemp(
            prefix=f".{path.name}.", suffix=".tmp", dir=str(parent),
        )
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                descriptor = None
                handle.write(json.dumps(payload, ensure_ascii=False))
            os.chmod(temporary, 0o600)
            if path.is_symlink():
                return
            os.replace(temporary, path)
            temporary = None
        finally:
            if descriptor is not None:
                try:
                    os.close(descriptor)
                except OSError:
                    pass
            if temporary is not None:
                try:
                    os.unlink(temporary)
                except OSError:
                    pass
    except (OSError, ValueError):
        pass


def discover_sqlite_series(catalog_source, limits=None):
    """Infer time-varying numeric series from an arbitrary SQLite schema.

    A research pack declares only a database path. Tables, temporal axes,
    numeric channels and repeated entity partitions are inferred from the
    stored values. The result deliberately gives every channel role ``both``:
    direction is a hypothesis to test, not metadata supplied by the app.
    table_metadata[table] may declare time_column, entity_columns and provenance
    where the schema cannot identify acquisition time or evidence origin.
    """
    limits = limits or {}
    catalog_source = catalog_source or {}
    path = Path(str(catalog_source.get("path") or ""))
    if not path.is_file():
        return []
    sample_limit = _finite_int(
        catalog_source.get("sample_rows") or limits.get("max_lines"), 400, 0,
    )
    sample_limit = max(MIN_ASSOCIATION_PAIRS, min(sample_limit, 1000))
    max_tables = _finite_int(catalog_source.get("max_tables") or 32, 32, 1)
    max_series = _finite_int(catalog_source.get("max_series") or 96, 96, 1)
    read_limit = _finite_int(catalog_source.get("read_limit") or 4000, 4000, 1)
    max_categories = _finite_int(
        catalog_source.get("max_categories") or 32, 32, 1,
    )
    max_partitions = _finite_int(
        catalog_source.get("max_partitions_per_table") or 32, 32, 1,
    )
    try:
        file_stat = path.stat()
        cache_key = engine.digest({
            "catalog_version": 2,
            "path": str(path), "size": file_stat.st_size,
            "mtime_ns": file_stat.st_mtime_ns, "sample_limit": sample_limit,
            "max_tables": max_tables, "max_series": max_series,
            "read_limit": read_limit,
            "table_metadata": catalog_source.get("table_metadata") or {},
            "max_categories": max_categories,
            "max_partitions_per_table": max_partitions,
            "include_tables": sorted(catalog_source.get("include_tables") or []),
            "exclude_tables": sorted(catalog_source.get("exclude_tables") or []),
        })
    except OSError:
        return []
    explicit_cache = catalog_source.get("cache_path")
    cache_root = (
        catalog_source.get("cache_root")
        or catalog_source.get("state_dir")
        or limits.get("cache_root")
        or limits.get("state_dir")
    )
    if explicit_cache not in (None, ""):
        cache_path = Path(str(explicit_cache))
    elif cache_root not in (None, ""):
        cache_path = Path(str(cache_root)) / "catalog-cache" / (
            f"{engine.digest(str(path))[:16]}.json"
        )
    else:
        # No caller/state-provided cache root: disable the cache rather than
        # writing a predictable file into shared /tmp.
        cache_path = None
    use_cache = bool(catalog_source.get("cache", True)) and cache_path is not None
    if use_cache:
        cached = _read_catalog_cache(cache_path)
        if (
            isinstance(cached, dict)
            and cached.get("key") == cache_key
            and isinstance(cached.get("series"), list)
        ):
            return cached["series"]
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    discovered = []
    try:
        tables = [
            row[0] for row in connection.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            ).fetchall()
            if IDENTIFIER.fullmatch(str(row[0] or ""))
        ]
        include_tables = set(catalog_source.get("include_tables") or [])
        exclude_tables = set(catalog_source.get("exclude_tables") or [])
        if include_tables:
            tables = [table for table in tables if table in include_tables]
        if exclude_tables:
            tables = [table for table in tables if table not in exclude_tables]
        tables = tables[:max_tables]
        for table in tables:
            metadata = (catalog_source.get("table_metadata") or {}).get(table) or {}
            schema = connection.execute(f"PRAGMA table_info({table})").fetchall()
            columns = [row[1] for row in schema if IDENTIFIER.fullmatch(str(row[1] or ""))]
            primary = {row[1] for row in schema if int(row[5] or 0) > 0}
            rows = _sqlite_sample(connection, table, sample_limit)
            if len(rows) < MIN_ASSOCIATION_PAIRS:
                continue
            time_column, subdaily = _moment_column(rows, columns, metadata.get("time_column"))
            if not time_column:
                continue
            profiles = {
                column: _column_profile(rows, column)
                for column in columns if column != time_column
            }
            metrics = []
            categories = []
            declared_dimensions = metadata.get("entity_columns")
            if declared_dimensions is not None and (
                not isinstance(declared_dimensions, list)
                or any(column not in profiles for column in declared_dimensions)
            ):
                raise ValueError(f"invalid entity_columns for {table}")
            declared_metrics = metadata.get("metric_columns")
            for column, profile in profiles.items():
                if (
                    column not in primary
                    and (declared_metrics is None or column in declared_metrics)
                    and column not in PROVENANCE_COLUMNS
                    and column not in (declared_dimensions or [])
                    and not column.lower().endswith("_id")
                    and profile["numeric_ratio"] >= 0.9
                    and len(profile["numeric"]) >= MIN_ASSOCIATION_PAIRS
                    and profile["distinct"] >= 2
                    and min(profile["numeric"]) != max(profile["numeric"])
                ):
                    metrics.append(column)
                # Repeated low-cardinality values are candidate entity axes.
                # This rule is based only on cardinality and replication; it
                # knows nothing about fields, diseases, sensors or model names.
                if (
                    profile["temporal_ratio"] < 0.8
                    and profile["distinct"] >= 1
                    and (profile["distinct"] <= max_categories or column in primary)
                    and (profile["distinct"] > 1 or column in primary)
                    and (column in primary or column.lower().endswith("_id")
                         or profile["numeric_ratio"] < 0.9)
                ):
                    minimum_group = max(4, MIN_ASSOCIATION_PAIRS // 6)
                    if len(_category_values(rows, column, minimum_group)) >= 1:
                        categories.append(column)
            if not metrics:
                continue
            minimum_group = max(4, MIN_ASSOCIATION_PAIRS // 6)
            primary_categories = [
                column for column in profiles if column in primary
                and profiles[column]["temporal_ratio"] < 0.8
                and (len(primary) > 1 or column in categories)
            ]
            dimensions = (list(declared_dimensions) if declared_dimensions is not None
                          else primary_categories or categories)
            dimensions.sort(key=lambda column: (
                -profiles[column]["distinct"], column,
            ))
            partitions = [()]
            if dimensions:
                grouped = {}
                for row in rows:
                    values = tuple(row.get(column) for column in dimensions)
                    if any(value in (None, "") for value in values):
                        continue
                    marker = tuple(
                        json.dumps(value, ensure_ascii=False, default=str)
                        for value in values
                    )
                    grouped.setdefault(marker, [values, 0])[1] += 1
                grouped_partitions = [
                    tuple(zip(dimensions, item[0]))
                    for _, item in sorted(
                        grouped.items(), key=lambda pair: (-pair[1][1], pair[0])
                    )
                    if item[1] >= minimum_group
                ][:max_partitions]
                # Budgets limit complete identities, never the identity keys.
                partitions = grouped_partitions
            for metric in metrics:
                profile = profiles[metric]
                for partition in partitions:
                    partition_rows = [
                        row for row in rows
                        if all(row.get(key) == value for key, value in partition)
                    ]
                    partition_values = [
                        engine.as_float(row.get(metric)) for row in partition_rows
                    ]
                    partition_values = [
                        value for value in partition_values
                        if value is not None and math.isfinite(value)
                    ]
                    if (
                        len(partition_values) < minimum_group
                        or min(partition_values) == max(partition_values)
                    ):
                        continue
                    suffix = ", ".join(f"{key}={value}" for key, value in partition)
                    where = " AND ".join(f"{key} = ?" for key, _ in partition) or None
                    values = [value for _, value in partition]
                    identity = ",".join(
                        f"{key}={json.dumps(value, sort_keys=True, default=str)}"
                        for key, value in partition
                    )
                    name = f"sqlite:{path.name}:{table}:{metric}:{identity or 'all'}"
                    label = f"{table}.{metric}" + (f" [{suffix}]" if suffix else "")
                    provenance = source_provenance(dict(metadata, table=table))
                    for key, value in partition:
                        if key in {"source", "provenance", "evidence_kind"} \
                                and str(value).lower() in NON_OBSERVATION_KINDS:
                            provenance = str(value).lower()
                    discovered.append({
                        "name": name,
                        # A pack may know a table is only ever a cause (weather)
                        # or only ever an outcome (a person's observations).
                        "role": str(metadata.get("role") or "both"),
                        "subject": f"sqlite:{path.stem}:{table}" + (
                            f":{identity}" if identity else ""
                        ),
                        "source": {
                            "kind": "sqlite", "path": str(path), "table": table,
                            "columns": [metric], "time_column": time_column,
                            "where": where, "where_values": values,
                            "label": label, "limit": read_limit,
                            "provenance": provenance,
                        },
                        "key": metric,
                        "time_key": time_column,
                        "statistic": "mean",
                        "label": label,
                        "discover_time_windows": subdaily,
                        "_table": table,
                        "_metric": metric,
                        "_score": (
                            len(profile["numeric"]) + min(profile["distinct"], 50) * 2
                            + (25 if subdaily else 0)
                            + sum(30 if key in primary else 10 for key, _ in partition)
                        ),
                    })
    finally:
        connection.close()
    by_table_metric = {}
    for item in discovered:
        by_table_metric.setdefault((item["_table"], item["_metric"]), []).append(item)
    for items in by_table_metric.values():
        items.sort(key=lambda item: (-item["_score"], item["name"]))
    table_queues = {}
    for table in sorted({group[0] for group in by_table_metric}):
        groups = [group for group in sorted(by_table_metric) if group[0] == table]
        queue = []
        depth = 0
        while True:
            added = False
            for group in groups:
                items = by_table_metric[group]
                if depth < len(items):
                    queue.append(items[depth])
                    added = True
            if not added:
                break
            depth += 1
        table_queues[table] = queue
    selected = []
    depth = 0
    while len(selected) < max_series:
        added = False
        for table in sorted(table_queues):
            queue = table_queues[table]
            if depth < len(queue):
                selected.append(queue[depth])
                added = True
                if len(selected) >= max_series:
                    break
        if not added:
            break
        depth += 1
    for item in selected:
        item.pop("_score", None)
        item.pop("_table", None)
        item.pop("_metric", None)
    if use_cache:
        _write_catalog_cache(cache_path, {"key": cache_key, "series": selected})
    return selected


def catalog_series(context, limits):
    context = context or {}
    limits = dict(limits or {})
    state_dir = (
        context.get("state_dir")
        or (context.get("params_in") or {}).get("state_dir")
        or (context.get("limits") or {}).get("state_dir")
        or limits.get("state_dir")
    )
    if state_dir not in (None, "") and not limits.get("state_dir"):
        limits["state_dir"] = str(state_dir)
    series = []
    seen = set()
    for source in context.get("catalog_sources") or []:
        if str((source or {}).get("kind") or "") != "sqlite_catalog":
            continue
        for item in discover_sqlite_series(source, limits):
            if item["name"] in seen:
                continue
            seen.add(item["name"])
            series.append(item)
    return series


def declared_provenance(context):
    """(database path, table) -> table metadata, as the packs currently declare it."""
    declared = {}
    for catalogue in (context or {}).get("catalog_sources") or []:
        path = str((catalogue or {}).get("path") or "")
        for table, metadata in ((catalogue or {}).get("table_metadata") or {}).items():
            if isinstance(metadata, dict) and metadata:
                declared[(path, str(table))] = metadata
    return declared


def declared_for(source, declared):
    """Declared metadata for a stored source, even if its database has moved.

    A question keeps the absolute path it was raised with; a checkout copied to
    another directory still names the same database file and table.
    """
    source = source or {}
    path = str(source.get("path") or "")
    table = str(source.get("table") or "")
    exact = (declared or {}).get((path, table))
    if exact:
        return exact
    name = Path(path).name
    for (declared_path, declared_table), metadata in (declared or {}).items():
        if declared_table == table and name and Path(declared_path).name == name:
            return metadata
    return {}


def effective_provenance(source, declared=None):
    """A source's provenance, preferring what its pack declares today.

    Questions store the source as it was described when they were raised; a
    pack that has since classified the table decides for the stored copy too.
    """
    metadata = declared_for(source, declared)
    explicit = metadata.get("provenance") or metadata.get("evidence_kind")
    if explicit:
        return str(explicit).lower()
    return source_provenance(source or {})


def same_quantity(driver, response):
    """Two partitions of one column are one quantity, not two.

    One index on two model lines, or the value column of a long-format table
    split by its variable code, correlates with itself by construction. Such a
    pair is the table's own structure, never a discovery. Different columns of
    one table remain eligible: a journal row often carries several instruments.
    """
    first = driver.get("source") or {}
    second = response.get("source") or {}
    return bool(
        first.get("kind") == "sqlite" and second.get("kind") == "sqlite"
        and first.get("table") and first.get("table") == second.get("table")
        and str(first.get("path") or "") == str(second.get("path") or "")
        and (driver.get("key") or list(first.get("columns") or [None])[0])
        == (response.get("key") or list(second.get("columns") or [None])[0])
    )


def pair_eligible(driver, response, declared=None):
    driver_source = driver.get("source") or {}
    response_source = response.get("source") or {}
    if effective_provenance(driver_source, declared) not in OBSERVATION_KINDS:
        return False
    if effective_provenance(response_source, declared) not in OBSERVATION_KINDS:
        return False
    # A table declared to be only a cause never answers, and one declared to be
    # only an outcome never drives: weather does not respond to a person's notes.
    if str(declared_for(driver_source, declared).get("role") or "both") not in {"driver", "both"}:
        return False
    if str(declared_for(response_source, declared).get("role") or "both") not in {"response", "both"}:
        return False
    if driver.get("name") and driver.get("name") == response.get("name"):
        return False
    if driver.get("subject") and driver.get("subject") == response.get("subject") \
            and driver.get("key") == response.get("key"):
        return False
    return not same_quantity(driver, response)


def retire_legacy_pair_questions(connection, context=None):
    """Close generated pair questions the current rules would not raise.

    That covers the pre-catalogue representation and any pair whose series is
    no longer an observation, or that pairs two channels of one table. Their
    open findings are retired with them, so a withdrawn question cannot keep
    speaking through a stored answer.
    """
    rows = connection.execute(
        "SELECT id, params_json FROM questions "
        "WHERE source=? AND analysis='lagged_association' AND status=?",
        (engine.SOURCE_SIGNAL, engine.QUESTION_OPEN),
    ).fetchall()
    declared = declared_provenance(context)
    retired = []
    for row in rows:
        try:
            params = json.loads(row["params_json"] or "{}")
        except ValueError:
            params = {}
        if params.get("driver_name") and params.get("response_name") and pair_eligible(
            dict(params.get("driver") or {}, name=params["driver_name"]),
            dict(params.get("response") or {}, name=params["response_name"]),
            declared,
        ):
            continue
        engine.mark_question(
            connection, row["id"], status=engine.QUESTION_CLOSED,
        )
        connection.execute(
            "UPDATE findings SET status='retired', updated_at=? "
            "WHERE question_id=? AND status='open'",
            (engine.iso_now(), row["id"]),
        )
        retired.append(row["id"])
    if retired:
        connection.commit()
    return retired


def scan_series_pairs(connection, context, limits=None):
    """Propose cross-series hypotheses nobody wrote down in advance.

    This is where the board starts inventing relationships, so it is bounded on
    purpose: only pairs of distinct series, only a couple of new questions per
    cycle, and never a pair that has already been asked and refuted — a
    question answered `not_material` stays answered, which is how a negative
    result is remembered.
    """
    limits = dict(engine.DEFAULT_BUDGET, **(limits or {}))
    deadline = limits.get("deadline_monotonic")
    deadline_value = None if deadline is None else engine.as_float(deadline)
    max_checks = _finite_int(
        context.get("max_pair_checks") or limits.get("max_pair_checks") or 2000,
        2000, 0,
    )

    def expired():
        if deadline is None:
            return False
        if deadline_value is None:
            return True
        return time.monotonic() >= deadline_value

    if expired():
        return []
    retire_legacy_pair_questions(connection, context)
    if expired():
        return []
    declared = declared_provenance(context)
    catalogue = list(context.get("series") or [])
    catalogue.extend(catalog_series(context, limits))
    if expired():
        return []
    catalogue.extend(journal_series(context, limits))
    catalogue = [item for item in catalogue
                 if effective_provenance(item.get("source") or {}, declared) in OBSERVATION_KINDS]
    drivers = [item for item in catalogue if item.get("role") in {"driver", "both"}]
    responses = [item for item in catalogue if item.get("role") in {"response", "both"}]
    budget = _finite_int(
        context.get("max_new_pairs") or limits.get("max_new_pairs") or 2, 2, 0,
    )
    known = {row["fingerprint"] for row in connection.execute(
        "SELECT fingerprint FROM questions"
    )}
    raised = []
    checked = 0
    for response in responses:
        for driver in drivers:
            if len(raised) >= budget or expired():
                return raised
            if not pair_eligible(driver, response, declared):
                continue
            params = {
                "driver_name": driver["name"],
                "response_name": response["name"],
                "driver": {key: driver[key] for key in
                           ("source", "key", "time_key", "hours", "statistic", "label",
                            "window_label", "discover_time_windows") if key in driver},
                "response": {key: response[key] for key in
                             ("source", "key", "time_key", "hours", "statistic", "label",
                              "window_label", "discover_time_windows") if key in response},
                "lags": list(driver.get("lags") or response.get("lags") or DEFAULT_LAGS),
            }
            subject = response.get("subject") or context.get("subject") or "board"
            fingerprint = engine.question_fingerprint(
                subject, "lagged_association", params,
            )
            if fingerprint in known:
                continue
            if checked >= max_checks:
                return raised
            checked += 1
            claim = (
                f"{driver.get('label') or driver['name']} precedes "
                f"{response.get('label') or response['name']}"
            )
            question = engine.open_question(
                connection, subject, claim, "lagged_association", params,
                source=engine.SOURCE_SIGNAL,
                origin=f"pair:{driver['name']}->{response['name']}",
                priority=40,
            )
            known.add(fingerprint)
            if question.get("created"):
                raised.append(question)
    return raised


BUILTIN_SCANNERS = (scan_journals, scan_feedback, scan_series_pairs)
