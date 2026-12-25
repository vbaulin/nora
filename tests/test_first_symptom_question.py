"""The weekly question for the day downy mildew first showed.

A model that times infections from weather can only be checked against the
day a grower saw the first oil spots, with the clean inspections and the
treatments before it. The board asks for them: one message a week for the
whole vineyard, in season, until each field's first spots are on record. An
answer is written once for every field it covers.
"""
import datetime as dt
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from unittest import mock

import pytest

ROOT = Path(__file__).resolve().parents[1]


def load(name, relative):
    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


AGENT = load("proactive_field_agent", "skills/proactive_field_agent/run.py")
CAPTURE = load("farmer_feedback_capture", "skills/farmer_feedback_capture/run.py")

SEASON_GATE = (
    "import datetime as dt\n"
    "def active_season_window(day, task=None, field=None):\n"
    "    year = dt.date.fromisoformat(str(day)[:10]).year\n"
    "    return {'start': dt.date(year, 4, 1), 'end': dt.date(year, 9, 30)}\n"
)
MONDAY = "2027-04-05"
PARCELS = [f"parcel_{number}" for number in range(1, 6)]


def vineyard(tmp_path, parcels=5, language="ca", season=True, notifications=None):
    repo = tmp_path / "field_repo"
    (repo / "results").mkdir(parents=True)
    if parcels == 1:
        fields = [{"id": "only_field", "name": "Camp Nord", "location": "El Vendrell"}]
    else:
        fields = [
            {
                "id": f"parcel_{number}", "name": f"N{number} Chardonnay", "location": "La Granada",
                "metadata": {"block": f"N{number}"},
            }
            for number in range(1, parcels + 1)
        ]
    config = {
        "board": {"id": "board_test", "preferred_language": language},
        "notifications": {"language": language, **(notifications or {})},
        "fields": fields,
    }
    (repo / "agent_config.yaml").write_text(json.dumps(config), encoding="utf-8")
    if season:
        (repo / "season_gate.py").write_text(SEASON_GATE, encoding="utf-8")
    with sqlite3.connect(repo / "goidanich.db") as db:
        db.execute(
            "CREATE TABLE farmer_feedback(timestamp TEXT, feedback_type TEXT, grade REAL, "
            "severity REAL, notes TEXT, metadata TEXT, field_id TEXT, disease_id TEXT)"
        )
    return repo


def board(tmp_path, **options):
    repo = vineyard(tmp_path, **options)
    state = tmp_path / "state"
    connection = AGENT.connect_db(str(state))

    def params(today=MONDAY, **extra):
        return {"repo_path": str(repo), "state_dir": str(state), "today": today, **extra}

    return repo, connection, params


def tick(connection, params):
    """One scheduled run, without the disease investigations it also does."""
    with mock.patch.object(AGENT, "run_field_investigations", return_value=[]):
        return AGENT.mode_observe(connection, params, create=True)


def questions(result):
    return [item for item in result["proposals"] if item["kind"] == AGENT.FIRST_SYMPTOM_KIND]


def answer(repo, field_id, feedback_type, day, written=None, disease="downy_mildew"):
    """A record as the field repository stores it."""
    written = written or (dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=1)).isoformat()
    metadata = {"recorded_at": written, "observed_at_source": "stated"}
    with sqlite3.connect(repo / "goidanich.db") as db:
        db.execute(
            "INSERT INTO farmer_feedback VALUES(?,?,?,?,?,?,?,?)",
            (f"{day}T00:00:00+00:00", feedback_type, None, None, "", json.dumps(metadata), field_id, disease),
        )


def test_the_question_for_a_vineyard_of_five_parcels_reads_as_agreed(tmp_path):
    repo, connection, params = board(tmp_path)
    [question] = questions(tick(connection, params(today="2027-05-10")))
    assert question["message"] == (
        "Míldiu · La Granada (N1–N5)\n"
        "Heu vist ja les primeres taques d'oli aquesta campanya?\n"
        "\n"
        "Responeu, per exemple:\n"
        "  «primeres taques dimarts a N2»\n"
        "  «revisat ahir, tot net»\n"
        "  «tractament el 07/05 amb coure 2 kg/ha, totes les parcel·les»\n"
        "  «no he revisat»"
    )
    assert question["title"] == "Míldiu · La Granada (N1–N5)"
    assert question["requires_confirmation"] and question["target"] == "farmer"
    assert question["priority"] >= AGENT.DEFAULT_NOTIFICATION_THRESHOLD
    asked = AGENT.first_symptom_question_of(question)
    assert asked["fields"] == PARCELS and asked["disease"] == "downy_mildew" and asked["week"] == "2027-W19"


