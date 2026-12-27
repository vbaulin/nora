#!/usr/bin/env python3
"""Autonomous research engine for nora.

A board that samples the world spends almost all of its time idle. This module
turns that idle time into research: it reads the evidence the board already
produced, raises questions from what it sees, tests them with bounded
deterministic analyses, and keeps the conclusion. A human is interrupted only
when a question stayed open *and* would change a decision, and the interruption
carries the finding, the options, and the cost of each option.

The engine is domain-neutral. It knows about questions, analyses, findings,
verdicts and watches. It knows nothing about vineyards, cameras or microphones:
those arrive as packs that register datasets and analyses.

Vocabulary is deliberately aligned with the existing nora research agenda in
`program.yaml` (claim, experiment, metric, status) so a finding can be written
into the same `experiments.jsonl` evidence journal the executor already
publishes over MCP.
"""

import datetime as dt
import hashlib
import importlib.util
import json
import math
import os
import re
import sqlite3
import stat
import sys
import time
from pathlib import Path

SCHEMA_VERSION = 1

# Verdict vocabulary. These strings are part of the contract with packs and
# with any adapter that decides whether to contact a human.
VERDICT_INSUFFICIENT = "insufficient_data"
VERDICT_NOT_MATERIAL = "not_material"
VERDICT_RESOLVED = "resolved_local"
VERDICT_MATERIAL = "material_unresolved"
VERDICTS = (
    VERDICT_INSUFFICIENT, VERDICT_NOT_MATERIAL, VERDICT_RESOLVED, VERDICT_MATERIAL,
)
# Only this verdict may become a human interruption.
REPORTABLE_VERDICTS = (VERDICT_MATERIAL,)

QUESTION_OPEN = "open"
QUESTION_ANSWERED = "answered"
QUESTION_CLOSED = "closed"

# Answers a person can give to a finding. Accepting a finding that offers
# options requires choosing one of them; the other answers may stand alone.
DECISIONS = ("accepted", "rejected", "deferred", "corrected")

SOURCE_SIGNAL = "signal"
SOURCE_FEEDBACK = "feedback"
SOURCE_PACK = "pack"
SOURCE_OPERATOR = "operator"

# One idle cycle must stay small enough that a 1 W board can run it between
# scheduled duties without ever competing with sampling.
DEFAULT_BUDGET = {
    "max_questions": 3,
    "max_seconds": 20.0,
    "max_scan_seconds": 5.0,
    "max_files": 12,
    "max_lines": 400,
    # An open question is one the board could not close. Re-deriving the same
    # finding every cycle burns the idle time that made the research possible,
    # so an unresolved question is re-checked on this interval instead.
    "min_interval_seconds": 6 * 3600,
}

# When nothing has changed, a cycle still runs occasionally, because some
# conclusions depend on the clock rather than on new data: a source that
# stopped reporting looks healthier the less often you check.
IDLE_RECHECK_SECONDS = 6 * 3600

# Metrics that move with the clock alone. A finding whose only difference is one
# of these has not changed its mind, and rewriting the row would be wear
# without information.
VOLATILE_METRIC_KEYS = frozenset({
    "seconds_since_last_record",
    # A forecast's timing bookkeeping moves with the clock, not with the
    # prediction; the predicted day itself is the warning's identity.
    "days_ahead", "recent_days_checked", "recent_crossings",
})


def utcnow():
    return dt.datetime.now(dt.timezone.utc)


def iso_now():
    return utcnow().isoformat()


def json_safe(value):
    """Convert non-finite floats so every output is strict JSON."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {str(key): json_safe(inner) for key, inner in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(item) for item in value]
    return value


def reject_json_constant(token):
    raise ValueError(f"non-finite JSON constant: {token}")


def json_loads(text, **options):
    """Parse JSON without accepting NaN or Infinity."""
    return json.loads(text, parse_constant=reject_json_constant, **options)


def json_text(value):
    return json.dumps(
        json_safe(value), ensure_ascii=False, sort_keys=True, default=str,
        allow_nan=False,
    )


def digest(value):
    return hashlib.sha256(json_text(value).encode("utf-8")).hexdigest()


def as_float(value, default=None):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) else default


def as_int(value, default=None):
    """Finite integer conversion; non-finite or unparsable values use ``default``."""
    number = as_float(value)
    if number is None:
        return default
    try:
        return int(number)
    except (OverflowError, ValueError):
        return default


def parse_moment(value):
    text = str(value or "").strip().replace("Z", "+00:00")
    try:
        moment = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=dt.timezone.utc)


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------

def connect(state_dir):
    path = Path(state_dir)
    path.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(str(path / "research.db"), timeout=30.0)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA busy_timeout=30000")
    connection.execute("PRAGMA synchronous=NORMAL")
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS questions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            subject TEXT NOT NULL,
            claim TEXT NOT NULL,
            analysis TEXT NOT NULL,
            params_json TEXT NOT NULL,
            source TEXT NOT NULL,
            origin TEXT,
            priority INTEGER NOT NULL DEFAULT 50,
            status TEXT NOT NULL,
            fingerprint TEXT NOT NULL UNIQUE,
            last_run_at TEXT,
            runs INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_questions_status
            ON questions(status, priority DESC, last_run_at);
        CREATE TABLE IF NOT EXISTS findings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            question_id INTEGER,
            subject TEXT NOT NULL,
            analysis TEXT NOT NULL,
            claim TEXT NOT NULL,
            method TEXT NOT NULL,
            window_start TEXT,
            window_end TEXT,
            sample_size INTEGER NOT NULL DEFAULT 0,
            verdict TEXT NOT NULL,
            confidence REAL NOT NULL DEFAULT 0.0,
            metrics_json TEXT NOT NULL,
            limitations_json TEXT NOT NULL,
            options_json TEXT NOT NULL,
            evidence_json TEXT NOT NULL,
            open_question TEXT,
            status TEXT NOT NULL,
            fingerprint TEXT NOT NULL UNIQUE,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_findings_subject
            ON findings(subject, analysis, updated_at DESC);
        CREATE TABLE IF NOT EXISTS watches (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            subject TEXT NOT NULL,
            analysis TEXT NOT NULL,
            question_id INTEGER,
            trigger_verdicts TEXT NOT NULL,
            note TEXT,
            armed_by TEXT NOT NULL,
            expires_at TEXT,
            status TEXT NOT NULL,
            triggered_at TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS decisions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            finding_id INTEGER,
            decision TEXT NOT NULL,
            option_id TEXT,
            note TEXT,
            source TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        """
    )
    # An adapter that delivered a finding to a person records the answer here
    # too, so feedback given over Telegram reaches the engine that raised the
    # question. Such a row has no finding of its own and carries its subject.
    existing = {row[1] for row in connection.execute("PRAGMA table_info(decisions)")}
    for column in ("subject", "analysis"):
        if column not in existing:
            connection.execute(f"ALTER TABLE decisions ADD COLUMN {column} TEXT")
    # Which finding is a question's answer as of its last run. A finding that
    # did not change is not rewritten, so its timestamp cannot say this.
    if "current_finding_id" not in {
        row[1] for row in connection.execute("PRAGMA table_info(questions)")
    }:
        connection.execute("ALTER TABLE questions ADD COLUMN current_finding_id INTEGER")
    connection.execute(
        "INSERT INTO meta(key, value) VALUES('schema_version', ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (str(SCHEMA_VERSION),),
    )
    connection.commit()
    return connection


# How far the board may reweight its own research on its own record. An
# analysis that has never paid off here loses priority; one that keeps producing
# real findings gains a little. The floor matters more than the ceiling: an
# analysis that is never run again can never redeem itself, so it is demoted,
# never silenced.
POLICY_MIN_ATTEMPTS = 6
POLICY_MAX_PENALTY = -20
POLICY_MAX_BONUS = 10


