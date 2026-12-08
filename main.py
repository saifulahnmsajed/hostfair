"""HostFair Daemon Entry Point.

Runs the 2-second adaptive cgroups v2 + PSI control loop, logs per-app metrics
to CSV, renders the live Rich CLI dashboard, and restores baseline cgroup
weights and uncapped ``cpu.max`` cleanly on SIGINT or SIGTERM.
"""

from __future__ import annotations

import argparse
from contextlib import nullcontext
import csv
from datetime import datetime
from pathlib import Path
import signal
import sys
import threading
import time
from typing import Any, Dict, Optional

import yaml

from core.allocator import AllocatorConfig, AllocationPlan, CpuAllocator
from core.cgroup_ctrl import CgroupController
from core.detector import ContentionDetector, DetectorConfig
from core.monitor import AppMetric, CgroupMonitor
from ui.cli_dashboard import DashboardUI


PROJECT_ROOT = Path(__file__).resolve().parent
CSV_HEADER = [
    "timestamp",
    "app",
    "cpu_pct",
    "psi_avg10",
    "weight",
    "cpu_max",
    "status",
]


def load_config(config_path: Path) -> Dict[str, Any]:
    """Load YAML configuration from ``config_path``."""
    with config_path.open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh)
    if not isinstance(data, dict):
        raise ValueError(f"Invalid config format in {config_path}")
    return data


def resolve_metrics_path(cfg: Dict[str, Any]) -> Path:
    """Resolve metrics CSV path relative to project root and ensure directory exists."""
    raw_path = Path(cfg.get("logging", {}).get("metrics_file", "logs/metrics.csv"))
    metrics_path = raw_path if raw_path.is_absolute() else (PROJECT_ROOT / raw_path)
    metrics_path.parent.mkdir(parents=True, exist_ok=True)
    return metrics_path


def open_csv_logger(metrics_path: Path):
    """Open CSV metrics file in append mode, writing header if new/empty."""
    needs_header = not metrics_path.exists() or metrics_path.stat().st_size == 0
    fh = metrics_path.open("a", encoding="utf-8", newline="")
    writer = csv.writer(fh)
    if needs_header:
        writer.writerow(CSV_HEADER)
        fh.flush()
    return fh, writer


def write_metrics_rows(
    fh,
    writer,
    timestamp_iso: str,
    metrics: Dict[str, AppMetric],
    plan: AllocationPlan,
) -> None:
    """Append one CSV row per monitored app for the current cycle."""
    for app, alloc in plan.allocations.items():
        metric = metrics.get(app)
        cpu_pct = f"{metric.cpu_pct:.2f}" if (metric and metric.valid) else "0.00"
        psi_avg10 = f"{metric.psi_avg10:.2f}" if (metric and metric.valid) else "0.00"
        writer.writerow(
            [
                timestamp_iso,
                app,
                cpu_pct,
                psi_avg10,
                alloc.weight,
                alloc.cpu_max,
                alloc.status,
            ]
        )
    fh.flush()


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    """Parse CLI arguments for the HostFair daemon."""
    parser = argparse.ArgumentParser(
        description="HostFair — Adaptive Linux CPU Resource Management Daemon"
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=PROJECT_ROOT / "config.yaml",
        help="Path to HostFair YAML config (default: config.yaml)",
    )
    parser.add_argument(
        "--mode",
        choices=["default", "static", "adaptive"],
        default=None,
        help="Control mode override (default: value in config.yaml)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run with synthetic metrics and skip all /sys/fs/cgroup writes",
    )
    parser.add_argument(
        "--max-cycles",
        type=int,
        default=None,
        help="Optional cycle limit (for automated smoke tests/demos)",
    )
    parser.add_argument(
        "--metrics-file",
        type=Path,
        default=None,
        help="Optional override path for metrics CSV output",
    )
    parser.add_argument(
        "--no-ui",
        action="store_true",
        help="Disable Rich terminal dashboard rendering (useful for benchmarks)",
    )
    return parser.parse_args(argv)


