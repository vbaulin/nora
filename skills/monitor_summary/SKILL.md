---
name: monitor_summary
exec_type: python
command: ./run.py
input_format: stdin
output_format: json
timeout: 30
parameters:
  - name: journal_path
    type: string
    default: /tmp/monitors/grape_growth.jsonl
  - name: tail
    type: integer
    default: 200
returns:
  - status
  - count
  - trends
---
# monitor_summary
Summarizes long-running JSONL monitoring journals into compact trend evidence.

- `tail` must be a non-negative integer; `tail: 0` returns an empty summary
  (`count: 0`, `trends: {}`) instead of reading rows. Only the last `tail`
  objects are retained while streaming the file.
- Lines that are not valid JSON objects (null, arrays, scalars, corrupt lines,
  or non-standard `NaN`/`Infinity`/`-Infinity` numbers) are skipped rather than
  crashing the summary. Numeric trend values must be finite, and output is
  always strict JSON (`NaN`/`Infinity` are never emitted).
- `journal_path` must be absolute, contain no `..` traversal, and resolve under
  symlink-free `NORA_JOURNAL_DIRS`, `NORA_TRUSTED_ROOTS`,
  `$NORA_STATE_DIR/media`, or the legacy `/tmp/monitors` / `/opt/nora/monitors`
  directories; symlinked roots/components/legacy files, root directory paths,
  symlink escapes, and arbitrary `/tmp` files are rejected. Invalid input or
  I/O errors emit JSON `status: "error"` and exit nonzero.
