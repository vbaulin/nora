#!/bin/sh
# benchmark_cpu/run.sh — Simple integer benchmark for RISC-V
# Environment inputs: SKILL_ITERATIONS

normalize_uint() {
    value="$1"
    case "$value" in
        ''|*[!0123456789]*)
            return 1
            ;;
    esac
    while :; do
        case "$value" in
            0?*) value="${value#0}" ;;
            *) break ;;
        esac
    done
    [ -n "$value" ] || value=0
    printf '%s' "$value"
}

ITERATIONS_RAW="${SKILL_ITERATIONS:-100000}"
if ! ITERS=$(normalize_uint "$ITERATIONS_RAW"); then
    echo '{"status":"error","message":"iterations must be a non-negative integer"}'
    exit 1
fi

# Use shell arithmetic as benchmark (available everywhere)
START_RAW=$(date +%s%N 2>/dev/null || date +%s 2>/dev/null || echo 0)
if ! START=$(normalize_uint "$START_RAW"); then
    START_RAW=$(date +%s 2>/dev/null || echo 0)
    START=$(normalize_uint "$START_RAW" 2>/dev/null || echo 0)
fi

i=0
sum=0
while [ "$i" -lt "$ITERS" ]; do
    sum=$((sum + i * 3 + 17))
    i=$((i + 1))
done

END_RAW=$(date +%s%N 2>/dev/null || date +%s 2>/dev/null || echo 0)
if ! END=$(normalize_uint "$END_RAW"); then
    END_RAW=$(date +%s 2>/dev/null || echo 0)
    END=$(normalize_uint "$END_RAW" 2>/dev/null || echo 0)
fi

# Calculate elapsed (handle both nanosecond and second precision)
if [ "${#START}" -gt 10 ]; then
    ELAPSED_NS=$((END - START))
    ELAPSED_MS=$((ELAPSED_NS / 1000000))
else
    ELAPSED_MS=$(( (END - START) * 1000 ))
fi
if [ "$ELAPSED_MS" -lt 0 ]; then
    ELAPSED_MS=0
fi

if [ "$ELAPSED_MS" -gt 0 ]; then
    OPS_PER_SEC=$(( ITERS * 1000 / ELAPSED_MS ))
else
    OPS_PER_SEC=$ITERS
fi

case "$OPS_PER_SEC" in ''|*[!0123456789-]*) OPS_PER_SEC=0 ;; esac
case "$ELAPSED_MS" in ''|*[!0123456789-]*) ELAPSED_MS=0 ;; esac
case "$sum" in ''|*[!0123456789-]*) sum=0 ;; esac

cat <<EOF
{
  "ops_per_second": ${OPS_PER_SEC},
  "elapsed_ms": ${ELAPSED_MS},
  "iterations": ${ITERS},
  "checksum": ${sum}
}
EOF