def refresh_policy(connection):
    """Reweight analyses by what they have actually produced on this board.

    Two boards do not have the same questions worth asking. A humidity ceiling
    check earns its place on a station that sits near saturation and wastes
    cycles on one that never does, and only the board's own record can tell
    which it is.
    """
    rows = connection.execute(
        """
        SELECT analysis,
               COUNT(*) AS findings,
               SUM(CASE WHEN verdict=? AND status NOT IN ('refuted','retired')
                        THEN 1 ELSE 0 END) AS material
        FROM findings
        GROUP BY analysis
        """,
        (VERDICT_MATERIAL,),
    ).fetchall()
    declined_rows = connection.execute(
        """
        SELECT f.analysis AS analysis, COUNT(DISTINCT f.id) AS declined
        FROM findings f JOIN decisions d ON d.finding_id = f.id
        WHERE f.verdict=? AND f.status NOT IN ('refuted','retired')
          AND d.decision IN ('rejected','corrected')
        GROUP BY f.analysis
        """,
        (VERDICT_MATERIAL,),
    ).fetchall()
    external_rows = connection.execute(
        """
        SELECT analysis, COUNT(*) AS declined
        FROM decisions
        WHERE finding_id IS NULL AND analysis IS NOT NULL AND analysis!=''
          AND decision IN ('rejected','corrected')
        GROUP BY analysis
        """
    ).fetchall()
    declined_by_analysis = {
        row["analysis"]: int(row["declined"] or 0) for row in declined_rows
    }
    external_by_analysis = {
        row["analysis"]: int(row["declined"] or 0) for row in external_rows
    }
    policy = {}
    for row in rows:
        findings = int(row["findings"] or 0)
        if findings < POLICY_MIN_ATTEMPTS:
            continue
        material = int(row["material"] or 0)
        linked = declined_by_analysis.get(row["analysis"], 0)
        external = external_by_analysis.get(row["analysis"], 0)
        declined = linked + external
        if material == 0:
            delta = POLICY_MAX_PENALTY
        else:
            # A finding a person declined is not a payoff. Penalise the share
            # of material findings declined, even when some were kept, so an
            # analysis that mostly annoys is demoted instead of rewarded.
            productive = min(1.0, (material / findings) * 2)
            decline_share = min(1.0, declined / material)
            delta = int(round(
                POLICY_MAX_BONUS * productive * (1.0 - decline_share)
                - abs(POLICY_MAX_PENALTY) * decline_share
            ))
        policy[row["analysis"]] = {
            "delta": max(POLICY_MAX_PENALTY, min(POLICY_MAX_BONUS, delta)),
            "findings": findings, "material": material, "declined": declined,
            "external_declined": external,
        }
    meta_set(connection, "analysis_policy", json_text(policy))
    return policy


def analysis_policy(connection):
    try:
        return json.loads(meta_get(connection, "analysis_policy") or "{}")
    except ValueError:
        return {}


def policy_delta(connection, analysis):
    entry = analysis_policy(connection).get(str(analysis))
    return int((entry or {}).get("delta") or 0)


def meta_get(connection, key, default=None):
    row = connection.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def meta_set(connection, key, value):
    connection.execute(
        "INSERT INTO meta(key, value) VALUES(?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, str(value)),
    )
    connection.commit()


def evidence_signature(paths, extra=None):
    """A cheap fingerprint of everything a cycle would read.

    Stat calls only: the point is to decide whether to open the files at all.
    """
    parts = []
    for path in sorted(str(item) for item in paths or []):
        try:
            info = os.stat(path)
        except OSError:
            parts.append([path, None])
            continue
        parts.append([path, int(info.st_mtime_ns), int(info.st_size)])
    return digest({"paths": parts, "extra": extra or {}})


def cycle_needed(connection, signature, idle_recheck_seconds=IDLE_RECHECK_SECONDS,
                 now=None):
    """Decide whether this cycle has anything to do, without writing anything.

    A board with nothing new to read should cost nothing to run. Flash memory
    is the scarcest thing on it, and a conclusion restated hourly is not a
    second discovery.
    """
    moment = now or utcnow()
    stored = meta_get(connection, "evidence_signature")
    if stored != signature:
        return True, "evidence changed since the last cycle"
    if has_uninvestigated_questions(connection):
        return True, "never-run questions are waiting for investigation"
    last = parse_moment(meta_get(connection, "last_cycle_at"))
    if last is None:
        return True, "no previous cycle"
    recheck = as_float(idle_recheck_seconds, IDLE_RECHECK_SECONDS)
    if recheck is None:
        recheck = IDLE_RECHECK_SECONDS
    if (moment - last).total_seconds() >= recheck:
        return True, "idle recheck: some conclusions depend on elapsed time"
    return False, "no new evidence since the last cycle"


def row_dict(row, json_columns=()):
    item = dict(row)
    for column, key in json_columns:
        try:
            item[key] = json.loads(item.pop(column))
        except (KeyError, ValueError, TypeError):
            item[key] = {}
    return item


QUESTION_JSON = (("params_json", "params"),)
FINDING_JSON = (
    ("metrics_json", "metrics"),
    ("limitations_json", "limitations"),
    ("options_json", "options"),
    ("evidence_json", "evidence"),
)


def question_dict(row):
    return row_dict(row, QUESTION_JSON)


def finding_dict(row):
    return row_dict(row, FINDING_JSON)


DISPLAY_ONLY_KEYS = {"label", "description", "title"}


def normalize_params(value):
    """Strip display-only keys so cosmetic differences do not fork a question.

    The scan and an operator can describe the same source with different
    labels. If the label reached the fingerprint they would become two
    questions, and the board would answer one thing twice.
    """
    if isinstance(value, dict):
        return {
            key: normalize_params(inner)
            for key, inner in sorted(value.items())
            if key not in DISPLAY_ONLY_KEYS
        }
    if isinstance(value, (list, tuple)):
        return [normalize_params(item) for item in value]
    return value


def question_fingerprint(subject, analysis, params=None):
    return digest({
        "subject": subject, "analysis": analysis,
        "params": normalize_params(params or {}),
    })


def open_question(connection, subject, claim, analysis, params=None, source=SOURCE_PACK,
                  origin=None, priority=50):
    """Record one question. Re-raising the same question does not duplicate it."""
    now = iso_now()
    params = params or {}
    fingerprint = question_fingerprint(subject, analysis, params)
    # What this analysis has been worth on this board, so far.
    priority = max(1, min(100, (as_int(priority, 50) or 50) + policy_delta(connection, analysis)))
    known = connection.execute(
        "SELECT * FROM questions WHERE fingerprint=?", (fingerprint,)
    ).fetchone()
    if known is not None and known["status"] == QUESTION_CLOSED:
        # A closed question is remembered, not rewritten every time a scanner
        # sees the same shape again. Reopening is an explicit act.
        item = question_dict(known)
        item["created"] = False
        return item
    if known is not None and (
        known["claim"] == claim
        and known["priority"] >= int(priority)
        and known["status"] != QUESTION_CLOSED
    ):
        # Raising a question the board already holds is not news, and rewriting
        # the row to say so is pure wear.
        item = question_dict(known)
        item["created"] = False
        return item
    connection.execute(
        """
        INSERT INTO questions(
            subject, claim, analysis, params_json, source, origin, priority,
            status, fingerprint, created_at, updated_at
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(fingerprint) DO UPDATE SET
            claim=excluded.claim,
            priority=MAX(questions.priority, excluded.priority),
            status=CASE WHEN questions.status=? THEN ? ELSE questions.status END,
            updated_at=excluded.updated_at
        """,
        (
            subject, claim, analysis, json_text(params), source, origin,
            int(priority), QUESTION_OPEN, fingerprint, now, now,
            QUESTION_CLOSED, QUESTION_CLOSED,
        ),
    )
    connection.commit()
    row = connection.execute(
        "SELECT * FROM questions WHERE fingerprint=?", (fingerprint,)
    ).fetchone()
    item = question_dict(row)
    item["created"] = known is None
    return item


def list_questions(connection, status=None, subject=None, limit=50):
    clauses = []
    values = []
    if status:
        clauses.append("status=?")
        values.append(status)
    if subject:
        clauses.append("subject=?")
        values.append(subject)
    query = "SELECT * FROM questions"
    if clauses:
        query += " WHERE " + " AND ".join(clauses)
    query += " ORDER BY priority DESC, COALESCE(last_run_at,'') ASC, id ASC LIMIT ?"
    values.append(int(limit))
    return [question_dict(row) for row in connection.execute(query, values)]


def question_by_id(connection, question_id):
    row = connection.execute(
        "SELECT * FROM questions WHERE id=?", (int(question_id),)
    ).fetchone()
    return question_dict(row) if row else None


