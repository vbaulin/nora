"""A board with the base system becomes a vineyard board in one command.

The board is a folder here. `ssh` and `scp` are stand-ins that run the same
shell text against that folder, so the commands the script sends are really
executed, not only looked at.
"""

import base64
import json
import os
from pathlib import Path
import stat
import subprocess
import sys

import pytest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "init_vineyard_board.py"
NUMBER = "4821-0937-5516-2048-7731-9054"
DIGITS = NUMBER.replace("-", "")
ADDRESS = "https://example-project.supabase.co"
PUBLIC_KEY = "sb_publishable_EXAMPLEexample0123456789"
REPO = "root/.picoclaw/workspace/goidanich"

# What goidanich's reader does, for a configuration written as JSON (which is YAML too).
FIELD_CONFIG = '''
import json
def load_board_and_fields(path="agent_config.yaml"):
    data = json.load(open(path))
    return data, data["board"], data["fields"]
'''

# What the board's command does with a setup number: makes a key there and says who it is now.
SUPABASE_SYNC = '''
import json, sys
if "--setup-number" in sys.argv:
    number = sys.argv[sys.argv.index("--setup-number") + 1]
    open("seen_number", "w").write(number)
    if number.startswith("9"):
        print(json.dumps({"connected": {"ok": False, "reason": "This setup number is not known"}}))
        raise SystemExit(1)
    with open(".env", "a") as env:
        env.write("BOARD_KEY=made-on-the-board\\n")
    print(json.dumps({"connected": {"ok": True, "board": {"id": "7c9e6679", "slug": "board_7c9e667974", "name": "Cal Exemple"}},
                      "registered": {"board": "board_7c9e667974"}}))
elif "--check-board-key" in sys.argv:
    print(json.dumps({"ok": True, "registered_as": "board_7c9e667974"}))
'''

SSH = '''#!/bin/sh
# Stand-in for ssh: the board is the folder $BOARD_ROOT on this computer.
echo "ssh $*" >> "$BOARD_ROOT/../calls.log"
[ -f "$BOARD_ROOT/../unreachable" ] && { echo "ssh: connect to host: No route to host" >&2; exit 255; }
cat > "$BOARD_ROOT/../last_script.sh"
cat "$BOARD_ROOT/../last_script.sh" >> "$BOARD_ROOT/../all_scripts.sh"
export PYTHONPATH="$BOARD_ROOT/pylib"
sed -e "s#/root/#$BOARD_ROOT/root/#g" -e "s#/usr/sbin/crond#$BOARD_ROOT/usr/sbin/crond#g" \\
    -e "s#/opt/picoclaw#$BOARD_ROOT/opt/picoclaw#g" "$BOARD_ROOT/../last_script.sh" | sh
'''

SCP = '''#!/bin/sh
# Stand-in for scp: the last two arguments are the file and board:/path.
echo "scp $*" >> "$BOARD_ROOT/../calls.log"
for last in "$@"; do previous=$source; source=$last; done
cp "$previous" "$BOARD_ROOT${last#*:}"
'''

SYNC = '''#!/bin/sh
# Stand-in for scripts/sync_vineyard_board.sh: puts the code on the board.
set -eu
echo "sync BOARD=$BOARD GOIDANICH_ROOT=$GOIDANICH_ROOT" >> "$BOARD_ROOT/../calls.log"
[ -f "$BOARD_ROOT/../sync_fails" ] && { echo "proactive-field-agent runtime is missing" >&2; exit 1; }
cp "$GOIDANICH_ROOT/field_config.py" "$GOIDANICH_ROOT/supabase_sync.py" "$BOARD_ROOT/root/.picoclaw/workspace/goidanich/"
'''


def executable(path, text):
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


