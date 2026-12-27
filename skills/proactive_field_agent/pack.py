#!/usr/bin/env python3
"""Vineyard research pack for the nora research agent.

This file contains no analysis code. Every vineyard question is expressed as
parameters for the engine's domain-neutral analyses. Disease response, climate
exposure, fruit-composition observations and field operations are ordinary
numeric or event series; the engine discovers candidate relationships rather
than receiving a fixed list of agronomic correlations.

Domain-specific *language* stays in `proactive_field_agent`, which remains the
adapter that talks to the farmer. The pack only makes the questions visible to
the general engine so the board can research them during idle time.

The pack registers nothing when the private Goidanich checkout is absent, so a
board without the vineyard app simply has one fewer domain.
"""

import json
import os
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

# Mirrors black_rot.INFECTION_THRESHOLD and WETNESS_RH_THRESHOLD in Goidanich.
BLACK_ROT_INFECTION_THRESHOLD = 85.0
WETNESS_RH_THRESHOLD = 95.0

DEFAULT_REPO = "/root/.picoclaw/workspace/goidanich"
DEFAULT_STATE_DIR = "/root/.picoclaw/workspace/proactive_field"


def _reject_json_constant(token):
    raise ValueError(f"non-finite JSON constant: {token}")


def repo_path(context):
    incoming = (context or {}).get("params_in") or {}
    return str(incoming.get("repo_path") or os.environ.get("GOIDANICH_REPO") or DEFAULT_REPO)


def state_dir(context):
    incoming = (context or {}).get("params_in") or {}
    return str(incoming.get("state_dir") or DEFAULT_STATE_DIR)


def configured_records(repo):
    """Use the same parsed field records for discovery and coordinates."""
    path = Path(repo) / "agent_config.yaml"
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return []
    try:  # the test and desktop configurations are JSON-compatible
        parsed = json.loads(text, parse_constant=_reject_json_constant)
        if isinstance(parsed, dict):
            return parsed.get("fields") or []
    except ValueError:
        pass
    try:
        import yaml
        parsed = yaml.safe_load(text) or {}
        if isinstance(parsed, dict):
            return parsed.get("fields") or []
    except Exception:
        pass
    fields = []
    for match in re.finditer(r"^\s*-\s+id:\s*(.+)$", text, flags=re.MULTILINE):
        identifier = match.group(1).strip().strip("'\"")
        if identifier:
            fields.append({"id": identifier, "name": identifier})
    return fields


def configured_fields(repo):
    return [
        {
            "id": str(item["id"]),
            "name": str(item.get("name") or item["id"]),
            "variety": str(item.get("variety") or (item.get("metadata") or {}).get("variety") or ""),
            "metadata": item.get("metadata") if isinstance(item.get("metadata"), dict) else {},
        }
        for item in configured_records(repo) if isinstance(item, dict) and item.get("id")
    ]


def field_season_window(record):
    """The field's own season dates and months, matching season_gate defaults."""
    record = record if isinstance(record, dict) else {}
    metadata = record.get("metadata") if isinstance(record.get("metadata"), dict) else {}
    start = str(
        metadata.get("leaf_10cm_mm_dd")
        or metadata.get("season_start_mm_dd")
        or record.get("leaf_10cm_mm_dd")
        or "04-01"
    )
    end = str(
        metadata.get("season_end_mm_dd")
        or record.get("season_end_mm_dd")
        or "09-30"
    )
    match_start = re.fullmatch(r"(\d{2})-(\d{2})", start)
    match_end = re.fullmatch(r"(\d{2})-(\d{2})", end)
    if not match_start:
        start = "04-01"
        match_start = re.fullmatch(r"(\d{2})-(\d{2})", start)
    if not match_end:
        end = "09-30"
        match_end = re.fullmatch(r"(\d{2})-(\d{2})", end)
    start_month = int(match_start.group(1))
    end_month = int(match_end.group(1))
    if start_month <= end_month:
        months = list(range(start_month, end_month + 1))
    else:
        months = list(range(start_month, 13)) + list(range(1, end_month + 1))
    return start, start_month, months


