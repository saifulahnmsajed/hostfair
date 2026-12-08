#!/usr/bin/env bash
# HostFair Multi-Trial Benchmark Runner (Milestone 4)
# Runs default, static (33% cap), and adaptive modes across N trials (default 3)
# using config.benchmark.yaml (60% benchmark-tuned noisy threshold) while
# preserving existing 70% benchmark CSVs/graphs and dry-run logs/metrics.csv.

set -euo pipefail

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$PROJECT_ROOT"

if [[ -x "$PROJECT_ROOT/.venv/bin/python" ]]; then
    PYTHON="$PROJECT_ROOT/.venv/bin/python"
else
    PYTHON="$(command -v python3)"
fi

CONFIG_FILE="$PROJECT_ROOT/config.benchmark.yaml"
TRIALS=3
OUT_DIR="$PROJECT_ROOT/logs/tuned_60"

while [[ $# -gt 0 ]]; do
    case "$1" in
        --config)
            CONFIG_FILE="$2"
            shift 2
            ;;
        --trials)
            TRIALS="$2"
            shift 2
            ;;
        --out-dir)
            OUT_DIR="$2"
            shift 2
            ;;
        *)
            echo "Unknown argument: $1"
            exit 1
            ;;
    esac
done

if [[ ! -f "$CONFIG_FILE" ]]; then
    echo "ERROR: Config file not found: $CONFIG_FILE"
    exit 1
fi

CGROUP_ROOT="/sys/fs/cgroup/hostfair.slice"
mkdir -p "$OUT_DIR"

if [[ "${EUID:-$(id -u)}" -ne 0 ]]; then
    echo "ERROR: Live cgroup benchmarking requires root privileges."
    echo "Run: sudo bash tests/run_benchmark.sh"
    exit 1
fi

if command -v taskset >/dev/null 2>&1; then
    PIN_CMD="taskset -c 0"
else
    PIN_CMD=""
fi

# Identical benchmark parameters across default, static, and adaptive modes
BLOG_PORT=18081
API_PORT=18082
BLOG_WORK_ITERS=80000
API_WORK_ITERS=60000
BLOG_RPS=20
API_RPS=10
WARMUP_SEC=6
CONTENTION_SEC=24
RECOVERY_SEC=12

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
    if [[ ! -f "$procs_file" ]]; then
        echo "ERROR: Missing cgroup.procs file: $procs_file"
        return 1
    fi
    if ! kill -0 "$pid" 2>/dev/null; then
        echo "ERROR: Process $pid for $app is not running"
        return 1
    fi
    if ! grep -qx "$pid" "$procs_file"; then
        echo "ERROR: PID $pid is NOT assigned to $procs_file"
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

snapshot_live_cgroup() {
    local snap_csv="$1"
    local trial="$2"
    local mode="$3"
    local checkpoint="$4"
    local ts
    ts="$(date -Iseconds)"
    if [[ ! -f "$snap_csv" ]]; then
        echo "timestamp,trial,mode,checkpoint,app,live_cpu_weight,live_cpu_max,live_psi_some_avg10" > "$snap_csv"
    fi
    for app in app_shop app_blog app_api; do
        local w m psi
        w="$(cat "$CGROUP_ROOT/$app/cpu.weight" 2>/dev/null | tr -d '\n')"
        m="$(cat "$CGROUP_ROOT/$app/cpu.max" 2>/dev/null | tr -d '\n')"
        psi="$(awk '/^some /{for(i=1;i<=NF;i++) if($i ~ /^avg10=/){split($i,a,"="); print a[2]}}' "$CGROUP_ROOT/$app/cpu.pressure" 2>/dev/null)"
        echo "${ts},${trial},${mode},${checkpoint},${app},${w},${m},${psi}" >> "$snap_csv"
    done
}

echo "HostFair Multi-Trial Benchmark"
echo "  Config : $CONFIG_FILE"
echo "  Trials : $TRIALS"
echo "  OutDir : $OUT_DIR"

