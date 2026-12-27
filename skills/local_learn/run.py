#!/usr/bin/env python3
import json
import math
import os
import stat
import sys
import tempfile
from pathlib import Path


PROTECTED_NAMES = {
    "program.yaml", "nora.env", ".env", "agent_config.yaml", "equipment.json",
    "proactive_field.db", "proposals.db", "config", "configuration",
}
PROTECTED_SUFFIXES = {
    ".yaml", ".yml", ".env", ".db", ".sqlite", ".jsonl", ".toml", ".ini", ".conf", ".cfg",
}


def split_env(name):
    value = os.environ.get(name) or ""
    parts = value.replace(",", os.pathsep).split(os.pathsep)
    return [part.strip() for part in parts if part.strip()]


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


def trusted_roots():
    bases = []
    for var in ("NORA_LOCAL_LEARN_DIR", "NORA_STATE_DIR", "NORA_TRUSTED_ROOTS"):
        bases.extend(split_env(var))
    bases.append("/tmp/nora")
    bases.append("/root/.picoclaw/workspace")
    records = []
    seen = set()
    for raw in bases:
        if not raw:
            continue
        try:
            base = Path(os.path.normpath(os.path.abspath(str(raw))))
        except Exception:
            continue
        if base == Path("/"):
            continue
        if _has_root_symlink(base) or _has_symlink(base, base):
            continue
        root = base / "local_learn" / "models"
        if _has_root_symlink(root) or _has_symlink(root, base):
            continue
        key = (str(root), str(base))
        if key in seen:
            continue
        seen.add(key)
        records.append((root, base))
    return records


def validate_destination(path):
    raw = str(path or "")
    if not raw or "\x00" in raw or "\n" in raw or "\r" in raw:
        raise ValueError("save_path is required")
    candidate_raw = Path(raw)
    if not candidate_raw.is_absolute():
        candidate_raw = Path.cwd() / candidate_raw
    if ".." in candidate_raw.parts:
        raise ValueError("save_path must not contain '..'")
    candidate = Path(os.path.normpath(str(candidate_raw)))
    if candidate == Path("/"):
        raise ValueError("save_path must be a file path")
    if os.path.islink(candidate) or _has_root_symlink(candidate):
        raise ValueError("save_path must not contain symlinks")
    if (
        candidate.name in PROTECTED_NAMES
        or candidate.stem in PROTECTED_NAMES
        or candidate.suffix.lower() in PROTECTED_SUFFIXES
    ):
        raise ValueError("save_path must not overwrite a protected config or data file")
    matched = None
    for root, base in trusted_roots():
        if root in candidate.parents:
            matched = (root, base)
            break
    if matched is None:
        raise ValueError("save_path must be inside the local_learn/models directory")
    root, base = matched
    if _has_symlink(candidate, base):
        raise ValueError("save_path must not contain symlinks")
    if os.path.lexists(candidate):
        info = os.lstat(candidate)
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            raise ValueError("save_path must be a regular file")
    return candidate, root, base


def prepare_parent(parent, base):
    parent = Path(parent)
    base = Path(base)
    if not (parent == base or base in parent.parents):
        raise ValueError("save_path parent is outside the allowed directory")
    start = base
    missing = []
    while not os.path.lexists(start) and start.parent != start:
        missing.append(start)
        start = start.parent
    if not _real_directory(start):
        raise ValueError("save_path parent must be a real directory")
    directories = list(reversed(missing))
    if base not in directories:
        directories.append(base)
    current = base
    if parent != base:
        for part in parent.relative_to(base).parts:
            current = current / part
            directories.append(current)
    for directory in directories:
        if os.path.lexists(directory):
            info = os.lstat(directory)
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
                raise ValueError("save_path parent must be a real directory")
            continue
        if not _real_directory(directory.parent):
            raise ValueError("save_path parent must be a real directory")
        try:
            os.mkdir(directory, 0o700)
            os.chmod(directory, 0o700)
        except FileExistsError:
            pass
        info = os.lstat(directory)
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise ValueError("save_path parent must be a real directory")


def centroid(vectors):
    n = len(vectors)
    if n == 0:
        return []
    width = len(vectors[0])
    return [sum(vec[i] for vec in vectors) / n for i in range(width)]


def main():
    try:
        text = sys.stdin.read()
        params = json.loads(text) if text.strip() else {}
        if not isinstance(params, dict):
            raise ValueError("parameters must be a JSON object")

        samples = params.get("samples")
        labels = params.get("labels")
        if (
            not isinstance(samples, list)
            or not isinstance(labels, list)
            or len(samples) != len(labels)
            or not samples
        ):
            raise ValueError("samples and labels must be non-empty lists of equal length")

        grouped = {}
        for sample, label in zip(samples, labels):
            if not isinstance(sample, (list, tuple)) or not sample:
                raise ValueError("sample contains invalid numeric values")
            try:
                vector = [float(x) for x in sample]
            except Exception:
                raise ValueError("sample contains non-numeric values")
            if not vector or any(not math.isfinite(x) for x in vector):
                raise ValueError("sample contains invalid numeric values")
            grouped.setdefault(str(label), []).append(vector)

        dims = {len(vec) for vecs in grouped.values() for vec in vecs}
        if len(dims) != 1:
            raise ValueError("all samples must have the same dimension")

        model = {
            "type": "nearest_centroid",
            "dimension": next(iter(dims)),
            "labels": sorted(grouped),
            "centroids": {label: centroid(vecs) for label, vecs in grouped.items()},
            "counts": {label: len(vecs) for label, vecs in grouped.items()},
        }

        default_path = os.path.join(
            "/tmp", "nora", "local_learn", "models", "local_learn_model.json"
        )
        save_path_raw = params.get("save_path") or default_path
        save_path, _, base = validate_destination(save_path_raw)
        prepare_parent(save_path.parent, base)
        if os.path.islink(save_path):
            raise ValueError("save_path must not be a symlink")
        if os.path.lexists(save_path):
            info = os.lstat(save_path)
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
                raise ValueError("save_path must be a regular file")

        fd, temporary = tempfile.mkstemp(
            prefix=f".{save_path.name}.", suffix=".tmp", dir=str(save_path.parent)
        )
        try:
            os.chmod(temporary, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(model, handle)
                handle.flush()
                os.fsync(handle.fileno())
            if save_path.is_symlink():
                raise ValueError("save_path must not be a symlink")
            os.replace(temporary, save_path)
            temporary = None
        finally:
            if temporary and os.path.exists(temporary):
                os.unlink(temporary)

        print(json.dumps({
            "status": "success",
            "model_path": str(save_path_raw),
            "model_type": model["type"],
            "labels": model["labels"],
            "dimension": model["dimension"],
            "sample_count": len(samples),
        }))
        return 0
    except Exception as exc:
        print(json.dumps({"status": "error", "message": str(exc)}))
        return 1


if __name__ == "__main__":
    sys.exit(main())
