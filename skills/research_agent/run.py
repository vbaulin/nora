#!/usr/bin/env python3
"""nora research agent: bounded autonomous research over local evidence.

Domain-neutral by construction. The board raises its own questions from the
journals it writes and from the answers it gets back, tests them with bounded
analyses, and returns findings. Delivering a message to a human is a separate
concern handled by whatever adapter the deployment configures.
"""

import datetime as dt
import json
import os
import sys
import tempfile
from pathlib import Path

_SKILL_DIR = str(Path(__file__).resolve().parent)
if _SKILL_DIR not in sys.path:
    sys.path.insert(0, _SKILL_DIR)

import analyses  # noqa: E402
import engine  # noqa: E402
import experiments  # noqa: E402  (also registers its analyses and its scanner)

DEFAULT_STATE_DIR = "/root/.picoclaw/workspace/research"
DEFAULT_JOURNAL_DIRS = ("/tmp/monitors",)
DEFAULT_EVIDENCE_JOURNAL = "/root/nano-os-agent/experiments.jsonl"

# Host defaults for a deployment that is not the board. An explicit parameter
# always wins; these only replace the board paths above when nothing was given.
# See deploy/cloud.env.example.
ENVIRONMENT_DEFAULTS = {
    "NORA_STATE_DIR": "state_dir",
    "NORA_JOURNAL_DIRS": "journal_dirs",
    "NORA_EVIDENCE_JOURNAL": "evidence_journal",
    "GOIDANICH_REPO": "repo_path",
}


def read_params():
    raw = ""
    if not sys.stdin.isatty():
        try:
            raw = sys.stdin.read()
        except (OSError, ValueError):
            raw = ""
    params = {}
    if raw.strip():
        try:
            loaded = engine.json_loads(raw)
            if isinstance(loaded, dict):
                params = loaded
        except ValueError:
            params = {}
    for key, value in os.environ.items():
        if key.startswith("SKILL_"):
            params.setdefault(key[6:].lower(), value)
    for argument in sys.argv[1:]:
        if argument.startswith("--") and "=" in argument:
            key, value = argument[2:].split("=", 1)
            params[key.replace("-", "_")] = value
    for variable, key in ENVIRONMENT_DEFAULTS.items():
        value = os.environ.get(variable, "").strip()
        if value:
            params.setdefault(key, value)
    return params


def as_bool(value, default=False):
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def as_list(value, fallback):
    if value is None:
        return list(fallback)
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value]
    return [item.strip() for item in str(value).split(",") if item.strip()]


def trusted_pack_roots():
    """Directories whose packs are trusted to run code at import time."""
    roots = [
        Path(_SKILL_DIR).resolve().parent,
        Path("/opt/nora/packs"),
        Path("/root/.picoclaw/workspace/skills"),
    ]
    for item in as_list(os.environ.get("NORA_PACK_DIRS"), ()):
        roots.append(Path(item))
    resolved = []
    for root in roots:
        try:
            candidate = root.resolve(strict=False)
        except OSError:
            continue
        if candidate not in resolved:
            resolved.append(candidate)
    return resolved


def _configured_output_roots():
    roots = []
    for raw in (engine.DEFAULT_DRAFTS_DIR, DEFAULT_STATE_DIR, "/opt/nora/state"):
        if raw:
            roots.append(Path(raw).resolve(strict=False))
    for variable in ("NORA_STATE_DIR", "SKILL_STATE_DIR"):
        for item in as_list(os.environ.get(variable), ()):
            try:
                roots.append(Path(item).resolve(strict=False))
            except OSError:
                continue
    unique = []
    for root in roots:
        if root not in unique:
            unique.append(root)
    return unique