def has_uninvestigated_questions(connection):
    return connection.execute(
        "SELECT 1 FROM questions WHERE status=? AND runs=0 "
        "AND last_run_at IS NULL LIMIT 1",
        (QUESTION_OPEN,),
    ).fetchone() is not None


def due_questions(connection, limit=3, min_interval_seconds=0):
    """Due questions, reserving one slot for the oldest untested signal.

    A question may set its own `min_interval_seconds` when it is expensive to
    answer — one backed by a skill that reads a season of weather has no
    business running every hour.
    """
    limit = max(0, int(limit))
    if not limit:
        return []
    now = utcnow()
    ready = []
    exploratory = connection.execute(
        "SELECT * FROM questions WHERE status=? AND source=? AND runs=0 "
        "AND last_run_at IS NULL ORDER BY id LIMIT 1",
        (QUESTION_OPEN, SOURCE_SIGNAL),
    ).fetchone()
    if exploratory is not None:
        ready.append(question_dict(exploratory))
        if len(ready) == limit:
            return ready
    # Stream past cooling-down rows instead of limiting before eligibility is
    # checked. Only the selected rows need to remain in memory on the board.
    rows = connection.execute(
        "SELECT * FROM questions WHERE status=? "
        "ORDER BY priority DESC, COALESCE(last_run_at,'') ASC, id ASC",
        (QUESTION_OPEN,),
    )
    default_interval = as_float(min_interval_seconds, 0.0) or 0.0
    for row in rows:
        if exploratory is not None and row["id"] == exploratory["id"]:
            continue
        row = question_dict(row)
        interval = as_float(
            (row.get("params") or {}).get("min_interval_seconds"),
            default_interval,
        )
        if interval is None:
            interval = default_interval
        last = parse_moment(row.get("last_run_at"))
        if interval <= 0 or last is None or (now - last).total_seconds() >= interval:
            ready.append(row)
        if len(ready) >= limit:
            break
    return ready


def mark_question(connection, question_id, status=None, ran=False):
    now = iso_now()
    if ran:
        connection.execute(
            "UPDATE questions SET runs=runs+1, last_run_at=?, updated_at=? WHERE id=?",
            (now, now, int(question_id)),
        )
    if status:
        connection.execute(
            "UPDATE questions SET status=?, updated_at=? WHERE id=?",
            (status, now, int(question_id)),
        )
    connection.commit()


def stable_metrics(metrics):
    """Metrics with the clock-driven ones removed, for change detection."""
    if not isinstance(metrics, dict):
        return {}
    return {
        key: value for key, value in metrics.items()
        if key not in VOLATILE_METRIC_KEYS
    }


def finding_changed(existing, finding):
    """Has anything worth a write actually changed?"""
    try:
        stored_metrics = json.loads(existing["metrics_json"])
    except (TypeError, ValueError):
        stored_metrics = {}
    try:
        analysis = existing["analysis"]
        verdict = existing["verdict"]
    except (KeyError, IndexError, TypeError):
        analysis = verdict = None
    if (
        analysis == "relationship_forecast"
        and verdict == VERDICT_MATERIAL
        and stored_metrics.get("predicted_day")
        and stored_metrics.get("predicted_day")
        == (finding.get("metrics") or {}).get("predicted_day")
    ):
        # One warning per predicted day: the passage of time does not make it
        # a new finding.
        return False
    if stable_metrics(stored_metrics) != stable_metrics(finding.get("metrics") or {}):
        return True
    if (existing["window_start"], existing["window_end"]) != (
        finding.get("window_start"), finding.get("window_end")
    ):
        return True
    if as_int(existing["sample_size"], 0) != as_int(finding.get("sample_size"), 0):
        return True
    if (existing["open_question"] or None) != (finding.get("open_question") or None):
        return True
    for column, key in (("options_json", "options"), ("limitations_json", "limitations")):
        try:
            stored = json.loads(existing[column])
        except (TypeError, ValueError):
            stored = []
        if stored != (finding.get(key) or []):
            return True
    return False


