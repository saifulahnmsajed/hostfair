# HostFair — Adaptive Linux CPU Resource Management System

**Course:** Operating Systems (CSE-3631, IIUC)  
**Scope:** User-space Linux daemon in Python 3 using **cgroups v2** and **PSI (Pressure Stall Information)** to mitigate the **Noisy Neighbor Problem** without wasting idle CPU.

---

## 1. Project Goal

On a shared Linux server running multiple services (`app_shop`, `app_blog`, `app_api`), a CPU-intensive "noisy neighbor" (`app_shop`) can cause high scheduling delays and tail latency for co-located latency-sensitive services (`app_blog`, `app_api`).

Static hard CPU caps (such as `cpu.max = 33000 100000`) throttle applications even when the rest of the host is idle. **HostFair** solves this dynamically from user space by monitoring real-time CPU usage and CPU contention pressure via cgroups v2, throttling only active noisy neighbors during contention, and restoring baseline weights and uncapped CPU bandwidth once contention subsides.

---

## 2. How the Daemon Works

HostFair manages applications under `/sys/fs/cgroup/hostfair.slice/` (`+cpu` enabled):

- `app_shop` (base `cpu.weight`: `100`)
- `app_blog` (base `cpu.weight`: `100`)
- `app_api` (base `cpu.weight`: `200`)

### Architecture
- `core/monitor.py` — Reads `cpu.stat` (`usage_usec` delta over monotonic elapsed time) and `cpu.pressure` (`some avg10`), using the first sample as a baseline. Includes deterministic synthetic metrics for `--dry-run`.
- `core/detector.py` — Pure-Python contention classifier (no filesystem access) using configured CPU and PSI thresholds.
- `core/allocator.py` — Pure-Python state machine (no filesystem access) computing target `cpu.weight` and `cpu.max` settings with bounded steps and a 3-cycle cooldown.
- `core/cgroup_ctrl.py` — Creates/verifies `hostfair.slice`, enables `+cpu`, writes `cpu.weight` and `cpu.max`, and restores baseline settings on exit.
- `ui/cli_dashboard.py` — Live `rich` terminal table (`App`, `CPU%`, `PSI`, `Weight`, `cpu.max`, `Status`) and `Events Log`.
- `main.py` — Runs the 2-second loop (`--mode default|static|adaptive`, `--dry-run`, `--config`, `--metrics-file`, `--no-ui`), logs CSV rows to `logs/metrics.csv`, and restores baseline weights and `cpu.max = max` on `SIGINT`/`SIGTERM`.

### 2-Second Control Loop Rules
1. **Normal State (`all P_i < 10%`):** Keep `cpu.max = max` and baseline weights so idle CPU is never wasted.
2. **Contention Detected (`any P_victim > 15%` AND another non-victim app `U_noisy > cpu_noisy_min`):**
   - Main config (`config.yaml`): `cpu_noisy_min = 70.0%`
   - Benchmark-tuned config (`config.benchmark.yaml`): `cpu_noisy_min = 60.0%`
   - **Throttle noisy app(s):** `cpu.weight = max(20, weight - 25)` and `cpu.max = "60000 100000"` (60% cap).
   - **Boost victim app(s):** `cpu.weight = min(500, weight + 25)`.
3. **Cooldown Recovery (`all P_i < 5%` for 3 consecutive cycles / 6 seconds):**
   - Reset `cpu.max` to `"max"` and step each app's `cpu.weight` toward its base weight by `25` per cycle until baseline is restored.

---

## 3. Ubuntu 24.04 / WSL2 Setup

Verify kernel support for cgroups v2 and PSI inside Ubuntu:

```bash
stat -fc %T /sys/fs/cgroup        # Expected: cgroup2fs
cat /sys/fs/cgroup/cgroup.controllers  # Must include: cpu
cat /proc/pressure/cpu             # Must show: some avg10=...
```

Install `python3-venv` (if missing) and create the project virtual environment:

```bash
cd /mnt/c/Users/Infinity/.gemini/antigravity/scratch/hostfair
sudo apt update && sudo apt install -y python3.12-venv
python3 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -r requirements.txt
```

