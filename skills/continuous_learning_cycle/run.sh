#!/usr/bin/env python3
import sys
import json
import math
import os
import shutil
import stat
import subprocess
import tempfile
import time
from datetime import datetime

MODEL_DIRS = (
    "/root/models",
    "/root/models_for_benchmark",
    "/root/libs_patch",
    "/root/cvitek-tdl-sdk-sg200x/cvimodel",
)
MAX_DIMENSION = 4096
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


def model_roots():
    values = []
    for env_name in ("NORA_TRUSTED_ROOTS", "NORA_MEDIA_DIRS", "NORA_MEDIA_DIR", "NORA_CAPTURE_DIR"):
        values.extend(split_env(env_name))
    state_dir = os.environ.get("NORA_STATE_DIR", "").strip()
    if state_dir:
        values.append(os.path.join(state_dir, "media"))
    values.append("/tmp/nora")
    values.extend(MODEL_DIRS)
    values.extend(split_env("NORA_MODEL_DIRS"))
    return resolve_roots(values)


def confined_model_path(path):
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
    for root in model_roots():
        try:
            if os.path.commonpath([real, root]) == root and real != root:
                return real
        except ValueError:
            continue
    return None


def _make_capture_dir():
    base = "/tmp/nora"
    if has_symlink_component(base):
        raise ValueError("/tmp/nora must not be a symlink")
    try:
        os.makedirs(base, mode=0o700, exist_ok=True)
    except OSError as exc:
        raise ValueError(f"could not create /tmp/nora: {exc}") from exc
    if has_symlink_component(base) or os.path.islink(base) or not os.path.isdir(base):
        raise ValueError("/tmp/nora is not a directory")
    return tempfile.mkdtemp(prefix="continuous_learning_", dir=os.path.realpath(base))


def _int_param(params, key, default):
    value = params.get(key, default)
    if isinstance(value, bool):
        raise ValueError(f"{key} must be an integer")
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        text = value.strip()
        if text and text.isascii() and text.lstrip("+-").isdigit():
            return int(text, 10)
    raise ValueError(f"{key} must be an integer")


def _finite_threshold(raw):
    if isinstance(raw, bool):
        raise ValueError("confidence_threshold must be a finite number between 0 and 1")
    try:
        value = float(raw)
    except (TypeError, ValueError):
        raise ValueError("confidence_threshold must be a finite number between 0 and 1") from None
    if not math.isfinite(value):
        raise ValueError("confidence_threshold must be a finite number between 0 and 1")
    if value < 0.0 or value > 1.0:
        raise ValueError("confidence_threshold must be between 0 and 1")
    return value