def test_the_first_question_of_a_season_names_no_day_before_it(tmp_path):
    """Monday 5 April 2027: last Tuesday was 30 March, and a record of that day is refused."""
    repo, connection, params = board(tmp_path)
    [question] = questions(tick(connection, params()))
    assert question["message"].splitlines()[4:] == [
        "  «primeres taques dijous a N2»",
        "  «revisat ahir, tot net»",
        "  «tractament el 02/04 amb coure 2 kg/ha, totes les parcel·les»",
        "  «no he revisat»",
    ]
    assert AGENT.first_symptom_question_of(question)["week"] == "2027-W14"


def test_the_first_question_waits_for_the_first_monday_in_season(tmp_path):
    """1 April 2027 is a Thursday: that is a season opening, not a missed Monday."""
    repo, connection, params = board(tmp_path)
    for day in ("2027-04-01", "2027-04-02", "2027-04-03", "2027-04-04"):
        assert questions(tick(connection, params(today=day))) == [], day
    assert len(questions(tick(connection, params()))) == 1


@pytest.mark.parametrize("language", ["ca", "es", "en"])
@pytest.mark.parametrize("year", range(2027, 2034))
def test_on_its_first_day_every_example_is_an_answer_the_season_rule_keeps(tmp_path, language, year):
    opening = dt.date(year, 4, 1)
    monday = opening + dt.timedelta(days=(7 - opening.weekday()) % 7)
    repo = vineyard(tmp_path, language=language)
    profiles = AGENT.field_profiles(str(repo))
    shown = AGENT.render_first_symptom_question(language, profiles, [], monday, opening)["examples"]
    kinds = ["detected_mildew", "clean_inspection", "treatment", "not_inspected"]
    for example, feedback_type in zip(shown, kinds):
        draft, _, _ = read_answer(repo, example, now=f"{monday.isoformat()}T09:30:00+02:00")
        assert draft["feedback_type"] == feedback_type, example
        assert opening.isoformat() <= draft["observed_day"] <= monday.isoformat(), (example, draft["observed_day"])


def test_it_states_no_risk_and_predicts_nothing(tmp_path):
    repo, connection, params = board(tmp_path)
    [question] = questions(tick(connection, params()))
    lowered = question["message"].lower()
    for word in ("risc", "alerta", "previsió", "infecci", "probab", "%"):
        assert word not in lowered


def test_one_field_gets_the_question_without_parcel_names(tmp_path):
    repo, connection, params = board(tmp_path, parcels=1)
    [question] = questions(tick(connection, params(today="2027-05-10")))
    assert question["message"].splitlines()[0] == "Míldiu · El Vendrell"
    assert "  «primeres taques dimarts»" in question["message"]
    assert "  «tractament el 07/05 amb coure 2 kg/ha»" in question["message"]
    assert "parcel·les" not in question["message"]


def test_it_is_asked_once_a_week_from_monday(tmp_path):
    repo, connection, params = board(tmp_path)
    assert len(questions(tick(connection, params()))) == 1
    for later in ("2027-04-05", "2027-04-06", "2027-04-08", "2027-04-11"):
        assert questions(tick(connection, params(today=later))) == []
    [second] = questions(tick(connection, params(today="2027-04-12")))
    assert AGENT.first_symptom_question_of(second)["week"] == "2027-W15"
    statuses = [row["status"] for row in connection.execute(
        "SELECT status FROM proposals WHERE kind=? ORDER BY id", (AGENT.FIRST_SYMPTOM_KIND,),
    )]
    # Last week's question, never answered, has made way for this week's.
    assert statuses == ["completed", "pending"]


