#!/usr/bin/env python3
"""Learn equipment by experiment, and save what was learned as skills.

find    list what is connected
learn   try ways to read a device until one passes every check twice in a row
        (``learn`` with ``candidate_path`` tests a reader somebody else wrote)
control vary a control and measure its effect until the response is predictable
observe take one reading from every learned instrument into its journal
round   find, learn what is new, observe, and run one research cycle
list    learned skills, and devices that still need a reader

Each experiment is written down, also the failed ones. A saved skill carries
the experiments that support it.
"""

import datetime as dt
import glob
import hashlib
import json
import math
import os
import random
import re
import secrets
import shutil
import stat
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import controller  # noqa: E402
import reader  # noqa: E402

def _split_dirs(value):
    parts = []
    for chunk in str(value or "").split(","):
        parts.extend(chunk.split(os.pathsep))
    return [part.strip() for part in parts if part.strip()]


def _equipment_defaults():
    journal_dirs = _split_dirs(os.environ.get("NORA_JOURNAL_DIRS")) or ["/tmp/monitors"]
    equipment_dir = (os.environ.get("NORA_EQUIPMENT_DIR") or "").strip()
    state_root = (os.environ.get("NORA_STATE_DIR") or "").strip()
    if equipment_dir:
        state_dir = equipment_dir
    elif state_root:
        state_dir = os.path.join(state_root, "equipment")
    else:
        state_dir = "/tmp/nora/equipment"
    return {
        "root": "/",
        "skills_dir": (os.environ.get("NORA_SKILLS_DIR") or "").strip() or str(HERE.parent),
        "state_dir": state_dir,
        "journal_dir": journal_dirs[0],
    }


DEFAULTS = _equipment_defaults()
DEFAULT_TRUSTED_DIRS = ("/root/.picoclaw/workspace", "/tmp/monitors", "/tmp/nora", str(HERE.parent))
BAUDS = (115200, 9600, 57600, 38400, 19200)
FORMS = ("json", "named", "columns")
# A reading outside these limits means that the way of reading is wrong.
LIMITS = {"_c": (-80, 1300), "_percent": (0, 100), "_kpa": (0, 2000), "_lux": (0, 200000)}
MAX_CANDIDATE_ATTEMPTS = 8
CANDIDATE_CALL_TIMEOUT = 5
CANDIDATE_MEMORY_BYTES = 512 * 1024 * 1024
CANDIDATE_FSIZE_BYTES = 8 * 1024 * 1024
CANDIDATE_OUTPUT_LIMIT = 512 * 1024

# Linux industrial I/O and hardware monitor units, from the kernel's sysfs ABI.
IIO = {"temp": ("temperature_c", 0.001), "humidityrelative": ("humidity_percent", 0.001),
       "pressure": ("pressure_kpa", 1), "illuminance": ("illuminance_lux", 1),
       "voltage": ("voltage_mv", 1), "current": ("current_ma", 1), "accel": ("acceleration_m_s2", 1),
       "anglvel": ("rotation_rad_s", 1), "magn": ("magnetic_field_gauss", 1),
       "concentration": ("concentration_percent", 1), "proximity": ("proximity", 1),
       "distance": ("distance_m", 1), "resistance": ("resistance_ohm", 1),
       "ph": ("ph", 1), "electricalconductivity": ("conductivity_s_m", 1)}
HWMON = {"temp": ("temperature_c", 0.001), "in": ("voltage_mv", 1), "curr": ("current_ma", 1),
         "power": ("power_w", 1e-6), "fan": ("fan_rpm", 1), "humidity": ("humidity_percent", 0.001)}
# I2C addresses of common parts that need a kernel driver or a reader of their own.
KNOWN_I2C = {0x23: "BH1750 light", 0x29: "VL53L0X distance or TSL2591 light", 0x40: "INA219 current or HTU21 humidity",
             0x48: "ADS1115 or PCF8591 analogue input, or TMP102 temperature", 0x57: "MAX30102 pulse",
             0x58: "SGP30 gas", 0x61: "SCD30 CO2", 0x62: "SCD4x CO2", 0x68: "DS3231 clock or MPU6050 motion",
             0x76: "BME280 or BMP280 climate", 0x77: "BME280, BMP280 or BMP180 climate"}


def now():
    return dt.datetime.now(dt.timezone.utc)


def trusted_roots():
    roots = []
    for var in (
        "NORA_STATE_DIR",
        "NORA_SKILLS_DIR",
        "NORA_EQUIPMENT_DIR",
        "NORA_JOURNAL_DIRS",
        "NORA_TRUSTED_ROOTS",
    ):
        value = os.environ.get(var) or ""
        roots.extend(_split_dirs(value))
    roots.extend(DEFAULT_TRUSTED_DIRS)
    return roots


def _absolute_path(raw, label):
    if not isinstance(raw, str) or not raw.strip() or "\x00" in raw:
        raise ValueError(f"{label} is required")
    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = Path.cwd() / candidate
    if ".." in candidate.parts:
        raise ValueError(f"{label} must not contain '..'")
    return candidate


def _reject_symlink_components(candidate, real_root, label):
    parts = candidate.parts
    if not parts:
        return
    current = Path(parts[0])
    for part in parts[1:]:
        current = current / part
        try:
            info = os.lstat(current)
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise ValueError(f"{label} could not be checked for symlinks: {exc}") from exc
        if not stat.S_ISLNK(info.st_mode):
            continue
        try:
            parent_real = Path(os.path.realpath(current.parent))
            target_real = Path(os.path.realpath(current))
        except OSError as exc:
            raise ValueError(f"{label} could not be checked for symlinks: {exc}") from exc
        parent_inside = parent_real == real_root or real_root in parent_real.parents
        target_inside = target_real == real_root or real_root in target_real.parents
        allowed_ancestor_alias = target_real in real_root.parents and not parent_inside
        if parent_inside or target_inside or not allowed_ancestor_alias:
            raise ValueError(f"{label} must not contain symlinks")


def check_path(raw, roots, label):
    candidate = _absolute_path(raw, label)
    if os.path.islink(candidate):
        raise ValueError(f"{label} must not be a symlink")
    try:
        resolved = Path(os.path.realpath(candidate))
    except OSError as exc:
        raise ValueError(f"{label} is not accessible: {exc}") from exc
    matched_root = None
    for root in roots:
        if not isinstance(root, str) or not root.strip():
            continue
        root_path = Path(root)
        if not root_path.is_absolute():
            root_path = Path.cwd() / root_path
        if ".." in root_path.parts:
            continue
        real_root = Path(os.path.realpath(root_path))
        if resolved == real_root or real_root in resolved.parents:
            matched_root = real_root
            break
    if matched_root is None:
        raise ValueError(f"{label} is outside the trusted roots")
    _reject_symlink_components(candidate, matched_root, label)
    return resolved