def black_rot_source(repo, field_id, columns, label=None):
    return {
        "kind": "sqlite",
        "path": str(Path(repo) / "goidanich.db"),
        "table": "black_rot_daily_predictions",
        "columns": columns,
        "time_column": "day",
        "where": "field_id = ?",
        "where_values": [field_id],
        "label": label or f"black_rot_daily_predictions[{field_id}]",
        "limit": 2000,
    }


def field_coordinates(repo, field_id):
    """Coordinates from JSON or the YAML used by deployed boards."""
    for item in configured_records(repo):
        if isinstance(item, dict) and str(item.get("id")) == field_id:
            coordinates = item.get("coordinates") or {}
            latitude = coordinates.get("latitude")
            longitude = coordinates.get("longitude")
            if latitude is not None and longitude is not None:
                return [latitude, longitude]
    return None


def declare_questions(context):
    """The questions this domain always wants answered, one set per field."""
    repo = repo_path(context)
    database = Path(repo) / "goidanich.db"
    if not database.exists():
        return []
    questions = []
    for field in configured_fields(repo):
        field_id = field["id"]
        # Do the neighbours see black rot that this field's model does not?
        coordinates = field_coordinates(repo, field_id)
        if coordinates:
            questions.append({
                "subject": f"vineyard:{field_id}",
                "claim": (
                    f"neighbouring boards report confirmed disease near {field['name']} "
                    "while the local model stays below its alert threshold"
                ),
                "analysis": "neighbour_reports",
                "priority": 65,
                "params": {
                    "events": {
                        "kind": "sqlite",
                        "path": str(Path(repo) / "goidanich.db"),
                        "table": "peer_signals",
                        "columns": ["peer_id", "signal_type", "value", "metadata", "disease_id"],
                        "time_column": "timestamp",
                        "label": "peer board reports",
                        "limit": 400,
                    },
                    "origin": coordinates,
                    "time_key": "timestamp",
                    "label_key": "signal_type",
                    "accepted_labels": ["contagion", "disease"],
                    "metadata_key": "metadata",
                    "reporter_key": "peer_id",
                    "local_source": black_rot_source(repo, field_id, ["infection_index"]),
                    "local_key": "infection_index",
                    "alert_threshold": BLACK_ROT_INFECTION_THRESHOLD,
                    "local_radius_km": 5.0,
                    "regional_radius_km": 15.0,
                    "window_days": 14,
                    "open_question": (
                        "whether the confirmed regional signal is already present in this parcel"
                    ),
                },
            })
        # Whether this season is unlike earlier ones is studied month by month
        # and season to date on the history dataset (study_questions below),
        # which holds earlier seasons of the same station and models.
        # Can the forecast that drives the risk projection be trusted lately?
        questions.append({
            "subject": f"vineyard:{field_id}",
            "claim": (
                f"the weather forecast for {field['name']} has been drifting away from "
                "what the station later measured"
            ),
            "analysis": "source_disagreement",
            "priority": 50,
            "params": {
                "primary": {
                    "kind": "sqlite",
                    "path": str(Path(repo) / "goidanich.db"),
                    "table": "weather_forecast_daily",
                    "columns": ["temp"],
                    "time_column": "day",
                    "where": "field_id = ?",
                    "where_values": [field_id],
                    "label": "forecast temperature",
                    "limit": 2000,
                },
                "reference": black_rot_source(
                    repo, field_id, ["temp"], label="observed station temperature",
                ),
                "key": "temp",
                "time_key": "day",
                "unit": "°C",
                "tolerance": 2.0,
                "disagreement_share_limit": 0.3,
                "min_interval_seconds": 7 * 24 * 3600,
                "open_question": (
                    "whether the forecast source still reflects this station"
                ),
                "options": [
                    {"id": "deeper_analysis", "cost": "none", "params": {}},
                ],
            },
        })
        questions.append({
            "subject": f"vineyard:{field_id}",
            "claim": (
                "the unmeasured canopy-wetness assumption changes a black-rot decision "
                f"in {field['name']}"
            ),
            "analysis": "threshold_materiality",
            "priority": 60,
            "params": {
                "min_interval_seconds": 6 * 3600,
                "source": black_rot_source(repo, field_id, [
                    "infection_index", "potential_infection_index", "measured_wet_hours",
                ]),
                "lower_key": "infection_index",
                "upper_key": "potential_infection_index",
                "threshold": BLACK_ROT_INFECTION_THRESHOLD,
                "time_key": "day",
                "resolved_key": "measured_wet_hours",
                "coverage_tolerance": 2,
                "open_question": (
                    "whether near-saturation hours actually wet the canopy in this field"
                ),
                "options": [
                    {"id": "observe_at_next_event", "cost": "none", "params": {}},
                ],
            },
        })
        questions.append({
            "subject": f"vineyard:{field_id}",
            "claim": (
                f"the {WETNESS_RH_THRESHOLD:g}% humidity criterion is unreachable at the "
                f"station serving {field['name']}"
            ),
            "analysis": "ceiling_saturation",
            "priority": 55,
            "params": {
                "source": black_rot_source(repo, field_id, ["max_humi"]),
                "key": "max_humi",
                "criterion": WETNESS_RH_THRESHOLD,
                "time_key": "day",
                "open_question": (
                    "whether the wetness criterion is reachable at this station at all"
                ),
                "options": [
                    {"id": "compare_second_source", "cost": "none", "params": {}},
                ],
            },
        })
    questions.extend(study_questions(context))
    return questions