def main():
    result = {"status": "error", "message": ""}
    capture_dir = None

    try:
        # Read input parameters
        raw_input = sys.stdin.read().strip()
        if raw_input:
            try:
                params = json.loads(raw_input)
            except Exception as exc:
                raise ValueError("parameters must be valid JSON") from exc
            if not isinstance(params, dict):
                raise ValueError("parameters must be a JSON object")
        else:
            params = {}

        cycle_id = params.get("cycle_id", f"learning_{int(time.time())}")
        width = _int_param(params, "width", 320)
        height = _int_param(params, "height", 240)
        if width < 1 or width > MAX_DIMENSION:
            raise ValueError(f"width must be between 1 and {MAX_DIMENSION}")
        if height < 1 or height > MAX_DIMENSION:
            raise ValueError(f"height must be between 1 and {MAX_DIMENSION}")
        model_path_raw = params.get("model_path", "/root/models/yolov8n_coco_320.cvimodel")
        if not isinstance(model_path_raw, str) or not model_path_raw.strip():
            raise ValueError("model_path must be a non-empty string")
        model_path = confined_model_path(model_path_raw.strip())
        if model_path is None:
            raise ValueError("model_path is outside allowed model roots")
        confidence_threshold = _finite_threshold(params.get("confidence_threshold", 0.5))
        max_cycles = _int_param(params, "max_cycles", 10)
        learning_objective = params.get("learning_objective", "establish_baseline_performance")
        if not isinstance(learning_objective, str) or not learning_objective:
            learning_objective = "establish_baseline_performance"
        
        # Initialize learning state
        learning_state = {
            "cycle_id": cycle_id,
            "start_time": datetime.now().isoformat(),
            "width": width,
            "height": height,
            "model_path": model_path,
            "confidence_threshold": confidence_threshold,
            "max_cycles": max_cycles,
            "learning_objective": learning_objective,
            "cycles_completed": 0,
            "total_detections": 0,
            "detection_history": [],
            "threshold_history": [confidence_threshold],
            "learnings": [],
            "adjustments": []
        }
        
        if max_cycles < 1:
            raise ValueError("max_cycles must be at least 1")

        capture_dir = _make_capture_dir()

        # Run learning cycles
        failed = False
        successful_cycles = 0
        partial_cycles = 0
        for cycle_num in range(1, max_cycles + 1):
            cycle_result = _run_learning_cycle(
                cycle_num, width, height, model_path, confidence_threshold, cycle_id, capture_dir
            )
            cycle_status = cycle_result.get("status")

            if cycle_status not in ("success", "partial_success"):
                failed = True
                result = {
                    "status": "error",
                    "message": f"Cycle {cycle_num} failed: {cycle_result.get('message', 'Unknown error')}",
                    "failed_cycle": cycle_num,
                    "partial_state": learning_state
                }
                break

            if cycle_status == "success":
                successful_cycles += 1
            else:
                partial_cycles += 1

            # Update learning state
            learning_state["cycles_completed"] = cycle_num
            detection_count = cycle_result.get("detection_count", 0)
            if isinstance(detection_count, bool) or not isinstance(detection_count, int):
                detection_count = 0
            learning_state["total_detections"] += detection_count
            if cycle_status == "success":
                learning_state["detection_history"].append(detection_count)

            # Learn from this cycle
            cycle_learnings = _extract_learnings(cycle_result, learning_state)
            learning_state["learnings"].extend(cycle_learnings["learnings"])
            learning_state["adjustments"].extend(cycle_learnings["adjustments"])

            # Adapt parameters for next cycle only after successful inference
            if cycle_num < max_cycles and cycle_status == "success":
                adapted_threshold = _adapt_parameters(cycle_result, learning_state)
                learning_state["confidence_threshold"] = adapted_threshold
                learning_state["threshold_history"].append(adapted_threshold)

            # Check if learning objective is met
            if _check_objective_met(learning_state, learning_objective):
                result = {
                    "status": "objective_met",
                    "message": f"Learning objective '{learning_objective}' achieved after {cycle_num} cycles",
                    "final_state": learning_state,
                    "recommendation": "Consider increasing learning objective or collecting more diverse data",
                    "partial_cycles": partial_cycles
                }
                break

        # If we completed all cycles without meeting objective
        if not failed and result["status"] == "error":
            if partial_cycles and successful_cycles == 0:
                result = {
                    "status": "partial_success",
                    "message": f"Capture succeeded but inference failed in all {partial_cycles} cycle(s)",
                    "final_state": learning_state,
                    "partial_cycles": partial_cycles,
                    "next_action": "check run_yolo model and backend configuration"
                }
            else:
                result = {
                    "status": "cycle_complete",
                    "message": f"Completed {learning_state['cycles_completed']} learning cycles",
                    "final_state": learning_state,
                    "partial_cycles": partial_cycles,
                    "next_action": "analyze_results_and_decide_next_steps"
                }

    except Exception as e:
        result = {"status": "error", "message": str(e)}
    finally:
        if capture_dir:
            shutil.rmtree(capture_dir, ignore_errors=True)

    print(json.dumps(result))
    if result.get("status") in ("error", "failed", "partial_success"):
        sys.exit(1)

