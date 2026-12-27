#!/usr/bin/env python3
import gc
import json
import math
import os
import re
import stat
import sys


DEFAULT_MODEL = "/root/models/yolov8n_coco_320.cvimodel"
DEFAULT_IMAGE = "/tmp/capture.jpg"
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
    "/root/models_for_benchmark",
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


class RequestError(Exception):
    def __init__(self, message, **extra):
        super().__init__(message)
        self.extra = extra


def fail(message, **extra):
    payload = {"status": "error", "message": message}
    payload.update(extra)
    print(json.dumps(payload))
    sys.exit(1)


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
    return True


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


def parse_positive_ascii_int(value, name):
    if isinstance(value, bool):
        raise RequestError(f"{name} must be a positive integer")
    if isinstance(value, int):
        number = value
    elif isinstance(value, str) and re.fullmatch(r"[0-9]+", value):
        number = int(value)
    else:
        raise RequestError(f"{name} must be a positive ASCII integer")
    if number <= 0:
        raise RequestError(f"{name} must be a positive integer")
    return number


def parse_finite_number(value, name):
    if isinstance(value, bool):
        raise RequestError(f"{name} must be a finite number")
    if isinstance(value, str):
        if not re.fullmatch(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?", value):
            raise RequestError(f"{name} must be a finite ASCII number")
        number = float(value)
    elif isinstance(value, (int, float)):
        number = float(value)
    else:
        raise RequestError(f"{name} must be a finite number")
    if not math.isfinite(number):
        raise RequestError(f"{name} must be a finite number")
    return number


def validate_request(params):
    if not isinstance(params, dict):
        raise RequestError("input must be a JSON object")

    width = parse_positive_ascii_int(params.get("width", 320), "width")
    height = parse_positive_ascii_int(params.get("height", 240), "height")
    threshold = parse_finite_number(params.get("threshold", 0.5), "threshold")
    iou = parse_finite_number(params.get("iou", params.get("iou_threshold", 0.45)), "iou")

    model_family = params.get("model_family", params.get("model_type", "auto"))
    if not isinstance(model_family, str) or not model_family or not model_family.isascii():
        raise RequestError("model_family must be a non-empty ASCII string")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in model_family):
        raise RequestError("model_family contains control characters")

    model_path = params.get("model_path", DEFAULT_MODEL)
    if not _safe_ascii_path(model_path):
        raise RequestError("model_path must be an absolute ASCII path without '..'", model_path=model_path)
    model_real = confined_read_path(model_path, model_roots())
    if model_real is None:
        raise RequestError("model_path is outside allowed model roots", model_path=model_path)
    if not os.path.isfile(model_real):
        raise RequestError(f"Model not found: {model_path}", model_path=model_path)

    image_path = params.get("image_path", DEFAULT_IMAGE)
    if not _safe_ascii_path(image_path):
        raise RequestError("image_path must be an absolute ASCII path without '..'", image_path=image_path)
    capture = as_bool(params.get("capture", False))
    if capture:
        image_real = confined_write_path(image_path, media_roots(), LEGACY_MEDIA_FILES)
        if image_real is None:
            raise RequestError(
                "image_path is outside allowed media roots or is not a writable regular file path",
                image_path=image_path,
            )
    else:
        image_real = confined_read_path(image_path, media_roots(), LEGACY_MEDIA_FILES)
        if image_real is None:
            raise RequestError("image_path is outside allowed media roots", image_path=image_path)
        if not os.path.isfile(image_real):
            raise RequestError(f"image not found: {image_path}", image_path=image_path)

    return {
        "width": width,
        "height": height,
        "threshold": threshold,
        "iou": iou,
        "model_family": model_family,
        "model_path": model_path,
        "image_path": image_path,
        "model_real": model_real,
        "image_real": image_real,
        "capture": capture,
    }