class Bench:
    """A laptop with the two checkouts, and a board that only has the base system."""

    def __init__(self, tmp_path):
        self.tmp = tmp_path
        self.board = tmp_path / "board"
        (self.board / "root").mkdir(parents=True)
        (self.board / "usr" / "sbin").mkdir(parents=True)
        (self.board / "pylib").mkdir()
        executable(self.board / "usr" / "sbin" / "crond", "#!/bin/sh\n")
        (self.board / "pylib" / "yaml.py").write_text("")
        self.bin = tmp_path / "bin"
        self.bin.mkdir()
        executable(self.bin / "ssh", SSH)
        executable(self.bin / "scp", SCP)
        executable(tmp_path / "sync.sh", SYNC)
        self.goidanich = tmp_path / "goidanich"
        self.goidanich.mkdir()
        (self.goidanich / "field_config.py").write_text(FIELD_CONFIG)
        (self.goidanich / "supabase_sync.py").write_text(SUPABASE_SYNC)
        self.env(f"VITE_SUPABASE_URL={ADDRESS}\nVITE_SUPABASE_PUBLISHABLE_KEY={PUBLIC_KEY}\nMETEOCAT_API_KEY=not-for-the-board\n")
        self.config = tmp_path / "agent_config.yaml"
        self.write_config()

    def env(self, text):
        (self.goidanich / ".env").write_text(text)

    def write_config(self, stations=("W4", "W4"), name="Cal Exemple"):
        self.config.write_text(json.dumps({
            "board": {"id": "board_local", "name": name},
            "fields": [
                {"id": f"field_{index}", "name": f"Parcel {index}", "metadata": {"station_code": station}}
                for index, station in enumerate(stations, 1)
            ],
        }))

    def run(self, *extra, config=True):
        command = [sys.executable, str(SCRIPT), "--board", "root@board.test",
                   "--goidanich", str(self.goidanich), "--sync-script", str(self.tmp / "sync.sh"), *extra]
        if config:
            command += ["--config", str(self.config)]
        environment = dict(os.environ, PATH=f"{self.bin}{os.pathsep}{os.environ['PATH']}", BOARD_ROOT=str(self.board))
        done = subprocess.run(command, capture_output=True, text=True, env=environment, timeout=120)
        try:
            return done.returncode, json.loads(done.stdout), done
        except ValueError:
            raise AssertionError(f"no report:\n{done.stdout}\n{done.stderr}") from None

    def on_board(self, relative):
        return self.board / relative

    def board_env(self):
        return self.on_board(f"{REPO}/.env").read_text()

    def calls(self):
        log = self.tmp / "calls.log"
        return log.read_text().splitlines() if log.exists() else []

    def steps(self, report):
        return [step["step"] for step in report["steps"]]


@pytest.fixture
def bench(tmp_path):
    return Bench(tmp_path)


def test_a_bare_board_is_set_up_and_connected(bench):
    code, report, done = bench.run("--setup-number", NUMBER)

    assert code == 0, done.stdout + done.stderr
    assert report["ok"] is True
    assert bench.steps(report) == [
        "configuration read here", "looked at the board", "folders", "configuration",
        "connection lines", "code of both repositories", "configuration read by the board", "connected",
    ]
    assert report["steps"][-1]["registered_as"] == "board_7c9e667974"
    # The vineyard's configuration is on the board, unchanged and private.
    installed = bench.on_board(f"{REPO}/agent_config.yaml")
    assert installed.read_text() == bench.config.read_text()
    assert stat.S_IMODE(installed.stat().st_mode) == 0o600
    for folder in ("root/.picoclaw/workspace/skills", "root/.picoclaw/workspace/scripts",
                   "root/nano-os-agent/skills", "root/nano-os-agent/tasks", f"{REPO}/results"):
        assert bench.on_board(folder).is_dir(), folder
    # The board got the number as digits only, and made its key itself.
    assert bench.on_board(f"{REPO}/seen_number").read_text() == DIGITS
    assert bench.board_env().splitlines() == [
        f"SUPABASE_URL={ADDRESS}", f"SUPABASE_ANON_KEY={PUBLIC_KEY}", "BOARD_KEY=made-on-the-board",
    ]
    assert stat.S_IMODE(bench.on_board(f"{REPO}/.env").stat().st_mode) == 0o600
    # The code was copied by the deployment script, told which board and which checkout.
    assert f"sync BOARD=root@board.test GOIDANICH_ROOT={bench.goidanich.resolve()}" in bench.calls()
    # Nothing is left that would let a later run overwrite this board.
    assert not bench.on_board(f"{REPO}/.init_started").exists()
    assert "still_by_hand" in report and "not_connected" not in report


def test_nothing_secret_is_shown_or_put_on_a_command_line(bench):
    code, report, done = bench.run("--setup-number", NUMBER)

    assert code == 0
    shown = done.stdout + done.stderr + "\n".join(bench.calls())
    for private in (PUBLIC_KEY, ADDRESS, "made-on-the-board", "not-for-the-board"):
        assert private not in shown
    # The only key the laptop passes on is the public one; the weather key stays here.
    assert "not-for-the-board" not in (bench.tmp / "all_scripts.sh").read_text()
    assert "METEOCAT" not in bench.board_env()
    # The board's .env is never read back.
    for line in (bench.tmp / "all_scripts.sh").read_text().splitlines():
        assert not line.strip().startswith(("cat ", "head ", "tail ")) or ".env" not in line


