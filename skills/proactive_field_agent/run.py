#!/usr/bin/env python3
"""Evidence-linked proactive field memory and proposal loop.

The implementation is intentionally standard-library only. It is designed for
the 256 MB LicheeRV Nano and complements, rather than replaces, PicoClaw,
nano-os-agent, Vineyard Guard, and the deterministic Telegram outbox.
"""

import datetime as dt
import hashlib
import html
import ipaddress
import importlib.util
import json
import math
import os
import re
import selectors
import socket
import sqlite3
import stat
import subprocess
import sys
import time
import urllib.parse
import urllib.request
import unicodedata
from contextlib import contextmanager
from pathlib import Path

# The skill directory is on sys.path when run.sh executes this file, but not
# when a test loads it by path, so make the sibling module importable either way.
_SKILL_DIR = str(Path(__file__).resolve().parent)
if _SKILL_DIR not in sys.path:
    sys.path.insert(0, _SKILL_DIR)
# The research engine is a sibling skill. It is optional: a board without it
# keeps working, it simply stops learning from refusals it collected here.
_ENGINE_DIR = str(Path(_SKILL_DIR).parent / "research_agent")
if _ENGINE_DIR not in sys.path:
    sys.path.insert(0, _ENGINE_DIR)

import investigations  # noqa: E402  (requires the sys.path bootstrap above)
import season  # noqa: E402
import study_report  # noqa: E402


DEFAULT_REPO = "/root/.picoclaw/workspace/goidanich"
DEFAULT_STATE_DIR = "/root/.picoclaw/workspace/proactive_field"
SCHEMA_VERSION = 5
DEFAULT_NOTIFICATION_THRESHOLD = 70
# A material research finding is already filtered by the research engine and
# the adapter. Once it becomes a farmer-facing proposal, placing it below the
# delivery threshold makes the entire research loop observationally silent.
RESEARCH_NOTIFICATION_PRIORITY = DEFAULT_NOTIFICATION_THRESHOLD
FIELD_CONDITION_PRIORITY = DEFAULT_NOTIFICATION_THRESHOLD
FIELD_CONDITION_INTERVAL_HOURS = 6 * 24
# The research notebook: this month against earlier ones, other sites and the
# record itself. Weekly, like the field-condition summary it accompanies.
RESEARCH_STUDY_INTERVAL_HOURS = 6 * 24
# A notebook is news while its data is. After the season the studies stop
# moving, and the same notebook must not go out again every week.
RESEARCH_STUDY_STALE_DAYS = 10
# Payload states in which the sender will not try a delivery again.
TERMINAL_DELIVERY_FAILURES = frozenset({"delivery_failed", "delivery_uncertain"})
# A research message nobody answered stops blocking later findings of its kind.
RESEARCH_REPLY_DAYS = 14
# Standing studies whose answer changes with every new day of data.
STANDING_STUDY_ANALYSES = frozenset({"explain_difference", "period_comparison"})
HISTORY_DB_NAME = "season_history.db"
# Outside the growing season there are no leaves to infect and no fruit to
# ripen: questions about the disease models and the ripening summary wait for
# the next season. Research on the finished season is not seasonal.
SEASONAL_PROPOSAL_KINDS = (
    "field_condition_result", "leaf_wetness_research", "first_symptom_question",
    "field_check", "scouting_evidence",
)
# The weekly question for the day a disease first showed. A model that times
# infections from weather can only be checked against the day the grower saw
# the first symptom, with the clean inspections and the treatments before it.
# Nobody volunteers those; the board asks, once a week, one message for the
# whole vineyard, and stops asking about a field once its first symptom is
# on record.
FIRST_SYMPTOM_KIND = "first_symptom_question"
FIRST_SYMPTOM_DISEASE = "downy_mildew"
FIRST_SYMPTOM_WEEKDAY = 0  # Monday
# A board that was off on Monday still asks, up to Thursday; later the week's
# question is dropped so that two never come within days of each other.
FIRST_SYMPTOM_CATCH_UP_DAYS = 3
FIRST_SYMPTOM_PRIORITY = 80
FIRST_SYMPTOM_TYPES = ("detected_mildew", "grade_1", "grade_2", "grade_3", "grade_4")
# Records dated this long before the season opens still count as this year's.
FIRST_SYMPTOM_LOOKBACK_DAYS = 60
FIRST_SYMPTOM_TEXT = {
    "ca": {
        "disease": "Míldiu",
        "question": "Heu vist ja les primeres taques d'oli aquesta campanya?",
        "known": "Ja anotades: {items}.",
        "reply": "Responeu, per exemple:",
        "weekdays": ["dilluns", "dimarts", "dimecres", "dijous", "divendres", "dissabte", "diumenge"],
        "spots": "primeres taques {weekday}",
        "spots_at": "primeres taques {weekday} a {field}",
        "clean": "revisat ahir, tot net",
        "clean_today": "revisat avui, tot net",
        "treatment": "tractament el {date} amb coure 2 kg/ha",
        "treatment_all": "tractament el {date} amb coure 2 kg/ha, totes les parcel·les",
        "not_inspected": "no he revisat",
        "quote": "«{}»",
        "context": "He relacionat la resposta amb la pregunta setmanal de míldiu de {site}. Encara no s'ha desat res; confirmeu l'esborrany estructurat.",
    },
    "es": {
        "disease": "Mildiu",
        "question": "¿Ha visto ya las primeras manchas de aceite esta campaña?",
        "known": "Ya anotadas: {items}.",
        "reply": "Responda, por ejemplo:",
        "weekdays": ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"],
        "spots": "primeras manchas el {weekday}",
        "spots_at": "primeras manchas el {weekday} en {field}",
        "clean": "revisado ayer, todo limpio",
        "clean_today": "revisado hoy, todo limpio",
        "treatment": "tratamiento el {date} con cobre 2 kg/ha",
        "treatment_all": "tratamiento el {date} con cobre 2 kg/ha, todas las parcelas",
        "not_inspected": "no he revisado",
        "quote": "«{}»",
        "context": "He relacionado la respuesta con la pregunta semanal de mildiu de {site}. Aún no se ha guardado nada; confirme el borrador estructurado.",
    },
    "en": {
        "disease": "Downy mildew",
        "question": "Have you seen the first oil spots this season?",
        "known": "Already recorded: {items}.",
        "reply": "Reply, for example:",
        "weekdays": ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"],
        "spots": "first spots on {weekday}",
        "spots_at": "first spots on {weekday} in {field}",
        "clean": "checked yesterday, all clean",
        "clean_today": "checked today, all clean",
        "treatment": "treatment on {date} with copper 2 kg/ha",
        "treatment_all": "treatment on {date} with copper 2 kg/ha, all fields",
        "not_inspected": "I have not checked",
        "quote": '"{}"',
        "context": "I linked the reply to the weekly downy mildew question for {site}. Nothing has been stored yet; confirm the structured draft.",
    },
}
ALLOWED_DECISIONS = {"accepted", "rejected", "deferred", "corrected"}
INVESTIGATION_KIND_PREFIX = "investigation:"
# A rejected proposal is a decision, not a delay. The topic stays closed for a
# season unless the underlying finding changes.
REJECTED_COOLDOWN_DAYS = 180
# A hardware option may be offered once per season per field, and only inside a
# finding that also offers cheaper ways to answer the same question.
HARDWARE_OPTION_COOLDOWN_DAYS = 180
SCOUTING_EVIDENCE_PRIORITY = DEFAULT_NOTIFICATION_THRESHOLD
PROFILE_CLARIFICATION_PRIORITY = DEFAULT_NOTIFICATION_THRESHOLD
DISEASE_OPERATION_TYPES = {
    "treatment", "spray", "application", "inspection", "scouting",
    "clean_inspection", "disease_observation",
}
TREATMENT_OPERATION_TYPES = {
    "treatment", "treated", "spray", "application",
}
OUTCOME_OPERATION_TYPES = {
    "inspection", "scouting", "clean_inspection", "false_alarm",
    "detected_mildew", "detected_black_rot", "disease_observation",
    "follow_up_observation", "operation_outcome",
}
# The generic operation path accepts only routine farm work. Treatments,
# disease outcomes and arbitrary caller-supplied types must take the
# catalogue-aware route instead of bypassing product and disease validation.
GENERAL_OPERATION_TYPES = frozenset({
    "pruning", "mowing", "soil_work", "irrigation", "fertilization",
    "cover_crop", "planting", "harvest", "sensor_installation",
    "follow_up_observation", "operation_outcome",
})
REDIRECT_OPERATION_TYPES = (
    DISEASE_OPERATION_TYPES | TREATMENT_OPERATION_TYPES
    | (OUTCOME_OPERATION_TYPES - {"follow_up_observation", "operation_outcome"})
)
FIRST_SYMPTOM_ANSWER_TYPES = frozenset(FIRST_SYMPTOM_TYPES) | {
    "clean_inspection", "no_symptoms",
}
DEFAULT_ALERT_THRESHOLDS = {
    "downy_mildew": 50.0, "powdery_mildew": 50.0, "black_rot": 85.0,
}
RAISED_ALERT_THRESHOLDS = {
    "downy_mildew": 65.0, "powdery_mildew": 65.0, "black_rot": 100.0,
}
FOLLOW_UP_DELAYS = {
    "treatment": 3,
    "treated": 3,
    "spray": 3,
    "application": 3,
    "irrigation": 3,
    "fertilization": 5,
    "pruning": 7,
    "mowing": 7,
    "soil_work": 7,
    "cover_crop": 7,
    "sensor_installation": 7,
    "planting": 10,
    "harvest": 2,
}
NANO_PROBLEM_VERDICTS = {"discard", "partial", "failed", "fail", "error", "blocked"}
NANO_SUCCESS_VERDICTS = {"keep", "pass", "passed", "success"}
SEARCH_CREDENTIAL_KEYS = ("TAVILY_API_KEY", "BRAVE_SEARCH_API_KEY")


def utcnow():
    return dt.datetime.now(dt.timezone.utc)


def iso_now():
    return utcnow().isoformat()


def _reject_json_constant(token):
    raise ValueError(f"non-finite JSON constant: {token}")


def _ensure_finite_json(value, path="parameters"):
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{path} contains a non-finite number")
        return value
    if isinstance(value, dict):
        for key, item in value.items():
            _ensure_finite_json(item, f"{path}.{key}")
        return value
    if isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _ensure_finite_json(item, f"{path}[{index}]")
        return value
    return value


def sanitize_json(value):
    """Replace non-finite floats with None before storing external data."""
    if isinstance(value, bool):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {str(key): sanitize_json(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [sanitize_json(item) for item in value]
    return value


def strict_json_loads(value):
    parsed = json.loads(value, parse_constant=_reject_json_constant)
    return _ensure_finite_json(parsed, "json")


def read_params():
    raw = sys.stdin.read().strip()
    params = strict_json_loads(raw) if raw else {}
    if not isinstance(params, dict):
        raise ValueError("skill input must be a JSON object")
    env_map = {
        "mode": "SKILL_MODE",
        "repo_path": "SKILL_REPO_PATH",
        "state_dir": "SKILL_STATE_DIR",
        "field": "SKILL_FIELD",
        "query": "SKILL_QUERY",
        "proposal_id": "SKILL_PROPOSAL_ID",
        "decision": "SKILL_DECISION",
        "note": "SKILL_NOTE",
        "search_env": "SKILL_SEARCH_ENV",
    }
    for key, env_name in env_map.items():
        if key not in params and os.environ.get(env_name):
            params[key] = os.environ[env_name]
    return params


def as_bool(value, default=False):
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def as_float(value, default=None):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) else default


def json_text(value):
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        allow_nan=False,
    )


_JSON_DEFAULT = object()


def safe_json_loads(value, default=_JSON_DEFAULT):
    try:
        return strict_json_loads(value)
    except (TypeError, ValueError):
        return {} if default is _JSON_DEFAULT else default


def digest(value):
    return hashlib.sha256(json_text(value).encode("utf-8")).hexdigest()


def parse_datetime(value):
    if not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.astimezone(dt.timezone.utc)
    except ValueError:
        return None


def parse_date(value):
    if not value:
        return None
    try:
        return dt.date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def parse_observed_at(value):
    """Parse an observation timestamp, preserving the caller's local offset."""
    if value in (None, ""):
        return None
    text = str(value).strip()
    try:
        moment = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=dt.timezone.utc)
    return moment


def trace(state_dir, event, data):
    path = Path(state_dir) / "traces.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        if path.exists() and path.stat().st_size > 1024 * 1024:
            previous = path.with_suffix(".jsonl.1")
            if previous.exists():
                previous.unlink()
            path.replace(previous)
        safe_data = dict(data or {})
        for key in list(safe_data):
            if any(token in key.lower() for token in ("token", "key", "secret", "password")):
                safe_data[key] = "[redacted]"
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(
                {"at": iso_now(), "event": event, "data": safe_data},
                ensure_ascii=False, allow_nan=False,
            ) + "\n")
    except (OSError, TypeError, ValueError):
        pass


def connect_db(state_dir):
    path = Path(state_dir)
    path.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(str(path / "proactive_field.db"), timeout=30.0)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA busy_timeout=30000")
    connection.execute("PRAGMA foreign_keys=ON")
    connection.execute("PRAGMA synchronous=NORMAL")
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS field_profiles (
            field_id TEXT PRIMARY KEY,
            board_id TEXT,
            name TEXT NOT NULL,
            location TEXT,
            variety TEXT,
            language TEXT,
            profile_json TEXT NOT NULL,
            profile_fingerprint TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS observations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            field_id TEXT NOT NULL,
            kind TEXT NOT NULL,
            observed_at TEXT NOT NULL,
            effective_day TEXT,
            source_type TEXT NOT NULL,
            source_ref TEXT NOT NULL,
            freshness TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            fingerprint TEXT NOT NULL UNIQUE,
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_observations_field_kind
            ON observations(field_id, kind, observed_at DESC);
        CREATE TABLE IF NOT EXISTS operations (
            event_id TEXT PRIMARY KEY,
            field_id TEXT NOT NULL,
            disease_id TEXT,
            operation_type TEXT NOT NULL,
            occurred_at TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            source_ref TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_operations_field_time
            ON operations(field_id, occurred_at DESC);
        CREATE TABLE IF NOT EXISTS facts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            field_id TEXT NOT NULL,
            subject TEXT NOT NULL,
            predicate TEXT NOT NULL,
            value_json TEXT NOT NULL,
            source_type TEXT NOT NULL,
            source_ref TEXT NOT NULL,
            confidence REAL NOT NULL,
            status TEXT NOT NULL,
            first_seen_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(field_id, subject, predicate, source_ref)
        );
        CREATE TABLE IF NOT EXISTS research_requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            field_id TEXT,
            query TEXT NOT NULL,
            reason TEXT NOT NULL,
            evidence_json TEXT NOT NULL,
            status TEXT NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(field_id, query)
        );
        CREATE TABLE IF NOT EXISTS research_sources (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            request_id INTEGER NOT NULL,
            title TEXT NOT NULL,
            url TEXT NOT NULL,
            snippet TEXT,
            provider TEXT NOT NULL,
            retrieved_at TEXT NOT NULL,
            fingerprint TEXT NOT NULL UNIQUE,
            FOREIGN KEY(request_id) REFERENCES research_requests(id)
        );
        CREATE TABLE IF NOT EXISTS proposals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            field_id TEXT,
            kind TEXT NOT NULL,
            target TEXT NOT NULL,
            priority INTEGER NOT NULL,
            title TEXT NOT NULL,
            message TEXT NOT NULL,
            rationale TEXT NOT NULL,
            evidence_json TEXT NOT NULL,
            confidence REAL NOT NULL,
            requires_confirmation INTEGER NOT NULL,
            status TEXT NOT NULL,
            dedupe_key TEXT NOT NULL UNIQUE,
            cooldown_until TEXT,
            notified_at TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_proposals_status_priority
            ON proposals(status, priority DESC, created_at);
        CREATE TABLE IF NOT EXISTS decisions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            proposal_id INTEGER NOT NULL,
            decision TEXT NOT NULL,
            note TEXT,
            source TEXT NOT NULL,
            created_at TEXT NOT NULL,
            FOREIGN KEY(proposal_id) REFERENCES proposals(id)
        );
        """
    )
    investigations.ensure_tables(connection)
    columns = {row[1] for row in connection.execute("PRAGMA table_info(proposals)")}
    for name, definition in {
        "queued_at": "TEXT", "delivered_at": "TEXT", "outbox_path": "TEXT",
        "delivery_status": "TEXT NOT NULL DEFAULT ''",
        "delivery_generation": "INTEGER NOT NULL DEFAULT 0",
    }.items():
        if name not in columns:
            connection.execute(f"ALTER TABLE proposals ADD COLUMN {name} {definition}")
    # Old notified_at meant enqueue, not receipt. Do not invent a receipt or
    # resend historical proposals whose delivery can no longer be established.
    connection.execute(
        "UPDATE proposals SET delivery_status='legacy_unverified' "
        "WHERE notified_at IS NOT NULL AND delivery_status=''",
    )
    # Schema v4 repairs proposals created by the earlier priority mismatch.
    # The update is idempotent and deliberately limited to unsent research
    # findings; declined, completed, or already-delivered records are untouched.
    connection.execute(
        "UPDATE proposals SET priority=?, updated_at=? "
        "WHERE kind LIKE 'research:%' AND status='pending' "
        "AND notified_at IS NULL AND priority<?",
        (
            RESEARCH_NOTIFICATION_PRIORITY,
            iso_now(),
            RESEARCH_NOTIFICATION_PRIORITY,
        ),
    )
    connection.execute(
        "INSERT INTO meta(key, value) VALUES('schema_version', ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (str(SCHEMA_VERSION),),
    )
    connection.commit()
    return connection


def load_yaml(path):
    try:
        import yaml
    except ImportError:
        yaml = None
    if yaml is not None:
        try:
            with open(path, "r", encoding="utf-8") as handle:
                parsed = yaml.safe_load(handle)
            if isinstance(parsed, dict):
                return sanitize_json(parsed)
        except yaml.YAMLError:
            pass
        except (OSError, ValueError, TypeError):
            pass
    # JSON is valid YAML but the dependency-free fallback below only reads
    # the indented board/fields subset. Without this a JSON-formatted
    # configuration on a board with no PyYAML reports no configured fields
    # at all, which reads as an empty vineyard rather than a parse failure.
    try:
        parsed = strict_json_loads(Path(path).read_text(encoding="utf-8"))
        if isinstance(parsed, dict):
            return sanitize_json(parsed)
    except (OSError, ValueError, TypeError):
        pass
    result = load_yaml_subset(path)
    return result if isinstance(result, dict) else {}


def scalar(text):
    value = text.strip().strip("'\"")
    if value.lower() in {"true", "yes"}:
        return True
    if value.lower() in {"false", "no"}:
        return False
    if value.lower() in {"null", "none", "~"}:
        return None
    try:
        number = float(value) if "." in value else int(value)
    except ValueError:
        return value
    if isinstance(number, float) and not math.isfinite(number):
        return value
    return number


def load_yaml_subset(path):
    """Parse the board/notifications/fields subset without a YAML dependency."""
    result = {"board": {}, "notifications": {}, "fields": []}
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except OSError:
        return result
    section = ""
    current = None
    subsection = ""
    for raw in lines:
        line = raw.split("#", 1)[0].rstrip()
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip())
        stripped = line.strip()
        if indent == 0 and stripped.endswith(":"):
            section = stripped[:-1]
            current = None
            subsection = ""
            continue
        if section in {"board", "notifications"} and indent >= 2 and ":" in stripped:
            key, value = stripped.split(":", 1)
            result[section][key.strip()] = scalar(value)
            continue
        if section != "fields":
            continue
        match = re.match(r"-\s+id:\s*(.+)", stripped)
        if match:
            current = {"id": scalar(match.group(1)), "metadata": {}, "coordinates": {}}
            result["fields"].append(current)
            subsection = ""
            continue
        if not current or ":" not in stripped:
            continue
        key, value = stripped.split(":", 1)
        key = key.strip()
        if not value.strip() and key in {"metadata", "coordinates"}:
            subsection = key
            continue
        target = current.get(subsection) if indent >= 6 and subsection in {"metadata", "coordinates"} else current
        target[key] = scalar(value)
    return result


def field_profiles(repo_path):
    config = load_yaml(os.path.join(repo_path, "agent_config.yaml"))
    if not isinstance(config, dict):
        config = {}
    board = config.get("board") if isinstance(config.get("board"), dict) else {}
    notifications = config.get("notifications") if isinstance(config.get("notifications"), dict) else {}
    language = notifications.get("language") or board.get("preferred_language") or "en"
    profiles = []
    fields = config.get("fields") if isinstance(config.get("fields"), list) else []
    for raw in fields:
        if not isinstance(raw, dict) or not raw.get("id"):
            continue
        metadata = raw.get("metadata") if isinstance(raw.get("metadata"), dict) else {}
        coordinates = raw.get("coordinates") if isinstance(raw.get("coordinates"), dict) else {}
        combined = dict(metadata)
        combined.update({key: value for key, value in raw.items() if key not in {"metadata"}})
        combined["coordinates"] = coordinates
        profiles.append({
            "field_id": str(raw["id"]),
            "board_id": str(board.get("id") or ""),
            "name": str(raw.get("name") or raw.get("location") or raw["id"]),
            "location": str(raw.get("location") or metadata.get("location") or ""),
            "variety": str(raw.get("variety") or metadata.get("variety") or ""),
            "language": str(raw.get("language") or language),
            "profile": combined,
        })
    return profiles


def save_profiles(connection, profiles):
    changed = 0
    now = iso_now()
    for profile in profiles:
        fingerprint = digest(profile["profile"])
        previous = connection.execute(
            "SELECT profile_fingerprint FROM field_profiles WHERE field_id=?",
            (profile["field_id"],),
        ).fetchone()
        if not previous or previous["profile_fingerprint"] != fingerprint:
            changed += 1
        connection.execute(
            """
            INSERT INTO field_profiles(
                field_id, board_id, name, location, variety, language,
                profile_json, profile_fingerprint, updated_at
            ) VALUES(?,?,?,?,?,?,?,?,?)
            ON CONFLICT(field_id) DO UPDATE SET
                board_id=excluded.board_id, name=excluded.name,
                location=excluded.location, variety=excluded.variety,
                language=excluded.language, profile_json=excluded.profile_json,
                profile_fingerprint=excluded.profile_fingerprint,
                updated_at=excluded.updated_at
            """,
            (
                profile["field_id"], profile["board_id"], profile["name"],
                profile["location"], profile["variety"], profile["language"],
                json_text(profile["profile"]), fingerprint, now,
            ),
        )
    connection.commit()
    return changed


def state_disease(path, state):
    if not isinstance(state, dict):
        state = {}
    disease = str(state.get("disease") or "").strip()
    if disease:
        return disease
    name = path.name.lower()
    if "black_rot" in name:
        return "black_rot"
    if "powdery" in name:
        return "powdery_mildew"
    if "downy" in name:
        return "downy_mildew"
    return "unknown"


def state_field(state):
    if not isinstance(state, dict):
        return ""
    latest = state.get("latest") if isinstance(state.get("latest"), dict) else {}
    agent = state.get("agent") if isinstance(state.get("agent"), dict) else {}
    return str(state.get("field") or latest.get("field_id") or agent.get("id") or "")


def state_freshness(state):
    if not isinstance(state, dict):
        state = {}
    flags = state.get("model_layer_freshness") if isinstance(state.get("model_layer_freshness"), dict) else {}
    required = parse_date(flags.get("required_end") or state.get("end"))
    latest = parse_date(flags.get("latest_history_day") or (state.get("latest") or {}).get("day"))
    today = dt.datetime.now().astimezone().date()
    current_day = bool(latest and latest >= today - dt.timedelta(days=1))
    explicit_false = any(
        flags.get(key) is False
        for key in ("history_current", "prediction_ok", "forecast_current", "forecast_refresh_ok")
        if key in flags
    )
    if required and latest and latest < required:
        explicit_false = True
    return "current" if current_day and not explicit_false else "stale"


def compact_state(path, state):
    if not isinstance(state, dict):
        state = {}
    latest = state.get("latest") if isinstance(state.get("latest"), dict) else {}
    forecast = state.get("forecast_prediction") if isinstance(state.get("forecast_prediction"), dict) else {}
    disease = state_disease(path, state)
    payload = {
        "disease": disease,
        "updated_at": state.get("updated_at"),
        "day": latest.get("day") or state.get("end"),
        "goidanich_daily_risk": as_float(latest.get("baseline_risk")),
        "rossi_risk": as_float(latest.get("rossi_risk")),
        "powdery_uc_risk": as_float(latest.get("powdery_risk")),
        "powdery_pmi": as_float(latest.get("powdery_pmi")),
        "powdery_pmi_treatment_due": bool(latest.get("powdery_pmi_treatment_due")),
        "powdery_pmi_action": latest.get("powdery_pmi_action"),
        "black_rot_infection_index": as_float(latest.get("black_rot_infection_index")),
        "black_rot_inoculum_status": latest.get("black_rot_inoculum_status"),
        "black_rot_wetness_uncertain_watch": bool(latest.get("black_rot_wetness_uncertain_watch")),
        "forecast_available": bool(forecast.get("available")),
        "forecast_severity": forecast.get("severity"),
        "forecast_max": as_float(
            forecast.get("max_risk")
            or forecast.get("max_index")
            or forecast.get("max_infection_index")
        ),
        "forecast_max_day": forecast.get("max_day"),
        "forecast_first_watch_day": forecast.get("first_watch_day") or forecast.get("first_infection_day"),
        "plot_path": state.get("plot_path") or state.get("plot"),
    }
    if disease in {"downy_mildew", "powdery_mildew"}:
        payload["trained"] = bool(latest.get("trained"))
    return {key: value for key, value in payload.items() if value is not None}


def discover_states(repo_path, configured, selected_field=None):
    results_dir = Path(repo_path) / "results"
    chosen = {}
    if not results_dir.is_dir():
        return []
    configured_ids = {profile["field_id"] for profile in configured}
    for path in results_dir.glob("dashboard_state*.json"):
        try:
            state = strict_json_loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(state, dict):
            continue
        field_id = state_field(state)
        if not field_id or field_id not in configured_ids:
            continue
        if selected_field and field_id != selected_field:
            continue
        disease = state_disease(path, state)
        if disease not in {"downy_mildew", "powdery_mildew", "black_rot"}:
            continue
        key = (field_id, disease)
        timestamp = parse_datetime(state.get("updated_at")) or dt.datetime.fromtimestamp(path.stat().st_mtime, dt.timezone.utc)
        if key not in chosen or timestamp > chosen[key][0]:
            chosen[key] = (timestamp, path, state)
    observations = []
    for (field_id, disease), (_, path, state) in sorted(chosen.items()):
        compact = compact_state(path, state)
        observations.append({
            "field_id": field_id,
            "kind": f"disease_state:{disease}",
            "observed_at": state.get("updated_at") or iso_now(),
            "effective_day": compact.get("day"),
            "source_type": "dashboard_state",
            "source_ref": str(path),
            "freshness": state_freshness(state),
            "payload": compact,
        })
    return observations


def tail_json_lines(path, max_bytes=128 * 1024, limit=100):
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - max_bytes))
            data = handle.read(max_bytes)
    except OSError:
        return []
    if size > max_bytes:
        data = data.split(b"\n", 1)[-1]
    rows = []
    for raw in data.decode("utf-8", "replace").splitlines()[-limit:]:
        try:
            item = strict_json_loads(raw)
        except ValueError:
            continue
        if isinstance(item, dict):
            rows.append(item)
    return rows


def discover_nano_experiments(nano_root, configured, selected_field=None):
    field_ids = [profile["field_id"] for profile in configured]
    candidates = [
        Path(nano_root) / "experiments.jsonl",
        Path("/tmp/experiments.jsonl"),
    ]
    observations = []
    seen = set()
    for path in candidates:
        if not path.exists():
            continue
        for entry in tail_json_lines(path):
            if not isinstance(entry, dict):
                continue
            # The shared experiments journal also carries research findings
            # (task_id "autonomous_research", research verdicts). Those are
            # not nano-os-agent experiments and must not enter field memory.
            if str(entry.get("task_id") or "") == "autonomous_research":
                continue
            verdict = str(entry.get("verdict") or "").strip().lower()
            if verdict not in NANO_PROBLEM_VERDICTS | NANO_SUCCESS_VERDICTS:
                continue
            reference = json_text(entry)
            metrics = entry.get("metrics_after") if isinstance(entry.get("metrics_after"), dict) else {}
            field_id = str(metrics.get("field_id") or metrics.get("field") or "")
            if field_id not in field_ids:
                matches = [candidate for candidate in field_ids if candidate in reference]
                field_context = " ".join(
                    str(entry.get(key) or "") for key in ("task_id", "task_name", "summary")
                ).lower()
                contextual_single_field = (
                    len(field_ids) == 1 and any(
                        token in field_context
                        for token in ("field", "vineyard", "vine", "grape", "canopy", "plant")
                    )
                )
                field_id = matches[0] if len(matches) == 1 else (field_ids[0] if contextual_single_field else "")
            if not field_id or (selected_field and field_id != selected_field):
                continue
            identity = (str(path), entry.get("id"), entry.get("timestamp"), entry.get("task_id"))
            if identity in seen:
                continue
            seen.add(identity)
            timestamp = entry.get("timestamp") or iso_now()
            parsed = parse_datetime(timestamp)
            freshness = "current" if parsed and parsed >= utcnow() - dt.timedelta(days=7) else "stale"
            payload = sanitize_json({
                "experiment_id": entry.get("id"),
                "task_id": entry.get("task_id"),
                "task_name": entry.get("task_name"),
                "hypothesis_ref": entry.get("hypothesis_ref"),
                "metrics_after": metrics,
                "steps_run": entry.get("steps_run"),
                "steps_passed": entry.get("steps_passed"),
                "duration": entry.get("duration"),
                "verdict": entry.get("verdict"),
                "summary": entry.get("summary"),
            })
            observations.append({
                "field_id": field_id,
                "kind": f"nano_experiment:{entry.get('task_id') or 'unknown'}",
                "observed_at": timestamp,
                "effective_day": str(timestamp)[:10],
                "source_type": "nano_experiment",
                "source_ref": str(path),
                "freshness": freshness,
                "payload": payload,
            })
    return observations


def store_observations(connection, observations):
    inserted = 0
    now = iso_now()
    for item in observations:
        payload = sanitize_json(item["payload"])
        fingerprint = digest({
            "field_id": item["field_id"],
            "kind": item["kind"],
            "source_ref": item["source_ref"],
            "payload": payload,
        })
        cursor = connection.execute(
            """
            INSERT OR IGNORE INTO observations(
                field_id, kind, observed_at, effective_day, source_type,
                source_ref, freshness, payload_json, fingerprint, created_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?)
            """,
            (
                item["field_id"], item["kind"], item["observed_at"],
                item.get("effective_day"), item["source_type"], item["source_ref"],
                item["freshness"], json_text(payload), fingerprint, now,
            ),
        )
        inserted += int(cursor.rowcount > 0)
    connection.commit()
    return inserted


def table_columns(connection, table):
    try:
        return [row[1] for row in connection.execute(f"PRAGMA table_info({table})")]
    except sqlite3.Error:
        return []


def ingest_operations(connection, repo_path, selected_field=None):
    source = Path(repo_path) / "goidanich.db"
    if not source.exists():
        return {"available": False, "inserted": 0, "reason": "goidanich.db missing"}
    inserted = 0
    external = None
    try:
        external = sqlite3.connect(str(source), timeout=15.0)
        external.row_factory = sqlite3.Row
        external.execute("PRAGMA busy_timeout=15000")
        columns = table_columns(external, "farmer_feedback")
        if not columns:
            return {"available": False, "inserted": 0, "reason": "farmer_feedback table missing"}
        selected = [name for name in (
            "timestamp", "feedback_type", "grade", "severity", "notes",
            "metadata", "field_id", "disease_id",
        ) if name in columns]
        query = "SELECT " + ",".join(selected) + " FROM farmer_feedback"
        values = []
        if selected_field and "field_id" in selected:
            query += " WHERE field_id=?"
            values.append(selected_field)
        if "timestamp" in selected:
            query += " ORDER BY timestamp DESC LIMIT 500"
        rows = external.execute(query, values).fetchall()
    except sqlite3.Error as exc:
        return {"available": False, "inserted": 0, "reason": str(exc)}
    finally:
        if external is not None:
            external.close()
    now = iso_now()
    for row in rows:
        payload = dict(row)
        if isinstance(payload.get("metadata"), str):
            try:
                payload["metadata"] = strict_json_loads(payload["metadata"])
            except ValueError:
                pass
        payload = sanitize_json(payload)
        field_id = str(payload.get("field_id") or "")
        if not field_id:
            continue
        occurred = str(payload.get("timestamp") or now)
        operation_type = str(payload.get("feedback_type") or "feedback")
        event_id = digest({"field": field_id, "occurred": occurred, "payload": payload})
        cursor = connection.execute(
            """
            INSERT OR IGNORE INTO operations(
                event_id, field_id, disease_id, operation_type, occurred_at,
                payload_json, source_ref, created_at
            ) VALUES(?,?,?,?,?,?,?,?)
            """,
            (
                event_id, field_id, str(payload.get("disease_id") or ""),
                operation_type, occurred, json_text(sanitize_json(payload)),
                f"{source}:farmer_feedback", now,
            ),
        )
        inserted += int(cursor.rowcount > 0)
    connection.commit()
    return {"available": True, "inserted": inserted, "rows_seen": len(rows)}


def upsert_fact(connection, field_id, subject, predicate, value, source_type, source_ref,
                confidence=1.0, status="confirmed"):
    now = iso_now()
    connection.execute(
        """
        INSERT INTO facts(
            field_id, subject, predicate, value_json, source_type, source_ref,
            confidence, status, first_seen_at, updated_at
        ) VALUES(?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(field_id, subject, predicate, source_ref) DO UPDATE SET
            value_json=excluded.value_json, confidence=excluded.confidence,
            status=excluded.status, updated_at=excluded.updated_at
        """,
        (
            field_id, subject, predicate, json_text(sanitize_json(value)), source_type,
            source_ref, float(confidence), status, now, now,
        ),
    )
    connection.commit()


WETNESS_NEGATIONS = frozenset({
    "no", "not", "never", "nope", "ni", "mai", "nunca",
    "tampoc", "tampoco", "sense", "sin", "without", "none", "neither",
})
WETNESS_DRY_WORDS = frozenset({
    "dry", "sec", "secs", "seca", "seques", "seco", "secos", "secas",
})
WETNESS_BARE_WET = frozenset({
    "wet", "mullat", "mullats", "mullada", "mullades",
    "mojado", "mojados", "mojada", "mojadas",
    # Full Catalan/Spanish wet forms, accent-stripped. Exact forms keep
    # "humitat"/"humedad" (humidity) from reading as wet leaves.
    "humit", "humits", "humida", "humides",
    "humedo", "humeda", "humedos", "humedas",
})
WETNESS_IDIOMS = re.compile(
    r"\b(?:no doubt|without doubt|no question|no problem|no worries|"
    r"sin duda|sense dubte|sens dubte|no hi ha dubte)\b"
)


def _wetness_word(token):
    return token in WETNESS_BARE_WET


def leaf_wetness_reply(value):
    """Interpret an explicit wet/dry field answer in the board languages.

    Kept semantically aligned with PicoClaw's `_leaf_wetness_answer`: common
    contractions and trailing negations are understood, unrelated idiomatic
    negations ("wet, no doubt") are ignored, negation is scoped to the clause
    carrying the wet/dry claim ("wet, sense pluja" is wet), and mixed claims
    or negated dryness fail closed. Negated wet returns False.
    """
    lower = unicodedata.normalize("NFKD", str(value or "").lower())
    lower = "".join(char for char in lower if not unicodedata.combining(char))
    lower = lower.replace("’", "'").replace("‘", "'")
    lower = re.sub(r"\b(\w+)n['’]?t\b", r"\1 not", lower)
    lower = re.sub(r"\bcannot\b", "can not", lower)
    lower = WETNESS_IDIOMS.sub(" ", lower)
    # Keep punctuation boundaries: an unrelated phrase after a comma ("wet,
    # sense pluja"; "sin lluvia, mojadas") must not negate the wet claim.
    clauses = []
    for part in re.split(r"[.,;:!?]+", lower):
        clause = " ".join(re.sub(r"[^a-z0-9]+", " ", part).split())
        if clause:
            clauses.append(clause)
    flattened = " ".join(clauses)
    if not flattened:
        return None

    def clause_indexes(check):
        found = []
        for clause in clauses:
            words = clause.split()
            found.append([
                index for index, word in enumerate(words) if check(word)
            ])
        return found

    wet_by_clause = clause_indexes(_wetness_word)
    dry_by_clause = clause_indexes(lambda word: word in WETNESS_DRY_WORDS)
    has_wet = any(wet_by_clause)
    has_dry = any(dry_by_clause)
    if has_wet and has_dry:
        return None
    edge_clauses = {clauses[0], clauses[-1]}
    reply_negated = any(
        all(word in WETNESS_NEGATIONS for word in clause.split())
        for clause in edge_clauses
    )

    def negated_claim(by_clause):
        for clause, indexes in zip(clauses, by_clause):
            if not indexes:
                continue
            words = clause.split()
            for index in indexes:
                for before in range(max(0, index - 6), index):
                    if words[before] in WETNESS_NEGATIONS:
                        return True
            first = indexes[0]
            if words and words[-1] in WETNESS_NEGATIONS and first < len(words) - 1:
                return True
        return False

    if has_wet:
        if reply_negated or negated_claim(wet_by_clause):
            return False
        return True
    if has_dry:
        # Negated dryness ("no estan seques", "sec? no") is ambiguous, not wet.
        if reply_negated or negated_claim(dry_by_clause):
            return None
        return False
    if flattened in {"si", "yes", "correcte", "correcto", "correct"}:
        return True
    if flattened in {"no", "nope", "not", "never", "nunca", "mai"}:
        return False
    return None


def ensure_leaf_wetness_observations(connection):
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS leaf_wetness_observations (
            field_id TEXT NOT NULL,
            observed_at TEXT NOT NULL,
            wet INTEGER NOT NULL CHECK (wet IN (0, 1)),
            source TEXT NOT NULL,
            source_ref TEXT NOT NULL,
            note TEXT,
            recorded_at TEXT,
            created_at TEXT NOT NULL,
            PRIMARY KEY (field_id, observed_at, source_ref)
        )
        """
    )
    columns = {row[1] for row in connection.execute("PRAGMA table_info(leaf_wetness_observations)")}
    if "recorded_at" not in columns:
        connection.execute(
            "ALTER TABLE leaf_wetness_observations ADD COLUMN recorded_at TEXT"
        )


