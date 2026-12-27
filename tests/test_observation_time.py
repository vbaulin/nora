"""When did it happen: the day a person's words are about."""

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest


MODULE_PATH = Path(__file__).resolve().parents[1] / "skills" / "observation_time" / "run.py"
SPEC = importlib.util.spec_from_file_location("observation_time", MODULE_PATH)
MODULE = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = MODULE
SPEC.loader.exec_module(MODULE)

# A Thursday morning, in a zone two hours ahead of UTC.
NOW = "2026-05-14T09:30:00+02:00"


def said(text, now=NOW, **more):
    return MODULE.resolve(text, now, **more)


@pytest.mark.parametrize("text, day", [
    ("ahir vaig veure taques a la parcel·la", "2026-05-13"),
    ("ayer por la mañana vi manchas", "2026-05-13"),
    ("saw spots yesterday", "2026-05-13"),
    ("abans-d'ahir vam trafegar", "2026-05-12"),
    ("abans d’ahir vam trafegar", "2026-05-12"),
    ("anteayer lo vimos", "2026-05-12"),
    ("the day before yesterday", "2026-05-12"),
    ("fa tres dies", "2026-05-11"),
    ("hace 3 días trasegamos el depósito 3", "2026-05-11"),
    ("two days ago", "2026-05-12"),
    ("fa una setmana", "2026-05-07"),
    ("fa quinze dies", "2026-04-29"),
    ("a couple of days ago", "2026-05-12"),
    ("el martes", "2026-05-12"),
    ("dimarts vaig tractar", "2026-05-12"),
    ("on Monday we racked tank 4", "2026-05-11"),
    ("last Thursday", "2026-05-07"),
    ("el jueves pasado", "2026-05-07"),
    ("dijous passat", "2026-05-07"),
    ("avui dijous he vist taques", "2026-05-14"),
    ("esta mañana estaba limpio", "2026-05-14"),
    ("el 12 de maig", "2026-05-12"),
    ("12 de mayo de 2025", "2025-05-12"),
    ("on May 12 I saw spots", "2026-05-12"),
    ("12th of May", "2026-05-12"),
    ("12/05 net", "2026-05-12"),
    ("el 3/5 vaig sulfatar", "2026-05-03"),
    ("12/05/2026", "2026-05-12"),
    ("12.05.26", "2026-05-12"),
    ("2026-05-12", "2026-05-12"),
    ("el 20 de desembre", "2025-12-20"),
])
def test_the_day_the_person_named(text, day):
    result = said(text)
    assert (result["source"], result["day"]) == ("stated", day), result
    assert result["observed_at"] == day and result["precision"] == "day"
    assert result["needs_question"] is False


@pytest.mark.parametrize("text", [
    "cap símptoma",
    "sprayed 0.8 ha with 2 kg copper and 1.5 L sulfur",
    "tank 3/4 full",
    "depósito 1/2 lleno",
    "tank 4 may need racking",
    "it may 2 times fail",
    "dilució 1:50",
    "grau 2 a la parcel·la 3",
    "lo veré el próximo lunes",
    "dilluns que ve ho mirarem",
    "N1 Chardonnay net",
])
def test_nothing_is_read_into_words_that_name_no_day(text):
    result = said(text)
    assert result["source"] == "assumed", result
    assert result["day"] == "2026-05-14" and result["is_message_day"] is True
    assert result["precision"] == "message"
    assert result["observed_at"] == "2026-05-14T09:30:00+02:00"


def test_several_days_are_asked_about_not_chosen():
    result = said("abans-d'ahir vaig tractar i avui he vist taques")
    assert result["source"] == "ambiguous" and result["needs_question"] is True
    assert result["day"] is None and result["observed_at"] is None
    assert [item["day"] for item in result["candidates"]] == ["2026-05-12", "2026-05-14"]
    assert "Quin dia va ser?" in MODULE.line(result, "ca")


def test_the_same_day_said_twice_is_one_day():
    result = said("ahir, dimecres, vaig veure taques")
    assert (result["source"], result["day"]) == ("stated", "2026-05-13")


def test_a_day_that_has_not_come_is_asked_about():
    result = said("el 30/12 ho mirarem", now="2026-12-25T09:30:00+01:00")
    assert result["source"] == "ambiguous" and result["candidates"][0]["future"] is True
    assert "aún no ha llegado" in MODULE.line(result, "es")
    assert said("2027-01-03")["source"] == "ambiguous"
    # Saying the same future day more than once is still one day that has not come.
    twice = said("el 20/05 o el 20 de mayo", now="2026-05-12T10:00:00+02:00")
    assert twice["source"] == "ambiguous" and twice["needs_question"] is True


def test_a_past_and_a_future_day_together_are_asked_about():
    result = said("ayer o el 20/05", now="2026-05-12T10:00:00+02:00")
    assert result["source"] == "ambiguous" and result["needs_question"] is True
    assert result["day"] is None and result["observed_at"] is None
    assert [(item["day"], item["future"]) for item in result["candidates"]] == [
        ("2026-05-11", False),
        ("2026-05-20", True),
    ]
    line = MODULE.line(result, "es")
    assert "11/05/2026" in line and "20/05/2026" in line
    assert "aún no ha llegado" not in line
    assert said("ahir o el 20 de maig", now="2026-05-12T10:00:00+02:00")["source"] == "ambiguous"


