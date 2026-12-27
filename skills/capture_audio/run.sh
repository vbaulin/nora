#!/bin/sh
# capture_audio - Record audio via maix Python library
# IMPORTANT: PicoClaw (PID 550) holds the ALSA device hw:0,0 in non-blocking mode.
# So we MUST use the maix.audio.Recorder API to avoid conflicts.
#
# Environment inputs: SKILL_DURATION, SKILL_OUTPUT_PATH, SKILL_SAMPLE_RATE

DURATION="${SKILL_DURATION:-5}"
OUTPUT_PATH="${SKILL_OUTPUT_PATH:-/tmp/record.wav}"
SAMPLE_RATE="${SKILL_SAMPLE_RATE:-16000}"

BASE_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
SKILLS_DIR="$(dirname "$BASE_DIR")"

export SKILL_DURATION="$DURATION"
export SKILL_OUTPUT_PATH="$OUTPUT_PATH"
export SKILL_SAMPLE_RATE="$SAMPLE_RATE"

exec python3 - "$SKILLS_DIR" << 'PYEOF'
import gc
import json
import os
import secrets
import signal
import stat
import sys
import wave
from pathlib import Path


SKILLS_ROOT = Path(sys.argv[1]).resolve()
LEGACY_OUTPUTS = (
    "/tmp/capture.wav", "/tmp/record.wav", "/tmp/test_audio.wav",
    "/tmp/environment_event.wav", "/tmp/audio.wav", "/tmp/test_mic.wav", "/tmp/event.wav",
)
PROTECTED_NAMES = {
    "program.yaml", "nora.env", ".env", "agent_config.yaml", "equipment.json",
    "proactive_field.db", "proposals.db", "config", "configuration",
}
PROTECTED_SUFFIXES = {
    ".yaml", ".yml", ".env", ".db", ".sqlite", ".json", ".jsonl", ".toml", ".ini", ".conf", ".cfg",
}


def sigsegv_handler(sig, frame):
    print(json.dumps({"status": "error", "code": "SIGSEGV", "message": "Audio driver crash"}))
    sys.exit(1)


signal.signal(signal.SIGSEGV, sigsegv_handler)


def fail(message):
    print(json.dumps({"status": "error", "message": message}))
    sys.exit(1)


def split_env(name):
    value = os.environ.get(name) or ""
    parts = value.replace(",", os.pathsep).split(os.pathsep)
    return [part.strip() for part in parts if part.strip()]


def protected_roots():
    roots = [Path("/root/.picoclaw/workspace")]
    for raw in split_env("PICOCLAW_HOME"):
        roots.append(Path(raw) / "workspace")
    roots.append(SKILLS_ROOT)
    for raw in split_env("NORA_SKILLS_DIR"):
        roots.append(Path(raw))
    protected = []
    for root in roots:
        try:
            lexical = Path(os.path.normpath(os.path.abspath(str(root))))
        except Exception:
            continue
        for variant in (lexical, lexical.resolve(strict=False)):
            if variant not in protected:
                protected.append(variant)
    return protected


def _has_symlink(path, anchor):
    path = Path(path)
    anchor = Path(anchor)
    if not (path == anchor or anchor in path.parents):
        return True
    current = path
    while True:
        if os.path.islink(current):
            return True
        if current == anchor or current.parent == current:
            break
        current = current.parent
    return False


def _has_root_symlink(path):
    path = Path(path)
    current = Path("/")
    for index, part in enumerate(path.parts[1:], start=1):
        current = current / part
        if os.path.islink(current):
            if index == 1:
                continue
            return True
    return False