# ---------------------------------------------------------------------------
# Season studies over the history dataset
# ---------------------------------------------------------------------------

HISTORY_DB_NAME = "season_history.db"
STUDY_INTERVAL_SECONDS = 20 * 3600

# Disease indices recomputed for every season and site, each with the model
# inputs a comparison may test as the cause of a difference. Every model here
# is stateful (an index builds up over days or hours), so a cause is read from
# a replay: goidanich recomputes one side with one input taken from the other
# (``replay``), and the engine measures how much of the gap that closes. The
# daily ``condition`` only supplies the day counts a person can check.
DISEASE_STUDIES = (
    {
        "study": "powdery_mildew", "key": "powdery_risk", "operational_table":
        "powdery_daily_predictions", "operational_key": "powdery_risk",
        "threshold": 70.0, "label": "powdery mildew high-risk days",
        "drivers": (
            {"name": "favourable_hours", "table": "daily_model_history",
             "key": "powdery_favourable_hours", "condition": {"op": ">=", "value": 6},
             "direction": "raises", "unit": "h", "replay": True,
             "label": "days with 6 or more consecutive hours at 21-29 C"},
            {"name": "hot_stress", "table": "daily_model_history",
             "key": "powdery_hot_stress", "condition": {"op": ">=", "value": 1},
             "direction": "lowers", "replay": True, "label": "days reaching 35 C"},
            {"name": "ascospore", "table": "daily_model_history",
             "key": "powdery_ascospore_risk", "condition": {"op": ">=", "value": 70},
             "direction": "raises", "replay": True,
             "label": "days with an ascospore wetness index of 70 or more"},
            {"name": "max_temperature", "table": "daily_weather_history",
             "key": "temp_max_c", "unit": "C", "label": "daily maximum temperature"},
        ),
        "known_events": (
            {"name": "treatment", "label": "recorded treatments", "table": "farmer_feedback",
             "time_column": "timestamp", "where": "field_id = ? AND feedback_type = ?",
             "values": ("treatment",), "lookback_days": 14},
        ),
    },
    {
        "study": "black_rot", "key": "black_rot_index", "operational_table":
        "black_rot_daily_predictions", "operational_key": "infection_index",
        "threshold": BLACK_ROT_INFECTION_THRESHOLD, "label": "black rot infection days",
        "drivers": (
            {"name": "moisture", "table": "daily_model_history",
             "key": "black_rot_wet_hours", "condition": {"op": ">=", "value": 10},
             "direction": "raises", "unit": "h", "replay": True,
             "label": "days with 10 or more wet hours"},
            {"name": "temperature", "table": "daily_weather_history",
             "key": "temp_mean_c", "unit": "C", "replay": True, "label": "hourly temperature"},
        ),
        "known_events": (
            {"name": "leaf_wetness_confirmation", "label": "confirmed leaf-wetness observations",
             "table": "leaf_wetness_observations", "time_column": "observed_at",
             "where": "field_id = ? AND source = ?", "values": ("farmer_confirmed",),
             "lookback_days": 3},
        ),
    },
    {
        "study": "downy_mildew", "key": "rossi_risk", "operational_table":
        "rossi_daily_predictions", "operational_key": "rossi_risk",
        "threshold": 70.0, "label": "downy mildew infection days",
        "drivers": (
            {"name": "moisture", "table": "daily_weather_history", "key": "rain_mm",
             "condition": {"op": ">=", "value": 2}, "direction": "raises", "unit": "mm",
             "replay": True, "label": "days with 2 mm of rain or more"},
            {"name": "temperature", "table": "daily_weather_history",
             "key": "temp_mean_c", "unit": "C", "replay": True, "label": "hourly temperature"},
        ),
        "known_events": (),
    },
)
WEATHER_STUDIES = (
    {"study": "rain", "key": "rain_mm", "measure": "sum", "unit": "mm", "label": "rainfall"},
    {"study": "wet_hours", "key": "wet_hours", "measure": "sum", "unit": "h",
     "label": "wet hours (rain or humidity of 90% or more)"},
    {"study": "heat_days", "key": "temp_max_c", "measure": "days_at_or_above",
     "threshold": 30.0, "unit": "days", "label": "days reaching 30 C"},
    {"study": "mean_temperature", "key": "temp_mean_c", "measure": "mean", "unit": "C",
     "label": "mean temperature"},
)