def store_finding(connection, finding):
    """Store a finding, and leave the row untouched when nothing changed."""
    now = iso_now()
    fingerprint = digest({
        "subject": finding.get("subject"),
        "analysis": finding.get("analysis"),
        # Two questions may share a subject and an analysis while asking about
        # different channels. Without the scope they would overwrite each other.
        "scope": finding.get("scope") or "",
        "verdict": finding.get("verdict"),
        "headline": finding.get("headline") or {},
    })
    payload = (
        finding.get("question_id"), finding.get("subject") or "",
        finding.get("analysis") or "", finding.get("claim") or "",
        finding.get("method") or "", finding.get("window_start"),
        finding.get("window_end"), as_int(finding.get("sample_size"), 0) or 0,
        finding.get("verdict"), as_float(finding.get("confidence"), 0.0) or 0.0,
        json_text(finding.get("metrics") or {}),
        json_text(finding.get("limitations") or []),
        json_text(finding.get("options") or []),
        json_text(finding.get("evidence") or []),
        finding.get("open_question"),
    )
    existing = connection.execute(
        "SELECT * FROM findings WHERE fingerprint=?", (fingerprint,)
    ).fetchone()
    if existing and existing["status"] == "superseded":
        # The question has come back to a conclusion it had left: this is its
        # current answer again, not history.
        connection.execute(
            "UPDATE findings SET status='open', updated_at=? WHERE fingerprint=?",
            (now, fingerprint),
        )
        connection.commit()
        existing = connection.execute(
            "SELECT * FROM findings WHERE fingerprint=?", (fingerprint,)
        ).fetchone()
    if existing and not finding_changed(existing, finding):
        # Same conclusion, same evidence window, same numbers that mean
        # anything. Leave the row alone.
        record = finding_dict(existing)
        record["created"] = False
        record["changed"] = False
        return record
    if existing:
        connection.execute(
            """
            UPDATE findings SET question_id=?, subject=?, analysis=?, claim=?,
                method=?, window_start=?, window_end=?, sample_size=?, verdict=?,
                confidence=?, metrics_json=?, limitations_json=?, options_json=?,
                evidence_json=?, open_question=?, updated_at=?
            WHERE fingerprint=?
            """,
            payload + (now, fingerprint),
        )
        connection.commit()
        row = connection.execute(
            "SELECT * FROM findings WHERE fingerprint=?", (fingerprint,)
        ).fetchone()
        record = finding_dict(row)
        record["created"] = False
        record["changed"] = True
        return record
    try:
        connection.execute(
            """
            INSERT INTO findings(
                question_id, subject, analysis, claim, method, window_start,
                window_end, sample_size, verdict, confidence, metrics_json,
                limitations_json, options_json, evidence_json, open_question,
                status, fingerprint, created_at, updated_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            payload + ("open", fingerprint, now, now),
        )
        connection.commit()
    except sqlite3.IntegrityError:
        # Another writer inserted the same fingerprint between our select and
        # insert. Fall back to the existing-row path instead of aborting a cycle.
        connection.rollback()
        return store_finding(connection, finding)
    row = connection.execute(
        "SELECT * FROM findings WHERE fingerprint=?", (fingerprint,)
    ).fetchone()
    record = finding_dict(row)
    record["created"] = True
    record["changed"] = True
    return record


def supersede_findings(connection, question_id, current_id):
    """Retire a question's earlier open answers once it has a newer one.

    A finding is keyed by its verdict, so a question whose answer changes
    leaves the old row behind. Left open, a conclusion the board itself has
    overturned would still be delivered as current. Writes only when such a
    row exists.
    """
    stale = connection.execute(
        "SELECT 1 FROM findings WHERE question_id=? AND id!=? AND status='open' LIMIT 1",
        (int(question_id), int(current_id)),
    ).fetchone()
    if stale is None:
        return 0
    # The timestamp stays: it says when the conclusion was last reached, and a
    # retired row must not look like the newest one.
    cursor = connection.execute(
        "UPDATE findings SET status='superseded' "
        "WHERE question_id=? AND id!=? AND status='open'",
        (int(question_id), int(current_id)),
    )
    connection.commit()
    return int(cursor.rowcount or 0)


def set_current_finding(connection, question_id, finding_id):
    """Record a question's current answer; writes only when it changes."""
    row = connection.execute(
        "SELECT current_finding_id FROM questions WHERE id=?", (int(question_id),),
    ).fetchone()
    if row is None or row["current_finding_id"] == int(finding_id):
        return
    connection.execute(
        "UPDATE questions SET current_finding_id=? WHERE id=?",
        (int(finding_id), int(question_id)),
    )
    connection.commit()


def current_finding_row(connection, question_id):
    """The finding that answers a question now.

    The recorded answer when there is one; for questions last run before it was
    recorded, the most recently updated finding that has not been retired.
    """
    columns = {row[1] for row in connection.execute("PRAGMA table_info(questions)")}
    if "current_finding_id" in columns:
        row = connection.execute(
            "SELECT f.* FROM findings f JOIN questions q ON q.current_finding_id=f.id "
            "WHERE q.id=?", (int(question_id),),
        ).fetchone()
        if row is not None:
            return row
    return connection.execute(
        "SELECT * FROM findings WHERE question_id=? AND status!='superseded' "
        "ORDER BY updated_at DESC, id DESC LIMIT 1", (int(question_id),),
    ).fetchone()


def question_declined(connection, question_id):
    """Did a person refuse a finding of this question?"""
    return connection.execute(
        "SELECT 1 FROM decisions d JOIN findings f ON f.id=d.finding_id "
        "WHERE f.question_id=? AND d.decision='rejected' LIMIT 1",
        (int(question_id),),
    ).fetchone() is not None


def reopen_retired_question(connection, question_id):
    """Reopen a question that was closed only because nobody declared it.

    A pack that cannot read its configuration for one cycle declares nothing,
    and its standing questions are closed as withdrawn. When the pack declares
    them again they must come back; a question a person refused must not.
    """
    row = connection.execute(
        "SELECT status FROM questions WHERE id=?", (int(question_id),),
    ).fetchone()
    if row is None or row["status"] != QUESTION_CLOSED:
        return False
    if question_declined(connection, question_id):
        return False
    mark_question(connection, question_id, status=QUESTION_OPEN)
    return True


def list_findings(connection, subject=None, verdict=None, limit=20):
    clauses = []
    values = []
    if subject:
        clauses.append("subject=?")
        values.append(subject)
    if verdict:
        clauses.append("verdict=?")
        values.append(verdict)
    query = "SELECT * FROM findings"
    if clauses:
        query += " WHERE " + " AND ".join(clauses)
    query += " ORDER BY updated_at DESC LIMIT ?"
    values.append(int(limit))
    return [finding_dict(row) for row in connection.execute(query, values)]


def reportable_findings(connection, subject=None, limit=20):
    """Open material findings that need a person, filtered before the limit."""
    clauses = ["verdict=?", "status='open'"]
    values = [VERDICT_MATERIAL]
    if subject:
        clauses.append("subject=?")
        values.append(subject)
    results = []
    query = "SELECT * FROM findings WHERE " + " AND ".join(clauses) + \
        " ORDER BY updated_at DESC, id DESC"
    for row in connection.execute(query, values):
        item = finding_dict(row)
        if autonomous_only_finding(item):
            continue
        results.append(item)
        if len(results) >= int(limit):
            break
    return results


def finding_by_id(connection, finding_id):
    row = connection.execute(
        "SELECT * FROM findings WHERE id=?", (int(finding_id),)
    ).fetchone()
    return finding_dict(row) if row else None


def mark_finding(connection, finding_id, status):
    connection.execute(
        "UPDATE findings SET status=?, updated_at=? WHERE id=?",
        (status, iso_now(), int(finding_id)),
    )
    connection.commit()


DEEPER_ANALYSIS_OPTION = "deeper_analysis"
DEEPER_ANALYSIS_FACTOR = 4

MEASUREMENT_TASK_OPTION = "run_measurement_task"
DEFAULT_DRAFTS_DIR = "/root/.picoclaw/workspace/research/task_drafts"
MAX_TASK_ITERATIONS = 52
MIN_TASK_INTERVAL_SECONDS = 300


def yaml_scalar(value):
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            return "null"
        return str(value)
    text = str(value)
    if text == "" or text.strip() != text or any(
        character in text
        for character in ":#{}[],&*?|-<>=!%@`\"'\n\r\t\\"
    ):
        escaped = (
            text.replace("\\", "\\\\").replace('"', '\\"')
            .replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t")
        )
        return '"' + escaped + '"'
    return text


def measurement_task_yaml(finding, spec):
    """A bounded task a person can read, then enable — never enabled here.

    Written as `status: template`, which the executor does not run. Promotion is
    a human act, and that is the whole point of drafting rather than starting.
    """
    identifier = re.sub(r"[^a-z0-9_]+", "_", f"study_{finding.get('analysis')}_{finding.get('id')}".lower())
    skill = str(spec.get("skill") or "research_agent")
    if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", skill):
        raise ValueError(f"unsafe skill name: {skill}")
    interval = max(
        MIN_TASK_INTERVAL_SECONDS,
        as_int(spec.get("interval_sec"), 604800) or 604800,
    )
    iterations = max(
        1, min(MAX_TASK_ITERATIONS, as_int(spec.get("max_iterations"), 8) or 8),
    )
    journal = str(spec.get("journal_path") or f"/tmp/monitors/{identifier}.jsonl")
    journal = journal.replace("\r", " ").replace("\n", " ").strip()
    parameters = dict(spec.get("params") or {})
    parameters.setdefault("skill_name", skill)
    claim = " ".join(str(finding.get("claim") or "").split())
    timeout = max(1, as_int(spec.get("timeout"), 120) or 120)
    lines = [
        f"- id: {identifier}",
        f"  name: {yaml_scalar(spec.get('name') or finding.get('claim') or identifier)}",
        "  priority: 3",
        # A draft is never runnable. A person promotes it to `pending`.
        "  status: template",
        f"  # Drafted by research-agent from finding {finding.get('id')}"
        f" ({finding.get('analysis')}), after a human agreed it was worth measuring.",
        f"  # Question: {claim[:160]}",
        "  steps:",
        "    - id: measure",
        "      action: call_skill",
        "      parameters:",
    ]
    for key, value in sorted(parameters.items()):
        lines.append(f"        {yaml_scalar(key)}: {yaml_scalar(value)}")
    lines.extend([
        "      expect:",
        "        status: success",
        f"      timeout: {timeout}",
        "      on_fail: continue",
        "      repeat:",
        f"        interval_sec: {interval}",
        f"        max_iterations: {iterations}",
        f"        journal_path: {yaml_scalar(journal)}",
        "        continue_on_fail: true",
        "  success_criteria:",
        f"    - {yaml_scalar('test -f ' + journal)}",
        "",
    ])
    return "\n".join(lines)


def default_measurement_spec(finding, question):
    """Re-test the same question on data collected after it was asked.

    A relationship found in the record it was discovered in has not been
    confirmed; it has been described. Re-running it prospectively, weekly, is
    the cheapest honest next experiment and needs no new hardware.
    """
    if not question:
        return None
    return {
        "name": f"Prospective check: {finding.get('claim') or question.get('claim')}",
        "skill": "research_agent",
        "params": {
            "mode": "investigate",
            # The frozen test on later observations where there is one.
            "question_id": int(question.get("confirmation_id") or question["id"]),
        },
        "interval_sec": 7 * 24 * 3600,
        "max_iterations": 8,
        "timeout": 120,
    }


FORECAST_OPTION = "forecast_from_relationship"


def forecast_from_relationship(connection, finding, question):
    """Point a confirmed relationship forwards.

    Understanding becomes anticipation here, and only here: the forecast
    question carries the evidence of the relationship a person accepted — its
    lag, its strength, its sample — so every warning it later produces states
    the reason it exists.
    """
    if not question or question.get("analysis") != "lagged_association":
        return None
    params = question.get("params") or {}
    metrics = finding.get("metrics") or {}
    lag = metrics.get("strongest_lag_days")
    if lag is None:
        return None
    driver = dict(params.get("driver") or {})
    if metrics.get("driver_hours"):
        driver["hours"] = metrics["driver_hours"]
    response = metrics.get("response") or (params.get("response") or {}).get("label")
    return open_question(
        connection,
        question["subject"],
        f"{metrics.get('driver') or 'the driver'} ran high, so "
        f"{response or 'the response'} is expected {lag} days later",
        "relationship_forecast",
        {
            "driver": driver,
            "lag_days": int(lag),
            "relationship": {
                "response": response,
                "response_hours": metrics.get("response_hours"),
                "rho": metrics.get("strongest_rho"),
                "samples": finding.get("sample_size"),
                "finding_id": finding.get("id"),
            },
            # Frequent enough to catch a crossing while the warning still has
            # lead time, cheap enough that it never competes with sampling.
            "min_interval_seconds": 6 * 3600,
        },
        source=SOURCE_OPERATOR,
        origin=f"forecast:{finding.get('id')}",
        priority=70,
    )


SKILL_CANDIDATE_OPTION = "draft_model_skill"
MIN_CANDIDATE_SOURCES = 1


def skill_candidate_manifest(finding, spec, sources):
    """A skill that does not run yet, and says so in its own front matter.

    A disease model is not a sensor driver. Its output becomes treatment
    advice, so the draft carries its sources, its unvalidated status, and the
    checks it must pass before anybody promotes it.
    """
    name = re.sub(r"[^a-z0-9_]+", "_", str(spec.get("name") or "").strip().lower())
    if not name or not re.match(r"^[a-z][a-z0-9_]*$", name):
        raise ValueError(f"unsafe skill name: {spec.get('name')!r}")
    lines = [
        "---",
        f"name: {name.replace('_', '-')}",
        "exec_type: shell",
        "command: ./run.sh",
        "input_format: stdin",
        "output_format: json",
        "timeout: 60",
        # The lifecycle flag the executor and the operator both read.
        "status: draft",
        "requires_validation: true",
        "requires_human_promotion: true",
        "---",
        f"# {spec.get('title') or name} (DRAFT — not validated, not installed)",
        "",
        "This is a candidate skill drafted by research-agent after a human agreed "
        "the underlying model was worth writing down. It has not been validated "
        "against this field, and it must not be used for advice until it is.",
        "",
        "## Why it was drafted",
        "",
        f"- finding: {finding.get('id')} ({finding.get('analysis')})",
        f"- claim: {str(finding.get('claim') or '').strip()}",
        f"- verdict at drafting: {finding.get('verdict')}",
        "",
        "## Published sources",
        "",
    ]
    for source in sources:
        title = str(source.get("title") or "source").replace("\n", " ")[:200]
        url = str(source.get("url") or "").replace("\n", " ")[:400]
        lines.append(f"- {title} — {url}")
    lines.extend([
        "",
        "A source is a candidate reference, not a validated model for this field.",
        "",
        "## Before this may be promoted",
        "",
        "1. Its inputs must exist on this board, with stated units and coverage.",
        "2. It must be run against confirmed local outcomes and its error reported.",
        "3. A registered-product or treatment claim must never come from this skill",
        "   alone; product selection stays on the two-step confirmation route.",
        "4. `validate-skill` must pass, and a person must promote it explicitly.",
        "",
        "Until then it emits nothing and is not registered as a capability.",
        "",
    ])
    return "\n".join(lines), name


def _safe_draft_path(path):
    target = Path(os.path.abspath(str(path)))
    current = Path(target.anchor or "/")
    for index, part in enumerate(target.parts[1:]):
        current = current / part
        if os.path.lexists(current):
            info = os.lstat(current)
            if stat.S_ISLNK(info.st_mode):
                if index == 0 and current in {Path("/tmp"), Path("/var")}:
                    continue
                raise ValueError(f"draft path must not contain symlinks: {current}")
            if current != target and not stat.S_ISDIR(info.st_mode):
                raise ValueError(f"draft parent is not a directory: {current}")
            if current == target and not stat.S_ISREG(info.st_mode):
                raise ValueError(f"draft file is not a regular file: {current}")
        elif current == target:
            break
        else:
            os.mkdir(current, 0o700)
    return target


def _write_draft_text(path, content):
    target = _safe_draft_path(path)
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(target), flags, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"draft file is not a regular file: {target}")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            fd = None
            handle.write(content)
    finally:
        if fd is not None:
            os.close(fd)
    return target


