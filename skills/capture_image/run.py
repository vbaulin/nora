#!/usr/bin/env python3
"""
capture_image - Fixed 320x240 camera capture via maix library.
Uses ION heap memory (not CMA). Single atomic operation.
"""
import gc
import json
import os
import secrets
import stat
import sys
from pathlib import Path

try:
    from maix import camera, image
except ImportError:
    class MockCamera:
        def __init__(self, *args, **kwargs):
            pass

        def read(self):
            return None

    camera = type("Mock", (), {"Camera": MockCamera})()


SKILLS_ROOT = Path(__file__).resolve().parents[1]
LEGACY_OUTPUTS = (
    "/tmp/capture.jpg",
    "/tmp/test_photo.jpg",
    "/tmp/test_capture.jpg",
    "/tmp/sync_frame.jpg",
    "/tmp/frame.jpg",
)
PROTECTED_NAMES = {
    "program.yaml", "nora.env", ".env", "agent_config.yaml", "equipment.json",
    "proactive_field.db", "proposals.db", "config", "configuration",
}
PROTECTED_SUFFIXES = {
    ".yaml", ".yml", ".env", ".db", ".sqlite", ".json", ".jsonl", ".toml", ".ini", ".conf", ".cfg",
}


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


def main():
    result = {"status": "error", "message": ""}
    cam = None
    img = None
    temporary = None

    try:
        width = 320
        height = 240
        output_raw = "/tmp/capture.jpg"
        text = sys.stdin.read().strip()
        params = json.loads(text) if text else {}
        if not isinstance(params, dict):
            raise ValueError("parameters must be a JSON object")
        output_raw = params.get("output_path", "/tmp/capture.jpg")
        output_path = validate_output(output_raw)
        display_path = str(Path(output_raw))

        # CRITICAL: Hardcap to 320x240 for ION heap stability
        width = 320
        height = 240

        # Initialize camera with 2 buffers (ION heap, not CMA)
        cam = camera.Camera(width, height, buff_num=2)

        # Read frame
        img = cam.read()
        if img is None:
            raise RuntimeError("camera.read() returned None")

        suffix = output_path.suffix if output_path.suffix.replace(".", "").isalnum() else ".jpg"
        temporary = output_path.parent / (
            f".{output_path.stem}.{os.getpid()}.{secrets.token_hex(6)}{suffix}"
        )
        fd = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
        os.close(fd)
        img.save(str(temporary))
        info = os.lstat(temporary)
        if not stat.S_ISREG(info.st_mode) or info.st_size <= 0:
            raise RuntimeError("camera saved no image data")
        if output_path.is_symlink():
            raise ValueError("output_path must not be a symlink")
        os.replace(temporary, output_path)
        os.chmod(output_path, 0o600)
        temporary = None

        result = {
            "status": "success",
            "path": display_path,
            "width": width,
            "height": height,
            "size": info.st_size,
            "format": "JPEG",
        }
        print(json.dumps(result))
        return 0

    except Exception as exc:
        result["message"] = str(exc)
        print(json.dumps(result))
        return 1
    finally:
        if temporary and os.path.lexists(temporary):
            try:
                os.unlink(temporary)
            except OSError:
                pass
        # CRITICAL: Explicit ION heap cleanup
        cam = None
        img = None
        gc.collect()


if __name__ == "__main__":
    sys.exit(main())
