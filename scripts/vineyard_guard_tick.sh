#!/bin/sh
# Deterministic Vineyard Guard scheduler tick.
# Run from BusyBox crond every few minutes. It executes local skills directly
# and never asks the LLM to interpret a scheduled job.

set -eu

export HOME=/root
export USER=root
export PICOCLAW_HOME=/root/.picoclaw
export TZ='CET-1CEST,M3.5.0,M10.5.0/3'

BASE=${PICOCLAW_WORKSPACE:-/root/.picoclaw/workspace}
SCRIPT="$BASE/scripts/vineyard_guard_cron.py"
STATE_DIR="$BASE/goidanich/results"
LOG=${VINEYARD_CRON_LOG:-/tmp/vineyard_guard_cron.log}
SENDER="$BASE/scripts/telegram_outbox_sender.py"
TELEGRAM_ENV=${TELEGRAM_ENV_FILE:-/root/.picoclaw/telegram.env}
OUTBOX=${PICOCLAW_OUTBOX_DIR:-/tmp/picoclaw_outbox}
GATEWAY_LOG=${PICOCLAW_GATEWAY_LOG:-/tmp/picoclaw_gateway.log}
IP_OUTBOX=${PICOCLAW_IP_OUTBOX_DIR:-/tmp/picoclaw_ip_outbox}

mkdir -p "$STATE_DIR"

local_date="$(date +%Y-%m-%d)"
# A board that boots without a network keeps a 1970 clock until time is synced.
# Every duty is keyed to the date and most of them use TLS, so on a clock that
# cannot be right nothing is done: no stamps, no seasons of 1969, no retries.
clock_year="${local_date%%-*}"
case "$clock_year" in ''|*[!0-9]*) clock_year=0 ;; esac
if [ "$clock_year" -lt 2024 ]; then
    exit 0
fi
local_hm="$(date +%H%M)"
local_hour="${local_hm%??}"
local_minute="${local_hm#??}"
local_hour="${local_hour#0}"
local_minute="${local_minute#0}"
[ -n "$local_hour" ] || local_hour=0
[ -n "$local_minute" ] || local_minute=0
local_minute_of_day=$((local_hour * 60 + local_minute))

lock_is_live() {
    lock="$1"
    [ -d "$lock" ] || return 1
    owner="$(cat "$lock/pid" 2>/dev/null || true)"
    case "$owner" in
        ''|*[!0-9]*)
            # mkdir precedes writing the PID. Give that owner time to publish
            # it; an ownerless lock left by a crash expires after one minute.
            modified="$(stat -c %Y "$lock" 2>/dev/null || stat -f %m "$lock" 2>/dev/null || echo 0)"
            case "$modified" in ''|*[!0-9]*) return 0 ;; esac
            age=$(( $(date +%s) - modified ))
            [ "$age" -ge 0 ] && [ "$age" -lt 60 ]
            ;;
        *) kill -0 "$owner" 2>/dev/null ;;
    esac
}

acquire_lock() {
    lock="$1"
    if mkdir "$lock" 2>/dev/null; then
        echo "$$" > "$lock/pid"
        return 0
    fi

    # Recover only locks whose owner no longer exists. This handles a prior
    # interrupted tick without allowing two live schedulers into one task.
    if lock_is_live "$lock"; then
        return 1
    fi
    rm -f "$lock/pid"
    rmdir "$lock" 2>/dev/null || return 1
    mkdir "$lock" 2>/dev/null || return 1
    echo "$$" > "$lock/pid"
}

release_lock() {
    lock="$1"
    rm -f "$lock/pid"
    rmdir "$lock" 2>/dev/null || true
}