@pytest.mark.parametrize("day, asked", [
    ("2027-04-06", True),    # Tuesday: the board was off on Monday
    ("2027-04-08", True),    # Thursday: the last day the week's question is still put
    ("2027-04-09", False),   # Friday: too close to the next one
    ("2027-04-11", False),   # Sunday
])
def test_a_board_that_missed_monday_still_asks_until_thursday(tmp_path, day, asked):
    repo, connection, params = board(tmp_path)
    assert bool(questions(tick(connection, params(today=day)))) is asked


@pytest.mark.parametrize("day", ["2027-03-29", "2027-10-04", "2026-12-28"])
def test_nothing_is_asked_outside_the_season(tmp_path, day):
    assert dt.date.fromisoformat(day).weekday() == 0
    repo, connection, params = board(tmp_path)
    assert questions(tick(connection, params(today=day))) == []


def test_a_season_that_cannot_be_read_is_no_licence_to_ask_all_year(tmp_path):
    repo, connection, params = board(tmp_path, season=False)
    assert questions(tick(connection, params())) == []


def test_the_configuration_can_switch_it_off(tmp_path):
    repo, connection, params = board(tmp_path, notifications={"first_symptom_question": False})
    assert questions(tick(connection, params())) == []
    assert questions(tick(connection, params(first_symptom_question=True)))


def test_a_parcel_with_its_first_spots_on_record_is_no_longer_asked_about(tmp_path):
    repo, connection, params = board(tmp_path)
    tick(connection, params())
    answer(repo, "parcel_2", "detected_mildew", "2027-04-08")
    answer(repo, "parcel_4", "clean_inspection", "2027-04-08")
    [question] = questions(tick(connection, params(today="2027-04-12")))
    lines = question["message"].splitlines()
    assert lines[0] == "Míldiu · La Granada (N1, N3–N5)"
    assert lines[2] == "Ja anotades: N2 (08/04)."
    assert "  «primeres taques dimarts a N3»" in lines
    assert AGENT.first_symptom_question_of(question)["fields"] == [
        "parcel_1", "parcel_3", "parcel_4", "parcel_5",
    ]


def test_when_every_parcel_has_its_first_spots_the_question_stops(tmp_path):
    repo, connection, params = board(tmp_path)
    for field_id in PARCELS:
        answer(repo, field_id, "grade_2", "2027-04-20")
    assert questions(tick(connection, params(today="2027-04-26"))) == []


def test_spots_of_another_disease_or_another_year_do_not_stop_it(tmp_path):
    repo, connection, params = board(tmp_path)
    answer(repo, "parcel_2", "detected_mildew", "2027-04-02", disease="powdery_mildew")
    answer(repo, "parcel_3", "detected_mildew", "2026-06-02")
    [question] = questions(tick(connection, params()))
    assert AGENT.first_symptom_question_of(question)["fields"] == PARCELS


def test_an_answer_written_after_the_question_closes_it_whatever_day_it_is_about(tmp_path):
    repo, connection, params = board(tmp_path)
    [question] = questions(tick(connection, params()))
    # Written before the question was put: not its answer.
    answer(repo, "parcel_1", "clean_inspection", "2027-04-03", written="2026-01-01T00:00:00+00:00")
    AGENT.mode_observe(connection, params(), create=False)
    assert AGENT.proposal_by_id(connection, question["id"])["status"] == "pending"
    # Written now, about a day before the question: its answer.
    answer(repo, "parcel_3", "clean_inspection", "2027-04-04")
    observed = AGENT.mode_observe(connection, params(), create=False)
    assert question["id"] in observed["operations"]["reconciled_proposals"]
    assert AGENT.proposal_by_id(connection, question["id"])["status"] == "completed"
    # Answered or not, the same week is not asked twice.
    assert questions(tick(connection, params(today="2027-04-06"))) == []


def test_an_alert_is_answered_by_a_check_made_the_day_before(tmp_path):
    """A record carries the day seen; what answers a question is when it was written."""
    repo, connection, params = board(tmp_path, parcels=1)
    AGENT.save_profiles(connection, AGENT.field_profiles(str(repo)))
    alert = AGENT.create_proposal(connection, {
        "field_id": "only_field", "kind": "field_check", "target": "farmer", "priority": 90,
        "title": "t", "message": "m", "rationale": "r",
        "evidence": [{"alert_diseases": ["downy_mildew"]}], "confidence": 0.9,
        "requires_confirmation": True, "cooldown_days": 2,
    })
    yesterday = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=1)).date().isoformat()
    answer(repo, "only_field", "clean_inspection", yesterday)
    AGENT.mode_observe(connection, params(today="2027-06-11"), create=False)
    assert AGENT.proposal_by_id(connection, alert["id"])["status"] == "completed"