def construct_yolo(model_path, model_family, nn):
    candidates = []
    family = (model_family or "auto").lower()
    if family in ("yolo11", "yolov11", "11"):
        candidates = ["YOLO11", "YOLOv11", "YOLO"]
    elif family in ("yolo8", "yolov8", "8"):
        candidates = ["YOLOv8", "YOLO"]
    else:
        candidates = ["YOLO11", "YOLOv11", "YOLOv8", "YOLO"]

    errors = []
    for name in candidates:
        ctor = getattr(nn, name, None)
        if ctor is None:
            continue
        try:
            return ctor(model=model_path), name
        except Exception as exc:
            errors.append(f"{name}(model=...): {exc}")
        try:
            return ctor(model_path), name
        except Exception as exc:
            errors.append(f"{name}(...): {exc}")
    raise RuntimeError("; ".join(errors) or "no Maix YOLO constructor available")


def detect_objects(yolo, img, threshold, iou):
    attempts = [
        lambda: yolo.detect(img, confidence=threshold, iou=iou),
        lambda: yolo.detect(img, conf_th=threshold, iou_th=iou),
        lambda: yolo.detect(img, threshold),
        lambda: yolo.detect(img),
    ]
    errors = []
    for attempt in attempts:
        try:
            return attempt()
        except TypeError as exc:
            errors.append(str(exc))
    raise RuntimeError("; ".join(errors))


def object_box(obj):
    if hasattr(obj, "bbox"):
        box = obj.bbox
        try:
            return [int(v) for v in box]
        except Exception:
            return box
    if all(hasattr(obj, attr) for attr in ("x", "y", "w", "h")):
        return [int(obj.x), int(obj.y), int(obj.x + obj.w), int(obj.y + obj.h)]
    return []


def object_class(obj):
    for attr in ("category", "class_id", "classid", "class_name"):
        if hasattr(obj, attr):
            return getattr(obj, attr)
    return None


def object_score(obj):
    for attr in ("score", "confidence", "prob"):
        if hasattr(obj, attr):
            try:
                return float(getattr(obj, attr))
            except Exception:
                pass
    return 0.0


def main():
    cam = None
    img = None
    yolo = None
    try:
        raw = sys.stdin.read()
        try:
            params = json.loads(raw)
        except Exception as exc:
            raise RequestError(f"invalid JSON input: {exc}")
        if not isinstance(params, dict):
            raise RequestError("input must be a JSON object")
        request = validate_request(params)

        try:
            import maix
            from maix import nn
        except ImportError:
            fail(
                "maix library not found",
                model_path=request["model_path"],
                image_path=request["image_path"],
            )

        try:
            yolo, constructor = construct_yolo(
                request["model_real"], request["model_family"], nn
            )
        except Exception as exc:
            fail(f"YOLO init failed: {exc}", model_path=request["model_path"])

        if request["capture"]:
            try:
                from maix import camera
                cam = camera.Camera(request["width"], request["height"], buff_num=2)
                img = cam.read()
                if img is None:
                    fail("camera.read() returned None", image_path=request["image_path"])
                img.save(request["image_real"])
            except SystemExit:
                raise
            except Exception as exc:
                fail(f"capture failed: {exc}", image_path=request["image_path"])
        else:
            try:
                img = maix.image.load(request["image_real"])
            except Exception as exc:
                fail(f"image load failed: {exc}", image_path=request["image_path"])
            if img is None:
                fail("image load returned None", image_path=request["image_path"])

        objs = detect_objects(yolo, img, request["threshold"], request["iou"])

        detections = []
        for obj in objs:
            detections.append({
                "class": object_class(obj),
                "confidence": object_score(obj),
                "score": object_score(obj),
                "box": object_box(obj),
                "box_format": "bbox_or_xyxy",
            })

        print(json.dumps({
            "status": "success",
            "backend": "maix_python",
            "constructor": constructor,
            "model_family": request["model_family"],
            "model_path": request["model_path"],
            "image_path": request["image_path"],
            "detections": detections,
            "count": len(detections),
        }))
    except RequestError as exc:
        fail(str(exc), **exc.extra)
    except Exception as exc:
        fail(str(exc))
    finally:
        if cam:
            del cam
        if img:
            del img
        if yolo:
            del yolo
        gc.collect()


if __name__ == "__main__":
    main()