def test_without_a_setup_number_the_board_is_ready_but_not_connected(bench):
    code, report, _ = bench.run()

    assert code == 0
    assert bench.steps(report)[-1] == "configuration read by the board"
    assert report["steps"][4] == {"step": "connection lines", "added": ["SUPABASE_URL", "SUPABASE_ANON_KEY"],
                                  "kept": []}
    assert "setup number" in report["not_connected"]
    assert "BOARD_KEY" not in bench.board_env()
    # The same command with the number finishes the job; lines already there are kept.
    code, report, _ = bench.run("--setup-number", NUMBER)
    assert code == 0
    assert report["steps"][4] == {"step": "connection lines", "added": [],
                                  "kept": ["SUPABASE_URL", "SUPABASE_ANON_KEY"]}
    assert bench.board_env().count("SUPABASE_URL=") == 1
    assert bench.board_env().count("BOARD_KEY=") == 1


def test_a_board_that_is_already_a_vineyard_is_left_alone(bench):
    existing = bench.on_board(f"{REPO}/agent_config.yaml")
    existing.parent.mkdir(parents=True)
    existing.write_text('{"board": {"id": "board_somebody_else"}, "fields": []}')
    (existing.parent / ".env").write_text("BOARD_KEY=theirs\n")

    code, report, _ = bench.run("--setup-number", NUMBER)

    assert code == 1 and report["ok"] is False
    assert "already has a vineyard configuration" in report["stopped"]
    assert "sync_vineyard_board.sh" in report["stopped"]
    assert existing.read_text() == '{"board": {"id": "board_somebody_else"}, "fields": []}'
    assert bench.board_env() == "BOARD_KEY=theirs\n"
    assert not any(call.startswith(("scp", "sync")) for call in bench.calls())


def test_a_board_with_data_but_no_configuration_is_left_alone(bench):
    database = bench.on_board(f"{REPO}/goidanich.db")
    database.parent.mkdir(parents=True)
    database.write_text("seasons of readings")

    code, report, _ = bench.run()

    assert code == 1 and "already has" in report["stopped"]
    assert not bench.on_board(f"{REPO}/agent_config.yaml").exists()


def test_a_dry_run_looks_and_changes_nothing(bench):
    code, report, _ = bench.run("--dry-run", "--setup-number", NUMBER)

    assert code == 0 and report["dry_run"] is True
    assert bench.steps(report) == ["configuration read here", "looked at the board"]
    assert list(bench.on_board("root").iterdir()) == []
    assert not any(call.startswith(("scp", "sync")) for call in bench.calls())


def test_a_field_without_a_weather_station_stops_before_the_board_is_touched(bench):
    bench.write_config(stations=("W4", None))

    code, report, _ = bench.run("--setup-number", NUMBER)

    assert code == 1
    assert "no weather station is named for: field_2" in report["stopped"]
    assert "stations.py --nearest" in report["stopped"]
    assert bench.calls() == []


def test_a_run_that_stopped_can_be_repeated_with_a_corrected_configuration(bench):
    (bench.tmp / "sync_fails").write_text("")
    code, report, _ = bench.run("--setup-number", NUMBER)
    assert code == 1
    assert "copying the code stopped" in report["stopped"]
    assert "proactive-field-agent runtime is missing" in report["stopped"]
    assert bench.on_board(f"{REPO}/.init_started").exists()
    assert "BOARD_KEY" not in bench.board_env()

    (bench.tmp / "sync_fails").unlink()
    bench.write_config(name="Cal Exemple, corrected")
    code, report, _ = bench.run("--setup-number", NUMBER)

    assert code == 0, report
    assert "corrected" in bench.on_board(f"{REPO}/agent_config.yaml").read_text()
    assert not bench.on_board(f"{REPO}/.init_started").exists()

    # Once it has finished, another configuration is refused.
    bench.write_config(name="Somebody else")
    code, report, _ = bench.run()
    assert code == 1 and "already has" in report["stopped"]
    assert "corrected" in bench.on_board(f"{REPO}/agent_config.yaml").read_text()


def test_a_refused_setup_number_is_reported_in_the_database_s_words(bench):
    code, report, _ = bench.run("--setup-number", "9" * 24)

    assert code == 1
    assert report["stopped"] == "the board was not connected: This setup number is not known"
    assert "BOARD_KEY" not in bench.board_env()
    # The board is otherwise ready; the right number finishes it.
    code, report, _ = bench.run("--setup-number", NUMBER)
    assert code == 0 and bench.steps(report)[-1] == "connected"


@pytest.mark.parametrize("number", ["1234", "4821-0937-5516-2048-7731-905X", NUMBER + "1", f"{DIGITS[:23]};reboot"])
def test_a_number_that_is_not_24_digits_never_reaches_the_board(bench, number):
    code, report, _ = bench.run("--setup-number", number)

    assert code == 1 and "24 digits" in report["stopped"]
    assert bench.calls() == []


def service_role_key():
    part = lambda value: base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")
    return ".".join([part({"alg": "HS256"}), part({"role": "service_role", "iss": "supabase"}), "signature"])


