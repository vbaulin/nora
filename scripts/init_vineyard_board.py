#!/usr/bin/env python3
"""Turn a board that has the base system into a working vineyard board.

Everything this installs comes from two checkouts on this computer: this
repository (the agent's skills and the scheduler) and goidanich (the disease
models). It runs over ssh, in this order, and can be run again after a step
failed:

  1. reads the configuration here and looks at the board: every field must
     name a weather station; Python, PyYAML and crond must be on the board;
  2. creates the folders;
  3. copies the configuration of the vineyard (agent_config.yaml);
  4. writes the two connection lines of the shared database into the board's
     .env, taken from the goidanich checkout's own .env;
  5. copies the code of both repositories (scripts/sync_vineyard_board.sh);
  6. checks that the board can read its configuration and that every field
     names a weather station;
  7. connects the board with its setup number: the board makes its own key
     and registers itself.

It never copies a key to a board and never reads one from it. A board that
already has a configuration is left alone: update it with
scripts/sync_vineyard_board.sh instead.

Not in either repository, so not installed here: the base system itself (the
agent's programs under /opt/picoclaw and /root/nano-os-agent, their libraries
and boot scripts), Wi-Fi, and /root/.picoclaw/telegram.env.
"""

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile

WORKSPACE = "/root/.picoclaw/workspace"
REPO = f"{WORKSPACE}/goidanich"
FOLDERS = (
    f"{WORKSPACE}/goidanich/results",
    f"{WORKSPACE}/skills",
    f"{WORKSPACE}/scripts",
    f"{WORKSPACE}/pico",
    "/root/nano-os-agent/skills",
    "/root/nano-os-agent/tasks",
)
SETUP_NUMBER_DIGITS = 24
# The names under which a checkout's .env may hold the two public settings.
URL_NAMES = ("SUPABASE_URL", "VITE_SUPABASE_URL")
KEY_NAMES = ("SUPABASE_ANON_KEY", "SUPABASE_PUBLISHABLE_KEY", "VITE_SUPABASE_PUBLISHABLE_KEY")
# Present on the board from the first change until the board has read its
# configuration. While it is there, a run that stopped may be repeated, also
# with a corrected configuration.
STARTED = f"{REPO}/.init_started"
BY_HAND = (
    "/root/.picoclaw/telegram.env with the bot token and the chat (mode 0600); without it the board sends no messages",
    "METEOCAT_API_KEY in the board's .env if you have one; without it forecasts come from Open-Meteo",
    "Wi-Fi, if the board is not on a cable",
)
READ_FIELDS = """
import json, sys
from field_config import load_board_and_fields
_, board, fields = load_board_and_fields(sys.argv[1])
print(json.dumps({"board": board.get("id"), "fields": [
    {"id": field["id"], "station": field.get("station_code") or (field.get("metadata") or {}).get("station_code")}
    for field in fields
]}))
"""


class Stop(Exception):
    """A step could not be done; the message says what to do."""


class Board:
    """One board, reached with ssh and scp as the deployment script does."""

    def __init__(self, address, ssh_options=""):
        self.address = address
        self.options = shlex.split(ssh_options or "")

    def run(self, script, timeout=300):
        """Run a shell script on the board. It travels on standard input, so
        nothing in it shows up in a process list on this computer."""
        done = subprocess.run(
            ["ssh", *self.options, self.address, "sh -s"],
            input=script, capture_output=True, text=True, timeout=timeout,
        )
        return done.returncode, done.stdout, done.stderr

    def copy(self, source, target):
        done = subprocess.run(
            ["scp", "-q", *self.options, str(source), f"{self.address}:{target}"],
            capture_output=True, text=True, timeout=300,
        )
        if done.returncode != 0:
            raise Stop(f"could not copy {Path(source).name} to the board: {done.stderr.strip()[-300:]}")


def setup_number_digits(number):
    digits = re.sub(r"[ -]", "", str(number or ""))
    if not re.fullmatch(rf"\d{{{SETUP_NUMBER_DIGITS}}}", digits):
        raise Stop(f"a setup number has {SETUP_NUMBER_DIGITS} digits")
    return digits