def _run_learning_cycle(cycle_num, width, height, model_path, threshold, cycle_id, capture_dir):
    """Run a single learning cycle: capture → process → learn"""
    try:
        # Step 1: Capture image in the per-run temporary directory
        image_path = os.path.join(capture_dir, f"capture_cycle{cycle_num}.jpg")
        capture_result = _capture_image(width, height, image_path)
        if not isinstance(capture_result, dict):
            return {"status": "error", "message": "Image capture returned an invalid result"}
        if capture_result.get("status") != "success":
            return capture_result
        
        # Step 2: Process with YOLO (using our CVI TDL skill)
        yolo_result = _run_yolo_inference(
            capture_result.get("image_path", image_path),
            model_path,
            threshold
        )
        if not isinstance(yolo_result, dict):
            yolo_result = {"status": "error", "message": "YOLO inference returned an invalid result"}

        # Step 3: Learn from results
        if yolo_result.get("status") == "success":
            # Process actual detections
            detections = yolo_result.get("detections", [])
            if not isinstance(detections, list):
                detections = []
            detection_count = len(detections)
            
            return {
                "status": "success",
                "cycle_number": cycle_num,
                "image_path": capture_result.get("image_path", image_path),
                "detection_count": detection_count,
                "detections": detections,
                "processing_method": yolo_result.get("method", "unknown"),
                "timestamp": datetime.now().isoformat()
            }
        else:
            # YOLO failed - still valuable learning
            return {
                "status": "partial_success", 
                "cycle_number": cycle_num,
                "image_path": capture_result.get("image_path", image_path),
                "detection_count": 0,
                "detections": [],
                "processing_method": "failed",
                "yolo_error": yolo_result.get("message") or "Unknown YOLO error",
                "timestamp": datetime.now().isoformat()
            }
            
    except Exception as e:
        return {
            "status": "error",
            "message": f"Learning cycle {cycle_num} failed: {str(e)}",
            "cycle_number": cycle_num
        }

def _capture_image(width, height, image_path):
    """Capture image using maix.camera"""
    cam = None
    img = None
    try:
        # Import inside function to isolate potential issues
        from maix import camera, image
        
        # Initialize camera with ION heap for better memory management
        cam = camera.Camera(width, height, buff_num=2)
        
        # Capture frame
        img = cam.read()
        if img is None:
            return {"status": "error", "message": "camera.read() returned None"}
        
        # Save image
        img.save(image_path)
        
        # Get image info
        img_bytes = img.to_bytes()
        
        return {
            "status": "success",
            "image_path": image_path,
            "image_size": len(img_bytes),
            "width": width,
            "height": height,
            "format": "RGB888"
        }
        
    except Exception as e:
        return {"status": "error", "message": f"Image capture failed: {str(e)}"}
    finally:
        try:
            if cam is not None:
                del cam
            if img is not None:
                del img
        except Exception:
            pass

def _run_yolo_inference(image_path, model_path, threshold):
    """Run YOLO inference through the active Maix Python run_yolo skill"""
    try:
        script_dir = os.path.dirname(os.path.abspath(__file__))
        run_yolo = os.path.join(os.path.dirname(script_dir), "run_yolo", "run.sh")
        input_data = json.dumps({
            "backend": "maix",
            "model_family": "auto",
            "image_path": image_path,
            "model_path": model_path,
            "threshold": threshold,
        })
        result = subprocess.run(
            [run_yolo],
            input=input_data,
            capture_output=True,
            text=True,
            timeout=90,
        )
        stdout = (result.stdout or "").strip()
        stderr = (result.stderr or "").strip()
        parsed = None
        if stdout:
            try:
                candidate = json.loads(stdout)
            except Exception:
                candidate = None
            if isinstance(candidate, dict):
                parsed = candidate
        if parsed is None:
            fallback = "\n".join(part for part in (stdout[-1000:], stderr[-1000:]) if part)
            parsed = {
                "status": "error",
                "message": fallback or f"run_yolo failed with exit code {result.returncode}",
                "returncode": result.returncode,
            }
        elif result.returncode != 0 or parsed.get("status") != "success":
            if parsed.get("status") == "success":
                parsed["status"] = "error"
            if not parsed.get("message"):
                parsed["message"] = stderr[-1000:] or stdout[-1000:] or f"run_yolo failed with exit code {result.returncode}"
            parsed["returncode"] = result.returncode
        parsed["method"] = "run_yolo_maix_python"
        return parsed
        
    except Exception as e:
        return {"status": "error", "message": f"YOLO inference setup failed: {str(e)}"}