def history_database(repo):
    return Path(repo) / HISTORY_DB_NAME


def history_entities(repo):
    """Fields and comparison stations the history dataset currently holds."""
    database = history_database(repo)
    if not database.exists():
        return []
    try:
        with sqlite3.connect(
            f"file:{database}?mode=ro", uri=True, timeout=15.0,
        ) as connection:
            connection.execute("PRAGMA busy_timeout=15000")
            connection.row_factory = sqlite3.Row
            rows = connection.execute(
                "SELECT entity_id, kind, label, station, station_name, group_key, distance_km "
                "FROM history_entities ORDER BY kind DESC, entity_id"
            ).fetchall()
    except sqlite3.Error:
        return []
    return [dict(row) for row in rows]


def replay_source(repo, comparison, base_group, donor_group, study, driver):
    """The base of a comparison recomputed with one condition of the donor."""
    return {
        "kind": "sqlite", "path": str(history_database(repo)),
        "table": "daily_counterfactual_history", "columns": ["value"], "time_column": "day",
        "where": (
            "comparison = ? AND base_group = ? AND donor_group = ? "
            "AND study = ? AND driver = ?"
        ),
        "where_values": [comparison, base_group, donor_group, study, driver],
        "label": f"{study} replayed with the other side's {driver}", "limit": 2000,
        "provenance": "modelled",
    }


def history_source(repo, table, key, entity_id=None, station=None, label=None):
    where, value = ("entity_id = ?", entity_id) if table == "daily_model_history" else (
        "station = ?", station
    )
    return {
        "kind": "sqlite", "path": str(history_database(repo)), "table": table,
        "columns": [key], "time_column": "day", "where": where, "where_values": [value],
        # Seasonal anomaly detection compares up to eight earlier seasons of
        # daily values; a 2,000-row cap truncated the oldest seasons and made
        # the finding unreachable. `None` asks the reader for the full series.
        "label": label or f"{table}.{key}", "limit": None,
        "provenance": "modelled" if table == "daily_model_history" else "observed",
    }