def draft_skill_candidate(connection, finding, drafts_dir=None, spec=None):
    """Write an unvalidated candidate skill, sources attached.

    Refuses without published sources: a model nobody has written down is a
    hypothesis, and this route is for putting literature into a testable shape,
    not for inventing agronomy.
    """
    spec = dict(spec or {})
    sources = spec.get("sources")
    if not sources:
        # Fall back to the research sources already stored for this subject.
        rows = connection.execute(
            "SELECT s.title AS title, s.url AS url FROM research_sources s "
            "JOIN research_requests r ON r.id = s.request_id ORDER BY s.id DESC LIMIT 5"
        ).fetchall() if _has_research_tables(connection) else []
        sources = [{"title": row["title"], "url": row["url"]} for row in rows]
    if len(sources) < MIN_CANDIDATE_SOURCES:
        return {
            "drafted": False,
            "reason": (
                "no published source is attached; a disease model must come from "
                "literature before it can be drafted as a skill"
            ),
        }
    directory = Path(drafts_dir or DEFAULT_DRAFTS_DIR) / "skill_candidates"
    try:
        content, name = skill_candidate_manifest(finding, spec, sources)
        target = directory / name
        _write_draft_text(target / "SKILL.md", content)
    except (OSError, ValueError) as exc:
        return {"drafted": False, "reason": str(exc)}
    return {
        "drafted": True,
        "path": str(target / "SKILL.md"),
        "status": "draft",
        "sources": len(sources),
        "note": (
            "Drafted only. It is not installed, not registered, and emits nothing. "
            "Validation and promotion are separate human acts."
        ),
    }


def _has_research_tables(connection):
    row = connection.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='research_sources'"
    ).fetchone()
    return bool(row)


def draft_measurement_task(connection, finding, drafts_dir=None, spec=None):
    """Write the drafted study to disk and return where it went."""
    question = None
    if finding.get("question_id"):
        row = connection.execute(
            "SELECT * FROM questions WHERE id=?", (finding["question_id"],)
        ).fetchone()
        question = question_dict(row) if row else None
        confirmation = connection.execute(
            "SELECT id FROM questions WHERE origin=?", (f"confirm:{finding['question_id']}",)
        ).fetchone()
        if question and confirmation:
            question["confirmation_id"] = confirmation["id"]
    spec = spec or (question or {}).get("params", {}).get("measurement_task") \
        or default_measurement_spec(finding, question)
    if not spec:
        return {"drafted": False, "reason": "no measurement is defined for this finding"}
    directory = Path(drafts_dir or DEFAULT_DRAFTS_DIR)
    try:
        content = measurement_task_yaml(finding, spec)
        name = re.sub(r"[^a-z0-9_]+", "_", f"study_{finding.get('analysis')}_{finding.get('id')}".lower())
        path = directory / f"{name}.yaml"
        _write_draft_text(path, content)
    except (OSError, ValueError) as exc:
        return {"drafted": False, "reason": str(exc)}
    return {
        "drafted": True,
        "path": str(path),
        "status": "template",
        "note": "Drafted only. Promote it to status: pending to let the executor run it.",
    }


def source_holders(params):
    """Every source declaration inside a question's params."""
    params = params or {}
    holders = []
    for key in ("source", "primary", "reference", "alerts", "outcomes",
                "events", "local_source"):
        holder = params.get(key)
        if isinstance(holder, dict):
            holders.append(holder)
    for key in ("driver", "response"):
        spec = params.get(key)
        if not isinstance(spec, dict):
            continue
        nested = spec.get("source")
        if isinstance(nested, dict):
            holders.append(nested)
        elif "kind" in spec:
            holders.append(spec)
    return holders


