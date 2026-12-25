"""A board runs only programs that start on it.

A board has Python and no pandas. The field repository's first programs need
pandas; its board_ programs do not. These tests hold the skill and the copy to
a board to that: nothing that needs pandas is copied, and a mode named after
one of those programs does its work with the board's own.
"""

import json
import os
import re
import sqlite3
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WRAPPER = ROOT / "skills" / "vineyard_disease_risk" / "run.sh"
NEED_PANDAS = (
    "daily_update.py", "predict_period.py", "rossi.py", "powdery_mildew.py",
    "agent_dashboard.py", "plot_agent.py", "plot_rossi.py",
)
# A stand-in for a program of the field repository: it tells what it was and
# what it was given. A field named in SKILL_TEST_FAILS answers that it failed.
ECHO = """import json, os, sys, time
argv = sys.argv[1:]
time.sleep(float(os.environ.get("TEST_TAKES", "0")))
field = argv[argv.index("--field") + 1] if "--field" in argv else None
print(json.dumps({"ok": field != os.environ.get("TEST_FAILS"), "program": os.path.basename(sys.argv[0]), "argv": argv}))
"""
BOARD_PROGRAMS = (
    "board_update_dashboard.py", "board_fill_gaps.py", "board_rossi.py", "board_predict.py",
    "black_rot.py", "record_feedback.py", "personalized_predict.py",
)


def repository(folder, *more):
    folder.mkdir()
    for name in (*BOARD_PROGRAMS, *more):
        (folder / name).write_text(ECHO, encoding="utf-8")
    (folder / "agent_config.yaml").write_text(
        "board:\n  id: board_1\nfields:\n  - id: field_1\n    name: one\n  - id: field_2\n    name: two\n",
        encoding="utf-8",
    )
    for name in ("network_config.yaml", "disease_tasks.yaml"):
        (folder / name).write_text("{}\n", encoding="utf-8")
    sqlite3.connect(folder / "goidanich.db").close()
    return folder


def ask(repo, mode, pandas=None, **more):
    env = {key: value for key, value in os.environ.items() if not key.startswith("SKILL_")}
    env.update({"SKILL_MODE": mode, "SKILL_REPO_PATH": str(repo), "PYTHONPATH": str(pandas or "")})
    env.update({key: str(value) for key, value in more.items()})
    out = subprocess.run(["sh", str(WRAPPER)], env=env, capture_output=True, text=True)
    return json.loads(out.stdout)


def a_machine_with_pandas(folder):
    """A folder that makes pandas findable, whatever the machine running the tests has."""
    (folder / "pandas").mkdir(parents=True)
    (folder / "pandas" / "__init__.py").write_text("", encoding="utf-8")
    return folder


def a_machine_without_pandas(folder):
    """A folder that hides pandas, whatever the machine running the tests has."""
    folder.mkdir(parents=True)
    (folder / "sitecustomize.py").write_text(
        "import sys\n"
        "class NoPandas:\n"
        "    def find_spec(self, name, path=None, target=None):\n"
        "        if name == 'pandas' or name.startswith('pandas.'):\n"
        "            raise ModuleNotFoundError(\"No module named 'pandas'\", name='pandas')\n"
        "        return None\n"
        "sys.meta_path.insert(0, NoPandas())\n",
        encoding="utf-8",
    )
    return folder


def test_no_program_that_needs_pandas_is_copied_to_a_board():
    script = (ROOT / "scripts" / "sync_vineyard_board.sh").read_text(encoding="utf-8")
    copied = script[script.index("for module in"):script.index("do\n", script.index("for module in"))]
    names = re.findall(r"^\s+([\w.]+) \\?$", copied, flags=re.M)
    assert "board_update_dashboard.py" in names and "board_rossi.py" in names
    assert [name for name in names if name in NEED_PANDAS] == []


def test_the_copy_puts_aside_a_pandas_program_it_finds_on_a_board():
    script = (ROOT / "scripts" / "sync_vineyard_board.sh").read_text(encoding="utf-8")
    aside = script[script.index('aside="/root/.picoclaw/workspace/backup/'):]
    aside = aside[:aside.index("done\n")]
    for name in NEED_PANDAS:
        assert name in aside, name
    # Put aside, not deleted.
    assert 'mv "/root/.picoclaw/workspace/goidanich/$module" "$aside/$module"' in aside
    assert "rm " not in aside


def test_a_board_without_the_pandas_programs_is_healthy(tmp_path):
    answer = ask(repository(tmp_path / "board"), "health")
    assert answer["status"] == "success", answer
    assert not any(name in answer["result"]["checks"] for name in NEED_PANDAS)


def test_health_asks_for_the_programs_the_board_runs(tmp_path):
    repo = repository(tmp_path / "board")
    (repo / "board_rossi.py").unlink()
    answer = ask(repo, "health")
    assert answer["status"] == "error"
    assert answer["result"]["checks"]["board_rossi.py"] is False


def test_the_daily_update_is_done_by_the_boards_program_for_every_field(tmp_path):
    answer = ask(repository(tmp_path / "board"), "daily_update", SKILL_DATE="2026-07-10")
    assert answer["status"] == "success", answer
    result = answer["result"]
    assert result["program"] == "board_update_dashboard.py"
    assert sorted(result["fields"]) == ["field_1", "field_2"]
    for field, done in result["fields"].items():
        argv = done["stdout"]["argv"]
        assert done["stdout"]["program"] == "board_update_dashboard.py"
        assert argv[argv.index("--field") + 1] == field
        assert argv[argv.index("--end") + 1] == "2026-07-10"