def test_a_clock_time_is_kept_only_when_it_is_plainly_one():
    result = said("racked tank 4 on Monday at 10:30")
    assert result["observed_at"] == "2026-05-11T10:30:00+02:00" and result["precision"] == "minute"
    assert said("fa quinze dies vam trafegar a les 9 h")["observed_at"] == "2026-04-29T09:00:00+02:00"
    assert said("ayer 10h30")["observed_at"] == "2026-05-13T10:30:00+02:00"
    # Ten of anything, a dilution, two times: the day is all that is known.
    for text in ("ahir a les 10 parcel·les", "ahir dilució 1:50", "ayer a las 8 h y a las 17 h"):
        assert said(text)["precision"] == "day", text
    # A time later today than the message cannot have been seen yet.
    assert said("avui a les 18 h")["precision"] == "day"


def test_the_day_follows_the_person_s_clock_not_utc():
    # Half past midnight in Madrid is still the day before in UTC.
    late = said("ahir", now="2026-05-13T22:30:00+00:00", timezone="Europe/Madrid")
    assert late["day"] == "2026-05-13" and late["message_at"].startswith("2026-05-14T00:30:00")
    assert said("avui", now="2026-05-13T22:30:00+00:00", timezone="Europe/Madrid")["day"] == "2026-05-14"


def test_an_unknown_timezone_is_an_error():
    with pytest.raises(ValueError, match="timezone"):
        said("ahir", timezone="Not/AZone")
    env = {key: value for key, value in os.environ.items() if not key.startswith("SKILL_")}
    env.update({"SKILL_TEXT": "ahir", "SKILL_NOW": NOW, "SKILL_TIMEZONE": "Not/AZone"})
    out = subprocess.run(
        [str(MODULE_PATH.with_name("run.sh"))], env=env, capture_output=True, text=True,
    )
    assert out.returncode == 1
    result = json.loads(out.stdout)
    assert result["status"] == "error"
    assert "timezone" in result["message"].lower()


def test_a_day_passed_by_the_caller_wins_and_says_so():
    result = said("cap símptoma", explicit="2026-05-10")
    assert (result["source"], result["day"], result["precision"]) == ("given", "2026-05-10", "day")
    moment = said("", explicit="2026-05-10T08:15:00+00:00")
    assert moment["observed_at"] == "2026-05-10T10:15:00+02:00" and moment["precision"] == "minute"
    # A value that is no date is not trusted; the words decide.
    assert said("ahir", explicit="last week")["source"] == "stated"


def test_a_given_day_that_the_words_also_name_is_the_person_s_own():
    """A draft is confirmed later; "yesterday" must still mean the day first shown."""
    after_midnight = "2026-05-15T00:10:00+02:00"
    kept = said("ahir vaig veure taques", now=after_midnight, explicit="2026-05-13")
    assert (kept["source"], kept["day"]) == ("given", "2026-05-13")
    same = said("ahir vaig veure taques", explicit="2026-05-13")
    assert (same["source"], same["day"], same["matched"]) == ("stated", "2026-05-13", ["ahir"])


def test_the_line_shown_to_the_person():
    assert MODULE.line(said("ahir vaig veure taques"), "ca") == "Dia: dimecres 13/05/2026 (heu dit «ahir»)."
    assert MODULE.line(said("vi manchas el martes pasado"), "es") == (
        "Día: martes 12/05/2026 (ha dicho «martes pasado»)."
    )
    assert MODULE.line(said("racked tank 4 on Monday at 10:30"), "en") == (
        'Day: Monday 11 May 2026 at 10:30 (you said "Monday").'
    )
    assert MODULE.line(said("cap símptoma"), "ca") == (
        "Dia: avui, dijous 14/05/2026. No heu dit cap dia; si va ser un altre, digueu-lo."
    )
    assert MODULE.line(said("", explicit="2026-05-10"), "es") == "Día: domingo 10/05/2026."
    # An unknown language is answered in English rather than not at all.
    assert MODULE.line(said("gestern"), "de").startswith("Day: today, Thursday 14 May 2026.")


def test_the_language_is_guessed_from_the_words():
    assert MODULE.guess_language("ahir vaig veure taques") == "ca"
    assert MODULE.guess_language("vi manchas el martes pasado") == "es"
    assert MODULE.guess_language("racked tank 4 on Monday") == "en"


def test_the_skill_runs_from_its_environment_alone():
    env = {key: value for key, value in os.environ.items() if not key.startswith("SKILL_")}
    env.update({"SKILL_TEXT": "trasegamos el depósito 3 hace tres días", "SKILL_NOW": "2026-10-08T17:20:00+02:00"})
    out = subprocess.run(
        [str(MODULE_PATH.with_name("run.sh"))], env=env, capture_output=True, text=True, check=True,
    )
    result = json.loads(out.stdout)
    assert result["status"] == "success"
    assert result["result"]["day"] == "2026-10-05" and result["result"]["language"] == "es"
    assert result["result"]["line"] == "Día: lunes 05/10/2026 (ha dicho «hace tres días»)."


def test_vineyard_words_do_not_change_the_day():
    result = said("ahir vaig veure mildiu al vinyet amb sqlite i supabase")
    assert (result["source"], result["day"]) == ("stated", "2026-05-13")


def test_it_runs_from_an_empty_directory_without_application_context(tmp_path):
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(tmp_path),
        "PYTHONUTF8": "1",
        "SKILL_TEXT": "ahir vaig veure taques a la vinya",
        "SKILL_NOW": NOW,
    }
    out = subprocess.run(
        [str(MODULE_PATH.with_name("run.sh"))], cwd=tmp_path, env=env,
        capture_output=True, text=True, check=True,
    )
    result = json.loads(out.stdout)
    assert result["status"] == "success"
    assert result["result"]["day"] == "2026-05-13"
    assert list(tmp_path.iterdir()) == []