def ensure_dir(raw, roots, label):
    target = check_path(raw, roots, label)
    pending = []
    current = target
    while not os.path.lexists(current) and current != current.parent:
        pending.append(current)
        current = current.parent
    try:
        info = os.lstat(current)
    except OSError as exc:
        raise ValueError(f"{label} parent is not accessible: {exc}") from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise ValueError(f"{label} parent must be a real directory")
    for directory in reversed(pending):
        try:
            os.mkdir(directory, mode=0o700)
        except FileExistsError:
            pass
        except OSError as exc:
            raise ValueError(f"{label} could not be created: {exc}") from exc
        info = os.lstat(directory)
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise ValueError(f"{label} must be a real directory")
    if not os.path.lexists(target):
        raise ValueError(f"{label} could not be created")
    info = os.lstat(target)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise ValueError(f"{label} must be a real directory")
    return target


def _simulation_root(raw_root):
    if not isinstance(raw_root, str) or not raw_root.strip() or raw_root == "/":
        return None
    try:
        candidate = _absolute_path(raw_root, "root")
    except ValueError:
        return None
    try:
        info = os.lstat(candidate)
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            return None
        resolved = Path(os.path.realpath(candidate))
        temp_root = Path(os.path.realpath("/tmp"))
    except OSError:
        return None
    if resolved.parent != temp_root or not resolved.name.startswith("nora"):
        return None
    try:
        _reject_symlink_components(candidate, resolved, "root")
    except ValueError:
        return None
    return candidate


def _allow_unsandboxed_candidates():
    return os.environ.get("NORA_LEARN_ALLOW_UNSANDBOXED", "").strip().lower() in {
        "1", "true", "yes", "on",
    }


def checked_params(params):
    roots = trusted_roots()
    result = dict(params)
    simulation = _simulation_root(result.get("root"))
    if simulation is not None:
        roots.append(str(simulation))
    for key in ("skills_dir", "state_dir", "journal_dir"):
        result[key] = str(ensure_dir(result.get(key), roots, key))
    root = str(result.get("root") or "/")
    if root != "/":
        result["root"] = str(check_path(root, roots, "root"))
    return result


def read_json(path, default=None):
    path = Path(path)
    if path.is_symlink():
        raise ValueError(f"refusing to read symlink {path}")
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        handle = os.open(str(path), flags)
    except FileNotFoundError:
        if default is not None:
            return default
        raise
    with os.fdopen(handle, "r", encoding="utf-8") as source:
        return json.load(source)