def _try_cvi_tdl_yolo(image_path, model_path, threshold):
    """Attempt to run YOLO via CVI TDL libraries"""
    try:
        # This would be the actual TDL implementation:
        # 1. Load libcvi_tdl.so
        # 2. Initialize model context
        # 3. Preprocess image from image_path
        # 4. Run inference
        # 5. Post-process results
        
        # For now, return a structured response showing readiness
        return {
            "status": "ready",
            "message": "CVI TDL YOLO skill ready - awaiting TDL library implementation",
            "model_path": model_path,
            "image_path": image_path,
            "threshold": threshold,
            "tpu_device": "/dev/cvi-tpu0",
            "next_step": "Implement libcvi_tdl.so based inference"
        }
        
    except Exception as e:
        return {"status": "error", "message": f"CVI TDL setup failed: {str(e)}"}

def _extract_learnings(cycle_result, learning_state):
    """Extract learnings from a completed cycle"""
    learnings = []
    adjustments = []
    
    cycle_num = cycle_result["cycle_number"]
    detection_count = cycle_result["detection_count"]
    status = cycle_result["status"]
    
    # Learning from detection count
    if status == "success":
        learnings.append(f"Cycle {cycle_num}: Successfully processed image, detected {detection_count} objects")
    elif status == "partial_success":
        learnings.append(f"Cycle {cycle_num}: Image capture successful, YOLO inference failed: {cycle_result.get('yolo_error', 'unknown error')}")
    else:
        learnings.append(f"Cycle {cycle_num}: Cycle encountered errors: {cycle_result.get('message', 'Unknown')}")
    
    # Learning from image properties
    if "image_size" in cycle_result:
        learnings.append(f"Cycle {cycle_num}: Captured {cycle_result['image_size']} byte image ({cycle_result.get('width', '?')}x{cycle_result.get('height', '?')})")
    
    # Suggest adjustments based on results
    if detection_count == 0 and status == "success":
        adjustments.append(f"Consider lowering confidence threshold (current: {learning_state['confidence_threshold']}) for more detections")
        adjustments.append("Check scene lighting and contrast")
    elif detection_count > 10 and status == "success":
        adjustments.append(f"Consider raising confidence threshold (current: {learning_state['confidence_threshold']}) to reduce false positives")
        adjustments.append("Current threshold may be too low for this scene")
    
    # Technical learnings
    if "processing_method" in cycle_result:
        learnings.append(f"Cycle {cycle_num}: Used {cycle_result['processing_method']} for inference")
    
    return {
        "learnings": learnings,
        "adjustments": adjustments
    }

def _adapt_parameters(cycle_result, learning_state):
    """Adapt parameters based on cycle results"""
    current_threshold = learning_state["confidence_threshold"]
    if cycle_result.get("status") != "success":
        return current_threshold
    detection_count = cycle_result.get("detection_count", 0)
    if isinstance(detection_count, bool) or not isinstance(detection_count, int):
        detection_count = 0
    
    # Simple adaptation logic
    if detection_count == 0:
        # No detections - try lowering threshold to be more sensitive
        new_threshold = max(0.1, current_threshold - 0.1)
        return new_threshold
    elif detection_count > 20:
        # Many detections - try raising threshold to reduce false positives
        new_threshold = min(0.9, current_threshold + 0.05)
        return new_threshold
    else:
        # Reasonable number of detections - keep current threshold or make small adjustment
        return current_threshold

def _check_objective_met(learning_state, objective):
    """Check if learning objective has been met"""
    cycles_done = learning_state["cycles_completed"]
    
    if objective == "establish_baseline_performance":
        # Baseline established after 3 successful cycles
        successful_cycles = sum(1 for h in learning_state["detection_history"] if h is not None)
        return successful_cycles >= 3
    
    elif objective == "improve_detection_consistency":
        # Check if detection variance is low
        if len(learning_state["detection_history"]) >= 3:
            recent = learning_state["detection_history"][-3:]
            # Simple variance check
            if len(set(recent)) <= 2:  # Low variance
                return True
    
    elif objective == "collect_training_data":
        # Collect minimum number of detections for training
        return learning_state["total_detections"] >= 50
    
    # Default: continue until max cycles
    return False

if __name__ == "__main__":
    main()