def test_the_last_question_of_the_season_does_not_stay_open_over_winter(tmp_path):
    repo, connection, params = board(tmp_path)
    [question] = questions(tick(connection, params(today="2027-09-27")))
    connection.execute(
        "UPDATE proposals SET status='notified', notified_at=? WHERE id=?", (AGENT.iso_now(), question["id"]),
    )
    connection.commit()
    tick(connection, params(today="2027-10-04"))
    assert AGENT.proposal_by_id(connection, question["id"])["status"] == "completed"


def test_an_unsent_question_is_withdrawn_when_the_season_ends(tmp_path):
    repo, connection, params = board(tmp_path)
    [question] = questions(tick(connection, params(today="2027-09-30")))
    tick(connection, params(today="2027-10-01"))
    row = AGENT.proposal_by_id(connection, question["id"])
    assert (row["status"], row["delivery_status"]) == ("completed", "out_of_season")


def test_a_reply_without_a_reference_finds_the_weekly_question(tmp_path):
    repo, connection, params = board(tmp_path)
    [question] = questions(tick(connection, params()))
    for reply in ("revisat ahir, tot net", "primeres taques dimarts a N2", f"PF-{question['id']}: no he revisat"):
        context = AGENT.mode_proposal_context(connection, {"raw_text": reply})
        assert context["status"] == "success", reply
        assert context["proposal_id"] == question["id"]
        assert context["fields"] == PARCELS and context["field"] == ",".join(PARCELS)
        assert context["disease"] == "downy_mildew"
        assert context["next_route"] == "farmer-feedback-capture"
        assert context["written"] is False
        assert "La Granada (N1–N5)" in context["confirmation_question"]


def test_words_about_spots_choose_the_weekly_question_over_an_open_alert(tmp_path):
    repo, connection, params = board(tmp_path)
    [question] = questions(tick(connection, params()))
    AGENT.create_proposal(connection, {
        "field_id": "parcel_3", "kind": "field_check", "target": "farmer", "priority": 90,
        "title": "t", "message": "m", "rationale": "r",
        "evidence": [{"alert_diseases": ["powdery_mildew"]}], "confidence": 0.9,
        "requires_confirmation": True, "cooldown_days": 2,
    })
    spots = AGENT.mode_proposal_context(connection, {"raw_text": "primeres taques dimarts a N3"})
    assert spots["proposal_id"] == question["id"]
    # Nothing in these words says which of the two questions they answer.
    unclear = AGENT.mode_proposal_context(connection, {"raw_text": "revisat ahir, tot net"})
    assert unclear["status"] == "confirmation_required" and unclear["missing"][0] == "proposal"


def test_the_question_goes_out_with_a_reference_to_reply_to(tmp_path):
    repo, connection, params = board(tmp_path)
    [question] = questions(tick(connection, params()))
    outbox = tmp_path / "outbox"
    with mock.patch.dict(os.environ, {"PICOCLAW_OUTBOX": str(outbox)}):
        sent = AGENT.notify_proposal(connection, question, str(tmp_path / "state"), threshold=70)
    assert sent["status"] == "success", sent
    [package] = [json.loads(path.read_text(encoding="utf-8")) for path in outbox.glob("*.json")]
    assert package["message"].startswith("Míldiu · La Granada (N1–N5)\n")
    assert package["message"].endswith(f"\n\nRef: PF-{question['id']}")
    assert not package.get("media")


def test_a_question_that_could_not_be_sent_is_tried_again_only_in_its_own_week(tmp_path):
    repo, connection, params = board(tmp_path)
    [question] = questions(tick(connection, params()))
    assert AGENT.proposal_retry_appropriate(connection, question, params(today="2027-04-07"))
    assert not AGENT.proposal_retry_appropriate(connection, question, params(today="2027-04-10"))
    assert not AGENT.proposal_retry_appropriate(connection, question, params(today="2027-04-12"))