@pytest.mark.parametrize("key", ["sb_secret_EXAMPLEexample", service_role_key()])
def test_the_key_that_may_do_anything_is_never_sent_to_a_board(bench, key):
    bench.env(f"SUPABASE_URL={ADDRESS}\nSUPABASE_ANON_KEY={key}\n")

    code, report, done = bench.run()

    assert code == 1
    assert "not a public key" in report["stopped"]
    assert key not in done.stdout + done.stderr
    assert bench.calls() == []


def test_the_older_public_key_format_is_accepted(bench):
    part = lambda value: base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")
    anon = ".".join([part({"alg": "HS256"}), part({"role": "anon", "iss": "supabase"}), "signature"])
    bench.env(f"SUPABASE_URL={ADDRESS}\nSUPABASE_ANON_KEY={anon}\n")

    code, _, _ = bench.run()

    assert code == 0
    assert f"SUPABASE_ANON_KEY={anon}" in bench.board_env()


def test_a_checkout_without_the_connection_lines_says_what_is_missing(bench):
    bench.env("METEOCAT_API_KEY=x\n")

    code, report, _ = bench.run()

    assert code == 1
    assert "SUPABASE_URL" in report["stopped"] and "SUPABASE_ANON_KEY" in report["stopped"]
    assert bench.calls() == []


def test_a_base_system_without_what_the_code_needs_is_named(bench):
    (bench.board / "pylib" / "yaml.py").unlink()
    (bench.board / "usr" / "sbin" / "crond").unlink()
    if subprocess.run([sys.executable, "-c", "import yaml"], capture_output=True).returncode == 0 and \
            subprocess.run(["python3", "-c", "import yaml"], capture_output=True).returncode == 0:
        # This computer has PyYAML for every python3, so only the scheduler can be made to lack.
        expected = ["/usr/sbin/crond"]
    else:
        expected = ["PyYAML", "/usr/sbin/crond"]

    code, report, _ = bench.run()

    assert code == 1
    for name in expected:
        assert name in report["stopped"]
    assert "INSTALL_BOARD.md" in report["stopped"]
    assert list(bench.on_board("root").iterdir()) == []


def test_the_agent_s_own_programs_are_reported_missing_but_do_not_stop_it(bench):
    code, report, _ = bench.run()

    assert code == 0
    missing = report["steps"][1]["missing_from_base_system"]
    assert len(missing) == 2 and "/opt/picoclaw/picoclaw" in missing[1]


def test_a_board_that_does_not_answer(bench):
    (bench.tmp / "unreachable").write_text("")

    code, report, _ = bench.run()

    assert code == 1
    assert "does not answer over ssh" in report["stopped"] and "No route to host" in report["stopped"]


def test_a_manifest_is_turned_into_the_configuration_by_the_provisioner(bench):
    for python in (sys.executable, "python3"):
        if subprocess.run([python, "-c", "import yaml"], capture_output=True).returncode != 0:
            pytest.skip("reading the provisioner's file needs PyYAML")
    manifest = json.loads((ROOT / "config" / "vineyard-board.example.json").read_text())
    for field in manifest["fields"]:
        field["station_code"] = "W4"
    path = bench.tmp / "board.json"
    path.write_text(json.dumps(manifest))
    # Read what the provisioner wrote the way the board does, with the real PyYAML.
    (bench.board / "pylib" / "yaml.py").unlink()
    (bench.goidanich / "field_config.py").write_text(
        "import yaml\n"
        "def load_board_and_fields(path='agent_config.yaml'):\n"
        "    data = yaml.safe_load(open(path))\n"
        "    return data, data['board'], data['fields']\n"
    )

    code, report, done = bench.run("--manifest", str(path), config=False)

    assert code == 0, done.stdout + done.stderr
    assert report["steps"][3] == {"step": "configuration",
                                  "files": ["agent_config.yaml", "board_inventory.json", "board_manifest.json"]}
    assert bench.on_board(f"{REPO}/agent_config.yaml").exists()
    assert bench.on_board(f"{REPO}/board_manifest.json").exists()
    assert bench.on_board("root/.picoclaw/board_inventory.json").exists()
    understood = report["steps"][-1]
    assert understood["step"] == "configuration read by the board"
    assert understood["board"] == manifest["board"]["id"]
    assert [field["station"] for field in understood["fields"]] == ["W4"] * len(manifest["fields"])


def test_a_folder_that_is_not_the_goidanich_checkout_is_named(bench):
    (bench.goidanich / "supabase_sync.py").unlink()

    code, report, _ = bench.run()

    assert code == 1
    assert "is not the goidanich checkout" in report["stopped"] and "--goidanich" in report["stopped"]
    assert bench.calls() == []