def _safe_state_dir(raw):
    text = str(raw or "").strip()
    if not text or "\x00" in text:
        return None
    candidate = Path(text)
    if not candidate.is_absolute() or ".." in candidate.parts or candidate.is_symlink():
        return None
    try:
        resolved = candidate.resolve(strict=False)
    except (OSError, RuntimeError):
        return None
    unsafe = {
        Path("/"), Path("/tmp"), Path("/var/tmp"), Path("/root"), Path("/opt"),
        Path("/opt/nora"), Path("/etc"), Path("/usr"), Path("/var"), Path("/home"),
        Path("/Users"),
    }
    if resolved in unsafe:
        return None
    allowed = _configured_output_roots()
    allowed.append(Path("/tmp").resolve(strict=False))
    try:
        allowed.append(Path(tempfile.gettempdir()).resolve(strict=False))
    except OSError:
        pass
    for root in allowed:
        try:
            resolved.relative_to(root)
            return resolved
        except ValueError:
            continue
    return None


def within_roots(path, roots):
    """Canonical path inside one of ``roots``; symlinks are resolved first.

    Empty paths or empty roots are refused: an empty string resolves to the
    current directory and would otherwise act as a wildcard root.
    """
    raw_path = str(path or "").strip()
    if not raw_path or raw_path == ".":
        return None
    candidate = Path(raw_path)
    if candidate.is_symlink():
        return None
    try:
        resolved = candidate.resolve(strict=False)
    except (OSError, RuntimeError):
        return None
    for root in roots or []:
        raw_root = str(root or "").strip()
        if not raw_root or raw_root == ".":
            continue
        try:
            resolved_root = Path(raw_root).resolve(strict=False)
            resolved.relative_to(resolved_root)
            return resolved
        except (OSError, RuntimeError, ValueError):
            continue
    return None


def pack_directories(params, errors=None):
    """Where to look for domain packs.

    Defaults to the sibling skill directories, so installing a domain skill is
    all it takes to register its analyses. An explicit ``pack_dirs`` is
    restricted to trusted pack roots: a pack is code executed at import time.
    """
    explicit = params.get("pack_dirs")
    roots = trusted_pack_roots()
    if explicit is not None:
        allowed = []
        for item in as_list(explicit, ()):
            resolved = within_roots(item, roots)
            if resolved is None:
                if errors is not None:
                    errors.append({
                        "pack": str(item),
                        "error": "pack directory is outside the trusted pack roots",
                    })
                continue
            allowed.append(str(resolved))
        return allowed
    skills_root = Path(_SKILL_DIR).resolve().parent
    candidates = [str(skills_root)]
    workspace = Path("/root/.picoclaw/workspace/skills")
    if workspace.is_dir() and str(workspace) != str(skills_root):
        candidates.append(str(workspace))
    return candidates


def build_context(params, packs):
    journal_dirs = as_list(params.get("journal_dirs"), DEFAULT_JOURNAL_DIRS)
    for pack in packs:
        for directory in pack.get("journal_dirs") or []:
            if directory not in journal_dirs:
                journal_dirs.append(directory)
    context = {
        "journal_dirs": journal_dirs,
        "calibration_sources": {},
        # Series a domain considers meaningful as drivers or responses. The
        # engine pairs them to form cross-series hypotheses nobody declared.
        "series": [],
        # Schema-discovered evidence sources. A domain supplies a database or
        # journal root, while the engine infers tables, temporal axes, numeric
        # channels and repeated entity partitions from the data itself.
        "catalog_sources": [],
        "max_new_pairs": engine.as_int(params.get("max_new_pairs"), 2) or 2,
        "now": engine.utcnow(),
        "limits": {
            "max_lines": engine.as_int(params.get("max_lines"), 400) or 400,
        },
        "params_in": {
            key: value for key, value in params.items()
            if key in {"repo_path", "state_dir", "subject"}
        },
    }
    for pack in packs:
        declared = pack.get("series")
        if callable(declared):
            try:
                declared = declared(context)
            except Exception:
                declared = []
        context["series"].extend(declared or [])
        catalogues = pack.get("catalog_sources")
        if callable(catalogues):
            try:
                catalogues = catalogues(context)
            except Exception:
                catalogues = []
        context["catalog_sources"].extend(catalogues or [])
    # A pack may declare its calibration sources as a callable so it can resolve
    # deployment paths at run time rather than at import time.
    for pack in packs:
        declared = pack.get("calibration_sources")
        if callable(declared):
            try:
                declared = declared(context)
            except Exception:
                declared = {}
        context["calibration_sources"].update(declared or {})
    return context