def trusted_roots():
    records = []
    seen = set()

    def add(raw, anchor=None):
        if not raw:
            return
        try:
            root = Path(os.path.normpath(os.path.abspath(str(raw))))
            anchor_path = Path(os.path.normpath(os.path.abspath(str(anchor or raw))))
        except Exception:
            return
        if root == Path("/") or anchor_path == Path("/"):
            return
        if not (root == anchor_path or anchor_path in root.parents):
            return
        if _has_root_symlink(root) or _has_symlink(root, anchor_path):
            return
        key = (str(root), str(anchor_path))
        if key in seen:
            return
        seen.add(key)
        records.append((root, anchor_path))

    for var in (
        "NORA_TRUSTED_ROOTS", "NORA_MEDIA_DIRS", "NORA_MEDIA_DIR",
        "NORA_CAPTURE_DIR", "NORA_OUTBOX_DIR", "PICOCLAW_OUTBOX",
    ):
        for raw in split_env(var):
            add(raw)
    for state in split_env("NORA_STATE_DIR"):
        for sub in ("media", "capture", "outbox"):
            add(os.path.join(state, sub), anchor=state)
    add("/tmp/nora")
    return records


def overwritable_files():
    return {
        Path(os.path.normpath("/tmp/nora/vision_sync.jpg")),
    }


def _real_directory(path):
    path = Path(path)
    if not path.is_dir():
        return False
    if not os.path.islink(path):
        return True
    allowed = {Path("/tmp"), Path("/private/tmp")}
    if path not in allowed:
        return False
    return os.path.realpath(path) in {str(item) for item in allowed}


def prepare_parent(parent, anchor):
    parent = Path(parent)
    anchor = Path(anchor)
    if not (parent == anchor or anchor in parent.parents):
        raise ValueError("output_path parent is outside the allowed capture directories")
    start = anchor
    missing = []
    while not os.path.lexists(start) and start.parent != start:
        missing.append(start)
        start = start.parent
    if not _real_directory(start):
        raise ValueError("output_path parent must be a real directory")
    directories = list(reversed(missing))
    if anchor not in directories:
        directories.append(anchor)
    if parent != anchor:
        current = anchor
        for part in parent.relative_to(anchor).parts:
            current = current / part
            directories.append(current)
    for directory in directories:
        if os.path.lexists(directory):
            info = os.lstat(directory)
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
                raise ValueError("output_path parent must be a real directory")
            continue
        if not _real_directory(directory.parent):
            raise ValueError("output_path parent must be a real directory")
        try:
            os.mkdir(directory, 0o700)
            os.chmod(directory, 0o700)
        except FileExistsError:
            pass
        info = os.lstat(directory)
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise ValueError("output_path parent must be a real directory")


def validate_output(raw):
    if not isinstance(raw, str) or not raw or "\x00" in raw or "\n" in raw or "\r" in raw:
        raise ValueError("output_path is required")
    candidate_raw = Path(raw)
    if not candidate_raw.is_absolute() or ".." in candidate_raw.parts:
        raise ValueError("output_path must be an absolute path without '..'")
    candidate = Path(os.path.normpath(raw))
    if candidate == Path("/"):
        raise ValueError("output_path must be a file path")
    if os.path.islink(candidate) or _has_root_symlink(candidate):
        raise ValueError("output_path must not contain symlinks")
    resolved_candidate = candidate.resolve(strict=False)
    for forbidden in protected_roots():
        if candidate == forbidden or forbidden in candidate.parents:
            raise ValueError("output_path must not be inside workspace or skills directories")
        if resolved_candidate == forbidden or forbidden in resolved_candidate.parents:
            raise ValueError("output_path must not be inside workspace or skills directories")
    for check in (candidate, resolved_candidate):
        if check.name in PROTECTED_NAMES or check.suffix.lower() in PROTECTED_SUFFIXES:
            raise ValueError("output_path must not overwrite a protected config or data file")
    legacy = {Path(os.path.normpath(path)) for path in LEGACY_OUTPUTS}
    if candidate in legacy:
        if not _real_directory(candidate.parent):
            raise ValueError("output_path parent must be a real directory")
        if os.path.lexists(candidate):
            info = os.lstat(candidate)
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
                raise ValueError("output_path must be a regular file path")
        return candidate
    matched = None
    for root, anchor in trusted_roots():
        if root in candidate.parents:
            matched = (root, anchor)
            break
    if matched is None:
        raise ValueError("output_path is outside the allowed capture directories")
    root, anchor = matched
    if _has_symlink(candidate, anchor):
        raise ValueError("output_path must not contain symlinks")
    if os.path.lexists(candidate):
        info = os.lstat(candidate)
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            raise ValueError("output_path must be a regular file path")
        if candidate not in overwritable_files():
            raise ValueError("output_path must not overwrite an existing file")
    prepare_parent(candidate.parent, anchor)
    if os.path.islink(candidate):
        raise ValueError("output_path must not be a symlink")
    if _has_symlink(candidate.parent, anchor):
        raise ValueError("output_path must not contain symlinks")
    if not candidate.parent.is_dir():
        raise ValueError("output_path parent must be a real directory")
    return candidate


