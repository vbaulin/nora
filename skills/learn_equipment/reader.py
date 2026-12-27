#!/usr/bin/env python3
"""Read one instrument, as described by ``equipment.json`` beside this file.

``learn_equipment`` finds the description by experiment and saves a copy of
this file with it, so a learned skill works on its own. Reading only: the
single thing ever sent to a device is the documented "measure now" command of
an I2C sensor whose answer carries a checksum.
"""

import csv
import glob
import json
import os
import re
import select
import stat
import sys
import time
from pathlib import Path

NUMBER = r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?"
PAIR = re.compile(rf"([A-Za-z][A-Za-z0-9_ ]{{0,30}}?)\s*[:=]\s*({NUMBER})\s*([A-Za-z%°/]*)")
I2C_SLAVE = 0x0703


def channel_name(text):
    return re.sub(r"[^a-z0-9]+", "_", str(text).lower()).strip("_") or "value"


# --- Values the Linux kernel already presents as text files ---------------

def _rooted_path(root, path):
    raw = str(path or "")
    if not raw or "\x00" in raw:
        raise ValueError("invalid reader path")
    rel = raw.lstrip("/")
    parts = Path(rel).parts
    if any(part in ("..", "") for part in parts):
        raise ValueError(f"unsafe reader path: {path}")
    root_path = Path(root).resolve()
    target = root_path / rel
    resolved = target.resolve()
    if resolved != root_path and root_path not in resolved.parents:
        raise ValueError(f"reader path escapes the root: {path}")
    return resolved


def read_files(spec, root="/"):
    """Each channel is one file with one number: value = (raw + offset) * scale."""
    values = {}
    for channel in spec["channels"]:
        text = _rooted_path(root, channel["path"]).read_text().strip()
        if channel.get("pattern"):
            found = re.search(channel["pattern"], text)
            if not found:
                raise ValueError(f"no reading in {channel['path']}")
            text = found.group(1)
        raw = float(text) + float(channel.get("offset", 0))
        values[channel["name"]] = round(raw * float(channel.get("scale", 1)), 6)
    return values


# --- Instruments that print lines on a serial port -------------------------

def parse_line(line, form):
    line = line.strip()
    if form == "json":
        data = json.loads(line)
        if not isinstance(data, dict):
            raise ValueError("not a JSON object")
        return {channel_name(key): float(value) for key, value in data.items()
                if isinstance(value, (int, float)) and not isinstance(value, bool)}
    if form == "named":
        values = {}
        for name, value, unit in PAIR.findall(line):
            unit = {"%": "percent", "°c": "c"}.get(unit.lower(), unit)
            values[channel_name(f"{name} {unit}" if unit else name)] = float(value)
        return values
    if form == "columns":
        parts = [part for part in re.split(r"[,;\t ]+", line) if part]
        if not parts or not all(re.fullmatch(NUMBER, part) for part in parts):
            raise ValueError("not a row of numbers")
        return {f"column_{index}": float(part) for index, part in enumerate(parts, 1)}
    raise ValueError(f"unknown line form: {form}")


def serial_lines(path, baud, count=1, timeout=6.0):
    """Whole lines from a serial port, opened for reading only."""
    import termios
    flags = os.O_RDONLY | os.O_NOCTTY | os.O_NONBLOCK
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    handle = os.open(path, flags)
    try:
        speed = getattr(termios, f"B{int(baud)}")
        mode = termios.tcgetattr(handle)
        mode[0], mode[1], mode[3] = 0, 0, 0  # raw input, no output processing, no echo
        mode[2] = termios.CS8 | termios.CREAD | termios.CLOCAL
        mode[4] = mode[5] = speed
        termios.tcsetattr(handle, termios.TCSANOW, mode)
        termios.tcflush(handle, termios.TCIFLUSH)
        data, deadline = b"", time.monotonic() + timeout
        # The first line is usually cut in half, so one more is read than asked.
        while data.count(b"\n") < count + 1 and time.monotonic() < deadline:
            if select.select([handle], [], [], 0.2)[0]:
                try:
                    data += os.read(handle, 4096)
                except BlockingIOError:
                    continue
        return [line.decode("utf-8", "strict") for line in data.split(b"\n")[1:-1]][:count]
    finally:
        os.close(handle)


def read_serial(spec, root="/"):
    lines = serial_lines(spec["path"], spec["baud"])
    if not lines:
        raise ValueError(f"nothing arrived on {spec['path']} at {spec['baud']} baud")
    return parse_line(lines[-1], spec["form"])


# --- I2C sensors whose answers carry a checksum ----------------------------

