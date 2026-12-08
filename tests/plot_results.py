"""HostFair Benchmark Aggregation & Plotting Script (Milestone 4).

Supports both single-run directories (e.g. original 70% logs) and multi-trial
directories containing ``trial_1/``, ``trial_2/``, ... (e.g. 60% tuned runs).
Computes per-trial summaries, median and min-max range aggregates across trials,
and Matplotlib comparison charts.
"""

from __future__ import annotations

import argparse
from collections import defaultdict
import csv
from pathlib import Path
import statistics
from typing import Dict, List, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt


MODES = ("default", "static", "adaptive")


def read_cgroup_csv(path: Path) -> Dict[str, List[dict]]:
    """Load per-app rows from a HostFair cgroup CSV file."""
    by_app: Dict[str, List[dict]] = defaultdict(list)
    if not path.exists():
        return by_app
    with path.open("r", encoding="utf-8", newline="") as fh:
        for row in csv.DictReader(fh):
            by_app[row["app"]].append(
                {
                    "timestamp": row["timestamp"],
                    "cpu_pct": float(row["cpu_pct"]),
                    "psi_avg10": float(row["psi_avg10"]),
                    "weight": int(row["weight"]),
                    "cpu_max": row["cpu_max"],
                    "status": row["status"],
                }
            )
    return by_app


def read_latency_csv(path: Path) -> Dict[Tuple[str, str, str], dict]:
    """Load latency summary rows keyed by (mode, app, phase)."""
    rows: Dict[Tuple[str, str, str], dict] = {}
    if not path.exists():
        return rows
    with path.open("r", encoding="utf-8", newline="") as fh:
        for row in csv.DictReader(fh):
            key = (row["mode"], row["app"], row["phase"])
            rows[key] = {
                "requests": int(row["requests"]),
                "errors": int(row["errors"]),
                "throughput_rps": float(row["throughput_rps"]),
                "p50_ms": float(row["p50_ms"]),
                "p95_ms": float(row["p95_ms"]),
            }
    return rows


def build_summary_csv(logs_dir: Path) -> Path:
    """Combine latency and cgroup metrics for a single trial directory."""
    latency = read_latency_csv(logs_dir / "benchmark_latency.csv")
    summary_path = logs_dir / "benchmark_summary.csv"

    summary_rows: List[List[str]] = []
    for mode in MODES:
        cg = read_cgroup_csv(logs_dir / f"benchmark_{mode}_cgroup.csv")
        for app in ("app_shop", "app_blog", "app_api"):
            cg_rows = cg.get(app, [])
            cpu_vals = [r["cpu_pct"] for r in cg_rows[1:]] or [r["cpu_pct"] for r in cg_rows]
            psi_vals = [r["psi_avg10"] for r in cg_rows]
            weights = [r["weight"] for r in cg_rows]
            limits = sorted({r["cpu_max"] for r in cg_rows}) if cg_rows else ["unknown"]

            avg_cpu = sum(cpu_vals) / len(cpu_vals) if cpu_vals else 0.0
            max_cpu = max(cpu_vals) if cpu_vals else 0.0
            avg_psi = sum(psi_vals) / len(psi_vals) if psi_vals else 0.0
            max_psi = max(psi_vals) if psi_vals else 0.0
            min_w = min(weights) if weights else 0
            max_w = max(weights) if weights else 0

            phases = ("contention", "recovery") if app in ("app_blog", "app_api") else ("contention",)
            for phase in phases:
                lat = latency.get((mode, app, phase), {})
                summary_rows.append(
                    [
                        mode,
                        app,
                        phase,
                        str(lat.get("requests", 0)),
                        str(lat.get("errors", 0)),
                        f"{lat.get('throughput_rps', 0.0):.2f}",
                        f"{lat.get('p50_ms', 0.0):.2f}",
                        f"{lat.get('p95_ms', 0.0):.2f}",
                        f"{avg_cpu:.2f}",
                        f"{max_cpu:.2f}",
                        f"{avg_psi:.2f}",
                        f"{max_psi:.2f}",
                        str(min_w),
                        str(max_w),
                        "|".join(limits),
                    ]
                )

    with summary_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(
            [
                "mode",
                "app",
                "phase",
                "requests",
                "errors",
                "throughput_rps",
                "p50_ms",
                "p95_ms",
                "avg_cpu_pct",
                "max_cpu_pct",
                "avg_psi_avg10",
                "max_psi_avg10",
                "min_weight",
                "max_weight",
                "applied_cpu_limits",
            ]
        )
        writer.writerows(summary_rows)
    return summary_path


