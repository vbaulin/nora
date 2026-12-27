#!/bin/sh
# SKILL_ACTION, SKILL_DURATION, SKILL_OUTPUT_PATH (with legacy aliases)

exec python3 - <<'PY'
import errno
import json
import os
import re
import signal
import stat
import subprocess
import sys
import tempfile
import time

ACTION = os.environ.get("SKILL_ACTION") or os.environ.get("SKILL_AUDIO_INTERACTION_ACTION") or "record"
DURATION = os.environ.get("SKILL_DURATION") or os.environ.get("SKILL_AUDIO_INTERACTION_DURATION") or "3"
OUTPUT_PATH = os.environ.get("SKILL_OUTPUT_PATH") or os.environ.get("SKILL_AUDIO_INTERACTION_OUTPUT_PATH") or "/tmp/record.wav"

LEGACY_AUDIO_FILES = (
    "/tmp/record.wav",
    "/tmp/capture.wav",
    "/tmp/test_audio.wav",
    "/tmp/environment_event.wav",
    "/tmp/audio.wav",
    "/tmp/test_mic.wav",
)

SYSTEM_ALIASES = set()
for _alias, _target in (("/tmp", "/private/tmp"), ("/var", "/private/var")):
    try:
        if os.path.islink(_alias) and os.path.realpath(_alias) == _target:
            SYSTEM_ALIASES.add(_alias)
    except OSError:
        pass


def emit(payload, code=0):
    print(json.dumps(payload, allow_nan=False))
    sys.exit(code)


def split_env(name):
    value = os.environ.get(name, "")
    return [part.strip() for part in value.replace(",", os.pathsep).split(os.pathsep) if part.strip()]


def has_symlink_component(path):
    current = "/"
    for part in [p for p in os.path.normpath(path).split("/") if p and p != "."]:
        current = os.path.join(current, part)
        if current in SYSTEM_ALIASES:
            continue
        try:
            info = os.lstat(current)
        except FileNotFoundError:
            return False
        except OSError:
            return True
        if stat.S_ISLNK(info.st_mode):
            return True
    return False


def sanitize_root(raw):
    if not isinstance(raw, str) or not raw or any(ch in raw for ch in ("\x00", "\n", "\r")):
        return None
    if not os.path.isabs(raw) or ".." in raw.split("/"):
        return None
    norm = os.path.normpath(raw)
    if norm == "/" or has_symlink_component(norm):
        return None
    try:
        if os.path.lexists(norm) and not os.path.isdir(norm):
            return None
        return os.path.realpath(norm)
    except OSError:
        return None


def allowed_write_roots():
    resolved = []
    for var in ("NORA_TRUSTED_ROOTS", "NORA_MEDIA_DIRS", "NORA_MEDIA_DIR", "NORA_CAPTURE_DIR"):
        for raw in split_env(var):
            real = sanitize_root(raw)
            if real and real not in resolved:
                resolved.append(real)
    state_dir = os.environ.get("NORA_STATE_DIR", "").strip()
    if state_dir:
        real = sanitize_root(os.path.join(state_dir, "media"))
        if real and real not in resolved:
            resolved.append(real)
    fixed = sanitize_root("/tmp/nora")
    if fixed and fixed not in resolved:
        resolved.append(fixed)
    return resolved


def find_root(real_path, roots):
    for root in roots:
        try:
            if os.path.commonpath([real_path, root]) == root:
                return root
        except ValueError:
            continue
    return None


def ensure_dir_no_symlinks(path):
    if not isinstance(path, str) or not os.path.isabs(path):
        return False
    current = "/"
    for part in [p for p in os.path.normpath(path).split("/") if p and p != "."]:
        current = os.path.join(current, part)
        try:
            info = os.lstat(current)
        except FileNotFoundError:
            try:
                os.mkdir(current, 0o700)
            except OSError:
                return False
            try:
                info = os.lstat(current)
            except OSError:
                return False
        except OSError:
            return False
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            return False
    return True


def legacy_targets(suffix=""):
    allowed = set()
    for item in LEGACY_AUDIO_FILES:
        candidate = item + suffix
        norm = os.path.normpath(candidate)
        if has_symlink_component(norm):
            continue
        try:
            if os.path.isdir(norm):
                continue
            allowed.add(os.path.realpath(norm))
        except OSError:
            continue
    return allowed