def study_questions(context):
    """Monthly studies, site and season comparisons, and record checks.

    One set per group of fields that share a station: identical inputs give
    identical indices, so five fields on one station are one study, reported
    for all five. A comparison station is a public station run through this
    board's own models, never another board's data.
    """
    repo = repo_path(context)
    entities = history_entities(repo)
    if not entities:
        return []
    fields = {item["id"]: item for item in configured_fields(repo)}
    records = {
        str(item["id"]): item
        for item in configured_records(repo)
        if isinstance(item, dict) and item.get("id")
    }
    groups = {}
    for entity in entities:
        if entity["kind"] == "field" and entity["entity_id"] in fields:
            groups.setdefault(entity["group_key"], []).append(entity)
    stations = [entity for entity in entities if entity["kind"] == "comparison_station"]
    main_db = str(Path(repo) / "goidanich.db")
    base = {"recurring": True, "min_interval_seconds": STUDY_INTERVAL_SECONDS}
    questions = []
    for members in groups.values():
        anchor = members[0]
        subject = f"vineyard:{anchor['entity_id']}"
        site = f"{fields[anchor['entity_id']]['name']} ({anchor['station']})"
        member_ids = [member["entity_id"] for member in members]
        metadata = {"entities": member_ids, "station": anchor["station"]}
        season_start, season_start_month, season_months = field_season_window(
            records.get(anchor["entity_id"]) or fields.get(anchor["entity_id"]),
        )
        for study in DISEASE_STUDIES:
            for entity in [anchor] + stations:
                own = entity is anchor
                questions.append({
                    "subject": subject,
                    "claim": (
                        f"{study['label']} this month at "
                        f"{site if own else entity['label']} compared with earlier periods"
                    ),
                    "analysis": "period_comparison",
                    "priority": 44 if own else 38,
                    "params": dict(base, **metadata, **{
                        "study": study["study"], "entity": entity["entity_id"],
                        "entity_label": site if own else entity["label"],
                        "source": history_source(
                            repo, "daily_model_history", study["key"],
                            entity_id=entity["entity_id"], label=study["label"],
                        ),
                        "key": study["key"], "measure": "days_at_or_above",
                        "threshold": study["threshold"], "label": study["label"],
                        "unit": "days", "evidence_kind": "modelled",
                        "season_start_month": season_start_month,
                    }),
                })
            # Site against site over the season and month by month (opposite
            # months cancel in a season total), same models on public weather.
            for station in stations:
                questions.append({
                    "subject": subject,
                    "claim": f"{study['label']} differ between {site} and {station['label']}",
                    "analysis": "explain_difference",
                    "priority": 55,
                    "params": dict(base, **metadata, **{
                        "study": study["study"], "comparison": "sites",
                        "evidence_kind": "modelled",
                        "outcome": {"key": study["key"], "threshold": study["threshold"],
                                    "label": study["label"]},
                        "drivers": [driver_spec(driver) for driver in study["drivers"]],
                        "coverage": {"key": "hours", "min": 20, "mode": "column"},
                        "breakdown": "month",
                        "sides": [
                            study_side(repo, study, anchor, site, f"season_to_date:{season_start}"),
                            study_side(
                                repo, study, station, station["label"],
                                f"season_to_date:{season_start}",
                                replay=("sites", station["group_key"], anchor["group_key"]),
                            ),
                        ],
                        "options": [{"id": "observe_in_vineyard", "cost": "none", "params": {}}],
                    }),
                })
            # This season against the same span of the last one, month by month.
            questions.append({
                "subject": subject,
                "claim": f"{study['label']} this season at {site} differ from last season",
                "analysis": "explain_difference",
                "priority": 50,
                "params": dict(base, **metadata, **{
                    "study": study["study"], "comparison": "seasons",
                    "evidence_kind": "modelled",
                    "outcome": {"key": study["key"], "threshold": study["threshold"],
                                "label": study["label"]},
                    "drivers": [driver_spec(driver) for driver in study["drivers"]],
                    "coverage": {"key": "hours", "min": 20, "mode": "column"},
                    "breakdown": "month",
                    "sides": [
                        study_side(repo, study, anchor, site, f"season_to_date:{season_start}"),
                        study_side(
                            repo, study, anchor, site, f"season_to_date:{season_start}",
                            shift_years=-1,
                            replay=("seasons", anchor["group_key"], anchor["group_key"]),
                        ),
                    ],
                    "options": [{"id": "observe_in_vineyard", "cost": "none", "params": {}}],
                }),
            })
            # What the board reported against the same model on the complete
            # public record: catches a board computing from an incomplete record.
            questions.append({
                "subject": subject,
                "claim": (
                    f"the board's record of {study['label']} at {site} differs from a "
                    "recomputation with the complete public weather record"
                ),
                "analysis": "explain_difference",
                "priority": 62,
                "params": dict(base, **metadata, **{
                    "study": study["study"], "comparison": "record_vs_archive",
                    "evidence_kind": "modelled",
                    "outcome": {"key": study["key"], "threshold": study["threshold"],
                                "label": study["label"]},
                    "drivers": [],
                    "coverage": {"min": 20},
                    # The recomputation is weather alone. What the grower told
                    # the board (a treatment resets the powdery index) belongs
                    # to the board's record only and is no fault in it.
                    "known_events": [
                        {
                            "name": event["name"], "label": event["label"],
                            "lookback_days": event["lookback_days"],
                            "source": {
                                "kind": "sqlite", "path": main_db, "table": event["table"],
                                "columns": [event["time_column"]],
                                "time_column": event["time_column"],
                                "where": event["where"],
                                "where_values": [anchor["entity_id"], *event["values"]],
                                "label": event["label"], "limit": 400,
                            },
                        }
                        for event in study["known_events"]
                    ],
                    "sides": [
                        {
                            "name": "board_record", "label": "board record",
                            "window": "current_month",
                            "outcome": {
                                "kind": "sqlite", "path": main_db,
                                "table": study["operational_table"],
                                "columns": [study["operational_key"]], "time_column": "day",
                                "where": "field_id = ?", "where_values": [anchor["entity_id"]],
                                "label": study["operational_table"], "limit": 400,
                                "provenance": "modelled",
                            },
                            "outcome_key": study["operational_key"],
                            "coverage": {"mode": "readings", "source": station_readings(
                                main_db, anchor["station"])},
                        },
                        {
                            "name": "public_record", "label": "complete public record",
                            "window": "current_month",
                            "outcome": history_source(
                                repo, "daily_model_history", study["key"],
                                entity_id=anchor["entity_id"],
                            ),
                            "coverage": {"mode": "column", "key": "hours", "source": history_source(
                                repo, "daily_weather_history", "hours", station=anchor["station"],
                            )},
                        },
                    ],
                    "min_difference_days": 3,
                    "option_causes": ["incomplete_record"],
                    "options": [{"id": "observe_in_vineyard", "cost": "none", "params": {}}],
                }),
            })
        for study in WEATHER_STUDIES:
            for window, span in (("month", "this month"), (f"season_to_date:{season_start}",
                                                           "this season so far")):
                questions.append({
                    "subject": subject,
                    "claim": f"{study['label']} {span} at {site} compared with earlier periods",
                    "analysis": "period_comparison",
                    "priority": 40 if window == "month" else 36,
                    "params": dict(base, **metadata, **{
                        "study": study["study"], "entity": anchor["entity_id"],
                        "entity_label": site, "window": window,
                        "source": history_source(
                            repo, "daily_weather_history", study["key"],
                            station=anchor["station"], label=study["label"],
                        ),
                        "key": study["key"], "measure": study["measure"],
                        "threshold": study.get("threshold"), "label": study["label"],
                        "unit": study["unit"], "evidence_kind": "observed",
                        "daily_statistic": "max",
                    }),
                })
        for study in DISEASE_STUDIES:
            questions.append({
                "subject": subject,
                "claim": f"{study['label']} this season so far at {site} compared with earlier seasons",
                "analysis": "period_comparison",
                "priority": 36,
                "params": dict(base, **metadata, **{
                    "study": study["study"], "entity": anchor["entity_id"],
                    "entity_label": site, "window": f"season_to_date:{season_start}",
                    "source": history_source(
                        repo, "daily_model_history", study["key"],
                        entity_id=anchor["entity_id"], label=study["label"],
                    ),
                    "key": study["key"], "measure": "days_at_or_above",
                    "threshold": study["threshold"], "label": study["label"],
                    "unit": "days", "evidence_kind": "modelled",
                }),
            })
        questions.append({
            "subject": subject,
            "claim": f"the stored weather for {site} is missing hours of the day",
            "analysis": "daily_completeness",
            "priority": 60,
            "params": dict(base, **metadata, **{
                "study": "weather_record",
                "source": station_readings(main_db, anchor["station"]),
                "label": f"station {anchor['station']} temperature readings",
                "window_days": 45, "min_hours": 20, "exclude_recent_days": 2,
                "season_months": season_months,
            }),
        })
    return questions


