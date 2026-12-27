#!/usr/bin/env python3
import array
import json
import math
import os
import stat
import sys
import wave


LEGACY_AUDIO_FILES = (
    "/tmp/capture.wav",
    "/tmp/record.wav",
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


def reject_json_constant(token):
    raise ValueError(f"non-finite JSON constant: {token}")


def finite_json_float(text):
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("non-finite JSON number")
    return value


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


def sanitize_root(candidate):
    if not isinstance(candidate, str) or not candidate or any(ch in candidate for ch in ("\x00", "\n", "\r")):
        return None
    if not os.path.isabs(candidate) or ".." in candidate.split("/"):
        return None
    norm = os.path.normpath(candidate)
    if norm == "/" or has_symlink_component(norm):
        return None
    try:
        if os.path.lexists(norm) and not os.path.isdir(norm):
            return None
        return os.path.realpath(norm)
    except OSError:
        return None


def allowed_read_roots():
    resolved = []
    raw_roots = []
    for var in ("NORA_TRUSTED_ROOTS", "NORA_MEDIA_DIRS", "NORA_MEDIA_DIR", "NORA_CAPTURE_DIR"):
        raw_roots.extend(split_env(var))
    state_dir = os.environ.get("NORA_STATE_DIR", "").strip()
    if state_dir:
        raw_roots.append(os.path.join(state_dir, "media"))
    raw_roots.append("/tmp/nora")
    for root in raw_roots:
        real = sanitize_root(root)
        if real and real not in resolved:
            resolved.append(real)
    return resolved


def legacy_targets():
    allowed = set()
    for item in LEGACY_AUDIO_FILES:
        norm = os.path.normpath(item)
        if has_symlink_component(norm):
            continue
        try:
            if os.path.isdir(norm):
                continue
            allowed.add(os.path.realpath(norm))
        except OSError:
            continue
    return allowed


def confined_read_path(path, roots):
    if not isinstance(path, str) or not path or any(ch in path for ch in ("\x00", "\n", "\r")):
        return None
    if not os.path.isabs(path) or ".." in path.split("/") or path.endswith("/"):
        return None
    normalized = os.path.normpath(path)
    if os.path.basename(normalized) in ("", ".", ".."):
        return None
    if has_symlink_component(normalized):
        return None
    try:
        real = os.path.realpath(normalized)
    except OSError:
        return None
    if real in legacy_targets():
        return real
    if real in roots:
        return None
    for root in roots:
        try:
            if os.path.commonpath([real, root]) == root and real != root:
                return real
        except ValueError:
            continue
    return None


def decode_samples(frames, width):
    if width == 1:
        return [byte - 128 for byte in frames]
    if width == 2:
        samples = array.array("h")
        samples.frombytes(frames[: len(frames) - (len(frames) % 2)])
        if sys.byteorder != "little":
            samples.byteswap()
        return samples
    if width == 4:
        samples = array.array("i")
        if samples.itemsize != 4:
            raise ValueError("4-byte WAV samples are not supported by this array type")
        samples.frombytes(frames[: len(frames) - (len(frames) % 4)])
        if sys.byteorder != "little":
            samples.byteswap()
        return samples
    if width == 3:
        samples = []
        usable = len(frames) - (len(frames) % 3)
        for offset in range(0, usable, 3):
            value = frames[offset] | (frames[offset + 1] << 8) | (frames[offset + 2] << 16)
            if value & 0x800000:
                value -= 0x1000000
            samples.append(value)
        return samples
    raise ValueError(f"unsupported sample width: {width}")


def main():
    try:
        params = json.loads(
            sys.stdin.read(),
            parse_constant=reject_json_constant,
            parse_float=finite_json_float,
        )
    except Exception:
        params = {}
    if not isinstance(params, dict):
        params = {}
    path = params.get("audio_path", "/tmp/capture.wav")

    try:
        if isinstance(params.get("threshold_rms", 600), bool):
            raise ValueError("threshold_rms must be a finite number")
        threshold = float(params.get("threshold_rms", 600))
        if not math.isfinite(threshold):
            raise ValueError("threshold_rms must be a finite number")
        if not isinstance(path, str) or not path:
            raise ValueError("audio_path must be a non-empty string")
        audio_real = confined_read_path(path, allowed_read_roots())
        if audio_real is None:
            raise ValueError("audio path is outside allowed media roots")
        with wave.open(audio_real, "rb") as wf:
            width = wf.getsampwidth()
            rate = wf.getframerate()
            channels = wf.getnchannels()
            frames = wf.readframes(wf.getnframes())
        samples = decode_samples(frames, width)
        if len(samples):
            rms = int(math.sqrt(sum(float(v) * v for v in samples) / len(samples)))
            peak = max(abs(v) for v in samples)
        else:
            rms = 0
            peak = 0
        print(json.dumps({
            "status": "success",
            "audio_path": path,
            "sample_rate": rate,
            "channels": channels,
            "rms": rms,
            "peak": peak,
            "event_detected": rms >= threshold,
            "threshold_rms": threshold,
        }, allow_nan=False))
    except Exception as exc:
        safe_path = path if isinstance(path, str) else None
        print(json.dumps({"status": "error", "audio_path": safe_path, "message": str(exc)}, allow_nan=False))
        sys.exit(1)


if __name__ == "__main__":
    main()