def test_field_labels_read_as_a_range_only_when_they_run_on():
    assert AGENT.compact_labels(["N1", "N2", "N3", "N4", "N5"]) == "N1–N5"
    assert AGENT.compact_labels(["N1", "N3", "N4", "N5"]) == "N1, N3–N5"
    assert AGENT.compact_labels(["N1", "N2"]) == "N1, N2"
    assert AGENT.compact_labels(["Camp Nord", "Camp Sud"]) == "Camp Nord, Camp Sud"


# ---- the answers -----------------------------------------------------------

# A Thursday in the week of the question of Monday 5 April 2027.
NOW = "2027-04-08T09:30:00+02:00"


def read_answer(repo, text, scope=",".join(PARCELS), **extra):
    settings = {
        "SKILL_REPO_PATH": str(repo), "SKILL_NOW": NOW, "SKILL_TIMEZONE": "Europe/Madrid",
        "SKILL_FIELD": scope, "SKILL_DISEASE": "downy_mildew",
    }
    settings.update({f"SKILL_{key.upper()}": value for key, value in extra.items()})
    clean = {key: value for key, value in os.environ.items() if not key.startswith("SKILL_")}
    with mock.patch.dict(os.environ, {**clean, **settings}, clear=True):
        return CAPTURE.parse_raw_feedback(text)


@pytest.mark.parametrize("language", ["ca", "es", "en"])
@pytest.mark.parametrize("parcels", [5, 1])
def test_every_example_the_question_shows_is_an_answer_the_board_understands(tmp_path, language, parcels):
    repo = vineyard(tmp_path, parcels=parcels, language=language)
    profiles = AGENT.field_profiles(str(repo))
    shown = AGENT.render_first_symptom_question(language, profiles, [], dt.date(2027, 4, 5))["examples"]
    scope = ",".join(profile["field_id"] for profile in profiles)
    everything = [profile["field_id"] for profile in profiles]
    expected = [
        ("detected_mildew", ["parcel_2"] if parcels > 1 else everything, "2027-04-06"),
        ("clean_inspection", everything, "2027-04-07"),
        ("treatment", everything, "2027-04-02"),
        ("not_inspected", everything, "2027-04-08"),
    ]
    for example, (feedback_type, fields, day) in zip(shown, expected):
        draft, missing, question = read_answer(repo, example, scope=scope)
        assert draft["feedback_type"] == feedback_type, example
        assert draft["fields"] == fields, example
        assert draft["observed_day"] == day, example
        assert draft["disease"] == "downy_mildew"
        # A treatment still has to name a product of the catalogue; nothing else is asked.
        assert set(missing) <= {"product_catalog_confirmation"}, (example, missing)
        assert (feedback_type == "treatment") == bool(missing)
        opening = {"ca": "Confirmeu", "es": "Confirme", "en": "Please confirm"}[language]
        assert question.startswith(opening), question
    treatment, _, _ = read_answer(repo, shown[2], scope=scope)
    assert treatment["products"][0]["product"] in {"coure", "cobre", "copper"}
    assert treatment["products"][0]["dose"] == "2 kg/ha"


def test_a_finding_that_names_no_parcel_is_asked_where(tmp_path):
    repo = vineyard(tmp_path)
    draft, missing, question = read_answer(repo, "primeres taques dimarts")
    assert draft["fields"] == [] and missing == ["field"]
    assert "A quines parcel·les? Digueu-les (N1, N2, N3, N4, N5) o «totes»." in question
    draft, missing, _ = read_answer(repo, "primeres taques dimarts a totes")
    assert draft["fields"] == PARCELS and missing == []


def test_a_treatment_that_names_no_parcel_is_asked_where(tmp_path):
    repo = vineyard(tmp_path)
    draft, missing, question = read_answer(repo, "tractament ahir amb coure 2 kg/ha")
    assert draft["fields"] == [] and "field" in missing
    assert "A quines parcel·les?" in question and "Quin camp s'ha tractat" not in question