def driver_spec(driver):
    """A driver as the engine sees it; its sources are resolved per side."""
    return {key: value for key, value in driver.items() if key not in {"table", "replay"}}


def station_readings(database, station):
    return {
        "kind": "sqlite", "path": str(database), "table": "meteo_raw",
        "columns": ["valor_lectura"], "time_column": "data_lectura",
        "where": "codi_estacio = ? AND codi_variable = ?",
        "where_values": [station, 32], "label": f"station {station} readings",
        "limit": 4000, "provenance": "observed",
    }


def study_side(repo, study, entity, label, window, shift_years=0, replay=None):
    """One side of a comparison: its outcome, daily conditions and record.

    ``replay`` is ``(comparison, base_group, donor_group)`` for the side that
    goidanich recomputes with the other side's conditions.
    """
    drivers = {}
    for driver in study["drivers"]:
        drivers[driver["name"]] = history_source(
            repo, driver["table"], driver["key"],
            entity_id=entity["entity_id"], station=entity["station"],
        )
    side = {
        "name": f"{entity['entity_id']}@previous_year" if shift_years else entity["entity_id"],
        "label": label,
        "window": window,
        "outcome": history_source(
            repo, "daily_model_history", study["key"], entity_id=entity["entity_id"],
        ),
        "drivers": drivers,
        "coverage": history_source(repo, "daily_weather_history", "hours", station=entity["station"]),
    }
    if shift_years:
        side["shift_years"] = int(shift_years)
    if replay:
        names = ["self", "all"] + [
            driver["name"] for driver in study["drivers"] if driver.get("replay")
        ]
        side["counterfactuals"] = {
            name: replay_source(repo, *replay, study["study"], name) for name in names
        }
    return side