def looks_like_a_secret_key(value):
    """The key that may do anything in the database must never reach a board."""
    if value.startswith("sb_secret_"):
        return True
    parts = value.split(".")
    if len(parts) == 3:
        try:
            payload = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
        except (ValueError, UnicodeDecodeError):
            return False
        return isinstance(payload, dict) and payload.get("role") == "service_role"
    return False


def connection_lines(env_path):
    """The address of the shared database and its public key, and nothing else.

    Both are the same for every board and for the website. The board's own
    key is not here: the board makes it when it is connected.
    """
    values = {}
    try:
        text = Path(env_path).read_text(encoding="utf-8")
    except OSError as exc:
        raise Stop(f"{env_path} could not be read: {exc.strerror}") from exc
    for line in text.splitlines():
        name, separator, value = line.strip().partition("=")
        if separator and not name.startswith("#"):
            values[name.strip()] = value.strip().strip('"').strip("'")
    url = next((values[name] for name in URL_NAMES if values.get(name)), None)
    key = next((values[name] for name in KEY_NAMES if values.get(name)), None)
    if not url or not key:
        raise Stop(f"{env_path} needs the database address ({URL_NAMES[0]}) and its public key ({KEY_NAMES[0]})")
    if not re.fullmatch(r"https://[A-Za-z0-9.-]+(:\d+)?/?", url):
        raise Stop(f"{URL_NAMES[0]} in {env_path} is not an https address")
    if looks_like_a_secret_key(key) or not re.fullmatch(r"[A-Za-z0-9._-]+", key):
        raise Stop(f"the key in {env_path} is not a public key; a board must never get the secret one")
    return {"SUPABASE_URL": url, "SUPABASE_ANON_KEY": key}


def state_of(board):
    """What is on the board already. Reads no secret."""
    code, out, err = board.run(f"""
python=$(python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null || echo missing)
echo "python=$python"
echo "yaml=$(python3 -c 'import yaml; print("yes")' 2>/dev/null || echo no)"
echo "crond=$([ -x /usr/sbin/crond ] && echo yes || echo no)"
echo "agent=$([ -x /root/nano-os-agent/nano-os-agent ] && echo yes || echo no)"
echo "gateway=$([ -x /opt/picoclaw/picoclaw ] && echo yes || echo no)"
echo "config=$([ -f {REPO}/agent_config.yaml ] && md5sum < {REPO}/agent_config.yaml | cut -d' ' -f1 || echo none)"
echo "database=$([ -f {REPO}/goidanich.db ] && echo yes || echo no)"
echo "started=$([ -f {STARTED} ] && echo yes || echo no)"
echo "key=$(grep -q '^BOARD_KEY=' {REPO}/.env 2>/dev/null && echo yes || echo no)"
""", timeout=60)
    if code != 0:
        raise Stop(f"the board does not answer over ssh: {err.strip()[-300:] or out.strip()[-300:]}")
    state = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
    missing = [name for name in ("python", "yaml", "crond", "config") if name not in state]
    if missing:
        raise Stop(f"the board gave no answer about: {', '.join(missing)}")
    return state


def check_base(state):
    needed = []
    if state["python"] == "missing":
        needed.append("python3")
    if state["yaml"] != "yes":
        needed.append("the PyYAML module for python3")
    if state["crond"] != "yes":
        needed.append("/usr/sbin/crond")
    if needed:
        raise Stop("the base system on this board lacks " + ", ".join(needed)
                   + "; install the base system first (INSTALL_BOARD.md)")
    return [text for name, text in (
        ("agent", "/root/nano-os-agent/nano-os-agent (the agent that answers in the chat)"),
        ("gateway", "/opt/picoclaw/picoclaw (the chat gateway)"),
    ) if state.get(name) != "yes"]


def make_folders(board):
    script = ["set -e", *(f"mkdir -p {folder}" for folder in FOLDERS), f"touch {STARTED}"]
    code, _, err = board.run("\n".join(script) + "\n")
    if code != 0:
        raise Stop(f"could not create the folders: {err.strip()[-300:]}")


def without_station(understood):
    without = [field["id"] for field in understood["fields"] if not field["station"]]
    if not understood["fields"]:
        raise Stop("the configuration names no field")
    if without:
        raise Stop("no weather station is named for: " + ", ".join(without)
                   + ". Save the configuration again in the setup wizard while online, or find the station with "
                   "`python3 stations.py --nearest LATITUDE LONGITUDE` in goidanich and add it as station_code.")