---

## 4. Exact Commands

### Unit Tests (No root or live cgroups required)
```bash
.venv/bin/python -m pytest -q
```

### Safe Dry-Run Demo (Synthetic workload, no cgroup writes)
```bash
.venv/bin/python main.py --mode adaptive --dry-run
```
Press `Ctrl+C` (`SIGINT`) to verify clean restoration message and `logs/metrics.csv` output.

### Multi-Trial Benchmark (`default` vs `static` vs `adaptive`, 60% tuned config)
Requires `sudo` to create `/sys/fs/cgroup/hostfair.slice`, assign isolated demo PIDs (`taskset -c 0`) to `cgroup.procs`, and tune `cpu.weight`/`cpu.max`:
```bash
sudo bash tests/run_benchmark.sh
```
Regenerate charts from existing benchmark CSVs without rerunning:
```bash
.venv/bin/python tests/plot_results.py --logs-dir logs/tuned_60 --label "60% Benchmark-Tuned Threshold"
```

### Live Activation & Recovery Demo (`v3`)
```bash
sudo bash tests/verify_recovery_v3.sh
```

---

## 5. Benchmark Results (`logs/tuned_60/`, 60% Benchmark-Tuned Threshold)

Three repeated trials comparing `default`, `static` (`33000 100000`), and `adaptive` (`config.benchmark.yaml`, `cpu_noisy_min: 60.0`) on a pinned CPU core (`taskset -c 0`) with identical request rates (`app_blog` @ 20 RPS, `app_api` @ 10 RPS), `6s` warm-up, `24s` contention, and `12s` recovery (`logs/tuned_60/benchmark_aggregates.csv`):

| Mode | App | Phase | P95 Median (ms) | P95 Range (ms) | Throughput Median (rps) | Request Errors |
|---|---|---|---:|---:|---:|---:|
| `default` | `app_blog` | contention | 31.79 | 29.56–33.35 | 20.02 | 0 |
| `static` | `app_blog` | contention | 40.28 | 36.42–43.51 | 20.03 | 0 |
| `adaptive` | `app_blog` | contention | 28.81 | 27.21–33.16 | 20.02 | 0 |
| `default` | `app_api` | contention | 20.70 | 17.40–20.77 | 10.03 | 0 |
| `static` | `app_api` | contention | 24.67 | 22.35–34.33 | 10.03 | 0 |
| `adaptive` | `app_api` | contention | 19.42 | 18.24–19.66 | 10.03 | 0 |
| `default` | `app_blog` | recovery | 26.47 | 26.25–26.82 | 20.06 | 0 |
| `static` | `app_blog` | recovery | 27.91 | 27.88–38.11 | 20.06 | 0 |
| `adaptive` | `app_blog` | recovery | 26.56 | 26.47–27.45 | 20.06 | 0 |
| `default` | `app_api` | recovery | 20.77 | 20.65–21.25 | 10.07 | 0 |
| `static` | `app_api` | recovery | 22.02 | 21.63–32.63 | 10.07 | 0 |
| `adaptive` | `app_api` | recovery | 20.40 | 19.89–21.14 | 10.07 | 0 |

**Important Interpretation Notes:**
- **Activation rate:** Adaptive throttling activated in **only 1 of the 3 benchmark trials (`Trial 1`)**. In Trials 2 and 3, `app_shop`'s own `some avg10` PSI also rose above `15%`, so `detector.py` excluded `app_shop` as a victim rather than flagging it as noisy.
- **Attribution:** Because `adaptive` throttled only in Trial 1 and remained uncapped (like `default`) in Trials 2 and 3, **the latency difference between `adaptive` and `default` cannot be attributed to throttling alone**—run-to-run CFS scheduling variance also contributes alongside Trial 1's throttling. What the benchmark clearly demonstrates is that `adaptive` avoids the severe tail-latency regression caused by `static` (`33%` hard cap) during both contention and recovery.
- Charts: `logs/tuned_60/benchmark_latency_comparison.png` and `logs/tuned_60/benchmark_cpu_psi_comparison.png`. (Original 70% baseline outputs remain preserved directly under `logs/`.)