def calibration_sources(context):
    """Where the engine finds this domain's alerts and confirmed outcomes."""
    state = Path(state_dir(context))
    database = state / "proactive_field.db"
    if not database.exists():
        return {}
    repo = repo_path(context)
    sources = {}
    for field in configured_fields(repo):
        sources[f"vineyard:{field['id']}"] = {
            "alerts": {
                "kind": "sqlite", "path": str(database), "table": "proposals",
                "columns": ["notified_at", "kind"], "time_column": "notified_at",
                "where": "field_id = ? AND kind = 'field_check'",
                "where_values": [field["id"]],
                "label": "proactive field alerts",
            },
            "outcomes": {
                "kind": "sqlite", "path": str(database), "table": "operations",
                "columns": ["occurred_at", "operation_type"], "time_column": "occurred_at",
                "where": "field_id = ?", "where_values": [field["id"]],
                "label": "confirmed farmer outcomes",
            },
            "time_key": "notified_at",
            "outcome_time_key": "occurred_at",
            "outcome_key": "operation_type",
            "positive_labels": [
                "detected_black_rot", "detected_mildew",
                "grade_1", "grade_2", "grade_3", "grade_4",
            ],
            "negative_labels": ["clean_inspection", "false_alarm"],
            "min_labels": 4,
            "open_question": "how many alerts this field should produce",
            "options": [
                {"id": "raise_alert_threshold", "cost": "none", "params": {}},
                {"id": "keep_alert_threshold", "cost": "none", "params": {}},
            ],
        }
    return sources


# Where each application table's numbers come from. Discovery pairs only
# observations: a model output tested against its own inputs, or against the
# same model on another line, rediscovers the model's equations and reports
# them as findings (rho 1.0 between two partitions of one index).
OBSERVED_TABLES = ("meteo_raw", "farmer_feedback", "leaf_wetness_observations", "peer_signals")
MODELLED_TABLES = (
    "black_rot_daily_predictions", "black_rot_infection_events", "disease_daily_predictions",
    "goidanich_daily", "goidanich_daily_predictions", "goidanich_line_predictions",
    "goidanich_results", "powdery_daily_predictions", "powdery_pmi_predictions",
    "rossi_daily_predictions", "rossi_hourly_predictions",
)
FORECAST_TABLES = (
    "black_rot_forecast_predictions", "goidanich_forecast_alerts",
    "goidanich_forecast_line_projections", "model_forecast_projections",
    "weather_forecast_daily", "weather_forecast_hourly",
)
# Configuration, synchronisation state, catalogues and the board's notes about
# its own work (which weather was fetched or re-checked) are not measurements.
NON_MEASUREMENT_TABLES = (
    "season_climate_metrics", "sync_state", "product_catalog", "topology",
    "federated_messages", "peer_model_deltas", "weather_fetch_attempts",
    "weather_validation",
)
# Discovery reads the tables classified above and no other. A table a later
# version adds is bookkeeping until it is listed here: paired with the weather,
# "days re-checked" was reported as something the weather precedes.
MEASUREMENT_TABLES = OBSERVED_TABLES + MODELLED_TABLES + FORECAST_TABLES


