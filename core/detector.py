"""HostFair Contention & Noisy-Neighbor Detector (Pure Python).

Classifies application metrics into Normal, Contention, or Low-PSI Cooldown
states using configured CPU utilization and PSI thresholds without performing
any filesystem or kernel calls.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import math
from typing import Dict, List, Mapping, Optional

from core.monitor import AppMetric


@dataclass(frozen=True)
class DetectorConfig:
    """Thresholds controlling contention and cooldown detection."""

    psi_normal_max: float = 10.0
    psi_contention_min: float = 15.0
    cpu_noisy_min: float = 70.0
    psi_cooldown_max: float = 5.0
    contention_cycles_required: int = 1


@dataclass(frozen=True)
class DetectionResult:
    """Output of a single detection cycle across all monitored apps."""

    contended: bool
    noisy_apps: List[str] = field(default_factory=list)
    victim_apps: List[str] = field(default_factory=list)
    all_normal_psi: bool = False
    all_cooldown_psi: bool = False
    all_valid: bool = True
    invalid_apps: List[str] = field(default_factory=list)
    contention_streak: int = 0
    reason: str = "Normal"


def _is_usable_metric(metric: Optional[AppMetric]) -> bool:
    """Return True if a metric object exists, is valid, and has finite numbers."""
    if metric is None or not metric.valid:
        return False
    return (
        math.isfinite(metric.cpu_pct)
        and math.isfinite(metric.psi_avg10)
        and metric.cpu_pct >= 0.0
        and metric.psi_avg10 >= 0.0
    )


class ContentionDetector:
    """Identifies noisy-neighbor CPU contention from per-app metrics."""

    def __init__(self, config: Optional[DetectorConfig] = None) -> None:
        self.config = config or DetectorConfig()
        self._contention_streak = 0

    def reset(self) -> None:
        """Reset sustained contention cycle counter."""
        self._contention_streak = 0

    def analyze(self, metrics: Mapping[str, Optional[AppMetric]]) -> DetectionResult:
        """Analyze one cycle of metrics and flag noisy/victim apps.

        Rules:
        - A victim is any valid app with ``psi_avg10 > psi_contention_min`` (15%).
        - A noisy neighbor is any *other* valid, non-baseline app (not in victims)
          with ``cpu_pct > cpu_noisy_min`` (70%).
        - Contention triggers once both lists are non-empty for
          ``contention_cycles_required`` consecutive cycles (default 1).
        - ``all_normal_psi`` and ``all_cooldown_psi`` are only True when all
          configured apps have valid metrics below the respective thresholds.
        """
        if not metrics:
            self._contention_streak = 0
            return DetectionResult(
                contended=False,
                all_valid=False,
                reason="No metrics available",
            )

        invalid_apps: List[str] = []
        valid_metrics: Dict[str, AppMetric] = {}
        for app, metric in metrics.items():
            if _is_usable_metric(metric):
                assert metric is not None
                valid_metrics[app] = metric
            else:
                invalid_apps.append(app)

        all_valid = len(invalid_apps) == 0 and len(valid_metrics) > 0

        victims = sorted(
            app
            for app, m in valid_metrics.items()
            if m.psi_avg10 > self.config.psi_contention_min
        )

        # Noisy-neighbor problem requires at least one victim AND another non-victim app
        # consuming > cpu_noisy_min CPU.
        noisy: List[str] = []
        if victims:
            victim_set = set(victims)
            noisy = sorted(
                app
                for app, m in valid_metrics.items()
                if app not in victim_set
                and not m.is_baseline
                and m.cpu_pct > self.config.cpu_noisy_min
            )

        raw_contention = bool(victims and noisy)
        if raw_contention:
            self._contention_streak += 1
        else:
            self._contention_streak = 0

        contended = (
            raw_contention
            and self._contention_streak >= self.config.contention_cycles_required
        )

        all_normal_psi = all_valid and all(
            m.psi_avg10 < self.config.psi_normal_max for m in valid_metrics.values()
        )
        all_cooldown_psi = all_valid and all(
            m.psi_avg10 < self.config.psi_cooldown_max for m in valid_metrics.values()
        )

        if contended:
            reason = f"Contention: noisy={noisy}, victims={victims}"
        elif raw_contention:
            reason = (
                f"Contention pending ({self._contention_streak}/"
                f"{self.config.contention_cycles_required}): noisy={noisy}"
            )
        elif not all_valid:
            reason = f"Invalid/missing metrics for: {sorted(invalid_apps)}"
        elif all_cooldown_psi:
            reason = "All PSI < cooldown threshold"
        elif all_normal_psi:
            reason = "All PSI < normal threshold"
        else:
            reason = "Elevated PSI without noisy neighbor"

        return DetectionResult(
            contended=contended,
            noisy_apps=noisy if contended else [],
            victim_apps=victims if contended else [],
            all_normal_psi=all_normal_psi,
            all_cooldown_psi=all_cooldown_psi,
            all_valid=all_valid,
            invalid_apps=sorted(invalid_apps),
            contention_streak=self._contention_streak,
            reason=reason,
        )