def _collect_trial_dirs(logs_dir: Path) -> List[Path]:
    trials = sorted(
        (p for p in logs_dir.iterdir() if p.is_dir() and p.name.startswith("trial_")),
        key=lambda p: int(p.name.split("_", 1)[1]) if p.name.split("_", 1)[1].isdigit() else 999,
    )
    return trials


def aggregate_trials(logs_dir: Path, trial_dirs: List[Path]) -> Tuple[Path, Path]:
    """Build per-trial summaries + median/range aggregate CSV across trials."""
    all_trial_csv = logs_dir / "benchmark_trials_all.csv"
    agg_csv = logs_dir / "benchmark_aggregates.csv"

    all_rows: List[List[str]] = []
    grouped: Dict[Tuple[str, str, str], List[dict]] = defaultdict(list)

    for idx, tdir in enumerate(trial_dirs, start=1):
        build_summary_csv(tdir)
        lat = read_latency_csv(tdir / "benchmark_latency.csv")
        for (mode, app, phase), metrics in sorted(lat.items()):
            all_rows.append(
                [
                    str(idx),
                    mode,
                    app,
                    phase,
                    str(metrics["requests"]),
                    str(metrics["errors"]),
                    f"{metrics['throughput_rps']:.2f}",
                    f"{metrics['p50_ms']:.2f}",
                    f"{metrics['p95_ms']:.2f}",
                ]
            )
            grouped[(mode, app, phase)].append(metrics)

    with all_trial_csv.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(
            ["trial", "mode", "app", "phase", "requests", "errors", "throughput_rps", "p50_ms", "p95_ms"]
        )
        writer.writerows(all_rows)

    with agg_csv.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(
            [
                "mode",
                "app",
                "phase",
                "trials",
                "p95_median_ms",
                "p95_min_ms",
                "p95_max_ms",
                "p50_median_ms",
                "throughput_median_rps",
                "throughput_min_rps",
                "throughput_max_rps",
                "errors_total",
            ]
        )
        for mode in MODES:
            for app in ("app_blog", "app_api"):
                for phase in ("contention", "recovery"):
                    items = grouped.get((mode, app, phase), [])
                    if not items:
                        continue
                    p95s = [x["p95_ms"] for x in items]
                    p50s = [x["p50_ms"] for x in items]
                    rpss = [x["throughput_rps"] for x in items]
                    errs = sum(x["errors"] for x in items)
                    writer.writerow(
                        [
                            mode,
                            app,
                            phase,
                            len(items),
                            f"{statistics.median(p95s):.2f}",
                            f"{min(p95s):.2f}",
                            f"{max(p95s):.2f}",
                            f"{statistics.median(p50s):.2f}",
                            f"{statistics.median(rpss):.2f}",
                            f"{min(rpss):.2f}",
                            f"{max(rpss):.2f}",
                            errs,
                        ]
                    )
    return all_trial_csv, agg_csv