def test_one_field_can_be_asked_for(tmp_path):
    answer = ask(repository(tmp_path / "board"), "daily_update", SKILL_FIELD="field_2")
    assert list(answer["result"]["fields"]) == ["field_2"]


def test_a_field_that_fails_is_named_and_the_other_is_still_done(tmp_path):
    answer = ask(repository(tmp_path / "board"), "daily_update", TEST_FAILS="field_1")
    assert answer["status"] == "error"
    assert answer["result"]["failed"] == ["field_1"]
    assert answer["result"]["fields"]["field_2"]["ok"] is True


def test_a_pandas_program_left_on_a_board_is_not_started_there(tmp_path):
    repo = repository(tmp_path / "board", "daily_update.py")
    answer = ask(repo, "daily_update", pandas=a_machine_without_pandas(tmp_path / "libraries"))
    assert answer["status"] == "success", answer
    assert answer["result"]["program"] == "board_update_dashboard.py"
    assert "daily_update.py" not in json.dumps(answer)


def test_a_computer_with_pandas_still_runs_the_first_program(tmp_path):
    repo = repository(tmp_path / "computer", "daily_update.py")
    answer = ask(repo, "daily_update", pandas=a_machine_with_pandas(tmp_path / "libraries"), SKILL_DATE="2026-07-10")
    assert answer["status"] == "success", answer
    assert answer["result"]["stdout"]["program"] == "daily_update.py"
    assert answer["result"]["stdout"]["argv"][:2] == ["--date", "2026-07-10"]


def test_the_scheduled_daily_update_uses_the_boards_program_and_frees_its_lock(tmp_path):
    repo = repository(tmp_path / "board")
    answer = ask(repo, "cron_daily")
    update = answer["result"]["update"]
    assert update["program"] == "board_update_dashboard.py" and update["ok"] is True
    assert sorted(update["fields"]) == ["field_1", "field_2"]
    assert not (repo / "results" / ".vineyard_disease_daily.lock").exists()


def test_a_field_that_cannot_finish_in_the_time_given_is_left_and_named(tmp_path):
    answer = ask(repository(tmp_path / "board"), "daily_update",
                 TEST_TAKES="1.2", SKILL_TIMEOUT="2", SKILL_FIELD_SECONDS="1")
    result = answer["result"]
    assert answer["status"] == "error"
    assert (list(result["fields"]), result["left"], result["failed"]) == (["field_1"], ["field_2"], [])
    assert result["fields"]["field_1"]["ok"] is True
    # Asked for by name, the field that was left is done.
    again = ask(repository(tmp_path / "again"), "daily_update", SKILL_FIELD="field_2",
                TEST_TAKES="1.2", SKILL_TIMEOUT="2", SKILL_FIELD_SECONDS="1")
    assert (again["status"], again["result"]["left"]) == ("success", [])


def lock_of(repo, owner, began):
    (repo / "results").mkdir(exist_ok=True)
    lock = repo / "results" / ".vineyard_disease_daily.lock"
    lock.write_text(f"{owner} {int(began)}\n", encoding="utf-8")
    return lock


def test_the_lock_of_a_run_that_is_gone_is_taken_over(tmp_path):
    import time
    ended = subprocess.Popen(["python3", "-c", "pass"])
    ended.wait()
    repo = repository(tmp_path / "board")
    lock_of(repo, ended.pid, time.time())
    answer = ask(repo, "cron_daily")
    assert answer["result"].get("already_running") is None, answer
    assert answer["result"]["update"]["ok"] is True
    assert not (repo / "results" / ".vineyard_disease_daily.lock").exists()


def test_the_lock_of_a_run_still_going_is_kept(tmp_path):
    import time
    repo = repository(tmp_path / "board")
    lock = lock_of(repo, os.getpid(), time.time())
    answer = ask(repo, "cron_daily")
    assert answer["result"]["already_running"] is True
    assert lock.exists()
    # Older than any run can be, it is taken over though its number is in use.
    lock_of(repo, os.getpid(), time.time() - 3 * 3600)
    assert ask(repo, "cron_daily")["result"]["update"]["ok"] is True


def test_a_period_report_is_drawn_by_the_boards_program(tmp_path):
    repo = repository(tmp_path / "board")
    with sqlite3.connect(repo / "goidanich.db") as conn:
        conn.execute(
            "CREATE TABLE disease_daily_predictions (field_id TEXT, day TEXT, station TEXT, disease_id TEXT, risk REAL)"
        )
        conn.execute(
            "CREATE TABLE goidanich_daily_predictions (field_id TEXT, day TEXT, station TEXT, baseline_risk REAL,"
            " neighbor_alert_risk REAL, model_version TEXT)"
        )
        conn.executemany(
            "INSERT INTO disease_daily_predictions VALUES ('field_1', ?, 'W4', 'downy_mildew', ?)",
            [("2026-07-01", 0.2), ("2026-07-05", 0.6), ("2026-07-10", 0.4)],
        )
    answer = ask(repo, "predict_period", SKILL_FIELD="field_1", SKILL_START="2026-07-01", SKILL_END="2026-07-10")
    assert answer["status"] == "success", answer
    assert answer["result"]["program"] == "board_plot"
    assert "predict_period.py" not in json.dumps(answer)
    drawn = [value for value in answer["result"].values() if isinstance(value, str) and value.endswith(".svg")]
    assert drawn and os.path.exists(drawn[0])
