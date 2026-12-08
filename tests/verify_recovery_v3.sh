#!/usr/bin/env bash
# HostFair v3 Live Activation & Recovery Verification Runner
# Saves all outputs separately under logs/recovery_verify_v3/ while keeping
# detector, allocator, config.yaml, and all prior benchmark results untouched.
#
# Protocol:
#   Stage 1 (Pilot/Contention, up to 24s):
#     - Uses config.benchmark.yaml (60% benchmark-tuned threshold) on taskset -c 0.
#     - Runs 3 concurrent HTTP client streams against app_blog (7 RPS x 45,000 iters
#       each = ~13.5% total CPU) + light app_api (2 RPS x 20,000 iters = ~0.7% CPU)
#       while app_shop runs noisy CPU load. Overlapping app_blog threads push
#       app_blog PSI > 15% while keeping total HTTP CPU ~14% so app_shop stays
#       > 60% CPU and < 15% PSI.
#     - Polls live /sys/fs/cgroup/hostfair.slice/app_shop/{cpu.max,cpu.weight}
#       every 2s to confirm throttling activation.
#   Stage 2 (Recovery, up to 60s):
#     - Once throttling is confirmed, stops app_shop and switches HTTP clients
#       to the lighter v2 workload (app_blog 16 RPS x 65,000 iters; app_api 2 RPS x
#       20,000 iters) so PSI drops < 5%.
#     - Keeps daemon running up to 60s, checking cooldown 3/3 and verifying from
#       live cgroup reads that cpu.max and cpu.weight return to baseline BEFORE
#       sending SIGTERM.

set -euo pipefail

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$PROJECT_ROOT"

if [[ -x "$PROJECT_ROOT/.venv/bin/python" ]]; then
    PYTHON="$PROJECT_ROOT/.venv/bin/python"
else
    PYTHON="$(command -v python3)"
fi

CONFIG_FILE="$PROJECT_ROOT/config.benchmark.yaml"
OUT_DIR="$PROJECT_ROOT/logs/recovery_verify_v3"
CGROUP_ROOT="/sys/fs/cgroup/hostfair.slice"

