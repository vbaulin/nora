#!/usr/bin/env python3
import colorsys
import json
import os
import stat
import sys


LEGACY_MEDIA_FILES = (
    "/tmp/capture.jpg",
    "/tmp/test_photo.jpg",
    "/tmp/test_capture.jpg",
    "/tmp/sync_frame.jpg",
    "/tmp/frame.jpg",
    "/tmp/vision_sync.jpg",
)
LEGACY_MEDIA_DIRS = ("/tmp/observations",)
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


def fail(message, **extra):
    payload = {"status": "error", "message": message}
    payload.update(extra)
    print(json.dumps(payload))
    sys.exit(1)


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


def media_roots():
    values = []
    for env_name in ("NORA_TRUSTED_ROOTS", "NORA_MEDIA_DIRS", "NORA_MEDIA_DIR", "NORA_CAPTURE_DIR"):
        values.extend(split_env(env_name))
    state_dir = os.environ.get("NORA_STATE_DIR", "").strip()
    if state_dir:
        values.append(os.path.join(state_dir, "media"))
    values.append("/tmp/nora")
    values.extend(LEGACY_MEDIA_DIRS)
    return resolve_roots(values)


def safe_ascii_path(path):
    if not isinstance(path, str) or not path or not path.isascii():
        return False
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in path):
        return False
    if not os.path.isabs(path) or ".." in path.split("/"):
        return False
    return not os.path.basename(path).startswith("-")


def confined_path(path, allowed, legacy_files=()):
    if not safe_ascii_path(path) or path.endswith("/"):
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


def load_params():
    raw = sys.stdin.read()
    if not raw.strip():
        return {}
    try:
        params = json.loads(raw)
    except Exception as exc:
        fail(f"invalid JSON input: {exc}")
    if not isinstance(params, dict):
        fail("input must be a JSON object")
    return params


def sample_with_pillow(path):
    from PIL import Image

    img = Image.open(path).convert("RGB")
    img.thumbnail((160, 120))
    return list(img.getdata())


def sample_with_cv2(path):
    import cv2

    img = cv2.imread(path)
    if img is None:
        raise RuntimeError("cv2 could not read image")
    img = cv2.resize(img, (160, 120))
    rgb = cv2.cvtColor(img, cv2.COLOR_BGR2RGB)
    return [tuple(int(v) for v in px) for row in rgb for px in row]


def main():
    params = load_params()
    raw_path = params.get("image_path")
    if raw_path is None:
        raw_path = params.get("path")
    if raw_path is None:
        raw_path = "/tmp/capture.jpg"
    if isinstance(raw_path, bool) or not isinstance(raw_path, str):
        fail("image_path must be a non-empty ASCII path string", image_path=raw_path)
    path = raw_path
    if not safe_ascii_path(path):
        fail("image_path must be an absolute ASCII path without '..'", image_path=path)
    path_real = confined_path(path, media_roots(), LEGACY_MEDIA_FILES)
    if path_real is None:
        fail("image_path is outside allowed media roots", image_path=path)
    if not os.path.isfile(path_real):
        fail(f"image not found: {path}", image_path=path)

    try:
        try:
            pixels = sample_with_pillow(path_real)
            backend = "pillow"
        except Exception:
            pixels = sample_with_cv2(path_real)
            backend = "cv2"

        if not pixels:
            raise RuntimeError("no pixels sampled")

        total_r = total_g = total_b = 0
        total_h = total_s = total_v = 0.0
        green = purple = yellow = brown = 0

        for r, g, b in pixels:
            total_r += r
            total_g += g
            total_b += b
            h, s, v = colorsys.rgb_to_hsv(r / 255.0, g / 255.0, b / 255.0)
            hue = h * 360.0
            total_h += hue
            total_s += s
            total_v += v
            if 65 <= hue <= 170 and s > 0.18:
                green += 1
            if (hue >= 260 or hue <= 25) and s > 0.20 and v < 0.65:
                purple += 1
            if 35 <= hue < 65 and s > 0.18:
                yellow += 1
            if 15 <= hue < 45 and s > 0.20 and v < 0.45:
                brown += 1

        n = float(len(pixels))
        purple_ratio = purple / n
        green_ratio = green / n
        yellow_ratio = yellow / n
        brown_ratio = brown / n
        ripeness = purple_ratio / max(0.01, purple_ratio + green_ratio)
        mean_saturation = total_s / n

        print(json.dumps({
            "status": "success",
            "image_path": path,
            "backend": backend,
            "mean_rgb": {
                "r": total_r / n,
                "g": total_g / n,
                "b": total_b / n,
            },
            "mean_hue": total_h / n,
            "mean_saturation": mean_saturation,
            "saturation_index": mean_saturation,
            "mean_value": total_v / n,
            "green_ratio": green_ratio,
            "purple_ratio": purple_ratio,
            "yellow_ratio": yellow_ratio,
            "brown_ratio": brown_ratio,
            "ripeness_estimate": ripeness,
            "stress_estimate": min(1.0, yellow_ratio + brown_ratio),
        }))
    except Exception as exc:
        print(json.dumps({
            "status": "error",
            "image_path": path,
            "message": str(exc),
        }))
        sys.exit(1)


if __name__ == "__main__":
    main()