def run_daemon(args: argparse.Namespace) -> int:
    """Execute the HostFair control loop until SIGINT/SIGTERM or max_cycles."""
    cfg = load_config(args.config)
    mode = args.mode or cfg.get("mode", "adaptive")
    interval_seconds = float(cfg.get("interval_seconds", 2))
    cgroup_root = cfg.get("cgroup_root", "/sys/fs/cgroup/hostfair.slice")

    apps_cfg = cfg["apps"]
    apps = list(apps_cfg.keys())
    base_weights = {app: int(info["base_weight"]) for app, info in apps_cfg.items()}

    thresh = cfg["thresholds"]
    ctrl_cfg = cfg["controls"]

    monitor = CgroupMonitor(
        cgroup_root=cgroup_root,
        apps=apps,
        dry_run=args.dry_run,
    )
    detector = ContentionDetector(
        DetectorConfig(
            psi_normal_max=float(thresh["psi_normal_max"]),
            psi_contention_min=float(thresh["psi_contention_min"]),
            cpu_noisy_min=float(thresh["cpu_noisy_min"]),
            psi_cooldown_max=float(thresh["psi_cooldown_max"]),
        )
    )
    allocator = CpuAllocator(
        base_weights=base_weights,
        mode=mode,
        config=AllocatorConfig(
            weight_min=int(ctrl_cfg["weight_min"]),
            weight_max=int(ctrl_cfg["weight_max"]),
            weight_step=int(ctrl_cfg["weight_step"]),
            noisy_cpu_max=str(ctrl_cfg["noisy_cpu_max"]),
            static_cpu_max=str(ctrl_cfg["static_cpu_max"]),
            default_cpu_max=str(ctrl_cfg["default_cpu_max"]),
            cooldown_cycles_required=int(thresh["cooldown_cycles_required"]),
        ),
    )
    controller = CgroupController(cgroup_root=cgroup_root, dry_run=args.dry_run)

    if not args.dry_run:
        controller.ensure_hierarchy(apps)
        initial_plan = allocator.reset_plan()
        controller.apply_allocations(initial_plan.allocations)

    metrics_path = (
        args.metrics_file.resolve()
        if args.metrics_file is not None
        else resolve_metrics_path(cfg)
    )
    metrics_path.parent.mkdir(parents=True, exist_ok=True)
    csv_fh, csv_writer = open_csv_logger(metrics_path)

    stop_event = threading.Event()
    shutdown_reason: Dict[str, Optional[str]] = {"signal": None}

    def _handle_signal(signum: int, _frame: Any) -> None:
        try:
            sig_name = signal.Signals(signum).name
        except ValueError:
            sig_name = str(signum)
        shutdown_reason["signal"] = sig_name
        stop_event.set()

    prev_sigint = signal.signal(signal.SIGINT, _handle_signal)
    prev_sigterm = signal.signal(signal.SIGTERM, _handle_signal)

    ui = DashboardUI(
        mode=mode,
        dry_run=args.dry_run,
        interval_seconds=interval_seconds,
        cooldown_required=int(thresh["cooldown_cycles_required"]),
    )
    ui.add_event(
        f"Daemon started (mode={mode}, dry_run={args.dry_run}, csv={metrics_path.name})",
        style="green",
    )

    last_plan: Optional[AllocationPlan] = None
    cycle = 0

    try:
        ui_ctx = nullcontext() if args.no_ui else ui
        with ui_ctx:
            while not stop_event.is_set():
                cycle_start = time.monotonic()
                cycle += 1

                throttled_apps = (
                    [
                        app
                        for app, alloc in last_plan.allocations.items()
                        if alloc.status == "THROTTLED"
                    ]
                    if last_plan is not None
                    else []
                )
                metrics = monitor.sample_all(throttled_apps=throttled_apps)
                detection = detector.analyze(metrics)
                plan = allocator.allocate(detection)
                last_plan = plan

                if not args.dry_run:
                    controller.apply_allocations(plan.allocations)

                ts_iso = datetime.now().isoformat(timespec="seconds")
                write_metrics_rows(csv_fh, csv_writer, ts_iso, metrics, plan)

                if not detection.all_valid:
                    ui.add_event(detection.reason, style="yellow")
                if plan.event:
                    event_style = (
                        "red"
                        if plan.system_state == "CONTENTION"
                        else "yellow"
                        if plan.system_state in ("COOLDOWN_WAIT", "RECOVERING")
                        else "green"
                    )
                    ui.add_event(plan.event, style=event_style)

                if not args.no_ui:
                    ui.update(cycle=cycle, metrics=metrics, plan=plan)
                else:
                    psi_summary = " ".join(
                        f"{app}={metrics[app].psi_avg10:.2f}%"
                        for app in plan.allocations
                        if app in metrics and metrics[app].valid
                    )
                    ev = f" | {plan.event}" if plan.event else ""
                    print(
                        f"[{ts_iso}] cycle={cycle} state={plan.system_state} "
                        f"cooldown={plan.cooldown_cycles}/{thresh['cooldown_cycles_required']} "
                        f"psi=({psi_summary}){ev}",
                        flush=True,
                    )

                if args.max_cycles is not None and cycle >= args.max_cycles:
                    break

                elapsed = time.monotonic() - cycle_start
                remaining = max(0.0, interval_seconds - elapsed)
                if stop_event.wait(timeout=remaining):
                    break
    finally:
        signal.signal(signal.SIGINT, prev_sigint)
        signal.signal(signal.SIGTERM, prev_sigterm)

        reset_plan = allocator.reset_plan()
        if not args.dry_run:
            controller.restore_defaults(
                base_weights=base_weights,
                default_cpu_max=str(ctrl_cfg["default_cpu_max"]),
            )

        sig_note = (
            f"signal {shutdown_reason['signal']}"
            if shutdown_reason["signal"]
            else "completed"
        )
        ui.console.print(
            f"\n[bold green]HostFair shutdown ({sig_note}):[/bold green] "
            f"{reset_plan.event} (dry_run={args.dry_run})."
        )
        csv_fh.close()

    return 0


def main(argv: Optional[list[str]] = None) -> int:
    args = parse_args(argv)
    return run_daemon(args)


if __name__ == "__main__":
    sys.exit(main())