def lexical_file_path(path):
    if not isinstance(path, str) or not path or any(ch in path for ch in ("\x00", "\n", "\r")):
        return None
    if not os.path.isabs(path) or ".." in path.split("/"):
        return None
    if path.endswith("/"):
        return None
    normalized = os.path.normpath(path)
    if os.path.basename(normalized) in ("", ".", ".."):
        return None
    return normalized


def confined_target(path):
    normalized = lexical_file_path(path)
    if normalized is None:
        return None
    if has_symlink_component(normalized):
        return None
    try:
        real_target = os.path.realpath(normalized)
    except OSError:
        return None
    roots = allowed_write_roots()
    if real_target in roots:
        return None
    if real_target in legacy_targets():
        parent = os.path.dirname(normalized)
        if has_symlink_component(parent) or not os.path.isdir(parent):
            return None
        if os.path.lexists(normalized):
            try:
                info = os.lstat(normalized)
            except OSError:
                return None
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
                return None
        return normalized
    root = find_root(real_target, roots)
    if root is None or real_target == root:
        return None
    if not ensure_dir_no_symlinks(os.path.dirname(real_target)):
        return None
    if has_symlink_component(normalized):
        return None
    try:
        if os.path.realpath(normalized) != real_target:
            return None
    except OSError:
        return None
    if not os.path.isdir(os.path.dirname(normalized)):
        return None
    if os.path.lexists(normalized):
        try:
            info = os.lstat(normalized)
        except OSError:
            return None
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            return None
    return normalized


def confined_pid_path(pid_path):
    normalized = lexical_file_path(pid_path)
    if normalized is None or has_symlink_component(normalized):
        return None
    try:
        real_pid = os.path.realpath(normalized)
    except OSError:
        return None
    roots = allowed_write_roots()
    if real_pid in roots:
        return None
    if real_pid in legacy_targets(".pid"):
        parent = os.path.dirname(normalized)
        if has_symlink_component(parent) or not os.path.isdir(parent):
            return None
        return normalized
    root = find_root(real_pid, roots)
    if root is None or real_pid == root:
        return None
    if not os.path.isdir(os.path.dirname(normalized)):
        return None
    return normalized


def looks_like_arecord(pid):
    if not isinstance(pid, int) or pid <= 1:
        return False
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as handle:
            raw = handle.read()
    except OSError:
        return False
    except Exception:
        return False
    argv = [part for part in raw.split(b"\x00") if part]
    if not argv:
        return False
    argv0 = argv[0].decode("utf-8", "surrogateescape")
    return os.path.basename(argv0) == "arecord"


