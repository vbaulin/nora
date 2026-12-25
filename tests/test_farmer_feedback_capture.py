import importlib.util
import json
import os
import sys
from pathlib import Path
from unittest import mock


MODULE_PATH = (
    Path(__file__).resolve().parents[1]
    / "skills"
    / "farmer_feedback_capture"
    / "run.py"
)
SPEC = importlib.util.spec_from_file_location("farmer_feedback_capture", MODULE_PATH)
MODULE = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = MODULE
SPEC.loader.exec_module(MODULE)


def write_config(tmp_path, field_count=1):
    repo = tmp_path / "goidanich"
    repo.mkdir()
    fields = [
        {
            "id": f"field_{number}",
            "name": f"Camp {number}",
            "location": "Penedès",
        }
        for number in range(1, field_count + 1)
    ]
    (repo / "agent_config.yaml").write_text(
        json.dumps({"fields": fields}), encoding="utf-8"
    )
    return repo


def test_catalan_black_rot_false_alarm_uses_single_field_context(tmp_path):
    repo = write_config(tmp_path)
    with mock.patch.dict(os.environ, {"SKILL_REPO_PATH": str(repo)}, clear=False):
        draft, missing, question = MODULE.parse_raw_feedback(
            "Black rot: fals avís"
        )
    assert missing == []
    assert draft["field"] == "field_1"
    assert draft["disease"] == "black_rot"
    assert draft["feedback_type"] == "false_alarm"
    assert question.startswith("Confirmeu")


def test_black_rot_compatible_symptoms_use_disease_specific_feedback(tmp_path):
    repo = write_config(tmp_path)
    with mock.patch.dict(os.environ, {"SKILL_REPO_PATH": str(repo)}, clear=False):
        draft, missing, _ = MODULE.parse_raw_feedback(
            "Black rot: símptomes compatibles"
        )
    assert missing == []
    assert draft["disease"] == "black_rot"
    assert draft["feedback_type"] == "detected_black_rot"


def test_sloppy_multifield_reply_does_not_default_to_downy(tmp_path):
    repo = write_config(tmp_path, field_count=2)
    with mock.patch.dict(os.environ, {"SKILL_REPO_PATH": str(repo)}, clear=False):
        draft, missing, question = MODULE.parse_raw_feedback("cap símptoma")
    assert draft["field"] == ""
    assert draft["disease"] == ""
    assert draft["feedback_type"] == "clean_inspection"
    assert set(missing) == {"field", "disease"}
    assert question.startswith("Confirmeu")


def test_proactive_context_supplies_exact_field_and_disease(tmp_path):
    repo = write_config(tmp_path, field_count=2)
    with mock.patch.dict(os.environ, {
        "SKILL_REPO_PATH": str(repo),
        "SKILL_FIELD": "field_2",
        "SKILL_DISEASE": "black_rot",
    }, clear=False):
        draft, missing, question = MODULE.parse_raw_feedback("cap símptoma")
    assert missing == []
    assert draft["field"] == "field_2"
    assert draft["disease"] == "black_rot"
    assert draft["feedback_type"] == "clean_inspection"
    assert question.startswith("Confirmeu")


# A Thursday morning in the season, in a zone two hours ahead of UTC.
NOW = "2026-05-14T09:30:00+02:00"


def parse(tmp_path, text, **env):
    repo = write_config(tmp_path)
    settings = {"SKILL_REPO_PATH": str(repo), "SKILL_NOW": NOW}
    settings.update({f"SKILL_{key.upper()}": value for key, value in env.items()})
    with mock.patch.dict(os.environ, settings, clear=False):
        return MODULE.parse_raw_feedback(text)


def test_the_day_the_farmer_named_is_shown_before_saving(tmp_path):
    draft, missing, question = parse(tmp_path, "Míldiu: ahir vaig veure símptomes compatibles")
    assert missing == []
    assert (draft["observed_day"], draft["observed_at_source"]) == ("2026-05-13", "stated")
    assert question.endswith("Dia: dimecres 13/05/2026 (heu dit «ahir»).")
    assert MODULE.observation_env(draft) == {
        "SKILL_OBSERVED_AT_SOURCE": "stated", "SKILL_OBSERVED_AT": "2026-05-13",
    }