def test_parcels_can_be_named_singly_together_or_as_a_range(tmp_path):
    repo = vineyard(tmp_path)
    assert read_answer(repo, "taques a N2 i N4 divendres")[0]["fields"] == ["parcel_2", "parcel_4"]
    assert read_answer(repo, "N1 a N3 nets ahir")[0]["fields"] == ["parcel_1", "parcel_2", "parcel_3"]
    assert read_answer(repo, "N3-N5 revisat ahir, cap taca")[0]["fields"] == ["parcel_3", "parcel_4", "parcel_5"]
    assert read_answer(repo, "taques a la N5 Chardonnay")[0]["fields"] == ["parcel_5"]


def test_the_village_all_parcels_share_names_none_of_them(tmp_path):
    repo = vineyard(tmp_path)
    draft, missing, _ = read_answer(repo, "taques a La Granada dimarts")
    assert draft["fields"] == [] and missing == ["field"]


def test_a_parcel_outside_the_question_is_not_written_to(tmp_path):
    repo = vineyard(tmp_path)
    draft, _, _ = read_answer(repo, "taques a N2 i N4 divendres", scope="parcel_1,parcel_2,parcel_3")
    assert draft["fields"] == ["parcel_2"]


@pytest.mark.parametrize("text, expected", [
    ("no he revisat, l'altre dia estava net", "not_inspected"),
    ("no he pogut passar-hi", "not_inspected"),
    ("he vist taques a N2, encara no he tractat", "detected_mildew"),
    ("cap taca a N2", "clean_inspection"),
    ("sense taques", "clean_inspection"),
    ("no hay manchas", "clean_inspection"),
    ("una taca d'oli a N3", "detected_mildew"),
    ("ha atacat fort el vent", ""),
    ("treated on Monday with copper 2 kg/ha", "treatment"),
    ("not treated yet, first spots today", "detected_mildew"),
])
def test_what_an_answer_says(text, expected):
    assert CAPTURE.infer_feedback_type(text) == expected


def test_a_short_answer_is_confirmed_in_the_boards_language(tmp_path):
    for language, opening in (("ca", "Confirmeu"), ("es", "Confirme")):
        repo = vineyard(tmp_path / language, language=language)
        _, _, question = read_answer(repo, "N2: grau 0")
        assert question.startswith(opening)
    repo = vineyard(tmp_path / "said", language="ca")
    assert read_answer(repo, "N2 is clean")[2].startswith("Please confirm")


OLDER_FIELD_REPOSITORY = """import json, os, sys
argv = sys.argv[1:]
with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "calls.log"), "a") as log:
    log.write(json.dumps([os.path.basename(sys.argv[0])] + argv) + "\\n")
if os.path.basename(sys.argv[0]) == "record_feedback.py":
    # understands --observed-at-source
    named = argv[argv.index(OPTION) + 1].split(",")
    if set(named) & set(os.environ.get("REFUSED_FIELDS", "").split(",")):
        sys.stderr.write("error: database is locked\\n")
        sys.exit(1)
    print(json.dumps({"recorded": True, "timestamp": "2027-04-07T00:00:00+00:00"}))
else:
    print(json.dumps({"ok": True}))
"""
# The older recorder takes one field a call; the newer one takes several and
# writes all of them or none.
FIELD_REPOSITORY = 'OPTION = "--fields" if "--fields" in __import__("sys").argv else "--field"\n' + OLDER_FIELD_REPOSITORY
OLDER_FIELD_REPOSITORY = 'OPTION = "--field"\n' + OLDER_FIELD_REPOSITORY


def confirm(tmp_path, text, scope=",".join(PARCELS), repository=FIELD_REPOSITORY, **environment):
    repo = vineyard(tmp_path)
    for script in ("record_feedback.py", "supabase_sync.py", "board_update_dashboard.py"):
        (repo / script).write_text(repository, encoding="utf-8")
    env = {key: value for key, value in os.environ.items() if not key.startswith("SKILL_")}
    env.update({
        "SKILL_REPO_PATH": str(repo), "SKILL_NOW": NOW, "SKILL_TIMEZONE": "Europe/Madrid",
        "SKILL_CONFIRMED": "true", "SKILL_RAW_TEXT": text, "SKILL_FIELD": scope,
        "SKILL_DISEASE": "downy_mildew", **environment,
    })
    out = subprocess.run(
        ["sh", str(ROOT / "skills" / "farmer_feedback_capture" / "run.sh")],
        env=env, capture_output=True, text=True,
    )
    log = repo / "calls.log"
    calls = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []
    return json.loads(out.stdout), calls