---

## 6. Live Activation & Recovery Verification (`logs/recovery_verify_v3/`)

Using `tests/verify_recovery_v3.sh` (overlapping bursts on `app_blog` during the pilot window followed by a lighter recovery workload after `app_shop` stops), direct kernel reads in `logs/recovery_verify_v3/live_cgroup_trace.csv` confirmed the full lifecycle while the daemon remained running:

1. **Baseline (`22:41:35–22:41:45`, `elapsed=8–18s`):**
   - `app_shop`: `cpu.weight = 100`, `cpu.max = max 100000`
   - `app_blog`: `cpu.weight = 100`, `cpu.max = max 100000`
   - `app_api`: `cpu.weight = 200`, `cpu.max = max 100000`
2. **Throttling Activated (`22:41:45–22:41:49`, `elapsed=20–22s`):**
   - At `22:41:45` (`cycle=10`), `app_shop` CPU was `85.42%` (`PSI 9.80%`) and `app_blog` PSI reached `15.66%`.
   - `app_shop` was throttled to `cpu.weight = 75 → 50` and `cpu.max = 60000 100000`; `app_blog` was boosted to `cpu.weight = 125 → 150`.
3. **Cooldown & Full Recovery Before `SIGTERM` (`~22–23 seconds` after `app_shop` stopped around `22:41:49–50`):**
   - `22:42:05` (`cycle=20`): `Cooldown 1/3 (all PSI < 5%)`
   - `22:42:07` (`cycle=21`): `Cooldown 2/3 (all PSI < 5%)`
   - `22:42:09` (`cycle=22`, `elapsed=43s`): `Cooldown 3/3` satisfied (`RECOVERING`) — `cpu.max` restored to `max 100000`, weights stepped to `app_shop = 75`, `app_blog = 125`.
   - `22:42:11–12` (`cycle=23`, `elapsed=45s`, `pre_shutdown` before `SIGTERM`): All cgroups fully restored to baseline (`app_shop = 100`, `app_blog = 100`, `app_api = 200`, all `cpu.max = max 100000`).

> **Note:** The `v3` run produced **no HTTP latency/request CSV** because terminating `loadgen` early on phase switches skipped `loadgen`'s end-of-run CSV flush in that run (and caused `BrokenPipeError` on in-flight server responses).

---

## 7. 3-Minute Demo Walkthrough (OS Defense / Viva)

1. **0:00–0:45 — Architecture & Unit Tests:**
   - Briefly explain `monitor.py` → `detector.py` (pure Python) → `allocator.py` (pure Python, 3-cycle cooldown) → `cgroup_ctrl.py`.
   - Run `.venv/bin/python -m pytest -q` to show all tests passing without `sudo`.
2. **0:45–1:45 — Live Dry-Run Dashboard:**
   - Run `.venv/bin/python main.py --mode adaptive --dry-run`.
   - Point out the `rich` table (`CPU%`, `PSI`, `Weight`, `cpu.max`, `Status`) and `Events Log` cycling through `NORMAL` → `CONTENTION` (`60000 100000`, weight `75`) → `Cooldown 1/3..2/3` → `Recovery complete`, then press `Ctrl+C` to show graceful baseline restoration.
3. **1:45–2:30 — Real Cgroup Results & Live Trace:**
   - Show `logs/tuned_60/benchmark_latency_comparison.png` and `logs/tuned_60/benchmark_cpu_psi_comparison.png` (static 33% cap latency penalty vs. adaptive).
   - Open `logs/recovery_verify_v3/live_cgroup_trace.csv` to highlight live kernel reads of `cpu.max` (`max 100000` → `60000 100000` → `max 100000`) and `cpu.weight` (`100` → `50` → `75` → `100`) before `SIGTERM`.
4. **2:30–3:00 — Key Takeaways:**
   - Emphasize why PSI + CPU% avoids static cap waste, why `3-cycle` cooldown prevents oscillation, and the observed threshold/self-PSI trade-off from `tuned_60` vs `v3`.