def plot_single_run(logs_dir: Path, label: str) -> Tuple[Path, Path]:
    """Generate latency and CPU/PSI charts for a single benchmark directory."""
    latency = read_latency_csv(logs_dir / "benchmark_latency.csv")
    lat_png = logs_dir / "benchmark_latency_comparison.png"
    cpu_png = logs_dir / "benchmark_cpu_psi_comparison.png"

    fig, axes = plt.subplots(1, 3, figsize=(15, 4.8))
    x = list(range(len(MODES)))
    width = 0.35

    for ax, phase, metric_key, title, colors in [
        (axes[0], "contention", "p95_ms", "Contention P95 Latency (ms)", ("#d95f02", "#1b9e77")),
        (axes[1], "contention", "p50_ms", "Contention P50 Latency (ms)", ("#d95f02", "#1b9e77")),
        (axes[2], "recovery", "p95_ms", "Recovery P95 Latency (ms)", ("#7570b3", "#e7298a")),
    ]:
        blog_vals = [latency.get((m, "app_blog", phase), {}).get(metric_key, 0.0) for m in MODES]
        api_vals = [latency.get((m, "app_api", phase), {}).get(metric_key, 0.0) for m in MODES]
        ax.bar([i - width / 2 for i in x], blog_vals, width, label="app_blog", color=colors[0])
        ax.bar([i + width / 2 for i in x], api_vals, width, label="app_api", color=colors[1])
        ax.set_title(title)
        ax.set_xticks(x, [m.title() for m in MODES])
        ax.set_ylabel("Latency (ms)")
        ax.legend()
        ax.grid(axis="y", linestyle="--", alpha=0.4)

    fig.suptitle(f"HostFair Benchmark: Victim Latency ({label})", fontsize=13)
    fig.tight_layout()
    fig.savefig(lat_png, dpi=150)
    plt.close(fig)

    fig, axes = plt.subplots(1, 3, figsize=(15, 4.8))
    width = 0.25
    apps = ("app_shop", "app_blog", "app_api")
    colors = ("#e41a1c", "#377eb8", "#4daf4a")
    cgroup_data = {m: read_cgroup_csv(logs_dir / f"benchmark_{m}_cgroup.csv") for m in MODES}

    for idx, (app, color) in enumerate(zip(apps, colors)):
        avgs = []
        peaks = []
        for m in MODES:
            rows = cgroup_data[m].get(app, [])
            cvals = [r["cpu_pct"] for r in rows[1:]] or [r["cpu_pct"] for r in rows]
            pvals = [r["psi_avg10"] for r in rows]
            avgs.append(sum(cvals) / len(cvals) if cvals else 0.0)
            peaks.append(max(pvals) if pvals else 0.0)
        axes[0].bar([i + (idx - 1) * width for i in x], avgs, width, label=app, color=color)
        axes[1].bar([i + (idx - 1) * width for i in x], peaks, width, label=app, color=color)

    axes[0].set_title("Mean CPU Utilization (%)")
    axes[0].set_xticks(x, [m.title() for m in MODES])
    axes[0].set_ylabel("CPU (%)")
    axes[0].legend()
    axes[0].grid(axis="y", linestyle="--", alpha=0.4)

    axes[1].set_title("Peak CPU PSI some avg10 (%)")
    axes[1].set_xticks(x, [m.title() for m in MODES])
    axes[1].set_ylabel("PSI avg10 (%)")
    axes[1].legend()
    axes[1].grid(axis="y", linestyle="--", alpha=0.4)

    adaptive_cg = cgroup_data["adaptive"]
    for app, color in zip(apps, colors):
        rows = adaptive_cg.get(app, [])
        cycles = [i * 2 for i in range(len(rows))]
        cpus = [r["cpu_pct"] for r in rows]
        axes[2].plot(cycles, cpus, marker="o", markersize=3, label=app, color=color)
    axes[2].set_title("Adaptive Mode CPU% Timeline")
    axes[2].set_xlabel("Elapsed Time (s)")
    axes[2].set_ylabel("CPU (%)")
    axes[2].legend()
    axes[2].grid(True, linestyle="--", alpha=0.4)

    fig.suptitle(f"HostFair Benchmark: CPU Utilization & PSI ({label})", fontsize=13)
    fig.tight_layout()
    fig.savefig(cpu_png, dpi=150)
    plt.close(fig)
    return lat_png, cpu_png


