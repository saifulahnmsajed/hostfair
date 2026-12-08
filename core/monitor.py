"""HostFair CPU & PSI Monitoring Module.

Reads per-application Linux cgroups v2 ``cpu.stat`` and ``cpu.pressure`` files,
calculates per-app CPU utilization from monotonic time and ``usage_usec`` deltas,
and supports a deterministic ``--dry-run`` simulation mode for safe demos.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
from pathlib import Path
import time
from typing import Callable, Dict, Iterable, Optional, Tuple


@dataclass(frozen=True)
class AppMetric:
    """Snapshot of CPU usage and pressure metrics for a single app cgroup."""

    app: str
    cpu_pct: float
    psi_avg10: float
    usage_usec: Optional[int]
    timestamp: float
    is_baseline: bool = False
    valid: bool = True
    error: Optional[str] = None


def parse_cpu_stat(content: str) -> int:
    """Parse ``usage_usec`` from cgroup v2 ``cpu.stat`` text.

    Args:
        content: Raw contents of ``cpu.stat``.

    Returns:
        Cumulative CPU usage in microseconds.

    Raises:
        ValueError: If ``usage_usec`` is missing, malformed, or negative.
    """
    for line in content.splitlines():
        parts = line.strip().split()
        if len(parts) == 2 and parts[0] == "usage_usec":
            try:
                value = int(parts[1])
            except ValueError as exc:
                raise ValueError(f"Invalid usage_usec value: {parts[1]!r}") from exc
            if value < 0:
                raise ValueError(f"Negative usage_usec value: {value}")
            return value
    raise ValueError("Missing 'usage_usec' field in cpu.stat")


def parse_cpu_pressure(content: str) -> float:
    """Parse ``some avg10`` percentage from cgroup v2 ``cpu.pressure`` text.

    Example line::
        some avg10=12.34 avg60=5.67 avg300=1.23 total=987654

    Args:
        content: Raw contents of ``cpu.pressure``.

    Returns:
        The ``some avg10`` pressure stall percentage (0.0 to 100.0+).

    Raises:
        ValueError: If the ``some`` line or ``avg10`` value is missing/invalid.
    """
    for line in content.splitlines():
        tokens = line.strip().split()
        if not tokens or tokens[0] != "some":
            continue
        for token in tokens[1:]:
            if token.startswith("avg10="):
                raw_val = token.split("=", 1)[1]
                try:
                    value = float(raw_val)
                except ValueError as exc:
                    raise ValueError(f"Invalid PSI avg10 value: {raw_val!r}") from exc
                if not math.isfinite(value) or value < 0.0:
                    raise ValueError(f"Out-of-range PSI avg10 value: {value}")
                return value
    raise ValueError("Missing 'some avg10=...' field in cpu.pressure")


def compute_cpu_percent(
    prev_usage_usec: int,
    curr_usage_usec: int,
    prev_timestamp: float,
    curr_timestamp: float,
) -> float:
    """Compute single-core-equivalent CPU usage percentage between two samples.

    In Linux cgroups v2, ``cpu.max`` quota is expressed relative to a 100ms
    period on one CPU (e.g. ``60000 100000`` = 60% of 1 CPU). Using the same
    scale keeps ``cpu_pct`` directly comparable to ``cpu.max`` thresholds.

    Args:
        prev_usage_usec: Previous ``usage_usec`` reading.
        curr_usage_usec: Current ``usage_usec`` reading.
        prev_timestamp: Previous monotonic timestamp in seconds.
        curr_timestamp: Current monotonic timestamp in seconds.

    Returns:
        CPU utilization percentage over the interval.

    Raises:
        ValueError: If elapsed time is non-positive or usage counter went backward.
    """
    elapsed_sec = curr_timestamp - prev_timestamp
    if not math.isfinite(elapsed_sec) or elapsed_sec <= 0.0:
        raise ValueError(f"Non-positive elapsed time: {elapsed_sec}")
    delta_usec = curr_usage_usec - prev_usage_usec
    if delta_usec < 0:
        raise ValueError(
            f"CPU usage counter regressed: {curr_usage_usec} < {prev_usage_usec}"
        )
    return (delta_usec / (elapsed_sec * 1_000_000.0)) * 100.0


class CgroupMonitor:
    """Samples ``cpu.stat`` and ``cpu.pressure`` for configured application cgroups."""

    def __init__(
        self,
        cgroup_root: Path | str,
        apps: Iterable[str],
        clock: Callable[[], float] = time.monotonic,
        dry_run: bool = False,
    ) -> None:
        self.cgroup_root = Path(cgroup_root)
        self.apps = list(apps)
        self._clock = clock
        self.dry_run = dry_run
        self._previous: Dict[str, Tuple[int, float]] = {}
        self._dry_run_tick = 0

    def reset(self) -> None:
        """Clear stored baseline samples and dry-run tick counter."""
        self._previous.clear()
        self._dry_run_tick = 0

    def _read_app_raw(self, app: str) -> Tuple[int, float]:
        """Read and parse ``cpu.stat`` and ``cpu.pressure`` for one app."""
        app_dir = self.cgroup_root / app
        stat_path = app_dir / "cpu.stat"
        pressure_path = app_dir / "cpu.pressure"

        stat_text = stat_path.read_text(encoding="utf-8")
        pressure_text = pressure_path.read_text(encoding="utf-8")

        usage_usec = parse_cpu_stat(stat_text)
        psi_avg10 = parse_cpu_pressure(pressure_text)
        return usage_usec, psi_avg10

    def sample_app(self, app: str, now: Optional[float] = None) -> AppMetric:
        """Collect a single metric snapshot for ``app``.

        The first valid sample for an app establishes its baseline and reports
        ``cpu_pct = 0.0`` with ``is_baseline = True``.
        """
        timestamp = self._clock() if now is None else now
        try:
            usage_usec, psi_avg10 = self._read_app_raw(app)
        except (OSError, ValueError) as exc:
            return AppMetric(
                app=app,
                cpu_pct=0.0,
                psi_avg10=0.0,
                usage_usec=None,
                timestamp=timestamp,
                is_baseline=app not in self._previous,
                valid=False,
                error=str(exc),
            )

        prev = self._previous.get(app)
        if prev is None:
            self._previous[app] = (usage_usec, timestamp)
            return AppMetric(
                app=app,
                cpu_pct=0.0,
                psi_avg10=psi_avg10,
                usage_usec=usage_usec,
                timestamp=timestamp,
                is_baseline=True,
                valid=True,
            )

        prev_usage, prev_ts = prev
        try:
            cpu_pct = compute_cpu_percent(prev_usage, usage_usec, prev_ts, timestamp)
        except ValueError as exc:
            # Update baseline if counter reset so the next cycle can recover cleanly.
            self._previous[app] = (usage_usec, timestamp)
            return AppMetric(
                app=app,
                cpu_pct=0.0,
                psi_avg10=psi_avg10,
                usage_usec=usage_usec,
                timestamp=timestamp,
                is_baseline=True,
                valid=False,
                error=str(exc),
            )

        self._previous[app] = (usage_usec, timestamp)
        return AppMetric(
            app=app,
            cpu_pct=cpu_pct,
            psi_avg10=psi_avg10,
            usage_usec=usage_usec,
            timestamp=timestamp,
            is_baseline=False,
            valid=True,
        )

    def sample_all(
        self,
        now: Optional[float] = None,
        throttled_apps: Optional[Iterable[str]] = None,
    ) -> Dict[str, AppMetric]:
        """Collect metrics for all configured apps.

        In ``dry_run`` mode, returns a deterministic synthetic workload trace
        demonstrating normal operation, noisy-neighbor contention, throttling,
        and 3-cycle cooldown recovery.
        """
        if self.dry_run:
            return self._sample_dry_run(now=now, throttled_apps=set(throttled_apps or ()))
        timestamp = self._clock() if now is None else now
        return {app: self.sample_app(app, now=timestamp) for app in self.apps}

    def _sample_dry_run(
        self, now: Optional[float], throttled_apps: set[str]
    ) -> Dict[str, AppMetric]:
        """Generate simulated noisy-neighbor metrics for safe --dry-run demos."""
        timestamp = self._clock() if now is None else now
        tick = self._dry_run_tick
        self._dry_run_tick += 1

        # Cycle 0: baseline; Cycles 1-2: normal; Cycles 3-6: noisy contention;
        # Cycles 7-11: throttled recovery & 3-cycle cooldown.
        phase = tick % 14
        is_baseline = tick == 0

        metrics: Dict[str, AppMetric] = {}
        for idx, app in enumerate(self.apps):
            if is_baseline:
                cpu_pct, psi = 0.0, 0.8
            elif phase in (1, 2):
                # Normal idle/moderate load
                cpu_pct = 22.0 + idx * 5.0
                psi = 1.5 + idx * 0.5
            elif phase in (3, 4, 5, 6):
                # Noisy neighbor spike on first app (e.g., app_shop)
                if idx == 0:
                    cpu_pct = 58.0 if app in throttled_apps else 89.0
                    psi = 2.0
                elif idx == 1:
                    cpu_pct = 18.0 if app not in throttled_apps else 35.0
                    psi = 6.0 if throttled_apps else 23.5
                else:
                    cpu_pct = 32.0
                    psi = 4.0 if throttled_apps else 16.5
            else:
                # Quiet phase allowing 3-cycle cooldown (< 5% PSI)
                cpu_pct = 18.0 + idx * 3.0
                psi = 1.2 + idx * 0.4

            metrics[app] = AppMetric(
                app=app,
                cpu_pct=cpu_pct,
                psi_avg10=psi,
                usage_usec=None,
                timestamp=timestamp,
                is_baseline=is_baseline,
                valid=True,
            )
        return metrics