def collect_scanners(packs):
    scanners = list(analyses.BUILTIN_SCANNERS)
    for pack in packs:
        scanners.extend(pack.get("scanners") or [])
    return scanners


def budget_from(params):
    budget = dict(engine.DEFAULT_BUDGET)
    params = params or {}
    for key, caster in (
        ("max_questions", int), ("max_seconds", float), ("max_scan_seconds", float),
        ("max_files", int), ("max_lines", int),
        ("min_interval_seconds", float),
    ):
        if params.get(key) is not None:
            value = (
                engine.as_int(params[key], budget[key]) if caster is int
                else engine.as_float(params[key], budget[key])
            )
            if value is not None:
                budget[key] = value
    return budget


def load_environment(params, errors):
    packs = engine.load_packs(pack_directories(params, errors), errors)
    registry = engine.build_registry(packs, analyses.BUILTIN_ANALYSES)
    context = build_context(params, packs)
    return packs, registry, context


def builtin_questions(connection, context):
    """Questions the engine always asks about itself.

    The coverage register is the board attending to its own blind spots: which
    questions it has framed and cannot measure, and which single addition would
    unlock the most of them. Weekly, because a gap does not change hourly.
    """
    question = engine.open_question(
        connection,
        str(context.get("subject") or "board"),
        "the board has framed questions it cannot measure",
        "coverage_gaps",
        {"min_interval_seconds": 7 * 24 * 3600, "recurring": True},
        source=engine.SOURCE_PACK,
        origin="builtin",
        priority=35,
    )
    if question.get("status") == engine.QUESTION_ANSWERED:
        engine.mark_question(connection, question["id"], status=engine.QUESTION_OPEN)
        question["status"] = engine.QUESTION_OPEN
    return [question]


def pack_questions(connection, packs, context):
    """Let each pack declare the questions its domain always cares about."""
    raised = []
    for pack in packs:
        declare = pack.get("questions")
        if not callable(declare):
            continue
        try:
            current_ids = set()
            for item in declare(engine.pack_context(pack, context)) or []:
                question = engine.open_question(
                    connection,
                    item["subject"], item["claim"], item["analysis"],
                    item.get("params"), source=item.get("source", engine.SOURCE_PACK),
                    origin=pack["name"],
                    priority=engine.as_int(item.get("priority"), 50) or 50,
                )
                if question.get("status") == engine.QUESTION_CLOSED and \
                        engine.reopen_retired_question(connection, question["id"]):
                    question["status"] = engine.QUESTION_OPEN
                raised.append(question)
                current_ids.add(int(question["id"]))
            # Packs describe standing model checks. When a pack stops declaring
            # one, close its open row so removed application logic cannot keep
            # asking through persisted state. Findings and decisions remain.
            stale = connection.execute(
                "SELECT id FROM questions WHERE source=? AND origin=? AND status=?",
                (engine.SOURCE_PACK, pack["name"], engine.QUESTION_OPEN),
            ).fetchall()
            for row in stale:
                if int(row["id"]) not in current_ids:
                    engine.mark_question(
                        connection, row["id"], status=engine.QUESTION_CLOSED,
                    )
        except Exception as exc:  # pack code
            raised.append({"pack": pack["name"], "error": str(exc)})
    return raised


def _source_paths(value, paths, seen):
    if isinstance(value, dict):
        if value.get("kind") in {"sqlite", "sqlite_catalog"} and value.get("path"):
            paths.append(str(value["path"]))
        for key, inner in value.items():
            if key == "records":
                continue
            _source_paths(inner, paths, seen)
    elif isinstance(value, (list, tuple)):
        for item in value:
            if id(item) in seen:
                continue
            _source_paths(item, paths, seen)