def table_metadata():
    metadata = {}
    for tables, provenance in (
        (OBSERVED_TABLES, "observed"), (MODELLED_TABLES, "modelled"),
        (FORECAST_TABLES, "forecast"),
    ):
        for table in tables:
            metadata[table] = {"provenance": provenance}
    # Station weather is long-format (station x variable x reading) and is a
    # cause, never an outcome; the grower's observations are outcomes.
    metadata["meteo_raw"].update({
        "role": "driver", "time_column": "data_lectura",
        "entity_columns": ["codi_estacio", "codi_variable"],
        "metric_columns": ["valor_lectura"],
    })
    for table in ("farmer_feedback", "leaf_wetness_observations", "peer_signals"):
        metadata[table]["role"] = "response"
    return metadata


def catalog_sources(context):
    """Expose the remaining application tables through generic discovery."""
    repo = repo_path(context)
    database = Path(repo) / "goidanich.db"
    if not database.exists():
        return []
    return [{
        "kind": "sqlite_catalog",
        "path": str(database),
        "sample_rows": 200,
        "read_limit": 5000,
        "max_tables": 40,
        "max_series": 240,
        "max_categories": 32,
        "max_partitions_per_table": 128,
        "include_tables": list(MEASUREMENT_TABLES),
        "exclude_tables": list(NON_MEASUREMENT_TABLES),
        "table_metadata": table_metadata(),
    }]


def climate_series(context):
    """Expose each discovered field/metric channel without prescribing a hypothesis.

    The climate table is an EAV relation. Generic table sampling cannot
    guarantee that every metric survives a board-wide series budget, so this
    adapter expands only its observed dimensions. Weather is marked as an
    environmental driver so identical station channels are not tested against
    one another; time lag and the relationship to disease, fruit or operations
    remain for the research engine to discover.
    """
    repo = repo_path(context)
    database = Path(repo) / "goidanich.db"
    if not database.exists():
        return []
    try:
        with sqlite3.connect(database, timeout=15.0) as connection:
            connection.execute("PRAGMA busy_timeout=15000")
            rows = connection.execute(
                """
                SELECT DISTINCT field_id, metric
                FROM season_climate_metrics
                WHERE metric LIKE 'weather.%'
                ORDER BY field_id, metric
                """
            ).fetchall()
    except (OSError, sqlite3.Error):
        return []
    field_names = {item["id"]: item["name"] for item in configured_fields(repo)}
    series = []
    for field_id, metric in rows:
        field_id = str(field_id)
        metric = str(metric)
        label = f"{metric} for {field_names.get(field_id, field_id)}"
        series.append({
            "name": f"vineyard-climate:{field_id}:{metric}",
            "role": "driver",
            "subject": f"vineyard:{field_id}",
            "source": {
                "kind": "sqlite", "path": str(database),
                "table": "season_climate_metrics", "columns": ["value"],
                "time_column": "observed_at",
                "where": "field_id = ? AND metric = ?",
                "where_values": [field_id, metric],
                "label": label, "limit": 5000,
            },
            "key": "value", "time_key": "observed_at",
            "statistic": "mean", "label": label,
            "discover_time_windows": False,
        })
    return series


def evidence_paths(context):
    """Files whose mtime tells the engine whether anything here is new."""
    repo = Path(repo_path(context))
    state = Path(state_dir(context))
    return [
        str(path) for path in (
            repo / "goidanich.db",
            repo / HISTORY_DB_NAME,
            repo / "agent_config.yaml",
            state / "proactive_field.db",
        )
    ]


PACK = {
    "name": "vineyard_guard",
    "description": (
        "Grapevine field evidence: disease-model response, climate and solar exposure, "
        "fruit-quality observations, operations, phenology, and alert performance."
    ),
    "series": climate_series,
    "questions": declare_questions,
    "catalog_sources": catalog_sources,
    "calibration_sources": calibration_sources,
    "evidence_paths": evidence_paths,
    "journal_dirs": ["/tmp/monitors/vineyard"],
}
