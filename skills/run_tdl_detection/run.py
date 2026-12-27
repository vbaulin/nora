#!/usr/bin/env python3
"""
run_tdl_detection - NPU-accelerated detection using CVI TDL SDK on SG2002

Takes JSON via stdin or file path via argv[1].
Uses pre-compiled TDL SDK executables.

Working modes:
  - fd: Face Detection using scrfd model ✅
  - hand_cls: Hand Classification (partial) ⚠️
"""
import json
import math
import os
import re
import stat
import subprocess
import sys


DEFAULT_MODEL = "/root/cvitek-tdl-sdk-sg200x/cvimodel/scrfd_768_432_int8_1x.cvimodel"
DEFAULT_IMAGE = "/tmp/capture.jpg"
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
SKILLS_DIR = os.path.dirname(SCRIPT_DIR)
ENGINE_ROOTS = (
    os.path.join(SKILLS_DIR, "vision_npu"),
    os.path.join(SKILLS_DIR, "vision-npu"),
    "/root/.picoclaw/workspace/skills/vision_npu",
    "/root/.picoclaw/workspace/skills/vision-npu",
)
LEGACY_MEDIA_FILES = (
    "/tmp/capture.jpg",
    "/tmp/test_photo.jpg",
    "/tmp/test_capture.jpg",
    "/tmp/sync_frame.jpg",
    "/tmp/frame.jpg",
    "/tmp/vision_sync.jpg",
)
LEGACY_MEDIA_DIRS = ("/tmp/observations",)
MODEL_DIRS = (
    "/root/models",
    "/root/libs_patch",
    "/root/cvitek-tdl-sdk-sg200x/cvimodel",
)
SYSTEM_ALIASES = set()
for _alias, _target in (("/tmp", "/private/tmp"), ("/var", "/private/var")):
    try:
        if (
            os.path.islink(_alias)
            and os.path.isdir(_target)
            and not os.path.islink(_target)
            and os.path.realpath(_alias) == _target
            and os.readlink(_alias) in (_target, _target.lstrip("/"))
        ):
            SYSTEM_ALIASES.add(_alias)
    except OSError:
        pass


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


def emit(payload, code):
    print(json.dumps(payload))
    sys.exit(code)


def as_bool(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def split_env(name):
    value = os.environ.get(name, "")
    return [part.strip() for part in value.replace(",", os.pathsep).split(os.pathsep) if part.strip()]


def resolve_roots(values):
    resolved = []
    for value in values:
        real = sanitize_root(value)
        if real and real not in resolved:
            resolved.append(real)
    return resolved


def configured_roots():
    values = []
    for env_name in ("NORA_TRUSTED_ROOTS", "NORA_MEDIA_DIRS", "NORA_MEDIA_DIR", "NORA_CAPTURE_DIR"):
        values.extend(split_env(env_name))
    state_dir = os.environ.get("NORA_STATE_DIR", "").strip()
    if state_dir:
        values.append(os.path.join(state_dir, "media"))
    values.append("/tmp/nora")
    return resolve_roots(values)


def media_roots():
    return resolve_roots(configured_roots() + list(LEGACY_MEDIA_DIRS))


def model_roots():
    return resolve_roots(media_roots() + list(MODEL_DIRS) + split_env("NORA_MODEL_DIRS"))


def _safe_ascii_path(path):
    if not isinstance(path, str) or not path or not path.isascii():
        return False
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in path):
        return False
    if not os.path.isabs(path) or ".." in path.split("/"):
        return False
    return not os.path.basename(path).startswith("-")


def confined_read_path(path, allowed, legacy_files=()):
    if not _safe_ascii_path(path) or path.endswith("/"):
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
    legacy = {os.path.normpath(item) for item in legacy_files}
    if normalized in legacy:
        if os.path.islink(normalized):
            return None
        try:
            if os.path.isdir(normalized):
                return None
        except OSError:
            return None
        return normalized
    for root in allowed:
        try:
            if os.path.commonpath([real, root]) == root and real != root:
                return real
        except ValueError:
            continue
    return None