def test_when_no_day_is_named_the_farmer_sees_that_today_is_assumed(tmp_path):
    draft, missing, question = parse(tmp_path, "Míldiu: cap símptoma")
    assert missing == []
    assert (draft["observed_day"], draft["observed_at_source"]) == ("2026-05-14", "assumed")
    assert "Dia: avui, dijous 14/05/2026. No heu dit cap dia" in question
    # The record keeps its own clock, and is told that the day was only shown.
    assert MODULE.observation_env(draft) == {"SKILL_OBSERVED_AT_SOURCE": "message_day"}


def test_today_said_aloud_keeps_the_record_s_own_clock(tmp_path):
    draft, _, _ = parse(tmp_path, "Míldiu: avui he vist símptomes compatibles")
    assert MODULE.observation_env(draft) == {"SKILL_OBSERVED_AT_SOURCE": "stated"}


def test_two_days_in_one_message_are_asked_about(tmp_path):
    draft, missing, question = parse(tmp_path, "Míldiu: abans-d'ahir net i avui símptomes compatibles")
    assert "observation_day" in missing
    assert draft["observed_day"] is None
    assert "Quin dia va ser?" in question


def test_a_treatment_shows_its_day_too(tmp_path):
    draft, _, question = parse(tmp_path, "Míldiu: tractament aplicat dimarts, 2 kg/ha de coure")
    assert draft["feedback_type"] == "treatment"
    assert draft["observed_day"] == "2026-05-12"
    assert "Dia: dimarts 12/05/2026 (heu dit «dimarts»)." in question


def test_the_day_given_by_the_caller_wins(tmp_path):
    draft, _, question = parse(tmp_path, "Míldiu: cap símptoma", observed_at="2026-05-10")
    assert (draft["observed_day"], draft["observed_at_source"]) == ("2026-05-10", "given")
    assert "Dia: diumenge 10/05/2026." in question
    assert MODULE.observation_env(draft) == {
        "SKILL_OBSERVED_AT_SOURCE": "given", "SKILL_OBSERVED_AT": "2026-05-10",
    }


def test_the_confirmed_record_is_told_its_day(tmp_path, capsys):
    repo = write_config(tmp_path)
    sent = {}

    def recorder(extra):
        sent.update(extra)
        return {"ok": True, "returncode": 0, "stdout": {}, "stderr": ""}

    settings = {
        "SKILL_REPO_PATH": str(repo), "SKILL_NOW": NOW, "SKILL_CONFIRMED": "true",
        "SKILL_RAW_TEXT": "Míldiu: ahir vaig veure símptomes compatibles",
    }
    with mock.patch.dict(os.environ, settings, clear=False), \
            mock.patch.object(MODULE, "run_vineyard_risk", recorder):
        MODULE.main()
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "success"
    assert out["draft"]["observed_day"] == "2026-05-13"
    assert (sent["SKILL_OBSERVED_AT"], sent["SKILL_OBSERVED_AT_SOURCE"]) == ("2026-05-13", "stated")
    # An inspection result carries no treatment details.
    for key in ("AREA", "METHOD", "WATER_VOLUME", "TARGET", "TREATMENT_TYPE", "PRODUCTS_JSON"):
        assert sent[f"SKILL_{key}"] == "", key


def test_an_unsettled_day_blocks_the_write_even_when_confirmed(tmp_path, capsys):
    repo = write_config(tmp_path)
    settings = {
        "SKILL_REPO_PATH": str(repo), "SKILL_NOW": NOW, "SKILL_CONFIRMED": "true",
        "SKILL_RAW_TEXT": "Míldiu: abans-d'ahir net i avui símptomes compatibles",
    }
    with mock.patch.dict(os.environ, settings, clear=False), \
            mock.patch.object(MODULE, "run_vineyard_risk", side_effect=AssertionError("must not write")):
        MODULE.main()
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "needs_confirmation" and "observation_day" in out["missing"]