def crc8(data):
    crc = 0xFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = ((crc << 1) ^ 0x31) & 0xFF if crc & 0x80 else (crc << 1) & 0xFF
    return crc


def words(data):
    if len(data) != 6 or any(crc8(data[i:i + 2]) != data[i + 2] for i in (0, 3)):
        raise ValueError("the checksum of the answer is wrong")
    return data[0] << 8 | data[1], data[3] << 8 | data[4]


def sht3x(data):
    temperature, humidity = words(data)
    return {"temperature_c": -45 + 175 * temperature / 65535,
            "humidity_percent": 100 * humidity / 65535}


def sht4x(data):
    temperature, humidity = words(data)
    return {"temperature_c": -45 + 175 * temperature / 65535,
            "humidity_percent": min(100.0, max(0.0, -6 + 125 * humidity / 65535))}


def aht20(data):
    if len(data) != 7 or crc8(data[:6]) != data[6]:
        raise ValueError("the checksum of the answer is wrong")
    humidity = data[1] << 12 | data[2] << 4 | data[3] >> 4
    temperature = (data[3] & 0x0F) << 16 | data[4] << 8 | data[5]
    return {"temperature_c": temperature / 2 ** 20 * 200 - 50,
            "humidity_percent": humidity / 2 ** 20 * 100}


# chip: addresses, command, wait in seconds, length of the answer, decoder
CHIPS = {
    "SHT4x": ((0x44,), b"\xfd", 0.02, 6, sht4x),
    "SHT3x": ((0x44, 0x45), b"\x24\x00", 0.02, 6, sht3x),
    "AHT20": ((0x38,), b"\xac\x33\x00", 0.09, 7, aht20),
}


def i2c_exchange(path, address, command, wait, length):
    import fcntl
    flags = os.O_RDWR
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    handle = os.open(path, flags)
    try:
        fcntl.ioctl(handle, I2C_SLAVE, address)
        if command:
            os.write(handle, command)
            time.sleep(wait)
        return os.read(handle, length)
    finally:
        os.close(handle)


def read_i2c(spec, root="/"):
    _, command, wait, length, decode = CHIPS[spec["chip"]]
    answer = i2c_exchange(spec["path"], int(spec["address"]), command, wait, length)
    return {name: round(value, 3) for name, value in decode(answer).items()}


# --- Instruments whose software writes a table ------------------------------

def table_rows(path):
    """Rows of a CSV or JSONL file as dictionaries."""
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    handle = os.open(str(path), flags)
    with os.fdopen(handle, "r", encoding="utf-8-sig", errors="replace") as source:
        text = source.read()
    if str(path).endswith(".jsonl"):
        rows = []
        for line in text.splitlines():
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if isinstance(item, dict):
                rows.append(item)
        return rows
    first = text.split("\n", 1)[0]
    delimiter = max(",;\t", key=first.count)
    return list(csv.DictReader(text.splitlines(), delimiter=delimiter))


def table_values(row, time_column):
    values = {}
    for key, value in row.items():
        if key in (None, time_column) or isinstance(value, (list, bool)):
            continue
        try:
            values[channel_name(key)] = float(value)
        except (TypeError, ValueError):
            continue
    return values


def newest_file(pattern):
    paths = []
    for path in glob.glob(pattern):
        try:
            info = os.lstat(path)
        except OSError:
            continue
        if stat.S_ISREG(info.st_mode) and not os.path.islink(path):
            paths.append(path)
    if not paths:
        raise ValueError(f"no file matches {pattern}")
    paths.sort(key=os.path.getmtime)
    return paths[-1]


def read_table(spec, root="/"):
    pattern = str(spec.get("path") or "")
    if not pattern or "\x00" in pattern or ".." in Path(pattern).parts:
        raise ValueError("unsafe table path")
    rows = table_rows(newest_file(pattern))
    if not rows:
        raise ValueError("the table has no rows yet")
    return table_values(rows[-1], spec.get("time_column"))


READERS = {"files": read_files, "serial": read_serial, "i2c": read_i2c, "table": read_table}


def read(spec, root="/"):
    values = READERS[spec["kind"]](spec, root)
    if not values:
        raise ValueError("the answer holds no numbers")
    return values


def main():
    try:
        spec = json.loads((Path(__file__).resolve().parent / "equipment.json").read_text())
        print(json.dumps({"status": "success", "equipment": spec["name"], **read(spec["source"])}))
        return 0
    except Exception as exc:
        print(json.dumps({"status": "error", "error": str(exc)}))
        return 1


if __name__ == "__main__":
    sys.exit(main())