run_once() {
    task="$1"
    shift
    stamp="$STATE_DIR/.cron_${task}_${local_date}.done"
    lock="$STATE_DIR/.cron_${task}.lock"
    if [ -f "$stamp" ]; then
        return 0
    fi
    if ! acquire_lock "$lock"; then
        return 0
    fi
    date +%s > "$STATE_DIR/.cron_${task}.attempt"
    {
        echo "=== $(date -Iseconds) ${task} start ==="
        if "$@"; then
            rc=0
        else
            rc=$?
        fi
        echo "=== $(date -Iseconds) ${task} exit=${rc} ==="
        if [ "$rc" -eq 0 ]; then
            date -Iseconds > "$stamp"
            rm -f "$STATE_DIR/.cron_${task}.failures"
        else
            note_failure "$task"
        fi
        release_lock "$lock"
    } >> "$LOG" 2>&1
    return "$rc"
}

# Failures of a daily duty today. One small file per duty, overwritten.
failures_today() (
    file="$STATE_DIR/.cron_${1}.failures"
    day=""
    count=0
    if [ -f "$file" ]; then
        read -r day count < "$file" || true
    fi
    case "$count" in ''|*[!0-9]*) count=0 ;; esac
    [ "$day" = "$local_date" ] || count=0
    echo "$count"
)

note_failure() {
    echo "$local_date $(( $(failures_today "$1") + 1 ))" > "$STATE_DIR/.cron_${1}.failures"
}

# How long to wait before trying a daily duty again: the base interval, doubled
# for every failure today, up to six hours. A duty that cannot succeed (the
# season is over, the network is down) is tried a handful of times a day
# instead of all day long, and the board keeps time for everything else.
retry_wait() (
    wait="$2"
    count="$(failures_today "$1")"
    while [ "$count" -gt 1 ] && [ "$wait" -lt 21600 ]; do
        wait=$((wait * 2))
        count=$((count - 1))
    done
    [ "$wait" -le 21600 ] || wait=21600
    echo "$wait"
)

done_stamp() {
    task="$1"
    [ -f "$STATE_DIR/.cron_${task}_${local_date}.done" ]
}

# Keep retry bookkeeping separate from the caller's success marker and interval.
retry_due() (
    task="$1"
    interval="$2"
    marker="$STATE_DIR/.cron_${task}.attempt"
    [ -f "$marker" ] || return 0
    last="$(cat "$marker" 2>/dev/null || echo 0)"
    case "$last" in
        ''|*[!0-9]*) return 0 ;;
    esac
    now="$(date +%s)"
    [ "$now" -lt "$last" ] || [ "$((now - last))" -ge "$interval" ]
)

# Duties above happen once a day at a fixed time. run_interval is for work that
# should simply repeat while the board is otherwise idle: it keeps one marker
# holding the epoch of the last successful run, so no stamp files accumulate.
run_interval() {
    task="$1"
    interval="$2"
    shift 2
    marker="$STATE_DIR/.cron_${task}.last"
    lock="$STATE_DIR/.cron_${task}.lock"
    now="$(date +%s)"
    if [ -f "$marker" ]; then
        last="$(cat "$marker" 2>/dev/null || echo 0)"
        case "$last" in
            ''|*[!0-9]*) last=0 ;;
        esac
        if [ "$now" -ge "$last" ] && [ "$((now - last))" -lt "$interval" ]; then
            return 0
        fi
    fi
    retry_due "$task" 300 || return 0
    if ! acquire_lock "$lock"; then
        return 0
    fi
    date +%s > "$STATE_DIR/.cron_${task}.attempt"
    {
        echo "=== $(date -Iseconds) ${task} start ==="
        if "$@"; then
            rc=0
        else
            rc=$?
        fi
        echo "=== $(date -Iseconds) ${task} exit=${rc} ==="
        if [ "$rc" -eq 0 ]; then
            date +%s > "$marker"
        fi
        release_lock "$lock"
    } >> "$LOG" 2>&1
    return "$rc"
}