def widen_source(holder, factor=DEEPER_ANALYSIS_FACTOR):
    """Multiply a source's own record cap by ``factor``."""
    kind = str(holder.get("kind") or "journal")
    if kind == "sqlite":
        holder["limit"] = (as_int(holder.get("limit"), 2000) or 2000) * factor
    elif kind == "glob":
        holder["limit"] = (as_int(holder.get("limit"), 400) or 400) * factor
    elif kind in {"skill", "inline"}:
        holder["limit"] = (as_int(holder.get("limit"), 400) or 400) * factor
        holder["max_lines"] = (as_int(holder.get("max_lines"), 400) or 400) * factor
    else:
        holder["max_lines"] = (as_int(holder.get("max_lines"), 400) or 400) * factor
        holder["max_bytes"] = (
            as_int(holder.get("max_bytes"), 256 * 1024) or 256 * 1024
        ) * factor


def widen_question(connection, question, factor=DEEPER_ANALYSIS_FACTOR):
    """Open the same question again over a wider window.

    The board invokes this itself when the first-pass finding calls only for
    more local computation: same analysis, more evidence, its own time. It is
    a new question rather than a mutation of the old one, so the narrow
    conclusion and the wide one stay separately available.
    """
    params = json.loads(json.dumps(question.get("params") or {}))
    widened = False
    for holder in source_holders(params):
        if not isinstance(holder, dict) or not holder:
            continue
        widen_source(holder, factor)
        widened = True
    if not widened:
        return None
    params["depth"] = "extended"
    return open_question(
        connection,
        question["subject"],
        f"{question['claim']} (over a wider window)",
        question["analysis"],
        params,
        source=SOURCE_OPERATOR,
        origin=f"deeper_analysis:{question['id']}",
        priority=min(100, (as_int(question.get("priority"), 50) or 50) + 10),
    )


def record_external_decision(connection, subject, analysis, decision, option_id=None,
                             note=None, source="adapter"):
    """Record an answer a person gave through an adapter, not through the engine.

    Vineyard Guard delivers findings over Telegram and stores the reply in its
    own memory. Without this echo the engine would never learn that its
    questions are being declined, and the one loop that makes it stop asking
    would be blind.
    """
    now = iso_now()
    connection.execute(
        "INSERT INTO decisions(finding_id, subject, analysis, decision, option_id,"
        " note, source, created_at) VALUES(?,?,?,?,?,?,?,?)",
        (None, subject, analysis, decision, option_id, note, source, now),
    )
    connection.commit()
    return {
        "subject": subject, "analysis": analysis, "decision": decision,
        "option_id": option_id, "recorded_at": now,
    }


def record_decision(connection, finding_id, decision, option_id=None, note=None,
                    source="human", drafts_dir=None):
    """Store what the human decided, and honour a refusal as an answer.

    A decision must be one of the known answers, and an option must be one the
    finding actually offered: a typo or invented option id is refused rather
    than recorded as a successful reply. Accepting a finding that offers a
    choice requires naming the chosen option so acceptance cannot silently do
    nothing.
    """
    finding = finding_by_id(connection, finding_id)
    if not finding:
        return None
    finding_status = str(finding.get("status") or "open").strip().lower()
    if finding_status not in {"open", "deferred"}:
        raise ValueError(
            f"finding {finding['id']} is {finding_status} and is no longer open"
        )
    decision = str(decision or "").strip().lower()
    if decision not in DECISIONS:
        raise ValueError("decision must be one of: " + ", ".join(DECISIONS))
    offered = option_ids(finding)
    chosen = None if option_id is None else str(option_id).strip()
    if chosen == "":
        chosen = None
    if chosen is not None and chosen not in offered:
        offered_text = ", ".join(sorted(offered)) if offered else "none"
        raise ValueError(
            f"option_id {chosen!r} is not offered by finding {finding['id']} "
            f"(offered options: {offered_text})"
        )
    if chosen is None and decision == "accepted" and offered:
        raise ValueError(
            "an accepted decision requires option_id to be one of the finding's "
            "offered options: " + ", ".join(sorted(offered))
        )
    option_id = chosen
    now = iso_now()
    connection.execute(
        "INSERT INTO decisions(finding_id, subject, analysis, decision, option_id,"
        " note, source, created_at) VALUES(?,?,?,?,?,?,?,?)",
        (
            finding["id"], finding.get("subject"), finding.get("analysis"),
            decision, option_id, note, source, now,
        ),
    )
    status = {
        "accepted": "accepted", "rejected": "declined",
        "deferred": "deferred", "corrected": "corrected",
    }.get(decision, "answered")
    connection.execute(
        "UPDATE findings SET status=?, updated_at=? WHERE id=?",
        (status, now, finding["id"]),
    )
    follow_up = None
    drafted = None
    if decision == "accepted" and option_id == MEASUREMENT_TASK_OPTION:
        # The human agreed the hypothesis is worth measuring. That authorizes a
        # draft study, not a running one.
        drafted = draft_measurement_task(connection, finding, drafts_dir)
    if decision == "accepted" and option_id == SKILL_CANDIDATE_OPTION:
        # And agreeing that a published model is worth writing down authorizes
        # a draft skill, not an installed one.
        drafted = draft_skill_candidate(
            connection, finding, drafts_dir, (finding.get("metrics") or {}).get("skill_candidate"),
        )
    if finding.get("question_id") and decision in {"accepted", "rejected"}:
        asked = question_by_id(connection, finding["question_id"]) or {}
        # A person answers the finding in front of them. A standing study (this
        # month against earlier ones) goes on either way: the finding carries
        # the answer, and the same conclusion is not raised with them again.
        if not (asked.get("params") or {}).get("recurring"):
            connection.execute(
                "UPDATE questions SET status=?, updated_at=? WHERE id=?",
                (QUESTION_ANSWERED if decision == "accepted" else QUESTION_CLOSED,
                 now, finding["question_id"]),
            )
        if decision == "accepted" and option_id in {DEEPER_ANALYSIS_OPTION, FORECAST_OPTION}:
            row = connection.execute(
                "SELECT * FROM questions WHERE id=?", (finding["question_id"],)
            ).fetchone()
            if row:
                source_question = question_dict(row)
                follow_up = (
                    widen_question(connection, source_question)
                    if option_id == DEEPER_ANALYSIS_OPTION
                    else forecast_from_relationship(connection, finding, source_question)
                )
    connection.commit()
    record = finding_by_id(connection, finding["id"])
    if record is not None and follow_up:
        record["follow_up_question"] = {
            "id": follow_up.get("id"),
            "claim": follow_up.get("claim"),
            "analysis": follow_up.get("analysis"),
        }
    if (
        record is not None
        and decision == "accepted"
        and option_id == DEEPER_ANALYSIS_OPTION
        and not follow_up
    ):
        record["follow_up_error"] = "this finding's evidence cannot be widened"
    if record is not None and drafted:
        record["drafted_task"] = drafted
    return record


def option_ids(finding):
    return {
        str(option.get("id"))
        for option in (finding.get("options") or [])
        if isinstance(option, dict) and option.get("id")
    }


def autonomous_only_finding(finding):
    """True when the only offered next step is more local computation."""
    ids = option_ids(finding)
    return bool(ids) and ids <= {DEEPER_ANALYSIS_OPTION}


def can_autonomously_deepen(question, finding):
    """A first-pass finding may widen itself once without asking a person."""
    if finding.get("verdict") != VERDICT_MATERIAL or not autonomous_only_finding(finding):
        return False
    params = question.get("params") or {}
    if params.get("depth") == "extended":
        return False
    return any(isinstance(holder, dict) and holder for holder in source_holders(params))


# ---------------------------------------------------------------------------
# Watches: a future action the human confirmed once
# ---------------------------------------------------------------------------

def arm_watch(connection, subject, analysis, trigger_verdicts=(VERDICT_MATERIAL,),
              question_id=None, note=None, armed_by="human", expires_days=180):
    now = iso_now()
    expires = (utcnow() + dt.timedelta(days=as_int(expires_days, 180) or 180)).isoformat()
    connection.execute(
        """
        INSERT INTO watches(
            subject, analysis, question_id, trigger_verdicts, note, armed_by,
            expires_at, status, created_at, updated_at
        ) VALUES(?,?,?,?,?,?,?,?,?,?)
        """,
        (
            subject, analysis, question_id, json_text(list(trigger_verdicts)),
            note, armed_by, expires, "armed", now, now,
        ),
    )
    connection.commit()
    row = connection.execute("SELECT * FROM watches ORDER BY id DESC LIMIT 1").fetchone()
    return dict(row)


