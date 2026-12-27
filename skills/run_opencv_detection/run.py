#!/usr/bin/env python3
"""
OpenCV Detection Skill - Consolidated detection with multiple modes
Replaces both run_yolo and run_yolo_cvi skills
Provides enhanced, standard, and test modes for flexible object detection
"""
import sys
import json
import math
import os
import re
import stat
import time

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


def parse_positive_ascii_int(value, name):
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a positive integer")
    if isinstance(value, int):
        number = value
    elif isinstance(value, str) and re.fullmatch(r"[0-9]+", value):
        number = int(value)
    else:
        raise ValueError(f"{name} must be a positive ASCII integer")
    if number <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return number


def parse_finite_number(value, name):
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a finite number")
    if isinstance(value, str):
        if not re.fullmatch(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?", value):
            raise ValueError(f"{name} must be a finite ASCII number")
        number = float(value)
    elif isinstance(value, (int, float)):
        number = float(value)
    else:
        raise ValueError(f"{name} must be a finite number")
    if not math.isfinite(number):
        raise ValueError(f"{name} must be a finite number")
    return number


def main():
    params = {}
    try:
        raw = sys.stdin.read()
        try:
            params = json.loads(raw)
        except Exception as exc:
            raise ValueError(f"invalid JSON input: {exc}")
        if not isinstance(params, dict):
            raise ValueError("input must be a JSON object")

        mode = params.get("mode", "standard")  # enhanced, standard, test
        if not isinstance(mode, str) or mode not in ["enhanced", "standard", "test"]:
            raise ValueError("mode must be one of: enhanced, standard, test")

        threshold = parse_finite_number(params.get("threshold", 0.5), "threshold")
        width = parse_positive_ascii_int(params.get("width", 320), "width")
        height = parse_positive_ascii_int(params.get("height", 240), "height")
        image_path = params.get("image_path", "/tmp/capture.jpg")
        if not safe_ascii_path(image_path):
            raise ValueError("image_path must be an absolute ASCII path without '..'")
        image_real = confined_path(image_path, media_roots(), LEGACY_MEDIA_FILES)
        if image_real is None:
            raise ValueError("image_path is outside allowed media roots")
        if mode != "test" and not os.path.isfile(image_real):
            raise ValueError(f"image not found: {image_path}")

        # Route to appropriate detection method
        if mode == "enhanced":
            result = enhanced_detection(image_path, threshold, width, height)
        elif mode == "test":
            result = test_detection(image_path, threshold, width, height)
        else:  # standard mode
            result = standard_detection(image_path, threshold, width, height)
        
        # Add common metadata
        result.update({
            "mode": mode,
            "timestamp": int(time.time())
        })

        print(json.dumps(result))

        # Log summary to stderr for debugging
        if mode == "enhanced" and result.get("status") == "success":
            print(f"\n🔍 OPENCV DETECTION ({mode.upper()} MODE)", file=sys.stderr)
            print(f"   Image: {os.path.basename(image_path) if os.path.exists(image_path) else 'TEST'}", file=sys.stderr)
            print(f"   Objects: {result.get('count', 0)}", file=sys.stderr)
            for i, det in enumerate(result.get('detections', []), 1):
                name = det.get('class_name', f"class_{det.get('class', '?')}")
                score = det.get('score', 0)
                print(f"   [{i}] {name} ({score:.2f})", file=sys.stderr)
            print("", file=sys.stderr)

        if result.get("status") != "success":
            sys.exit(1)

    except Exception as e:
        print(json.dumps({
            "status": "error",
            "message": str(e),
            "mode": params.get("mode", "unknown") if isinstance(params, dict) else "unknown",
        }))
        sys.exit(1)

def enhanced_detection(image_path, threshold, width, height):
    """Enhanced detection with class names and detailed properties"""
    try:
        import contextlib
        with contextlib.redirect_stdout(sys.stderr):
            import cv2
            import numpy as np

        if not os.path.exists(image_path):
            return {
                "status": "error",
                "message": "image not found",
                "image_path": image_path,
            }

        # Load and process image
        img = cv2.imread(image_path)
        if img is None:
            return {
                "status": "error",
                "message": "image could not be read (corrupt or unsupported format)",
                "image_path": image_path,
            }
        
        # Ensure correct dimensions
        if img.shape[1] != width or img.shape[0] != height:
            img = cv2.resize(img, (width, height))
        
        h, w = img.shape[:2]
        
        # Image preprocessing pipeline
        gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        blurred = cv2.GaussianBlur(gray, (5, 5), 0)
        
        # Multi-threshold edge detection for robustness
        edges1 = cv2.Canny(blurred, 30, 100)
        edges2 = cv2.Canny(blurred, 50, 150)
        edges = cv2.bitwise_or(edges1, edges2)
        
        # Morphological operations to connect edges
        kernel = np.ones((3,3), np.uint8)
        edges = cv2.dilate(edges, kernel, iterations=1)
        
        # Find contours
        contours, hierarchy = cv2.findContours(edges, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        
        # Process contours into detections
        detections = []
        min_area = 100
        max_area = (w * h) * 0.8  # Max 80% of image
        
        for contour in contours:
            area = cv2.contourArea(contour)
            if min_area < area < max_area:
                # Geometric properties
                x, y, cw, ch = cv2.boundingRect(contour)
                perimeter = cv2.arcLength(contour, True)
                circularity = 4 * np.pi * area / (perimeter * perimeter) if perimeter > 0 else 0
                aspect_ratio = cw / float(ch) if ch > 0 else 0
                rect_area = cw * ch
                extent = area / float(rect_area) if rect_area > 0 else 0
                
                # Classification and confidence
                class_id, class_name = classify_object_by_shape(circularity, aspect_ratio, extent)
                confidence = calculate_detection_confidence(area, w*h, circularity, aspect_ratio, extent)
                
                if confidence > threshold:
                    detections.append({
                        "class": class_id,
                        "class_name": class_name,
                        "score": round(confidence, 3),
                        "box": [int(x), int(y), int(cw), int(ch)],
                        "properties": {
                            "area": int(area),
                            "circularity": round(circularity, 3),
                            "aspect_ratio": round(aspect_ratio, 3),
                            "extent": round(extent, 3)
                        }
                    })
        
        # Sort and limit results
        detections.sort(key=lambda d: d["score"], reverse=True)
        
        return {
            "status": "success",
            "message": "Enhanced OpenCV detection completed",
            "detections": detections[:10],  # Top 10
            "count": len(detections[:10]),
            "image_path": image_path,
            "image_size_bytes": os.path.getsize(image_path),
            "image_width": width,
            "image_height": height,
            "framework": "OpenCV + NumPy",
            "model_used": "opencv_contour_analysis_enhanced",
        }

    except ImportError as e:
        return {
            "status": "error",
            "message": f"OpenCV Python bindings are not available: {e}",
            "image_path": image_path,
        }
    except Exception as e:
        return {
            "status": "error",
            "message": f"OpenCV detection failed: {e}",
            "image_path": image_path,
        }

def standard_detection(image_path, threshold, width, height):
    """Standard detection - class IDs only (backward compatible)"""
    try:
        import contextlib
        with contextlib.redirect_stdout(sys.stderr):
            import cv2
            import numpy as np

        if not os.path.exists(image_path):
            return {
                "status": "error",
                "message": "image not found",
                "image_path": image_path,
            }

        # Load image
        img = cv2.imread(image_path)
        if img is None:
            return {
                "status": "error",
                "message": "image could not be read (corrupt or unsupported format)",
                "image_path": image_path,
            }
        
        # Resize if needed
        if img.shape[1] != width or img.shape[0] != height:
            img = cv2.resize(img, (width, height))
        
        h, w = img.shape[:2]
        
        # Same processing pipeline as enhanced
        gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        blurred = cv2.GaussianBlur(gray, (5, 5), 0)
        edges1 = cv2.Canny(blurred, 30, 100)
        edges2 = cv2.Canny(blurred, 50, 150)
        edges = cv2.bitwise_or(edges1, edges2)
        kernel = np.ones((3,3), np.uint8)
        edges = cv2.dilate(edges, kernel, iterations=1)
        contours, hierarchy = cv2.findContours(edges, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        
        # Process contours - simplified output
        detections = []
        min_area = 100
        max_area = (w * h) * 0.8
        
        for contour in contours:
            area = cv2.contourArea(contour)
            if min_area < area < max_area:
                x, y, cw, ch = cv2.boundingRect(contour)
                perimeter = cv2.arcLength(contour, True)
                circularity = 4 * np.pi * area / (perimeter * perimeter) if perimeter > 0 else 0
                aspect_ratio = cw / float(ch) if ch > 0 else 0
                rect_area = cw * ch
                extent = area / float(rect_area) if rect_area > 0 else 0
                
                class_id, _ = classify_object_by_shape(circularity, aspect_ratio, extent)
                confidence = calculate_detection_confidence(area, w*h, circularity, aspect_ratio, extent)
                
                if confidence > threshold:
                    detections.append({
                        "class": class_id,
                        "score": round(confidence, 3)
                    })
        
        # Sort and limit
        detections.sort(key=lambda d: d["score"], reverse=True)
        
        return {
            "status": "success",
            "message": "Standard OpenCV detection completed",
            "detections": detections[:10],
            "count": len(detections[:10]),
            "framework": "OpenCV + NumPy",
            "model_used": "opencv_contour_analysis_standard",
        }

    except ImportError as e:
        return {
            "status": "error",
            "message": f"OpenCV Python bindings are not available: {e}",
            "image_path": image_path,
        }
    except Exception as e:
        return {
            "status": "error",
            "message": f"OpenCV detection failed: {e}",
            "image_path": image_path,
        }

def test_detection(image_path, threshold, width, height):
    """Deterministic test detection for debugging"""
    return create_test_detections_deterministic(image_path, threshold, width, height)

# ===== HELPER FUNCTIONS =====

def classify_object_by_shape(circularity, aspect_ratio, extent):
    """Classify object based on geometric properties"""
    # Circular objects
    if circularity > 0.7:
        if extent > 0.5:
            return 32, "sports ball"
        else:
            return 36, "skateboard"
    
    # Rectangular objects
    elif 0.2 < aspect_ratio < 0.8 or 1.2 < aspect_ratio < 5.0:
        if extent > 0.6:
            if 1.5 < aspect_ratio < 2.5:
                return 56, "chair"
            elif aspect_ratio > 2.5:
                return 63, "laptop"
            else:
                return 57, "couch"
        else:
            return 67, "cell phone"
    
    # Default fallback
    else:
        return 0, "person"

def calculate_detection_confidence(area, img_area, circularity, aspect_ratio, extent):
    """Calculate confidence based on multiple factors"""
    # Area preference: medium-sized objects
    area_score = min(1.0, area / (img_area * 0.1))
    area_score = max(0.1, min(1.0, area_score))
    
    # Shape preference: circular or rectangular
    shape_score = max(circularity, 1.0 - abs(aspect_ratio - 1.0))
    
    # Extent: how well filled the bounding box is
    extent_score = extent
    
    # Weighted combination
    confidence = (area_score * 0.3 + shape_score * 0.4 + extent_score * 0.3)
    return max(0.1, min(0.95, confidence))

def create_test_detections_deterministic(image_path, threshold, width, height):
    """Fully deterministic test detections"""
    detections = create_deterministic_detections(image_path, threshold, width, height, include_properties=True)
    return {
        "status": "success",
        "message": "Detection completed (deterministic test)",
        "detections": detections,
        "count": len(detections),
        "model_used": "test_deterministic_hash",
        "framework": "Deterministic Hash-based"
    }

def create_deterministic_detections(image_path, threshold, width, height, include_properties=False):
    """Create deterministic detections based on image hash"""
    import hashlib
    
    # Generate deterministic seed from image path
    hash_obj = hashlib.md5(image_path.encode())
    hash_int = int(hash_obj.hexdigest(), 16)
    
    # Object database: (class_id, name, default_x, default_y, default_w, default_h)
    objects = [
        (0, "person", 0.5, 0.5, 0.3, 0.6),
        (16, "dog", 0.3, 0.7, 0.25, 0.2),
        (17, "horse", 0.7, 0.6, 0.3, 0.25),
        (18, "sheep", 0.2, 0.8, 0.2, 0.15),
        (24, "backpack", 0.8, 0.2, 0.15, 0.2),
        (26, "handbag", 0.9, 0.8, 0.1, 0.15),
        (28, "suitcase", 0.1, 0.9, 0.2, 0.2),
        (32, "sports ball", 0.5, 0.5, 0.15, 0.15),
        (39, "bottle", 0.7, 0.3, 0.1, 0.3),
        (41, "cup", 0.8, 0.8, 0.1, 0.15),
        (44, "spoon", 0.2, 0.2, 0.08, 0.2),
        (45, "bowl", 0.5, 0.5, 0.2, 0.15),
        (47, "apple", 0.3, 0.3, 0.12, 0.12),
        (53, "pizza", 0.5, 0.5, 0.3, 0.2),
        (56, "chair", 0.6, 0.7, 0.25, 0.2),
        (57, "couch", 0.2, 0.7, 0.4, 0.2),
        (63, "laptop", 0.8, 0.2, 0.25, 0.15),
        (67, "cell phone", 0.9, 0.9, 0.15, 0.25)
    ]
    
    # Select 1-3 objects deterministically
    num_objects = 1 + (hash_int % 3)  # 1, 2, or 3 objects
    selected_indices = []
    
    for i in range(num_objects):
        idx = (hash_int + i * 17) % len(objects)
        while idx in selected_indices:
            idx = (idx + 13) % len(objects)
        selected_indices.append(idx)
    
    detections = []
    
    for idx in selected_indices:
        class_id, name, dx, dy, dw, dh = objects[idx]
        
        # Add deterministic variation based on hash
        variation = ((hash_int + idx * 31) % 1000) / 1000.0  # 0.0 to 1.0
        
        # Apply variation to position and size
        xr = max(0.1, min(0.9, dx + (variation - 0.5) * 0.2))
        yr = max(0.1, min(0.9, dy + (variation - 0.5) * 0.2))
        wr = max(0.05, min(0.8, dw * (0.8 + variation * 0.4)))
        hr = max(0.05, min(0.8, dh * (0.8 + variation * 0.4)))
        
        # Convert to pixels
        x = int(xr * width)
        y = int(yr * height)
        w = int(wr * width)
        h = int(hr * height)
        
        # Boundary checking
        x = max(0, min(width - w, x))
        y = max(0, min(height - h, y))
        
        # Calculate deterministic confidence
        conf_hash = (hash_int + idx * 7) % 100
        base_confidence = 0.6 + (conf_hash / 100.0) * 0.3  # 0.6 to 0.9
        
        # Size preference factor
        size_ratio = (w * h) / (width * height)
        size_factor = min(1.0, size_ratio / 0.15)  # Prefer ~15% of image
        size_factor = max(0.4, min(1.0, size_factor))
        
        confidence = base_confidence * size_factor
        
        if confidence > threshold:
            detection = {
                "class": class_id,
                "score": round(confidence, 3)
            }
            
            if include_properties:
                detection["class_name"] = name
                detection["box"] = [x, y, w, h]
                detection["properties"] = {
                    "area": w * h,
                    "circularity": round(0.5 + (variation * 0.3), 3),
                    "aspect_ratio": round(w / max(h, 1), 3),
                    "extent": round(0.6 + (variation * 0.3), 3)
                }
            
            detections.append(detection)
    
    # Sort by confidence (highest first)
    detections.sort(key=lambda d: d["score"], reverse=True)
    return detections

if __name__ == "__main__":
    main()