while [[ $# -gt 0 ]]; do
    case "$1" in
        --config)
            if [[ $# -lt 2 ]]; then
                echo "Missing value for $1"
                exit 1
            fi
            CONFIG_FILE="$2"
            shift 2
            ;;
        --out-dir)
            if [[ $# -lt 2 ]]; then
                echo "Missing value for $1"
                exit 1
            fi
            OUT_DIR="$2"
            shift 2
            ;;
        *)
            echo "Unknown argument: $1"
            exit 1
            ;;
    esac
done

mkdir -p "$OUT_DIR"

if [[ "${EUID:-$(id -u)}" -ne 0 ]]; then
    echo "ERROR: Live cgroup verification requires root privileges."
    echo "Run: sudo bash tests/verify_recovery_v3.sh"
    exit 1
fi

if command -v taskset >/dev/null 2>&1; then
    PIN_CMD="taskset -c 0"
else
    PIN_CMD=""
fi

BLOG_PORT=18081
API_PORT=18082

# Pilot/contention parameters (overlapping bursts on app_blog, ~14% total HTTP CPU)
PILOT_BLOG_STREAMS=3
PILOT_BLOG_RPS=7
PILOT_BLOG_ITERS=45000
PILOT_API_RPS=2
PILOT_API_ITERS=20000

# Lighter v2 recovery parameters
REC_BLOG_RPS=16
REC_BLOG_ITERS=65000
REC_API_RPS=2
REC_API_ITERS=20000

WARMUP_SEC=6
PILOT_MAX_SEC=24
RECOVERY_MAX_SEC=60

DAEMON_PID=""
SHOP_PID=""
BLOG_PID=""
API_PID=""
LOADGEN_PIDS=()

restore_cgroups() {
    if [[ -d "$CGROUP_ROOT" ]]; then
        for app_entry in app_shop:100 app_blog:100 app_api:200; do
            app="${app_entry%%:*}"
            weight="${app_entry##*:}"
            if [[ -w "$CGROUP_ROOT/$app/cpu.max" ]]; then
                echo "max" > "$CGROUP_ROOT/$app/cpu.max" 2>/dev/null || true
            fi
            if [[ -w "$CGROUP_ROOT/$app/cpu.weight" ]]; then
                echo "$weight" > "$CGROUP_ROOT/$app/cpu.weight" 2>/dev/null || true
            fi
        done
    fi
}

stop_loadgens() {
    for pid in "${LOADGEN_PIDS[@]:-}"; do
        if [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null; then
            kill -TERM "$pid" 2>/dev/null || true
        fi
    done
    for pid in "${LOADGEN_PIDS[@]:-}"; do
        if [[ -n "$pid" ]]; then
            wait "$pid" 2>/dev/null || true
        fi
    done
    LOADGEN_PIDS=()
}

cleanup() {
    local exit_code=$?
    set +e
    stop_loadgens
    for pid_var in SHOP_PID BLOG_PID API_PID DAEMON_PID; do
        pid="${!pid_var:-}"
        if [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null; then
            kill -TERM "$pid" 2>/dev/null || true
            wait "$pid" 2>/dev/null || true
        fi
        printf -v "$pid_var" ""
    done
    restore_cgroups
    exit "$exit_code"
}

trap cleanup EXIT INT TERM

verify_in_cgroup() {
    local app="$1"
    local pid="$2"
    local procs_file="$CGROUP_ROOT/$app/cgroup.procs"
    if [[ ! -f "$procs_file" ]] || ! kill -0 "$pid" 2>/dev/null || ! grep -qx "$pid" "$procs_file"; then
        echo "ERROR: PID $pid for $app is not verified in $procs_file"
        return 1
    fi
    echo "Verified $app PID $pid in $procs_file"
}

wait_for_health() {
    local url="$1"
    for _ in $(seq 1 30); do
        if curl -sf "$url" >/dev/null 2>&1; then
            return 0
        fi
        sleep 0.2
    done
    echo "ERROR: Service did not become healthy at $url"
    return 1
}

read_live_cgroup_row() {
    local trace_csv="$1"
    local phase="$2"
    local t0="$3"
    local now elapsed ts
    now="$(date +%s)"
    elapsed=$((now - t0))
    ts="$(date -Iseconds)"
    for app in app_shop app_blog app_api; do
        local w m psi
        w="$(cat "$CGROUP_ROOT/$app/cpu.weight" 2>/dev/null | tr -d '\n')"
        m="$(cat "$CGROUP_ROOT/$app/cpu.max" 2>/dev/null | tr -d '\n')"
        psi="$(awk '/^some /{for(i=1;i<=NF;i++) if($i ~ /^avg10=/){split($i,a,"="); print a[2]}}' "$CGROUP_ROOT/$app/cpu.pressure" 2>/dev/null)"
        echo "${ts},${elapsed},${phase},${app},${w},${m},${psi}" >> "$trace_csv"
    done
}

CGROUP_CSV="$OUT_DIR/adaptive_cgroup.csv"
DAEMON_LOG="$OUT_DIR/adaptive_daemon.log"
TRACE_CSV="$OUT_DIR/live_cgroup_trace.csv"
REQUESTS_CSV="$OUT_DIR/v3_requests.csv"
LATENCY_CSV="$OUT_DIR/v3_latency.csv"
rm -f "$CGROUP_CSV" "$DAEMON_LOG" "$TRACE_CSV" "$REQUESTS_CSV" "$LATENCY_CSV"
echo "timestamp,elapsed_s,phase,app,live_cpu_weight,live_cpu_max,live_psi_some_avg10" > "$TRACE_CSV"

echo "Starting HostFair adaptive daemon (v3) with config: $CONFIG_FILE"
"$PYTHON" main.py --config "$CONFIG_FILE" --mode adaptive --no-ui --metrics-file "$CGROUP_CSV" > "$DAEMON_LOG" 2>&1 &
DAEMON_PID=$!

for _ in $(seq 1 30); do
    if [[ -d "$CGROUP_ROOT/app_shop" && -d "$CGROUP_ROOT/app_blog" && -d "$CGROUP_ROOT/app_api" ]]; then
        break
    fi
    sleep 0.2
done

# Use base work-iters=PILOT_BLOG_ITERS on server; recovery clients override via ?iters=
$PIN_CMD "$PYTHON" demo_apps/dummy_app.py --role http --app app_blog --port "$BLOG_PORT" --work-iters "$PILOT_BLOG_ITERS" &
BLOG_PID=$!
echo "$BLOG_PID" > "$CGROUP_ROOT/app_blog/cgroup.procs"

$PIN_CMD "$PYTHON" demo_apps/dummy_app.py --role http --app app_api --port "$API_PORT" --work-iters "$PILOT_API_ITERS" &
API_PID=$!
echo "$API_PID" > "$CGROUP_ROOT/app_api/cgroup.procs"

wait_for_health "http://127.0.0.1:${BLOG_PORT}/health"
wait_for_health "http://127.0.0.1:${API_PORT}/health"
verify_in_cgroup app_blog "$BLOG_PID"
verify_in_cgroup app_api "$API_PID"

T0="$(date +%s)"

echo "Warm-up (${WARMUP_SEC}s)..."
"$PYTHON" demo_apps/dummy_app.py --role loadgen --app app_blog --mode adaptive --phase warmup \
    --url "http://127.0.0.1:${BLOG_PORT}/work?iters=${PILOT_BLOG_ITERS}" --rps 10 --duration "$WARMUP_SEC" >/dev/null &
lg1=$!
"$PYTHON" demo_apps/dummy_app.py --role loadgen --app app_api --mode adaptive --phase warmup \
    --url "http://127.0.0.1:${API_PORT}/work?iters=${PILOT_API_ITERS}" --rps "$PILOT_API_RPS" --duration "$WARMUP_SEC" >/dev/null &
lg2=$!
LOADGEN_PIDS=("$lg1" "$lg2")
wait "$lg1" "$lg2"
LOADGEN_PIDS=()

echo "Stage 1 Pilot/Contention (up to ${PILOT_MAX_SEC}s: ${PILOT_BLOG_STREAMS}x${PILOT_BLOG_RPS} RPS @ ${PILOT_BLOG_ITERS} iters)..."
$PIN_CMD "$PYTHON" demo_apps/dummy_app.py --role noisy --app app_shop --duration "$((PILOT_MAX_SEC + 4))" &
SHOP_PID=$!
echo "$SHOP_PID" > "$CGROUP_ROOT/app_shop/cgroup.procs"

verify_in_cgroup app_shop "$SHOP_PID"
verify_in_cgroup app_blog "$BLOG_PID"
verify_in_cgroup app_api "$API_PID"

LOADGEN_PIDS=()
for _ in $(seq 1 "$PILOT_BLOG_STREAMS"); do
    "$PYTHON" demo_apps/dummy_app.py --role loadgen --app app_blog --mode adaptive --phase pilot_contention \
        --url "http://127.0.0.1:${BLOG_PORT}/work?iters=${PILOT_BLOG_ITERS}" --rps "$PILOT_BLOG_RPS" --duration "$PILOT_MAX_SEC" \
        --out-csv "$REQUESTS_CSV" --summary-csv "$LATENCY_CSV" >/dev/null &
    LOADGEN_PIDS+=("$!")
done
"$PYTHON" demo_apps/dummy_app.py --role loadgen --app app_api --mode adaptive --phase pilot_contention \
    --url "http://127.0.0.1:${API_PORT}/work?iters=${PILOT_API_ITERS}" --rps "$PILOT_API_RPS" --duration "$PILOT_MAX_SEC" \
    --out-csv "$REQUESTS_CSV" --summary-csv "$LATENCY_CSV" >/dev/null &
LOADGEN_PIDS+=("$!")

ACTIVATED=0
ACTIVATION_SECS="N/A"
PILOT_STEPS=$((PILOT_MAX_SEC / 2))
for step in $(seq 1 "$PILOT_STEPS"); do
    sleep 2
    read_live_cgroup_row "$TRACE_CSV" "pilot_contention" "$T0"
    shop_max="$(cat "$CGROUP_ROOT/app_shop/cpu.max" 2>/dev/null | tr -d '\n')"
    shop_w="$(cat "$CGROUP_ROOT/app_shop/cpu.weight" 2>/dev/null | tr -d '\n')"
    blog_w="$(cat "$CGROUP_ROOT/app_blog/cpu.weight" 2>/dev/null | tr -d '\n')"
    if [[ "$shop_max" == "60000 100000" && "$shop_w" -lt 100 ]]; then
        if [[ "$ACTIVATED" -eq 0 ]]; then
            ACTIVATED=1
            ACTIVATION_SECS=$((step * 2))
            echo "Pilot confirmed activation at +${ACTIVATION_SECS}s: app_shop cpu.max='$shop_max', weight=$shop_w; app_blog weight=$blog_w"
            # Hold 1 more cycle so throttled steady-state is also captured in live trace
            sleep 2
            read_live_cgroup_row "$TRACE_CSV" "pilot_throttled" "$T0"
            break
        fi
    fi
done

stop_loadgens
if [[ -n "$SHOP_PID" ]] && kill -0 "$SHOP_PID" 2>/dev/null; then
    kill -TERM "$SHOP_PID" 2>/dev/null || true
    wait "$SHOP_PID" 2>/dev/null || true
fi
SHOP_PID=""

T_STOP="$(date +%s)"
RECOVERED=0
RECOVERY_SECS="N/A"

if [[ "$ACTIVATED" -eq 1 ]]; then
    echo "Stage 2 Recovery (up to ${RECOVERY_MAX_SEC}s; switching to lighter v2 HTTP workload)..."
    "$PYTHON" demo_apps/dummy_app.py --role loadgen --app app_blog --mode adaptive --phase recovery_v2_load \
        --url "http://127.0.0.1:${BLOG_PORT}/work?iters=${REC_BLOG_ITERS}" --rps "$REC_BLOG_RPS" --duration "$RECOVERY_MAX_SEC" \
        --out-csv "$REQUESTS_CSV" --summary-csv "$LATENCY_CSV" >/dev/null &
    lg1=$!
    "$PYTHON" demo_apps/dummy_app.py --role loadgen --app app_api --mode adaptive --phase recovery_v2_load \
        --url "http://127.0.0.1:${API_PORT}/work?iters=${REC_API_ITERS}" --rps "$REC_API_RPS" --duration "$RECOVERY_MAX_SEC" \
        --out-csv "$REQUESTS_CSV" --summary-csv "$LATENCY_CSV" >/dev/null &
    lg2=$!
    LOADGEN_PIDS=("$lg1" "$lg2")

    REC_STEPS=$((RECOVERY_MAX_SEC / 2))
    for _ in $(seq 1 "$REC_STEPS"); do
        sleep 2
        read_live_cgroup_row "$TRACE_CSV" "recovery" "$T0"
        shop_max="$(cat "$CGROUP_ROOT/app_shop/cpu.max" 2>/dev/null | tr -d '\n')"
        shop_w="$(cat "$CGROUP_ROOT/app_shop/cpu.weight" 2>/dev/null | tr -d '\n')"
        blog_w="$(cat "$CGROUP_ROOT/app_blog/cpu.weight" 2>/dev/null | tr -d '\n')"
        api_w="$(cat "$CGROUP_ROOT/app_api/cpu.weight" 2>/dev/null | tr -d '\n')"
        if [[ "$shop_max" == "max 100000" && "$shop_w" == "100" && "$blog_w" == "100" && "$api_w" == "200" ]]; then
            RECOVERED=1
            T_REC="$(date +%s)"
            RECOVERY_SECS=$((T_REC - T_STOP))
            echo "Full baseline recovery observed after ${RECOVERY_SECS}s while daemon running!"
            break
        fi
    done
    stop_loadgens
else
    echo "Pilot did NOT activate within ${PILOT_MAX_SEC}s; skipping recovery wait."
fi

# Direct live cgroup reading BEFORE daemon SIGTERM
read_live_cgroup_row "$TRACE_CSV" "pre_shutdown" "$T0"

echo "Live pre-shutdown cgroup state (before daemon SIGTERM):"
tail -n 3 "$TRACE_CSV"

kill -TERM "$DAEMON_PID" 2>/dev/null || true
wait "$DAEMON_PID" 2>/dev/null || true
DAEMON_PID=""

kill -TERM "$BLOG_PID" "$API_PID" 2>/dev/null || true
wait "$BLOG_PID" "$API_PID" 2>/dev/null || true
BLOG_PID=""
API_PID=""

restore_cgroups

echo ""
echo "v3 Summary: ACTIVATED=$ACTIVATED (at +${ACTIVATION_SECS}s) RECOVERED=$RECOVERED (after ${RECOVERY_SECS}s)"
if [[ -f "$LATENCY_CSV" ]]; then
    echo "Latency summary ($LATENCY_CSV):"
    cat "$LATENCY_CSV"
fi
echo "Outputs saved under $OUT_DIR"