def normalize_observed_at(value, fallback):
    """Validate a farmer-supplied observation time (event time, not reply time).

    The local offset is preserved: the calendar day of the observation is what
    the model comparison joins against, so converting to UTC must not move a
    late-evening or early-morning observation to another day.
    """
    if value in (None, ""):
        return fallback
    parsed = parse_observed_at(value)
    if not parsed:
        raise ValueError("observed_at must be an ISO date or date-time")
    return parsed.isoformat()


def record_leaf_wetness_observation(connection, proposal, wet, note, params,
                                    observed_at=None, recorded_at=None):
    """Persist direct farmer evidence in the model database before memory."""
    field_id = str(proposal.get("field_id") or "")
    recorded_at = str(recorded_at or dt.datetime.now().astimezone().isoformat())
    observed_at = normalize_observed_at(
        observed_at if observed_at is not None else params.get("observed_at"),
        recorded_at,
    )
    source_ref = f"proposal:{proposal['id']}:leaf_wetness:{observed_at[:13]}"
    value = {
        "wet": bool(wet),
        "observed_at": observed_at,
        "recorded_at": recorded_at,
        "note": note,
        "proposal_id": proposal["id"],
        "causal_claim": False,
    }
    repo_path = str(params.get("repo_path") or DEFAULT_REPO)
    database = os.path.join(repo_path, "goidanich.db")
    if not os.path.exists(database):
        return {
            **value,
            "field_id": field_id,
            "source_ref": source_ref,
            "model_database": database,
            "written_to_model_database": False,
            "error": "goidanich.db is unavailable; observation was not stored",
        }
    try:
        with sqlite3.connect(database, timeout=15.0) as field_db:
            field_db.execute("PRAGMA busy_timeout=15000")
            ensure_leaf_wetness_observations(field_db)
            field_db.execute(
                """
                INSERT INTO leaf_wetness_observations(
                    field_id, observed_at, wet, source, source_ref, note,
                    recorded_at, created_at
                ) VALUES(?,?,?,?,?,?,?,?)
                ON CONFLICT(field_id, observed_at, source_ref) DO UPDATE SET
                    wet=excluded.wet, note=excluded.note, recorded_at=excluded.recorded_at
                """,
                (
                    field_id, observed_at, int(bool(wet)), "farmer_confirmed",
                    source_ref, note, recorded_at, recorded_at,
                ),
            )
            field_db.commit()
    except sqlite3.Error as exc:
        return {
            **value,
            "field_id": field_id,
            "source_ref": source_ref,
            "model_database": database,
            "written_to_model_database": False,
            "error": f"field database write failed: {exc}",
        }
    # Only after the field database row is durable does the proactive fact
    # claim that the farmer confirmed this observation.
    upsert_fact(
        connection, field_id, "canopy", "leaf_wetness_observation", value,
        "farmer_confirmed", source_ref, confidence=1.0, status="confirmed",
    )
    return {
        **value,
        "field_id": field_id,
        "source_ref": source_ref,
        "model_database": database,
        "written_to_model_database": True,
    }


def close_wetness_research(connection, field_id):
    """Retire source-review prompts superseded by direct field evidence."""
    now = iso_now()
    rows = connection.execute(
        """
        SELECT id FROM research_requests
        WHERE field_id=? AND (
            reason LIKE 'The station never reached%'
            OR reason LIKE 'Repeated canopy-wetness uncertainty%'
            OR query LIKE '%leaf wetness%'
        )
        """,
        (field_id,),
    ).fetchall()
    request_ids = {int(row["id"]) for row in rows}
    if request_ids:
        placeholders = ",".join("?" for _ in request_ids)
        connection.execute(
            f"UPDATE research_requests SET status='resolved_by_field_evidence', updated_at=? "
            f"WHERE id IN ({placeholders})",
            [now] + sorted(request_ids),
        )
        proposals = connection.execute(
            "SELECT * FROM proposals WHERE field_id=? AND kind='research_review' "
            "AND status IN ('pending','notified','deferred')",
            (field_id,),
        ).fetchall()
        for row in proposals:
            proposal = proposal_dict(row)
            linked = {
                int(item["request_id"])
                for item in proposal.get("evidence") or []
                if isinstance(item, dict) and item.get("request_id")
            }
            if linked & request_ids:
                connection.execute(
                    "UPDATE proposals SET status='completed', updated_at=? WHERE id=?",
                    (now, proposal["id"]),
                )
    # Releases before the investigation engine used a farmer-facing alias for
    # this same question. Close both generations so a recovered observation
    # cannot produce a redundant next-day closure.
    connection.execute(
        """
        UPDATE proposals SET status='completed', updated_at=?
        WHERE field_id=?
          AND kind IN ('leaf_wetness_research', 'investigation:leaf_wetness_proxy')
          AND status IN ('pending','notified','deferred','accepted')
        """,
        (now, field_id),
    )
    connection.commit()
    return sorted(request_ids)


def wetness_observation_in_field_db(repo_path, prefix):
    """Whether the Goidanich database already holds this observation."""
    database = os.path.join(str(repo_path or DEFAULT_REPO), "goidanich.db")
    if not os.path.exists(database):
        return None
    try:
        with sqlite3.connect(database, timeout=15.0) as field_db:
            field_db.execute("PRAGMA busy_timeout=15000")
            columns = {row[1] for row in field_db.execute("PRAGMA table_info(leaf_wetness_observations)")}
            if not columns:
                return False
            row = field_db.execute(
                "SELECT 1 FROM leaf_wetness_observations WHERE source_ref LIKE ? LIMIT 1",
                (prefix + "%",),
            ).fetchone()
            return bool(row)
    except sqlite3.Error:
        return None


def backfill_leaf_wetness_decisions(connection, repo_path):
    """Recover explicit wet/dry replies recorded before evidence persistence."""
    rows = connection.execute(
        """
        SELECT d.*, p.id AS linked_proposal_id
        FROM decisions d JOIN proposals p ON p.id=d.proposal_id
        WHERE p.kind='investigation:leaf_wetness_proxy'
          AND d.decision='accepted' AND length(trim(COALESCE(d.note,'')))>0
        ORDER BY d.created_at
        """
    ).fetchall()
    recovered = []
    for row in rows:
        wet = leaf_wetness_reply(row["note"])
        if wet is None:
            continue
        proposal = proposal_by_id(connection, int(row["linked_proposal_id"]))
        if not proposal:
            continue
        prefix = f"proposal:{proposal['id']}:leaf_wetness:"
        field_row = wetness_observation_in_field_db(repo_path, prefix)
        if field_row is True:
            continue
        fact_exists = connection.execute(
            "SELECT 1 FROM facts WHERE field_id=? AND predicate='leaf_wetness_observation' "
            "AND source_ref LIKE ? LIMIT 1",
            (proposal.get("field_id"), prefix + "%"),
        ).fetchone()
        if field_row is None and fact_exists:
            continue
        created_at = str(row["created_at"] or "")
        moment = parse_observed_at(created_at)
        observed_at = (
            moment.astimezone().isoformat() if moment is not None else created_at
        )
        evidence = record_leaf_wetness_observation(
            connection, proposal, wet, str(row["note"]),
            {
                "repo_path": repo_path,
                "observed_at": observed_at,
            },
        )
        if not evidence.get("written_to_model_database"):
            continue
        close_wetness_research(connection, proposal.get("field_id"))
        refresh_black_rot_from_observation(
            repo_path, proposal.get("field_id"), evidence["observed_at"],
        )
        recovered.append(evidence)
    return recovered