def write_json(path, value):
    path = Path(path)
    if path.is_symlink():
        raise ValueError(f"refusing to replace symlink {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.parent.is_symlink():
        raise ValueError(f"refusing to write through symlink {path.parent}")
    partial = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.partial")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(partial), flags, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(value, indent=1, ensure_ascii=False) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        if path.is_symlink():
            raise ValueError(f"refusing to replace symlink {path}")
        os.replace(partial, path)
    finally:
        if os.path.lexists(partial):
            os.unlink(partial)


def note(params, equipment, record):
    """Every experiment is kept, also the ones that failed."""
    path = Path(params["state_dir"]) / "experiments.jsonl"
    if path.is_symlink():
        raise ValueError("refusing to append to symlink experiments.jsonl")
    path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(path), flags, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(json.dumps({"timestamp": now().isoformat(), "equipment": equipment, **record},
                                ensure_ascii=False) + "\n")


# ---------------------------------------------------------------------------
# Finding equipment
# ---------------------------------------------------------------------------

def text_of(path):
    try:
        return Path(path).read_text().strip()
    except OSError:
        return ""


def find_kernel(root):
    """Instruments for which Linux already has a driver."""
    found, base = [], Path(root)
    for device in sorted(base.glob("sys/bus/iio/devices/iio:device*")):
        channels = []
        for path in sorted(list(device.glob("in_*_input")) + list(device.glob("in_*_raw"))):
            stem, _, form = path.name.rpartition("_")
            kind = re.match(r"in_([a-z]+)", stem).group(1)
            if form == "raw" and (device / f"{stem}_input").exists():
                continue
            name, unit = IIO.get(kind, (kind, 1))
            suffix = stem[len(f"in_{kind}"):].strip("_")
            scale = offset = None
            if form == "raw":
                shared = f"in_{kind}"
                scale = text_of(device / f"{stem}_scale") or text_of(device / f"{shared}_scale")
                offset = text_of(device / f"{stem}_offset") or text_of(device / f"{shared}_offset")
                if not scale:
                    name, unit = f"{kind}_raw", 1
            channels.append({"name": f"{name}_{suffix}" if suffix else name,
                             "path": "/" + str(path.relative_to(base)),
                             "scale": unit * float(scale or 1), "offset": float(offset or 0)})
        if channels:
            found.append({"id": f"iio_{text_of(device / 'name') or device.name}", "kind": "files",
                          "what": f"{text_of(device / 'name') or device.name}, through the Linux driver",
                          "channels": channels})
    for device in sorted(base.glob("sys/class/hwmon/hwmon*")):
        channels = []
        for path in sorted(device.glob("*_input")):
            kind, index = re.match(r"([a-z]+)(\d*)", path.name).groups()
            if kind in HWMON:
                name, unit = HWMON[kind]
                channels.append({"name": f"{name}_{index}", "scale": unit,
                                 "path": "/" + str(path.relative_to(base))})
        if channels:
            name = text_of(device / "name") or device.name
            found.append({"id": f"monitor_{name}", "kind": "files",
                          "what": f"{name} hardware monitor", "channels": channels})
    for device in sorted(base.glob("sys/bus/w1/devices/28-*")):
        found.append({"id": f"probe_{device.name[3:]}", "kind": "files",
                      "what": "DS18B20 temperature probe on the 1-Wire bus",
                      "channels": [{"name": "temperature_c", "scale": 0.001, "pattern": r"YES[\s\S]*t=(-?\d+)",
                                    "path": "/" + str((device / "w1_slave").relative_to(base))}]})
    zones = [zone for zone in sorted(base.glob("sys/class/thermal/thermal_zone*")) if text_of(zone / "temp")]
    if zones:
        found.append({"id": "board_temperature", "kind": "files", "what": "temperature of the computer itself",
                      "channels": [{"name": f"{reader.channel_name(text_of(zone / 'type') or zone.name)}_c",
                                    "scale": 0.001, "path": "/" + str((zone / "temp").relative_to(base))}
                                   for zone in zones]})
    return found


def find_i2c(root):
    """Addresses that answer. One byte is read; nothing is written."""
    found = []
    for path in sorted(Path(root).glob("dev/i2c-*")):
        for address in range(0x08, 0x78):
            try:
                reader.i2c_exchange(str(path), address, b"", 0, 1)
            except OSError:  # nobody there, or a kernel driver already owns it
                continue
            chips = [chip for chip, entry in reader.CHIPS.items() if address in entry[0]]
            guess = " or ".join(chips) or KNOWN_I2C.get(address)
            found.append({"id": f"{path.name.replace('-', '')}_{address:02x}", "kind": "i2c",
                          "path": str(path), "address": address, "chips": chips,
                          "what": f"{guess or 'unknown part'} at I2C address 0x{address:02x}"})
    return found


def find_tables(folders):
    found = []
    for folder in folders:
        for path in sorted(glob.glob(os.path.join(folder, "*.csv"))):
            found.append({"id": reader.channel_name(Path(path).stem), "kind": "table", "path": path,
                          "what": f"table written by an instrument, {Path(path).name}"})
    return found


def as_list(value):
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    return list(value or [])


def find(params):
    root = params["root"]
    found = find_kernel(root) + find_i2c(root)
    for path in sorted(glob.glob(os.path.join(root, "dev/ttyUSB*")) + glob.glob(os.path.join(root, "dev/ttyACM*"))):
        found.append({"id": f"serial_{Path(path).name.lower()}", "kind": "serial", "path": path,
                      "what": f"instrument on the serial port {Path(path).name}"})
    for path in as_list(params.get("serial_ports")):
        found.append({"id": f"serial_{reader.channel_name(Path(path).name)}", "kind": "serial", "path": path,
                      "what": f"instrument on the serial port {path}"})
    found += find_tables(as_list(params.get("table_dirs")))
    counts = {}
    for item in found:  # two identical sensors stay two instruments
        item["id"] = reader.channel_name(item["id"])
        counts[item["id"]] = counts.get(item["id"], 0) + 1
        if counts[item["id"]] > 1:
            item["id"] += f"_{counts[item['id']]}"
    return found


# ---------------------------------------------------------------------------
# Learning to read
# ---------------------------------------------------------------------------

def ways_to_read(item, root):
    """The experiments worth trying on this device, most likely first."""
    if item["kind"] == "files":
        yield "read the files of the Linux driver", {"kind": "files", "channels": item["channels"]}
        # One broken channel should not hide the good ones.
        for channel in item["channels"] if len(item["channels"]) > 1 else []:
            yield f"read only {channel['name']}", {"kind": "files", "channels": [channel]}
    elif item["kind"] == "serial":
        for baud in BAUDS:
            for form in FORMS:
                yield f"{baud} baud, {form} lines", {"kind": "serial", "path": item["path"],
                                                     "baud": baud, "form": form}
    elif item["kind"] == "i2c":
        for chip in item["chips"]:
            yield f"measure as {chip}", {"kind": "i2c", "path": item["path"],
                                         "address": item["address"], "chip": chip}
    elif item["kind"] == "table":
        yield "read the last row", {"kind": "table", "path": item["path"],
                                    "time_column": time_column(item["path"])}


def time_column(path):
    from datetime import datetime
    rows = reader.table_rows(path)[:5]
    for key in (rows[0] if rows else {}):
        try:
            for row in rows:
                datetime.fromisoformat(str(row[key]).replace("Z", "+00:00"))
            if any(mark in str(rows[0][key]) for mark in "-:"):
                return key
        except (TypeError, ValueError):
            continue
    return None


def examine(take, readings, interval, sleep=time.sleep):
    """One experiment: repeat a reading and describe what came back."""
    rows, errors, durations = [], [], []
    for index in range(readings):
        started = time.monotonic()
        try:
            rows.append(take())
        except Exception as exc:
            errors.append(str(exc)[:200])
            if getattr(exc, "fatal", False):
                break
            # A method that never answers is not worth the full series.
            if len(errors) >= 3 and not rows:
                break
        durations.append(time.monotonic() - started)
        if index + 1 < readings:
            sleep(interval)
    channels, problems = {}, []
    attempted = len(rows) + len(errors)
    if len(rows) < 0.9 * attempted:
        problems.append(f"only {len(rows)} of {attempted} readings worked"
                        + (f"; the last error: {errors[-1]}" if errors else ""))
    names = sorted(set().union(*rows)) if rows else []
    for name in names:
        values = [row[name] for row in rows if name in row]
        if len(values) < len(rows):
            problems.append(f"{name} was missing in {len(rows) - len(values)} readings")
            continue
        if not all(math.isfinite(value) for value in values):
            problems.append(f"{name} is not a finite number")
            continue
        low, high = next((limits for unit, limits in LIMITS.items() if name.endswith(unit)
                          or f"{unit}_" in name), (-math.inf, math.inf))
        if min(values) < low or max(values) > high:
            problems.append(f"{name} is outside what is possible ({min(values):g} to {max(values):g})")
        jumps = [abs(b - a) for a, b in zip(values, values[1:])]
        steps = [jump for jump in jumps if jump > 0]
        channels[name] = {
            "median": round(statistics.median(values), 6), "lowest": min(values), "highest": max(values),
            "noise": round(statistics.median(jumps), 6) if jumps else 0.0,
            "smallest_step": round(min(steps), 6) if steps else None, "changed": bool(steps),
        }
    if rows and not channels:
        problems.append("no channel was present in every reading")
    return {"passed": not problems, "problems": problems, "readings": len(rows), "attempted": attempted,
            "seconds_per_reading": round(statistics.median(durations), 4) if durations else None,
            "channels": channels}


def save_skill(params, name, files, description, body, equipment, history):
    """Put a finished skill in place in one step, next to the others."""
    target = Path(params["skills_dir"]) / name
    drafts_root = Path(params["state_dir"]) / "drafts"
    draft = drafts_root / name
    if target.is_symlink():
        raise ValueError(f"the skill target {name} must not be a symlink")
    if os.path.lexists(target) and not (target / "equipment.json").exists():
        raise ValueError(f"a skill called {name} exists and was not learned here")
    if os.path.lexists(drafts_root):
        info = os.lstat(drafts_root)
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise ValueError("the drafts folder must be a real directory")
    else:
        drafts_root.mkdir(parents=True, mode=0o700)
    if draft.is_symlink():
        raise ValueError(f"the draft folder for {name} must not be a symlink")
    shutil.rmtree(draft, ignore_errors=True)
    draft.mkdir(parents=True, mode=0o700)
    for source, file_name in files:
        shutil.copy(source, draft / file_name)
    (draft / "run.sh").write_text('#!/bin/sh\nexec python3 "$(dirname "$0")/run.py"\n')
    (draft / "run.sh").chmod(0o755)
    write_json(draft / "equipment.json", equipment)
    (draft / "experiments.jsonl").write_text(
        "".join(json.dumps(item, ensure_ascii=False) + "\n" for item in history))
    (draft / "SKILL.md").write_text(
        f"---\nname: {name}\nexec_type: shell\ncommand: ./run.sh\ninput_format: stdin\n"
        f"output_format: json\ntimeout: 60\ndescription: {json.dumps(description, ensure_ascii=False)}\n---\n{body}")
    replaced = target.with_name(f".{name}.old")
    arriving = target.with_name(f".{name}.new")
    for leftover in (replaced, arriving):
        if leftover.is_symlink():
            raise ValueError(f"refusing to replace symlink {leftover}")
    shutil.rmtree(replaced, ignore_errors=True)
    if os.path.lexists(target):
        if target.is_symlink() or not target.is_dir():
            raise ValueError(f"the skill target {name} must be a real directory")
        target.rename(replaced)
    # The state folder may be on another disk, where a rename is not possible.
    shutil.rmtree(arriving, ignore_errors=True)
    shutil.copytree(draft, arriving)
    arriving.rename(target)
    shutil.rmtree(replaced, ignore_errors=True)
    shutil.rmtree(draft, ignore_errors=True)
    return str(target)


def channel_table(channels):
    lines = ["| Channel | Seen while learning | Noise | Smallest step |", "|---|---|---|---|"]
    for name, item in channels.items():
        step = item["smallest_step"] if item["changed"] else "did not change"
        lines.append(f"| `{name}` | {item['lowest']:g} to {item['highest']:g} | {item['noise']:g} | {step} |")
    return "\n".join(lines)


def learn_to_read(params, item):
    """Try one way after another until one passes, then check it once more."""
    readings, interval = int(params.get("readings") or 12), float(params.get("interval") or 0.2)
    history, name = [], f"read_{item['id']}"
    for way, source in ways_to_read(item, params["root"]):
        take = lambda: reader.read(source, params["root"])  # noqa: E731
        for series in (1, 2):
            result = examine(take, readings, interval)
            record = {"experiment": len(history) + 1, "way": way, "series": series, **result}
            history.append(record)
            note(params, item["id"], record)
            if not result["passed"]:
                break
        else:
            equipment = {"name": item["id"], "what": item["what"], "source": source,
                         "learned_at": now().isoformat(), "way": way, "experiments": len(history),
                         "seconds_per_reading": result["seconds_per_reading"], "channels": result["channels"]}
            path = save_skill(
                params, name, [(HERE / "reader.py", "run.py")], f"Read {item['what']}",
                f"# Read {item['what']}\n\nLearned by experiment on {now().date()}: {way}. "
                f"{len(history)} series of readings, of which the last two passed every check.\n\n"
                f"{channel_table(result['channels'])}\n\nThe experiments are in `experiments.jsonl`.\n",
                equipment, history)
            forget_failure(params, item["id"])
            return {"equipment": item["id"], "learned": True, "skill": name, "path": path, "way": way,
                    "experiments": len(history), "channels": result["channels"]}
    problem = history[-1]["problems"][-1] if history else "no way of reading it is built in"
    failure = {"equipment": item["id"], "learned": False, "what": item["what"],
               "experiments": len(history), "problem": problem,
               "next": ("Write a reader from the manual of the device, as a skill folder with SKILL.md and "
                        "run.sh that prints its values as JSON, and call learn with its candidate_path.")}
    remember_failure(params, item, failure)
    return failure


def failures(params):
    try:
        value = read_json(Path(params["state_dir"]) / "not_learned.json", {})
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def remember_failure(params, item, failure):
    write_json(Path(params["state_dir"]) / "not_learned.json",
               {**failures(params), item["id"]: {**failure, "tried_at": now().isoformat()}})


def forget_failure(params, identity):
    known = failures(params)
    if known.pop(identity, None) is not None:
        write_json(Path(params["state_dir"]) / "not_learned.json", known)


def _copy_tree_no_symlinks(source, destination):
    source, destination = Path(source), Path(destination)
    destination.mkdir(parents=True, mode=0o700, exist_ok=False)
    for base, dirs, files in os.walk(source, followlinks=False):
        dirs.sort()
        files.sort()
        relative = Path(base).relative_to(source)
        for name in dirs:
            path = Path(base) / name
            info = os.lstat(path)
            if stat.S_ISLNK(info.st_mode):
                raise ValueError(f"candidate contains a symlink: {path.relative_to(source)}")
            if not stat.S_ISDIR(info.st_mode):
                raise ValueError(f"candidate contains a special file: {path.relative_to(source)}")
            (destination / relative / name).mkdir(mode=0o700)
        for name in files:
            path = Path(base) / name
            rel = path.relative_to(source)
            info = os.lstat(path)
            if stat.S_ISLNK(info.st_mode):
                raise ValueError(f"candidate contains a symlink: {rel}")
            if not stat.S_ISREG(info.st_mode):
                raise ValueError(f"candidate contains a special file: {rel}")
            if info.st_size > 5 * 1024 * 1024:
                raise ValueError(f"candidate file is too large: {rel}")
            source_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
            source_fd = os.open(str(path), source_flags)
            try:
                with os.fdopen(source_fd, "rb") as handle:
                    source_fd = None
                    data = handle.read()
            finally:
                if source_fd is not None:
                    os.close(source_fd)
            target = destination / rel
            target_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
            target_fd = os.open(str(target), target_flags, 0o600)
            with os.fdopen(target_fd, "wb") as handle:
                handle.write(data)
            os.chmod(str(target), stat.S_IMODE(info.st_mode) & 0o777)


def _tree_digest(root):
    root = Path(root)
    digest = hashlib.sha256()
    for base, dirs, files in os.walk(root, followlinks=False):
        dirs.sort()
        files.sort()
        rel_base = os.path.relpath(base, root)
        digest.update(b"D:" + rel_base.encode("utf-8", "surrogateescape") + b"\0")
        for name in dirs:
            if os.path.islink(os.path.join(base, name)):
                raise ValueError("symlink found in candidate snapshot")
        for name in files:
            path = Path(base) / name
            info = os.lstat(path)
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
                raise ValueError("non-regular file found in candidate snapshot")
            rel = os.path.relpath(path, root)
            digest.update(
                b"F:" + rel.encode("utf-8", "surrogateescape") + b":"
                + oct(stat.S_IMODE(info.st_mode)).encode() + b"\0"
            )
            with open(path, "rb") as handle:
                for chunk in iter(lambda: handle.read(65536), b""):
                    digest.update(chunk)
    return digest.hexdigest()


def _set_tree_readonly(root):
    root = Path(root)
    for base, dirs, files in os.walk(root, topdown=False, followlinks=False):
        for name in files:
            path = Path(base) / name
            info = os.lstat(path)
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
                raise ValueError("candidate snapshot contains a non-regular file")
            os.chmod(str(path), stat.S_IMODE(info.st_mode) & ~0o222)
        info = os.lstat(base)
        os.chmod(str(base), stat.S_IMODE(info.st_mode) & ~0o222)


def _restore_owner_write(root):
    for base, dirs, files in os.walk(root, followlinks=False):
        for name in files:
            path = Path(base) / name
            info = os.lstat(path)
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
                raise ValueError("installed candidate contains a non-regular file")
            os.chmod(str(path), stat.S_IMODE(info.st_mode) | 0o200)
        info = os.lstat(base)
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise ValueError("installed candidate contains a non-directory")
        os.chmod(str(base), stat.S_IMODE(info.st_mode) | 0o700)


def _tree_state(root):
    root = Path(root)
    try:
        root_info = os.lstat(root)
    except OSError as exc:
        raise ValueError(f"candidate tree is missing: {exc}")
    if stat.S_ISLNK(root_info.st_mode) or not stat.S_ISDIR(root_info.st_mode):
        raise ValueError("candidate tree root must be a real directory")
    entries = [("D", ".", stat.S_IMODE(root_info.st_mode))]
    for base, dirs, files in os.walk(root, followlinks=False):
        dirs.sort()
        files.sort()
        for name in dirs:
            path = Path(base) / name
            info = os.lstat(path)
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
                raise ValueError("non-directory found in candidate tree")
            entries.append(("D", os.path.relpath(path, root), stat.S_IMODE(info.st_mode)))
        for name in files:
            path = Path(base) / name
            info = os.lstat(path)
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
                raise ValueError("non-regular file found in candidate tree")
            entries.append((
                "F", os.path.relpath(path, root), stat.S_IMODE(info.st_mode), info.st_size,
                info.st_mtime_ns, info.st_ctime_ns, info.st_ino,
            ))
    return _tree_digest(root), tuple(entries)


def _chown_tree(root, uid, gid):
    for base, dirs, files in os.walk(root, followlinks=False):
        info = os.lstat(base)
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise ValueError("test copy contains a non-directory")
        os.chown(base, uid, gid)
        for name in dirs + files:
            path = Path(base) / name
            info = os.lstat(path)
            if stat.S_ISLNK(info.st_mode):
                raise ValueError("test copy contains a symlink")
            os.chown(path, uid, gid)


def _candidate_test_parent(name, identity):
    bases = ("/tmp",)
    for base in bases:
        try:
            parent = Path(tempfile.mkdtemp(prefix=f"nora-learn-{name}-", dir=base))
        except OSError:
            continue
        os.chmod(parent, 0o700)
        return parent
    raise controller.SandboxViolation("could not create a sandbox directory for the candidate")


def _sandbox_env(home, tmpdir):
    interpreter_dir = str(Path(sys.executable).resolve().parent)
    path = os.pathsep.join(dict.fromkeys((
        interpreter_dir, "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin",
    )))
    return {
        "PATH": path,
        "HOME": str(home),
        "TMPDIR": str(tmpdir),
        "TEMP": str(tmpdir),
        "TMP": str(tmpdir),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONNOUSERSITE": "1",
    }


def _remove_tree(path):
    path = Path(path)
    if not os.path.lexists(path):
        return
    if os.path.islink(path):
        os.unlink(path)
        return
    for base, dirs, files in os.walk(path, topdown=False, followlinks=False):
        for name in files:
            child = Path(base) / name
            try:
                info = os.lstat(child)
                if stat.S_ISLNK(info.st_mode):
                    os.unlink(child)
                else:
                    os.chmod(child, stat.S_IMODE(info.st_mode) | 0o200)
            except OSError:
                pass
        try:
            info = os.lstat(base)
            os.chmod(base, stat.S_IMODE(info.st_mode) | 0o200)
        except OSError:
            pass
    shutil.rmtree(path, ignore_errors=True)


def _validate_skill_folder(path):
    check = subprocess.run(
        [sys.executable, str(HERE.parent / "validate_skill" / "run.py")],
        input=json.dumps({"candidate_path": str(path)}).encode(),
        capture_output=True,
        timeout=60,
        check=False,
    )
    try:
        verdict = json.loads(check.stdout or b"{}")
    except ValueError:
        verdict = {
            "status": "error",
            "message": (check.stderr or check.stdout or b"").decode("utf-8", "replace")[:300],
        }
    if check.returncode == 0 and verdict.get("status") == "success":
        return True, None
    failed = verdict.get("failed_checks") or verdict.get("message") or "validation failed"
    if isinstance(failed, list):
        failed = ", ".join(str(item) for item in failed)
    return False, f"failed checks: {failed}"


def learn_candidate(params):
    """Experiment with a reader that PicoClaw or a person wrote.

    The answer lists every problem in words, so the author can correct the
    draft and call again. The candidate is tested from a disposable copy in a
    constrained sandbox, and installed from a separate validated snapshot
    when two series in a row pass and neither tree changed.
    """
    params = checked_params(params)
    raw_candidate = params.get("candidate_path")
    if not raw_candidate:
        raise ValueError("candidate_path is required")
    candidate_path = Path(raw_candidate)
    if ".." in candidate_path.parts:
        raise ValueError("candidate_path must not contain '..'")
    if os.path.islink(candidate_path) or not candidate_path.is_dir():
        raise ValueError("candidate_path must be a real directory")
    candidate = candidate_path.resolve()
    name = str(params.get("name") or candidate.name)
    if not re.fullmatch(r"[a-z][a-z0-9_]{1,60}", name):
        raise ValueError("the name of a skill is lower-case letters, digits and underscores")
    target = Path(params["skills_dir"]) / name
    if os.path.lexists(target) or target.is_symlink():
        raise ValueError(f"a skill called {name} exists already")
    counter = Path(params["state_dir"]) / "candidates.json"
    attempts = read_json(counter, {})
    if not isinstance(attempts, dict):
        attempts = {}
    if attempts.get(name, 0) >= MAX_CANDIDATE_ATTEMPTS:
        return {"equipment": name, "learned": False, "experiments": attempts[name],
                "problem": f"{MAX_CANDIDATE_ATTEMPTS} drafts failed. A person should look at the device."}
    attempts[name] = attempts.get(name, 0) + 1
    write_json(counter, attempts)

    install_parent = None
    test_parent = None
    test_skill = None
    test_baseline = None
    install_state = None
    before = None
    result = None
    history = []
    installed_path = None
    try:
        candidates_dir = Path(params["state_dir"]) / "candidates"
        if os.path.lexists(candidates_dir):
            info = os.lstat(candidates_dir)
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
                raise ValueError("the candidates folder must be a real directory")
        else:
            candidates_dir.mkdir(parents=True, mode=0o700)
        install_parent = Path(tempfile.mkdtemp(prefix=f"{name}_install_", dir=str(candidates_dir)))
        os.chmod(install_parent, 0o700)
        snapshot = install_parent / "snapshot"
        try:
            _copy_tree_no_symlinks(candidate, snapshot)
        except Exception as exc:
            result = {"passed": False, "channels": {}, "problems": [str(exc)]}
        if result is None:
            _set_tree_readonly(snapshot)
            before = _tree_digest(snapshot)
            install_state = _tree_state(snapshot)
            ok, problem = _validate_skill_folder(snapshot)
            if not ok:
                result = {"passed": False, "channels": {}, "problems": [problem]}
            else:
                identity = controller.unprivileged_identity()
                simulation = _simulation_root(params.get("root"))
                if identity is None and simulation is None and not _allow_unsandboxed_candidates():
                    result = {
                        "passed": False,
                        "channels": {},
                        "problems": [
                            "candidate sandbox requires UID separation; run as root with an "
                            "unprivileged account, use a /tmp/nora simulation root, or "
                            "explicitly set NORA_LEARN_ALLOW_UNSANDBOXED=1 for trusted drafts"
                        ],
                    }
            if result is None:
                test_parent = _candidate_test_parent(name, identity)
                test_skills = test_parent / "skills"
                test_skills.mkdir(mode=0o700)
                test_skill = test_skills / name
                _copy_tree_no_symlinks(snapshot, test_skill)
                _restore_owner_write(test_skill)
                home = test_parent / "home"
                tmpdir = test_parent / "tmp"
                home.mkdir(mode=0o700)
                tmpdir.mkdir(mode=0o700)
                if identity is not None:
                    _chown_tree(test_parent, identity[0], identity[1])
                sandbox = {
                    "env": _sandbox_env(home, tmpdir),
                    "cpu_seconds": CANDIDATE_CALL_TIMEOUT,
                    "memory_bytes": CANDIDATE_MEMORY_BYTES,
                    "fsize_bytes": CANDIDATE_FSIZE_BYTES,
                    "output_limit": CANDIDATE_OUTPUT_LIMIT,
                    "max_processes": 64,
                }
                if identity is not None:
                    sandbox.update({"uid": identity[0], "gid": identity[1]})
                test_baseline = _tree_state(test_skill)

                def take():
                    try:
                        before_test = _tree_state(test_skill)
                        before_install = _tree_state(snapshot)
                    except Exception as exc:
                        raise controller.SandboxViolation(
                            f"the candidate changed while it was being tested: {exc}")
                    error = None
                    answer = None
                    try:
                        answer = controller.call_skill(
                            test_skills, name, params.get("params") or {},
                            timeout=CANDIDATE_CALL_TIMEOUT, sandbox=sandbox,
                        )
                    except Exception as exc:
                        error = exc
                    try:
                        after_test = _tree_state(test_skill)
                        after_install = _tree_state(snapshot)
                    except Exception as exc:
                        raise controller.SandboxViolation(
                            f"the candidate changed while it was being tested: {exc}")
                    if after_test != before_test or after_test != test_baseline:
                        raise controller.SandboxViolation("the candidate changed while it was being tested")
                    if after_install != before_install or after_install != install_state:
                        raise controller.SandboxViolation("the candidate snapshot changed while it was being tested")
                    if error is not None:
                        raise error
                    return {key: float(value) for key, value in answer.items()
                            if isinstance(value, (int, float)) and not isinstance(value, bool)}

                for _ in range(2):
                    outcome = examine(take, int(params.get("readings") or 12), float(params.get("interval") or 0.2))
                    history.append(outcome)
                    try:
                        current_test = _tree_state(test_skill)
                        current_install = _tree_state(snapshot)
                    except Exception as exc:
                        result = {"passed": False, "channels": {},
                                  "problems": [f"the candidate changed while it was being tested: {exc}"]}
                        break
                    if current_test != test_baseline:
                        result = {"passed": False, "channels": {},
                                  "problems": ["the candidate changed while it was being tested"]}
                        break
                    if current_install != install_state or _tree_digest(snapshot) != before:
                        result = {"passed": False, "channels": {},
                                  "problems": ["the candidate snapshot changed while it was being tested"]}
                        break
                    result = outcome
                    if not outcome["passed"]:
                        break
                if result is not None and result["passed"]:
                    try:
                        current_test = _tree_state(test_skill)
                        current_install = _tree_state(snapshot)
                    except Exception as exc:
                        result = {"passed": False, "channels": {},
                                  "problems": [f"the candidate changed while it was being tested: {exc}"]}
                    else:
                        if current_test != test_baseline:
                            result = {"passed": False, "channels": {},
                                      "problems": ["the candidate changed while it was being tested"]}
                        elif current_install != install_state or _tree_digest(snapshot) != before:
                            result = {"passed": False, "channels": {},
                                      "problems": ["the candidate snapshot changed while it was being tested"]}
                        else:
                            ok, problem = _validate_skill_folder(snapshot)
                            if not ok:
                                result = {"passed": False, "channels": {}, "problems": [problem]}
                            elif _tree_state(snapshot) != install_state:
                                result = {"passed": False, "channels": {},
                                          "problems": ["the candidate snapshot changed while it was being tested"]}

        if result is None:
            result = {"passed": False, "channels": {}, "problems": ["validation did not finish"]}
        if not history:
            history.append(result)
        for record in history:
            note(params, name, {"draft": attempts[name], **record})
        answer = {"equipment": name, "learned": result["passed"], "draft": attempts[name],
                  "drafts_left": MAX_CANDIDATE_ATTEMPTS - attempts[name], "problems": result["problems"],
                  "channels": result["channels"]}
        if not result["passed"]:
            return answer

        def preinstall_problem():
            if test_skill is not None:
                try:
                    current_test = _tree_state(test_skill)
                except Exception as exc:
                    return f"the candidate changed before installation: {exc}"
                if test_baseline is not None and current_test != test_baseline:
                    return "the candidate changed before installation"
            try:
                current_install = _tree_state(snapshot)
            except Exception as exc:
                return f"the candidate snapshot changed before installation: {exc}"
            if install_state is not None and current_install != install_state:
                return "the candidate snapshot changed before installation"
            if _tree_digest(snapshot) != before:
                return "the candidate snapshot changed before installation"
            return None

        # Allow any delayed writer to show itself, then verify no mutation.
        time.sleep(0.05)
        problem = preinstall_problem()
        if problem:
            answer["learned"] = False
            answer["problems"] = [problem]
            return answer
        ok, problem = _validate_skill_folder(snapshot)
        if not ok:
            answer["learned"] = False
            answer["problems"] = [problem]
            return answer
        problem = preinstall_problem()
        if problem:
            answer["learned"] = False
            answer["problems"] = [problem]
            return answer

        arriving = None
        try:
            arriving = Path(tempfile.mkdtemp(prefix=f".{name}.new.", dir=params["skills_dir"]))
            arriving.rmdir()
            _copy_tree_no_symlinks(snapshot, arriving)
            if _tree_digest(arriving) != before:
                raise ValueError("candidate snapshot changed during installation")
            problem = preinstall_problem()
            if problem:
                raise ValueError(problem)
            _restore_owner_write(arriving)
            experiments_path = arriving / "experiments.jsonl"
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(str(experiments_path), flags, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.writelines(json.dumps(item, ensure_ascii=False) + "\n" for item in history)
            write_json(arriving / "equipment.json", {
                "name": name, "what": str(params.get("what") or name), "learned_at": now().isoformat(),
                "source": None, "call": {"skill": name, "params": params.get("params") or {}},
                "experiments": len(history), "channels": result["channels"]})
            if os.path.lexists(target) or target.is_symlink():
                raise ValueError(f"a skill called {name} appeared during installation")
            problem = preinstall_problem()
            if problem:
                raise ValueError(problem)
            arriving.rename(target)
            os.chmod(target, 0o755)
            arriving = None
        finally:
            if arriving is not None:
                _remove_tree(arriving)
        attempts.pop(name, None)
        write_json(counter, attempts)
        if params.get("equipment"):
            forget_failure(params, str(params["equipment"]))
        installed_path = str(target)
        return {**answer, "skill": name, "path": installed_path}
    finally:
        if test_parent is not None:
            _remove_tree(test_parent)
        if install_parent is not None:
            _remove_tree(install_parent)


# ---------------------------------------------------------------------------
# Learning to control
# ---------------------------------------------------------------------------

def normalise_control(control):
    """Validate the safe range a person gave and normalise whole-number bounds inward."""
    if not isinstance(control, dict):
        raise ValueError("control must be an object")
    for key in ("skill", "parameter", "min", "max"):
        if control.get(key) is None:
            raise ValueError(f"the control needs its {key}: the safe range is a person's decision")
    try:
        low, high = float(control["min"]), float(control["max"])
        rest = float(control.get("rest", low))
    except (TypeError, ValueError):
        raise ValueError("the safe range needs numeric min, max and rest")
    if not all(math.isfinite(value) for value in (low, high, rest)):
        raise ValueError("the safe range must be finite")
    if not low < high or not low <= rest <= high:
        raise ValueError("the safe range needs min below max, and rest inside it")
    if control.get("whole_numbers"):
        whole_low, whole_high = float(math.ceil(low)), float(math.floor(high))
        if whole_low >= whole_high:
            raise ValueError("the safe range needs at least two whole numbers")
        rounded_rest = float(round(rest))
        if not whole_low <= rounded_rest <= whole_high:
            raise ValueError("the rest setting rounds outside the safe range")
        low, high, rest = whole_low, whole_high, rounded_rest
    return {**control, "min": low, "max": high, "rest": rest}


def learn_to_control(params, sleep=time.sleep):
    """Vary one setting, predict each result before measuring it, stop when right.

    The person gives the control and the range that is safe. The first
    experiments cover the range. Each later one goes where the response is
    known least, and is predicted first. Three correct predictions in a row
    and an old setting that still gives its old value end the learning.
    """
    params = checked_params(params)
    control, observe = params.get("control"), params.get("observe")
    if not isinstance(control, dict) or not isinstance(observe, dict):
        raise ValueError("control needs a control and an observe description")
    control = normalise_control(control)
    low, high = control["min"], control["max"]
    rest = control["rest"]
    name = str(params.get("name") or f"set_{reader.channel_name(observe.get('key'))}")
    if not re.fullmatch(r"[a-z][a-z0-9_]{1,60}", name):
        raise ValueError("the name of a skill is lower-case letters, digits and underscores")
    spec = {"control": control, "observe": observe,
            "settle_seconds": float(params.get("settle_seconds", 2)), "readings": int(params.get("readings") or 3)}
    bench = controller.Bench(params["skills_dir"], spec, sleep)
    limit = max(8, min(100, int(params.get("max_experiments") or 30)))
    order = random.Random(params.get("seed"))
    points, history, streak = {}, [], 0

    def run(setting, predicted=None, purpose="cover the range"):
        setting = bench.set(setting)
        measured = bench.measure()
        record = {"experiment": len(history) + 1, "purpose": purpose, "setting": setting,
                  "predicted": predicted, "measured": measured}
        history.append(record)
        note(params, name, record)
        return setting, measured

    def outcome(learned, **extra):
        return {"equipment": name, "learned": learned, "experiments": len(history),
                "response": [[x, y] for x, y in sorted(points.items())], **extra}

    try:
        bench.set(rest)
        still = [bench.measure(settle=index == 0) for index in range(5)]
        noise = statistics.median(abs(b - a) for a, b in zip(still, still[1:]))
        first = [low + (high - low) * share for share in (0, 0.25, 0.5, 0.75, 1)]
        order.shuffle(first)  # so that a slow drift does not look like a response
        for setting in first:
            setting, measured = run(setting)
            points[setting] = measured
        span = max(points.values()) - min(points.values())
        if span <= max(4 * noise, 1e-9):
            return outcome(False, noise=noise, problem="changing the setting had no measurable effect")
        tolerance = float(params.get("tolerance") or max(3 * noise, 0.02 * span))
        while len(history) < limit:
            known = sorted(points.items())
            # The widest unexplored step in the measured value, or in the setting.
            (x0, _), (x1, _) = max(zip(known, known[1:]), key=lambda pair: (
                abs(pair[1][1] - pair[0][1]) / span + (pair[1][0] - pair[0][0]) / (high - low)))
            setting = x0 + (x1 - x0) * order.uniform(0.35, 0.65)
            if control.get("whole_numbers"):
                setting = float(round(setting))
                if setting in points:
                    streak = 3  # no setting left between the known ones
            if streak < 3:
                predicted = controller.interpolate(known, setting)
                setting, measured = run(setting, predicted, "test a prediction")
                streak = streak + 1 if abs(measured - predicted) <= tolerance else 0
                points[setting] = measured
                continue
            setting = order.choice([x for x, _ in known])
            _, again = run(setting, points[setting], "repeat an old setting")
            if abs(again - points[setting]) > 1.5 * tolerance:
                return outcome(False, noise=noise, tolerance=tolerance, problem=(
                    f"setting {setting:g} gave {points[setting]:g} before and {again:g} now: something else "
                    "changes the measurement, or it needs longer to settle"))
            # A few quiet readings can make the noise look too small. The misses
            # of the predictions show it as well, and the effect must stand
            # clear of both before it counts as something learned.
            misses = [abs(item["measured"] - item["predicted"]) for item in history
                      if item["predicted"] is not None]
            span = max(points.values()) - min(points.values())
            if span < 8 * max(noise, statistics.median(misses)):
                return outcome(False, noise=noise, tolerance=tolerance, problem=(
                    "changing the setting had no effect that stands clear of the noise"))
            known = sorted(points.items())
            rises = [b[1] - a[1] for a, b in zip(known, known[1:])]
            # Noise can bend a flat stretch, so only a clear turn counts.
            up, down = sum(r for r in rises if r > 0), -sum(r for r in rises if r < 0)
            one_direction = min(up, down) <= 2 * tolerance
            backwards = []  # (value, setting), rising, so that a value leads to one setting
            if one_direction:
                sign = 1 if up >= down else -1
                for x, y in known:
                    if not backwards or sign * y > sign * backwards[-1][0]:
                        backwards.append([y, x])
                backwards.sort()
            errors = [abs(item["measured"] - item["predicted"]) for item in history
                      if item["purpose"] == "test a prediction"][-3:]
            equipment = {"name": name, "bench": spec, "response": [list(point) for point in known],
                         "setting_for": backwards, "tolerance": tolerance, "noise": noise, "one_direction": one_direction,
                         "learned_at": now().isoformat(), "experiments": len(history)}
            path = save_skill(
                params, name, [(HERE / "controller.py", "run.py")],
                f"Set {observe['key']} with {control['parameter']} of {control['skill']}",
                f"# Set {observe['key']}\n\nLearned in {len(history)} experiments on {now().date()}. "
                f"`{control['parameter']}` of `{control['skill']}` from {low:g} to {high:g} moves "
                f"`{observe['key']}` from {known[0][1]:g} to {known[-1][1]:g}. The last predictions were right "
                f"within {max(errors, default=0):.3g}; the tolerance is {tolerance:.3g}.\n\n"
                "Call it with `target` (the value wanted) or `setting`. It answers with the value measured "
                "afterwards. Values outside the range that was tried are refused.\n\n"
                "The experiments are in `experiments.jsonl`.\n", equipment, history)
            return outcome(True, skill=name, path=path, noise=noise, tolerance=tolerance,
                           one_direction=one_direction, prediction_errors=errors)
        return outcome(False, noise=noise, tolerance=tolerance, problem=(
            f"after {len(history)} experiments the response is still not predictable within {tolerance:.3g}"))
    finally:
        bench.set(rest)  # whatever happened, leave the equipment at rest


# ---------------------------------------------------------------------------
# Using what was learned
# ---------------------------------------------------------------------------

def learned(params):
    result = []
    for path in sorted(Path(params["skills_dir"]).glob("*/equipment.json")):
        if path.is_symlink() or path.parent.is_symlink():
            continue
        try:
            result.append((path.parent.name, read_json(path)))
        except (OSError, ValueError):
            continue
    return result


def new_table_rows(params, name, source):
    """Rows added since the last look, each with its own time."""
    path = reader.newest_file(source["path"])
    rows = reader.table_rows(path)
    marks = Path(params["state_dir"]) / "tables.json"
    seen = read_json(marks, {})
    if not isinstance(seen, dict):
        seen = {}
    start = seen.get(name, 0)
    if not isinstance(start, int) or isinstance(start, bool) or start < 0 or start > len(rows):
        start = 0
    column, entries = source.get("time_column"), []
    for row in rows[start:]:
        values = reader.table_values(row, column)
        if values:
            entries.append({"timestamp": row[column] if column else now().isoformat(), **values})
    write_json(marks, {**seen, name: len(rows)})
    return entries


def observe(params):
    """One reading of every learned instrument, each into its own journal."""
    params = checked_params(params)
    taken, problems = [], []
    for name, equipment in learned(params):
        if "bench" in equipment:
            continue
        try:
            source = equipment.get("source")
            if source and source["kind"] == "table":
                entries = new_table_rows(params, name, source)
            elif source:
                entries = [{"timestamp": now().isoformat(), **reader.read(source, params["root"])}]
            else:
                call = equipment["call"]
                answer = controller.call_skill(params["skills_dir"], call["skill"], call["params"])
                entries = [{"timestamp": now().isoformat(),
                            **{key: answer[key] for key in equipment["channels"] if key in answer}}]
            journal = Path(params["journal_dir"]) / f"{name}.jsonl"
            if journal.is_symlink():
                raise ValueError(f"refusing to append to symlink journal {journal}")
            journal.parent.mkdir(parents=True, exist_ok=True)
            flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(str(journal), flags, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.writelines(json.dumps(entry) + "\n" for entry in entries)
            taken.append({"skill": name, "rows": len(entries)})
        except Exception as exc:
            problems.append({"skill": name, "problem": str(exc)[:200]})
    return {"observed": taken, "problems": problems}


def learn(params):
    params = checked_params(params)
    if params.get("candidate_path"):
        return [learn_candidate(params)]
    wanted = params.get("equipment")
    found = find(params)
    if wanted:
        found = [item for item in found if item["id"] == wanted]
        if not found:
            raise ValueError(f"{wanted} is not connected; mode find lists what is")
    else:  # only what is new: neither learned nor tried without success
        known = {equipment.get("name") for _, equipment in learned(params)} | set(failures(params))
        found = [item for item in found if item["id"] not in known]
    return [learn_to_read(params, item) for item in found]


def round_of_work(params):
    params = checked_params(params)
    results, readings = learn(params), observe(params)
    answer = {"learned": [item for item in results if item["learned"]],
              "needs_a_reader": sorted(failures(params)), **readings}
    if str(params.get("research", "true")).lower() not in {"false", "0", "no"}:
        research = {"mode": "cycle", "journal_dirs": params["journal_dir"]}
        research.update({key: params[key] for key in ("evidence_journal", "pack_dirs") if key in params})
        if params.get("research_state_dir"):
            research["state_dir"] = params["research_state_dir"]
        done = subprocess.run([sys.executable, str(HERE.parent / "research_agent" / "run.py")],
                              input=json.dumps(research).encode(), capture_output=True, timeout=90, check=False)
        cycle = json.loads(done.stdout or b"{}")
        answer["research"] = {key: cycle.get(key) for key in ("status", "raised", "reason", "error") if cycle.get(key)}
        answer["research"]["findings"] = [
            {key: item.get(key) for key in ("subject", "analysis", "verdict", "open_question")}
            for item in cycle.get("investigated") or [] if item.get("verdict") in
            {"material_unresolved", "resolved_local"}]
    return answer


def main():
    try:
        text = sys.stdin.read().strip()
        raw_params = json.loads(text) if text else {}
        if not isinstance(raw_params, dict):
            raise ValueError("parameters must be a JSON object")
        params = {**_equipment_defaults(), **{key: value for key, value in raw_params.items()
                                              if value not in (None, "")}}
        params = checked_params(params)
        mode = str(params.get("mode") or "find")
        if mode == "find":
            result = {"found": [{key: item[key] for key in ("id", "what", "kind")} for item in find(params)]}
        elif mode == "learn":
            result = {"results": learn(params)}
        elif mode == "control":
            result = learn_to_control(params)
        elif mode == "observe":
            result = observe(params)
        elif mode == "round":
            result = round_of_work(params)
        elif mode == "list":
            result = {"learned": [{"skill": name, "what": item.get("what") or item["name"],
                                   "experiments": item["experiments"], "learned_at": item["learned_at"]}
                                  for name, item in learned(params)],
                      "needs_a_reader": failures(params)}
        else:
            raise ValueError(f"unknown mode: {mode}")
        print(json.dumps({"status": "success", "mode": mode, **result}, ensure_ascii=False))
        return 0
    except Exception as exc:
        print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    sys.exit(main())