def plot_multi_trial(logs_dir: Path, trial_dirs: List[Path], agg_csv: Path, label: str) -> Tuple[Path, Path]:
    """Generate multi-trial median + min/max range latency chart & adaptive timeline."""
    lat_png = logs_dir / "benchmark_latency_comparison.png"
    cpu_png = logs_dir / "benchmark_cpu_psi_comparison.png"

    agg: Dict[Tuple[str, str, str], dict] = {}
    with agg_csv.open("r", encoding="utf-8", newline="") as fh:
        for row in csv.DictReader(fh):
            agg[(row["mode"], row["app"], row["phase"])] = {
                "p95_med": float(row["p95_median_ms"]),
                "p95_min": float(row["p95_min_ms"]),
                "p95_max": float(row["p95_max_ms"]),
                "p50_med": float(row["p50_median_ms"]),
                "rps_med": float(row["throughput_median_rps"]),
            }

    fig, axes = plt.subplots(1, 3, figsize=(15, 4.8))
    x = list(range(len(MODES)))
    width = 0.35

    for ax, phase, title, colors in [
        (axes[0], "contention", "Contention P95 Median & Range (ms)", ("#d95f02", "#1b9e77")),
        (axes[1], "recovery", "Recovery P95 Median & Range (ms)", ("#7570b3", "#e7298a")),
    ]:
        for offset, app, color in [(-width / 2, "app_blog", colors[0]), (width / 2, "app_api", colors[1])]:
            meds = [agg[(m, app, phase)]["p95_med"] for m in MODES]
            yerr_lo = [agg[(m, app, phase)]["p95_med"] - agg[(m, app, phase)]["p95_min"] for m in MODES]
            yerr_hi = [agg[(m, app, phase)]["p95_max"] - agg[(m, app, phase)]["p95_med"] for m in MODES]
            ax.bar(
                [i + offset for i in x],
                meds,
                width,
                yerr=[yerr_lo, yerr_hi],
                capsize=4,
                label=app,
                color=color,
            )
        ax.set_title(title)
        ax.set_xticks(x, [m.title() for m in MODES])
        ax.set_ylabel("Latency (ms)")
        ax.legend()
        ax.grid(axis="y", linestyle="--", alpha=0.4)

    # Panel 3: Contention throughput median
    for offset, app, color in [(-width / 2, "app_blog", "#377eb8"), (width / 2, "app_api", "#4daf4a")]:
        rpss = [agg[(m, app, "contention")]["rps_med"] for m in MODES]
        axes[2].bar([i + offset for i in x], rpss, width, label=app, color=color)
    axes[2].set_title("Contention Throughput Median (req/s)")
    axes[2].set_xticks(x, [m.title() for m in MODES])
    axes[2].set_ylabel("Requests / sec")
    axes[2].legend()
    axes[2].grid(axis="y", linestyle="--", alpha=0.4)

    fig.suptitle(f"HostFair Multi-Trial ({len(trial_dirs)}x) Latency & Throughput ({label})", fontsize=13)
    fig.tight_layout()
    fig.savefig(lat_png, dpi=150)
    plt.close(fig)

    # CPU/PSI + adaptive weight timeline from Trial 1 representative run + multi-trial means
    t1 = trial_dirs[0]
    cgroup_data = {m: read_cgroup_csv(t1 / f"benchmark_{m}_cgroup.csv") for m in MODES}
    fig, axes = plt.subplots(1, 3, figsize=(15, 4.8))
    apps = ("app_shop", "app_blog", "app_api")
    colors = ("#e41a1c", "#377eb8", "#4daf4a")

    for app, color in zip(apps, colors):
        rows = cgroup_data["adaptive"].get(app, [])
        t_sec = [i * 2 for i in range(len(rows))]
        axes[0].plot(t_sec, [r["cpu_pct"] for r in rows], marker="o", markersize=3, label=app, color=color)
        axes[1].plot(t_sec, [r["psi_avg10"] for r in rows], marker="o", markersize=3, label=app, color=color)
        axes[2].plot(t_sec, [r["weight"] for r in rows], marker="s", markersize=3, label=app, color=color)

    axes[0].set_title("Trial 1 Adaptive CPU% Timeline")
    axes[0].set_xlabel("Elapsed Time (s)")
    axes[0].set_ylabel("CPU (%)")
    axes[0].legend()
    axes[0].grid(True, linestyle="--", alpha=0.4)

    axes[1].set_title("Trial 1 Adaptive PSI avg10 Timeline")
    axes[1].set_xlabel("Elapsed Time (s)")
    axes[1].set_ylabel("PSI some avg10 (%)")
    axes[1].legend()
    axes[1].grid(True, linestyle="--", alpha=0.4)

    axes[2].set_title("Trial 1 Adaptive cpu.weight Timeline")
    axes[2].set_xlabel("Elapsed Time (s)")
    axes[2].set_ylabel("cpu.weight")
    axes[2].legend()
    axes[2].grid(True, linestyle="--", alpha=0.4)

    fig.suptitle(f"HostFair Adaptive Control Dynamics ({label})", fontsize=13)
    fig.tight_layout()
    fig.savefig(cpu_png, dpi=150)
    plt.close(fig)
    return lat_png, cpu_png


def print_csv(path: Path) -> None:
    print(f"\nSummary CSV ({path}):")
    with path.open("r", encoding="utf-8", newline="") as fh:
        for row in csv.reader(fh):
            print("  " + ", ".join(row))


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Plot HostFair benchmark comparisons")
    parser.add_argument(
        "--logs-dir",
        type=Path,
        default=Path(__file__).resolve().parents[1] / "logs",
        help="Directory containing benchmark CSV files or trial_* subdirectories",
    )
    parser.add_argument(
        "--label",
        default="Default vs Static vs Adaptive",
        help="Chart subtitle label (e.g. '60%% Benchmark-Tuned Threshold')",
    )
    args = parser.parse_args(argv)

    trial_dirs = _collect_trial_dirs(args.logs_dir)
    if trial_dirs:
        all_csv, agg_csv = aggregate_trials(args.logs_dir, trial_dirs)
        lat_png, cpu_png = plot_multi_trial(args.logs_dir, trial_dirs, agg_csv, args.label)
        print_csv(agg_csv)
        print(f"\nPer-trial CSV: {all_csv}")
    else:
        summary_csv = build_summary_csv(args.logs_dir)
        lat_png, cpu_png = plot_single_run(args.logs_dir, args.label)
        print_csv(summary_csv)

    print(f"Generated graphs:\n  - {lat_png}\n  - {cpu_png}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