def read_here(args, config_path):
    """Read the configuration with goidanich's own reader before the board is touched."""
    done = subprocess.run(
        [sys.executable, "-c", READ_FIELDS, str(Path(config_path).resolve())],
        cwd=args.goidanich, capture_output=True, text=True, timeout=120,
    )
    if done.returncode != 0:
        if "No module named" in done.stderr:
            return None  # this computer cannot read it; the board checks it after the copy
        raise Stop(f"the configuration cannot be read: {done.stderr.strip().splitlines()[-1][-300:]}")
    understood = json.loads(done.stdout.strip().splitlines()[-1])
    without_station(understood)
    return understood


def configuration_files(args, folder):
    """The files that describe the vineyard, as paths on this computer."""
    if args.config:
        return {"agent_config.yaml": Path(args.config)}
    rootfs = Path(folder) / "rootfs"
    (rootfs / "etc").mkdir(parents=True)
    (rootfs / "root").mkdir()
    command = [sys.executable, str(Path(__file__).with_name("provision_vineyard_sd.py")),
               "--manifest", args.manifest, "--rootfs", str(rootfs)]
    done = subprocess.run(command, capture_output=True, text=True, timeout=300)
    if done.returncode != 0:
        raise Stop(f"the manifest was not accepted: {(done.stderr or done.stdout).strip()[-500:]}")
    made = rootfs / "root" / ".picoclaw"
    return {
        "agent_config.yaml": made / "workspace" / "goidanich" / "agent_config.yaml",
        "board_manifest.json": made / "workspace" / "goidanich" / "board_manifest.json",
        "board_inventory.json": made / "board_inventory.json",
    }


def install_configuration(board, files):
    for name, source in files.items():
        target = "/root/.picoclaw" if name == "board_inventory.json" else REPO
        board.copy(source, f"{target}/{name}")
    code, _, err = board.run(f"chmod 600 {REPO}/agent_config.yaml\n")
    if code != 0:
        raise Stop(f"could not protect the configuration: {err.strip()[-300:]}")


def write_connection(board, lines):
    """Add the two public lines to the board's .env unless it has them.

    The file is never read back, and a line the board already has is kept.
    """
    script = [f'F={REPO}/.env', "umask 077", 'touch "$F"', 'chmod 600 "$F"']
    for name, value in lines.items():
        script.append(
            f"if grep -q '^{name}=' \"$F\"; then echo kept={name}; "
            f"else printf '%s=%s\\n' {name} {shlex.quote(value)} >> \"$F\"; echo added={name}; fi"
        )
    code, out, err = board.run("set -e\n" + "\n".join(script) + "\n")
    if code != 0:
        raise Stop(f"could not write the connection lines: {err.strip()[-300:]}")
    said = [line.split("=", 1) for line in out.splitlines() if "=" in line]
    return {what: [name for kind, name in said if kind == what] for what in ("added", "kept")}


def copy_code(args, board):
    environment = dict(os.environ, BOARD=board.address, GOIDANICH_ROOT=str(Path(args.goidanich).resolve()))
    done = subprocess.run([args.sync_script], env=environment, capture_output=True, text=True, timeout=3600)
    if done.returncode != 0:
        tail = "\n".join((done.stdout + "\n" + done.stderr).strip().splitlines()[-12:])
        raise Stop(f"copying the code stopped:\n{tail}")


def read_on_board(board):
    """Ask the board's own code what it understands of its configuration."""
    code, out, err = board.run(
        f"cd {REPO} && python3 - agent_config.yaml <<'PYTHON'{READ_FIELDS}PYTHON\n", timeout=120,
    )
    try:
        understood = json.loads(out.strip().splitlines()[-1])
    except (IndexError, ValueError):
        raise Stop(f"the board cannot read its configuration: {(err or out).strip()[-400:]}") from None
    without_station(understood)
    board.run(f"rm -f {STARTED}\n")
    return understood


def first_answer(out):
    """The JSON object a board command printed, whatever stands around it."""
    return json.JSONDecoder().raw_decode(out[out.index("{"):])[0]