def checked_record(call):
    assert "clean_inspection" in call and "--target" not in call
    assert call[call.index("--disease") + 1] == "downy_mildew"
    assert call[call.index("--observed-at") + 1] == "2027-04-07"
    assert call[call.index("--observed-at-source") + 1] == "stated"
    assert call[call.index("--notes") + 1] == "revisat ahir, tot net"


def test_one_answer_is_written_for_every_parcel_in_one_call(tmp_path):
    result, calls = confirm(tmp_path, "revisat ahir, tot net")
    assert result["status"] == "success", result
    assert result["recorded_fields"] == PARCELS and result["failed_fields"] == []
    # Redrawing five dashboards takes minutes on a board and the line drops
    # packets: the grower hears "saved" without waiting for either.
    [record] = calls
    assert record[0] == "record_feedback.py"
    assert record[record.index("--fields") + 1] == ",".join(PARCELS) and "--field" not in record
    checked_record(record)
    assert result["dashboards"] == "next scheduled refresh"
    assert result["published"] == "next scheduled sync"


def test_an_answer_the_field_repository_refuses_is_written_for_no_parcel(tmp_path):
    result, calls = confirm(tmp_path, "revisat ahir, tot net", REFUSED_FIELDS="parcel_3")
    assert result["status"] == "error"
    assert result["recorded_fields"] == [] and result["failed_fields"] == PARCELS
    assert len(calls) == 1


def test_an_older_field_repository_is_given_the_parcels_one_by_one(tmp_path):
    result, calls = confirm(tmp_path, "revisat ahir, tot net", repository=OLDER_FIELD_REPOSITORY)
    assert result["status"] == "success", result
    assert result["recorded_fields"] == PARCELS
    assert [call[0] for call in calls] == ["record_feedback.py"] * 5
    assert [call[call.index("--field") + 1] for call in calls] == PARCELS
    for call in calls:
        assert "--fields" not in call
        checked_record(call)


def test_with_an_older_repository_a_parcel_that_failed_is_named_for_another_try(tmp_path):
    result, calls = confirm(
        tmp_path, "revisat ahir, tot net", repository=OLDER_FIELD_REPOSITORY, REFUSED_FIELDS="parcel_3",
    )
    assert result["status"] == "partial"
    assert result["recorded_fields"] == ["parcel_1", "parcel_2", "parcel_4", "parcel_5"]
    assert result["failed_fields"] == ["parcel_3"] and result["retry_with_field"] == "parcel_3"
    assert "database is locked" in json.dumps(result["recorded"]["parcel_3"])


def test_an_answer_for_one_parcel_is_written_as_before(tmp_path):
    result, calls = confirm(
        tmp_path, "primeres taques dimarts a N2",
        SKILL_SKIP_DASHBOARD_UPDATE="true", SKILL_SKIP_SUPABASE="true",
    )
    assert result["status"] == "success", result
    [record] = calls
    assert record[record.index("--field") + 1] == "parcel_2"
    assert "detected_mildew" in record
    assert record[record.index("--observed-at") + 1] == "2027-04-06"
    assert "recorded_fields" not in result


def test_nothing_is_written_before_the_grower_confirms(tmp_path):
    repo = vineyard(tmp_path)
    (repo / "record_feedback.py").write_text(FIELD_REPOSITORY, encoding="utf-8")
    env = {key: value for key, value in os.environ.items() if not key.startswith("SKILL_")}
    env.update({
        "SKILL_REPO_PATH": str(repo), "SKILL_NOW": NOW, "SKILL_RAW_TEXT": "revisat ahir, tot net",
        "SKILL_FIELD": ",".join(PARCELS), "SKILL_DISEASE": "downy_mildew",
    })
    out = subprocess.run(
        ["sh", str(ROOT / "skills" / "farmer_feedback_capture" / "run.sh")],
        env=env, capture_output=True, text=True,
    )
    result = json.loads(out.stdout)
    assert result["status"] == "needs_confirmation" and result["write_blocked_until_confirmed"]
    assert not (repo / "calls.log").exists()