def armed_watches(connection, subject=None, analysis=None):
    clauses = ["status='armed'"]
    values = []
    if subject:
        clauses.append("subject=?")
        values.append(subject)
    if analysis:
        clauses.append("analysis=?")
        values.append(analysis)
    rows = connection.execute(
        "SELECT * FROM watches WHERE " + " AND ".join(clauses) + " ORDER BY id",
        values,
    ).fetchall()
    now = utcnow()
    live = []
    for row in rows:
        expires = parse_moment(row["expires_at"])
        if expires and expires < now:
            connection.execute(
                "UPDATE watches SET status='expired', updated_at=? WHERE id=?",
                (iso_now(), row["id"]),
            )
            continue
        live.append(dict(row))
    connection.commit()
    return live


def trigger_watches(connection, finding):
    """Return the watches this finding satisfies, and disarm them."""
    triggered = []
    for watch in armed_watches(connection, finding.get("subject"), finding.get("analysis")):
        try:
            verdicts = json.loads(watch["trigger_verdicts"])
        except (TypeError, ValueError):
            verdicts = [VERDICT_MATERIAL]
        if finding.get("verdict") not in verdicts:
            continue
        now = iso_now()
        connection.execute(
            "UPDATE watches SET status='triggered', triggered_at=?, updated_at=? WHERE id=?",
            (now, now, watch["id"]),
        )
        watch["triggered_at"] = now
        triggered.append(watch)
    connection.commit()
    return triggered


# ---------------------------------------------------------------------------
# Packs
# ---------------------------------------------------------------------------

def load_module(path, name):
    spec = importlib.util.spec_from_file_location(name, str(path))
    if not spec or not spec.loader:
        return None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def discover_pack_paths(pack_dirs):
    """Find `pack.py` files: one per domain, in any configured directory.

    Symlinked directories and pack files are skipped: discovery must not
    follow a link out of the configured root into code nobody approved.
    """
    paths = []
    for directory in pack_dirs:
        raw = str(directory or "").strip()
        if not raw or raw == ".":
            continue
        base = Path(raw)
        if base.is_symlink() or not base.is_dir():
            continue
        candidate = base / "pack.py"
        if not candidate.is_symlink() and candidate.is_file():
            paths.append(candidate)
            continue
        for child in sorted(base.iterdir()):
            if child.is_symlink() or not child.is_dir():
                continue
            nested = child / "pack.py"
            if not nested.is_symlink() and nested.is_file():
                paths.append(nested)
    return paths


def load_packs(pack_dirs, errors=None):
    """Import every discovered pack and return its declaration.

    A pack is a module exposing `PACK = {"name", "subjects", "analyses", ...}`.
    A pack that fails to import is reported, never fatal: one broken domain must
    not stop the board from researching the others.
    """
    packs = []
    seen_names = set()
    for index, path in enumerate(discover_pack_paths(pack_dirs)):
        try:
            module = load_module(path, f"nora_research_pack_{index}_{path.parent.name}")
            declaration = dict(getattr(module, "PACK", {}) or {})
        except Exception as exc:  # a pack is third-party code
            if errors is not None:
                errors.append({"pack": str(path), "error": str(exc)})
            continue
        name = str(declaration.get("name") or "").strip()
        if not name or name in seen_names:
            continue
        seen_names.add(name)
        declaration["name"] = name
        declaration["module"] = module
        declaration["path"] = str(path)
        packs.append(declaration)
    return packs


def build_registry(packs, builtin_analyses=None):
    """Map analysis name -> callable, builtins first, packs may add their own."""
    registry = dict(builtin_analyses or {})
    for pack in packs:
        for name, function in (pack.get("analyses") or {}).items():
            registry[f"{pack['name']}.{name}" if "." not in name else name] = function
    return registry


def pack_context(pack, base_context):
    context = dict(base_context)
    context["pack"] = pack.get("name")
    context.update(pack.get("context") or {})
    return context


# ---------------------------------------------------------------------------
# Cycle
# ---------------------------------------------------------------------------

def journal_finding(journal_path, finding, only_when_changed=True):
    """Append a finding to the nora evidence journal in executor format.

    A conclusion restated every hour is not a second discovery, and the journal
    lives on the same flash card as everything else, so an unchanged finding is
    not written again.
    """
    if not journal_path:
        return False
    if only_when_changed and finding.get("changed") is False:
        return False
    entry = {
        "id": f"research-{finding.get('id')}",
        "timestamp": finding.get("updated_at") or iso_now(),
        "task_id": "autonomous_research",
        "task_name": finding.get("analysis"),
        "hypothesis_ref": finding.get("claim"),
        "verdict": {
            VERDICT_MATERIAL: "open",
            VERDICT_NOT_MATERIAL: "immaterial",
            VERDICT_RESOLVED: "resolved",
            VERDICT_INSUFFICIENT: "insufficient",
        }.get(finding.get("verdict"), "unknown"),
        "summary": finding.get("method"),
        "metrics_after": finding.get("metrics") or {},
        "steps_run": 1,
        "steps_passed": 1 if finding.get("verdict") != VERDICT_INSUFFICIENT else 0,
    }
    if finding.get("analysis") == "relationship_forecast":
        predicted = (finding.get("metrics") or {}).get("predicted_day")
        if predicted:
            entry["id"] = f"research-{finding.get('id')}-{predicted}"
    try:
        path = Path(journal_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json_text(entry) + "\n")
    except (OSError, ValueError):
        return False
    return True


def run_question(connection, question, registry, context):
    """Run one question's analysis and store the finding."""
    analysis = registry.get(question["analysis"])
    if not analysis:
        mark_question(connection, question["id"], ran=True)
        return {
            "question_id": question["id"],
            "error": f"unknown analysis: {question['analysis']}",
            "verdict": VERDICT_INSUFFICIENT,
        }
    ctx = dict(context)
    ctx["question"] = question
    ctx["params"] = question.get("params") or {}
    # Some analyses study the board's own record rather than a series.
    ctx["connection"] = connection
    # The question's own words, so a finding is reported as the thing that was
    # asked rather than as the shape of the analysis that answered it.
    ctx["claim"] = question.get("claim")
    ctx["subject"] = question.get("subject")
    try:
        finding = analysis(ctx)
    except Exception as exc:  # analyses are pack code
        mark_question(connection, question["id"], ran=True)
        return {
            "question_id": question["id"],
            "analysis": question["analysis"],
            "error": str(exc),
            "verdict": VERDICT_INSUFFICIENT,
        }
    mark_question(connection, question["id"], ran=True)
    if not finding:
        return {
            "question_id": question["id"],
            "analysis": question["analysis"],
            "verdict": VERDICT_INSUFFICIENT,
            "skipped": True,
        }
    finding.setdefault("subject", question["subject"])
    finding.setdefault("analysis", question["analysis"])
    finding.setdefault("claim", question["claim"])
    finding.setdefault(
        "scope", digest(normalize_params(question.get("params") or {}))[:16],
    )
    finding["question_id"] = question["id"]
    record = store_finding(connection, finding)
    set_current_finding(connection, question["id"], record["id"])
    supersede_findings(connection, question["id"], record["id"])
    # A recurring study (this month against earlier ones) is never finished:
    # its answer is kept current on the question's own interval instead.
    recurring = bool((question.get("params") or {}).get("recurring"))
    if record["verdict"] in {VERDICT_NOT_MATERIAL, VERDICT_RESOLVED} and not recurring:
        mark_question(connection, question["id"], status=QUESTION_ANSWERED)
    record["watches"] = trigger_watches(connection, record)
    # A discovered relationship is tested on later observations without being
    # asked: it is only reading and arithmetic on data the board collects anyway.
    import experiments  # imported here because it builds on this module
    experiments.settle_original(connection, question, record)
    confirmation = experiments.open_confirmation(connection, question, record, context.get("now"))
    if confirmation:
        record["confirmation_question"] = {
            "id": confirmation["id"], "claim": confirmation["claim"],
            "required_pairs": confirmation["params"]["required_pairs"],
        }
    return record