def read_pid_file(pid_path):
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(pid_path, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return None, "pid file must not be a symlink"
        return None, "no background recording pid found"
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            os.close(fd)
            return None, "pid file must be a regular file"
        with os.fdopen(fd, "r", encoding="utf-8", errors="strict") as handle:
            raw = handle.read(64).strip()
    except Exception:
        return None, "no background recording pid found"
    if not re.fullmatch(r"[0-9]+", raw or ""):
        return None, "no background recording pid found"
    try:
        return int(raw), None
    except ValueError:
        return None, "no background recording pid found"


def main():
    if ACTION not in ("record", "stop"):
        emit({"status": "error", "message": "action must be record or stop", "action": ACTION}, 1)
    target = confined_target(OUTPUT_PATH)
    if target is None:
        emit({"status": "error", "message": "output_path is outside allowed media roots", "path": OUTPUT_PATH}, 1)
    pid_path = target + ".pid"
    if os.path.islink(pid_path):
        emit({"status": "error", "message": "pid file must not be a symlink", "path": target}, 1)
    if not confined_pid_path(pid_path):
        emit({"status": "error", "message": "pid file path is outside allowed media roots", "path": target}, 1)

    if ACTION == "stop":
        pid, pid_error = read_pid_file(pid_path)
        if pid is None:
            emit({"status": "error", "message": pid_error, "path": target}, 1)
        if pid <= 1 or pid > 2147483647:
            emit({"status": "error", "message": "recorded pid must be greater than 1; refusing to kill", "pid": pid, "path": target}, 1)
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            try:
                os.unlink(pid_path)
            except OSError:
                pass
            emit({"status": "error", "message": "background recording is not running", "pid": pid, "path": target}, 1)
        except OSError as exc:
            emit({"status": "error", "message": f"could not inspect recorded pid: {exc}", "pid": pid, "path": target}, 1)
        if not looks_like_arecord(pid):
            emit({"status": "error", "message": "recorded pid does not belong to arecord; refusing to kill", "pid": pid}, 1)
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError as exc:
            emit({"status": "error", "message": f"could not stop recording: {exc}", "pid": pid, "path": target}, 1)
        try:
            os.unlink(pid_path)
        except OSError:
            pass
        emit({"status": "stopped", "path": target, "pid": pid})

    if not re.fullmatch(r"[0-9]+", DURATION):
        emit({"status": "error", "message": "duration must be a non-negative integer", "duration": DURATION}, 1)
    duration = int(DURATION)

    try:
        mixer = subprocess.run(
            ["amixer", "-Dhw:0", "cset", "name=ADC Capture Volume", "24"],
            capture_output=True, text=True,
        )
    except OSError as exc:
        emit({"status": "error", "message": f"amixer could not be run: {exc}"}, 1)
    if mixer.returncode != 0:
        emit({
            "status": "error",
            "message": "amixer failed to configure capture volume",
            "returncode": mixer.returncode,
            "detail": (mixer.stderr or mixer.stdout)[-500:],
        }, 1)

    if duration == 0:
        if os.path.islink(pid_path):
            emit({"status": "error", "message": "pid file must not be a symlink", "path": target}, 1)
        old_pid, _old_error = read_pid_file(pid_path)
        if old_pid is not None and 1 < old_pid <= 2147483647:
            try:
                os.kill(old_pid, 0)
                if looks_like_arecord(old_pid):
                    emit({"status": "error", "message": "a background recording is already running", "pid": old_pid, "path": target}, 1)
            except OSError:
                pass
        try:
            os.unlink(pid_path)
        except OSError:
            pass
        try:
            proc = subprocess.Popen(
                ["arecord", "-Dhw:0,0", "-r", "48000", "-f", "S16_LE", "-t", "wav", target],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError as exc:
            emit({"status": "error", "message": f"could not start arecord: {exc}", "path": target}, 1)
        time.sleep(0.2)
        if proc.poll() is not None:
            emit({
                "status": "error",
                "message": "arecord exited immediately",
                "returncode": proc.returncode,
                "path": target,
            }, 1)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(pid_path, flags, 0o600)
        except OSError as exc:
            os.kill(proc.pid, signal.SIGTERM)
            emit({"status": "error", "message": f"could not write pid file: {exc}", "path": target}, 1)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(str(proc.pid))
        emit({"status": "recording_background", "path": target, "pid": proc.pid})

    parent = os.path.dirname(target)
    fd, tmp_path = tempfile.mkstemp(prefix=".audio_", suffix=".wav", dir=parent)
    os.close(fd)
    try:
        result = subprocess.run(
            ["arecord", "-Dhw:0,0", "-d", str(duration), "-r", "48000", "-f", "S16_LE", "-t", "wav", tmp_path],
            capture_output=True, text=True, timeout=max(10, duration + 10),
        )
    except Exception as exc:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        emit({"status": "error", "message": f"arecord failed: {exc}", "path": target}, 1)
    if result.returncode != 0:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        emit({
            "status": "error",
            "message": "arecord failed",
            "returncode": result.returncode,
            "detail": (result.stderr or result.stdout)[-500:],
            "path": target,
        }, 1)
    try:
        size = os.path.getsize(tmp_path)
        with open(tmp_path, "rb") as handle:
            header = handle.read(12)
    except OSError as exc:
        size, header = 0, b""
    if size <= 12 or header[:4] != b"RIFF" or header[8:12] != b"WAVE":
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        emit({"status": "error", "message": "arecord produced no valid WAV output", "path": target}, 1)
    os.replace(tmp_path, target)
    os.chmod(target, 0o644)
    emit({"status": "completed", "path": target, "duration": duration, "size": size})


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as exc:
        print(json.dumps({"status": "error", "message": f"audio_interaction failed: {exc}"}))
        sys.exit(1)
PY
