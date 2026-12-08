"""HostFair CPU Weight & Quota Allocator (Pure Python).

Computes target ``cpu.weight`` and ``cpu.max`` settings for each monitored
application based on operating mode (``default``, ``static``, ``adaptive``),
enforcing configured bounds and the 3-cycle (6-second) cooldown recovery rule.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, Mapping, Optional

from core.detector import DetectionResult


VALID_MODES = ("default", "static", "adaptive")


@dataclass(frozen=True)
class AllocatorConfig:
    """Bounds, step sizes, and quota strings for CPU allocation."""

    weight_min: int = 20
    weight_max: int = 500
    weight_step: int = 25
    noisy_cpu_max: str = "60000 100000"
    static_cpu_max: str = "33000 100000"
    default_cpu_max: str = "max"
    cooldown_cycles_required: int = 3


@dataclass(frozen=True)
class AppAllocation:
    """Proposed cgroup v2 CPU settings and status label for one app."""

    app: str
    weight: int
    cpu_max: str
    status: str


@dataclass(frozen=True)
class AllocationPlan:
    """Complete allocation decision for a single control-loop cycle."""

    mode: str
    system_state: str
    cooldown_cycles: int
    allocations: Dict[str, AppAllocation]
    event: Optional[str] = None


class CpuAllocator:
    """Stateful pure-Python allocator enforcing bounds and 3-cycle cooldown."""

    def __init__(
        self,
        base_weights: Mapping[str, int],
        mode: str = "adaptive",
        config: Optional[AllocatorConfig] = None,
    ) -> None:
        if mode not in VALID_MODES:
            raise ValueError(f"Unsupported mode {mode!r}; expected one of {VALID_MODES}")
        if not base_weights:
            raise ValueError("base_weights must contain at least one application")

        self.mode = mode
        self.config = config or AllocatorConfig()
        self.base_weights: Dict[str, int] = dict(base_weights)
        self._weights: Dict[str, int] = dict(base_weights)
        self._cpu_max: Dict[str, str] = {
            app: self.config.default_cpu_max for app in base_weights
        }
        self._cooldown_cycles = 0

    @property
    def cooldown_cycles(self) -> int:
        """Current count of consecutive low-PSI cooldown cycles."""
        return self._cooldown_cycles

    def _is_modified(self) -> bool:
        """Return True if any app deviates from its baseline weight or uncapped quota."""
        return any(
            self._weights[app] != self.base_weights[app]
            or self._cpu_max[app] != self.config.default_cpu_max
            for app in self.base_weights
        )

    def _step_toward_base(self, app: str) -> int:
        """Move an app's weight one step toward its configured base weight."""
        current = self._weights[app]
        base = self.base_weights[app]
        step = self.config.weight_step
        if current < base:
            return min(base, current + step)
        if current > base:
            return max(base, current - step)
        return base

    def reset_plan(self) -> AllocationPlan:
        """Return baseline settings for all apps (used for graceful shutdown)."""
        self._cooldown_cycles = 0
        allocs: Dict[str, AppAllocation] = {}
        for app, base in self.base_weights.items():
            self._weights[app] = base
            self._cpu_max[app] = self.config.default_cpu_max
            allocs[app] = AppAllocation(
                app=app,
                weight=base,
                cpu_max=self.config.default_cpu_max,
                status="NORMAL",
            )
        return AllocationPlan(
            mode=self.mode,
            system_state="RESET",
            cooldown_cycles=0,
            allocations=allocs,
            event="Restored baseline weights and uncapped cpu.max",
        )

    def allocate(self, detection: DetectionResult) -> AllocationPlan:
        """Compute next-cycle cgroup settings from the latest detection output."""
        if self.mode == "default":
            allocs = {
                app: AppAllocation(
                    app=app,
                    weight=base,
                    cpu_max=self.config.default_cpu_max,
                    status="NORMAL",
                )
                for app, base in self.base_weights.items()
            }
            return AllocationPlan(
                mode=self.mode,
                system_state="DEFAULT",
                cooldown_cycles=0,
                allocations=allocs,
            )

        if self.mode == "static":
            allocs = {
                app: AppAllocation(
                    app=app,
                    weight=base,
                    cpu_max=self.config.static_cpu_max,
                    status="STATIC_CAP",
                )
                for app, base in self.base_weights.items()
            }
            return AllocationPlan(
                mode=self.mode,
                system_state="STATIC",
                cooldown_cycles=0,
                allocations=allocs,
            )

        # Adaptive mode
        if detection.contended:
            return self._handle_contention(detection)

        if self._is_modified():
            return self._handle_post_contention(detection)

        # Already at baseline weights and cpu.max = max
        self._cooldown_cycles = 0
        allocs = {
            app: AppAllocation(
                app=app,
                weight=self.base_weights[app],
                cpu_max=self.config.default_cpu_max,
                status="NORMAL",
            )
            for app in self.base_weights
        }
        return AllocationPlan(
            mode=self.mode,
            system_state="NORMAL",
            cooldown_cycles=0,
            allocations=allocs,
        )

    def _handle_contention(self, detection: DetectionResult) -> AllocationPlan:
        """Throttle noisy apps and boost victim apps within configured bounds."""
        self._cooldown_cycles = 0
        noisy_set = set(detection.noisy_apps)
        victim_set = set(detection.victim_apps)
        allocs: Dict[str, AppAllocation] = {}

        for app in self.base_weights:
            if app in noisy_set:
                new_weight = max(
                    self.config.weight_min,
                    self._weights[app] - self.config.weight_step,
                )
                new_max = self.config.noisy_cpu_max
                status = "THROTTLED"
            elif app in victim_set:
                new_weight = min(
                    self.config.weight_max,
                    self._weights[app] + self.config.weight_step,
                )
                new_max = self.config.default_cpu_max
                status = "BOOSTED"
            else:
                new_weight = self._weights[app]
                new_max = self._cpu_max[app]
                status = "NORMAL" if new_max == self.config.default_cpu_max else "THROTTLED"

            self._weights[app] = new_weight
            self._cpu_max[app] = new_max
            allocs[app] = AppAllocation(
                app=app,
                weight=new_weight,
                cpu_max=new_max,
                status=status,
            )

        event = (
            f"Contention: throttled {sorted(noisy_set)} "
            f"(cap={self.config.noisy_cpu_max}), boosted {sorted(victim_set)}"
        )
        return AllocationPlan(
            mode=self.mode,
            system_state="CONTENTION",
            cooldown_cycles=0,
            allocations=allocs,
            event=event,
        )

    def _handle_post_contention(self, detection: DetectionResult) -> AllocationPlan:
        """Enforce 3-cycle cooldown before stepping back toward baseline settings."""
        if not detection.all_cooldown_psi:
            self._cooldown_cycles = 0
            allocs = {
                app: AppAllocation(
                    app=app,
                    weight=self._weights[app],
                    cpu_max=self._cpu_max[app],
                    status=self._current_modified_status(app, waiting=True),
                )
                for app in self.base_weights
            }
            return AllocationPlan(
                mode=self.mode,
                system_state="COOLDOWN_WAIT",
                cooldown_cycles=0,
                allocations=allocs,
            )

        self._cooldown_cycles += 1
        if self._cooldown_cycles < self.config.cooldown_cycles_required:
            allocs = {
                app: AppAllocation(
                    app=app,
                    weight=self._weights[app],
                    cpu_max=self._cpu_max[app],
                    status=self._current_modified_status(app, waiting=True),
                )
                for app in self.base_weights
            }
            return AllocationPlan(
                mode=self.mode,
                system_state="COOLDOWN_WAIT",
                cooldown_cycles=self._cooldown_cycles,
                allocations=allocs,
                event=(
                    f"Cooldown {self._cooldown_cycles}/"
                    f"{self.config.cooldown_cycles_required} (all PSI < 5%)"
                ),
            )

        # Cooldown threshold met (>= 3 consecutive low-PSI cycles): uncap and step weights.
        allocs = {}
        for app in self.base_weights:
            new_weight = self._step_toward_base(app)
            was_modified = (
                self._weights[app] != self.base_weights[app]
                or self._cpu_max[app] != self.config.default_cpu_max
            )
            self._weights[app] = new_weight
            self._cpu_max[app] = self.config.default_cpu_max
            status = (
                "RECOVERING"
                if (new_weight != self.base_weights[app] or was_modified)
                else "NORMAL"
            )
            allocs[app] = AppAllocation(
                app=app,
                weight=new_weight,
                cpu_max=self.config.default_cpu_max,
                status=status,
            )

        fully_restored = not self._is_modified()
        if fully_restored:
            self._cooldown_cycles = 0
            state = "NORMAL"
            event = "Recovery complete: baseline weights and cpu.max=max restored"
            for app in allocs:
                allocs[app] = AppAllocation(
                    app=app,
                    weight=allocs[app].weight,
                    cpu_max=allocs[app].cpu_max,
                    status="NORMAL",
                )
        else:
            state = "RECOVERING"
            event = "Cooldown satisfied: stepping weights toward baseline and cpu.max=max"

        return AllocationPlan(
            mode=self.mode,
            system_state=state,
            cooldown_cycles=self._cooldown_cycles,
            allocations=allocs,
            event=event,
        )

    def _current_modified_status(self, app: str, waiting: bool = False) -> str:
        """Describe an app's status while holding throttled/boosted settings."""
        if self._cpu_max[app] != self.config.default_cpu_max or (
            self._weights[app] < self.base_weights[app]
        ):
            return "THROTTLED"
        if self._weights[app] > self.base_weights[app]:
            return "BOOSTED"
        return "COOLDOWN" if waiting else "NORMAL"