def cycle(connection, registry, context, budget=None, scanners=(), journal_path=None,
          signature=None, idle_recheck_seconds=IDLE_RECHECK_SECONDS, reconcile=None):
    """Reconcile contracts, answer due work, then scan within the remaining budget.

    The cycle is budgeted in questions and wall-clock seconds so that it can be
    scheduled often on a board whose real job is sampling. When the evidence has
    not changed and no never-run backlog remains, it returns without writes.
    An hourly schedule on a quiet board should cost no flash at all.
    """
    limits = dict(DEFAULT_BUDGET)
    limits.update(budget or {})
    # Direct callers (and JSON parameters) may hand in NaN or Infinity. A
    # non-finite deadline would disable the cycle's wall-clock bound entirely.
    for key in ("max_questions", "max_files", "max_lines"):
        value = as_int(limits.get(key), DEFAULT_BUDGET[key])
        limits[key] = DEFAULT_BUDGET[key] if value is None else value
    for key in ("max_seconds", "max_scan_seconds", "min_interval_seconds"):
        value = as_float(limits.get(key), DEFAULT_BUDGET[key])
        limits[key] = DEFAULT_BUDGET[key] if value is None else value
    for key in ("max_pair_checks",):
        if key in limits:
            value = as_int(limits[key], None)
            if value is None:
                limits.pop(key)
            else:
                limits[key] = value
    skip_reason = None
    if limits["max_questions"] <= 0 or limits["max_seconds"] <= 0:
        skip_reason = "no investigation budget"
    elif signature is not None:
        needed, reason = cycle_needed(
            connection, signature, idle_recheck_seconds, context.get("now"),
        )
        if not needed:
            skip_reason = reason
    if skip_reason:
        return {
            "skipped": True, "reason": skip_reason, "raised": [], "seen": 0,
            "investigated": [], "reportable": [], "autonomous_follow_ups": [],
            "elapsed_seconds": 0.0,
            "budget": limits, "wrote": False,
        }
    started = time.monotonic()
    deadline = started + float(limits["max_seconds"])
    context = dict(context, limits={
        **(context.get("limits") or {}), **limits,
        "deadline_monotonic": deadline,
    })
    had_backlog = has_uninvestigated_questions(connection)
    # Contract changes can retire queued work. Reconcile before selecting it,
    # independently of the expensive discovery scans deferred during backlog.
    if reconcile is not None and (
        signature is None or meta_get(connection, "evidence_signature") != signature
    ):
        reconcile(connection, context, context["limits"])
    raised = []
    investigated = []
    reportable = []
    autonomous_follow_ups = []
    attempted = set()

    def investigate(questions):
        pending = [(question, None) for question in questions]
        while pending and len(investigated) < int(limits["max_questions"]):
            if time.monotonic() >= deadline:
                break
            question, follow_up_of = pending.pop(0)
            if question["id"] in attempted:
                continue
            attempted.add(question["id"])
            try:
                record = run_question(connection, question, registry, context)
            except Exception as exc:  # a failed investigation must not abort the cycle
                record = {
                    "question_id": question["id"],
                    "analysis": question["analysis"],
                    "error": str(exc),
                    "verdict": VERDICT_INSUFFICIENT,
                }
            if follow_up_of is not None:
                record["autonomous_follow_up_of"] = follow_up_of
            investigated.append(record)
            if record.get("id"):
                journal_finding(journal_path, record)
            if can_autonomously_deepen(question, record):
                stored = record_decision(
                    connection,
                    record["id"],
                    "accepted",
                    option_id=DEEPER_ANALYSIS_OPTION,
                    note="The board widened this analysis automatically before involving a person.",
                    source="autonomous_research",
                )
                follow_up = (stored or {}).get("follow_up_question") or {}
                if follow_up.get("id"):
                    autonomous_follow_ups.append({
                        "finding_id": record["id"],
                        "question_id": follow_up["id"],
                        "analysis": follow_up.get("analysis"),
                    })
                    wider_question = question_by_id(connection, follow_up["id"])
                    if wider_question:
                        # Follow-ups share the question budget and cannot take
                        # the slots already allocated to other due questions.
                        pending.append((wider_question, record["id"]))
                continue
            if (
                record.get("verdict") in REPORTABLE_VERDICTS
                and record.get("id")
                and not autonomous_only_finding(record)
            ):
                reportable.append(record)

    # Existing work runs before any scanner can consume the wall-clock budget.
    ready = due_questions(
        connection, limit=int(limits["max_questions"]),
        min_interval_seconds=float(limits.get("min_interval_seconds") or 0),
    )
    investigate(ready)
    scanners_run = 0
    if not had_backlog and time.monotonic() < deadline:
        refresh_policy(connection)
        scan_deadline = min(
            deadline,
            time.monotonic() + max(0.0, min(
                float(limits["max_scan_seconds"]), float(limits["max_seconds"]) / 4,
            )),
        )
        for scanner in scanners:
            remaining = scan_deadline - time.monotonic()
            if remaining <= 0:
                break
            scan_limits = dict(context["limits"], max_seconds=remaining,
                               deadline_monotonic=scan_deadline)
            scan_context = dict(context, limits=scan_limits)
            try:
                raised.extend(scanner(connection, scan_context, scan_limits) or [])
            except Exception as exc:
                raised.append({"scanner": getattr(scanner, "__name__", "scanner"), "error": str(exc)})
            scanners_run += 1
        # Scanners are cooperative callbacks. If one overruns, its new questions
        # become backlog and run before scanning on the next invocation.
        if len(investigated) < int(limits["max_questions"]):
            investigate(due_questions(
                connection, limit=int(limits["max_questions"]),
                min_interval_seconds=float(limits.get("min_interval_seconds") or 0),
            ))
    if signature is not None:
        meta_set(connection, "evidence_signature", signature)
        meta_set(connection, "last_cycle_at", iso_now())
    return {
        # Only genuinely new questions are news. A scan that recognises the same
        # shape again has raised nothing.
        "raised": [
            item for item in raised
            if item.get("created") is not False or item.get("error")
        ],
        "seen": len(raised),
        "investigated": investigated,
        "reportable": reportable,
        "autonomous_follow_ups": autonomous_follow_ups,
        "scanners_run": scanners_run,
        "scan_deferred": had_backlog,
        "elapsed_seconds": round(time.monotonic() - started, 3),
        "budget": limits,
        "skipped": False,
    }


STUDY_ANALYSES = ("period_comparison", "explain_difference", "daily_completeness")


def study_results(connection, subject=None, analyses=STUDY_ANALYSES):
    """The current answer of every standing study, one row per question.

    A study is re-run on its own interval and its verdict may change between
    runs, which leaves older rows behind. A report wants only the latest answer
    to each question it still asks.
    """
    marks = ",".join("?" for _ in analyses)
    query = (
        f"SELECT id, subject, analysis, claim, params_json FROM questions "
        f"WHERE status=? AND analysis IN ({marks})"
    )
    values = [QUESTION_OPEN, *analyses]
    if subject:
        query += " AND subject=?"
        values.append(subject)
    results = []
    for question in connection.execute(query + " ORDER BY priority DESC, id", values).fetchall():
        row = current_finding_row(connection, question["id"])
        if row is None:
            continue
        finding = finding_dict(row)
        try:
            params = json.loads(question["params_json"] or "{}")
        except ValueError:
            params = {}
        results.append({
            "question_id": question["id"],
            "finding_id": finding.get("id"),
            "subject": question["subject"],
            "analysis": question["analysis"],
            "claim": question["claim"],
            "study": params.get("study"),
            "comparison": params.get("comparison"),
            "entity": params.get("entity"),
            "entities": params.get("entities"),
            "verdict": finding.get("verdict"),
            "confidence": finding.get("confidence"),
            "window_start": finding.get("window_start"),
            "window_end": finding.get("window_end"),
            "sample_size": finding.get("sample_size"),
            "metrics": finding.get("metrics") or {},
            "open_question": finding.get("open_question"),
            "status": finding.get("status"),
            "updated_at": finding.get("updated_at"),
        })
    return results


def compact_finding(record):
    return {
        "finding_id": record.get("id"),
        "subject": record.get("subject"),
        "analysis": record.get("analysis"),
        "verdict": record.get("verdict"),
        "sample_size": record.get("sample_size"),
        "confidence": record.get("confidence"),
        "open_question": record.get("open_question"),
        "options": [option.get("id") for option in (record.get("options") or [])],
        "created": record.get("created"),
    }
