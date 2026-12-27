#!/usr/bin/env python3
"""A simulated laboratory bench, to see Nora learn and investigate in a minute.

    python3 examples/virtual_bench.py

The bench has a lamp with a light meter, and a reactor whose software writes a
table with the heater power, the temperature and the stirrer speed. In the
simulation the temperature follows the heater three samples later and the
stirrer is unrelated. Nora is told neither. Everything stays in a temporary
folder, and only the Python standard library is used.
"""

import datetime as dt
import json
import os
import random
import shutil
import signal
import subprocess
import tempfile
import time
from pathlib import Path

SKILLS = Path(__file__).resolve().parents[1] / "skills"
SAMPLE_SECONDS = 0.1
CALL_TIMEOUT = 120

LAMP = """#!/usr/bin/env python3
import json, os
open("../lamp", "w").write(os.environ["SKILL_POWER"])
print(json.dumps({"status": "success"}))
"""
METER = """#!/usr/bin/env python3
import json, math, random
power = float(open("../lamp").read())
print(json.dumps({"status": "success", "lux": 900 * (1 - math.exp(-power / 40)) + random.gauss(0, 2)}))
"""


def parse_skill_output(stdout):
    """Read the JSON object a skill printed, tolerating log lines before it."""
    text = (stdout or "").strip()
    if not text:
        raise ValueError("skill produced no output")
    try:
        answer = json.loads(text)
    except json.JSONDecodeError:
        pass
    else:
        if isinstance(answer, dict):
            return answer
        raise ValueError("skill output JSON must be an object")
    decoder = json.JSONDecoder()
    found = None
    index = 0
    while True:
        start = text.find("{", index)
        if start == -1:
            break
        previous = start - 1
        while previous >= 0 and text[previous] in " \t\r\n":
            previous -= 1
        if previous >= 0 and text[previous] in "[,":
            index = start + 1
            continue
        try:
            candidate, end = decoder.raw_decode(text, start)
        except ValueError:
            index = start + 1
            continue
        if isinstance(candidate, dict):
            found = candidate
        index = max(end, start + 1)
    if found is not None:
        return found
    raise ValueError("skill output did not contain a JSON object")


def _kill_process_group(process):
    if os.name == "posix":
        try:
            os.killpg(process.pid, signal.SIGKILL)
            return
        except ProcessLookupError:
            return
        except OSError:
            pass
    try:
        process.kill()
    except OSError:
        pass


def run_skill_script(script, params, timeout=None, name=None):
    label = name or Path(script).parent.name
    limit = CALL_TIMEOUT if timeout is None else timeout
    options = {}
    if os.name == "posix":
        options["start_new_session"] = True
    process = subprocess.Popen(
        [str(script)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        **options,
    )
    try:
        stdout, stderr = process.communicate(input=json.dumps(params), timeout=limit)
    except subprocess.TimeoutExpired as exc:
        _kill_process_group(process)
        try:
            process.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        raise SystemExit(f"{label}: timed out after {limit:g}s") from exc
    if process.returncode != 0:
        detail = (stderr or "").strip() or (stdout or "").strip()
        suffix = f": {detail[-500:]}" if detail else ""
        raise SystemExit(f"{label}: exited with code {process.returncode}{suffix}")
    try:
        answer = parse_skill_output(stdout)
    except ValueError as exc:
        detail = (stderr or "").strip()
        suffix = f" (stderr: {detail[-500:]})" if detail else ""
        raise SystemExit(f"{label}: invalid JSON output: {exc}{suffix}") from exc
    if answer.get("status") == "error":
        raise SystemExit(f"{label}: {answer.get('error')}")
    return answer


def call(skill, timeout=None, **params):
    return run_skill_script(SKILLS / skill / "run.sh", params, timeout=timeout, name=skill)


def install(folder, name, script):
    skill = folder / name
    skill.mkdir()
    (skill / "SKILL.md").write_text(f"---\nname: {name}\nexec_type: shell\ncommand: ./run.sh\n"
                                    "input_format: env\noutput_format: json\n---\n")
    (skill / "run.sh").write_text(script)
    (skill / "run.sh").chmod(0o755)


class Reactor:
    def __init__(self, path):
        self.path, self.heater = path, [0.0] * 3
        path.write_text("time,heater_w,temperature,stirrer_rpm\n")

    def run(self, samples):
        with open(self.path, "a") as table:
            for _ in range(samples):
                self.heater.append(random.gauss(0, 1))
                now = dt.datetime.now(dt.timezone.utc).isoformat()
                table.write(f"{now},{50 + 5 * self.heater[-1]:.2f},"
                            f"{37 + 0.8 * self.heater[-4] + random.gauss(0, 0.25):.3f},"
                            f"{300 + random.gauss(0, 4):.1f}\n")
                table.flush()
                time.sleep(SAMPLE_SECONDS)


def main():
    folder = Path(tempfile.mkdtemp(prefix="nora-bench-", dir="/tmp"))
    try:
        learned = folder / "skills"
        (folder / "tables").mkdir()
        learned.mkdir()
        (learned / "lamp").write_text("0")
        install(learned, "lamp_power", LAMP)
        install(learned, "light_meter", METER)
        places = {"root": str(folder), "skills_dir": str(learned), "state_dir": str(folder / "equipment"),
                  "journal_dir": str(folder / "journals"), "table_dirs": str(folder / "tables"), "interval": 0.01}

        print("1. Nora experiments with the lamp and the light meter")
        result = call("learn_equipment", mode="control", name="set_light", settle_seconds=0,
                      control={"skill": "lamp_power", "parameter": "power", "min": 0, "max": 100},
                      observe={"skill": "light_meter", "key": "lux"}, **places)
        if not result["learned"]:
            raise SystemExit(f"   not learned: {result['problem']}")
        print(f"   learned after {result['experiments']} experiments, saved as the skill set_light")
        answer = run_skill_script(
            learned / "set_light" / "run.sh", {"target": 500}, name="set_light",
        )
        print(f"   asked for 500 lux: power {answer['setting']:.1f}, measured {answer['measured']:.0f} lux")

        print("2. The reactor is connected and runs")
        reactor = Reactor(folder / "tables" / "reactor.csv")
        research = {"research_state_dir": str(folder / "research"), "pack_dirs": [],
                    "evidence_journal": str(folder / "evidence.jsonl")}
        reactor.run(100)
        for part in range(4):
            result = call("learn_equipment", mode="round", **places, **research)
            for item in result["learned"]:
                print(f"   learned to read it: {', '.join(item['channels'])}")
            for item in (result["research"].get("raised") or []):
                print(f"   question: {item}")
            reactor.run(45)
        call("learn_equipment", mode="round", **places, **research)

        print("3. The notebook\n")
        print(call("research_agent", mode="notebook", state_dir=str(folder / "research"),
                   pack_dirs=[])["text"])
    finally:
        shutil.rmtree(folder, ignore_errors=True)


if __name__ == "__main__":
    main()
