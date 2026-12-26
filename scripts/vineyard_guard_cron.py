#!/usr/bin/env python3
"""Deterministic Vineyard Guard cron runner for PicoClaw command jobs."""

import argparse
import datetime as dt
import json
import os
import re
import subprocess
import sys


REPO = "/root/.picoclaw/workspace/goidanich"
SKILLS = "/root/.picoclaw/workspace/skills"
# Disease warnings read a seven-day forecast, so they resume a week before the
# first field's season opens.
# The local hours in which the website's messages may reach the grower.
SITE_MESSAGE_HOURS = ("08:00", "21:00")


def run_json(command, payload=None, env=None, timeout=1200, cwd=None):
    try:
        proc = subprocess.run(
            command,
            input=json.dumps(payload or {}).encode("utf-8") if payload is not None else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env={**os.environ, **(env or {})},
            timeout=timeout,
            cwd=cwd,
        )
    except subprocess.TimeoutExpired as exc:
        return {
            "ok": False,
            "returncode": 124,
            "stdout": {},
            "stderr": f"command timed out after {timeout}s: {exc}",
        }
    except OSError as exc:
        return {
            "ok": False,
            "returncode": 127,
            "stdout": {},
            "stderr": f"cannot execute {command[0]}: {exc}",
        }
    text = proc.stdout.decode("utf-8", "replace").strip()
    try:
        data = json.loads(text) if text else {}
    except Exception:
        data = {"raw_stdout": text}
    return {
        "ok": proc.returncode == 0,
        "returncode": proc.returncode,
        "stdout": data,
        "stderr": proc.stderr.decode("utf-8", "replace").strip(),
    }


def call_daily(params):
    return run_json(
        [os.path.join(SKILLS, "daily_vineyard_briefing", "run.py")],
        payload=params,
        timeout=1200,
    )


def configured_fields():
    config_path = os.path.join(REPO, "agent_config.yaml")
    try:
        import yaml
        config = yaml.safe_load(open(config_path, encoding="utf-8")) or {}
        return [field.get("id") for field in config.get("fields") or [] if field.get("id")]
    except Exception:
        pass
    try:
        text = open(config_path, encoding="utf-8").read()
    except Exception:
        return []
    fields = []
    in_fields = False
    for raw in text.splitlines():
        stripped = raw.strip()
        if stripped == "fields:":
            in_fields = True
            continue
        if in_fields:
            match = re.match(r"-\s+id:\s*['\"]?([^'\"]+)['\"]?", stripped)
            if match:
                fields.append(match.group(1).strip())
            elif stripped and not raw.startswith(" ") and not stripped.startswith("-"):
                break
    return fields


def personalized_training_settings():
    config_path = os.path.join(REPO, "network_config.yaml")
    try:
        import yaml
        config = yaml.safe_load(open(config_path, encoding="utf-8")) or {}
        training = config.get("personalized_training") or {}
        return {
            "lookback_days": int(training.get("lookback_days", 365)),
            "min_labels": int(training.get("min_labels", 4)),
        }
    except Exception:
        return {"lookback_days": 365, "min_labels": 4}


def train_personalized_models(fields, observed_end):
    script = os.path.join(REPO, "train_personalized_model.py")
    if not os.path.exists(script):
        return {"ok": False, "failures": [{"error": "train_personalized_model.py missing"}]}
    settings = personalized_training_settings()
    start = (
        dt.date.fromisoformat(observed_end)
        - dt.timedelta(days=settings["lookback_days"])
    ).isoformat()
    models = []
    failures = []
    for field in fields:
        for disease in ("downy_mildew", "powdery_mildew"):
            result = run_json(
                [
                    "python3", script,
                    "--db", os.path.join(REPO, "goidanich.db"),
                    "--field", field,
                    "--disease", disease,
                    "--start", start,
                    "--end", observed_end,
                    "--min-labels", str(settings["min_labels"]),
                ],
                timeout=180,
                cwd=REPO,
            )
            payload = result.get("stdout") or {}
            record = {
                "field": field,
                "disease": disease,
                "trained": bool(payload.get("trained")),
                "counts": payload.get("counts") or {},
                "model": payload.get("model"),
            }
            if result.get("ok") and "trained" in payload:
                models.append(record)
            else:
                failures.append({
                    **record,
                    "returncode": result.get("returncode"),
                    "stderr": result.get("stderr"),
                    "stdout": payload,
                })
    return {"ok": not failures, "models": models, "failures": failures}