def connect(board, digits):
    """Have the board make its own key and register it with its setup number.

    The number is used once and is worthless afterwards; the key never leaves
    the board and is not printed by it.
    """
    code, out, err = board.run(
        f"cd {REPO} && python3 supabase_sync.py --setup-number {digits}\n", timeout=300,
    )
    try:
        answer = first_answer(out)
    except ValueError:
        raise Stop(f"connecting gave no answer: {(err or out).strip()[-400:]}") from None
    connected = answer.get("connected") or {}
    if code != 0 or not connected.get("ok"):
        raise Stop(f"the board was not connected: {connected.get('reason') or (err or out).strip()[-300:]}")
    code, out, err = board.run(f"cd {REPO} && python3 supabase_sync.py --check-board-key\n", timeout=120)
    try:
        checked = first_answer(out)
    except ValueError:
        checked = {"ok": False, "reason": (err or out).strip()[-300:]}
    if not checked.get("ok"):
        raise Stop(f"the board was connected, but its key is not accepted: {checked.get('reason')}")
    return {"board": connected.get("board"), "registered_as": checked.get("registered_as")}


def initialise(args, board):
    report = {"board": board.address, "steps": []}

    def done(step, **what):
        report["steps"].append({"step": step, **what})

    digits = setup_number_digits(args.setup_number) if args.setup_number else None
    if not (Path(args.goidanich) / "supabase_sync.py").exists():
        raise Stop(f"{args.goidanich} is not the goidanich checkout; name it with --goidanich")
    lines = connection_lines(Path(args.goidanich) / ".env")
    with tempfile.TemporaryDirectory() as folder:
        files = configuration_files(args, folder)
        try:
            local = hashlib.md5(files["agent_config.yaml"].read_bytes()).hexdigest()
        except OSError as exc:
            raise Stop(f"{files['agent_config.yaml']} could not be read: {exc.strerror}") from exc
        understood = read_here(args, files["agent_config.yaml"])
        if understood:
            done("configuration read here", **understood)

        state = state_of(board)
        missing_base = check_base(state)
        in_use = state["config"] not in ("none", local) or (state["config"] == "none" and state.get("database") == "yes")
        if in_use and state.get("started") != "yes":
            raise Stop("this board already has a vineyard configuration; it is left as it is. "
                       "Update its code with scripts/sync_vineyard_board.sh.")
        done("looked at the board", python=state["python"], missing_from_base_system=missing_base,
             has_a_key=state.get("key") == "yes")
        if args.dry_run:
            report["dry_run"] = True
            return report

        make_folders(board)
        done("folders")
        install_configuration(board, files)
        done("configuration", files=sorted(files))
    done("connection lines", **write_connection(board, lines))
    copy_code(args, board)
    done("code of both repositories")
    done("configuration read by the board", **read_on_board(board))
    if digits:
        done("connected", **connect(board, digits))
    elif state.get("key") != "yes":
        report["not_connected"] = ("no setup number was given; run this again with --setup-number, "
                                   "or use the setup wizard on the board")
    report["still_by_hand"] = list(BY_HAND)
    return report


def parse_args(argv=None):
    here = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--board", required=True, help="How ssh reaches the board, for example root@192.168.1.50")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--config", help="agent_config.yaml written by the setup wizard")
    source.add_argument("--manifest", help="Board manifest JSON for scripts/provision_vineyard_sd.py")
    parser.add_argument("--setup-number", help="The board's setup number; connects it at the end")
    parser.add_argument("--goidanich", default=str(here.parent.parent / "goidanich"), help="The goidanich checkout")
    parser.add_argument("--sync-script", default=str(here / "sync_vineyard_board.sh"), help=argparse.SUPPRESS)
    parser.add_argument("--dry-run", action="store_true", help="Look at the board and stop before changing it")
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    board = Board(args.board, os.environ.get("SSH_OPTIONS", ""))
    try:
        report = initialise(args, board)
    except (Stop, subprocess.TimeoutExpired, FileNotFoundError) as stop:
        why = str(stop) if isinstance(stop, Stop) else f"{type(stop).__name__}: {stop}"
        print(json.dumps({"ok": False, "board": args.board, "stopped": why}, indent=2, ensure_ascii=False))
        return 1
    print(json.dumps({"ok": True, **report}, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