for trial in $(seq 1 "$TRIALS"); do
    TRIAL_DIR="$OUT_DIR/trial_${trial}"
    mkdir -p "$TRIAL_DIR"
    LATENCY_SUMMARY_CSV="$TRIAL_DIR/benchmark_latency.csv"
    LIVE_SNAP_CSV="$TRIAL_DIR/live_cgroup_snapshots.csv"
    rm -f "$LATENCY_SUMMARY_CSV" "$LIVE_SNAP_CSV"

    for mode in default static adaptive; do
        echo ""
        echo "============================================================"
        echo "Trial $trial/$TRIALS — Mode: $mode (config: $(basename "$CONFIG_FILE"))"
        echo "============================================================"

        CGROUP_CSV="$TRIAL_DIR/benchmark_${mode}_cgroup.csv"
        REQUESTS_CSV="$TRIAL_DIR/benchmark_${mode}_requests.csv"
        DAEMON_LOG="$TRIAL_DIR/benchmark_${mode}_daemon.log"
        rm -f "$CGROUP_CSV" "$REQUESTS_CSV" "$DAEMON_LOG"

        # 1. Start HostFair daemon with benchmark config in real cgroup mode
        "$PYTHON" main.py --config "$CONFIG_FILE" --mode "$mode" --no-ui --metrics-file "$CGROUP_CSV" > "$DAEMON_LOG" 2>&1 &
        DAEMON_PID=$!

        for _ in $(seq 1 30); do
            if [[ -d "$CGROUP_ROOT/app_shop" && -d "$CGROUP_ROOT/app_blog" && -d "$CGROUP_ROOT/app_api" ]]; then
                break
            fi
            sleep 0.2
        done

        # 2. Start isolated HTTP demo services and assign to cgroups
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

        # 3. Warm-up phase (not saved to measured CSVs)
        echo "Warm-up (${WARMUP_SEC}s)..."
        "$PYTHON" demo_apps/dummy_app.py --role loadgen --app app_blog --mode "$mode" --phase warmup \
            --url "http://127.0.0.1:${BLOG_PORT}/work" --rps "$BLOG_RPS" --duration "$WARMUP_SEC" >/dev/null &
        lg1=$!
        "$PYTHON" demo_apps/dummy_app.py --role loadgen --app app_api --mode "$mode" --phase warmup \
            --url "http://127.0.0.1:${API_PORT}/work" --rps "$API_RPS" --duration "$WARMUP_SEC" >/dev/null &
        lg2=$!
        LOADGEN_PIDS=("$lg1" "$lg2")
        wait "$lg1" "$lg2"
        LOADGEN_PIDS=()

        # 4. Contention phase
        echo "Contention phase (${CONTENTION_SEC}s)..."
        $PIN_CMD "$PYTHON" demo_apps/dummy_app.py --role noisy --app app_shop --duration "$CONTENTION_SEC" &
        SHOP_PID=$!
        echo "$SHOP_PID" > "$CGROUP_ROOT/app_shop/cgroup.procs"

        verify_in_cgroup app_shop "$SHOP_PID"
        verify_in_cgroup app_blog "$BLOG_PID"
        verify_in_cgroup app_api "$API_PID"

        "$PYTHON" demo_apps/dummy_app.py --role loadgen --app app_blog --mode "$mode" --phase contention \
            --url "http://127.0.0.1:${BLOG_PORT}/work" --rps "$BLOG_RPS" --duration "$CONTENTION_SEC" \
            --out-csv "$REQUESTS_CSV" --summary-csv "$LATENCY_SUMMARY_CSV" &
        lg1=$!
        "$PYTHON" demo_apps/dummy_app.py --role loadgen --app app_api --mode "$mode" --phase contention \
            --url "http://127.0.0.1:${API_PORT}/work" --rps "$API_RPS" --duration "$CONTENTION_SEC" \
            --out-csv "$REQUESTS_CSV" --summary-csv "$LATENCY_SUMMARY_CSV" &
        lg2=$!
        LOADGEN_PIDS=("$lg1" "$lg2")
        wait "$lg1" "$lg2"
        LOADGEN_PIDS=()

        # Capture live kernel cgroup readings at end of contention BEFORE stopping noisy/daemon
        snapshot_live_cgroup "$LIVE_SNAP_CSV" "$trial" "$mode" "end_contention"

        if kill -0 "$SHOP_PID" 2>/dev/null; then
            wait "$SHOP_PID" 2>/dev/null || true
        fi
        SHOP_PID=""

        # 5. Recovery phase
        echo "Recovery phase (${RECOVERY_SEC}s)..."
        "$PYTHON" demo_apps/dummy_app.py --role loadgen --app app_blog --mode "$mode" --phase recovery \
            --url "http://127.0.0.1:${BLOG_PORT}/work" --rps "$BLOG_RPS" --duration "$RECOVERY_SEC" \
            --out-csv "$REQUESTS_CSV" --summary-csv "$LATENCY_SUMMARY_CSV" &
        lg1=$!
        "$PYTHON" demo_apps/dummy_app.py --role loadgen --app app_api --mode "$mode" --phase recovery \
            --url "http://127.0.0.1:${API_PORT}/work" --rps "$API_RPS" --duration "$RECOVERY_SEC" \
            --out-csv "$REQUESTS_CSV" --summary-csv "$LATENCY_SUMMARY_CSV" &
        lg2=$!
        LOADGEN_PIDS=("$lg1" "$lg2")
        wait "$lg1" "$lg2"
        LOADGEN_PIDS=()

        # Capture live kernel cgroup readings at end of recovery BEFORE daemon SIGTERM cleanup
        snapshot_live_cgroup "$LIVE_SNAP_CSV" "$trial" "$mode" "end_recovery_pre_shutdown"

        # 6. Cleanly stop daemon and demo services for this mode
        kill -TERM "$DAEMON_PID" 2>/dev/null || true
        wait "$DAEMON_PID" 2>/dev/null || true
        DAEMON_PID=""

        kill -TERM "$BLOG_PID" "$API_PID" 2>/dev/null || true
        wait "$BLOG_PID" "$API_PID" 2>/dev/null || true
        BLOG_PID=""
        API_PID=""

        restore_cgroups
    done
done

echo ""
echo "Generating multi-trial summary CSVs and comparison graphs..."
"$PYTHON" tests/plot_results.py --logs-dir "$OUT_DIR" --label "60% Benchmark-Tuned Threshold"

echo "Multi-trial benchmark complete. Outputs saved under $OUT_DIR"