# Whether run_interval would start the task now (success interval and retry
# back-off both elapsed), without starting it.
interval_due() {
    due_task="$1"
    due_interval="$2"
    due_marker="$STATE_DIR/.cron_${due_task}.last"
    due_now="$(date +%s)"
    if [ -f "$due_marker" ]; then
        due_last="$(cat "$due_marker" 2>/dev/null || echo 0)"
        case "$due_last" in
            ''|*[!0-9]*) due_last=0 ;;
        esac
        if [ "$due_now" -ge "$due_last" ] && [ "$((due_now - due_last))" -lt "$due_interval" ]; then
            return 1
        fi
    fi
    retry_due "$due_task" 300
}

task_locked() {
    task="$1"
    # A dead owner's directory must reach acquire_lock so it can be recovered.
    lock_is_live "$STATE_DIR/.cron_${task}.lock"
}

daily_pipeline_locked() {
    for task in refresh alert proactive proactive_evening research; do
        if task_locked "$task"; then
            return 0
        fi
    done
    return 1
}

# Whether the person this board works for has a chat of their own with the bot.
person_chat_set() {
    [ -f "$TELEGRAM_ENV" ] && grep -Eq "^(export )?TELEGRAM_PERSON_CHAT_ID=[\"']?[0-9]" "$TELEGRAM_ENV"
}

