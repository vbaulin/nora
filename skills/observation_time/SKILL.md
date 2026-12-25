---
name: observation-time
exec_type: shell
command: ./run.sh
input_format: env
output_format: json
timeout: 15
parameters:
  - name: text
    type: string
  - name: observed_at
    type: string
  - name: now
    type: string
  - name: timezone
    type: string
  - name: language
    type: string
returns:
  - status
  - result
---
# observation-time

Works out which day a person's statement is about, and says where that day
came from. Use it before saving anything a person reports: an inspection, a
treatment, a cellar operation, a manual reading beside a sensor.

A record that is typed on Friday about something seen on Tuesday belongs to
Tuesday. Without this step it is stored under Friday and nobody can tell.

The skill belongs to no application. It reads no configuration and writes
nothing.

## Input

- `text`: the person's own words.
- `observed_at`: a day or moment the caller already knows (ISO). It wins over
  the words.
- `now`: the moment the words were said (ISO). Default: the device's clock.
- `timezone`: the person's time zone, for example `Europe/Madrid`. Default:
  the device's local time.
- `language`: `ca`, `es` or `en` for the line shown to the person. Default:
  guessed from the words.

## Output

`result.source` says where the day came from:

| `source` | Meaning | What to do |
|---|---|---|
| `stated` | The person named the day: "yesterday", "el martes", "12/05", "May 12" | Show `line`, save under `observed_at` |
| `given` | The caller passed `observed_at` and the words do not name that day | Show `line`, save under `observed_at` |
| `assumed` | No day was named; the day of the message is proposed | Show `line`; the person may name another day |
| `ambiguous` | Several different days were named, or only a day that has not come | Ask the question in `line`; save nothing yet |

Other fields: `day` (`YYYY-MM-DD`), `observed_at` (the day, or a moment with
its offset when a clock time was said), `precision` (`day`, `minute`, or
`message` for an assumed day), `is_message_day`, `matched` (the person's
words that named the day), `candidates`, `needs_question`, `message_at`,
`line`.

Always show `line` to the person before saving, and store `source` beside the
record. A day that was only assumed must never look like a day that was said.

## What it reads

Catalan, Spanish and English: today, yesterday, the day before yesterday,
"three days ago", "fa una setmana", weekday names with or without "last",
dates in figures (day first: `12/05`, `12/05/2026`, `2026-05-12`) and dates
with a month name. A clock time is used when exactly one is said in a form
that cannot be anything else ("at 10:30", "a les 9 h", "10h30").

It is deliberately cautious. `3/4` after "tank" is a level, `1:50` is a
dilution, "may" is usually not a month. Where the words could be read two
ways the day of the message is proposed and the person sees it.

## Example

```sh
SKILL_TEXT="trasegamos el depósito 3 hace tres días" \
SKILL_NOW="2026-10-08T17:20:00+02:00" ./run.sh
```

```json
{"status": "success", "result": {"source": "stated", "day": "2026-10-05",
 "observed_at": "2026-10-05", "precision": "day",
 "line": "Día: lunes 05/10/2026 (ha dicho «hace tres días»)."}}
```
