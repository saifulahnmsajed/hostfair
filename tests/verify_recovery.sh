#!/usr/bin/env bash
# HostFair Live Recovery Verification Runner (Controlled Lighter Workload)
# Uses config.benchmark.yaml (60% benchmark-tuned threshold) with a lighter
# controlled HTTP workload so recovery-phase PSI can fall below 5% within 60s,
# allowing end-to-end verification of contention activation AND 3/3 cooldown
# recovery while the daemon is still running.
#
# Workload adjustments vs run_benchmark.sh (all existing benchmark results preserved):
#   - app_blog: 16 RPS, 65000 work-iters (~15.6% CPU; down from 20 RPS / 80000)
#   - app_api:   2 RPS, 20000 work-iters (~0.7% CPU; down from 10 RPS / 60000)
#   - Same taskset -c 0 CPU affinity, 6s warm-up, 24s contention, up to 60s recovery.
#   - Outputs saved separately under logs/recovery_verify_v2/.

set -euo pipefail

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$PROJECT_ROOT"

if [[ -x "$PROJECT_ROOT/.venv/bin/python" ]]; then
    PYTHON="$PROJECT_ROOT/.venv/bin/python"
else
    PYTHON="$(command -v python3)"
fi

CONFIG_FILE="$PROJECT_ROOT/config.benchmark.yaml"
OUT_DIR="$PROJECT_ROOT/logs/recovery_verify_v2"
CGROUP_ROOT="/sys/fs/cgroup/hostfair.slice"
mkdir -p "$OUT_DIR"

if [[ "${EUID:-$(id -u)}" -ne 0 ]]; then
    echo "ERROR: Live cgroup verification requires root privileges."
    echo "Run: sudo bash tests/verify_recovery.sh"
    exit 1
fi

if command -v taskset >/dev/null 2>&1; then
    PIN_CMD="taskset -c 0"
else
    PIN_CMD=""
fi

# Controlled lighter HTTP workload (documented above)
BLOG_PORT=18081
API_PORT=18082
BLOG_WORK_ITERS=65000
API_WORK_ITERS=20000
BLOG_RPS=16
API_RPS=2
WARMUP_SEC=6
CONTENTION_SEC=24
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

