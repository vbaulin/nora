---
name: farmer-feedback-capture
exec_type: shell
command: ./run.sh
input_format: env
output_format: json
timeout: 60
parameters:
  - name: raw_text
    type: string
  - name: confirmed
    type: boolean
    default: false
  - name: repo_path
    type: string
    default: /root/.picoclaw/workspace/goidanich
  - name: disease
    type: string
  - name: field
    type: string
  - name: feedback_type
    type: string
  - name: grade
    type: integer
  - name: severity
    type: string
  - name: notes
    type: string
  - name: observed_at
    type: string
  - name: now
    type: string
  - name: timezone
    type: string
  - name: product
    type: string
  - name: product_number
    type: string
  - name: lot
    type: string
  - name: dose
    type: string
  - name: water_volume
    type: string
  - name: area
    type: string
  - name: method
    type: string
  - name: target
    type: string
  - name: treatment_type
    type: string
  - name: products_json
    type: string
  - name: skip_supabase
    type: boolean
    default: false
  - name: skip_dashboard_update
    type: boolean
    default: false
returns:
  - status
  - result
---
# farmer-feedback-capture

Farmer-facing feedback capture for Telegram and local chat. Use this when the
farmer replies to an alert with inspection/treatment outcome, especially when
the message is sloppy natural language.

## Two-step confirmation contract

Never write a treatment/inspection event from an unconfirmed free-text farmer
message.

1. First call this skill with `raw_text=<farmer message>` and
   `confirmed=false`.
2. Read the returned `draft`, `missing`, and `confirmation_question`.
3. Ask the farmer the `confirmation_question` in the language they used.
4. Only when the farmer confirms or corrects it, call this skill again with
   `raw_text=<corrected/full message>` and `confirmed=true`.

For a short reply to `PF-<id>`, first call `proactive-field-agent
mode=proposal_context`. Pass its `field` and `disease` to this skill only when
it resolves exactly one disease. If it returns `confirmation_required`, ask
that question and do not write.

In confirmed mode the wrapper records feedback locally via
`vineyard-disease-risk mode=record_feedback`, refreshes the disease-specific
dashboard, and pushes the event to Supabase unless `skip_supabase=true`.

Do not default an ambiguous inspection reply to downy mildew. Explicit
`black rot`, *Guignardia bidwellii*, or *Phyllosticta ampelicida* maps to
`disease=black_rot`; compatible symptoms map to `detected_black_rot`. Catalan
`cap símptoma` and `fals avís`, Spanish `sin síntomas` and `falsa alarma`, and
their English equivalents are valid outcomes. If disease or field cannot be
resolved from the message/current proposal, ask before writing.

## The day of the observation

A record belongs to the day the farmer saw or did the thing, not to the day
the message was typed. The day is worked out by the shared `observation-time`
skill and is part of every confirmation.

- The `draft` carries `observed_day`, `observed_at` and `observed_at_source`:
  `stated` (the farmer named the day: "ahir", "el martes", "12/05"), `given`
  (you passed `observed_at`), or `assumed` (no day was named, so the day of
  the message is proposed).
- The `confirmation_question` ends with the day, for example
  `Dia: dimecres 13/05/2026 (heu dit «ahir»).` Always show the farmer that
  line. When the day was only assumed the line says so and invites a
  correction.
- If `missing` contains `observation_day`, the message named several days or
  a day that has not come. Ask which day it was. Nothing is written.
- In the confirming call pass `observed_at=<draft.observed_day>`, so that
  "yesterday" still means the day the farmer was shown if the confirmation
  arrives after midnight. If the farmer corrects the day, pass the corrected
  day instead, as `YYYY-MM-DD`.
- Pass `now` (ISO) when you know when the farmer's message was sent and it
  was not just now. `timezone` defaults to the device's local time.

The stored record says where its day came from (`observed_at_source`:
`stated`, `given`, or `message_day` when no day was named), and when it was
typed. Never guess a day yourself and pass it as `observed_at`.

## Treatment normalization

For treatments, this skill extracts a structured `products` list and converts
product quantities to per-hectare values when the treated area is present.
Example farmer text:

`I sprayed 0.8 ha with 2 kg copper and 1.5 L sulfur`

Normalized draft includes:

- `area_ha: 0.8`
- product `copper`: `2.5 kg/ha`
- product `sulfur`: `1.875 L/ha`

If product names, quantities, treated area, disease/target, or field are
missing, the skill returns `status=needs_confirmation` and does not write.