def evidence_paths(packs, context, limits):
    """Evidence and analysis contracts whose changes invalidate a quiet cycle."""
    paths = [
        str(path) for path in
        analyses.journal_paths(
            context.get("journal_dirs"),
            engine.as_int(limits.get("max_files"), 12) or 12,
        )
    ]
    paths.extend(
        str(Path(_SKILL_DIR) / name)
        for name in ("engine.py", "analyses.py", "comparisons.py", "experiments.py", "run.py")
    )
    # Database files read through packs or schema catalogues are evidence too:
    # appending rows must wake the next cycle instead of waiting for the idle
    # recheck.
    seen_sources = set()
    _source_paths(
        {
            "series": context.get("series") or [],
            "catalog_sources": context.get("catalog_sources") or [],
            "calibration_sources": context.get("calibration_sources") or {},
        },
        paths,
        seen_sources,
    )
    for pack in packs:
        if pack.get("path"):
            paths.append(str(pack["path"]))
        declared = pack.get("evidence_paths")
        if callable(declared):
            try:
                declared = declared(engine.pack_context(pack, context))
            except Exception:
                declared = []
        paths.extend(str(item) for item in (declared or []))
    return paths


def mode_cycle(connection, params):
    errors = []
    packs, registry, context = load_environment(params, errors)
    limits = budget_from(params)
    # Decide whether there is anything to do before touching the database. A
    # quiet board should cost no writes at all.
    signature = engine.evidence_signature(
        evidence_paths(packs, context, limits),
        extra={
            "feedback": connection.execute("SELECT COUNT(*) FROM decisions").fetchone()[0],
            "packs": sorted(pack["name"] for pack in packs),
        },
    )
    # Zero is a meaningful value here ("recheck every cycle"), so it must not
    # be treated as "unset".
    raw_recheck = params.get("idle_recheck_seconds")
    idle_recheck = (
        engine.as_float(raw_recheck, float(engine.IDLE_RECHECK_SECONDS))
        if raw_recheck not in (None, "")
        else float(engine.IDLE_RECHECK_SECONDS)
    )
    if idle_recheck is None:
        idle_recheck = float(engine.IDLE_RECHECK_SECONDS)
    declared = []

    def declare_questions(connection, context, limits):
        declared.extend(builtin_questions(connection, context))
        declared.extend(pack_questions(connection, packs, context))
        return []

    result = engine.cycle(
        connection, registry, context,
        budget=limits,
        scanners=collect_scanners(packs),
        reconcile=declare_questions,
        journal_path=params.get("evidence_journal", DEFAULT_EVIDENCE_JOURNAL),
        signature=signature,
        idle_recheck_seconds=idle_recheck,
    )
    if result.get("skipped"):
        return {
            "status": "skipped",
            "mode": "cycle",
            "reason": result["reason"],
            "wrote": False,
            "packs": [pack["name"] for pack in packs],
        }
    return {
        "status": "success",
        "mode": "cycle",
        "packs": [pack["name"] for pack in packs],
        "pack_errors": errors,
        "declared_questions": len(declared),
        "raised": [
            item.get("claim") or item.get("error") for item in result["raised"]
        ],
        "investigated": [
            engine.compact_finding(item) if item.get("id") else item
            for item in result["investigated"]
        ],
        "reportable": [engine.compact_finding(item) for item in result["reportable"]],
        "autonomous_follow_ups": result.get("autonomous_follow_ups") or [],
        "scanners_run": result["scanners_run"],
        "scan_deferred": result["scan_deferred"],
        "elapsed_seconds": result["elapsed_seconds"],
        "safety": (
            "Findings are evidence about stored data. No action was taken and no "
            "message was sent."
        ),
    }


