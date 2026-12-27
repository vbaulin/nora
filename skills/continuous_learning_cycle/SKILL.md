---
name: continuous_learning_cycle
exec_type: shell
command: ./run.sh
input_format: stdin
output_format: json
timeout: 300
requires_hardware: true
parameters:
  - name: cycle_id
    type: string
  - name: width
    type: integer
    default: 320
  - name: height
    type: integer
    default: 240
  - name: model_path
    type: string
    default: /root/models/yolov8n_coco_320.cvimodel
  - name: confidence_threshold
    type: number
    default: 0.5
  - name: max_cycles
    type: integer
    default: 10
  - name: learning_objective
    type: string
    default: establish_baseline_performance
returns:
  - status
  - final_state
  - next_action
  - partial_cycles
---
# continuous_learning_cycle Skill

This skill orchestrates the continuous learning cycle for hardware capabilities (picture taking and YOLO analysis) on the LicheeRV Nano.

## Purpose
Automate the continuous learning loop: Capture image → Process with YOLO → Learn from results → Improve → Repeat

## Implementation
Coordinates between:
- Camera capture (maix.camera) 
- YOLO inference through the active Maix Python `run_yolo` skill
- Result logging and analysis
- Adaptive parameter adjustment
- nano-os-agent task generation

## Usage
Input JSON (optional):
```json
{
  "cycle_id": "learning_001",
  "width": 320,
  "height": 240,
  "model_path": "/root/models/yolov8n_coco_320.cvimodel",
  "confidence_threshold": 0.5,
  "max_cycles": 10,
  "learning_objective": "improve_detection_accuracy"
}
```

Output JSON:
```json
{
  "status": "cycle_complete",
  "cycle_id": "learning_001", 
  "cycle_number": 3,
  "total_cycles": 10,
  "learning_progress": {
    "detections_per_cycle": [2, 5, 3],
    "confidence_improvement": 0.15,
    "adjustments_made": ["threshold_lowered", "focus_adjusted"]
  },
  "next_action": "continue_learning" | "objective_met" | "manual_review_needed"
}
```

## Status and failures
- A capture/setup failure preserves `status: "error"` with the failing cycle and
  `partial_state`; it is never overwritten as `cycle_complete`, and the skill
  exits nonzero.
- If inference fails after a successful capture, the cycle is recorded as
  `partial_success` and the loop continues so later cycles can still learn.
  If every cycle is only partial, the final status is `partial_success` and the
  skill exits nonzero.
- Completed runs report `cycle_complete` (or `objective_met`) and include
  `partial_cycles` when any cycle had failed inference.

## Learning Cycle
1. **Capture**: Take picture using maix.camera (320x240 RGB888)
2. **Process**: Run YOLO inference with Maix Python `run_yolo`
3. **Learn**: Analyze results, adjust parameters, log outcomes
4. **Adapt**: Modify capture settings or thresholds within the requested experiment.
   Increased confidence or a lower threshold does not establish improved
   accuracy. Compare on held-out labeled observations before promoting a
   detection capability; exclude deterministic test fixtures from that evidence.
5. **Repeat**: Continue until objective met or max cycles reached

## Integration
- Works with nano-os-agent task system
- Generates tasks for vision analysis and diagnostic enhancement
- Logs to `/root/nano-os-agent/learning_log.md` and `/root/nano-os-agent/results.tsv`
- Compatible with existing picoClaw skills for coordination