def test_without_the_shared_skill_feedback_is_taken_as_before(tmp_path):
    with mock.patch.object(MODULE, "observation_time", lambda: None):
        draft, missing, question = parse(tmp_path, "Míldiu: ahir vaig veure símptomes compatibles")
    assert missing == []
    assert "observed_day" not in draft and "Dia:" not in question
    assert MODULE.observation_env(draft) == {}


def run_record_wrapper(tmp_path, stub):
    """The vineyard wrapper against a stand-in field repository."""
    import subprocess

    repo = tmp_path / "field_repo"
    repo.mkdir()
    (repo / "record_feedback.py").write_text(stub, encoding="utf-8")
    env = {key: value for key, value in os.environ.items() if not key.startswith("SKILL_")}
    env.update({
        "SKILL_MODE": "record_feedback", "SKILL_REPO_PATH": str(repo), "SKILL_FIELD": "field_1",
        "SKILL_FEEDBACK_TYPE": "clean_inspection", "SKILL_OBSERVED_AT": "2026-05-13",
        "SKILL_OBSERVED_AT_SOURCE": "stated", "SKILL_SKIP_DASHBOARD_UPDATE": "true",
        "SKILL_SKIP_SUPABASE": "true",
    })
    wrapper = MODULE_PATH.parents[1] / "vineyard_disease_risk" / "run.sh"
    out = subprocess.run(["sh", str(wrapper)], env=env, capture_output=True, text=True)
    return json.loads(out.stdout)["result"]["recorded"]["cmd"]


def test_the_wrapper_says_where_the_day_came_from_only_to_a_repository_that_asks(tmp_path):
    echo = "import json, sys\nprint(json.dumps({'argv': sys.argv[1:]}))\n"
    newer = run_record_wrapper(tmp_path / "a", "# understands --observed-at-source\n" + echo) \
        if (tmp_path / "a").mkdir() is None else None
    older = run_record_wrapper(tmp_path / "b", echo) if (tmp_path / "b").mkdir() is None else None
    assert newer[newer.index("--observed-at") + 1] == "2026-05-13"
    assert newer[newer.index("--observed-at-source") + 1] == "stated"
    assert "--observed-at" in older and "--observed-at-source" not in older


STRICT_FIELD_REPOSITORY = """# A stand-in with the field repository's contract: it understands
# --observed-at-source, and refuses treatment details with an inspection.
import json, sys
argv = sys.argv[1:]
treatment_only = ("--product", "--products-json", "--dose", "--method", "--target",
                  "--treatment-type", "--area", "--water-volume")
if "treatment" not in argv and any(option in argv for option in treatment_only):
    sys.stderr.write("error: treatment details can only be used with a treatment\\n")
    sys.exit(2)
print(json.dumps({"recorded": True, "argv": argv}))
"""


def test_a_confirmed_inspection_reply_is_recorded_end_to_end(tmp_path):
    """The whole chain: the farmer's words, the vineyard wrapper, the field repository."""
    import subprocess

    repo = write_config(tmp_path)
    (repo / "record_feedback.py").write_text(STRICT_FIELD_REPOSITORY, encoding="utf-8")
    env = {key: value for key, value in os.environ.items() if not key.startswith("SKILL_")}
    env.update({
        "SKILL_REPO_PATH": str(repo), "SKILL_NOW": NOW, "SKILL_CONFIRMED": "true",
        "SKILL_RAW_TEXT": "Míldiu: ahir cap símptoma",
        "SKILL_SKIP_DASHBOARD_UPDATE": "true", "SKILL_SKIP_SUPABASE": "true",
    })
    out = subprocess.run(
        ["sh", str(MODULE_PATH.with_name("run.sh"))], env=env, capture_output=True, text=True,
    )
    result = json.loads(out.stdout)
    assert result["status"] == "success", result
    argv = result["recorded"]["stdout"]["result"]["recorded"]["stdout"]["argv"]
    assert "clean_inspection" in argv and "--target" not in argv
    assert argv[argv.index("--observed-at") + 1] == "2026-05-13"
    assert argv[argv.index("--observed-at-source") + 1] == "stated"