def mode_prune(connection, params):
    """Delete generated pair questions the current rules would never raise.

    A pair between two partitions of one model index, or with a model output
    as its observation, carries no information: its answers are tautologies
    and its negative results guard against a question that can no longer be
    asked. Findings a person has decided on are kept. ``dry_run`` only counts.
    """
    errors = []
    _, _, context = load_environment(params, errors)
    declared = analyses.declared_provenance(context)
    dry_run = as_bool(params.get("dry_run"), False)
    withdrawn = []
    for row in connection.execute(
        "SELECT id, params_json FROM questions WHERE source=? AND analysis='lagged_association'",
        (engine.SOURCE_SIGNAL,),
    ).fetchall():
        try:
            stored = json.loads(row["params_json"] or "{}")
        except ValueError:
            stored = {}
        if stored.get("driver_name") and stored.get("response_name") and analyses.pair_eligible(
            dict(stored.get("driver") or {}, name=stored["driver_name"]),
            dict(stored.get("response") or {}, name=stored["response_name"]),
            declared,
        ):
            continue
        withdrawn.append(int(row["id"]))
    decided = {
        int(row[0]) for row in connection.execute(
            "SELECT DISTINCT f.question_id FROM findings f JOIN decisions d ON d.finding_id=f.id "
            "WHERE f.question_id IS NOT NULL"
        )
    }
    removable = [question_id for question_id in withdrawn if question_id not in decided]
    findings = 0
    for start in range(0, len(removable), 200):
        chunk = removable[start:start + 200]
        marks = ",".join("?" for _ in chunk)
        findings += connection.execute(
            f"SELECT COUNT(*) FROM findings WHERE question_id IN ({marks})", chunk,
        ).fetchone()[0]
        if not dry_run:
            connection.execute(f"DELETE FROM findings WHERE question_id IN ({marks})", chunk)
            connection.execute(f"DELETE FROM questions WHERE id IN ({marks})", chunk)
    if not dry_run and removable:
        connection.commit()
        connection.execute("VACUUM")
    return {
        "status": "success", "mode": "prune", "dry_run": dry_run,
        "withdrawn_questions": len(withdrawn),
        "deleted_questions": 0 if dry_run else len(removable),
        "deleted_findings": 0 if dry_run else findings,
        "kept_with_decisions": len(withdrawn) - len(removable),
        "pack_errors": errors,
    }


def mode_scan(connection, params):
    errors = []
    packs, _, context = load_environment(params, errors)
    declared = builtin_questions(connection, context) + pack_questions(connection, packs, context)
    raised = []
    for scanner in collect_scanners(packs):
        try:
            raised.extend(scanner(connection, context, budget_from(params)) or [])
        except Exception as exc:
            errors.append({"scanner": getattr(scanner, "__name__", "scanner"), "error": str(exc)})
    return {
        "status": "success",
        "mode": "scan",
        "packs": [pack["name"] for pack in packs],
        "pack_errors": errors,
        "questions": [
            {
                "id": item.get("id"), "subject": item.get("subject"),
                "claim": item.get("claim"), "analysis": item.get("analysis"),
                "source": item.get("source"),
            }
            for item in raised + declared if isinstance(item, dict) and item.get("id")
        ],
    }


def mode_catalog(params):
    """Describe inferred channels without returning their measurements."""
    errors = []
    packs, _, context = load_environment(params, errors)
    limits = budget_from(params)
    catalogue = list(context.get("series") or [])
    catalogue.extend(analyses.catalog_series(context, limits))
    catalogue.extend(analyses.journal_series(context, limits))
    compact = []
    seen = set()
    for item in catalogue:
        name = str(item.get("name") or "")
        if not name or name in seen:
            continue
        seen.add(name)
        source = item.get("source") or {}
        compact.append({
            "name": name,
            "subject": item.get("subject"),
            "label": item.get("label"),
            "source_kind": source.get("kind"),
            "table": source.get("table"),
            "key": item.get("key"),
            "time_key": item.get("time_key"),
            "entity_values": source.get("where_values") or [],
            "adaptive_clock_windows": bool(item.get("discover_time_windows")),
        })
    result_limit = max(1, min(engine.as_int(params.get("limit"), 300) or 300, 1000))
    return {
        "status": "success", "mode": "catalog",
        "count": len(compact), "series": compact[:result_limit],
        "truncated": len(compact) > result_limit,
        "packs": [pack["name"] for pack in packs], "pack_errors": errors,
    }