def validate_shared_models(fields):
    script = os.path.join(REPO, "validate_shared_model.py")
    if not os.path.exists(script):
        return {"ok": False, "failures": [{"error": "validate_shared_model.py missing"}]}
    results = []
    failures = []
    for disease in ("downy_mildew", "powdery_mildew"):
        shared_model = os.path.join(REPO, "models", f"{disease}_shared_personalized_model.json")
        if not os.path.exists(shared_model):
            results.append({"disease": disease, "status": "no_model"})
            continue
        for field in fields:
            safe_field = re.sub(r"[^A-Za-z0-9_.-]+", "_", field)
            output = os.path.join(
                REPO, "results", f"federated_validation_{disease}_{safe_field}.json",
            )
            result = run_json(
                [
                    "python3", script,
                    "--db", os.path.join(REPO, "goidanich.db"),
                    "--field", field,
                    "--disease", disease,
                    "--model", shared_model,
                    "--output", output,
                    "--push",
                ],
                timeout=180,
                cwd=REPO,
            )
            payload = result.get("stdout") or {}
            record = {
                "field": field,
                "disease": disease,
                "status": payload.get("status"),
                "num_labelled": payload.get("num_labelled"),
                "published": payload.get("published"),
            }
            if result.get("ok") and payload.get("status") in {"success", "insufficient_labels"}:
                results.append(record)
            else:
                failures.append({
                    **record,
                    "returncode": result.get("returncode"),
                    "stderr": result.get("stderr"),
                    "stdout": payload,
                })
    return {"ok": not failures, "results": results, "failures": failures}


def call_vineyard_risk(env):
    return run_json(
        [os.path.join(SKILLS, "vineyard_disease_risk", "run.sh")],
        payload={},
        env=env,
        timeout=int(env.get("SKILL_TIMEOUT", "900")),
    )


def call_black_rot(params):
    return run_json(
        [os.path.join(SKILLS, "black_rot_risk", "run.py")],
        payload=params,
        timeout=1200,
    )


def call_farmer_notify(params):
    return run_json(
        [os.path.join(SKILLS, "farmer_notify", "run.py")],
        payload=params,
        timeout=120,
    )


def call_proactive(params):
    return run_json(
        [os.path.join(SKILLS, "proactive_field_agent", "run.py")],
        payload=params,
        timeout=180,
    )


def board_season(lead_days=0):
    """Ask the field agent whether the board is inside its growing season.

    A check that cannot be answered counts as in season: a broken season
    definition must not silence a warning.
    """
    result = call_proactive({"mode": "season", "repo_path": REPO, "lead_days": lead_days})
    payload = result.get("stdout") or {}
    if not result.get("ok") or not isinstance(payload, dict) or payload.get("status") != "success":
        return {"active": True, "known": False}
    return payload


def season_window(window):
    """The first and last day of a season as dates; raises when it cannot be read."""
    return dt.date.fromisoformat(window["start"]), dt.date.fromisoformat(window["end"])


def out_of_season(what):
    """True, with a log line, on a day with no disease message to make.

    A disease message tells what the morning's refresh calculated. It is made
    on a day of a field's season whose yesterday was one too: on the season's
    first morning no day of it has been recorded yet, and on the morning
    after its last day the season is over. A season that cannot be told
    silences nothing.
    """
    season = board_season()
    today = refresh_day()
    windows = season.get("fields") if season.get("known", True) else None
    if not isinstance(windows, dict) or not windows:
        # No field's own season is told: the board's, by the calendar.
        if season.get("active", True):
            return False
        windows = {}
    try:
        seasons = [season_window(window) for window in windows.values()]
    except (TypeError, KeyError, ValueError):
        return False
    if any(start < today <= end for start, end in seasons):
        return False
    if any(start == today for start, _ in seasons):
        print(
            f"The growing season opens today ({today.isoformat()}): the first {what} "
            "tells of today's record and is made tomorrow."
        )
        return True
    print(
        f"Outside the growing season ({season.get('start')} to {season.get('end')}): "
        f"no {what} is sent."
    )
    return True


def call_research(params):
    return run_json(
        [os.path.join(SKILLS, "research_agent", "run.py")],
        payload=params,
        timeout=120,
    )


def call_season_climate(params):
    return run_json(
        [os.path.join(SKILLS, "vineyard_season_climate", "run.sh")],
        payload=params,
        timeout=300,
    )


def call_season_history(max_units, max_seconds):
    """One bounded step of the season history dataset (goidanich)."""
    script = os.path.join(REPO, "season_history.py")
    if not os.path.exists(script):
        return {"ok": False, "returncode": 1, "stdout": {}, "stderr": "season_history.py missing"}
    return run_json(
        [
            "python3", script, "--db", os.path.join(REPO, "goidanich.db"),
            "--history-db", os.path.join(REPO, "season_history.db"),
            "--max-units", str(int(max_units)), "--max-seconds", str(float(max_seconds)),
        ],
        payload=None,
        env={},
        timeout=int(max_seconds) + 300,
        cwd=REPO,
    )