send_pending() {
    if [ ! -f "$TELEGRAM_ENV" ] || [ ! -x "$SENDER" ]; then
        return 0
    fi
    if ! ls "$OUTBOX"/*.json >/dev/null 2>&1; then
        return 0
    fi
    if ! grep -l '"status": "pending"' "$OUTBOX"/*.json >/dev/null 2>&1; then
        return 0
    fi
    # shellcheck disable=SC1090
    . "$TELEGRAM_ENV"
    export TELEGRAM_BOT_TOKEN TELEGRAM_CHAT_ID TELEGRAM_CHAT_IDS TELEGRAM_PERSON_CHAT_ID
    export PICOCLAW_CONFIG PICOCLAW_TELEGRAM_INCLUDE_ALLOW_FROM
    "$SENDER" --once --outbox "$OUTBOX" >> "$LOG" 2>&1 || true
}

# /tmp is memory, about 100 MB of it, shared with SQLite's temporary files.
# During an outage the gateway logs an error every few seconds and this log
# records every failed duty; once /tmp is full every model run fails with
# "database or disk is full". Logs are cut back to their tail and delivered
# files are dropped after a few days. Hourly, and before the tick lock, so a
# long duty cannot postpone it.
trim_log() {
    file="$1"
    limit_kb="$2"
    keep_lines="$3"
    [ -f "$file" ] || return 0
    size_kb=$(( $(wc -c < "$file") / 1024 ))
    [ "$size_kb" -gt "$limit_kb" ] || return 0
    # The tail is staged on the card: /tmp may have no room left for it.
    if tail -n "$keep_lines" "$file" > "$STATE_DIR/.cron_trim.tmp" 2>/dev/null; then
        cat "$STATE_DIR/.cron_trim.tmp" > "$file"
    fi
    rm -f "$STATE_DIR/.cron_trim.tmp"
}

prune_older() {
    dir="$1"
    days="$2"
    [ -d "$dir" ] || return 0
    find "$dir" -maxdepth 1 -type f -mtime +"$days" -exec rm -f {} \; 2>/dev/null || true
}

if retry_due hygiene 3600; then
    date +%s > "$STATE_DIR/.cron_hygiene.attempt"
    trim_log "$LOG" 2048 2000
    trim_log "$GATEWAY_LOG" 4096 2000
    prune_older "$OUTBOX" 7
    prune_older "$IP_OUTBOX" 2
fi

# Serialize ticks, including delivery, while allowing the next invocation to
# recover after an interrupted process. Per-duty locks retain compatibility
# with a tick that was already running when this version was installed.
TICK_LOCK="$STATE_DIR/.cron_tick.lock"
if ! acquire_lock "$TICK_LOCK"; then
    exit 0
fi
trap 'release_lock "$TICK_LOCK"' 0
tick_status=0

# Each duty remains eligible after its nominal start time. The daily stamps
# make this idempotent, while retry markers and the growing wait after each
# failure keep a persistent fault from running an expensive refresh all day. This also catches up after
# a late boot, a network outage, or a multi-field refresh that crosses 08:15.
daily_task_ran=0
if daily_pipeline_locked; then
    daily_task_ran=1
elif [ "$local_minute_of_day" -ge 475 ] && [ "$local_minute_of_day" -lt 480 ] \
        && ! done_stamp supabase && retry_due supabase "$(retry_wait supabase 900)"; then
    daily_task_ran=1
    run_once supabase "$SCRIPT" supabase || tick_status=$?
elif [ "$local_minute_of_day" -ge 480 ] \
        && ! done_stamp refresh && ! task_locked supabase \
        && retry_due refresh "$(retry_wait refresh 900)"; then
    daily_task_ran=1
    run_once refresh "$SCRIPT" refresh || tick_status=$?
elif [ "$local_minute_of_day" -ge 495 ] \
        && done_stamp refresh && ! task_locked refresh \
        && ! done_stamp alert && retry_due alert "$(retry_wait alert 300)"; then
    daily_task_ran=1
    run_once alert "$SCRIPT" alert || tick_status=$?
elif [ "$local_minute_of_day" -ge 515 ] \
        && done_stamp alert && ! task_locked alert \
        && ! done_stamp proactive && retry_due proactive "$(retry_wait proactive 900)"; then
    daily_task_ran=1
    run_once proactive "$SCRIPT" proactive --research || tick_status=$?
elif [ "$local_minute_of_day" -ge 475 ] \
        && ! done_stamp supabase && retry_due supabase "$(retry_wait supabase 900)"; then
    daily_task_ran=1
    run_once supabase "$SCRIPT" supabase || tick_status=$?
elif task_locked supabase; then
    daily_task_ran=1
elif [ "$local_minute_of_day" -ge 1020 ] \
        && ! done_stamp proactive_evening \
        && retry_due proactive_evening "$(retry_wait proactive_evening 900)"; then
    daily_task_ran=1
    run_once proactive_evening "$SCRIPT" proactive || tick_status=$?
fi

# The scheduled duties occupy about an hour of the day. The rest of it is spent
# researching evidence the board already holds: one budgeted cycle per 15 minutes,
# never inside a duty window, and never sending anything itself. Every half hour
# the season history takes one step (a past season from the public archive, or
# today's refresh of the current one) so the studies can compare periods and
# sites; once complete, a step only refreshes the current season each day.
# The website's messages for the grower (a provider proposes a day, a cellar
# agrees a harvest day) are fetched every half hour between 08:00 and 21:00,
# all year, and only on a board whose grower has a chat of their own. It is
# one short request, and it takes the place of this tick's idle duty.
if [ "$daily_task_ran" -eq 0 ] \
        && [ "$local_minute_of_day" -ge 480 ] && [ "$local_minute_of_day" -lt 1260 ] \
        && person_chat_set && interval_due messages 1800; then
    daily_task_ran=1
    run_interval messages 1800 "$SCRIPT" messages || tick_status=$?
fi

if [ "$daily_task_ran" -eq 0 ]; then
    case "$local_hm" in
        075[0-9]|08[0-4][0-9]|170[0-9]|171[0-4])
            :
            ;;
        *)
            # One idle duty per tick, research first: a history step can wait
            # on the public archive for minutes and must not delay a cycle.
            if interval_due research 900; then
                run_interval research 900 "$SCRIPT" research || tick_status=$?
            elif ! task_locked research; then
                run_interval history 1800 "$SCRIPT" history || tick_status=$?
            fi
            ;;
    esac
fi

send_pending

exit "$tick_status"
