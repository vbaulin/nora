"""Compost, manure and fertilizer are soil work, not plant protection.

A plant-protection treatment has a product from the catalogue and the field
repository's season rule. Compost has neither: a grower spreads it in winter.
"I applied compost" read as a treatment by its verb alone, and then met both.
"""
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def load(name, relative):
    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


AGENT = load("proactive_field_agent_compost", "skills/proactive_field_agent/run.py")
CAPTURE = load("farmer_feedback_capture_compost", "skills/farmer_feedback_capture/run.py")

RECORDER = """import json, os, sys
with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "calls.log"), "a") as log:
    log.write(json.dumps(sys.argv) + "\\n")
print(json.dumps({"recorded": True}))
"""


def vineyard(tmp_path):
    repo = tmp_path / "field_repo"
    (repo / "results").mkdir(parents=True)
    config = {
        "board": {"id": "board_test", "preferred_language": "ca"},
        "notifications": {"language": "ca"},
        "fields": [
            {"id": f"parcel_{n}", "name": f"N{n} Chardonnay", "location": "La Granada", "metadata": {"block": f"N{n}"}}
            for n in (1, 2)
        ],
    }
    (repo / "agent_config.yaml").write_text(json.dumps(config), encoding="utf-8")
    (repo / "record_feedback.py").write_text(RECORDER, encoding="utf-8")
    with sqlite3.connect(repo / "goidanich.db") as db:
        db.execute(
            "CREATE TABLE farmer_feedback(timestamp TEXT, feedback_type TEXT, grade REAL, "
            "severity REAL, notes TEXT, metadata TEXT, field_id TEXT, disease_id TEXT)"
        )
    return repo


@pytest.mark.parametrize("text, expected", [
    ("he posat compost a N1 el 10 de febrer", "fertilization"),
    ("he aplicat compost a N1 el 10/02", "fertilization"),
    ("aplicado estiércol en febrero", "fertilization"),
    ("hem escampat fems a totes les parcel·les", "fertilization"),
    ("adobat amb compost", "fertilization"),
    ("spread manure in January", "fertilization"),
    # A plant-protection product makes it a treatment, with or without compost beside it.
    ("he aplicat coure 2 kg/ha", "treatment"),
    ("aplicado azufre", "treatment"),
    ("abonat i tractat amb sofre", "treatment"),
    ("he aplicat compost i coure", "treatment"),
    # "Applied" alone still reads as a treatment, as before.
    ("he aplicat el producte ahir", "treatment"),
    ("poda feta a N2", "pruning"),
])
def test_what_operation_a_sentence_is_about(text, expected):
    assert AGENT.infer_operation_type(text) == expected


def test_compost_is_kept_on_any_day_of_the_year(tmp_path):
    repo = vineyard(tmp_path)
    connection = AGENT.connect_db(str(tmp_path / "state"))
    configured = AGENT.field_profiles(str(repo))
    AGENT.save_profiles(connection, configured)
    AGENT.profile_facts(connection, configured)
    said = {"raw_text": "he aplicat compost a N1 el 10 de febrer", "field": "parcel_1", "occurred_at": "2027-02-10"}
    draft = AGENT.mode_operation(connection, dict(said), force_draft=True)
    assert draft["status"] == "confirmation_required" and draft["written"] is False
    assert draft["draft"]["operation_type"] == "fertilization"
    assert connection.execute("SELECT COUNT(*) FROM operations").fetchone()[0] == 0
    done = AGENT.mode_operation(connection, {**said, "confirmed": True})
    assert done["status"] == "success" and done["written"] is True
    [(kind, day, field)] = connection.execute(
        "SELECT operation_type, occurred_at, field_id FROM operations"
    ).fetchall()
    assert (kind, day[:10], field) == ("fertilization", "2027-02-10", "parcel_1")


def capture(repo, text, **environment):
    env = {key: value for key, value in os.environ.items() if not key.startswith("SKILL_")}
    env.update({
        "SKILL_REPO_PATH": str(repo), "SKILL_NOW": "2027-02-12T09:30:00+01:00",
        "SKILL_TIMEZONE": "Europe/Madrid", "SKILL_RAW_TEXT": text, **environment,
    })
    out = subprocess.run(
        ["sh", str(ROOT / "skills" / "farmer_feedback_capture" / "run.sh")],
        env=env, capture_output=True, text=True,
    )
    return json.loads(out.stdout)


@pytest.mark.parametrize("text", [
    "he aplicat compost a N1 el 10/02",
    "compost a N1 el 10 de febrer",
    "aplicado estiércol en N2",
])
def test_the_feedback_skill_hands_compost_to_the_field_agent(tmp_path, text):
    repo = vineyard(tmp_path)
    for confirmed in ("false", "true"):
        result = capture(repo, text, SKILL_CONFIRMED=confirmed)
        assert result["status"] == "redirect", result
        assert (result["route"], result["next_mode"]) == ("proactive-field-agent", "draft_operation")
        assert result["operation_type"] == "fertilization" and result["written"] is False
        assert result["raw_text"] == text
    # Nothing reached the field repository's recorder, confirmed or not.
    assert not (repo / "calls.log").exists()


@pytest.mark.parametrize("text, feedback_type", [
    ("he aplicat coure 2 kg/ha a N1 el 10/04", "treatment"),
    ("abonat i tractat amb sofre a N1", "treatment"),
    ("primeres taques a N2 després d'abonar", "detected_mildew"),
    ("revisat ahir després d'abonar, tot net", "clean_inspection"),
])
def test_a_treatment_or_an_observation_stays_with_the_feedback_skill(tmp_path, text, feedback_type):
    repo = vineyard(tmp_path)
    result = capture(repo, text)
    assert result["status"] == "needs_confirmation", result
    assert result["draft"]["feedback_type"] == feedback_type
    assert CAPTURE.soil_amendment_only(text) is False