def confined_write_path(path, allowed, legacy_files=()):
    if not _safe_ascii_path(path) or path.endswith("/"):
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
    legacy = {os.path.normpath(item) for item in legacy_files}
    matched_root = None
    if normalized in legacy:
        if os.path.islink(normalized):
            return None
        target = normalized
    else:
        for root in allowed:
            try:
                if os.path.commonpath([real, root]) == root and real != root:
                    matched_root = root
                    break
            except ValueError:
                continue
        if matched_root is None:
            return None
        target = real

    parent = os.path.dirname(target)
    if not os.path.isdir(parent) or has_symlink_component(parent):
        return None
    if matched_root is not None:
        try:
            if os.path.commonpath([os.path.realpath(parent), matched_root]) != matched_root:
                return None
        except ValueError:
            return None
    if os.path.lexists(target):
        try:
            info = os.lstat(target)
        except OSError:
            return None
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            return None
    return target


def parse_finite_number(value, name):
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        if not re.fullmatch(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?", value):
            return None
        number = float(value)
    elif isinstance(value, (int, float)):
        number = float(value)
    else:
        return None
    if not math.isfinite(number):
        return None
    return number


def trusted_engine(path, expected_name):
    """Accept only an expected engine file inside a fixed vision_npu directory.

    An admin-provided environment override is subject to the same containment,
    ownership and permission checks as the built-in paths.
    """
    if not path or os.path.basename(path) != expected_name:
        return ""
    if not _safe_ascii_path(path) or path.endswith("/"):
        return ""
    normalized = os.path.normpath(path)
    if os.path.basename(normalized) != expected_name or has_symlink_component(normalized):
        return ""
    try:
        real = os.path.realpath(normalized)
    except OSError:
        return ""
    contained = False
    for root in ENGINE_ROOTS:
        root_real = sanitize_root(root)
        if not root_real:
            continue
        try:
            if os.path.commonpath([real, root_real]) == root_real and real != root_real:
                contained = True
                break
        except ValueError:
            continue
    if not contained or not os.path.isfile(real):
        return ""
    try:
        stat_result = os.stat(real)
    except OSError:
        return ""
    if stat_result.st_mode & 0o022:
        return ""
    if stat_result.st_uid not in (0, os.geteuid()):
        return ""
    return real


def first_trusted(candidates):
    for path, expected_name in candidates:
        chosen = trusted_engine(path, expected_name)
        if chosen:
            return chosen
    return ""


INFERENCE_ENGINE = first_trusted([
    (os.environ.get("SKILL_TDL_INFERENCE_ENGINE", ""), "run_tdl_inference.py"),
    (os.path.join(SKILLS_DIR, "vision_npu", "run_tdl_inference.py"), "run_tdl_inference.py"),
    (os.path.join(SKILLS_DIR, "vision-npu", "run_tdl_inference.py"), "run_tdl_inference.py"),
    ("/root/.picoclaw/workspace/skills/vision_npu/run_tdl_inference.py", "run_tdl_inference.py"),
    ("/root/.picoclaw/workspace/skills/vision-npu/run_tdl_inference.py", "run_tdl_inference.py"),
])
PIPELINE_ENGINE = first_trusted([
    (os.environ.get("SKILL_TDL_PIPELINE_ENGINE", ""), "pipeline_analyze.py"),
    (os.path.join(SKILLS_DIR, "vision_npu", "pipeline_analyze.py"), "pipeline_analyze.py"),
    (os.path.join(SKILLS_DIR, "vision-npu", "pipeline_analyze.py"), "pipeline_analyze.py"),
    ("/root/.picoclaw/workspace/skills/vision_npu/pipeline_analyze.py", "pipeline_analyze.py"),
    ("/root/.picoclaw/workspace/skills/vision-npu/pipeline_analyze.py", "pipeline_analyze.py"),
])


def run_engine(engine, payload, timeout, detail):
    try:
        result = subprocess.run(
            [sys.executable, engine],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        emit({"status": "error", "message": "TDL engine timed out", **detail}, 1)
    except Exception as exc:
        emit({"status": "error", "message": f"TDL engine could not be run: {exc}", **detail}, 1)
    parsed = None
    try:
        parsed = json.loads(result.stdout)
    except Exception:
        parsed = None
    if not isinstance(parsed, dict):
        emit({
            "status": "error",
            "message": "TDL engine did not return a JSON object",
            "returncode": result.returncode,
            "stdout": result.stdout[-500:],
            "stderr": result.stderr[-500:],
            **detail,
        }, 1)
    status = parsed.get("status")
    if result.returncode != 0:
        parsed.setdefault("status", "error")
        parsed.setdefault("message", result.stderr[-500:] or "TDL engine failed")
        parsed["returncode"] = result.returncode
        emit(parsed, 1)
    emit(parsed, 1 if status in ("error", "failed", "partial", "partial_success") else 0)


def load_params():
    raw = sys.stdin.read()
    if raw.strip():
        try:
            params = json.loads(raw)
        except Exception as exc:
            emit({"status": "error", "message": f"invalid JSON input: {exc}"}, 1)
        if not isinstance(params, dict):
            emit({"status": "error", "message": "input must be a JSON object"}, 1)
        return params
    if len(sys.argv) > 1:
        argument = sys.argv[1]
        if os.path.isfile(argument) and not argument.startswith("-"):
            try:
                with open(argument, "r", encoding="utf-8") as handle:
                    params = json.load(handle)
            except Exception:
                params = {"image_path": argument}
            if not isinstance(params, dict):
                emit({"status": "error", "message": "JSON input must be an object"}, 1)
            return params
        return {"image_path": argument}
    return {}


def main():
    params = load_params()

    mode = params.get("mode", "fd")
    if not isinstance(mode, str) or not mode or not mode.isascii():
        emit({"status": "error", "message": "mode must be a non-empty ASCII string"}, 1)
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", mode):
        emit({"status": "error", "message": "mode contains unsupported characters", "mode": mode}, 1)

    capture = as_bool(params.get("capture", False))

    model_path = params.get("model_path", DEFAULT_MODEL)
    if model_path is None:
        model_path = DEFAULT_MODEL
    if not _safe_ascii_path(model_path):
        emit({
            "status": "error",
            "message": "model_path must be an absolute ASCII path without '..'",
            "model_path": model_path,
            "mode": mode,
        }, 1)
    model_real = confined_read_path(model_path, model_roots())
    if model_real is None:
        emit({
            "status": "error",
            "message": "model_path is outside allowed model roots",
            "model_path": model_path,
            "mode": mode,
        }, 1)
    if not os.path.isfile(model_real):
        emit({
            "status": "error",
            "message": "TDL model not found",
            "model_path": model_path,
            "mode": mode,
        }, 1)

    image_path = params.get("image_path", params.get("image"))
    if image_path is None:
        image_path = DEFAULT_IMAGE
    if not isinstance(image_path, str) or not image_path:
        emit({"status": "error", "message": "image_path must be a non-empty ASCII path", "image_path": image_path}, 1)
    if capture:
        image_real = confined_write_path(image_path, media_roots(), LEGACY_MEDIA_FILES)
        if image_real is None:
            emit({
                "status": "error",
                "message": "image_path is outside allowed media roots or is not writable",
                "image_path": image_path,
                "mode": mode,
            }, 1)
    else:
        image_real = confined_read_path(image_path, media_roots(), LEGACY_MEDIA_FILES)
        if image_real is None:
            emit({
                "status": "error",
                "message": "image_path is outside allowed media roots",
                "image_path": image_path,
                "mode": mode,
            }, 1)
        if not os.path.isfile(image_real):
            emit({
                "status": "error",
                "message": f"image not found: {image_path}",
                "image_path": image_path,
                "mode": mode,
            }, 1)

    threshold = None
    if "threshold" in params and params.get("threshold") is not None:
        threshold = parse_finite_number(params.get("threshold"), "threshold")
        if threshold is None:
            emit({
                "status": "error",
                "message": "threshold must be a finite number",
                "model_path": model_path,
                "image_path": image_path,
                "mode": mode,
            }, 1)

    if capture:
        if not PIPELINE_ENGINE:
            emit({
                "status": "error",
                "message": "TDL pipeline engine not found",
                "searched": "vision_npu/pipeline_analyze.py and legacy vision-npu paths",
                "mode": mode,
            }, 1)
        input_data = {
            "capture_source": 1,
            "mode": mode,
            "image_path": image_path,
            "model_path": model_path,
        }
        if threshold is not None:
            input_data["threshold"] = threshold
        run_engine(PIPELINE_ENGINE, input_data, 60, {"mode": mode, "model_path": model_path})
    else:
        if not INFERENCE_ENGINE:
            emit({
                "status": "error",
                "message": "TDL inference engine not found",
                "searched": "vision_npu/run_tdl_inference.py and legacy vision-npu paths",
                "mode": mode,
                "image_path": image_path,
            }, 1)
        input_data = {"mode": mode, "image_path": image_path, "model_path": model_path}
        if threshold is not None:
            input_data["threshold"] = threshold
        run_engine(INFERENCE_ENGINE, input_data, 35, {"mode": mode, "model_path": model_path})


if __name__ == "__main__":
    main()