def run_bounded_command(command, cwd, timeout=60, max_bytes=64 * 1024):
    """Run one helper without allowing unbounded pipes to exhaust the board."""
    try:
        proc = subprocess.Popen(
            command, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
    except OSError as exc:
        return {"returncode": None, "stdout": b"", "stderr": str(exc).encode(), "error": str(exc)}
    selector = selectors.DefaultSelector()
    selector.register(proc.stdout, selectors.EVENT_READ, "stdout")
    selector.register(proc.stderr, selectors.EVENT_READ, "stderr")
    buffers = {"stdout": bytearray(), "stderr": bytearray()}
    deadline = time.monotonic() + timeout
    truncated = False
    timed_out = False
    try:
        while selector.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                proc.kill()
                break
            for key, _ in selector.select(remaining):
                chunk = os.read(key.fileobj.fileno(), 4096)
                if not chunk:
                    selector.unregister(key.fileobj)
                    continue
                target = buffers[key.data]
                if len(target) + len(chunk) > max_bytes:
                    target.extend(chunk[:max(0, max_bytes - len(target))])
                    truncated = True
                    proc.kill()
                    break
                target.extend(chunk)
            if truncated:
                break
        proc.wait(timeout=2)
    except (OSError, subprocess.TimeoutExpired):
        proc.kill()
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass
    finally:
        selector.close()
        for stream in (proc.stdout, proc.stderr):
            try:
                stream.close()
            except OSError:
                pass
    error = "timeout" if timed_out else ("output limit exceeded" if truncated else None)
    return {
        "returncode": proc.returncode,
        "stdout": bytes(buffers["stdout"]),
        "stderr": bytes(buffers["stderr"]),
        "error": error,
    }


def refresh_black_rot_from_observation(repo_path, field_id, observed_at):
    repo_path = os.path.realpath(os.path.abspath(str(repo_path or DEFAULT_REPO)))
    script = os.path.realpath(os.path.join(repo_path, "black_rot.py"))
    try:
        inside_repo = (
            os.path.commonpath([repo_path, script]) == repo_path
            and script != repo_path
        )
    except ValueError:
        inside_repo = False
    if not inside_repo:
        return {"ok": False, "reason": "black_rot.py resolves outside the field repository"}
    if not os.path.exists(script):
        return {"ok": False, "reason": "black_rot.py is unavailable"}
    moment = parse_observed_at(observed_at)
    if not moment:
        return {"ok": False, "reason": "observed_at must be an ISO date or date-time"}
    end_day = moment.date().isoformat()
    command = [
        sys.executable, script, "--db", os.path.join(repo_path, "goidanich.db"),
        "--field", str(field_id), "--end", end_day,
    ]
    result = run_bounded_command(command, cwd=repo_path, timeout=60)
    if result.get("error"):
        return {
            "ok": False, "reason": result["error"], "command": command,
            "returncode": result.get("returncode"),
            "stderr": result["stderr"].decode("utf-8", "replace")[-1000:],
        }
    try:
        payload = strict_json_loads(result["stdout"].decode("utf-8", "replace") or "{}")
    except ValueError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    return {
        "ok": result["returncode"] == 0 and bool(payload.get("ok")),
        "returncode": result["returncode"],
        "result": payload,
        "stderr": result["stderr"].decode("utf-8", "replace")[-1000:],
    }


def profile_facts(connection, profiles):
    for profile in profiles:
        source = "agent_config.yaml"
        if profile.get("variety"):
            upsert_fact(connection, profile["field_id"], "field", "variety", profile["variety"], "config", source)
        upsert_fact(connection, profile["field_id"], "field", "name", profile["name"], "config", source)
        for key in ("vine_age", "age", "planting_year", "rootstock", "training_system", "management", "irrigation"):
            value = profile["profile"].get(key)
            if value not in (None, ""):
                upsert_fact(connection, profile["field_id"], "field", key, value, "config", source)


def latest_observations(connection, field_id):
    rows = connection.execute(
        """
        SELECT o.* FROM observations o
        JOIN (
            SELECT kind, MAX(id) AS max_id FROM observations
            WHERE field_id=? GROUP BY kind
        ) latest ON latest.max_id=o.id
        ORDER BY o.kind
        """,
        (field_id,),
    ).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        payload = safe_json_loads(item.pop("payload_json"), {})
        item["payload"] = payload if isinstance(payload, dict) else {}
        result.append(item)
    return result


def latest_operation(connection, field_id, operation_types=None):
    query = "SELECT * FROM operations WHERE field_id=?"
    values = [field_id]
    if operation_types:
        marks = ",".join("?" for _ in operation_types)
        query += f" AND lower(operation_type) IN ({marks})"
        values.extend([item.lower() for item in operation_types])
    query += " ORDER BY occurred_at DESC LIMIT 1"
    row = connection.execute(query, values).fetchone()
    if not row:
        return None
    item = dict(row)
    payload = safe_json_loads(item.pop("payload_json"), {})
    item["payload"] = payload if isinstance(payload, dict) else {}
    return item


def field_operations(connection, field_id):
    rows = connection.execute(
        "SELECT * FROM operations WHERE field_id=? ORDER BY occurred_at, event_id",
        (field_id,),
    ).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        payload = safe_json_loads(item.pop("payload_json"), {})
        item["payload"] = payload if isinstance(payload, dict) else {}
        item["operation_type"] = str(item.get("operation_type") or "").lower()
        item["occurred_datetime"] = parse_datetime(item.get("occurred_at"))
        item["recorded_datetime"] = operation_recorded_at(item)
        result.append(item)
    return result


def operation_recorded_at(operation):
    """When a record was written, which is not the day it is about.

    A grower who answers today that the vines were clean yesterday has
    answered today's question. Records that do not say when they were written
    are older ones, whose time was the moment of writing.
    """
    payload = operation.get("payload") if isinstance(operation.get("payload"), dict) else {}
    metadata = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {}
    return (
        parse_datetime(metadata.get("recorded_at"))
        or parse_datetime(operation.get("occurred_at"))
    )


def operation_outcome_after(operations, operation):
    occurred = operation.get("occurred_datetime")
    if not occurred:
        return None
    disease = str(operation.get("disease_id") or "")
    for candidate in operations:
        candidate_time = candidate.get("occurred_datetime")
        if not candidate_time or candidate_time <= occurred:
            continue
        if candidate.get("operation_type") not in OUTCOME_OPERATION_TYPES:
            continue
        candidate_disease = str(candidate.get("disease_id") or "")
        if disease and candidate_disease and disease != candidate_disease:
            continue
        return candidate
    return None


def derive_operation_insights(connection, profiles):
    """Consolidate confirmed event sequences without making a causal claim."""
    linked = 0
    for profile in profiles:
        operations = field_operations(connection, profile["field_id"])
        for operation in operations:
            if operation.get("operation_type") not in FOLLOW_UP_DELAYS:
                continue
            outcome = operation_outcome_after(operations, operation)
            if not outcome:
                continue
            source_ref = (
                f"operation-sequence:{operation['event_id']}:{outcome['event_id']}"
            )
            upsert_fact(
                connection,
                profile["field_id"],
                "operation_follow_up",
                f"observed_outcome_after_{operation['operation_type']}",
                {
                    "operation_event_id": operation["event_id"],
                    "operation_type": operation["operation_type"],
                    "operation_at": operation["occurred_at"],
                    "outcome_event_id": outcome["event_id"],
                    "outcome_type": outcome["operation_type"],
                    "outcome_at": outcome["occurred_at"],
                    "disease": operation.get("disease_id") or outcome.get("disease_id") or "",
                    "causal_claim": False,
                },
                "derived_confirmed_sequence",
                source_ref,
                confidence=1.0,
                status="observed_association",
            )
            linked += 1
    return linked


def pending_operation_follow_up(connection, field_id, now=None):
    now = now or utcnow()
    operations = field_operations(connection, field_id)
    for operation in reversed(operations):
        delay = FOLLOW_UP_DELAYS.get(operation.get("operation_type"))
        occurred = operation.get("occurred_datetime")
        if delay is None or not occurred:
            continue
        age = (now - occurred).total_seconds() / 86400.0
        if age < delay or age > 60:
            continue
        if operation_outcome_after(operations, operation):
            continue
        return operation
    return None


def queue_research(connection, field_id, query, reason, evidence):
    now = iso_now()
    cursor = connection.execute(
        """
        INSERT INTO research_requests(
            field_id, query, reason, evidence_json, status, attempts,
            created_at, updated_at
        ) VALUES(?,?,?,?,?,?,?,?)
        ON CONFLICT(field_id, query) DO NOTHING
        """,
        (field_id, query, reason, json_text(evidence), "queued", 0, now, now),
    )
    connection.commit()
    return bool(cursor.rowcount)


def ensure_variety_research_requests(connection, profiles):
    """Queue bounded internal evidence searches per cultivar, not per parcel."""
    by_variety = {}
    for profile in profiles:
        variety = str(profile.get("variety") or "").strip()
        if variety:
            by_variety.setdefault(variety.casefold(), {"variety": variety, "fields": []})[
                "fields"
            ].append(profile["field_id"])
    queued = []
    for item in by_variety.values():
        variety = item["variety"]
        fields = sorted(item["fields"])
        primary_query = (
            f'peer-reviewed Vitis vinifera cultivar "{variety}" phenology thermal '
            "requirements flowering veraison harvest maturity berry sugar titratable "
            "acidity pH solar radiation water status Mediterranean"
        )
        profile_rows = connection.execute(
            "SELECT value_json FROM facts WHERE field_id=? "
            "AND predicate='variety_evidence_profile'",
            (fields[0],),
        ).fetchall()
        source_urls = set()
        for row in profile_rows:
            try:
                value = safe_json_loads(row["value_json"], {})
            except (TypeError, ValueError):
                continue
            if not isinstance(value, dict):
                continue
            if str(value.get("variety") or "").casefold() != variety.casefold():
                continue
            source_urls.update(
                str(source.get("url")) for source in (value.get("sources") or [])
                if isinstance(source, dict) and source.get("url")
            )
        primary_request = connection.execute(
            "SELECT status FROM research_requests WHERE query=? LIMIT 1", (primary_query,)
        ).fetchone()
        if not primary_request:
            query = primary_query
            research_pass = "primary"
        elif primary_request["status"] in {"complete", "failed"} and len(source_urls) < 3:
            query = (
                f'additional independent peer-reviewed cultivar trial "{variety}" '
                "grapevine growing degree days budbreak flowering veraison harvest "
                "Brix titratable acidity pH berry weight water status wine style DOI"
            )
            research_pass = "supplemental"
        else:
            continue
        existing = connection.execute(
            "SELECT 1 FROM research_requests WHERE query=? LIMIT 1", (query,)
        ).fetchone()
        if existing:
            continue
        evidence = [{
            "variety": variety,
            "field_ids": fields,
            "research_pass": research_pass,
            "existing_source_count": len(source_urls),
            "requested_claims": [
                "phenological timing and thermal requirements",
                "veraison-to-harvest interval",
                "berry sugar, titratable acidity and pH maturity context",
                "solar-radiation and water-status response",
                "reported region and validation population",
            ],
            "use": "candidate prior for local comparison, never a harvest instruction",
        }]
        if queue_research(
            connection,
            fields[0],
            query,
            f"Variety evidence profile: {variety}",
            evidence,
        ):
            queued.append({"variety": variety, "fields": fields})
    return queued


def phrase(language, key, **values):
    lang = str(language or "en").lower()[:2]
    texts = {
        "ca": {
            "attention_title": "El camp {name} demana una comprovació",
            "attention": "{name}: {signal}. Abans de decidir cap tractament, confirmeu l'estat del dosser i la protecció recent. {question}",
            "profile_title": "Falta informació estable de {name}",
            "profile": "Per personalitzar les comparacions de {name}, confirmeu {missing}. No modificaré el perfil fins que ho confirmeu.",
            "model_title": "Cal una observació de camp per a {name}",
            "model": "El model après de {name} encara no té prou evidència local. Quan inspeccioneu, confirmeu si el dosser és net o si hi ha símptomes; aquesta dada alimentarà el model després de la vostra confirmació.",
            "operation_title": "Comprovació després d'una operació a {name}",
            "operation_follow_up": "{name}: consta {operation} el {day}, però encara no hi ha cap resultat posterior confirmat. Per aprendre què funciona en aquest camp sense confondre seqüència amb causa, indiqueu què heu observat i la data de l'observació.",
            "question": "Responeu amb el resultat: cap símptoma, símptomes compatibles, fals avís, o l'última aplicació (producte, dosi per ha, data i objectiu).",
        },
        "es": {
            "attention_title": "El campo {name} pide una comprobación",
            "attention": "{name}: {signal}. Antes de decidir un tratamiento, confirme el estado del dosel y la protección reciente. {question}",
            "profile_title": "Falta información estable de {name}",
            "profile": "Para personalizar las comparaciones de {name}, confirme {missing}. No modificaré el perfil hasta que lo confirme.",
            "model_title": "Hace falta una observación de campo para {name}",
            "model": "El modelo aprendido de {name} aún no tiene suficiente evidencia local. Tras la inspección, confirme si el dosel está limpio o si hay síntomas; el dato alimentará el modelo solo después de su confirmación.",
            "operation_title": "Comprobación después de una operación en {name}",
            "operation_follow_up": "{name}: consta {operation} el {day}, pero aún no hay un resultado posterior confirmado. Para aprender qué funciona en este campo sin confundir secuencia con causa, indique qué observó y la fecha de la observación.",
            "question": "Responda con el resultado: sin síntomas, síntomas compatibles, falsa alarma, o la última aplicación (producto, dosis por ha, fecha y objetivo).",
        },
        "en": {
            "attention_title": "Field {name} needs a check",
            "attention": "{name}: {signal}. Before deciding on treatment, confirm canopy condition and recent protection. {question}",
            "profile_title": "Stable information is missing for {name}",
            "profile": "To personalize comparisons for {name}, confirm {missing}. I will not change the profile until you confirm it.",
            "model_title": "A field observation is needed for {name}",
            "model": "The learned model for {name} still lacks local evidence. After scouting, confirm whether the canopy is clean or symptoms are present; the observation will train the model only after confirmation.",
            "operation_title": "Post-operation check for {name}",
            "operation_follow_up": "{name}: {operation} was recorded on {day}, but no later outcome has been confirmed. To learn what works in this field without confusing sequence with causation, report what you observed and the observation date.",
            "question": "Reply with the result: no symptoms, compatible symptoms, false alarm, or the latest application (product, dose per ha, date and target).",
        },
    }
    return texts.get(lang, texts["en"])[key].format(**values)


def field_alert_thresholds(connection, field_id):
    thresholds = dict(DEFAULT_ALERT_THRESHOLDS)
    row = connection.execute(
        "SELECT value_json FROM facts WHERE field_id=? AND predicate='alert_thresholds' "
        "ORDER BY updated_at DESC LIMIT 1",
        (field_id,),
    ).fetchone()
    if row:
        stored = safe_json_loads(row["value_json"], {})
        if isinstance(stored, dict):
            for key in DEFAULT_ALERT_THRESHOLDS:
                value = as_float(stored.get(key))
                if value is not None and math.isfinite(value):
                    thresholds[key] = value
            if as_bool(stored.get("raised"), False):
                thresholds["raised"] = True
            if isinstance(stored.get("updated_at"), str) and stored["updated_at"]:
                thresholds["updated_at"] = stored["updated_at"]
            if stored.get("source_proposal_id") is not None:
                thresholds["source_proposal_id"] = stored["source_proposal_id"]
    return thresholds


def signal_summary(observations, language, thresholds=None):
    lang = str(language or "en").lower()[:2]
    thresholds = thresholds or DEFAULT_ALERT_THRESHOLDS
    downy_threshold = as_float(thresholds.get("downy_mildew"), 50.0)
    powdery_threshold = as_float(thresholds.get("powdery_mildew"), 50.0)
    black_rot_threshold = as_float(thresholds.get("black_rot"), 85.0)
    labels = {
        "ca": {
            "downy": "míldiu", "powdery": "oïdi", "degree_hours": "graus-hora",
            "black_rot": "Black rot de la vinya (Guignardia bidwellii)", "today": "avui",
            "forecast": "previst el {day}", "unverified": "; pendent de confirmar al camp",
        },
        "es": {
            "downy": "mildiu", "powdery": "oídio", "degree_hours": "grados-hora",
            "black_rot": "Black rot de la vid (Guignardia bidwellii)", "today": "hoy",
            "forecast": "previsto el {day}", "unverified": "; pendiente de confirmar en campo",
        },
        "en": {
            "downy": "downy mildew", "powdery": "powdery mildew", "degree_hours": "degree-hours",
            "black_rot": "grapevine black rot (Guignardia bidwellii)", "today": "today",
            "forecast": "forecast for {day}", "unverified": "; pending field confirmation",
        },
    }.get(lang, {
        "downy": "downy mildew", "powdery": "powdery mildew", "degree_hours": "degree-hours",
        "black_rot": "grapevine black rot (Guignardia bidwellii)", "today": "today",
        "forecast": "forecast for {day}", "unverified": "; pending field confirmation",
    })
    signals = []
    evidence = []
    alert_diseases = []
    media = []
    alert = False
    wetness_watch = False
    untrained = False
    for item in observations:
        payload = item["payload"]
        disease = payload.get("disease")
        if item["freshness"] != "current":
            continue
        evidence_item = {
            "kind": item["kind"], "source_ref": item["source_ref"],
            "day": payload.get("day"), "fingerprint": item["fingerprint"],
            "disease": disease,
        }
        if payload.get("plot_path"):
            evidence_item["plot_path"] = payload["plot_path"]
        evidence.append(evidence_item)
        if disease in {"downy_mildew", "powdery_mildew"}:
            untrained = untrained or not bool(payload.get("trained", True))
        if disease == "downy_mildew":
            goi = as_float(payload.get("goidanich_daily_risk"), 0.0)
            rossi = as_float(payload.get("rossi_risk"), 0.0)
            if max(goi, rossi) >= downy_threshold:
                alert = True
                alert_diseases.append(disease)
                signals.append(f"{labels['downy']} Goidanich {goi:.1f}% / Rossi {rossi:.1f}%")
        elif disease == "powdery_mildew":
            uc = as_float(payload.get("powdery_uc_risk"), 0.0)
            pmi = as_float(payload.get("powdery_pmi"), 0.0)
            due = bool(payload.get("powdery_pmi_treatment_due"))
            if uc >= powdery_threshold or due:
                alert = True
                alert_diseases.append(disease)
                signals.append(f"{labels['powdery']} UC {uc:.1f}% / PMI {pmi:.1f}")
        elif disease == "black_rot":
            index = as_float(payload.get("black_rot_infection_index"), 0.0)
            inoculum = str(payload.get("black_rot_inoculum_status") or "unknown").lower()
            forecast_max = as_float(payload.get("forecast_max"), 0.0)
            forecast_day = str(payload.get("forecast_first_watch_day") or "").strip()
            wetness_watch = wetness_watch or bool(payload.get("black_rot_wetness_uncertain_watch"))
            if index >= black_rot_threshold or (forecast_max >= black_rot_threshold and forecast_day):
                alert = True
                alert_diseases.append(disease)
                signal_index = index if index >= black_rot_threshold else forecast_max
                timing = labels["today"] if index >= black_rot_threshold else labels["forecast"].format(day=forecast_day)
                uncertainty = labels["unverified"] if inoculum != "present" else ""
                signals.append(
                    f"{labels['black_rot']} {signal_index:.1f} "
                    f"{labels['degree_hours']} {timing}{uncertainty}"
                )
        if disease in alert_diseases and payload.get("plot_path"):
            media.append({
                "type": "photo",
                "path": payload["plot_path"],
                "source_path": payload["plot_path"],
                "caption": signals[-1] if signals else "",
                "mime_type": "image/png",
                "exists": Path(payload["plot_path"]).exists(),
                "disease": disease,
            })
    return {
        "alert": alert,
        "alert_diseases": sorted(set(alert_diseases)),
        "wetness_watch": wetness_watch,
        "untrained": untrained,
        "signals": signals,
        "evidence": evidence,
        "media": media,
    }


def nano_experiment_assessment(observations):
    issues = []
    successes = []
    for item in observations:
        if not item["kind"].startswith("nano_experiment:") or item["freshness"] != "current":
            continue
        payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
        verdict = str(payload.get("verdict") or "").strip().lower()
        if verdict not in NANO_PROBLEM_VERDICTS | NANO_SUCCESS_VERDICTS:
            continue
        steps_run = as_float(payload.get("steps_run"))
        steps_passed = as_float(payload.get("steps_passed"))
        incomplete = (
            steps_run is not None and steps_passed is not None and
            steps_run > 0 and steps_passed < steps_run
        )
        evidence = {
            "kind": item["kind"],
            "source_ref": item["source_ref"],
            "fingerprint": item["fingerprint"],
            "experiment_id": payload.get("experiment_id"),
            "task_id": payload.get("task_id"),
            "task_name": payload.get("task_name"),
            "verdict": verdict or "unknown",
            "steps_run": payload.get("steps_run"),
            "steps_passed": payload.get("steps_passed"),
            "observed_at": item.get("observed_at"),
        }
        if verdict in NANO_PROBLEM_VERDICTS or incomplete:
            evidence["summary"] = str(payload.get("summary") or "")[:500]
            issues.append(evidence)
        elif (
            verdict in NANO_SUCCESS_VERDICTS
            and not incomplete
            and steps_run is not None and steps_passed is not None
            and steps_run >= 1 and steps_passed == steps_run
        ):
            evidence["metrics_after"] = payload.get("metrics_after") or {}
            successes.append(evidence)
    return {"issues": issues, "successes": successes}


def nano_research_query(issue):
    topic = str(issue.get("task_name") or issue.get("task_id") or "field sensor experiment")
    topic = re.sub(r"[^A-Za-z0-9À-ÿ _+./-]+", " ", topic)
    topic = re.sub(r"\s+", " ", topic).strip()[:160]
    return (
        f"LicheeRV Nano {topic} troubleshooting official documentation "
        "field sensor validation"
    )


def derive_nano_insights(connection, profiles):
    stored = 0
    for profile in profiles:
        assessment = nano_experiment_assessment(
            latest_observations(connection, profile["field_id"])
        )
        for success in assessment["successes"]:
            task = str(success.get("task_id") or "unknown")
            predicate = "validated_" + re.sub(r"[^a-z0-9]+", "_", task.lower()).strip("_")
            upsert_fact(
                connection,
                profile["field_id"],
                "nano_experiment",
                predicate,
                {
                    **success,
                    "interpretation": "one recorded experiment passed its declared checks",
                    "causal_claim": False,
                },
                "nano_experiment",
                f"nano-experiment:{success.get('fingerprint')}",
                confidence=1.0,
                status="observed_success",
            )
            stored += 1
    return stored


def missing_profile_items(profile):
    raw = profile["profile"]
    missing = []
    if not profile.get("variety"):
        missing.append("variety")
    if not any(raw.get(key) not in (None, "") for key in ("vine_age", "age", "planting_year")):
        missing.append("vine age or planting year")
    if raw.get("rootstock") in (None, ""):
        missing.append("rootstock")
    return missing


def localized_missing_items(items, language):
    lang = str(language or "en").lower()[:2]
    labels = {
        "ca": {
            "variety": "la varietat",
            "vine age or planting year": "l'edat de les vinyes o l'any de plantació",
            "rootstock": "el portaempelt",
        },
        "es": {
            "variety": "la variedad",
            "vine age or planting year": "la edad de las cepas o el año de plantación",
            "rootstock": "el portainjerto",
        },
    }.get(lang, {})
    return [labels.get(item, item) for item in items]


def localized_operation_description(operation, language):
    lang = str(language or "en").lower()[:2]
    labels = {
        "ca": {
            "treatment": "un tractament", "treated": "un tractament",
            "spray": "una aplicació", "application": "una aplicació",
            "irrigation": "un reg", "fertilization": "una fertilització",
            "pruning": "una poda", "mowing": "una sega",
            "soil_work": "un treball del sòl", "cover_crop": "un treball de coberta vegetal",
            "sensor_installation": "una instal·lació de sensor", "planting": "una plantació",
            "harvest": "una verema",
        },
        "es": {
            "treatment": "un tratamiento", "treated": "un tratamiento",
            "spray": "una aplicación", "application": "una aplicación",
            "irrigation": "un riego", "fertilization": "una fertilización",
            "pruning": "una poda", "mowing": "una siega",
            "soil_work": "un trabajo del suelo", "cover_crop": "un trabajo de cubierta vegetal",
            "sensor_installation": "una instalación de sensor", "planting": "una plantación",
            "harvest": "una vendimia",
        },
        "en": {
            "treatment": "a treatment", "treated": "a treatment",
            "spray": "an application", "application": "an application",
            "irrigation": "an irrigation", "fertilization": "a fertilization",
            "pruning": "a pruning operation", "mowing": "a mowing operation",
            "soil_work": "a soil operation", "cover_crop": "a cover-crop operation",
            "sensor_installation": "a sensor installation", "planting": "a planting operation",
            "harvest": "a harvest",
        },
    }
    operation_type = str(operation.get("operation_type") or "operation")
    text = labels.get(lang, labels["en"]).get(operation_type, operation_type.replace("_", " "))
    payload = operation.get("payload") if isinstance(operation.get("payload"), dict) else {}
    metadata = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {}
    treatment = metadata.get("treatment") if isinstance(metadata.get("treatment"), dict) else {}
    if not treatment and isinstance(payload.get("treatment"), dict):
        treatment = payload["treatment"]
    if not treatment and isinstance(payload.get("details"), dict):
        treatment = payload["details"]
    product = treatment.get("product") or payload.get("product")
    dose = treatment.get("dose") or treatment.get("dose_per_ha") or payload.get("dose")
    details = [str(value).strip() for value in (product, dose) if str(value or "").strip()]
    return text + (f" ({', '.join(details)})" if details else "")


def cooldown_exists(connection, field_id, kind):
    row = connection.execute(
        """
        SELECT id FROM proposals
        WHERE field_id=? AND kind=? AND (
            status IN ('pending','notified','deferred') OR
            (cooldown_until IS NOT NULL AND cooldown_until>?)
        ) LIMIT 1
        """,
        (field_id, kind, iso_now()),
    ).fetchone()
    return bool(row)


def create_proposal(connection, candidate):
    if cooldown_exists(connection, candidate.get("field_id"), candidate["kind"]):
        return None
    now = iso_now()
    cooldown_days = int(candidate.get("cooldown_days", 7))
    cooldown = (utcnow() + dt.timedelta(days=cooldown_days)).isoformat()
    dedupe_key = digest({
        "field": candidate.get("field_id"), "kind": candidate["kind"],
        "evidence": candidate.get("evidence") or [],
    })
    cursor = connection.execute(
        """
        INSERT OR IGNORE INTO proposals(
            field_id, kind, target, priority, title, message, rationale,
            evidence_json, confidence, requires_confirmation, status,
            dedupe_key, cooldown_until, notified_at, created_at, updated_at
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            candidate.get("field_id"), candidate["kind"], candidate.get("target", "farmer"),
            int(candidate["priority"]), candidate["title"], candidate["message"],
            candidate["rationale"], json_text(candidate.get("evidence") or []),
            float(candidate.get("confidence", 0.8)), 1 if candidate.get("requires_confirmation", True) else 0,
            "pending", dedupe_key, cooldown, None, now, now,
        ),
    )
    connection.commit()
    if cursor.rowcount <= 0:
        return None
    return proposal_by_id(connection, cursor.lastrowid)


def proposal_by_id(connection, proposal_id):
    row = connection.execute("SELECT * FROM proposals WHERE id=?", (proposal_id,)).fetchone()
    return proposal_dict(row) if row else None


def proposal_dict(row):
    item = dict(row)
    evidence = safe_json_loads(item.pop("evidence_json"), [])
    item["evidence"] = evidence if isinstance(evidence, list) else []
    item["requires_confirmation"] = bool(item["requires_confirmation"])
    return item


def investigation_kind(topic):
    return f"{INVESTIGATION_KIND_PREFIX}{topic}"


def proposal_evidence_has_hardware(evidence):
    if not isinstance(evidence, list):
        return False
    for item in evidence:
        if not isinstance(item, dict):
            continue
        if "hardware" in (item.get("option_costs") or []):
            return True
        for option in item.get("options") or []:
            if isinstance(option, dict) and option.get("cost") == "hardware":
                return True
    return False


def hardware_option_allowed(connection, field_id, profile=None, repo_path=None, now=None):
    """True while no hardware option has been offered or refused this season."""
    moment = now or utcnow()
    # A refusal is permanent: check every decision ever recorded against a
    # proposal that carried a hardware option, not just recent proposals.
    # Legacy leaf_wetness_research proposals carried the same option.
    refused = connection.execute(
        "SELECT p.kind, p.evidence_json FROM proposals p JOIN decisions d ON d.proposal_id=p.id "
        "WHERE p.field_id=? AND (p.kind LIKE ? OR p.kind='leaf_wetness_research') "
        "AND lower(d.decision)='rejected'",
        (field_id, INVESTIGATION_KIND_PREFIX + "%"),
    ).fetchall()
    for row in refused:
        # Every legacy leaf_wetness_research proposal asked for direct
        # sensing; a refusal of that question is a refusal of the hardware
        # even though old rows did not carry option-cost metadata.
        if (
            row["kind"] == "leaf_wetness_research"
            or proposal_evidence_has_hardware(safe_json_loads(row["evidence_json"], []))
        ):
            return False
    fact = connection.execute(
        "SELECT 1 FROM facts WHERE field_id=? AND predicate='hardware_option_refused' LIMIT 1",
        (field_id,),
    ).fetchone()
    if fact:
        return False
    since = None
    if profile:
        status = season.board_season(
            repo_path or DEFAULT_REPO, [profile], day=moment.date(),
        )
        window = (status.get("fields") or {}).get(field_id)
        if window and window.get("start") and window.get("end"):
            start = parse_date(window.get("start"))
            end = parse_date(window.get("end"))
            if start and end:
                today = moment.date()
                if today < start:
                    # Before this season opens, last season's offer still
                    # counts: the new season has not begun, so the query must
                    # not look from a date in the future and forget the last
                    # one.
                    try:
                        start = start.replace(year=start.year - 1)
                    except ValueError:
                        start = start.replace(year=start.year - 1, day=28)
                since = start.isoformat()
    if not since:
        since = (moment - dt.timedelta(days=HARDWARE_OPTION_COOLDOWN_DAYS)).isoformat()
    rows = connection.execute(
        "SELECT evidence_json FROM proposals "
        "WHERE field_id=? AND (kind LIKE ? OR kind='leaf_wetness_research') "
        "AND created_at>=?",
        (field_id, INVESTIGATION_KIND_PREFIX + "%", since),
    ).fetchall()
    for row in rows:
        if proposal_evidence_has_hardware(safe_json_loads(row["evidence_json"], [])):
            return False
    return True


def wetness_reference_peer(repo_path, profile):
    """A neighbour board that measures leaf wetness, when one is configured.

    The comparison option is offered only when such a peer actually exists; the
    agent must not invite the farmer to request data nobody has.
    """
    config = load_yaml(os.path.join(repo_path, "neighbours.yaml"))
    coordinates = (profile.get("profile") or {}).get("coordinates") or {}
    origin = (coordinates.get("latitude"), coordinates.get("longitude"))
    for raw in (config.get("neighbours") or []):
        if not isinstance(raw, dict) or not raw.get("leaf_wetness_sensor"):
            continue
        peer_coordinates = raw.get("coordinates") if isinstance(raw.get("coordinates"), dict) else {}
        distance = investigations.haversine_km(
            origin, (peer_coordinates.get("latitude"), peer_coordinates.get("longitude")),
        )
        return {
            "peer_name": str(raw.get("name") or raw.get("id") or "veí"),
            "distance_km": f"{distance:.1f}" if distance is not None else "?",
        }
    return None


def run_field_investigations(connection, profile, repo_path, observations=None, now=None):
    field_id = profile["field_id"]
    return investigations.run_investigations(
        connection,
        profile,
        repo_path,
        observations if observations is not None else latest_observations(connection, field_id),
        now=now,
        hardware_option_allowed=hardware_option_allowed(
            connection, field_id, profile=profile, repo_path=repo_path, now=now,
        ),
        wetness_reference_peer=wetness_reference_peer(repo_path, profile),
        alert_thresholds=field_alert_thresholds(connection, field_id),
    )


def open_topic_proposal(connection, field_id, kinds):
    """The last farmer-facing proposal on a topic that has not been closed yet."""
    placeholders = ",".join("?" for _ in kinds)
    row = connection.execute(
        f"SELECT * FROM proposals WHERE field_id=? AND kind IN ({placeholders}) "
        "AND target='farmer' AND notified_at IS NOT NULL AND status!='completed' "
        "ORDER BY created_at DESC LIMIT 1",
        [field_id] + list(kinds),
    ).fetchone()
    return proposal_dict(row) if row else None


def supersede_pending_investigations(connection, field_id, topic, current_id):
    """Close unnotified proposals a newer investigation verdict replaced."""
    if not current_id:
        return []
    kinds = [investigation_kind(topic)]
    if topic == investigations.TOPIC_WETNESS:
        kinds.append("leaf_wetness_research")
    marks = ",".join("?" for _ in kinds)
    rows = connection.execute(
        f"SELECT * FROM proposals WHERE field_id=? AND kind IN ({marks}) "
        "AND status='pending' AND notified_at IS NULL AND outbox_path IS NULL",
        [field_id, *kinds],
    ).fetchall()
    superseded = []
    old_prefix = f"{investigation_kind(topic)}:closure"
    for row in rows:
        proposal = proposal_dict(row)
        if proposal["kind"] == old_prefix:
            continue
        linked = proposal_investigation_id(proposal)
        if linked is None or int(linked) == int(current_id):
            continue
        connection.execute(
            "UPDATE proposals SET status='completed', delivery_status='superseded', updated_at=? WHERE id=?",
            (iso_now(), proposal["id"]),
        )
        superseded.append(proposal["id"])
    if superseded:
        connection.commit()
    return superseded


def investigation_candidates(connection, profile, records):
    """Turn stored findings into farmer messages, or into nothing at all.

    Only an unresolved, decision-relevant finding is worth a message. A closed
    conclusion is sent once, and only when the farmer was already asked about
    that topic; otherwise the finding stays in evidence memory.
    """
    field_id = profile["field_id"]
    language = profile["language"]
    name = profile["name"]
    candidates = []
    latest_by_topic = {}
    for record in records:
        if isinstance(record, dict) and record.get("topic") and record.get("id"):
            topic = record["topic"]
            latest_by_topic[topic] = max(int(latest_by_topic.get(topic) or 0), int(record["id"]))
    for record in records:
        topic = record.get("topic")
        verdict = record.get("verdict")
        if not record.get("id") or not topic:
            continue
        supersede_pending_investigations(
            connection, field_id, topic, latest_by_topic.get(topic, record.get("id")),
        )
        kind = investigation_kind(topic)
        legacy_kinds = [kind]
        if topic == investigations.TOPIC_WETNESS:
            legacy_kinds.append("leaf_wetness_research")
        options = record.get("options") or []
        evidence = [{
            "investigation_id": record["id"],
            "topic": topic,
            "verdict": verdict,
            "question": record.get("question"),
            "method": record.get("method"),
            "sample_size": record.get("sample_size"),
            "options": [option.get("id") for option in options],
            "option_costs": sorted({option.get("cost") for option in options if option.get("cost")}),
            "limitations": record.get("limitations") or [],
        }] + (record.get("evidence") or [])
        if verdict == investigations.VERDICT_MATERIAL:
            rendered = investigations.render_report(language, name, record)
            if not rendered:
                continue
            candidates.append({
                "field_id": field_id, "kind": kind, "target": "farmer",
                "priority": 72, "title": rendered["title"], "message": rendered["message"],
                "rationale": (
                    "A bounded investigation over stored field evidence left a decision-relevant "
                    "question open; the farmer holds the cheapest way to close it."
                ),
                "evidence": evidence,
                "confidence": float(record.get("confidence") or 0.5),
                "requires_confirmation": True, "cooldown_days": 21,
                "investigation_id": record["id"],
            })
            continue
        if verdict not in {
            investigations.VERDICT_NOT_MATERIAL, investigations.VERDICT_RESOLVED_LOCAL,
        }:
            continue
        previous = open_topic_proposal(connection, field_id, legacy_kinds)
        if not previous:
            continue
        rendered = investigations.render_report(language, name, record)
        if not rendered:
            # The question is settled but not worth a message. Close the open
            # proposal anyway so the topic does not stay blocked forever.
            connection.execute(
                "UPDATE proposals SET status='completed', updated_at=? WHERE id=?",
                (iso_now(), previous["id"]),
            )
            connection.commit()
            continue
        candidates.append({
            "field_id": field_id, "kind": f"{kind}:closure", "target": "farmer",
            "priority": 71, "title": rendered["title"], "message": rendered["message"],
            "rationale": (
                "An open question the farmer was already asked about is now settled by the "
                "board's own evidence; closing it is part of the answer."
            ),
            "evidence": evidence,
            "confidence": float(record.get("confidence") or 0.5),
            "requires_confirmation": False, "cooldown_days": 60,
            "investigation_id": record["id"],
            "closes_proposal_id": previous["id"],
        })
    return candidates


RESEARCH_KIND_PREFIX = "research:"
AUTONOMOUS_RESEARCH_OPTIONS = frozenset({
    "deeper_analysis", "forecast_from_relationship",
})


def farmer_actionable_research_options(options):
    """Return only choices that require knowledge or a decision from a person."""
    return [
        option for option in (options or [])
        if isinstance(option, dict)
        and option.get("id")
        and str(option["id"]) not in AUTONOMOUS_RESEARCH_OPTIONS
    ]

# Analyses this adapter already renders itself, in the farmer's language and
# with its own agronomic phrasing. Delivering the engine's generic version too
# would ask the same question twice in one thread.
#
# Everything else the engine finds about a field — a cross-series hypothesis, a
# season unlike its predecessors, a forecast drifting from the station — has no
# adapter topic and must be delivered, or the research never reaches anyone.
ADAPTER_COVERED_ANALYSES = frozenset({
    "threshold_materiality",   # leaf_wetness_proxy
    "ceiling_saturation",      # leaf_wetness_proxy, systematic-station clause
    "neighbour_reports",       # peer_signal_divergence
    "outcome_calibration",     # alert_calibration
})


def deliverable_finding(finding):
    subject = str(finding.get("subject") or "")
    if not subject.startswith("vineyard:"):
        return True
    return str(finding.get("analysis") or "") not in ADAPTER_COVERED_ANALYSES


def current_answer(research, finding):
    """Is this finding still the answer of a question the board still asks?

    A question re-run later may reach another verdict, and a question may be
    withdrawn. Either way the old finding is history, not something to send.
    """
    question_id = finding.get("question_id")
    if not question_id:
        return True
    question = research.execute(
        "SELECT status FROM questions WHERE id=?", (question_id,),
    ).fetchone()
    if question is not None and question["status"] != "open":
        return False
    import engine as research_engine
    latest = research_engine.current_finding_row(research, question_id)
    return latest is None or int(latest["id"]) == int(finding.get("id") or 0)


def stale_study(finding, now=None):
    """Is this a standing study whose data ended too long ago to ask about?

    "Do you see this in the vineyard?" is a question for the days the finding
    describes. After the season the studies stop moving; their last answers
    stay in the notebook and are not put to anyone as a question.
    """
    if finding.get("analysis") not in STANDING_STUDY_ANALYSES:
        return False
    end = parse_date(finding.get("window_end"))
    if end is None:
        return False
    today = (now or utcnow()).date()
    return end < today - dt.timedelta(days=RESEARCH_STUDY_STALE_DAYS)


# Results that a person reads in the research notebook. They have no sentence for
# a grower yet, so they never become a message of their own.
NOTEBOOK_ANALYSES = frozenset({"timed_association", "confirm_association"})


def research_findings(params, limit=5, *, field_id=None, include_board_wide=True,
                      excluded_evidence=(), excluded_analyses=(), excluded_kinds=()):
    """Open findings the general engine wants a person to see.

    Subjects the vineyard adapter already covers are left out: the pack asks
    those questions through this skill's own topics, and nobody needs the same
    question twice in one message thread.
    """
    state_dir = (
        params.get("research_state_dir")
        or os.environ.get("NORA_STATE_DIR")
        or "/root/.picoclaw/workspace/research"
    )
    database = Path(state_dir, "research.db")
    if not database.exists() or limit <= 0:
        return []
    try:
        import engine as research_engine
    except ImportError:
        return []
    try:
        connection = sqlite3.connect(
            database.resolve().as_uri() + "?mode=ro", uri=True, timeout=30.0,
        )
        connection.execute("PRAGMA busy_timeout=30000")
        connection.row_factory = sqlite3.Row
        try:
            clauses = ["status='open'", "verdict=?"]
            values = [research_engine.VERDICT_MATERIAL]
            if field_id is not None:
                subject_clause = "subject=?"
                if include_board_wide:
                    subject_clause = "(" + subject_clause + " OR substr(subject,1,9)!='vineyard:')"
                clauses.append(subject_clause)
                values.append(research_subject(field_id))
            represented = set(excluded_evidence)
            blocked_kinds = set(excluded_kinds)
            excluded_kinds = set(excluded_analyses) | NOTEBOOK_ANALYSES
            findings = []
            # Stream until the eligible batch is full. A SQL limit before these
            # gates lets covered, computation-only or already-proposed rows
            # permanently hide the rest of the delivery queue.
            rows = connection.execute(
                "SELECT * FROM findings WHERE " + " AND ".join(clauses)
                + " ORDER BY updated_at DESC, id DESC", values,
            )
            for row in rows:
                if row["analysis"] in excluded_kinds:
                    continue
                try:
                    item = research_engine.finding_dict(row)
                except (TypeError, ValueError):
                    continue
                if not deliverable_finding(item):
                    continue
                if not current_answer(connection, item):
                    continue
                if stale_study(item):
                    continue
                # A kind in its cooldown must not take a slot in the batch.
                if research_kind(item) in blocked_kinds:
                    continue
                options = farmer_actionable_research_options(item.get("options"))
                if not options:
                    continue
                if digest(research_proposal_evidence(item, options)) in represented:
                    continue
                findings.append(item)
                if len(findings) >= limit:
                    break
        finally:
            connection.close()
    except Exception:
        return []
    return findings


def display_measurement(value, digits=1):
    if value is None:
        return None
    try:
        number = round(float(value), digits)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return str(int(number)) if number.is_integer() else f"{number:.{digits}f}"


def report_metric(report, section, key):
    holder = report.get(section) if isinstance(report.get(section), dict) else {}
    value = as_float(holder.get(key))
    if value is None or not math.isfinite(value):
        return None
    return value


def metric_range(reports, section, key, digits=1):
    values = [report_metric(report, section, key) for report in reports]
    values = [value for value in values if value is not None and math.isfinite(value)]
    if not values:
        return None
    low, high = min(values), max(values)
    if abs(high - low) < 10 ** (-digits):
        return display_measurement(low, digits)
    return f"{display_measurement(low, digits)}-{display_measurement(high, digits)}"


def latest_season_condition_reports(repo_path, profiles):
    """Read current observed-season artifacts; never use forecast data here."""
    results_dir = Path(repo_path) / "results"
    reports = []
    for profile in profiles:
        candidates = list(results_dir.glob(
            f"season_climate_{profile['field_id']}_*.json"
        ))
        parsed = []
        for path in candidates:
            try:
                report = strict_json_loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(report, dict):
                continue
            if report.get("status") not in {None, "success"}:
                continue
            end = parse_date(report.get("end"))
            if not end:
                continue
            parsed.append((end, path.stat().st_mtime, path, report))
        if not parsed:
            continue
        end, _, path, report = max(parsed, key=lambda item: (item[0], item[1]))
        if end < utcnow().date() - dt.timedelta(days=3):
            continue
        report["_profile"] = profile
        report["_source_path"] = str(path)
        reports.append(report)
    return reports


def _max_report_metric(reports, section, key):
    values = [
        report_metric(report, section, key)
        for report in reports
    ]
    values = [value for value in values if value is not None]
    return max(values) if values else None


def condition_interpretation(language, reports):
    lang = str(language or "en").lower()[:2]
    recent = "preharvest_or_recent_30d"
    hourly = "preharvest_or_recent_30d_hourly"
    days = _max_report_metric(reports, recent, "days") or 0
    rain = _max_report_metric(reports, recent, "rain_total_mm")
    dry_spell = _max_report_metric(reports, recent, "longest_dry_spell_days")
    heat_days = _max_report_metric(reports, recent, "heat_days_ge_30c") or 0
    extreme_heat_days = _max_report_metric(reports, recent, "heat_days_ge_35c") or 0
    maximum_temperature = _max_report_metric(reports, recent, "temperature_max_c")
    diurnal_range = _max_report_metric(reports, recent, "mean_diurnal_range_c")
    tropical_nights = _max_report_metric(reports, recent, "tropical_nights_ge_20c") or 0
    night_temperature = _max_report_metric(reports, hourly, "night_temperature_mean_c")
    night_humidity = _max_report_metric(reports, hourly, "night_humidity_mean_pct") or 0
    dry = (
        (rain is not None and rain <= 5.0)
        or (dry_spell is not None and dry_spell >= 14)
    )
    hot = bool(days) and heat_days >= max(3, days * 0.2)
    warm_nights = (
        (night_temperature is not None and night_temperature >= 20.0)
        or (bool(days) and tropical_nights >= max(5, days * 0.25))
    )
    humid_nights = night_humidity >= 80.0
    texts = {
        "ca": {
            "dry_hot": "Maduració i mida de la baia: la sequedat i la calor afavoreixen la concentració i l'avanç de la maduració mentre la vinya manté activitat. Si l'estrès hídric s'intensifica, pot frenar la fotosíntesi, el creixement de la baia i l'acumulació de sucre.",
            "dry": "Maduració i mida de la baia: l'aigua disponible és el principal factor limitant; una sequedat prolongada redueix l'expansió de la baia i, si l'estrès s'intensifica, també pot alentir l'acumulació de sucre.",
            "hot": "Maduració: la calor afavoreix una maduració més ràpida i una concentració més primerenca del raïm.",
            "extreme_heat": "Calor extrema: les màximes elevades augmenten el risc de cremada, deshidratació de la baia i aturada fotosintètica durant les hores més càlides.",
            "warm_nights": "Acidesa: les nits càlides augmenten la respiració de la baia i afavoreixen una pèrdua més ràpida d'àcids.",
            "humid_nights": "Sanitat del dosser: la humitat nocturna alta prolonga el microclima humit entre fulles i raïms i augmenta la pressió potencial de fongs.",
            "wide_range": "Equilibri tèrmic: una amplitud marcada entre dia i nit afavoreix la conservació d'acidesa i aromes respecte d'un règim de nits igualment càlides.",
            "narrow_range": "Equilibri tèrmic: la baixa amplitud entre dia i nit, combinada amb nits càlides, afavoreix una respiració sostinguda i una pèrdua més ràpida d'acidesa.",
            "neutral": "Maduració: la temperatura i l'aigua dels darrers 30 dies no mostren una pressió extrema sobre el desenvolupament de la baia.",
            "water_unavailable": "No hi ha dada de pluja per a aquest període; no interpreto la disponibilitat d'aigua.",
        },
        "es": {
            "dry_hot": "Maduración y tamaño de baya: la sequedad y el calor favorecen la concentración y el avance de la maduración mientras la vid mantiene actividad. Si el estrés hídrico se intensifica, puede frenar la fotosíntesis, el crecimiento de la baya y la acumulación de azúcar.",
            "dry": "Maduración y tamaño de baya: el agua disponible es el principal factor limitante; una sequedad prolongada reduce la expansión de la baya y, si el estrés se intensifica, también puede ralentizar la acumulación de azúcar.",
            "hot": "Maduración: el calor favorece una maduración más rápida y una concentración más temprana de la uva.",
            "extreme_heat": "Calor extremo: las máximas elevadas aumentan el riesgo de quemadura, deshidratación de la baya y parada fotosintética durante las horas más cálidas.",
            "warm_nights": "Acidez: las noches cálidas aumentan la respiración de la baya y favorecen una pérdida más rápida de ácidos.",
            "humid_nights": "Sanidad del dosel: la humedad nocturna alta prolonga el microclima húmedo entre hojas y racimos y aumenta la presión potencial de hongos.",
            "wide_range": "Equilibrio térmico: una amplitud marcada entre día y noche favorece la conservación de acidez y aromas respecto a un régimen de noches igualmente cálidas.",
            "narrow_range": "Equilibrio térmico: la baja amplitud entre día y noche, combinada con noches cálidas, favorece una respiración sostenida y una pérdida más rápida de acidez.",
            "neutral": "Maduración: la temperatura y el agua de los últimos 30 días no muestran una presión extrema sobre el desarrollo de la baya.",
            "water_unavailable": "No hay dato de lluvia para este periodo; no interpreto la disponibilidad de agua.",
        },
        "en": {
            "dry_hot": "Ripening and berry size: dry, warm conditions favour concentration and faster ripening while vines remain active. If water stress intensifies, it can slow photosynthesis, berry growth, and sugar accumulation.",
            "dry": "Ripening and berry size: available water is the main limiting factor; prolonged dryness reduces berry expansion and, under stronger stress, can also slow sugar accumulation.",
            "hot": "Ripening: warm conditions favour faster ripening and earlier grape concentration.",
            "extreme_heat": "Extreme heat: high maxima increase the risk of sunburn, berry dehydration, and photosynthetic shutdown during the hottest hours.",
            "warm_nights": "Acidity: warm nights increase berry respiration and favour faster acid loss.",
            "humid_nights": "Canopy health: high night humidity prolongs the humid microclimate around leaves and clusters and raises potential fungal pressure.",
            "wide_range": "Thermal balance: a marked day-night range favours acid and aroma retention compared with a regime of equally warm nights.",
            "narrow_range": "Thermal balance: a narrow day-night range combined with warm nights favours sustained respiration and faster acid loss.",
            "neutral": "Ripening: temperature and water conditions over the last 30 days show no extreme pressure on berry development.",
            "water_unavailable": "Rain data for this period is unavailable, so water availability is not interpreted.",
        },
    }
    text = texts.get(lang, texts["en"])
    messages = []
    if dry and hot:
        messages.append(text["dry_hot"])
    elif dry:
        messages.append(text["dry"])
    elif hot:
        messages.append(text["hot"])
    if extreme_heat_days > 0 or (maximum_temperature is not None and maximum_temperature >= 35.0):
        messages.append(text["extreme_heat"])
    if warm_nights:
        messages.append(text["warm_nights"])
    if humid_nights:
        messages.append(text["humid_nights"])
    if diurnal_range is not None and diurnal_range >= 12.0:
        messages.append(text["wide_range"])
    elif warm_nights and diurnal_range is not None and 0 <= diurnal_range <= 8.0:
        messages.append(text["narrow_range"])
    if rain is None:
        messages.append(text["water_unavailable"])
    return " ".join(messages or [text["neutral"]])


def comparison_metric(report, window_name, section, key, coverage_key):
    windows = report.get("comparison_windows") or {}
    window = windows.get(window_name) if isinstance(windows, dict) else None
    if not isinstance(window, dict):
        return None
    coverage = window.get("coverage") if isinstance(window.get("coverage"), dict) else {}
    if as_float(coverage.get(coverage_key)) is None or float(coverage[coverage_key]) < 70.0:
        return None
    section_data = window.get(section) if isinstance(window.get(section), dict) else {}
    return as_float(section_data.get(key))


def directional_change(language, value, unit, digits=1):
    lang = str(language or "en").lower()[:2]
    shown = display_measurement(abs(value), digits)
    if abs(value) < 10 ** (-digits):
        stable = {"ca": "sense canvi", "es": "sin cambios", "en": "unchanged"}
        return stable.get(lang, stable["en"])
    directions = {
        "ca": ("més alta", "més baixa"),
        "es": ("más alta", "más baja"),
        "en": ("higher", "lower"),
    }
    direction = directions.get(lang, directions["en"])[0 if value > 0 else 1]
    return f"{shown} {unit} {direction}"


def render_comparison(language, report, window_name):
    lang = str(language or "en").lower()[:2]
    recent = report.get("preharvest_or_recent_30d") or {}
    recent_hourly = report.get("preharvest_or_recent_30d_hourly") or {}
    metrics = []
    pairs = (
        ("temperature", as_float(recent.get("temperature_mean_c")),
         comparison_metric(report, window_name, "daily", "temperature_mean_c", "temperature_pct")),
        ("rain", as_float(recent.get("rain_total_mm")),
         comparison_metric(report, window_name, "daily", "rain_total_mm", "precipitation_pct")),
        ("night_temperature", as_float(recent_hourly.get("night_temperature_mean_c")),
         comparison_metric(report, window_name, "hourly", "night_temperature_mean_c", "temperature_pct")),
        ("night_humidity", as_float(recent_hourly.get("night_humidity_mean_pct")),
         comparison_metric(report, window_name, "hourly", "night_humidity_mean_pct", "humidity_pct")),
    )
    labels = {
        "ca": {
            "preceding_30d": "Respecte als 30 dies anteriors",
            "same_30d_previous_year": "Respecte al mateix període de l'any passat",
            "temperature": "temperatura mitjana {change}",
            "rain": "pluja {current} mm davant de {baseline} mm",
            "night_temperature": "temperatura nocturna {change}",
            "night_humidity": "humitat nocturna {change}",
        },
        "es": {
            "preceding_30d": "Respecto a los 30 días anteriores",
            "same_30d_previous_year": "Respecto al mismo periodo del año pasado",
            "temperature": "temperatura media {change}",
            "rain": "lluvia {current} mm frente a {baseline} mm",
            "night_temperature": "temperatura nocturna {change}",
            "night_humidity": "humedad nocturna {change}",
        },
        "en": {
            "preceding_30d": "Compared with the preceding 30 days",
            "same_30d_previous_year": "Compared with the same period last year",
            "temperature": "mean temperature {change}",
            "rain": "rain {current} mm versus {baseline} mm",
            "night_temperature": "night temperature {change}",
            "night_humidity": "night humidity {change}",
        },
    }
    text = labels.get(lang, labels["en"])
    for name, current, baseline in pairs:
        if current is None or baseline is None:
            continue
        if name == "rain":
            metrics.append(text[name].format(
                current=display_measurement(current),
                baseline=display_measurement(baseline),
            ))
        else:
            unit = "percentage points" if name == "night_humidity" and lang == "en" else (
                "puntos" if name == "night_humidity" and lang == "es" else (
                    "punts" if name == "night_humidity" else "°C"
                )
            )
            metrics.append(text[name].format(
                change=directional_change(language, current - baseline, unit),
            ))
    if not metrics:
        return None
    return text[window_name] + ": " + "; ".join(metrics) + "."


def render_monthly_context(language, report):
    lang = str(language or "en").lower()[:2]
    month_names = {
        "ca": ("gener", "febrer", "març", "abril", "maig", "juny", "juliol", "agost", "setembre", "octubre", "novembre", "desembre"),
        "es": ("enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre"),
        "en": ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"),
    }
    partial_labels = {
        "ca": "fins al dia {day}",
        "es": "hasta el día {day}",
        "en": "through day {day}",
    }
    report_end = parse_date(report.get("end"))
    rows = []
    for month, values in sorted((report.get("monthly") or {}).items())[-3:]:
        if not isinstance(values, dict):
            continue
        days = as_float(values.get("days")) or 0
        if not days:
            continue
        temperature = as_float(values.get("temperature_mean_c"))
        rain = as_float(values.get("rain_total_mm"))
        if (
            temperature is None or rain is None
            or (as_float(values.get("days_with_temperature")) or 0) / days < 0.7
            or (as_float(values.get("days_with_precipitation")) or 0) / days < 0.7
        ):
            continue
        try:
            year, month_number = (int(part) for part in month.split("-", 1))
            month_label = f"{month_names.get(lang, month_names['en'])[month_number - 1]} {year}"
            if report_end and report_end.year == year and report_end.month == month_number:
                month_label += " (" + partial_labels.get(lang, partial_labels["en"]).format(
                    day=report_end.day,
                ) + ")"
        except (ValueError, IndexError):
            month_label = month
        rows.append(
            f"{month_label}: {display_measurement(temperature)} °C, "
            f"{display_measurement(rain)} mm"
        )
    if len(rows) < 2:
        return None
    prefix = {
        "ca": "Evolució mensual (temperatura mitjana, pluja)",
        "es": "Evolución mensual (temperatura media, lluvia)",
        "en": "Monthly evolution (mean temperature, rain)",
    }.get(lang, "Monthly evolution (mean temperature, rain)")
    return prefix + ": " + "; ".join(rows) + "."


def render_field_condition_result(language, reports):
    """Describe grape-growing conditions, not the research engine's ledger."""
    if not reports:
        return None
    lang = str(language or "en").lower()[:2]
    texts = {
        "ca": {
            "title": "Condicions de maduració de la vinya",
            "observed": "Dades observades fins al {end}.",
            "group": "{fields} ({varieties}; estació {station})",
            "recent": "Darrers 30 dies:",
            "water": "Aigua: {rain} mm de pluja; ratxa seca màxima de {dry_spell} dies.",
            "thermal": "Perfil tèrmic: temperatura mitjana {temperature} °C; màxima diürna registrada {maximum} °C (mitjana de les màximes {mean_maximum} °C); mínima nocturna registrada {night_minimum} °C; amplitud tèrmica diària mitjana {diurnal_range} °C; {heat_days} dies amb màxima >=30 °C; {tropical_nights} nits tropicals.",
            "humidity": "Humitat nocturna mitjana: {night_humidity}%.",
            "solar": " Radiació solar mitjana: {value} MJ/m²/dia.",
            "effect": "Efecte probable sobre el raïm: {interpretation}",
            "berry": "Per interpretar la maduració real calen mesures de la baia: Brix, acidesa titulable i pH, i el pes de la baia o la càrrega del cep.",
            "shared": "Aquests camps comparteixen la mateixa estació; el clima és comú. Les diferències entre camps poden reflectir sòl, orientació, vigor i maneig.",
        },
        "es": {
            "title": "Condiciones de maduración del viñedo",
            "observed": "Datos observados hasta el {end}.",
            "group": "{fields} ({varieties}; estación {station})",
            "recent": "Últimos 30 días:",
            "water": "Agua: {rain} mm de lluvia; racha seca máxima de {dry_spell} días.",
            "thermal": "Perfil térmico: temperatura media {temperature} °C; máxima diurna registrada {maximum} °C (media de las máximas {mean_maximum} °C); mínima nocturna registrada {night_minimum} °C; amplitud térmica diaria media {diurnal_range} °C; {heat_days} días con máxima >=30 °C; {tropical_nights} noches tropicales.",
            "humidity": "Humedad nocturna media: {night_humidity}%.",
            "solar": " Radiación solar media: {value} MJ/m²/día.",
            "effect": "Efecto probable sobre la uva: {interpretation}",
            "berry": "Para interpretar la maduración real hacen falta medidas de la baya: Brix, acidez titulable y pH, y el peso de la baya o la carga del cep.",
            "shared": "Estos campos comparten la misma estación; el clima es común. Las diferencias entre campos pueden reflejar suelo, orientación, vigor y manejo.",
        },
        "en": {
            "title": "Vineyard ripening conditions",
            "observed": "Observed data through {end}.",
            "group": "{fields} ({varieties}; station {station})",
            "recent": "Last 30 days:",
            "water": "Water: {rain} mm rain; longest dry spell {dry_spell} days.",
            "thermal": "Thermal profile: mean temperature {temperature} °C; recorded daytime maximum {maximum} °C (mean daily maximum {mean_maximum} °C); recorded night minimum {night_minimum} °C; mean daily thermal range {diurnal_range} °C; {heat_days} days with maximum >=30 °C; {tropical_nights} tropical nights.",
            "humidity": "Mean night humidity: {night_humidity}%.",
            "solar": " Mean solar exposure: {value} MJ/m²/day.",
            "effect": "Likely effect on grapes: {interpretation}",
            "berry": "Interpreting actual ripening still requires berry measurements: Brix, titratable acidity and pH, and berry weight or crop load.",
            "shared": "These fields share one station, so their climate is common. Differences among fields may reflect soil, aspect, vigour, and management.",
        },
    }
    text = texts.get(lang, texts["en"])
    groups = {}
    for report in reports:
        groups.setdefault(str(report.get("station") or "?"), []).append(report)
    ends = [str(report.get("end")) for report in reports if report.get("end")]
    lines = [text["observed"].format(end=max(ends) if ends else "?")]
    for station, grouped in sorted(groups.items()):
        names = [str(report.get("field_name") or report.get("field_id")) for report in grouped]
        varieties = sorted({
            str(report.get("variety") or "").strip()
            for report in grouped if str(report.get("variety") or "").strip()
        })
        solar_value = metric_range(
            grouped, "preharvest_or_recent_30d", "solar_energy_mean_daily_mj_m2",
        )
        solar_number = min([
            report_metric(report, "preharvest_or_recent_30d", "solar_energy_mean_daily_mj_m2")
            for report in grouped
            if report_metric(report, "preharvest_or_recent_30d", "solar_energy_mean_daily_mj_m2") is not None
        ] or [0])
        solar = (
            text["solar"].format(value=solar_value)
            if solar_value is not None and 8.0 <= solar_number <= 35.0 else ""
        )
        group_lines = [text["group"].format(
            fields=", ".join(names),
            varieties=", ".join(varieties) or "?",
            station=station,
        ), text["recent"]]
        water_values = {
            "rain": metric_range(
                grouped, "preharvest_or_recent_30d", "rain_total_mm",
            ),
            "dry_spell": metric_range(
                grouped, "preharvest_or_recent_30d", "longest_dry_spell_days", 0,
            ),
        }
        if all(value is not None for value in water_values.values()):
            group_lines.append(text["water"].format(**water_values))
        thermal_values = {
            "temperature": metric_range(
                grouped, "preharvest_or_recent_30d", "temperature_mean_c",
            ),
            "maximum": metric_range(
                grouped, "preharvest_or_recent_30d", "temperature_max_c",
            ),
            "mean_maximum": metric_range(
                grouped, "preharvest_or_recent_30d", "mean_daily_max_c",
            ),
            "night_minimum": metric_range(
                grouped, "preharvest_or_recent_30d_hourly", "night_temperature_min_c",
            ),
            "diurnal_range": metric_range(
                grouped, "preharvest_or_recent_30d", "mean_diurnal_range_c",
            ),
            "heat_days": metric_range(
                grouped, "preharvest_or_recent_30d", "heat_days_ge_30c", 0,
            ),
            "tropical_nights": metric_range(
                grouped, "preharvest_or_recent_30d", "tropical_nights_ge_20c", 0,
            ),
        }
        if all(value is not None for value in thermal_values.values()):
            group_lines.append(text["thermal"].format(**thermal_values))
        night_humidity = metric_range(
            grouped, "preharvest_or_recent_30d_hourly", "night_humidity_mean_pct",
        )
        if night_humidity is not None:
            group_lines.append(text["humidity"].format(night_humidity=night_humidity))
        if solar:
            group_lines[-1] += solar
        lines.append("\n".join(group_lines))
        lines.append(text["effect"].format(
            interpretation=condition_interpretation(language, grouped),
        ))
        for window_name in ("preceding_30d", "same_30d_previous_year"):
            comparison = render_comparison(language, grouped[0], window_name)
            if comparison:
                lines.append(comparison)
        monthly = render_monthly_context(language, grouped[0])
        if monthly:
            lines.append(monthly)
        if len(grouped) > 1:
            lines.append(text["shared"])
    lines.append(text["berry"])
    return {
        "title": text["title"],
        "message": "\n\n".join(lines),
        "sources": [
            {
                "field_id": report.get("field_id"),
                "path": report.get("_source_path"),
                "end": report.get("end"),
                "station": report.get("station"),
            }
            for report in reports
        ],
    }


def growing_season(params, profiles, lead_days=0):
    """Season status of the board today; in season when it cannot be read."""
    params = params or {}
    return season.board_season(
        params.get("repo_path") or DEFAULT_REPO, profiles,
        day=params.get("today"), lead_days=lead_days,
    )


def season_window_for(status, field_id):
    """The field's own (start, end) dates when the board knows its season."""
    if not isinstance(status, dict):
        return None
    fields = status.get("fields") if isinstance(status.get("fields"), dict) else {}
    window = fields.get(field_id) if field_id else None
    if not isinstance(window, dict):
        return None
    start = parse_date(window.get("start"))
    end = parse_date(window.get("end"))
    if not start or not end:
        return None
    return start, end


def field_in_season(status, field_id, today):
    """Per-field season gate; fall back to the board only when unknown."""
    window = season_window_for(status, field_id)
    if window:
        start, end = window
        return start <= today <= end
    return bool(isinstance(status, dict) and status.get("active"))


def close_out_of_season_proposals(connection, field_ids=None):
    """Withdraw seasonal messages that were queued but not sent before the season ended."""
    kinds = ",".join("?" for _ in SEASONAL_PROPOSAL_KINDS)
    values = [iso_now(), *SEASONAL_PROPOSAL_KINDS, INVESTIGATION_KIND_PREFIX + "%"]
    field_clause = ""
    if field_ids is not None:
        identifiers = sorted({str(item) for item in field_ids if item})
        if not identifiers:
            return 0
        marks = ",".join("?" for _ in identifiers)
        field_clause = f" AND field_id IN ({marks})"
        values.extend(identifiers)
    cursor = connection.execute(
        f"""
        UPDATE proposals SET status='completed', delivery_status='out_of_season', updated_at=?
        WHERE status='pending' AND notified_at IS NULL AND outbox_path IS NULL
          AND target='farmer' AND (kind IN ({kinds}) OR kind LIKE ?){field_clause}
        """,
        values,
    )
    connection.commit()
    return int(cursor.rowcount or 0)


def board_day(params):
    """Today on the board's own calendar."""
    return parse_date((params or {}).get("today")) or dt.date.today()


def first_symptom_enabled(params):
    """The question is on unless the board's configuration turns it off.

    ``notifications.first_symptom_question: false`` in the field repository's
    configuration, or the same parameter on a call, switches it off.
    """
    params = params or {}
    if params.get("first_symptom_question") not in (None, ""):
        return as_bool(params.get("first_symptom_question"), True)
    config = load_yaml(os.path.join(params.get("repo_path") or DEFAULT_REPO, "agent_config.yaml"))
    setting = (config.get("notifications") or {}).get("first_symptom_question")
    if isinstance(setting, dict):
        setting = setting.get("enabled")
    return True if setting is None else as_bool(setting, True)


def short_field_label(profile):
    return str(
        (profile.get("profile") or {}).get("block")
        or profile.get("name") or profile.get("field_id") or ""
    )


def compact_labels(labels):
    """N1, N2, N3, N5 reads as N1–N3, N5."""
    parts = [re.fullmatch(r"(\D*)(\d+)", label) for label in labels]
    shown = []
    index = 0
    while index < len(labels):
        end = index
        while (
            parts[end] and end + 1 < len(labels) and parts[end + 1]
            and parts[end + 1].group(1) == parts[end].group(1)
            and int(parts[end + 1].group(2)) == int(parts[end].group(2)) + 1
        ):
            end += 1
        if end - index >= 2:
            shown.append(f"{labels[index]}–{labels[end]}")
        else:
            shown.extend(labels[index:end + 1])
        index = end + 1
    return ", ".join(shown)


def question_site(profiles):
    """How the fields a question covers are named in its heading."""
    places = {str(profile.get("location") or "").split(",")[0].strip() for profile in profiles}
    place = places.pop() if len(places) == 1 else ""
    if len(profiles) == 1:
        block = str((profiles[0].get("profile") or {}).get("block") or "")
        if place and block:
            return f"{place} ({block})"
        return place or str(profiles[0]["name"])
    labels = compact_labels([short_field_label(profile) for profile in profiles])
    return f"{place} ({labels})" if place else labels


def first_symptom_days(connection, profiles, since):
    """For each field, the earliest day this season's first symptom is recorded for."""
    marks = ",".join("?" for _ in FIRST_SYMPTOM_TYPES)
    found = {}
    for profile in profiles:
        row = connection.execute(
            f"SELECT MIN(occurred_at) AS day FROM operations WHERE field_id=? AND disease_id=? "
            f"AND lower(operation_type) IN ({marks}) AND occurred_at>=?",
            [profile["field_id"], FIRST_SYMPTOM_DISEASE, *FIRST_SYMPTOM_TYPES, since],
        ).fetchone()
        if row and row["day"]:
            found[profile["field_id"]] = str(row["day"])[:10]
    return found


def first_symptom_week(day):
    """The week a question belongs to, or nothing on a day it is not asked."""
    late = (day.weekday() - FIRST_SYMPTOM_WEEKDAY) % 7
    if late > FIRST_SYMPTOM_CATCH_UP_DAYS:
        return None
    year, week, _ = (day - dt.timedelta(days=late)).isocalendar()
    return f"{year}-W{week:02d}"


def render_first_symptom_question(language, asked, known, day, season_start=None):
    """The question as the grower reads it.

    Every example is an answer the board understands and keeps when it is
    sent back word for word on the day of the question. A record dated before
    the season is refused, and in the first days of the season "Tuesday" and
    "three days ago" are still before it: there the examples name the first
    day of the season instead.
    """
    lang = str(language or "en").lower()[:2]
    words = FIRST_SYMPTOM_TEXT.get(lang, FIRST_SYMPTOM_TEXT["en"])
    site = question_site(asked)
    heading = f"{words['disease']} · {site}"
    several = len(asked) > 1

    def in_season(candidate):
        return max(candidate, season_start) if season_start else candidate

    # The Tuesday a reply read on this day would mean.
    spotted = in_season(day - dt.timedelta(days=(day.weekday() - 1) % 7))
    weekday = words["weekdays"][spotted.weekday()]
    date = in_season(day - dt.timedelta(days=3)).strftime("%d/%m")
    yesterday_counts = in_season(day - dt.timedelta(days=1)) < day
    examples = [
        (words["spots_at"] if several else words["spots"]).format(
            weekday=weekday, field=short_field_label(asked[1]) if several else "",
        ),
        words["clean"] if yesterday_counts else words["clean_today"],
        (words["treatment_all"] if several else words["treatment"]).format(date=date),
        words["not_inspected"],
    ]
    lines = [heading, words["question"]]
    if known:
        lines.append(words["known"].format(items=", ".join(
            f"{label} ({found[8:10]}/{found[5:7]})" for label, found in known
        )))
    lines += ["", words["reply"]] + ["  " + words["quote"].format(example) for example in examples]
    return {"title": heading, "message": "\n".join(lines), "site": site, "examples": examples}


def first_symptom_question_candidate(connection, profiles, params):
    """Ask once a week, in season, about the fields whose first symptom is not on record."""
    if not profiles or not first_symptom_enabled(params):
        return None
    status = growing_season(params, profiles)
    # A season that cannot be read is no licence to ask all year.
    if not (status.get("active") and status.get("known")):
        return None
    today = board_day(params)
    week = first_symptom_week(today)
    if not week:
        return None
    window_map = {}
    for profile in profiles:
        window = season_window_for(status, profile["field_id"])
        if window:
            window_map[profile["field_id"]] = window
    if not window_map:
        board_window_start = parse_date(status.get("start"))
        board_window_end = parse_date(status.get("end"))
        if not board_window_start or not board_window_end:
            return None
        for profile in profiles:
            window_map[profile["field_id"]] = (board_window_start, board_window_end)
    season_profiles = []
    for profile in profiles:
        window = window_map.get(profile["field_id"])
        if not window:
            continue
        start, end = window
        if not (start <= today <= end):
            continue
        season_profiles.append(profile)
    if not season_profiles:
        return None
    asking_day = today - dt.timedelta(days=(today.weekday() - FIRST_SYMPTOM_WEEKDAY) % 7)
    # Catching up is for a board that was off on its asking day, not for a
    # season that opens in the middle of a week: the first question waits
    # for the first asking day in that field's season.
    eligible = [
        profile for profile in season_profiles
        if asking_day >= window_map[profile["field_id"]][0]
    ]
    if not eligible:
        return None
    asked_before = connection.execute(
        "SELECT * FROM proposals WHERE kind=? ORDER BY id DESC LIMIT 8", (FIRST_SYMPTOM_KIND,),
    ).fetchall()
    if any((first_symptom_question_of(proposal_dict(row)) or {}).get("week") == week for row in asked_before):
        return None
    found = {}
    for profile in eligible:
        start, _ = window_map[profile["field_id"]]
        since = (start - dt.timedelta(days=FIRST_SYMPTOM_LOOKBACK_DAYS)).isoformat()
        found.update(first_symptom_days(connection, [profile], since))
    asked = [profile for profile in eligible if profile["field_id"] not in found]
    if not asked:
        return None
    known = [
        (short_field_label(profile), found[profile["field_id"]])
        for profile in eligible if profile["field_id"] in found
    ]
    opening = min(window_map[profile["field_id"]][0] for profile in eligible)
    rendered = render_first_symptom_question(eligible[0]["language"], asked, known, today, opening)
    return {
        # One message for the board: it is kept under an eligible field.
        "field_id": eligible[0]["field_id"],
        "kind": FIRST_SYMPTOM_KIND,
        "target": "farmer",
        "priority": FIRST_SYMPTOM_PRIORITY,
        "title": rendered["title"],
        "message": rendered["message"],
        "rationale": (
            "The day of the first symptom, with the clean inspections and treatments "
            "before it, is the observation an infection model is checked against. "
            "It is asked for; no risk is stated."
        ),
        "evidence": [
            {"first_symptom_question": {
                "disease": FIRST_SYMPTOM_DISEASE,
                "week": week,
                "site": rendered["site"],
                "fields": [profile["field_id"] for profile in asked],
                "recorded": found,
            }},
            {"alert_diseases": [FIRST_SYMPTOM_DISEASE]},
        ],
        "confidence": 1.0,
        "requires_confirmation": True,
        # One a week is enforced above, by the week itself.
        "cooldown_days": 0,
    }


def first_symptom_question_of(proposal):
    """The fields and disease a weekly question was put about."""
    if not proposal or proposal.get("kind") != FIRST_SYMPTOM_KIND:
        return None
    for item in proposal.get("evidence") or []:
        if isinstance(item, dict) and isinstance(item.get("first_symptom_question"), dict):
            return item["first_symptom_question"]
    return None


def close_first_symptom_questions(connection, current_week=None):
    """Close weekly questions that were answered, or that belong to another week.

    An answer is any record for the question's disease and fields written
    after the question was put, whatever day the record is about. With a
    current week named, a question of any other week is closed as well; an
    empty name closes them all, which is how the season ends.
    """
    rows = connection.execute(
        "SELECT * FROM proposals WHERE kind=? AND status IN ('pending','notified','deferred')",
        (FIRST_SYMPTOM_KIND,),
    ).fetchall()
    closed = []
    for row in rows:
        proposal = proposal_dict(row)
        question = first_symptom_question_of(proposal) or {}
        created = parse_datetime(proposal.get("created_at"))
        replaced = current_week is not None and question.get("week") != current_week
        answered = False
        if not replaced:
            for field_id in question.get("fields") or []:
                for operation in field_operations(connection, field_id):
                    if str(operation.get("disease_id") or "") != question.get("disease"):
                        continue
                    if str(operation.get("operation_type") or "").lower() not in FIRST_SYMPTOM_ANSWER_TYPES:
                        continue
                    written = operation.get("recorded_datetime")
                    if written and created and written > created:
                        answered = True
                        break
                if answered:
                    break
        if not (replaced or answered):
            continue
        # An unsent question that a new week replaces was never asked.
        unsent = not proposal.get("notified_at") and not proposal.get("outbox_path")
        connection.execute(
            "UPDATE proposals SET status='completed', cooldown_until=?, updated_at=?, "
            "delivery_status=CASE WHEN ? THEN 'superseded' ELSE delivery_status END WHERE id=?",
            (iso_now(), iso_now(), 1 if (replaced and unsent) else 0, proposal["id"]),
        )
        closed.append(proposal["id"])
    connection.commit()
    return closed


def field_condition_result_candidate(connection, profiles, params):
    """Publish an agronomic condition synthesis at most once per six days."""
    if not profiles:
        return None
    status = growing_season(params, profiles)
    if not status["active"]:
        return None
    today = board_day(params)
    season_profiles = [
        profile for profile in profiles
        if field_in_season(status, profile["field_id"], today)
    ]
    if not season_profiles:
        return None
    now = utcnow()
    row = connection.execute(
        "SELECT created_at FROM proposals WHERE kind='field_condition_result' "
        "ORDER BY created_at DESC LIMIT 1"
    ).fetchone()
    last = parse_datetime(row["created_at"]) if row else None
    interval = float(
        params.get("field_condition_interval_hours")
        or FIELD_CONDITION_INTERVAL_HOURS
    )
    if last and (now - last).total_seconds() < interval * 3600:
        return None
    repo_path = params.get("repo_path") or DEFAULT_REPO
    reports = latest_season_condition_reports(repo_path, season_profiles)
    rendered = render_field_condition_result(season_profiles[0]["language"], reports)
    if not rendered:
        return None
    return {
        "field_id": season_profiles[0]["field_id"],
        "kind": "field_condition_result",
        "target": "farmer",
        "priority": FIELD_CONDITION_PRIORITY,
        "title": rendered["title"],
        "message": rendered["message"],
        "rationale": (
            "Observed field climate is translated into ripening conditions while "
            "keeping technical research diagnostics internal."
        ),
        "evidence": rendered["sources"],
        "confidence": 0.9,
        "requires_confirmation": False,
        "cooldown_days": 0,
    }


def research_study_results(params, subject):
    state_dir = (
        params.get("research_state_dir")
        or os.environ.get("NORA_STATE_DIR")
        or "/root/.picoclaw/workspace/research"
    )
    database = Path(state_dir, "research.db")
    if not database.exists():
        return []
    try:
        import engine as research_engine
        with sqlite3.connect(
            database.resolve().as_uri() + "?mode=ro", uri=True, timeout=30.0,
        ) as research:
            research.execute("PRAGMA busy_timeout=30000")
            research.row_factory = sqlite3.Row
            return research_engine.study_results(research, subject)
    except (ImportError, sqlite3.Error, ValueError):
        return []


def render_research_study(profiles, params):
    """The notebook for every station group of the board, and its sources."""
    repo = params.get("repo_path") or DEFAULT_REPO
    distances = comparison_station_distances(repo)
    sections = []
    sources = []
    data_ends = []
    title = None
    seen_stations = set()
    for profile in profiles:
        site, names, station = study_site(profiles, profile)
        if station in seen_stations:
            continue
        seen_stations.add(station)
        results = research_study_results(params, research_subject(profile["field_id"]))
        rendered = study_report.render_study(
            profile["language"], site, results, shared_fields=names, station=station,
            station_labels=distances,
        )
        if not rendered:
            continue
        title = title or rendered["title"]
        sections.append(rendered["message"])
        if rendered.get("data_end"):
            data_ends.append(rendered["data_end"])
        sources.extend(
            {"research_finding_id": item.get("finding_id"), "analysis": item.get("analysis"),
             "study": item.get("study"), "updated_at": item.get("updated_at")}
            for item in results
        )
    if not sections:
        return None
    return {
        "title": title, "message": "\n\n———\n\n".join(sections), "sources": sources,
        "data_end": max(data_ends) if data_ends else None,
    }


def write_research_study_artifact(repo_path, rendered):
    """Keep the latest notebook beside the other results for the dashboard."""
    results = Path(repo_path) / "results"
    try:
        results.mkdir(parents=True, exist_ok=True)
        (results / "research_study_latest.md").write_text(
            f"# {rendered['title']}\n\n{rendered['message']}\n", encoding="utf-8",
        )
        (results / "research_study_latest.json").write_text(json.dumps(
            sanitize_json({
                "generated_at": iso_now(), "title": rendered["title"],
                "message": rendered["message"], "sources": rendered["sources"],
            }),
            ensure_ascii=False, indent=2, allow_nan=False,
        ), encoding="utf-8")
    except (OSError, TypeError, ValueError):
        pass


def published_notebook_data_end(row):
    """The last data day of an already published notebook, when it recorded one."""
    try:
        evidence = strict_json_loads(row["evidence_json"] or "[]")
    except (TypeError, ValueError):
        return None
    for item in evidence if isinstance(evidence, list) else []:
        if isinstance(item, dict) and isinstance(item.get("notebook"), dict):
            return parse_date(item["notebook"].get("data_end"))
    return None


def research_study_candidate(connection, profiles, params):
    """Publish the research notebook weekly, while it has something new to say.

    The studies follow the growing season. Once it ends their data stops
    moving, and a board that kept its weekly rhythm would send the September
    notebook every week until April. A notebook goes out only if its data is
    recent and reaches further than the last one published.
    """
    if not profiles:
        return None
    row = connection.execute(
        "SELECT created_at, evidence_json FROM proposals WHERE kind='research_study_result' "
        "ORDER BY created_at DESC LIMIT 1"
    ).fetchone()
    last = parse_datetime(row["created_at"]) if row else None
    interval = float(params.get("research_study_interval_hours") or RESEARCH_STUDY_INTERVAL_HOURS)
    if last and (utcnow() - last).total_seconds() < interval * 3600:
        return None
    rendered = render_research_study(profiles, params)
    if not rendered:
        return None
    data_end = parse_date(rendered.get("data_end"))
    stale_days = int(params.get("research_study_stale_days") or RESEARCH_STUDY_STALE_DAYS)
    if data_end is None or data_end < utcnow().date() - dt.timedelta(days=stale_days):
        return None
    published = published_notebook_data_end(row) if row else None
    if published is not None and data_end <= published:
        return None
    write_research_study_artifact(params.get("repo_path") or DEFAULT_REPO, rendered)
    return {
        "field_id": profiles[0]["field_id"],
        "kind": "research_study_result",
        "target": "farmer",
        "priority": FIELD_CONDITION_PRIORITY,
        "title": rendered["title"],
        "message": rendered["message"],
        "rationale": (
            "The board's standing studies compare this month with earlier periods, "
            "nearby public stations and its own record; this is their current answer."
        ),
        "evidence": [{"notebook": {"data_end": rendered["data_end"]}}] + rendered["sources"][:40],
        "confidence": 0.8,
        "requires_confirmation": False,
        "cooldown_days": 0,
    }


def research_proposal_evidence(finding, options):
    metrics = finding.get("metrics") or {}
    if finding.get("analysis") in STANDING_STUDY_ANALYSES:
        # A standing study gains a day of data every day. What makes it a new
        # thing to tell someone is a new conclusion: another cause, or another
        # month that differs. The growing sample is not.
        identity = {"conclusion": {
            "comparison": metrics.get("comparison"), "cause": metrics.get("cause"),
            "periods": metrics.get("material_periods") or [],
        }}
    else:
        identity = {"sample_size": finding.get("sample_size")}
    return [{
        "research_finding_id": finding.get("id"),
        "subject": finding.get("subject"),
        "analysis": finding.get("analysis"),
        "verdict": finding.get("verdict"),
        "method": finding.get("method"),
        **identity,
        "options": [option.get("id") for option in options],
        "option_costs": sorted({option.get("cost") for option in options if option.get("cost")}),
        "limitations": finding.get("limitations") or [],
    }]


def research_kind(finding):
    """Proposal kind for a finding; each kind of comparison has its own cooldown.

    A board may find that its own record was incomplete, that its site differs
    from a nearby one, and that this month differs from last season. Those are
    three findings a grower should hear about, not one topic.
    """
    analysis = str(finding.get("analysis") or "")
    comparison = (finding.get("metrics") or {}).get("comparison")
    if analysis == "explain_difference" and comparison:
        return f"{RESEARCH_KIND_PREFIX}{analysis}:{comparison}"
    return f"{RESEARCH_KIND_PREFIX}{analysis}"


def research_finding_rank(finding):
    """Deliver first what changes how the grower reads their own alerts."""
    metrics = finding.get("metrics") or {}
    if finding.get("analysis") != "explain_difference":
        return 1
    if metrics.get("comparison") == "record_vs_archive":
        return 0
    return 2 if metrics.get("cause") == "unexplained" else 1


def study_site(profiles, profile):
    """How to name a study's site: one field, or the fields sharing its station."""
    station = str((profile.get("profile") or {}).get("station_code") or "")
    group = [
        item for item in profiles or [profile]
        if str((item.get("profile") or {}).get("station_code") or "") == station
    ] or [profile]
    if len(group) == 1:
        return profile["name"], [profile["name"]], station
    location = str(profile.get("location") or "").split(",")[0].strip()
    names = [str(item["name"]) for item in group]
    blocks = [str((item.get("profile") or {}).get("block") or "") for item in group]
    short = blocks if all(blocks) else names
    label = f"{location} ({', '.join(short)})" if location else ", ".join(names)
    return label, names, station


def history_entities(repo_path):
    database = Path(repo_path) / HISTORY_DB_NAME
    if not database.exists():
        return []
    try:
        with sqlite3.connect(
            database.resolve().as_uri() + "?mode=ro", uri=True, timeout=30.0,
        ) as history:
            history.execute("PRAGMA busy_timeout=30000")
            history.row_factory = sqlite3.Row
            return [dict(row) for row in history.execute(
                "SELECT entity_id, kind, label, station, station_name, distance_km "
                "FROM history_entities"
            )]
    except sqlite3.Error:
        return []


def comparison_station_distances(repo_path):
    return {
        item["label"]: item.get("distance_km")
        for item in history_entities(repo_path) if item.get("kind") == "comparison_station"
    }


def research_candidates(connection, profile, params, include_board_wide=False, profiles=None):
    """Turn engine findings into one confirmable message each."""
    language = profile["language"]
    name = profile["name"]
    field_subject = research_subject(profile["field_id"])
    candidates = []
    represented = set()
    blocked_kinds = set()
    checked_kinds = set()
    for row in connection.execute(
        "SELECT kind, evidence_json FROM proposals WHERE field_id=? AND kind LIKE 'research:%'",
        (profile["field_id"],),
    ):
        if row["kind"] not in checked_kinds:
            if cooldown_exists(connection, profile["field_id"], row["kind"]):
                blocked_kinds.add(row["kind"])
            checked_kinds.add(row["kind"])
        try:
            evidence = strict_json_loads(row["evidence_json"])
        except (TypeError, ValueError):
            continue
        if isinstance(evidence, list):
            represented.add(digest(evidence))
    findings = research_findings(
        params, limit=12, field_id=profile["field_id"], include_board_wide=include_board_wide,
        excluded_evidence=represented, excluded_kinds=blocked_kinds,
    )
    findings.sort(key=research_finding_rank)
    repo = params.get("repo_path") or DEFAULT_REPO
    for finding in findings:
        subject = str(finding.get("subject") or "")
        if subject.startswith("vineyard:"):
            if subject != field_subject:
                continue
        elif not include_board_wide:
            continue
        kind = research_kind(finding)
        if kind in blocked_kinds:
            continue
        options = farmer_actionable_research_options(finding.get("options") or [])
        if not options:
            continue
        if finding.get("analysis") == "explain_difference":
            site, _, station = study_site(profiles, profile)
            rendered = study_report.render_difference(
                language, site, finding,
                station_labels=comparison_station_distances(repo), station=station,
            )
        else:
            rendered = investigations.render_anomaly(
                language, name, {**finding, "options": options},
            )
        if not rendered:
            continue
        candidates.append({
            "field_id": profile["field_id"],
            "kind": kind,
            "target": "farmer",
            "priority": RESEARCH_NOTIFICATION_PRIORITY + (5 if research_finding_rank(finding) == 0 else 0),
            "title": rendered["title"],
            "message": rendered["message"],
            "rationale": (
                "The research engine found a pattern in the board's own record that it "
                "could not settle from local evidence."
            ),
            "evidence": research_proposal_evidence(finding, options),
            "confidence": float(finding.get("confidence") or 0.5),
            "requires_confirmation": True,
            "cooldown_days": 14,
            "research_finding_id": finding.get("id"),
        })
    return candidates


def apply_investigation_actions(connection, field_id, records):
    """Queue the source question a local investigation could not answer."""
    queued = []
    for record in records:
        if record.get("verdict") != investigations.VERDICT_MATERIAL:
            continue
        for action in record.get("internal_actions") or []:
            if action.get("action") != "queue_research" or not action.get("query"):
                continue
            queue_research(
                connection, field_id, str(action["query"]), str(action.get("reason") or ""),
                [{"investigation_id": record.get("id"), "topic": record.get("topic")}],
            )
            queued.append(action["query"])
    return queued


def generate_proposals(connection, profiles, investigation_records=None, params=None):
    created = []
    investigation_records = investigation_records or {}
    params = params or {}
    season_status = growing_season(params, profiles)
    today = board_day(params)

    def field_in_season_for(field_id):
        return field_in_season(season_status, field_id, today)

    for profile in profiles:
        field_id = profile["field_id"]
        name = profile["name"]
        language = profile["language"]
        profile_in_season = field_in_season_for(field_id)
        observations = latest_observations(connection, field_id)
        disease_observations = [item for item in observations if item["kind"].startswith("disease_state:")]
        nano_assessment = nano_experiment_assessment(observations)
        current = [item for item in disease_observations if item["freshness"] == "current"]
        current_diseases = {item["payload"].get("disease") for item in current}
        expected_diseases = {"downy_mildew", "powdery_mildew", "black_rot"}
        incomplete_diseases = sorted(expected_diseases - current_diseases)
        candidates = []
        if incomplete_diseases:
            candidates.append({
                "field_id": field_id, "kind": "refresh_required", "target": "system",
                "priority": 100, "title": f"Refresh required for {name}",
                "message": f"Current dashboard evidence is incomplete for {name}: {', '.join(incomplete_diseases)}.",
                "rationale": "Farmer advice is blocked until all three independent disease caches are current.",
                "evidence": [{"source_ref": item["source_ref"], "freshness": item["freshness"], "kind": item["kind"]} for item in disease_observations],
                "confidence": 1.0, "requires_confirmation": False, "cooldown_days": 1,
            })
        if not incomplete_diseases:
            alert_thresholds = field_alert_thresholds(connection, field_id)
            summary = signal_summary(current, language, alert_thresholds)
            treatment = latest_operation(connection, field_id, {"treatment", "treated", "application", "spray"})
            if summary["alert"] and profile_in_season:
                signal = ", ".join(summary["signals"])
                question = phrase(language, "question")
                candidates.append({
                    "field_id": field_id, "kind": "field_check", "target": "farmer",
                    "priority": 90, "title": phrase(language, "attention_title", name=name),
                    "message": phrase(language, "attention", name=name, signal=signal, question=question),
                    "rationale": "A current disease-specific model signal crossed the watch policy; treatment remains conditional on inspection and protection history.",
                    "evidence": (
                        summary["evidence"]
                        + [{"alert_diseases": summary["alert_diseases"]}]
                        + ([{"operation": treatment["event_id"], "occurred_at": treatment["occurred_at"]}] if treatment else [])
                        + [{"alert_thresholds": alert_thresholds}]
                    ),
                    "confidence": 0.9, "requires_confirmation": True, "cooldown_days": 2,
                })
            if summary["untrained"] and profile_in_season:
                candidates.append({
                    "field_id": field_id, "kind": "scouting_evidence", "target": "farmer",
                    "priority": SCOUTING_EVIDENCE_PRIORITY, "title": phrase(language, "model_title", name=name),
                    "message": phrase(language, "model", name=name),
                    "rationale": "The field-specific learned layer is untrained and needs confirmed local outcomes.",
                    "evidence": summary["evidence"], "confidence": 1.0,
                    "requires_confirmation": True, "cooldown_days": 14,
                })
        if nano_assessment["issues"]:
            issue = nano_assessment["issues"][0]
            query = nano_research_query(issue)
            queue_research(
                connection,
                field_id,
                query,
                "A field-related nano-os-agent experiment did not pass its evaluation gate. Its result is quarantined while a bounded remedy search is reviewed.",
                [issue],
            )
            candidates.append({
                "field_id": field_id,
                "kind": "experiment_investigation",
                "target": "system",
                "priority": 80,
                "title": f"Experiment investigation required for {name}",
                "message": (
                    f"The field experiment {issue.get('task_name') or issue.get('task_id') or 'unknown'} "
                    "did not pass its declared checks. Its measurements are excluded from farmer advice pending review."
                ),
                "rationale": (
                    "A failed or partial experiment is evidence of an unresolved method or hardware problem, "
                    "not evidence about the field."
                ),
                "evidence": [issue, {"research_query": query}],
                "confidence": 1.0,
                "requires_confirmation": False,
                "cooldown_days": 7,
            })
        follow_up = pending_operation_follow_up(connection, field_id)
        if follow_up:
            operation_text = localized_operation_description(follow_up, language)
            candidates.append({
                "field_id": field_id, "kind": "operation_follow_up", "target": "farmer",
                "priority": 75,
                "title": phrase(language, "operation_title", name=name),
                "message": phrase(
                    language,
                    "operation_follow_up",
                    name=name,
                    operation=operation_text,
                    day=str(follow_up.get("occurred_at") or "")[:10],
                ),
                "rationale": (
                    "A confirmed operation has no later confirmed outcome. The follow-up "
                    "closes the learning loop while explicitly avoiding a causal inference."
                ),
                "evidence": [{
                    "source_operation": {
                        "event_id": follow_up["event_id"],
                        "operation_type": follow_up["operation_type"],
                        "occurred_at": follow_up["occurred_at"],
                        "disease": follow_up.get("disease_id") or "",
                    }
                }],
                "confidence": 1.0,
                "requires_confirmation": True,
                "cooldown_days": 14,
            })
        missing = missing_profile_items(profile)
        if missing:
            missing_text = ", ".join(localized_missing_items(missing, language))
            candidates.append({
                "field_id": field_id, "kind": "profile_clarification", "target": "farmer",
                "priority": PROFILE_CLARIFICATION_PRIORITY, "title": phrase(language, "profile_title", name=name),
                "message": phrase(language, "profile", name=name, missing=missing_text),
                "rationale": "Variety, vine age/planting year and rootstock are stable covariates required for cross-board model comparison.",
                "evidence": [{"source_ref": "agent_config.yaml", "profile_fingerprint": digest(profile["profile"])}],
                "confidence": 1.0, "requires_confirmation": True, "cooldown_days": 30,
            })
        records = investigation_records.get(field_id) or []
        apply_investigation_actions(connection, field_id, records)
        if profile_in_season:
            candidates.extend(investigation_candidates(connection, profile, records))
        # Field findings stay with their field. Domain-neutral board findings
        # have no field route, so attach those once to the first profile.
        candidates.extend(research_candidates(
            connection,
            profile,
            params,
            include_board_wide=profile is profiles[0],
            profiles=profiles,
        ))
        candidates.sort(key=lambda item: item["priority"], reverse=True)
        for candidate in candidates:
            proposal = create_proposal(connection, candidate)
            if proposal:
                if candidate.get("investigation_id"):
                    investigations.mark_investigation(
                        connection, candidate["investigation_id"], "reported",
                    )
                if candidate.get("closes_proposal_id"):
                    connection.execute(
                        "UPDATE proposals SET status='completed', updated_at=? WHERE id=?",
                        (iso_now(), candidate["closes_proposal_id"]),
                    )
                    connection.commit()
                created.append(proposal)
                break
    question = first_symptom_question_candidate(connection, profiles, params)
    if question:
        # Last week's question, answered or not, makes way for this week's.
        close_first_symptom_questions(connection, current_week=first_symptom_week(board_day(params)))
        proposal = create_proposal(connection, question)
        if proposal:
            created.append(proposal)
    field_condition = field_condition_result_candidate(connection, profiles, params)
    if field_condition:
        proposal = create_proposal(connection, field_condition)
        if proposal:
            created.append(proposal)
    study = research_study_candidate(connection, profiles, params)
    if study:
        proposal = create_proposal(connection, study)
        if proposal:
            created.append(proposal)
    return created


def next_proposal(connection, field_id=None, include_system=False, only_unnotified=False,
                  only_notified=False):
    clauses = ["status IN ('pending','notified')"]
    values = []
    if field_id:
        clauses.append("field_id=?")
        values.append(field_id)
    if not include_system:
        clauses.append("target='farmer'")
    if only_unnotified:
        clauses.append("status='pending'")
        clauses.append("notified_at IS NULL")
        clauses.append("outbox_path IS NULL")
        clauses.append("delivery_status=''")
    if only_notified:
        clauses.append("notified_at IS NOT NULL")
        # A covered briefing or a legacy row without a receipt was never
        # confirmed delivered to the farmer; a bare reply cannot be answering
        # one of those.
        clauses.append(
            "(delivery_status NOT IN ('covered','legacy_unverified') "
            "OR delivered_at IS NOT NULL)"
        )
        order = " ORDER BY notified_at DESC, id DESC LIMIT 1"
    else:
        order = " ORDER BY priority DESC, created_at ASC LIMIT 1"
    row = connection.execute(
        "SELECT * FROM proposals WHERE " + " AND ".join(clauses) + order,
        values,
    ).fetchone()
    return proposal_dict(row) if row else None


def pending_research(connection, field_id=None):
    query = "SELECT * FROM research_requests WHERE status='queued'"
    values = []
    if field_id:
        query += " AND field_id=?"
        values.append(field_id)
    query += " ORDER BY created_at ASC LIMIT 1"
    row = connection.execute(query, values).fetchone()
    if not row:
        return None
    item = dict(row)
    evidence = safe_json_loads(item.pop("evidence_json"), [])
    item["evidence"] = evidence if isinstance(evidence, list) else []
    return item


PUBLIC_URL_INTERNAL_SUFFIXES = (
    ".local", ".localhost", ".localdomain", ".internal", ".intranet",
    ".lan", ".home", ".home.arpa", ".corp", ".private",
)


def public_url(value):
    try:
        parsed = urllib.parse.urlparse(str(value))
    except ValueError:
        return None
    # Public research sources are fetched by downstream consumers; require
    # HTTPS so a source cannot be downgraded to plaintext.
    if parsed.scheme != "https" or not parsed.hostname:
        return None
    if parsed.username or parsed.password:
        return None
    host = parsed.hostname.rstrip(".").lower()
    if not host:
        return None
    if host in {"localhost", "localhost.localdomain"} or host.endswith(PUBLIC_URL_INTERNAL_SUFFIXES):
        return None
    if re.fullmatch(r"[0-9]+(?:\.[0-9]+){0,3}", host) or host.startswith("0x"):
        parts = host.split(".")
        if (
            len(parts) != 4
            or any(not part.isdigit() or str(int(part)) != part or int(part) > 255 for part in parts)
        ):
            return None
    try:
        address = ipaddress.ip_address(host)
        if not address.is_global:
            return None
    except ValueError:
        # A single-label name can only be an internal host.
        if "." not in host:
            return None
        try:
            infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
        except (OSError, ValueError, UnicodeError):
            # Fail closed: an unresolvable hostname is not a verified public
            # source (this also refuses an embedded-IP name such as nip.io
            # while DNS is unavailable).
            return None
        if not infos:
            return None
        try:
            for info in infos:
                address = ipaddress.ip_address(str(info[4][0]).split("%", 1)[0])
                if not address.is_global:
                    return None
        except (IndexError, TypeError, ValueError):
            return None
    return parsed.geturl()


def read_whitelisted_env(path, allowed=SEARCH_CREDENTIAL_KEYS):
    values = {}
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except OSError:
        return values
    allowed = set(allowed)
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key not in allowed:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        if value:
            values[key] = value
    return values


def load_search_credentials(repo_path=None, explicit_path=None):
    credentials = {
        key: os.environ[key].strip()
        for key in SEARCH_CREDENTIAL_KEYS
        if os.environ.get(key, "").strip()
    }
    candidates = []
    if explicit_path:
        candidates.append(Path(explicit_path))
    candidates.append(Path.home() / ".picoclaw" / "search.env")
    if repo_path:
        candidates.append(Path(repo_path) / ".env")
    for path in candidates:
        for key, value in read_whitelisted_env(path).items():
            credentials.setdefault(key, value)
    return credentials


def strip_tags(value):
    text = re.sub(r"<[^>]+>", " ", value or "")
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def search_tavily(query, limit, key=None):
    key = key or os.environ.get("TAVILY_API_KEY")
    if not key:
        return None
    body = json.dumps({
        "api_key": key, "query": query, "max_results": limit,
        "search_depth": "basic", "include_answer": False,
    }).encode("utf-8")
    request = urllib.request.Request(
        "https://api.tavily.com/search", data=body,
        headers={"Content-Type": "application/json", "User-Agent": "PicoClaw-ProactiveField/1.0"},
    )
    with urllib.request.urlopen(request, timeout=12) as response:
        data = strict_json_loads(response.read(512 * 1024).decode("utf-8", "replace"))
    if not isinstance(data, dict):
        return []
    return [{
        "title": str(item.get("title") or item.get("url") or "Source")[:300],
        "url": item.get("url"),
        "snippet": str(item.get("content") or "")[:1200],
        "provider": "tavily",
    } for item in data.get("results") or [] if isinstance(item, dict)]


def search_brave(query, limit, key=None):
    key = key or os.environ.get("BRAVE_SEARCH_API_KEY")
    if not key:
        return None
    url = "https://api.search.brave.com/res/v1/web/search?" + urllib.parse.urlencode({
        "q": query,
        "count": max(1, min(int(limit), 10)),
        "safesearch": "moderate",
    })
    request = urllib.request.Request(
        url,
        headers={
            "Accept": "application/json",
            "X-Subscription-Token": key,
            "User-Agent": "PicoClaw-ProactiveField/1.0",
        },
    )
    with urllib.request.urlopen(request, timeout=12) as response:
        data = strict_json_loads(response.read(512 * 1024).decode("utf-8", "replace"))
    if not isinstance(data, dict):
        return []
    web = data.get("web") if isinstance(data.get("web"), dict) else {}
    return [{
        "title": str(item.get("title") or item.get("url") or "Source")[:300],
        "url": item.get("url"),
        "snippet": str(item.get("description") or "")[:1200],
        "provider": "brave",
    } for item in web.get("results") or [] if isinstance(item, dict)]


def parse_duckduckgo_results(body, limit, provider):
    links = []
    for attributes, title in re.findall(r"<a\b([^>]*)>(.*?)</a>", body, flags=re.I | re.S):
        class_match = re.search(r"\bclass\s*=\s*['\"]([^'\"]*)['\"]", attributes, flags=re.I)
        href_match = re.search(r"\bhref\s*=\s*['\"]([^'\"]+)['\"]", attributes, flags=re.I)
        classes = set((class_match.group(1) if class_match else "").split())
        if not href_match or not classes.intersection({"result__a", "result-link"}):
            continue
        links.append((href_match.group(1), title))
        if len(links) >= limit:
            break
    snippets = re.findall(
        r"<(?:a|div|td)\b[^>]*class\s*=\s*['\"][^'\"]*(?:result__snippet|result-snippet)[^'\"]*['\"][^>]*>(.*?)</(?:a|div|td)>",
        body, flags=re.I | re.S,
    )
    results = []
    for index, (href, title) in enumerate(links[:limit]):
        parsed = urllib.parse.urlparse(html.unescape(href))
        redirect = urllib.parse.parse_qs(parsed.query).get("uddg")
        target = redirect[0] if redirect else html.unescape(href)
        results.append({
            "title": strip_tags(title)[:300], "url": target,
            "snippet": strip_tags(snippets[index] if index < len(snippets) else "")[:1200],
            "provider": provider,
        })
    return results


def search_duckduckgo(query, limit):
    encoded = urllib.parse.urlencode({"q": query})
    endpoints = (
        ("https://html.duckduckgo.com/html/?" + encoded, "duckduckgo_html"),
        ("https://lite.duckduckgo.com/lite/?" + encoded, "duckduckgo_lite"),
    )
    for url, provider in endpoints:
        request = urllib.request.Request(
            url, headers={"User-Agent": "Mozilla/5.0 PicoClaw-ProactiveField/1.0"},
        )
        with urllib.request.urlopen(request, timeout=12) as response:
            body = response.read(512 * 1024).decode("utf-8", "replace")
        results = parse_duckduckgo_results(body, limit, provider)
        if results:
            return results
    return []


def normalize_sources(raw_sources, provider=None, limit=5):
    sources = []
    for item in raw_sources or []:
        if not isinstance(item, dict):
            continue
        url = public_url(item.get("url"))
        title = strip_tags(str(item.get("title") or ""))[:300]
        if not url or not title:
            continue
        sources.append({
            "title": title,
            "url": url,
            "snippet": strip_tags(str(item.get("snippet") or item.get("content") or ""))[:1200],
            "provider": str(item.get("provider") or provider or "external")[:80],
        })
        if len(sources) >= limit:
            break
    return sources


def perform_search(query, limit=5, credentials=None):
    credentials = credentials or {}
    errors = []
    try:
        results = search_tavily(query, limit, credentials.get("TAVILY_API_KEY"))
        if results:
            return normalize_sources(results, "tavily", limit), errors
    except Exception as exc:
        errors.append(f"tavily: {exc}")
    try:
        results = search_brave(query, limit, credentials.get("BRAVE_SEARCH_API_KEY"))
        if results:
            return normalize_sources(results, "brave", limit), errors
    except Exception as exc:
        errors.append(f"brave: {exc}")
    try:
        results = search_duckduckgo(query, limit)
        return normalize_sources(results, "duckduckgo_html", limit), errors
    except Exception as exc:
        errors.append(f"duckduckgo_html: {exc}")
    return [], errors


def store_research(connection, request_row, sources):
    now = iso_now()
    inserted = 0
    for source in sources:
        fingerprint = digest({"url": source["url"], "snippet": source.get("snippet") or ""})
        cursor = connection.execute(
            """
            INSERT OR IGNORE INTO research_sources(
                request_id, title, url, snippet, provider, retrieved_at, fingerprint
            ) VALUES(?,?,?,?,?,?,?)
            """,
            (
                request_row["id"], source["title"], source["url"], source.get("snippet") or "",
                source.get("provider") or "external", now, fingerprint,
            ),
        )
        inserted += int(cursor.rowcount > 0)
    next_attempt = int(request_row.get("attempts") or 0) + 1
    status = "complete" if sources else ("queued" if next_attempt < 3 else "failed")
    connection.execute(
        "UPDATE research_requests SET status=?, attempts=attempts+1, updated_at=? WHERE id=?",
        (status, now, request_row["id"]),
    )
    connection.commit()
    return inserted


def store_research_synthesis(connection, request_row, sources):
    """Keep public sources as internal evidence and compare them locally.

    A bibliography is not a farmer task. Candidate sources can support a board
    method review, but they never become an unsolicited request to read papers,
    buy hardware, or authorize analysis the board can perform itself.
    """
    profile = connection.execute(
        "SELECT * FROM field_profiles WHERE field_id=?", (request_row.get("field_id"),)
    ).fetchone()
    if not profile or not sources:
        return None
    profile = dict(profile)
    wetness_facts = connection.execute(
        """
        SELECT value_json, source_ref, updated_at FROM facts
        WHERE field_id=? AND predicate='leaf_wetness_observation'
          AND source_type='farmer_confirmed' AND status='confirmed'
        ORDER BY updated_at DESC
        """,
        (profile["field_id"],),
    ).fetchall()
    direct_observations = []
    for row in wetness_facts:
        try:
            value = strict_json_loads(row["value_json"])
        except (TypeError, ValueError):
            continue
        if not isinstance(value, dict):
            continue
        direct_observations.append({
            "wet": bool(value.get("wet")),
            "observed_at": value.get("observed_at"),
            "source_ref": row["source_ref"],
        })
    is_wetness = (
        "leaf wetness" in str(request_row.get("query") or "").lower()
        or "wetness" in str(request_row.get("reason") or "").lower()
    )
    request_evidence = request_row.get("evidence")
    if not isinstance(request_evidence, list):
        try:
            request_evidence = strict_json_loads(request_row.get("evidence_json") or "[]")
        except (TypeError, ValueError):
            request_evidence = []
        if not isinstance(request_evidence, list):
            request_evidence = []
    reason = str(request_row.get("reason") or "")
    is_variety_profile = reason.startswith("Variety evidence profile:")
    variety_evidence = next(
        (item for item in request_evidence if isinstance(item, dict) and item.get("variety")),
        {},
    )
    applicable_fields = [
        str(item) for item in (variety_evidence.get("field_ids") or [profile["field_id"]])
    ]
    synthesis = {
        "request_id": request_row["id"],
        "field_id": profile["field_id"],
        "query": request_row.get("query"),
        "source_count": len(sources),
        "sources": [
            {
                "title": item.get("title"),
                "url": item.get("url"),
                "provider": item.get("provider"),
            }
            for item in sources
        ],
        "direct_field_observations": direct_observations if is_wetness else [],
        "evidence_class": (
            "cultivar_literature_prior" if is_variety_profile else "external_method_evidence"
        ),
        "variety": variety_evidence.get("variety") if is_variety_profile else None,
        "applicable_fields": applicable_fields if is_variety_profile else [profile["field_id"]],
        "required_local_validation": (
            [
                "dated phenology",
                "serial Brix",
                "titratable acidity and pH",
                "berry weight or crop-load context",
                "harvest date and intended wine style",
            ]
            if is_variety_profile else []
        ),
        "conclusion": (
            "Direct farmer-confirmed canopy wetness is available and takes precedence over "
            "candidate sensor literature for this event. The board will compare the observation "
            "with its weather and disease series; no farmer literature review is required."
            if is_wetness and direct_observations else
            "Cultivar-specific sources were retained as candidate phenology and maturity priors. "
            "The board must compare their region, measurements and validation population with "
            "local climate and berry observations before estimating harvest timing."
            if is_variety_profile else
            "Candidate sources were retained for internal method comparison. They do not by "
            "themselves validate a field claim or change an operational threshold."
        ),
        "operational_change": False,
        "farmer_action_required": False,
        "causal_claim": False,
    }
    predicate = "variety_evidence_profile" if is_variety_profile else "external_source_synthesis"
    for target_field in synthesis["applicable_fields"]:
        upsert_fact(
            connection, target_field, "research", predicate,
            synthesis, "public_sources", f"research_request:{request_row['id']}",
            confidence=0.5, status="candidate_evidence",
        )
    if str(request_row.get("reason") or "").startswith(
        "A field-related nano-os-agent experiment"
    ):
        now = iso_now()
        connection.execute(
            """
            UPDATE proposals SET status='completed', updated_at=?
            WHERE field_id=? AND kind='experiment_investigation'
              AND status IN ('pending','notified','deferred')
            """,
            (now, profile["field_id"]),
        )
        connection.commit()
    return synthesis


def retire_legacy_research_review_proposals(connection):
    """Close source-dump prompts created by older autonomous cycles."""
    now = iso_now()
    cursor = connection.execute(
        """
        UPDATE proposals SET status='completed', updated_at=?
        WHERE kind='research_review' AND status IN ('pending','notified','deferred')
        """,
        (now,),
    )
    connection.commit()
    return int(cursor.rowcount or 0)


def retire_autonomous_research_proposals(connection):
    """Close old prompts that asked permission for local computation."""
    rows = connection.execute(
        """
        SELECT * FROM proposals
        WHERE kind LIKE 'research:%' AND status IN ('pending','notified','deferred')
        """
    ).fetchall()
    retired = []
    for row in rows:
        proposal = proposal_dict(row)
        option_ids = {
            str(option)
            for item in proposal.get("evidence") or []
            if isinstance(item, dict)
            for option in (item.get("options") or [])
            if option
        }
        if not option_ids or not option_ids <= AUTONOMOUS_RESEARCH_OPTIONS:
            continue
        connection.execute(
            "UPDATE proposals SET status='completed', updated_at=? WHERE id=?",
            (iso_now(), proposal["id"]),
        )
        retired.append(proposal["id"])
    connection.commit()
    return retired


def close_unanswered_research_proposals(connection, now=None):
    """Let go of research messages nobody answered.

    A delivered research message waits for a reply, and while it waits no other
    finding of its kind is sent. Silence is not a refusal: after two weeks the
    message is closed, without a decision, so the next finding can be heard.
    The same conclusion is not sent again; a new one may be.
    """
    moment = now or utcnow()
    limit = (moment - dt.timedelta(days=RESEARCH_REPLY_DAYS)).isoformat()
    cursor = connection.execute(
        """
        UPDATE proposals SET status='completed', updated_at=?
        WHERE kind LIKE 'research:%' AND status='notified'
          AND notified_at IS NOT NULL AND notified_at<=?
        """,
        (moment.isoformat(), limit),
    )
    connection.commit()
    return int(cursor.rowcount or 0)


def proposal_alert_diseases(proposal):
    diseases = set()
    for item in proposal.get("evidence") or []:
        if not isinstance(item, dict):
            continue
        values = item.get("alert_diseases")
        if isinstance(values, list):
            diseases.update(str(value) for value in values if value)
    if not diseases:
        message = str(proposal.get("message") or "").lower()
        if any(token in message for token in ("black rot", "guignardia", "bidwellii")):
            diseases.add("black_rot")
        if any(token in message for token in ("powdery", "oïdi", "oidi", "oidio", "pmi")):
            diseases.add("powdery_mildew")
        if any(token in message for token in ("downy", "míldiu", "mildiu", "goidanich", "rossi")):
            diseases.add("downy_mildew")
    return sorted(diseases)


def proposal_source_operation(proposal):
    for item in proposal.get("evidence") or []:
        if not isinstance(item, dict):
            continue
        source = item.get("source_operation")
        if isinstance(source, dict) and source.get("event_id"):
            return source
    return None


def reconcile_proposals_from_operations(connection, profiles):
    """Close proposals only when a later confirmed event supplies the answer."""
    completed = []
    for profile in profiles:
        operations = field_operations(connection, profile["field_id"])
        rows = connection.execute(
            """
            SELECT * FROM proposals
            WHERE field_id=? AND kind IN ('field_check','operation_follow_up')
              AND status IN ('pending','notified','deferred')
            ORDER BY created_at
            """,
            (profile["field_id"],),
        ).fetchall()
        for row in rows:
            proposal = proposal_dict(row)
            created = parse_datetime(proposal.get("created_at"))
            diseases = set(proposal_alert_diseases(proposal))
            source_operation = proposal_source_operation(proposal)
            source_time = parse_datetime(
                source_operation.get("occurred_at") if source_operation else None
            )
            match = None
            for operation in operations:
                occurred = operation.get("occurred_datetime")
                answered = operation.get("recorded_datetime") or occurred
                if not occurred or (created and answered <= created):
                    continue
                operation_type = operation.get("operation_type")
                if proposal["kind"] == "field_check":
                    if operation_type not in OUTCOME_OPERATION_TYPES | TREATMENT_OPERATION_TYPES:
                        continue
                    if operation_type in {"follow_up_observation", "operation_outcome"}:
                        continue
                    disease = str(operation.get("disease_id") or "")
                    if diseases and (not disease or disease not in diseases):
                        continue
                else:
                    if operation_type not in OUTCOME_OPERATION_TYPES:
                        continue
                    if source_time and occurred <= source_time:
                        continue
                match = operation
                break
            if not match:
                continue
            now = iso_now()
            connection.execute(
                "UPDATE proposals SET status='completed', updated_at=? WHERE id=?",
                (now, proposal["id"]),
            )
            upsert_fact(
                connection,
                profile["field_id"],
                "proposal_resolution",
                proposal["kind"],
                {
                    "proposal_id": proposal["id"],
                    "evidence_event_id": match["event_id"],
                    "evidence_type": match["operation_type"],
                    "evidence_at": match["occurred_at"],
                },
                "confirmed_operation",
                f"proposal-resolution:{proposal['id']}:{match['event_id']}",
                confidence=1.0,
                status="confirmed",
            )
            completed.append(proposal["id"])
    connection.commit()
    return completed


def _has_symlink_component_below_alias(path):
    current = Path("/")
    parts = Path(os.path.abspath(str(path))).parts[1:]
    for index, part in enumerate(parts, start=1):
        current = current / part
        if os.path.islink(current):
            if index == 1 and current in {Path("/tmp"), Path("/var")}:
                continue
            return True
    return False


def _media_results_root(repo_path):
    raw_repo = Path(os.path.abspath(str(repo_path or DEFAULT_REPO)))
    if _has_symlink_component_below_alias(raw_repo):
        return None
    repo = Path(os.path.realpath(str(raw_repo)))
    results = repo / "results"
    if _has_symlink_component_below_alias(results) or os.path.islink(results):
        return None
    return results


def _infer_results_roots(proposal):
    roots = []
    for item in proposal.get("evidence") or []:
        if not isinstance(item, dict):
            continue
        for key in ("source_ref", "plot_path"):
            raw = str(item.get(key) or "").strip()
            if not raw or "\x00" in raw:
                continue
            path = Path(raw)
            if not path.is_absolute():
                continue
            for ancestor in path.parents:
                if ancestor.name != "results":
                    continue
                if _has_symlink_component_below_alias(ancestor):
                    break
                repo = ancestor.parent
                if any(
                    (repo / marker).exists()
                    for marker in ("agent_config.yaml", "goidanich.db", "season_gate.py")
                ):
                    roots.append(Path(os.path.realpath(str(ancestor))))
                break
    return roots


def _no_symlink_components(raw_path, real_root):
    raw = Path(os.path.abspath(str(raw_path)))
    root = Path(os.path.realpath(str(real_root)))
    parts = raw.parts
    prefix_len = None
    for index in range(1, len(parts) + 1):
        try:
            if Path(os.path.realpath(str(Path(*parts[:index])))) == root:
                prefix_len = index
                break
        except OSError:
            return False
    if prefix_len is None:
        return False
    current = Path(*parts[:prefix_len])
    for part in parts[prefix_len:]:
        current = current / part
        try:
            info = os.lstat(current)
        except OSError:
            return False
        if stat.S_ISLNK(info.st_mode):
            return False
    return True


def _validate_media_path(path, results_roots):
    """Return (raw_absolute, real_path) for a regular file inside results."""
    text = str(path or "").strip()
    if not text or "\x00" in text:
        return None
    raw = Path(text)
    if not raw.is_absolute() or ".." in raw.parts:
        return None
    try:
        info = os.lstat(raw)
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode):
        return None
    try:
        real = Path(os.path.realpath(str(raw)))
    except OSError:
        return None
    matched = None
    for root in results_roots:
        try:
            real_root = Path(os.path.realpath(str(root)))
            real.relative_to(real_root)
        except (OSError, ValueError):
            continue
        matched = real_root
        break
    if matched is None:
        return None
    if not _no_symlink_components(raw, matched):
        return None
    try:
        final = os.lstat(real)
    except OSError:
        return None
    if not stat.S_ISREG(final.st_mode):
        return None
    return Path(os.path.abspath(str(raw))), real


def _media_roots_for(proposal, repo_path=None):
    roots = []
    if repo_path:
        results_root = _media_results_root(repo_path)
        if results_root is not None:
            roots.append(results_root)
    roots.extend(_infer_results_roots(proposal))
    unique = []
    for root in roots:
        if root not in unique:
            unique.append(root)
    return unique


def _copy_regular_file(source, destination):
    """Copy a validated regular file without following a source symlink."""
    source_fd = None
    dest_fd = None
    try:
        source_fd = os.open(
            str(source), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
        )
        source_info = os.fstat(source_fd)
        if not stat.S_ISREG(source_info.st_mode):
            return False
        try:
            os.lstat(destination)
        except FileNotFoundError:
            pass
        else:
            # A stale target is replaced only when it is a regular file.
            target_info = os.lstat(destination)
            if stat.S_ISLNK(target_info.st_mode) or not stat.S_ISREG(target_info.st_mode):
                return False
            os.unlink(destination)
        dest_fd = os.open(
            str(destination),
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
        while True:
            chunk = os.read(source_fd, 1024 * 1024)
            if not chunk:
                break
            view = memoryview(chunk)
            while view:
                written = os.write(dest_fd, view)
                if written <= 0:
                    return False
                view = view[written:]
        os.fsync(dest_fd)
        return True
    except OSError:
        return False
    finally:
        if source_fd is not None:
            os.close(source_fd)
        if dest_fd is not None:
            os.close(dest_fd)


def proposal_media(proposal, repo_path=None):
    alert_diseases = set(proposal_alert_diseases(proposal))
    media = []
    seen = set()
    if not alert_diseases:
        return media
    results_roots = _media_roots_for(proposal, repo_path)
    if not results_roots:
        return media
    for item in proposal.get("evidence") or []:
        if not isinstance(item, dict):
            continue
        disease = item.get("disease")
        if not disease and str(item.get("kind") or "").startswith("disease_state:"):
            disease = str(item["kind"]).split(":", 1)[1]
        if disease not in alert_diseases:
            continue
        path = str(item.get("plot_path") or "").strip()
        if not path:
            source_raw = str(item.get("source_ref") or "").strip()
            validated_state = _validate_media_path(source_raw, results_roots)
            state = None
            if validated_state:
                try:
                    state = strict_json_loads(
                        validated_state[1].read_text(encoding="utf-8"),
                    )
                except (OSError, TypeError, ValueError):
                    state = None
            if isinstance(state, dict):
                path = str(state.get("plot_path") or state.get("plot") or "").strip()
        if not path:
            continue
        validated = _validate_media_path(path, results_roots)
        if not validated:
            continue
        raw_path = str(validated[0])
        if raw_path in seen:
            continue
        seen.add(raw_path)
        media.append({
            "type": "photo",
            "path": raw_path,
            "source_path": raw_path,
            "caption": proposal.get("title") or "",
            "mime_type": "image/png",
            "exists": True,
            "disease": disease,
        })
    return media[:3]


def notification_meta(payload, key, default=None):
    if key in payload:
        return payload.get(key)
    meta = payload.get("meta") if isinstance(payload.get("meta"), dict) else {}
    return meta.get(key, default)


def recent_daily_notification_cover(proposal, outbox_dir):
    if proposal.get("kind") != "field_check":
        return None
    diseases = set(proposal_alert_diseases(proposal))
    if not diseases:
        return None
    outbox = Path(outbox_dir)
    if not outbox.is_dir():
        return None
    cutoff = utcnow() - dt.timedelta(hours=30)
    roles = {
        "three_disease_daily_overview",
        "black_rot_alert",
        "downy_mildew_alert",
        "powdery_mildew_alert",
    }
    try:
        candidates = sorted(outbox.glob("*.json"), key=lambda path: path.stat().st_mtime, reverse=True)[:100]
    except OSError:
        return None
    for path in candidates:
        try:
            payload = strict_json_loads(path.read_text(encoding="utf-8"))
        except (OSError, TypeError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        if payload.get("status") != "sent":
            continue
        if notification_meta(payload, "dispatch_role") not in roles:
            continue
        created = parse_datetime(payload.get("created_at"))
        if created and created < cutoff:
            continue
        raw_diseases = notification_meta(payload, "alert_diseases", [])
        if raw_diseases is None:
            raw_diseases = []
        if not isinstance(raw_diseases, (list, tuple)):
            continue
        covered_diseases = {str(item) for item in raw_diseases if item is not None}
        if not diseases.intersection(covered_diseases):
            continue
        raw_fields = notification_meta(payload, "alert_fields", [])
        if raw_fields is None:
            raw_fields = []
        if not isinstance(raw_fields, (list, tuple)):
            continue
        covered_fields = {str(item) for item in raw_fields if item is not None}
        if covered_fields and proposal.get("field_id") not in covered_fields:
            continue
        return str(path)
    return None


def delivery_sender():
    cached = sys.modules.get("proactive_delivery_sender")
    if cached is not None:
        return cached
    roots = [
        Path(_SKILL_DIR).parents[1] / "scripts",
        Path(os.environ.get("PICOCLAW_HOME", "/root/.picoclaw")) / "workspace" / "scripts",
    ]
    for root in roots:
        path = root / "telegram_outbox_sender.py"
        if path.is_file():
            spec = importlib.util.spec_from_file_location("proactive_delivery_sender", path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            if not all(callable(getattr(module, name, None)) for name in (
                "delivery_lock", "load_payload", "save_payload", "reconcile_proposal_receipt",
            )):
                continue
            sys.modules[spec.name] = module
            return module
    raise RuntimeError("receipt-aware Telegram sender is not installed; update the scheduler scripts with this skill")


def _research_state_directory(params):
    params = params or {}
    return (
        params.get("research_state_dir")
        or os.environ.get("NORA_STATE_DIR")
        or params.get("state_dir")
        or "/root/.picoclaw/workspace/research"
    )


def _research_proposal_valid(proposal, params=None):
    """The research finding behind a proposal is still open and unchanged."""
    finding_id = proposal_research_finding_id(proposal)
    if not finding_id:
        return False
    database = Path(_research_state_directory(params)) / "research.db"
    if not database.is_file():
        return False
    try:
        import engine
    except ImportError:
        return False
    try:
        uri = database.resolve().as_uri() + "?mode=ro"
        with sqlite3.connect(uri, uri=True, timeout=30.0) as research:
            research.row_factory = sqlite3.Row
            research.execute("PRAGMA busy_timeout=30000")
            row = research.execute(
                "SELECT * FROM findings WHERE id=?", (finding_id,),
            ).fetchone()
            if not row:
                return False
            finding = engine.finding_dict(row)
            if finding.get("status") not in {"open", "deferred"}:
                return False
            if finding.get("verdict") != "material_unresolved":
                return False
            if not current_answer(research, finding):
                return False
            if stale_study(finding):
                return False
            options = farmer_actionable_research_options(finding.get("options"))
            if not options:
                return False
            return bool(
                research_proposal_evidence(finding, options) == proposal["evidence"]
            )
    except (OSError, sqlite3.Error, ValueError, TypeError, ImportError):
        return False


@contextmanager
def _sender_env(state_root):
    """Expose the proposal state root to in-process sender calls temporarily."""
    if not state_root:
        yield
        return
    root = str(Path(state_root).resolve())
    saved = {key: os.environ.get(key) for key in ("NORA_STATE_DIR", "NORA_TRUSTED_ROOTS")}
    try:
        os.environ["NORA_STATE_DIR"] = root
        trusted = [
            part for part in (saved["NORA_TRUSTED_ROOTS"] or "").split(os.pathsep) if part
        ]
        if root not in trusted:
            trusted.insert(0, root)
        os.environ["NORA_TRUSTED_ROOTS"] = os.pathsep.join(dict.fromkeys(trusted))
        yield
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _state_root_for_connection(connection, params=None):
    params = params or {}
    if params.get("state_dir"):
        return Path(str(params["state_dir"])).resolve()
    try:
        row = connection.execute("PRAGMA database_list").fetchone()
        if row and row[2]:
            return Path(str(row[2])).resolve().parent
    except sqlite3.Error:
        pass
    if os.environ.get("NORA_STATE_DIR"):
        return Path(os.environ["NORA_STATE_DIR"]).resolve()
    return None


def proposal_retry_appropriate(connection, proposal, params):
    """Revalidate stored evidence only; never refresh a disease model for delivery."""
    params = params or {}
    kind = proposal["kind"]
    if kind.startswith(RESEARCH_KIND_PREFIX):
        return _research_proposal_valid(proposal, params)
    if kind == "operation_follow_up":
        source = proposal_source_operation(proposal)
        operations = field_operations(connection, proposal["field_id"])
        operation = next((item for item in operations if source and item["event_id"] == source["event_id"]), None)
        return bool(operation and not operation_outcome_after(operations, operation))
    if kind.startswith(INVESTIGATION_KIND_PREFIX) and not kind.endswith(":closure"):
        record = proposal_investigation(connection, proposal)
        if not record or record.get("verdict") != investigations.VERDICT_MATERIAL:
            return False
        latest = investigations.list_investigations(connection, proposal["field_id"], record["topic"], 1)
        return bool(latest and latest[0]["id"] == record["id"])
    if kind == FIRST_SYMPTOM_KIND:
        # Still this week's question, on a day it may still be asked.
        week = first_symptom_week(board_day(params))
        status = growing_season(
            params, field_profiles(params.get("repo_path") or DEFAULT_REPO),
        )
        return bool(
            week and (first_symptom_question_of(proposal) or {}).get("week") == week
            and status.get("active") and status.get("known")
        )
    # Date-specific alerts and climate summaries require a newly generated
    # proposal, not a fresh timestamp on an old message.
    return False


def proposal_delivery_valid(connection, proposal, params=None, repo_path=None):
    """Whether mutable evidence still supports a first delivery."""
    params = params or {}
    kind = proposal["kind"]
    if kind.startswith(RESEARCH_KIND_PREFIX):
        return _research_proposal_valid(proposal, params)
    if kind.startswith(INVESTIGATION_KIND_PREFIX) and not kind.endswith(":closure"):
        record = proposal_investigation(connection, proposal)
        if not record or record.get("verdict") != investigations.VERDICT_MATERIAL:
            return False
        latest = investigations.list_investigations(
            connection, proposal["field_id"], record["topic"], 1,
        )
        return bool(latest and latest[0]["id"] == record["id"])
    if kind == "operation_follow_up":
        source = proposal_source_operation(proposal)
        operations = field_operations(connection, proposal["field_id"])
        operation = next(
            (item for item in operations if source and item["event_id"] == source["event_id"]),
            None,
        )
        return bool(operation and not operation_outcome_after(operations, operation))
    if kind == "field_check":
        observations = [
            item for item in latest_observations(connection, proposal["field_id"])
            if item["kind"].startswith("disease_state:") and item["freshness"] == "current"
        ]
        if not observations:
            return False
        summary = signal_summary(
            observations, "en", field_alert_thresholds(connection, proposal["field_id"]),
        )
        diseases = set(proposal_alert_diseases(proposal))
        if not summary["alert"]:
            return False
        return not diseases or bool(diseases.intersection(summary["alert_diseases"]))
    if kind == FIRST_SYMPTOM_KIND:
        context = dict(params, repo_path=repo_path or params.get("repo_path") or DEFAULT_REPO)
        week = first_symptom_week(board_day(context))
        status = growing_season(context, field_profiles(context["repo_path"]))
        return bool(
            week and (first_symptom_question_of(proposal) or {}).get("week") == week
            and status.get("active") and status.get("known")
        )
    return True


def reconcile_deliveries(connection, params):
    sender = delivery_sender()
    now = utcnow()
    restored, delivered, expired, reactivated, abandoned = [], [], [], [], []
    state_root = _state_root_for_connection(connection, params)
    rows = connection.execute(
        "SELECT * FROM proposals WHERE outbox_path IS NOT NULL AND "
        "(status='pending' OR delivery_status IN ('queued','pending','deferred'))",
    ).fetchall()
    for row in rows:
        proposal = proposal_dict(row)
        path = proposal["outbox_path"]
        if not Path(path).is_file():
            connection.execute(
                "UPDATE proposals SET delivery_status='delivery_missing' WHERE id=?", (proposal["id"],),
            )
            connection.commit()
            continue
        with _sender_env(state_root), sender.delivery_lock(path):
            payload = sender.load_payload(path)
            if payload.get("status") == "sent":
                sender.reconcile_proposal_receipt(payload)
                delivered.append(proposal["id"])
                continue
            if proposal["status"] != "pending":
                if payload.get("status") != "cancelled":
                    payload["status"] = "cancelled"
                    sender.save_payload(payload["delivery"]["dispatch_path"], payload)
                if proposal["delivery_status"] != "deferred":
                    connection.execute(
                        "UPDATE proposals SET delivery_status='cancelled' WHERE id=?", (proposal["id"],),
                    )
                    connection.commit()
                continue
            if payload.get("status") not in {"pending", "expired"}:
                sender.reconcile_proposal_receipt(payload)
                if payload.get("status") in TERMINAL_DELIVERY_FAILURES:
                    # The sender has given up (eight attempts, or a part it
                    # cannot repeat safely). Left pending, the message would
                    # never go out and would hold back every later message of
                    # its kind: a network outage one week must not silence the
                    # weekly notebook for the rest of the year.
                    connection.execute(
                        "UPDATE proposals SET status='completed', updated_at=? "
                        "WHERE id=? AND status='pending'",
                        (now.isoformat(), proposal["id"]),
                    )
                    connection.commit()
                    abandoned.append(proposal["id"])
                continue
            delivery = payload["delivery"]
            if now.timestamp() >= delivery["expires_at"] or payload["status"] == "expired":
                retry_status = sender.delivery_retry_status(payload)
                if retry_status != "pending":
                    payload["status"] = retry_status
                elif (
                    delivery.get("expiry_renewals", 0) < 2
                    and payload.get("send_attempts", 0) < 8
                    and (now - parse_datetime(proposal["created_at"])).total_seconds() <= 7 * 86400
                    and proposal_retry_appropriate(connection, proposal, params)
                ):
                    delivery["expires_at"] = now.timestamp() + 18 * 3600
                    delivery["expiry_renewals"] = delivery.get("expiry_renewals", 0) + 1
                    payload["created_at"] = now.isoformat()
                    payload["status"] = "pending"
                else:
                    payload["status"] = "expired"
                    connection.execute(
                        "UPDATE proposals SET status='completed', delivery_status='expired', updated_at=? WHERE id=?",
                        (now.isoformat(), proposal["id"]),
                    )
                    connection.commit()
                    expired.append(proposal["id"])
                sender.save_payload(delivery["dispatch_path"], payload)
                sender.reconcile_proposal_receipt(payload)
            elif not Path(delivery["dispatch_path"]).exists():
                sender.save_payload(delivery["dispatch_path"], payload)
                restored.append(proposal["id"])
    # Only deferrals recorded under the receipt-aware protocol authorize a new
    # reminder. Legacy notified_at rows remain untouched.
    for row in connection.execute(
        "SELECT * FROM proposals WHERE status='deferred' AND delivery_status='deferred' AND cooldown_until<=?",
        (now.isoformat(),),
    ).fetchall():
        proposal = proposal_dict(row)
        if proposal_retry_appropriate(connection, proposal, params):
            connection.execute(
                "UPDATE proposals SET status='pending', delivery_status='', outbox_path=NULL, "
                "queued_at=NULL, delivered_at=NULL, notified_at=NULL, delivery_generation=delivery_generation+1, "
                "updated_at=? WHERE id=?", (now.isoformat(), proposal["id"]),
            )
            reactivated.append(proposal["id"])
        else:
            connection.execute(
                "UPDATE proposals SET status='completed', delivery_status='expired', updated_at=? WHERE id=?",
                (now.isoformat(), proposal["id"]),
            )
    connection.commit()
    return {
        "restored": restored, "delivered": delivered, "expired": expired,
        "reactivated": reactivated, "abandoned": abandoned,
    }


def mark_proposal_notified(connection, proposal_id, completed=False):
    now = iso_now()
    connection.execute(
        "UPDATE proposals SET status=?, notified_at=?, delivered_at=?, "
        "delivery_status='delivered', updated_at=? WHERE id=?",
        ("completed" if completed else "notified", now, now, now, proposal_id),
    )
    connection.commit()


def notify_proposal(
    connection, proposal, state_dir,
    threshold=DEFAULT_NOTIFICATION_THRESHOLD,
    repo_path=None, params=None,
):
    sender = delivery_sender()
    Path(state_dir).mkdir(parents=True, exist_ok=True)
    with open(Path(state_dir) / "delivery.lock", "a") as lock:
        sender.fcntl.flock(lock, sender.fcntl.LOCK_EX)
        try:
            return queue_proposal(
                connection, proposal, state_dir, threshold, sender,
                repo_path=repo_path, params=params,
            )
        finally:
            sender.fcntl.flock(lock, sender.fcntl.LOCK_UN)


def queue_proposal(connection, proposal, state_dir, threshold, sender,
                   repo_path=None, params=None):
    if not proposal:
        return {"status": "skipped", "reason": "no pending proposal"}
    proposal = proposal_by_id(connection, proposal["id"])
    if not proposal or proposal["status"] != "pending":
        return {"status": "skipped", "reason": "proposal is not pending"}
    if proposal["target"] != "farmer":
        return {"status": "skipped", "reason": "proposal is internal"}
    if proposal["priority"] < threshold:
        return {"status": "skipped", "reason": f"priority below notification threshold {threshold}"}
    if proposal.get("notified_at"):
        return {"status": "skipped", "reason": "proposal already notified"}
    if proposal.get("outbox_path"):
        return {"status": "skipped", "reason": "proposal already queued", "delivery_status": proposal["delivery_status"]}
    if not proposal_delivery_valid(
        connection, proposal, params=params, repo_path=repo_path,
    ):
        connection.execute(
            "UPDATE proposals SET status='completed', delivery_status='superseded', updated_at=? WHERE id=?",
            (iso_now(), proposal["id"]),
        )
        connection.commit()
        return {
            "status": "skipped",
            "reason": "proposal evidence is no longer current",
            "proposal_id": proposal["id"],
        }
    outbox_dir = os.environ.get("PICOCLAW_OUTBOX", "/tmp/picoclaw_outbox")
    covered_by = recent_daily_notification_cover(proposal, outbox_dir)
    if covered_by:
        mark_proposal_notified(
            connection, proposal["id"], completed=not proposal["requires_confirmation"],
        )
        connection.execute(
            "UPDATE proposals SET delivery_status='covered', delivered_at=NULL WHERE id=?",
            (proposal["id"],),
        )
        connection.commit()
        return {
            "status": "skipped_covered",
            "reason": "today's disease briefing already covers this field and signal",
            "proposal_id": proposal["id"],
            "covered_by": covered_by,
        }
    notify_script = Path(__file__).resolve().parents[1] / "farmer_notify" / "run.py"
    if not notify_script.exists():
        return {"status": "error", "reason": f"farmer-notify missing: {notify_script}"}
    message = proposal["message"]
    if proposal["requires_confirmation"]:
        message += f"\n\nRef: PF-{proposal['id']}"
    state_root = Path(state_dir).resolve()
    media = proposal_media(proposal, repo_path=repo_path)
    media_roots = _media_roots_for(proposal, repo_path)
    staged_media = []
    if media:
        media_dir = state_root / "delivery" / f"proposal_{proposal['id']}_{proposal['delivery_generation']}_media"
        try:
            delivery_root = state_root / "delivery"
            if delivery_root.is_symlink():
                media_dir = None
            else:
                delivery_root.mkdir(parents=True, exist_ok=True, mode=0o700)
                media_dir.mkdir(exist_ok=True, mode=0o700)
                if media_dir.is_symlink() or not media_dir.is_dir():
                    media_dir = None
        except OSError:
            media_dir = None
        if media_dir is not None:
            for index, item in enumerate(media):
                validated = _validate_media_path(item.get("path"), media_roots)
                if not validated:
                    continue
                raw_path, real_path = validated
                destination = media_dir / f"{index}_{real_path.name}"
                if not _copy_regular_file(real_path, destination):
                    continue
                staged_media.append({
                    **item,
                    "path": str(destination),
                    "source_path": str(raw_path),
                })
    media = staged_media
    alert_diseases = proposal_alert_diseases(proposal)
    durable_dir = state_root / "delivery" / f"proposal_{proposal['id']}_{proposal['delivery_generation']}"
    payload = {
        "title": proposal["title"], "message": message,
        "caption": proposal["title"], "channel": "picoclaw_telegram",
        "text_after_photo": message if media else "",
        "attachments": media,
        "media": media,
        "dispatch_role": (
            "proactive_field_proposal"
            if proposal["requires_confirmation"]
            else (
                "proactive_field_condition"
                if proposal.get("kind") == "field_condition_result"
                else "proactive_research_result"
            )
        ),
        "field": proposal.get("field_id"),
        "alert_diseases": alert_diseases,
        "outbox_dir": str(durable_dir),
        "dedupe_minutes": 1440,
        "meta": {
            "proposal_id": proposal["id"], "proposal_kind": proposal["kind"],
            "requires_confirmation": proposal["requires_confirmation"],
            "alert_diseases": alert_diseases,
        },
    }
    trusted_roots = [str(state_root)]
    existing_trusted = os.environ.get("NORA_TRUSTED_ROOTS")
    if existing_trusted:
        trusted_roots.extend(
            part for part in existing_trusted.split(os.pathsep) if part
        )
    notify_env = os.environ.copy()
    notify_env["NORA_STATE_DIR"] = str(state_root)
    notify_env["NORA_TRUSTED_ROOTS"] = os.pathsep.join(dict.fromkeys(trusted_roots))
    proc = subprocess.run(
        [sys.executable, str(notify_script)],
        input=json_text(payload).encode("utf-8"),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30, env=notify_env,
    )
    raw_stdout = proc.stdout.decode("utf-8", "replace")
    try:
        parsed = strict_json_loads(raw_stdout or "{}")
    except ValueError:
        parsed = None
    result = parsed if isinstance(parsed, dict) else {"raw_stdout": raw_stdout}
    if proc.returncode == 0 and result.get("status") in {"success", "skipped_duplicate"}:
        durable_path = str(Path(result["outbox_json"]).resolve())
        with _sender_env(state_root):
            package = sender.load_payload(durable_path)
        dispatch_path = str(Path(outbox_dir).resolve() / f"proactive_{proposal['id']}_{proposal['delivery_generation']}.json")
        package["delivery"] = {
            "version": 1,
            "durable_path": durable_path,
            "dispatch_path": dispatch_path,
            "proposal_db": str(state_root / "proactive_field.db"),
            "proposal_id": proposal["id"],
            "expires_at": utcnow().timestamp() + 18 * 3600,
            "expiry_renewals": 0,
        }
        for item in package.get("media") or []:
            if item.get("path") and Path(item["path"]).exists():
                with open(item["path"], "rb") as handle:
                    os.fsync(handle.fileno())
        with _sender_env(state_root):
            sender.save_payload(durable_path, package)
        connection.execute("PRAGMA synchronous=FULL")
        connection.execute(
            "UPDATE proposals SET outbox_path=?, queued_at=?, delivery_status='queued' WHERE id=?",
            (durable_path, iso_now(), proposal["id"]),
        )
        connection.commit()
        with _sender_env(state_root):
            sender.save_payload(dispatch_path, package)
        return {
            "status": "success", "delivery_status": "queued", "proposal_id": proposal["id"],
            "outbox": {**result, "outbox_json": dispatch_path, "durable_json": durable_path},
        }
    trace(state_dir, "notification_error", {"proposal_id": proposal["id"], "stderr": proc.stderr.decode("utf-8", "replace")})
    return {"status": "error", "proposal_id": proposal["id"], "stderr": proc.stderr.decode("utf-8", "replace"), "result": result}


def compact_status(connection, field_id=None):
    profiles_query = "SELECT * FROM field_profiles"
    values = []
    if field_id:
        profiles_query += " WHERE field_id=?"
        values.append(field_id)
    profiles_query += " ORDER BY name"
    profiles = []
    for row in connection.execute(profiles_query, values):
        item = dict(row)
        profile = safe_json_loads(item.pop("profile_json"), {})
        item["profile"] = profile if isinstance(profile, dict) else {}
        profiles.append(item)
    proposal_query = "SELECT * FROM proposals WHERE status IN ('pending','notified','deferred')"
    proposal_values = []
    if field_id:
        proposal_query += " AND field_id=?"
        proposal_values.append(field_id)
    proposal_query += " ORDER BY priority DESC, created_at LIMIT 20"
    proposals = [proposal_dict(row) for row in connection.execute(proposal_query, proposal_values)]
    observations = {}
    operations = {}
    facts = {}
    derived_insights = {}
    for profile in profiles:
        current_field = profile["field_id"]
        observations[current_field] = [
            {
                "kind": item["kind"], "effective_day": item.get("effective_day"),
                "freshness": item["freshness"], "source_ref": item["source_ref"],
                "payload": item["payload"],
            }
            for item in latest_observations(connection, current_field)
        ]
        operation_rows = connection.execute(
            "SELECT * FROM operations WHERE field_id=? ORDER BY occurred_at DESC LIMIT 20",
            (current_field,),
        ).fetchall()
        operations[current_field] = []
        for row in operation_rows:
            item = dict(row)
            payload = safe_json_loads(item.pop("payload_json"), {})
            item["payload"] = payload if isinstance(payload, dict) else {}
            operations[current_field].append(item)
        fact_rows = connection.execute(
            "SELECT * FROM facts WHERE field_id=? ORDER BY updated_at DESC LIMIT 50",
            (current_field,),
        ).fetchall()
        facts[current_field] = []
        for row in fact_rows:
            item = dict(row)
            item["value"] = safe_json_loads(item.pop("value_json"), None)
            facts[current_field].append(item)
        derived_insights[current_field] = [
            item for item in facts[current_field]
            if item.get("source_type") == "derived_confirmed_sequence"
        ]
    decision_query = (
        "SELECT d.*, p.field_id, p.kind AS proposal_kind "
        "FROM decisions d JOIN proposals p ON p.id=d.proposal_id"
    )
    decision_values = []
    if field_id:
        decision_query += " WHERE p.field_id=?"
        decision_values.append(field_id)
    decision_query += " ORDER BY d.created_at DESC LIMIT 20"
    decisions = [dict(row) for row in connection.execute(decision_query, decision_values)]
    request = pending_research(connection, field_id)
    return {
        "profiles": profiles,
        "observations": observations,
        "operations": operations,
        "facts": facts,
        "derived_insights": derived_insights,
        "proposals": proposals,
        "decisions": decisions,
        "investigations": investigations.list_investigations(connection, field_id),
        "next_research": request,
    }


def mode_observe(connection, params, create=False):
    repo_path = params.get("repo_path") or DEFAULT_REPO
    selected_field = params.get("field") or None
    profiles = field_profiles(repo_path)
    if selected_field:
        profiles = [profile for profile in profiles if profile["field_id"] == selected_field]
    if not profiles:
        return {"status": "error", "error": "no configured fields found", "repo_path": repo_path}
    retired_source_reviews = retire_legacy_research_review_proposals(connection)
    retired_autonomous_research = retire_autonomous_research_proposals(connection)
    close_unanswered_research_proposals(connection)
    changed_profiles = save_profiles(connection, profiles)
    profile_facts(connection, profiles)
    variety_research_queued = (
        ensure_variety_research_requests(connection, profiles)
        if as_bool(params.get("research"), False) else []
    )
    recovered_farmer_evidence = backfill_leaf_wetness_decisions(connection, repo_path)
    observations = discover_states(repo_path, profiles, selected_field)
    nano_observations = discover_nano_experiments(
        params.get("nano_root") or "/root/nano-os-agent", profiles, selected_field,
    )
    observations.extend(nano_observations)
    inserted_observations = store_observations(connection, observations)
    nano_insights = derive_nano_insights(connection, profiles)
    operations = ingest_operations(connection, repo_path, selected_field)
    derived_insights = derive_operation_insights(connection, profiles)
    reconciled_proposals = reconcile_proposals_from_operations(connection, profiles)
    reconciled_proposals += close_first_symptom_questions(connection)
    board_season = growing_season(params, profiles)
    today = board_day(params)
    active_fields = {
        profile["field_id"]
        for profile in profiles
        if field_in_season(board_season, profile["field_id"], today)
    }
    inactive_fields = sorted({
        profile["field_id"] for profile in profiles
    } - active_fields)
    # The investigations question the disease models against the canopy. With
    # no canopy they have nothing to compare, and their records would be noise.
    investigation_records = {
        profile["field_id"]: (
            run_field_investigations(connection, profile, repo_path)
            if profile["field_id"] in active_fields else []
        )
        for profile in profiles
    }
    withdrawn = close_out_of_season_proposals(connection, inactive_fields) if inactive_fields else 0
    if not active_fields:
        # The season's last weekly question does not stay open over winter.
        close_first_symptom_questions(connection, current_week="")
    delivery = reconcile_deliveries(connection, params) if create else {}
    proposals = (
        generate_proposals(connection, profiles, investigation_records, params)
        if create else []
    )
    return {
        "status": "success", "mode": "tick" if create else "observe",
        "repo_path": repo_path, "fields": [profile["field_id"] for profile in profiles],
        "profiles_changed": changed_profiles,
        "variety_research_queued": variety_research_queued,
        "retired_source_review_proposals": retired_source_reviews,
        "retired_autonomous_research_proposals": retired_autonomous_research,
        "recovered_farmer_evidence": recovered_farmer_evidence,
        "observations": {
            "seen": len(observations), "inserted": inserted_observations,
            "disease_states": len(observations) - len(nano_observations),
            "nano_experiments": len(nano_observations),
            "nano_insights": nano_insights,
        },
        "operations": {
            **operations,
            "derived_insights": derived_insights,
            "reconciled_proposals": reconciled_proposals,
        },
        "investigations": compact_investigations(investigation_records),
        "season": {**board_season, "withdrawn_proposals": withdrawn},
        "proposals": proposals,
        "delivery": delivery,
        "pending_proposal": next_proposal(connection, selected_field),
        "research_request": pending_research(connection, selected_field),
    }


def compact_investigations(investigation_records):
    """Report what was investigated with the evidence needed to render it."""
    summary = []
    for field_id, records in sorted(investigation_records.items()):
        for record in records:
            summary.append({
                "field_id": field_id,
                "investigation_id": record.get("id"),
                "topic": record.get("topic"),
                "verdict": record.get("verdict"),
                "sample_size": record.get("sample_size"),
                "confidence": record.get("confidence"),
                "window_start": record.get("window_start"),
                "window_end": record.get("window_end"),
                "headline": record.get("headline") or {},
                "findings": record.get("findings") or {},
                "options": record.get("options") or [],
                "open_question": record.get("open_question"),
                "created": record.get("created"),
            })
    return summary


def mode_investigate(connection, params):
    repo_path = params.get("repo_path") or DEFAULT_REPO
    selected_field = params.get("field") or None
    profiles = field_profiles(repo_path)
    if selected_field:
        profiles = [profile for profile in profiles if profile["field_id"] == selected_field]
    if not profiles:
        return {"status": "error", "error": "no configured fields found", "repo_path": repo_path}
    save_profiles(connection, profiles)
    records = {
        profile["field_id"]: run_field_investigations(connection, profile, repo_path)
        for profile in profiles
    }
    return {
        "status": "success",
        "mode": "investigate",
        "repo_path": repo_path,
        "fields": [profile["field_id"] for profile in profiles],
        "investigations": [
            item for field_records in records.values() for item in field_records
        ],
        "summary": compact_investigations(records),
        "safety": (
            "Findings are model-derived evidence. No treatment, purchase, or hardware "
            "action was created."
        ),
    }


def mode_research(connection, params):
    field_id = params.get("field") or None
    request = pending_research(connection, field_id)
    query = str(params.get("query") or "").strip()
    if query:
        queue_research(
            connection, field_id, query,
            str(params.get("reason") or "Operator-requested bounded research"),
            params.get("evidence") if isinstance(params.get("evidence"), list) else [],
        )
        request = pending_research(connection, field_id)
    if not request:
        return {"status": "skipped", "reason": "no queued research request"}
    credentials = load_search_credentials(
        params.get("repo_path") or DEFAULT_REPO,
        params.get("search_env"),
    )
    sources, errors = perform_search(
        request["query"], int(params.get("limit") or 5), credentials,
    )
    inserted = store_research(connection, request, sources)
    synthesis = store_research_synthesis(connection, request, sources)
    return {
        "status": "success" if sources else "error", "mode": "research",
        "request": request, "sources": sources, "inserted": inserted,
        "proposal": None, "synthesis": synthesis, "errors": errors,
        "safety": (
            "Candidate sources were stored for autonomous method comparison. No farmer "
            "review request, treatment action, threshold change, or hardware action was created."
        ),
    }


def mode_ingest_research(connection, params):
    request_id = params.get("request_id")
    if request_id:
        row = connection.execute("SELECT * FROM research_requests WHERE id=?", (int(request_id),)).fetchone()
        request = dict(row) if row else None
        if request:
            evidence = safe_json_loads(request.pop("evidence_json"), [])
            request["evidence"] = evidence if isinstance(evidence, list) else []
    else:
        request = pending_research(connection, params.get("field"))
    if not request:
        return {"status": "error", "error": "research request not found"}
    sources = normalize_sources(params.get("sources") or [], "external", int(params.get("limit") or 10))
    if not sources:
        return {"status": "error", "error": "no valid public source URLs supplied"}
    inserted = store_research(connection, request, sources)
    synthesis = store_research_synthesis(connection, request, sources)
    return {
        "status": "success", "request_id": request["id"], "inserted": inserted,
        "sources": sources, "proposal": None, "synthesis": synthesis,
    }


def mode_decision(connection, params):
    decision = str(params.get("decision") or "").strip().lower()
    if decision not in ALLOWED_DECISIONS:
        return {"status": "error", "error": f"decision must be one of {sorted(ALLOWED_DECISIONS)}"}
    proposal_id = params.get("proposal_id")
    proposal = proposal_by_id(connection, int(proposal_id)) if proposal_id else next_proposal(connection, params.get("field"), only_unnotified=False)
    if not proposal:
        return {"status": "error", "error": "no matching pending proposal"}
    if proposal.get("target") != "farmer":
        return {
            "status": "error",
            "error": "proposal is internal and cannot receive a farmer decision",
            "proposal_id": proposal["id"],
        }
    if proposal.get("status") not in {"pending", "notified", "deferred"}:
        return {
            "status": "error",
            "error": "proposal is already decided or closed",
            "proposal_id": proposal["id"],
            "proposal_status": proposal.get("status"),
        }
    note = str(params.get("note") or "").strip()
    option_id = str(params.get("option_id") or "").strip()
    offered_options = proposal_offered_options(proposal, connection)
    if option_id and option_id not in offered_options:
        return {
            "status": "error",
            "error": (
                f"option_id {option_id!r} is not offered by proposal {proposal['id']}"
                + (
                    " (offered options: " + ", ".join(sorted(offered_options)) + ")"
                    if offered_options else " (offered options: none)"
                )
            ),
            "proposal_id": proposal["id"],
            "offered_options": offered_options,
            "written": False,
        }
    if decision == "accepted" and offered_options and not option_id:
        return {
            "status": "confirmation_required",
            "mode": "record_decision",
            "proposal_id": proposal["id"],
            "written": False,
            "missing": ["option_id"],
            "offered_options": offered_options,
            "confirmation_question": (
                "Confirmeu quina opció trieu: " + ", ".join(sorted(offered_options)) + "."
                if str(params.get("language") or "").lower().startswith("ca") else
                "Confirme qué opción elige: " + ", ".join(sorted(offered_options)) + "."
                if str(params.get("language") or "").lower().startswith("es") else
                "Confirm which option you choose: " + ", ".join(sorted(offered_options)) + "."
            ),
        }
    mirror_params = params
    if not (
        params.get("research_state_dir")
        or os.environ.get("NORA_STATE_DIR")
        or params.get("state_dir")
    ):
        root = _state_root_for_connection(connection, params)
        if root is not None:
            mirror_params = {**params, "research_state_dir": str(root)}
    research_preflight = _preflight_research_mirror(
        proposal, decision, option_id, mirror_params,
    )
    if research_preflight:
        return research_preflight
    now = iso_now()
    observed_at = dt.datetime.now().astimezone().isoformat()
    wetness_reply = None
    wetness_observation_route = (
        decision == "accepted"
        and proposal_analysis(proposal) == investigations.TOPIC_WETNESS
        and option_id == "same_day_canopy_check"
    )
    field_evidence = None
    model_refresh = None
    if wetness_observation_route:
        explicit_wetness = params.get("leaf_wet")
        wetness_reply = (
            bool(explicit_wetness)
            if isinstance(explicit_wetness, bool)
            else leaf_wetness_reply(note)
        )
        if wetness_reply is None:
            return {
                "status": "confirmation_required",
                "mode": "record_decision",
                "proposal_id": proposal["id"],
                "written": False,
                "missing": ["leaf_wetness_observation"],
                "confirmation_question": (
                    "Confirmeu si les fulles eren mullades o seques."
                    if str(params.get("language") or "").lower().startswith("ca") else
                    "Confirme si las hojas estaban mojadas o secas."
                    if str(params.get("language") or "").lower().startswith("es") else
                    "Confirm whether the leaves were wet or dry."
                ),
            }
        explicit_observed_at = params.get("observed_at")
        if explicit_observed_at not in (None, ""):
            parsed_observed_at = parse_observed_at(explicit_observed_at)
            if not parsed_observed_at:
                return {
                    "status": "confirmation_required",
                    "mode": "record_decision",
                    "proposal_id": proposal["id"],
                    "written": False,
                    "missing": ["valid observed_at"],
                    "confirmation_question": (
                        "Indiqueu la data i hora de l'observació en format ISO (per exemple, 2026-06-01T06:00:00+02:00)."
                        if str(params.get("language") or "").lower().startswith("ca") else
                        "Indique la fecha y hora de la observación en formato ISO (por ejemplo, 2026-06-01T06:00:00+02:00)."
                        if str(params.get("language") or "").lower().startswith("es") else
                        "Provide the observation date and time in ISO format (for example, 2026-06-01T06:00:00+02:00)."
                    ),
                }
            observed_at = parsed_observed_at.isoformat()
        # Persist the field database row before touching the decision state so a
        # failed write leaves the proposal pending and retryable.
        field_evidence = record_leaf_wetness_observation(
            connection, proposal, wetness_reply, note,
            {**params, "observed_at": observed_at},
            observed_at=observed_at, recorded_at=now,
        )
        if not field_evidence.get("written_to_model_database"):
            return {
                "status": "error",
                "error": field_evidence.get("error") or "leaf-wetness evidence was not stored",
                "proposal_id": proposal["id"],
                "written": False,
                "field_evidence": field_evidence,
                "message": (
                    "The observation could not be stored in the field database, so the proposal "
                    "remains pending and no decision was recorded."
                ),
            }
        repo_path = str(params.get("repo_path") or DEFAULT_REPO)
        model_refresh = refresh_black_rot_from_observation(
            repo_path, proposal.get("field_id"), field_evidence["observed_at"],
        )
        if not model_refresh.get("ok"):
            return {
                "status": "error",
                "error": "leaf-wetness evidence was stored but the local black-rot rerun failed",
                "proposal_id": proposal["id"],
                "written": False,
                "field_evidence": field_evidence,
                "model_refresh": model_refresh,
                "message": (
                    "The leaf-wetness observation was saved in the field database, but the local "
                    "black-rot investigation could not be rerun. The proposal remains pending for retry."
                ),
            }
    connection.execute(
        "INSERT INTO decisions(proposal_id, decision, note, source, created_at) VALUES(?,?,?,?,?)",
        (proposal["id"], decision, note, str(params.get("source") or "farmer"), now),
    )
    new_status = decision
    cooldown = proposal.get("cooldown_until")
    if decision == "deferred":
        cooldown = (utcnow() + dt.timedelta(days=int(params.get("defer_days") or 3))).isoformat()
    if decision == "rejected":
        # "No" is an answer, not a delay. The subject stays closed for the season
        # unless new evidence changes the underlying finding.
        cooldown = (utcnow() + dt.timedelta(days=REJECTED_COOLDOWN_DAYS)).isoformat()
    connection.execute(
        "UPDATE proposals SET status=?, cooldown_until=?, updated_at=?, "
        "delivery_status=CASE WHEN ?='deferred' THEN 'deferred' ELSE delivery_status END WHERE id=?",
        (new_status, cooldown, now, decision, proposal["id"]),
    )
    if decision == "rejected" and proposal_evidence_has_hardware(proposal.get("evidence")):
        upsert_fact(
            connection, proposal.get("field_id") or "board", "hardware_option",
            "hardware_option_refused",
            {
                "proposal_id": proposal["id"],
                "kind": proposal.get("kind"),
                "refused_at": now,
            },
            "farmer_confirmed", f"proposal:{proposal['id']}", confidence=1.0, status="confirmed",
        )
    threshold_change = None
    if (
        decision == "accepted"
        and option_id == "raise_alert_threshold"
        and proposal_analysis(proposal) == investigations.TOPIC_CALIBRATION
    ):
        field_id = proposal.get("field_id") or "board"
        current = field_alert_thresholds(connection, field_id)
        raised = {
            key: max(float(current.get(key, DEFAULT_ALERT_THRESHOLDS[key])), target)
            for key, target in RAISED_ALERT_THRESHOLDS.items()
        }
        raised["raised"] = True
        raised["source_proposal_id"] = proposal["id"]
        raised["updated_at"] = now
        upsert_fact(
            connection, field_id, "field", "alert_thresholds", raised,
            "farmer_confirmed", f"proposal:{proposal['id']}", confidence=1.0, status="confirmed",
        )
        threshold_change = raised
    investigation_id = proposal_investigation_id(proposal)
    if investigation_id and decision in {"accepted", "rejected"}:
        investigations.mark_investigation(
            connection, investigation_id,
            "answered" if decision == "accepted" else "closed_by_farmer",
        )
    if note and decision == "corrected":
        upsert_fact(
            connection, proposal.get("field_id") or "board", "farmer_correction",
            proposal["kind"], note, "farmer_confirmed", f"proposal:{proposal['id']}",
            confidence=1.0, status="confirmed",
        )
    retired_research_requests = []
    autonomous_follow_up = None
    send_text = None
    if wetness_observation_route:
        retired_research_requests = close_wetness_research(
            connection, proposal.get("field_id"),
        )
        repo_path = str(params.get("repo_path") or DEFAULT_REPO)
        profiles = [
            profile for profile in field_profiles(repo_path)
            if profile["field_id"] == proposal.get("field_id")
        ]
        if profiles:
            records = run_field_investigations(connection, profiles[0], repo_path)
            follow_up_record = next(
                (
                    record
                    for record in records
                    if record.get("topic") == investigations.TOPIC_WETNESS
                ),
                None,
            )
            if follow_up_record:
                autonomous_follow_up = {
                    "topic": follow_up_record.get("topic"),
                    "verdict": follow_up_record.get("verdict"),
                    "method": follow_up_record.get("method"),
                    "sample_size": follow_up_record.get("sample_size"),
                    "findings": follow_up_record.get("findings"),
                    "limitations": follow_up_record.get("limitations"),
                }
                rendered = investigations.render_report(
                    profiles[0].get("language"), profiles[0].get("name"),
                    follow_up_record,
                )
                if rendered:
                    send_text = f"{rendered['title']}\n{rendered['message']}"
        # The field answer and its analysis complete this question now. Keeping
        # the proposal as merely accepted would create a redundant closure
        # notification during tomorrow's proactive cycle.
        connection.execute(
            "UPDATE proposals SET status='completed', updated_at=? WHERE id=?",
            (iso_now(), proposal["id"]),
        )
    connection.commit()
    stored_and_rerun = bool(
        field_evidence and field_evidence.get("written_to_model_database")
        and model_refresh and model_refresh.get("ok")
    )
    try:
        research_feedback = mirror_decision_to_research(
            proposal, decision, note, mirror_params,
        )
    except Exception as exc:
        research_feedback = {
            "mirrored": False,
            "reason": f"{type(exc).__name__}: {exc}",
        }
    result = {
        "status": "success", "proposal_id": proposal["id"], "decision": decision,
        "option_id": option_id or None,
        "note": note, "observed_at": observed_at, "recorded_at": now,
        "executed_action": False,
        "reopens_after": cooldown if decision == "rejected" else None,
        "research_feedback": research_feedback,
        "field_evidence": field_evidence,
        "retired_research_requests": retired_research_requests,
        "model_refresh": model_refresh,
        "autonomous_follow_up": autonomous_follow_up,
        "alert_thresholds": threshold_change,
        "send_text": send_text,
        "must_send_exactly": bool(send_text),
        "message": (
            "Farmer-confirmed leaf wetness was stored and the local black-rot investigation was rerun. "
            "The answered question is closed; no treatment or hardware action was executed."
            if wetness_observation_route and stored_and_rerun else
            "Decision recorded. No treatment or hardware action was executed automatically."
        ),
    }
    mirror_reason = str(research_feedback.get("reason") or "")
    if not research_feedback.get("mirrored") and "unavailable" not in mirror_reason:
        # The proactive decision is stored, but the research engine rejected
        # or could not record its copy. Never report success while the two
        # stores disagree.
        result.update({
            "status": "error",
            "written": True,
            "error": f"decision recorded but research mirror failed: {mirror_reason or 'unknown error'}",
        })
    else:
        result["written"] = True
    return result


def research_subject(field_id):
    return f"vineyard:{field_id or 'board'}"


def proposal_analysis(proposal):
    """The research subject this proposal's answer is evidence about."""
    kind = str(proposal.get("kind") or "")
    if kind.startswith(INVESTIGATION_KIND_PREFIX):
        return kind[len(INVESTIGATION_KIND_PREFIX):].split(":", 1)[0]
    return kind or "proposal"


def proposal_research_finding_id(proposal):
    for item in proposal.get("evidence") or []:
        if isinstance(item, dict) and item.get("research_finding_id"):
            return int(item["research_finding_id"])
    return None


def mirror_decision_to_research(proposal, decision, note, params):
    """Echo a farmer decision into the research engine.

    The farmer answers over Telegram, so the engine that raised the underlying
    question never sees the reply unless it is echoed. Two refusals on one
    subject are what make the board ask whether it should be sending fewer
    messages at all, so this is the loop that lets it stop.

    Best effort by design: a board without the research skill installed keeps
    working exactly as before.
    """
    state_dir = _research_state_directory(params)
    try:
        import engine as research_engine
    except ImportError as exc:
        return {"mirrored": False, "reason": f"research engine unavailable: {exc}"}
    finding_id = proposal_research_finding_id(proposal)
    try:
        connection = research_engine.connect(state_dir)
        try:
            if finding_id:
                # This message carried one of the engine's own findings, so the
                # answer goes back to it directly: accepting the offer to look
                # further is what opens the wider question.
                stored = research_engine.record_decision(
                    connection, finding_id, decision,
                    option_id=params.get("option_id"), note=note or None,
                    source="proactive-field-agent",
                    drafts_dir=params.get("task_drafts_dir"),
                )
                if stored is None:
                    return {
                        "mirrored": False,
                        "reason": f"research finding {finding_id} not found",
                    }
                record = {
                    "finding_id": finding_id,
                    "subject": (stored or {}).get("subject"),
                    "analysis": (stored or {}).get("analysis"),
                    "decision": decision,
                    "option_id": params.get("option_id"),
                    "follow_up_question": (stored or {}).get("follow_up_question"),
                    "drafted_task": (stored or {}).get("drafted_task"),
                }
            else:
                record = research_engine.record_external_decision(
                    connection,
                    research_subject(proposal.get("field_id")),
                    proposal_analysis(proposal),
                    decision,
                    option_id=params.get("option_id"),
                    note=note or None,
                    source="proactive-field-agent",
                )
        finally:
            connection.close()
    except Exception as exc:  # storage on another skill's state directory
        return {"mirrored": False, "reason": str(exc)}
    return {"mirrored": True, "state_dir": state_dir, **record}


def proposal_investigation_id(proposal):
    for item in proposal.get("evidence") or []:
        if isinstance(item, dict) and item.get("investigation_id"):
            return int(item["investigation_id"])
    return None


def proposal_investigation(connection, proposal):
    investigation_id = proposal_investigation_id(proposal)
    return investigations.investigation_by_id(connection, investigation_id) if investigation_id else None


def proposal_sent_options(proposal, record):
    """The options the farmer actually received, not the current finding's list.

    A later tick may drop an option, for example once a hardware suggestion has
    been used up. The reply must still resolve against the message that was sent.
    """
    stored = {
        option.get("id"): option
        for option in ((record or {}).get("options") or [])
        if option.get("id")
    }
    sent = []
    for item in proposal.get("evidence") or []:
        if isinstance(item, dict) and item.get("options"):
            sent = [str(value) for value in item["options"]]
            break
    if not sent:
        return list(stored.values())
    return [stored.get(option_id) or {"id": option_id, "params": {}} for option_id in sent]


def _evidence_option_ids(proposal):
    for item in proposal.get("evidence") or []:
        if not isinstance(item, dict):
            continue
        options = item.get("options")
        if not isinstance(options, list) or not options:
            continue
        ids = []
        for option in options:
            value = option.get("id") if isinstance(option, dict) else option
            if value not in (None, ""):
                ids.append(str(value))
        return ids
    return []


def proposal_offered_options(proposal, connection):
    """Option ids the farmer actually received for this proposal."""
    explicit = _evidence_option_ids(proposal)
    kind = str(proposal.get("kind") or "")
    if kind.startswith(INVESTIGATION_KIND_PREFIX) and not kind.endswith(":closure"):
        if explicit:
            return explicit
        record = proposal_investigation(connection, proposal)
        return [
            str(option.get("id"))
            for option in proposal_sent_options(proposal, record)
            if option.get("id")
        ]
    return explicit


def _preflight_research_mirror(proposal, decision, option_id, params):
    """Validate a finding-backed decision against the live research finding.

    The research engine refuses an unknown option itself, but that refusal
    used to happen after the proactive decision was committed, leaving the two
    stores divergent. Check first so an invalid reply writes nothing.
    """
    finding_id = proposal_research_finding_id(proposal)
    if not finding_id:
        return None
    try:
        import engine as research_engine
    except ImportError:
        # A board without the research skill keeps working; mirror_decision
        # reports the unavailable engine visibly as before.
        return None
    database = Path(_research_state_directory(params)) / "research.db"
    if not database.is_file():
        return {
            "status": "error",
            "error": (
                f"research finding {finding_id} is unavailable; "
                "no decision was recorded"
            ),
            "proposal_id": proposal["id"],
            "written": False,
        }
    try:
        uri = database.resolve().as_uri() + "?mode=ro"
        with sqlite3.connect(uri, uri=True, timeout=30.0) as research:
            research.row_factory = sqlite3.Row
            research.execute("PRAGMA busy_timeout=30000")
            row = research.execute(
                "SELECT * FROM findings WHERE id=?", (finding_id,),
            ).fetchone()
            if not row:
                return {
                    "status": "error",
                    "error": (
                        f"research finding {finding_id} was not found; "
                        "no decision was recorded"
                    ),
                    "proposal_id": proposal["id"],
                    "written": False,
                }
            finding = research_engine.finding_dict(row)
            offered = sorted(research_engine.option_ids(finding))
            chosen = option_id or None
            if chosen is not None and chosen not in offered:
                return {
                    "status": "error",
                    "error": (
                        f"option_id {chosen!r} is not offered by research finding "
                        f"{finding_id}"
                        + (
                            " (offered options: " + ", ".join(offered) + ")"
                            if offered else " (offered options: none)"
                        )
                    ),
                    "proposal_id": proposal["id"],
                    "offered_options": offered,
                    "written": False,
                }
            if chosen is None and decision == "accepted" and offered:
                return {
                    "status": "confirmation_required",
                    "mode": "record_decision",
                    "proposal_id": proposal["id"],
                    "written": False,
                    "missing": ["option_id"],
                    "offered_options": offered,
                    "confirmation_question": (
                        "Confirm which option you choose: " + ", ".join(offered) + "."
                    ),
                }
    except (OSError, sqlite3.Error, ValueError, TypeError):
        return {
            "status": "error",
            "error": "research finding could not be validated; no decision was recorded",
            "proposal_id": proposal["id"],
            "written": False,
        }
    return None


def extract_proposal_id(value):
    match = re.search(r"\bPF[-_ ]?(\d+)\b", str(value or ""), flags=re.IGNORECASE)
    return int(match.group(1)) if match else None


def normalized_lookup(value):
    raw = unicodedata.normalize("NFKD", str(value or ""))
    raw = "".join(char for char in raw if not unicodedata.combining(char))
    return " ".join(re.sub(r"[^a-z0-9]+", " ", raw.lower()).split())


def explicit_feedback_disease(value):
    text = normalized_lookup(value)
    if any(token in text for token in (
        "black rot", "blackrot", "guignardia", "bidwellii", "phyllosticta ampelicida",
    )):
        return "black_rot"
    if any(token in text for token in ("powdery", "oidium", "oidi", "oidio")):
        return "powdery_mildew"
    if any(token in text for token in ("downy", "mildiu", "mildio", "goidanich", "rossi")):
        return "downy_mildew"
    return ""


FIRST_SYMPTOM_REPLY_RE = re.compile(
    r"\b(taca|taques|mancha|manchas|spot|spots|oil spot|oil spots)\b"
)


def resolve_context_field(connection, requested, raw_text):
    rows = connection.execute(
        "SELECT field_id, name FROM field_profiles ORDER BY length(name) DESC, name"
    ).fetchall()
    if requested:
        wanted = normalized_lookup(requested)
        for row in rows:
            if wanted in {normalized_lookup(row["field_id"]), normalized_lookup(row["name"])}:
                return row["field_id"]
        return str(requested)
    text = normalized_lookup(raw_text)
    matches = []
    for row in rows:
        aliases = {normalized_lookup(row["field_id"]), normalized_lookup(row["name"])}
        aliases.discard("")
        if any(re.search(rf"\b{re.escape(alias)}\b", text) for alias in aliases):
            matches.append(row["field_id"])
    return matches[0] if len(set(matches)) == 1 else None


def proposal_context_question(language, field_name, diseases, missing):
    lang = str(language or "en").lower()[:2]
    disease_labels = {
        "ca": {
            "downy_mildew": "míldiu",
            "powdery_mildew": "oïdi",
            "black_rot": "Black rot de la vinya (Guignardia bidwellii)",
        },
        "es": {
            "downy_mildew": "mildiu",
            "powdery_mildew": "oídio",
            "black_rot": "Black rot de la vid (Guignardia bidwellii)",
        },
        "en": {
            "downy_mildew": "downy mildew",
            "powdery_mildew": "powdery mildew",
            "black_rot": "grapevine black rot (Guignardia bidwellii)",
        },
    }
    labels = disease_labels.get(lang, disease_labels["en"])
    disease_text = ", ".join(labels.get(item, item) for item in diseases)
    if "proposal" in missing:
        return {
            "ca": "No puc relacionar aquesta resposta amb una única proposta pendent. Indiqueu la referència PF, el camp i la malaltia.",
            "es": "No puedo relacionar esta respuesta con una única propuesta pendiente. Indique la referencia PF, el campo y la enfermedad.",
            "en": "I cannot link this reply to one pending proposal. Provide the PF reference, field, and disease.",
        }.get(lang, "I cannot link this reply to one pending proposal. Provide the PF reference, field, and disease.")
    if "disease" in missing:
        return {
            "ca": f"La resposta correspon a {field_name}. Confirmeu a quina malaltia es refereix: {disease_text}.",
            "es": f"La respuesta corresponde a {field_name}. Confirme a qué enfermedad se refiere: {disease_text}.",
            "en": f"The reply concerns {field_name}. Confirm which disease it concerns: {disease_text}.",
        }.get(lang, f"The reply concerns {field_name}. Confirm which disease it concerns: {disease_text}.")
    return {
        "ca": f"He relacionat la resposta amb {field_name} i {disease_text}. Encara no s'ha desat res; confirmeu l'esborrany estructurat.",
        "es": f"He relacionado la respuesta con {field_name} y {disease_text}. Aún no se ha guardado nada; confirme el borrador estructurado.",
        "en": f"I linked the reply to {field_name} and {disease_text}. Nothing has been stored yet; confirm the structured draft.",
    }.get(lang, f"I linked the reply to {field_name} and {disease_text}. Nothing has been stored yet; confirm the structured draft.")


def operation_context_question(language, field_name, source_operation, route):
    lang = str(language or "en").lower()[:2]
    operation = localized_operation_description(
        {
            "operation_type": source_operation.get("operation_type"),
            "payload": {},
        },
        language,
    )
    day = str(source_operation.get("occurred_at") or "")[:10]
    if route == "farmer-feedback-capture":
        texts = {
            "ca": "He relacionat la resposta amb {field} i {operation} del {day}. Encara no s'ha desat res; confirmeu el resultat de la inspecció i la malaltia objectiu en l'esborrany estructurat.",
            "es": "He relacionado la respuesta con {field} y {operation} del {day}. Aún no se ha guardado nada; confirme el resultado de la inspección y la enfermedad objetivo en el borrador estructurado.",
            "en": "I linked the reply to {field} and {operation} on {day}. Nothing has been stored; confirm the scouting outcome and target disease in the structured draft.",
        }
    else:
        texts = {
            "ca": "He relacionat la resposta amb {field} i {operation} del {day}. Encara no s'ha desat res; confirmeu què vau observar i la data de l'observació.",
            "es": "He relacionado la respuesta con {field} y {operation} del {day}. Aún no se ha guardado nada; confirme qué observó y la fecha de la observación.",
            "en": "I linked the reply to {field} and {operation} on {day}. Nothing has been stored; confirm what you observed and the observation date.",
        }
    return texts.get(lang, texts["en"]).format(
        field=field_name,
        operation=operation,
        day=day,
    )


def investigation_context_question(language, field_name, options):
    lang = str(language or "en").lower()[:2]
    option_text = investigations.render_options(language, options)
    if option_text:
        texts = {
            "ca": "La resposta és sobre la comprovació que vaig fer a {field}. Encara no s'ha desat res: confirmeu quina opció trieu ({options}), o digueu que ho deixem estar.",
            "es": "La respuesta es sobre la comprobación que hice en {field}. Aún no se ha guardado nada: confirme qué opción elige ({options}), o dígame que lo dejemos.",
            "en": "The reply concerns the check I ran at {field}. Nothing has been stored: confirm which option you choose ({options}), or tell me to drop it.",
        }
    else:
        texts = {
            "ca": "La resposta és sobre la comprovació que vaig fer a {field}. Encara no s'ha desat res: confirmeu si voleu que hi continuï o que ho tanqui.",
            "es": "La respuesta es sobre la comprobación que hice en {field}. Aún no se ha guardado nada: confirme si quiere que siga o que lo cierre.",
            "en": "The reply concerns the check I ran at {field}. Nothing has been stored: confirm whether I should carry on or close it.",
        }
    return texts.get(lang, texts["en"]).format(field=field_name, options=option_text)


def mode_proposal_context(connection, params):
    raw_text = params.get("raw_text") or ""
    proposal_id = params.get("proposal_id") or extract_proposal_id(raw_text)
    proposal = proposal_by_id(connection, int(proposal_id)) if proposal_id else None
    candidates = []
    if proposal_id and proposal:
        if proposal.get("target") != "farmer":
            return {
                "status": "error",
                "error": "proposal is internal and has no farmer context",
                "proposal_id": proposal["id"],
                "written": False,
            }
        if proposal.get("status") not in {"pending", "notified", "deferred"}:
            return {
                "status": "error",
                "error": "proposal is already decided or closed",
                "proposal_id": proposal["id"],
                "proposal_status": proposal.get("status"),
                "written": False,
            }
    if not proposal and not proposal_id:
        selected_field = resolve_context_field(connection, params.get("field"), raw_text)
        rows = connection.execute(
            "SELECT * FROM proposals WHERE target='farmer' "
            "AND status IN ('pending','notified','deferred') AND ("
            "kind IN ('field_check','operation_follow_up',?) "
            "OR kind LIKE 'research:%' "
            "OR (kind LIKE 'investigation:%' AND kind NOT LIKE '%:closure')) "
            "ORDER BY priority DESC, created_at DESC LIMIT 50",
            (FIRST_SYMPTOM_KIND,),
        ).fetchall()
        candidates = []
        explicit_disease = explicit_feedback_disease(raw_text)
        for row in rows:
            item = proposal_dict(row)
            question = first_symptom_question_of(item)
            # A weekly question covers several fields and is kept under one.
            covered = (question or {}).get("fields") or [item.get("field_id")]
            if selected_field and selected_field not in covered:
                continue
            if explicit_disease:
                diseases = set(proposal_alert_diseases(item))
                source_disease = str((proposal_source_operation(item) or {}).get("disease") or "")
                if source_disease:
                    diseases.add(source_disease)
                if question and question.get("disease"):
                    diseases.add(str(question["disease"]))
                # An investigation or research proposal may not name a
                # disease at all; only a conflicting disease rules it out.
                if diseases and explicit_disease not in diseases:
                    continue
            candidates.append(item)
        # Words about spots, with nothing else said, answer the weekly question.
        weekly = [item for item in candidates if item.get("kind") == FIRST_SYMPTOM_KIND]
        if len(candidates) > 1 and len(weekly) == 1 and FIRST_SYMPTOM_REPLY_RE.search(
            normalized_lookup(raw_text)
        ):
            candidates = weekly
        candidates = candidates[:3]
        if len(candidates) == 1:
            proposal = candidates[0]
    if not proposal:
        return {
            "status": "confirmation_required",
            "mode": "proposal_context",
            "written": False,
            "missing": ["proposal", "field", "disease"],
            "candidates": [
                {
                    "proposal_id": item["id"],
                    "field": item.get("field_id"),
                    "alert_diseases": proposal_alert_diseases(item),
                }
                for item in candidates
            ],
            "confirmation_question": proposal_context_question(
                params.get("language") or "en", "", [], ["proposal"],
            ),
        }
    profile = connection.execute(
        "SELECT name, language FROM field_profiles WHERE field_id=?",
        (proposal.get("field_id"),),
    ).fetchone()
    field_name = profile["name"] if profile else proposal.get("field_id") or ""
    language = (profile["language"] if profile else None) or params.get("language") or "en"
    question = first_symptom_question_of(proposal)
    if question:
        fields = [str(item) for item in question.get("fields") or []]
        words = FIRST_SYMPTOM_TEXT.get(str(language).lower()[:2], FIRST_SYMPTOM_TEXT["en"])
        site = question.get("site") or field_name
        return {
            "status": "success",
            "mode": "proposal_context",
            "proposal_id": proposal["id"],
            "proposal_kind": proposal["kind"],
            # Several fields, separated by commas: hand this on as it is. The
            # feedback skill keeps the ones the reply names, or all of them.
            "field": ",".join(fields),
            "fields": fields,
            "field_name": site,
            "alert_diseases": [question.get("disease")],
            "disease": question.get("disease"),
            "missing": [],
            "written": False,
            "next_route": "farmer-feedback-capture",
            "confirmation_question": words["context"].format(site=site),
        }
    if str(proposal.get("kind") or "").startswith(RESEARCH_KIND_PREFIX):
        evidence = next(
            (item for item in proposal.get("evidence") or []
             if isinstance(item, dict) and item.get("research_finding_id")),
            {},
        )
        options = [
            {"id": option, "cost": "none", "params": {}}
            for option in evidence.get("options") or []
        ]
        return {
            "status": "success",
            "mode": "proposal_context",
            "proposal_id": proposal["id"],
            "proposal_kind": proposal["kind"],
            "field": proposal.get("field_id"),
            "field_name": field_name,
            "alert_diseases": [],
            "disease": None,
            "research_finding": {
                "id": evidence.get("research_finding_id"),
                "subject": evidence.get("subject"),
                "analysis": evidence.get("analysis"),
                "method": evidence.get("method"),
                "options": evidence.get("options") or [],
                "limitations": evidence.get("limitations") or [],
            },
            "missing": [],
            "written": False,
            "next_route": "proactive-field-agent",
            "next_mode": "record_decision",
            "confirmation_question": investigation_context_question(
                language, field_name, options,
            ),
        }
    if str(proposal.get("kind") or "").startswith(INVESTIGATION_KIND_PREFIX):
        record = proposal_investigation(connection, proposal)
        options = proposal_sent_options(proposal, record)
        return {
            "status": "success",
            "mode": "proposal_context",
            "proposal_id": proposal["id"],
            "proposal_kind": proposal["kind"],
            "field": proposal.get("field_id"),
            "field_name": field_name,
            "alert_diseases": [],
            "disease": None,
            "investigation": {
                "id": (record or {}).get("id"),
                "topic": (record or {}).get("topic"),
                "question": (record or {}).get("question"),
                "verdict": (record or {}).get("verdict"),
                "findings": (record or {}).get("findings"),
                "limitations": (record or {}).get("limitations"),
                "options": [option.get("id") for option in options],
                "option_texts": investigations.render_options(language, options),
            },
            "missing": [],
            "written": False,
            "next_route": "proactive-field-agent",
            "next_mode": "record_decision",
            "confirmation_question": investigation_context_question(
                language, field_name, options,
            ),
        }
    if proposal.get("kind") == "operation_follow_up":
        source_operation = proposal_source_operation(proposal) or {}
        disease = str(source_operation.get("disease") or "")
        treatment_route = (
            source_operation.get("operation_type") in TREATMENT_OPERATION_TYPES
            or bool(disease)
        )
        next_route = "farmer-feedback-capture" if treatment_route else "proactive-field-agent"
        return {
            "status": "success",
            "mode": "proposal_context",
            "proposal_id": proposal["id"],
            "proposal_kind": proposal["kind"],
            "field": proposal.get("field_id"),
            "field_name": field_name,
            "alert_diseases": [disease] if disease else [],
            "disease": disease or None,
            "source_operation": source_operation,
            "operation_type": "follow_up_observation",
            "missing": [],
            "written": False,
            "next_route": next_route,
            "next_mode": "draft_operation" if not treatment_route else None,
            "confirmation_question": operation_context_question(
                language, field_name, source_operation, next_route,
            ),
        }
    diseases = proposal_alert_diseases(proposal)
    explicit_disease = explicit_feedback_disease(raw_text)
    if explicit_disease in diseases:
        diseases = [explicit_disease]
    missing = [] if len(diseases) == 1 else ["disease"]
    return {
        "status": "success" if not missing else "confirmation_required",
        "mode": "proposal_context",
        "proposal_id": proposal["id"],
        "field": proposal.get("field_id"),
        "field_name": field_name,
        "alert_diseases": diseases,
        "disease": diseases[0] if len(diseases) == 1 else None,
        "missing": missing,
        "written": False,
        "next_route": "farmer-feedback-capture" if not missing else None,
        "confirmation_question": proposal_context_question(
            language, field_name, diseases, missing,
        ),
    }


def mode_remember(connection, params):
    required = [key for key in ("field", "predicate", "value") if params.get(key) in (None, "")]
    if required:
        return {"status": "error", "error": "missing: " + ", ".join(required)}
    confirmed = as_bool(params.get("confirmed"), False)
    source_type = "farmer_confirmed" if confirmed else "operator_provisional"
    source_ref = str(params.get("source_ref") or f"manual:{digest(params)[:16]}")
    upsert_fact(
        connection, str(params["field"]), str(params.get("subject") or "field"),
        str(params["predicate"]), params["value"], source_type, source_ref,
        confidence=1.0 if confirmed else 0.5,
        status="confirmed" if confirmed else "provisional",
    )
    return {"status": "success", "confirmed": confirmed, "source_ref": source_ref}


# Compost, manure and fertilizer: soil work, with no product catalogue and no season.
SOIL_AMENDMENT_TOKENS = (
    "fertil", "abon", "adob", "compost", "esmena", "enmienda", "fems", "estiercol", "estiércol", "manure",
)
PLANT_PROTECTION_TOKENS = (
    "spray", "tractament", "tratamiento", "fungic", "copper", "coure", "cobre",
    "sofre", "azufre", "sulfur", "sulphur",
)
APPLIED_TOKENS = ("aplicat", "aplicado", "applied")


def infer_operation_type(raw_text):
    text = str(raw_text or "").lower()
    # "Applied" does not say what was applied. With compost or manure in the
    # sentence it is soil work unless a plant-protection product is named too.
    amendment = any(token in text for token in SOIL_AMENDMENT_TOKENS)
    patterns = (
        ("treatment", PLANT_PROTECTION_TOKENS if amendment else PLANT_PROTECTION_TOKENS + APPLIED_TOKENS),
        ("inspection", ("inspect", "scout", "revisat", "revisado", "dosser net", "canopy clean")),
        ("pruning", ("prun", "poda", "esporga")),
        ("mowing", ("mow", "sega", "desbross", "desbro")),
        ("soil_work", ("till", "cultivat", "llaur", "laboreo", "subsol")),
        ("irrigation", ("irrig", "regat", "riego")),
        ("fertilization", SOIL_AMENDMENT_TOKENS),
        ("cover_crop", ("cover crop", "coberta vegetal", "cubierta vegetal", "sown", "sembr")),
        ("harvest", ("harvest", "verema", "vendimia", "collita")),
        ("planting", ("planting", "plantat", "plantado", "replant")),
        ("sensor_installation", ("sensor", "sonda", "datalogger")),
    )
    for operation, tokens in patterns:
        if any(token in text for token in tokens):
            return operation
    return ""


def normalize_operation_type(value):
    normalized = re.sub(r"[^a-z0-9]+", "_", str(value or "").strip().lower()).strip("_")
    return normalized[:80]


def operation_language(connection, field_id, fallback="en"):
    if field_id:
        row = connection.execute(
            "SELECT language FROM field_profiles WHERE field_id=?", (field_id,)
        ).fetchone()
        if row and row["language"]:
            return row["language"]
    return fallback


def resolve_operation_field(connection, requested):
    if requested:
        row = connection.execute(
            "SELECT field_id, name FROM field_profiles WHERE field_id=? OR lower(name)=lower(?)",
            (str(requested), str(requested)),
        ).fetchone()
        return dict(row) if row else None
    rows = connection.execute("SELECT field_id, name FROM field_profiles ORDER BY name").fetchall()
    return dict(rows[0]) if len(rows) == 1 else None


def operation_confirmation(language, draft, missing):
    lang = str(language or "en").lower()[:2]
    if missing:
        labels = {
            "ca": "Abans de desar l'operació, indiqueu: ",
            "es": "Antes de guardar la operación, indique: ",
            "en": "Before saving the operation, provide: ",
        }
        return labels.get(lang, labels["en"]) + ", ".join(missing) + "."
    detail = json.dumps(draft.get("details") or {}, ensure_ascii=False, sort_keys=True)
    texts = {
        "ca": "Confirmeu que és correcte abans de desar-ho",
        "es": "Confirme que es correcto antes de guardarlo",
        "en": "Confirm this is correct before it is stored",
    }
    return (
        f"{texts.get(lang, texts['en'])}: {draft['field_name']} — "
        f"{draft['operation_type']} — {draft['occurred_at']} — {detail}."
    )


def mode_operation(connection, params, force_draft=False):
    raw_text = str(params.get("raw_text") or "").strip()
    field = resolve_operation_field(connection, params.get("field"))
    operation_type = normalize_operation_type(
        params.get("operation_type") or infer_operation_type(raw_text)
    )
    occurred_at = str(params.get("occurred_at") or params.get("date") or "").strip()
    details = params.get("details") if isinstance(params.get("details"), dict) else {}
    missing = []
    if not field:
        missing.append("field")
    if not operation_type:
        missing.append("operation type")
    if not occurred_at:
        missing.append("date/time")
    draft = {
        "field_id": field.get("field_id") if field else None,
        "field_name": field.get("name") if field else str(params.get("field") or ""),
        "operation_type": operation_type,
        "occurred_at": occurred_at,
        "details": details,
        "raw_text": raw_text,
    }
    language = operation_language(
        connection, draft.get("field_id"), str(params.get("language") or "en")
    )
    if (
        operation_type in REDIRECT_OPERATION_TYPES
        or operation_type.startswith("grade_")
        or (
            operation_type in {"follow_up_observation", "operation_outcome"}
            and str(params.get("disease") or "").strip()
        )
    ):
        return {
            "status": "redirect",
            "route": "farmer-feedback-capture",
            "reason": "Treatments and disease inspections require product/catalog and disease-state validation.",
            "draft": draft,
            "missing": missing,
        }
    if operation_type and operation_type not in GENERAL_OPERATION_TYPES:
        return {
            "status": "error",
            "error": (
                "unsupported general operation type; treatments and disease outcomes "
                "must use farmer-feedback-capture"
            ),
            "draft": draft,
        }
    confirmed = as_bool(params.get("confirmed"), False) and not force_draft
    if missing or not confirmed:
        return {
            "status": "confirmation_required",
            "draft": draft,
            "missing": missing,
            "confirmation_question": operation_confirmation(language, draft, missing),
            "written": False,
        }
    try:
        parsed_date = parse_datetime(occurred_at)
        if not parsed_date and len(occurred_at) == 10:
            parsed_date = dt.datetime.fromisoformat(occurred_at).replace(tzinfo=dt.timezone.utc)
    except ValueError:
        parsed_date = None
    if not parsed_date:
        return {
            "status": "confirmation_required", "draft": draft,
            "missing": ["valid ISO date/time"],
            "confirmation_question": operation_confirmation(language, draft, ["valid ISO date/time"]),
            "written": False,
        }
    draft["occurred_at"] = parsed_date.isoformat()
    event_id = digest({"field": draft["field_id"], "operation": draft, "confirmed": True})
    connection.execute(
        """
        INSERT OR IGNORE INTO operations(
            event_id, field_id, disease_id, operation_type, occurred_at,
            payload_json, source_ref, created_at
        ) VALUES(?,?,?,?,?,?,?,?)
        """,
        (
            event_id, draft["field_id"], str(params.get("disease") or ""),
            operation_type, draft["occurred_at"],
            json_text({**draft, "confirmed": True}),
            str(params.get("source_ref") or "farmer_confirmed_general_operation"),
            iso_now(),
        ),
    )
    connection.commit()
    upsert_fact(
        connection, draft["field_id"], "field_operation", f"last_{operation_type}",
        {"occurred_at": draft["occurred_at"], "details": details},
        "farmer_confirmed", f"operation:{event_id}", confidence=1.0, status="confirmed",
    )
    return {
        "status": "success", "written": True, "event_id": event_id,
        "operation": draft,
        "supabase": "local proactive memory only; treatment/inspection events use farmer-feedback-capture for Supabase sync",
    }


def mode_self_test(connection, params):
    repo_path = params.get("repo_path") or DEFAULT_REPO
    nano_root = params.get("nano_root") or "/root/nano-os-agent"
    profiles = field_profiles(repo_path)
    states = discover_states(repo_path, profiles)
    coverage = {profile["field_id"]: {} for profile in profiles}
    for item in states:
        coverage[item["field_id"]][item["payload"].get("disease")] = item["freshness"]
    expected = {"downy_mildew", "powdery_mildew", "black_rot"}
    missing = {
        field_id: sorted(expected - set(diseases))
        for field_id, diseases in coverage.items()
        if expected - set(diseases)
    }
    stale = {
        field_id: sorted(disease for disease, freshness in diseases.items() if freshness != "current")
        for field_id, diseases in coverage.items()
        if any(freshness != "current" for freshness in diseases.values())
    }
    integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
    notify_script = Path(__file__).resolve().parents[1] / "farmer_notify" / "run.py"
    journals = [
        str(path) for path in (Path(nano_root) / "experiments.jsonl", Path("/tmp/experiments.jsonl"))
        if path.exists()
    ]
    search_credentials = load_search_credentials(repo_path, params.get("search_env"))
    search_providers = []
    if search_credentials.get("TAVILY_API_KEY"):
        search_providers.append("tavily")
    if search_credentials.get("BRAVE_SEARCH_API_KEY"):
        search_providers.append("brave")
    search_providers.append("duckduckgo_html_or_lite_fallback")
    field_db = investigations.open_field_db(repo_path)
    investigation_sources = {}
    try:
        investigation_sources = {
            "black_rot_daily_predictions": bool(
                investigations.table_columns(field_db, "black_rot_daily_predictions")
            ),
            "upper_bound_index": "potential_infection_index" in investigations.table_columns(
                field_db, "black_rot_daily_predictions"
            ),
            "peer_signals": bool(investigations.table_columns(field_db, "peer_signals")),
        }
    finally:
        if field_db is not None:
            try:
                field_db.close()
            except sqlite3.Error:
                pass
    checks = {
        "sqlite_integrity": integrity,
        "configured_fields": len(profiles),
        "farmer_notify_available": notify_script.exists(),
        "nano_experiment_journals": journals,
        "search_providers": search_providers,
        "disease_state_coverage": coverage,
        "missing_disease_states": missing,
        "stale_disease_states": stale,
        "investigation_topics": [
            investigations.TOPIC_WETNESS,
            investigations.TOPIC_PEER,
            investigations.TOPIC_CALIBRATION,
        ],
        "investigation_sources": investigation_sources,
    }
    installed = integrity == "ok" and bool(profiles) and notify_script.exists()
    operational_ready = installed and not missing and not stale
    return {
        "status": "success" if installed else "error",
        "mode": "self_test",
        "installed": installed,
        "operational_ready": operational_ready,
        "checks": checks,
        "next_action": (
            "none" if operational_ready else
            "run the deterministic three-disease cache refresh before farmer advice"
            if installed else "repair the failed installation checks"
        ),
    }


def main():
    try:
        params = read_params()
        mode = str(params.get("mode") or "tick").strip().lower().replace("-", "_")
        state_dir = params.get("state_dir") or DEFAULT_STATE_DIR
        connection = connect_db(state_dir)
        trace(state_dir, "mode_start", {"mode": mode, "field": params.get("field")})
        if mode == "init":
            result = {"status": "success", "mode": mode, "schema_version": SCHEMA_VERSION, "state_dir": state_dir}
        elif mode == "observe":
            result = mode_observe(connection, params, create=False)
        elif mode == "tick":
            result = mode_observe(connection, params, create=True)
            if as_bool(params.get("research"), False) and result.get("research_request"):
                result["research"] = mode_research(connection, params)
            if as_bool(params.get("notify"), False):
                proposal = next_proposal(connection, params.get("field"), only_unnotified=True)
                result["notification"] = notify_proposal(
                    connection, proposal, state_dir,
                    threshold=int(
                        params.get("notify_threshold")
                        or DEFAULT_NOTIFICATION_THRESHOLD
                    ),
                    repo_path=params.get("repo_path"),
                    params=params,
                )
        elif mode == "season":
            result = {
                "status": "success", "mode": mode,
                **growing_season(
                    params, field_profiles(params.get("repo_path") or DEFAULT_REPO),
                    lead_days=int(params.get("lead_days") or 0),
                ),
            }
        elif mode == "investigate":
            result = mode_investigate(connection, params)
        elif mode == "investigations":
            result = {
                "status": "success", "mode": mode,
                "investigations": investigations.list_investigations(
                    connection, params.get("field"), params.get("topic"),
                    int(params.get("limit") or 20),
                ),
            }
        elif mode == "status":
            result = {"status": "success", "mode": mode, **compact_status(connection, params.get("field"))}
        elif mode == "next_proposal":
            result = {
                "status": "success", "mode": mode,
                "proposal": next_proposal(
                    connection, params.get("field"),
                    as_bool(params.get("include_system"), False),
                    only_notified=as_bool(params.get("only_notified"), False),
                ),
            }
        elif mode == "next_research":
            result = {"status": "success", "mode": mode, "research_request": pending_research(connection, params.get("field"))}
        elif mode == "research":
            result = mode_research(connection, params)
        elif mode == "ingest_research":
            result = mode_ingest_research(connection, params)
        elif mode == "record_decision":
            result = mode_decision(connection, params)
        elif mode == "proposal_context":
            result = mode_proposal_context(connection, params)
        elif mode == "remember":
            result = mode_remember(connection, params)
        elif mode == "draft_operation":
            configured = field_profiles(params.get("repo_path") or DEFAULT_REPO)
            save_profiles(connection, configured)
            profile_facts(connection, configured)
            result = mode_operation(connection, params, force_draft=True)
        elif mode == "record_operation":
            configured = field_profiles(params.get("repo_path") or DEFAULT_REPO)
            save_profiles(connection, configured)
            profile_facts(connection, configured)
            result = mode_operation(connection, params, force_draft=False)
        elif mode == "self_test":
            result = mode_self_test(connection, params)
        elif mode == "notify":
            proposal = proposal_by_id(connection, int(params["proposal_id"])) if params.get("proposal_id") else next_proposal(connection, params.get("field"), only_unnotified=True)
            result = notify_proposal(
                connection,
                proposal,
                state_dir,
                int(
                    params.get("notify_threshold")
                    or DEFAULT_NOTIFICATION_THRESHOLD
                ),
                repo_path=params.get("repo_path"),
                params=params,
            )
        else:
            result = {"status": "error", "error": f"unsupported mode: {mode}"}
        trace(state_dir, "mode_complete", {"mode": mode, "status": result.get("status")})
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result.get("status") in {
            "success", "skipped", "confirmation_required", "redirect",
        } else 1
    except Exception as exc:
        try:
            trace(locals().get("state_dir", DEFAULT_STATE_DIR), "mode_error", {"error": str(exc)})
        except Exception:
            pass
        print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    sys.exit(main())