def refresh_forecast_once():
    script = os.path.join(REPO, "forecast_projection.py")
    if not os.path.exists(script):
        return {"ok": False, "returncode": 1, "stdout": {}, "stderr": "forecast_projection.py missing"}
    return run_json(
        ["python3", script, "--db", os.path.join(REPO, "goidanich.db")],
        payload=None,
        env={},
        timeout=300,
        cwd=REPO,
    )


def text_from_result(result):
    payload = result.get("stdout") or {}
    text = payload.get("send_text") or (payload.get("telegram") or {}).get("text_after_photo") or ""
    if text:
        return text.strip()
    if payload.get("status") == "skipped":
        return ""
    if not result.get("ok"):
        return "Vineyard Guard scheduled job failed. Check /tmp/picoclaw_gateway.log and dashboard state files."
    return ""


def brief(value, limit=500):
    """What went wrong, short enough that a long report cannot crowd it out."""
    if not isinstance(value, str):
        value = json.dumps(value, ensure_ascii=False)
    value = value.strip()
    return value if len(value) <= limit else value[:limit // 2] + " ... " + value[-limit // 2:]


def forecast_by_field(forecast):
    """What the forecast run says of each field, when it says it field by field."""
    said = forecast.get("stdout")
    fields = said.get("fields") if isinstance(said, dict) else None
    return {
        field: item for field, item in (fields.items() if isinstance(fields, dict) else [])
        if isinstance(item, dict)
    }


def refresh_plan(fields, today):
    """What today's refresh is for each field, and whether a forecast is wanted.

    For a field: ``"season"`` while yesterday, the day the refresh brings
    the record up to, is a day of its season; ``"weather"`` otherwise.
    Outside its season there is no mildew or black-rot risk to calculate for
    a field, and only the weather the next season needs is kept. The season's
    last day is refreshed in full on the morning after it, like any day;
    nothing of the season is calculated again later.

    A season that cannot be told (no definition, an unreadable one, an older
    field agent) leaves every field in season: nothing is switched off on a
    guess.
    """
    yesterday = today - dt.timedelta(days=1)
    season = board_season()
    windows = season.get("fields") if season.get("known", True) else None
    plan = {}
    for field in fields:
        window = windows.get(field) if isinstance(windows, dict) else None
        try:
            start, end = season_window(window)
        except (TypeError, KeyError, ValueError):
            plan[field] = "season"
            continue
        plan[field] = "season" if start <= yesterday <= end else "weather"
    # The forecast is what a full refresh draws and reports: it is fetched
    # when some field has one.
    return plan, "season" in plan.values(), season


def field_program(field, disease, end, days):
    """One run of the field repository's own refresh for a field, a disease and a last day."""
    return run_json(
        [
            "python3", os.path.join(REPO, "board_update_dashboard.py"),
            "--db", os.path.join(REPO, "goidanich.db"),
            "--field", field, "--disease", disease, "--end", end, "--days", str(days),
            "--skip-forecast", "--allow-fallback-plot",
        ],
        timeout=900,
        cwd=REPO,
    )


def keep_weather(field, end, days):
    """Outside a field's season: its weather steps, and no disease model.

    The field repository decides what those steps are (the hours kept from
    before the season, the comparison with the archive, the winter record)
    and answers ``weather_only``. One that does not know the step still
    fetched its weather on the way: that counts, and is said.
    """
    result = field_program(field, "downy_mildew", end, days)
    said = result.get("stdout") if isinstance(result.get("stdout"), dict) else {}
    if said.get("weather_only"):
        done = bool(result.get("ok") and said.get("ok"))
    else:
        done = bool(result.get("ok") and isinstance(said.get("fill_gaps"), dict))
    return {
        "ok": done, "field": field, "models_calculated": done and not said.get("weather_only"),
        "returncode": result.get("returncode"),
        "stderr": brief(result.get("stderr") or "", 300),
        "stdout": brief({key: said.get(key) for key in ("ok", "out_of_season", "fill_gaps", "winter_record") if key in said}),
    }


def refresh_day():
    """The day of this refresh on the board's own calendar."""
    return dt.date.today()


def mode_refresh(args):
    fields = configured_fields()
    if not fields:
        print("Vineyard Guard daily cache refresh failed: no fields configured.")
        return 1
    today = refresh_day()
    observed_end = (today - dt.timedelta(days=1)).isoformat()
    plan, forecast_wanted, season = refresh_plan(fields, today)
    in_season = [field for field in fields if plan[field] == "season"]
    resting = [field for field in fields if plan[field] == "weather"]
    forecast_failures = []
    if forecast_wanted:
        forecast = refresh_forecast_once()
        if not forecast["ok"]:
            by_field = forecast_by_field(forecast)
            if not any(item.get("ok") for item in by_field.values()):
                print("Vineyard Guard forecast refresh failed.")
                print(forecast.get("stderr") or json.dumps(forecast.get("stdout"), ensure_ascii=False)[:800])
                return 1
            # Each field is its own unit. The forecast of some fields was stored:
            # the refresh goes on for every field, and the run ends as failed so
            # that the forecast is tried again for the field it broke for.
            forecast_failures = [
                {"field": field, "forecast": brief(item.get("error") or "not stored", 300)}
                for field, item in by_field.items() if not item.get("ok")
            ]
    failures = []
    refreshed = []
    weather_failures = []
    older_program = []
    for field in resting:
        kept = keep_weather(field, observed_end, args.days)
        if not kept["ok"]:
            weather_failures.append(kept)
        elif kept["models_calculated"]:
            older_program.append(field)
    rests_there = []
    for field in in_season:
        for disease in ("downy_mildew", "powdery_mildew"):
            result = call_daily({
                "mode": "standard_report",
                "field": field,
                "disease": disease,
                "days": args.days,
                "end": observed_end,
                "notify": False,
                "board_only": True,
                "force_refresh": True,
                "skip_forecast": True,
                "allow_fallback_plot": True,
                "high_threshold": args.high_threshold,
                "watch_threshold": args.watch_threshold,
                "delta_threshold": args.delta_threshold,
            })
            payload = result.get("stdout") or {}
            if result["ok"] and payload.get("status") == "success":
                refreshed.append(f"{field}:{disease}")
            elif result["ok"] and payload.get("status") == "out_of_season":
                # The field repository reads the field's season itself, and
                # it is the one that calculates. Where it says the day is
                # outside the season it has kept the weather in this call:
                # that is no failure to try again all day.
                rests_there.append(field)
                break
            else:
                failures.append({
                    "field": field,
                    "disease": disease,
                    "returncode": result.get("returncode"),
                    "stderr": result.get("stderr"),
                    "stdout": payload,
                })
        if field in rests_there:
            continue
        result = call_black_rot({
            "mode": "report",
            "field": field,
            "days": args.days,
            "date": observed_end,
            "force_refresh": True,
            "skip_forecast": True,
        })
        payload = result.get("stdout") or {}
        if result["ok"] and payload.get("status") == "success":
            refreshed.append(f"{field}:black_rot")
        else:
            failures.append({
                "field": field,
                "disease": "black_rot",
                "returncode": result.get("returncode"),
                "stderr": result.get("stderr"),
                "stdout": payload,
            })
    climate = call_season_climate({
        "mode": "report",
        "field": "all",
        "repo_path": REPO,
        "end": observed_end,
        "write_artifacts": True,
    })
    climate_payload = climate.get("stdout") or {}
    climate_ok = bool(
        climate.get("ok")
        and climate_payload.get("status") in {"success", "partial"}
    )
    in_season = [field for field in in_season if field not in rests_there]
    resting = resting + rests_there
    # A model learns from a record that is still being written: the fields in
    # their season. Outside it nothing is trained.
    outside = ""
    if resting:
        outside = (
            f" Outside the growing season ({season.get('start')} to {season.get('end')}): "
            f"weather kept for {len(resting) - len(weather_failures)} of {len(resting)} fields, "
            "no disease model calculated."
        )
        if older_program:
            outside += (
                f" The field repository calculated its models for {len(older_program)} of them: "
                "it has no off-season step, or reads their season otherwise."
            )
        if rests_there:
            outside += (
                f" The field repository reads {len(rests_there)} of them as outside their season "
                "where this scheduler does not: its reading is followed."
            )
    if failures or forecast_failures or weather_failures:
        # Each field is its own unit. The fields whose record did refresh get
        # their models trained today; the run still ends as failed, so that
        # the refresh is tried again for the field that did not.
        behind = {failure["field"] for failure in failures}
        ahead = [field for field in in_season if field not in behind]
        training = train_personalized_models(ahead, observed_end) if ahead else {}
        print("Vineyard Guard daily cache refresh incomplete." + outside)
        # What failed comes first and each part is kept short: the log line
        # is cut at a length, and the reason must not be what is cut away.
        print(json.dumps({
            "failures": [
                {
                    "field": failure.get("field"), "disease": failure.get("disease"),
                    "returncode": failure.get("returncode"),
                    "stderr": brief(failure.get("stderr") or ""), "stdout": brief(failure.get("stdout") or {}),
                }
                for failure in failures
            ],
            "forecast_failures": forecast_failures,
            "weather_failures": weather_failures,
            "training_failures": [brief(item, 300) for item in training.get("failures") or []],
            "trained_fields": ahead,
            "refreshed": refreshed,
        }, ensure_ascii=False)[:4000])
        return 1
    training = train_personalized_models(in_season, observed_end) if in_season else {"ok": True, "models": []}
    if not training.get("ok"):
        print("Vineyard Guard personalized training incomplete." + outside)
        print(json.dumps(training.get("failures") or [], ensure_ascii=False)[:4000])
        return 1
    trained = sum(1 for model in training.get("models") or [] if model.get("trained"))
    awaiting = len(training.get("models") or []) - trained
    climate_summary = (
        f"{climate_payload.get('research_metrics_written', 0)} daily climate observations "
        "exposed to autonomous research"
        if climate_ok else
        "climate research refresh unavailable; disease alert cache remains valid"
    )
    if not in_season:
        print(f"Vineyard Guard:{outside} {climate_summary[:1].upper()}{climate_summary[1:]}.")
        return 0
    print(
        f"Vineyard Guard daily cache refreshed for {len(in_season)} fields and 3 diseases; "
        f"{trained} personalized models trained, {awaiting} awaiting confirmed labels; "
        f"{climate_summary}.{outside}"
    )
    return 0


def black_rot_alert_payload(args):
    black = call_black_rot({"mode": "report", "days": args.days})
    if not black["ok"]:
        return {
            "ok": False,
            "error": black.get("stderr") or json.dumps(black.get("stdout"), ensure_ascii=False)[:800],
        }
    black_payload = black.get("stdout") or {}
    if black_payload.get("status") == "out_of_season":
        # The skill reads every field as outside its season: nothing to say.
        return {"ok": True, "out_of_season": True, "send_text": "", "media": [], "has_alert": False,
                "alert_fields": [], "documented_fields": [], "include_daily_summary": False,
                "language": black_payload.get("language") or ""}
    alert_reports = []
    alert_fields = set()
    documented_fields = set()
    for report in black_payload.get("field_reports") or []:
        latest = report.get("latest") or {}
        forecast = report.get("forecast_prediction") or {}
        inoculum_confirmed = str(
            latest.get("black_rot_inoculum_status") or "unknown"
        ).strip().lower() == "present"
        if report.get("status") == "success" and inoculum_confirmed:
            documented_fields.add(report.get("field"))
        current_event = float(latest.get("black_rot_infection_index") or 0.0) >= 85.0
        forecast_event = bool(forecast.get("first_infection_day"))
        current_wetness_watch = bool(latest.get("black_rot_wetness_uncertain_watch"))
        forecast_wetness_watch = bool(forecast.get("first_uncertain_watch_day"))
        if report.get("status") == "success" and (
            current_event or forecast_event or current_wetness_watch or forecast_wetness_watch
        ):
            alert_reports.append(report)
            alert_fields.add(report.get("field"))
    successful_reports = [
        report for report in (black_payload.get("field_reports") or [])
        if report.get("status") == "success"
    ]
    if not successful_reports:
        return {"ok": False, "error": "no successful black-rot field reports"}
    black_text = str(black_payload.get("daily_summary") or "").strip()
    if not black_text:
        source_reports = alert_reports or successful_reports
        black_text = "\n\n".join(report.get("send_text") or "" for report in source_reports).strip()
    if alert_reports:
        black_media = [
            item for item in (black_payload.get("media") or [])
            if item.get("field") in alert_fields and item.get("disease") in (None, "", "black_rot")
        ][:2]
    else:
        black_media = []
    return {
        "ok": True,
        "send_text": black_text,
        "media": black_media,
        "has_alert": bool(alert_reports),
        "alert_fields": sorted(alert_fields),
        "documented_fields": sorted(field for field in documented_fields if field),
        "include_daily_summary": bool(documented_fields or alert_reports),
        "language": black_payload.get("language") or "",
    }


def mode_black_rot(args):
    if out_of_season("black-rot prognosis"):
        return 0
    payload = black_rot_alert_payload(args)
    if not payload.get("ok"):
        print("Vineyard Guard black-rot prognosis failed.")
        print(payload.get("error") or "unknown black-rot error")
        return 1
    if payload.get("out_of_season"):
        print("The black-rot report reads every field as outside its season: no black-rot prognosis is made.")
        return 0
    black_text = payload.get("send_text") or ""
    black_media = payload.get("media") or []
    black_title = next((line.strip() for line in black_text.splitlines() if line.strip()), "Black-rot prognosis")
    notification = call_farmer_notify({
        "title": black_title,
        "message": black_text,
        "caption": black_title,
        "text_after_photo": black_text if black_media else "",
        "attachments": black_media,
        "media": black_media,
        "dispatch_role": "black_rot_alert" if payload.get("has_alert") else "black_rot_daily_summary",
        "has_alert": bool(payload.get("has_alert")),
        "alert_diseases": ["black_rot"] if payload.get("has_alert") else [],
        "alert_fields": payload.get("alert_fields") or [],
        "language": payload.get("language") or "",
        "outbox_dir": args.outbox,
        "channel": "picoclaw_telegram",
    })
    if not notification["ok"]:
        print("Vineyard Guard black-rot notification packaging failed.")
        print(notification.get("stderr") or json.dumps(notification.get("stdout"), ensure_ascii=False)[:800])
        return 1
    print(black_text)
    return 0


def mode_alert(args):
    if out_of_season("disease summary"):
        return 0
    disease_payloads = []
    for disease in ("downy_mildew", "powdery_mildew"):
        result = call_daily({
            "mode": "single_disease_report",
            "disease": disease,
            "days": args.days,
            "notify": False,
            "notify_mode": "risk_only",
            "board_only": True,
            "channel": "picoclaw_telegram",
            "high_threshold": args.high_threshold,
            "watch_threshold": args.watch_threshold,
            "delta_threshold": args.delta_threshold,
            "send_low_summary": True,
            "package_notification": False,
        })
        payload = result.get("stdout") or {}
        if result.get("ok") and payload.get("status") == "out_of_season":
            # The report reads every field as outside its season where the
            # scheduler does not: its reading is followed, as in the refresh.
            continue
        if not result.get("ok") or payload.get("status") not in {"success", "cache_missing"}:
            print(f"Vineyard Guard {disease} alert evaluation failed.")
            print(result.get("stderr") or json.dumps(payload, ensure_ascii=False)[:800])
            return 1
        disease_payloads.append(payload)

    black = black_rot_alert_payload(args)
    if not black.get("ok"):
        print("Vineyard Guard black-rot alert evaluation failed.")
        print(black.get("error") or "unknown black-rot error")
        return 1
    if not disease_payloads and black.get("out_of_season"):
        print("The reports read every field as outside its season: no disease summary is made.")
        return 0

    message_parts = [payload.get("send_text") or "" for payload in disease_payloads]
    if black.get("include_daily_summary"):
        message_parts.append(black.get("send_text") or "")
    message = "\n\n".join(part.strip() for part in message_parts if part and part.strip())
    alert_diseases = [payload.get("disease") for payload in disease_payloads if payload.get("has_alert")]
    if black.get("has_alert"):
        alert_diseases.append("black_rot")
    alert_fields = sorted({
        field
        for payload in disease_payloads + [black]
        if payload.get("has_alert")
        for field in (payload.get("alert_fields") or [])
        if field
    })

    media = []
    seen_paths = set()
    for payload in disease_payloads + [black]:
        if not payload.get("has_alert"):
            continue
        for item in payload.get("media") or []:
            path = item.get("path") or item.get("source_path")
            if not path or path in seen_paths:
                continue
            seen_paths.add(path)
            media.append(item)
    media = media[:6]
    language = next(
        (payload.get("language") for payload in disease_payloads if payload.get("language")),
        black.get("language") or "",
    )
    title = {
        "ca": "🍇 Resum diari de salut de la vinya",
        "es": "🍇 Resumen diario de salud del viñedo",
    }.get(str(language).lower()[:2], "🍇 Daily vineyard health summary")
    notification = call_farmer_notify({
        "title": title,
        "message": message,
        "caption": title,
        "text_after_photo": message if media else "",
        "attachments": media,
        "media": media,
        "dispatch_role": "three_disease_daily_overview",
        "has_alert": bool(alert_diseases),
        "alert_diseases": alert_diseases,
        "alert_fields": alert_fields,
        "language": language,
        "outbox_dir": args.outbox,
        "channel": "picoclaw_telegram",
    })
    if not notification.get("ok"):
        print("Vineyard Guard three-disease notification packaging failed.")
        print(notification.get("stderr") or json.dumps(notification.get("stdout"), ensure_ascii=False)[:800])
        return 1
    print(message)
    return 0


def mode_supabase(args):
    failures = []
    for disease in ("downy_mildew", "powdery_mildew", "black_rot"):
        result = call_vineyard_risk({
            "SKILL_MODE": "supabase_sync",
            "SKILL_REPO_PATH": REPO,
            "SKILL_DISEASE": disease,
            "SKILL_TIMEOUT": "900",
        })
        payload = result.get("stdout") or {}
        if not result["ok"] or payload.get("status") != "success":
            failures.append(f"{disease}: {result.get('stderr') or payload}")
    if failures:
        print("Vineyard Guard Supabase sync failed:")
        print("\n".join(failures))
        return 1
    validation = validate_shared_models(configured_fields())
    if not validation.get("ok"):
        print("Vineyard Guard shared-model validation failed:")
        print(json.dumps(validation.get("failures") or [], ensure_ascii=False)[:4000])
        return 1
    validated = sum(
        1 for result in validation.get("results") or []
        if result.get("status") == "success"
    )
    print(
        "Vineyard Guard Supabase sync completed for downy mildew, powdery mildew, "
        f"and black rot; {validated} shared-model field validations completed."
    )
    return 0


def call_site_messages(*arguments):
    return run_json(
        [sys.executable, os.path.join(REPO, "site_messages.py"), *arguments],
        timeout=240,
        cwd=REPO,
    )


def mode_messages(args):
    """Hand the website's new messages for the grower to the outbox.

    The website keeps short messages for a grower: a provider proposes a day,
    a cellar agrees a harvest day. They go to the grower's own chat and to
    nobody else, between 08:00 and 21:00, all year: they are appointments, not
    disease warnings, and the silence of winter does not cover them. A message
    counts as handed over once it is in the outbox, so one that could not be
    packaged is fetched again.
    """
    fetched = call_site_messages("--fetch")
    found = fetched.get("stdout") or {}
    if not fetched["ok"] or found.get("status") not in {"ok", "no_key"}:
        print("The website's messages could not be fetched.")
        print(fetched.get("stderr") or json.dumps(found, ensure_ascii=False)[:800])
        return 1
    if found.get("status") == "no_key" or not found.get("count"):
        return 0
    # The website's name, as the field repository gives it, heads the text.
    sender = str(found.get("title") or "").strip()
    text = str(found.get("text") or "").strip()
    notification = call_farmer_notify({
        "title": sender or "Messages",
        "message": f"{sender}\n\n{text}" if sender else text,
        "dispatch_role": "site_messages",
        "audience": "person",
        "send_window": list(SITE_MESSAGE_HOURS),
        "language": found.get("language") or "",
        "outbox_dir": args.outbox,
        "channel": "picoclaw_telegram",
    })
    packaged = notification.get("stdout") or {}
    if not notification["ok"] or packaged.get("status") not in {"success", "skipped_duplicate"}:
        print("The website's messages could not be packaged.")
        print(notification.get("stderr") or json.dumps(packaged, ensure_ascii=False)[:800])
        return 1
    remembered = call_site_messages("--handed-over", ",".join(found.get("message_ids") or []))
    if not remembered["ok"]:
        print("The website's messages are in the outbox but could not be marked as handed over.")
        print(remembered.get("stderr") or json.dumps(remembered.get("stdout"), ensure_ascii=False)[:800])
        return 1
    print(f"{found['count']} message(s) of the website are in the outbox for the grower's own chat.")
    return 0


def mode_proactive(args):
    result = call_proactive({
        "mode": "tick",
        "repo_path": REPO,
        "state_dir": "/root/.picoclaw/workspace/proactive_field",
        "notify": True,
        "notify_threshold": args.proactive_notify_threshold,
        "research": bool(args.research),
    })
    payload = result.get("stdout") or {}
    if not result.get("ok") or payload.get("status") != "success":
        print("Proactive field cycle failed.")
        print(result.get("stderr") or json.dumps(payload, ensure_ascii=False)[:1600])
        return 1
    summary = {
        "fields": payload.get("fields") or [],
        "observations": payload.get("observations") or {},
        "operations": payload.get("operations") or {},
        "created_proposals": [
            {"id": item.get("id"), "field": item.get("field_id"), "kind": item.get("kind")}
            for item in payload.get("proposals") or []
        ],
        "notification": payload.get("notification") or {},
        "research_status": (payload.get("research") or {}).get("status"),
    }
    print("Proactive field cycle completed.")
    print(json.dumps(summary, ensure_ascii=False))
    return 0


def mode_research(args):
    """One budgeted research cycle over evidence the board already holds.

    This is the idle-hours duty. It reads journals and the board's own record,
    answers what it can, and produces no message: anything a person should see
    is picked up by the next proactive cycle.
    """
    result = call_research({
        "mode": "cycle",
        "repo_path": REPO,
        "state_dir": "/root/.picoclaw/workspace/research",
        "journal_dirs": args.journal_dirs,
        "evidence_journal": "/root/nano-os-agent/experiments.jsonl",
        "max_questions": args.research_max_questions,
        "max_seconds": args.research_max_seconds,
    })
    payload = result.get("stdout") or {}
    if not result.get("ok"):
        print("Research cycle failed.")
        print(result.get("stderr") or json.dumps(payload, ensure_ascii=False)[:1600])
        return 1
    if payload.get("status") == "skipped":
        print("Research cycle skipped: evidence has not changed.")
        print(json.dumps({
            "reason": payload.get("reason"),
            "wrote": bool(payload.get("wrote")),
            "packs": payload.get("packs") or [],
        }, ensure_ascii=False))
        return 0
    if payload.get("status") != "success":
        print("Research cycle failed.")
        print(json.dumps(payload, ensure_ascii=False)[:1600])
        return 1
    summary = {
        "packs": payload.get("packs") or [],
        "raised": payload.get("raised") or [],
        "investigated": [
            {
                "subject": item.get("subject"),
                "analysis": item.get("analysis"),
                "verdict": item.get("verdict"),
                **({"error": item["error"]} if item.get("error") else {}),
            }
            for item in payload.get("investigated") or []
        ],
        "reportable": len(payload.get("reportable") or []),
        "elapsed_seconds": payload.get("elapsed_seconds"),
        "pack_errors": payload.get("pack_errors") or [],
        "scan_deferred": bool(payload.get("scan_deferred")),
    }
    studies = payload.get("investigated") or []
    failed = bool(summary["pack_errors"]) or bool(studies and all(item.get("error") for item in studies))
    print("Research cycle needs retry." if failed else "Research cycle completed.")
    print(json.dumps(summary, ensure_ascii=False))
    return 1 if failed else 0


def mode_history(args):
    """Build the season history the research studies compare against.

    Past seasons are computed once, one station-season per step; the current
    season is refreshed daily while it runs. A step that runs out of time is
    continued by the next. Once the seasons are in, the step rebuilds the
    replays the comparisons read their causes from. Nothing is sent: the next
    research cycle reads the dataset, and the proactive cycle decides what a
    person should see.
    """
    result = call_season_history(args.history_max_units, args.history_max_seconds)
    payload = result.get("stdout") or {}
    computed = payload.get("computed") or []
    summary = {
        "computed": [
            {key: item.get(key) for key in ("station", "season", "status", "coverage_pct", "errors")}
            for item in computed
        ],
        "replays": [
            f"{item.get('comparison')}:{item.get('base')}<-{item.get('donor')}"
            for item in payload.get("counterfactuals") or []
        ],
        "remaining_units": payload.get("remaining_units"),
        "complete": payload.get("complete"),
    }
    if not result.get("ok"):
        print("Season history step needs retry.")
        print(json.dumps(summary, ensure_ascii=False))
        if result.get("stderr"):
            print(str(result["stderr"])[-1200:])
        return 1
    worked = computed or summary["replays"]
    print("Season history step completed." if worked else "Season history is current.")
    print(json.dumps(summary, ensure_ascii=False))
    return 0


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "mode",
        choices=["supabase", "refresh", "alert", "black-rot", "proactive", "research", "history", "messages"],
    )
    parser.add_argument("--days", type=int, default=31)
    parser.add_argument("--outbox", default="/tmp/picoclaw_outbox")
    parser.add_argument("--high-threshold", type=float, default=70)
    parser.add_argument("--watch-threshold", type=float, default=50)
    parser.add_argument("--delta-threshold", type=float, default=15)
    parser.add_argument("--proactive-notify-threshold", type=int, default=70)
    parser.add_argument("--research", action="store_true")
    parser.add_argument("--journal-dirs", default="/tmp/monitors")
    parser.add_argument("--research-max-questions", type=int, default=3)
    parser.add_argument("--research-max-seconds", type=float, default=20)
    parser.add_argument("--history-max-units", type=int, default=1)
    parser.add_argument("--history-max-seconds", type=float, default=600)
    args = parser.parse_args()
    if args.mode == "supabase":
        return mode_supabase(args)
    if args.mode == "refresh":
        return mode_refresh(args)
    if args.mode == "black-rot":
        return mode_black_rot(args)
    if args.mode == "proactive":
        return mode_proactive(args)
    if args.mode == "research":
        return mode_research(args)
    if args.mode == "history":
        return mode_history(args)
    if args.mode == "messages":
        return mode_messages(args)
    return mode_alert(args)


if __name__ == "__main__":
    sys.exit(main())