cleanup() {
    local exit_code=$?
    set +e

    for pid in "${LOADGEN_PIDS[@]:-}"; do
        if [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null; then
            kill -TERM "$pid" 2>/dev/null || true
            wait "$pid" 2>/dev/null || true
        fi
    done
    LOADGEN_PIDS=()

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
REQUESTS_CSV="$OUT_DIR/recovery_requests.csv"
LATENCY_CSV="$OUT_DIR/recovery_latency.csv"
rm -f "$CGROUP_CSV" "$DAEMON_LOG" "$TRACE_CSV" "$REQUESTS_CSV" "$LATENCY_CSV"
echo "timestamp,elapsed_s,phase,app,live_cpu_weight,live_cpu_max,live_psi_some_avg10" > "$TRACE_CSV"

echo "Starting HostFair adaptive daemon with config: $CONFIG_FILE"
echo "Controlled workload: app_blog=${BLOG_RPS}rps/${BLOG_WORK_ITERS}iters, app_api=${API_RPS}rps/${API_WORK_ITERS}iters"
"$PYTHON" main.py --config "$CONFIG_FILE" --mode adaptive --no-ui --metrics-file "$CGROUP_CSV" > "$DAEMON_LOG" 2>&1 &
DAEMON_PID=$!

for _ in $(seq 1 30); do
    if [[ -d "$CGROUP_ROOT/app_shop" && -d "$CGROUP_ROOT/app_blog" && -d "$CGROUP_ROOT/app_api" ]]; then
        break
    fi
    sleep 0.2
done

$PIN_CMD "$PYTHON" demo_apps/dummy_app.py --role http --app app_blog --port "$BLOG_PORT" --work-iters "$BLOG_WORK_ITERS" &
BLOG_PID=$!
echo "$BLOG_PID" > "$CGROUP_ROOT/app_blog/cgroup.procs"

$PIN_CMD "$PYTHON" demo_apps/dummy_app.py --role http --app app_api --port "$API_PORT" --work-iters "$API_WORK_ITERS" &
API_PID=$!
echo "$API_PID" > "$CGROUP_ROOT/app_api/cgroup.procs"

wait_for_health "http://127.0.0.1:${BLOG_PORT}/health"
wait_for_health "http://127.0.0.1:${API_PORT}/health"
verify_in_cgroup app_blog "$BLOG_PID"
verify_in_cgroup app_api "$API_PID"

T0="$(date +%s)"

echo "Warm-up (${WARMUP_SEC}s)..."
"$PYTHON" demo_apps/dummy_app.py --role loadgen --app app_blog --mode adaptive --phase warmup \
    --url "http://127.0.0.1:${BLOG_PORT}/work" --rps "$BLOG_RPS" --duration "$WARMUP_SEC" >/dev/null &
lg1=$!
"$PYTHON" demo_apps/dummy_app.py --role loadgen --app app_api --mode adaptive --phase warmup \
    --url "http://127.0.0.1:${API_PORT}/work" --rps "$API_RPS" --duration "$WARMUP_SEC" >/dev/null &
lg2=$!
LOADGEN_PIDS=("$lg1" "$lg2")
wait "$lg1" "$lg2"
LOADGEN_PIDS=()

echo "Contention phase (${CONTENTION_SEC}s)..."
$PIN_CMD "$PYTHON" demo_apps/dummy_app.py --role noisy --app app_shop --duration "$CONTENTION_SEC" &
SHOP_PID=$!
echo "$SHOP_PID" > "$CGROUP_ROOT/app_shop/cgroup.procs"

verify_in_cgroup app_shop "$SHOP_PID"
verify_in_cgroup app_blog "$BLOG_PID"
verify_in_cgroup app_api "$API_PID"

"$PYTHON" demo_apps/dummy_app.py --role loadgen --app app_blog --mode adaptive --phase contention \
    --url "http://127.0.0.1:${BLOG_PORT}/work" --rps "$BLOG_RPS" --duration "$CONTENTION_SEC" \
    --out-csv "$REQUESTS_CSV" --summary-csv "$LATENCY_CSV" &
lg1=$!
"$PYTHON" demo_apps/dummy_app.py --role loadgen --app app_api --mode adaptive --phase contention \
    --url "http://127.0.0.1:${API_PORT}/work" --rps "$API_RPS" --duration "$CONTENTION_SEC" \
    --out-csv "$REQUESTS_CSV" --summary-csv "$LATENCY_CSV" &
lg2=$!
LOADGEN_PIDS=("$lg1" "$lg2")

ACTIVATED=0
for _ in $(seq 1 12); do
    sleep 2
    read_live_cgroup_row "$TRACE_CSV" "contention" "$T0"
    shop_max="$(cat "$CGROUP_ROOT/app_shop/cpu.max" 2>/dev/null | tr -d '\n')"
    shop_w="$(cat "$CGROUP_ROOT/app_shop/cpu.weight" 2>/dev/null | tr -d '\n')"
    if [[ "$shop_max" == "60000 100000" || "$shop_w" != "100" ]]; then
        ACTIVATED=1
    fi
done

wait "$lg1" "$lg2"
LOADGEN_PIDS=()
if kill -0 "$SHOP_PID" 2>/dev/null; then
    wait "$SHOP_PID" 2>/dev/null || true
fi
SHOP_PID=""

T_STOP="$(date +%s)"
echo "Recovery phase (up to ${RECOVERY_MAX_SEC}s; activated=${ACTIVATED})..."
"$PYTHON" demo_apps/dummy_app.py --role loadgen --app app_blog --mode adaptive --phase recovery \
    --url "http://127.0.0.1:${BLOG_PORT}/work" --rps "$BLOG_RPS" --duration "$RECOVERY_MAX_SEC" \
    --out-csv "$REQUESTS_CSV" --summary-csv "$LATENCY_CSV" &
lg1=$!
"$PYTHON" demo_apps/dummy_app.py --role loadgen --app app_api --mode adaptive --phase recovery \
    --url "http://127.0.0.1:${API_PORT}/work" --rps "$API_RPS" --duration "$RECOVERY_MAX_SEC" \
    --out-csv "$REQUESTS_CSV" --summary-csv "$LATENCY_CSV" &
lg2=$!
LOADGEN_PIDS=("$lg1" "$lg2")

RECOVERED=0
RECOVERY_SECS="N/A"
STEPS=$((RECOVERY_MAX_SEC / 2))
for _ in $(seq 1 "$STEPS"); do
    sleep 2
    read_live_cgroup_row "$TRACE_CSV" "recovery" "$T0"
    shop_max="$(cat "$CGROUP_ROOT/app_shop/cpu.max" 2>/dev/null | tr -d '\n')"
    shop_w="$(cat "$CGROUP_ROOT/app_shop/cpu.weight" 2>/dev/null | tr -d '\n')"
    blog_w="$(cat "$CGROUP_ROOT/app_blog/cpu.weight" 2>/dev/null | tr -d '\n')"
    api_w="$(cat "$CGROUP_ROOT/app_api/cpu.weight" 2>/dev/null | tr -d '\n')"
    if [[ "$ACTIVATED" -eq 1 && "$shop_max" == "max 100000" && "$shop_w" == "100" && "$blog_w" == "100" && "$api_w" == "200" ]]; then
        RECOVERED=1
        T_REC="$(date +%s)"
        RECOVERY_SECS=$((T_REC - T_STOP))
        echo "Observed full live cgroup recovery after ${RECOVERY_SECS}s while daemon running!"
        break
    fi
done

for pid in "${LOADGEN_PIDS[@]:-}"; do
    if [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null; then
        kill -TERM "$pid" 2>/dev/null || true
        wait "$pid" 2>/dev/null || true
    fi
done
LOADGEN_PIDS=()

# Final direct cgroup reading immediately BEFORE daemon SIGTERM shutdown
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
echo "Verification summary: ACTIVATED=$ACTIVATED RECOVERED=$RECOVERED RECOVERY_SECS=$RECOVERY_SECS"
echo "Outputs saved under $OUT_DIR"