def mode_investigate(connection, params):
    errors = []
    packs, registry, context = load_environment(params, errors)
    question_id = params.get("question_id")
    if question_id:
        try:
            question_number = int(question_id)
        except (TypeError, ValueError, OverflowError):
            return {"status": "error", "error": "question_id must be an integer"}
        row = connection.execute(
            "SELECT * FROM questions WHERE id=?", (question_number,)
        ).fetchone()
        questions = [engine.question_dict(row)] if row else []
    elif params.get("analysis"):
        questions = [engine.open_question(
            connection, str(params.get("subject") or "board"),
            str(params.get("claim") or params["analysis"]),
            str(params["analysis"]),
            params.get("params") if isinstance(params.get("params"), dict) else {},
            source=engine.SOURCE_OPERATOR,
            priority=engine.as_int(params.get("priority"), 60) or 60,
        )]
    else:
        questions = engine.due_questions(
            connection,
            limit=engine.as_int(params.get("max_questions"), 3) or 3,
        )
    if not questions:
        return {"status": "skipped", "reason": "no open question matched"}
    findings = []
    for question in questions:
        record = engine.run_question(connection, question, registry, context)
        if record.get("id"):
            engine.journal_finding(
                params.get("evidence_journal", DEFAULT_EVIDENCE_JOURNAL), record,
            )
        findings.append(record)
    return {
        "status": "success",
        "mode": "investigate",
        "pack_errors": errors,
        "findings": findings,
        "summary": [
            engine.compact_finding(item) if item.get("id") else item for item in findings
        ],
    }


def mode_decision(connection, params):
    finding_id = params.get("finding_id")
    decision = str(params.get("decision") or "").strip().lower()
    if not finding_id or decision not in {"accepted", "rejected", "deferred", "corrected"}:
        return {
            "status": "error",
            "error": "finding_id and decision (accepted|rejected|deferred|corrected) are required",
        }
    try:
        finding_number = int(finding_id)
    except (TypeError, ValueError, OverflowError):
        return {"status": "error", "error": "finding_id must be an integer"}
    drafts_dir = params.get("task_drafts_dir")
    if drafts_dir:
        resolved_drafts = within_roots(drafts_dir, _configured_output_roots())
        if resolved_drafts is None:
            return {
                "status": "error",
                "error": "task_drafts_dir is outside the trusted output roots",
            }
        drafts_dir = str(resolved_drafts)
    try:
        record = engine.record_decision(
            connection, finding_number, decision,
            option_id=params.get("option_id"), note=params.get("note"),
            source=str(params.get("source") or "human"),
            drafts_dir=drafts_dir,
        )
    except ValueError as exc:
        return {"status": "error", "error": str(exc)}
    if not record:
        return {"status": "error", "error": "finding not found"}
    watch = None
    if decision == "accepted" and as_bool(params.get("watch"), False):
        watch = engine.arm_watch(
            connection, record["subject"], record["analysis"],
            question_id=record.get("question_id"),
            note=params.get("note"), armed_by=str(params.get("source") or "human"),
            expires_days=engine.as_int(params.get("watch_days"), 180) or 180,
        )
    return {
        "status": "success",
        "mode": "record_decision",
        "finding": engine.compact_finding(record),
        "option_id": params.get("option_id"),
        "watch": watch,
        "follow_up_question": record.get("follow_up_question"),
        "follow_up_error": record.get("follow_up_error"),
        "drafted_task": record.get("drafted_task"),
        "executed_action": False,
        "message": (
            "Decision recorded. Nothing was executed automatically; a drafted study "
            "is written as status: template and runs only after a person promotes it."
        ),
    }