try:
    try:
        duration = int(os.environ.get("SKILL_DURATION", "5"))
    except ValueError:
        raise ValueError("duration must be an integer")
    if duration <= 0 or duration > 60:
        raise ValueError("duration must be between 1 and 60 seconds")
    try:
        sample_rate = int(os.environ.get("SKILL_SAMPLE_RATE", "16000"))
    except ValueError:
        raise ValueError("sample_rate must be an integer")
    if sample_rate < 8000 or sample_rate > 96000:
        raise ValueError("sample_rate must be between 8000 and 96000")
    output_raw = os.environ.get("SKILL_OUTPUT_PATH", "/tmp/record.wav")
    output_path = validate_output(output_raw)
    display_path = str(Path(output_raw))
except Exception as exc:
    fail(str(exc))

result = {"status": "error", "message": ""}
rec = None
frames = []
temporary = None

try:
    from maix import audio, app
    import numpy as np

    # Use blocking mode for nano-os-agent (PicoClaw uses non-blocking)
    rec = audio.Recorder(sample_rate=sample_rate, channel=1, block=False)
    rec.volume(24)
    rec.reset(True)

    total_samples = int(sample_rate * duration)
    chunk_size = 4096
    collected = 0

    while collected < total_samples:
        frame = rec.record(chunk_size, format="s16")
        if frame is not None and len(frame) > 0:
            frames.append(np.asarray(frame, dtype=np.int16))
            collected += len(frame)
        if app.get_exit_flag():
            break

    rec = None
    gc.collect()

    if len(frames) == 0:
        raise RuntimeError("No audio frames captured")

    # Save as WAV using numpy + wave, through a unique temporary file.
    audio_data = np.concatenate(frames)
    suffix = output_path.suffix if output_path.suffix.replace(".", "").isalnum() else ".wav"
    temporary = output_path.parent / (
        f".{output_path.stem}.{os.getpid()}.{secrets.token_hex(6)}{suffix}"
    )
    fd = os.open(
        temporary,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
        0o600,
    )
    os.close(fd)
    with wave.open(str(temporary), "wb") as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)  # 16-bit
        wav_file.setframerate(sample_rate)
        wav_file.writeframes(audio_data.tobytes())

    info = os.lstat(temporary)
    if not stat.S_ISREG(info.st_mode) or info.st_size <= 0:
        raise RuntimeError("recorded WAV is empty")
    if output_path.is_symlink():
        raise ValueError("output_path must not be a symlink")
    os.replace(temporary, output_path)
    os.chmod(output_path, 0o600)
    temporary = None
    file_size = info.st_size
    result = {
        "status": "success",
        "path": display_path,
        "duration": duration,
        "sample_rate": sample_rate,
        "channels": 1,
        "format": "WAV",
        "size": file_size,
        "samples": int(collected),
    }
    print(json.dumps(result))
except Exception as exc:
    if temporary and os.path.lexists(temporary):
        try:
            os.unlink(temporary)
        except OSError:
            pass
    result["message"] = str(exc)
    print(json.dumps(result))
    sys.exit(1)
finally:
    rec = None
    gc.collect()
PYEOF