def mode_self_test(connection, params):
    errors = []
    packs, registry, context = load_environment(params, errors)
    integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
    journals = [str(path) for path in analyses.journal_paths(context["journal_dirs"], 12)]
    checks = {
        "sqlite_integrity": integrity,
        "analyses": sorted(registry),
        "packs": [{"name": pack["name"], "path": pack["path"]} for pack in packs],
        "pack_errors": errors,
        "journal_dirs": context["journal_dirs"],
        "journals_found": journals,
        "open_questions": len(engine.list_questions(connection, status=engine.QUESTION_OPEN)),
        "armed_watches": len(engine.armed_watches(connection)),
        "analysis_policy": engine.analysis_policy(connection),
    }
    installed = integrity == "ok" and bool(registry)
    return {
        "status": "success" if installed else "error",
        "mode": "self_test",
        "installed": installed,
        "operational_ready": installed and bool(journals or packs),
        "checks": checks,
        "next_action": (
            "none" if journals or packs else
            "point journal_dirs at a monitor journal or install a domain pack"
        ),
    }


def main():
    try:
        params = read_params()
        mode = str(params.get("mode") or "cycle").strip().lower().replace("-", "_")
        state_dir = params.get("state_dir") or DEFAULT_STATE_DIR
        safe_state_dir = _safe_state_dir(state_dir)
        if safe_state_dir is None:
            print(json.dumps({
                "status": "error",
                "error": "state_dir is outside the configured research state roots",
            }))
            return 1
        state_dir = str(safe_state_dir)
        connection = engine.connect(state_dir)
        if mode == "cycle":
            result = mode_cycle(connection, params)
        elif mode == "scan":
            result = mode_scan(connection, params)
        elif mode == "catalog":
            result = mode_catalog(params)
        elif mode == "investigate":
            result = mode_investigate(connection, params)
        elif mode == "questions":
            result = {
                "status": "success", "mode": mode,
                "questions": engine.list_questions(
                    connection, params.get("status"), params.get("subject"),
                    engine.as_int(params.get("limit"), 50) or 50,
                ),
            }
        elif mode == "findings":
            result = {
                "status": "success", "mode": mode,
                "findings": engine.list_findings(
                    connection, params.get("subject"), params.get("verdict"),
                    engine.as_int(params.get("limit"), 20) or 20,
                ),
            }
        elif mode == "reportable":
            result = {
                "status": "success", "mode": mode,
                "findings": [
                    engine.compact_finding(item) for item in engine.reportable_findings(
                        connection, params.get("subject"),
                        engine.as_int(params.get("limit"), 20) or 20,
                    )
                ],
            }
        elif mode == "prune":
            result = mode_prune(connection, params)
        elif mode == "study":
            # The standing studies' current answers: comparisons of periods and
            # sites, explained differences and record checks.
            result = {
                "status": "success", "mode": mode,
                "results": engine.study_results(connection, params.get("subject")),
            }
        elif mode == "notebook":
            result = {"status": "success", "mode": mode, "text": experiments.notebook(connection)}
        elif mode == "record_decision":
            result = mode_decision(connection, params)
        elif mode == "arm_watch":
            result = {
                "status": "success", "mode": mode,
                "watch": engine.arm_watch(
                    connection, str(params.get("subject") or "board"),
                    str(params.get("analysis") or ""),
                    question_id=params.get("question_id"),
                    note=params.get("note"),
                    expires_days=engine.as_int(params.get("watch_days"), 180) or 180,
                ),
            }
        elif mode == "policy":
            result = {
                "status": "success", "mode": mode,
                "policy": engine.refresh_policy(connection),
                "note": (
                    "Priority adjustment per analysis, from this board's own record. "
                    "An analysis is demoted, never silenced: one that stops running "
                    "can never earn its place back."
                ),
            }
        elif mode == "watches":
            result = {
                "status": "success", "mode": mode,
                "watches": engine.armed_watches(connection, params.get("subject")),
            }
        elif mode == "self_test":
            result = mode_self_test(connection, params)
        else:
            result = {"status": "error", "error": f"unsupported mode: {mode}"}
        print(engine.json_text(result))
        return 0 if result.get("status") in {"success", "skipped"} else 1
    except Exception as exc:
        print(engine.json_text({"status": "error", "error": str(exc)}))
        return 1


if __name__ == "__main__":
    sys.exit(main())
