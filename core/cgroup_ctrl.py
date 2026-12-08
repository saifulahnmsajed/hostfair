"""HostFair cgroups v2 Controller.

Provides safe reading and writing of ``cpu.weight`` and ``cpu.max`` under a
configurable cgroup root directory (e.g. ``/sys/fs/cgroup/hostfair.slice`` on
Linux or a temporary directory in unit tests).
"""

from __future__ import annotations

from pathlib import Path
import re
from typing import Iterable, Mapping

from core.allocator import AppAllocation


_CPU_MAX_PATTERN = re.compile(r"^(max|\d+)\s+\d+$")


def validate_cpu_max(value: str) -> str:
    """Validate and normalize a cgroup v2 ``cpu.max`` value.

    Accepted formats:
    - ``"max"`` (expanded/written as ``"max"``)
    - ``"<quota> <period>"`` (e.g. ``"60000 100000"`` or ``"max 100000"``)
    """
    normalized = " ".join(value.strip().split())
    if normalized == "max":
        return "max"
    if not _CPU_MAX_PATTERN.match(normalized):
        raise ValueError(
            f"Invalid cpu.max value {value!r}; expected 'max' or '<quota> <period>'"
        )
    quota_str, period_str = normalized.split()
    period = int(period_str)
    if period <= 0:
        raise ValueError(f"cpu.max period must be positive, got {period}")
    if quota_str != "max" and int(quota_str) <= 0:
        raise ValueError(f"cpu.max quota must be positive or 'max', got {quota_str}")
    return normalized


class CgroupController:
    """Reads and writes cgroup v2 CPU control files for configured apps."""

    def __init__(self, cgroup_root: Path | str, dry_run: bool = False) -> None:
        self.cgroup_root = Path(cgroup_root)
        self.dry_run = dry_run

    def ensure_hierarchy(self, apps: Iterable[str]) -> None:
        """Ensure the slice directory, ``+cpu`` subtree control, and app cgroups exist."""
        if self.dry_run:
            return

        self.cgroup_root.mkdir(parents=True, exist_ok=True)
        parent_subtree = self.cgroup_root.parent / "cgroup.subtree_control"
        if parent_subtree.exists():
            self._enable_cpu_controller(parent_subtree)

        slice_subtree = self.cgroup_root / "cgroup.subtree_control"
        if slice_subtree.exists():
            self._enable_cpu_controller(slice_subtree)

        for app in apps:
            (self.cgroup_root / app).mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _enable_cpu_controller(subtree_control_path: Path) -> None:
        """Enable ``+cpu`` in ``cgroup.subtree_control`` if not already enabled."""
        current = subtree_control_path.read_text(encoding="utf-8").split()
        if "cpu" not in current:
            subtree_control_path.write_text("+cpu\n", encoding="utf-8")

    def read_cpu_weight(self, app: str) -> int:
        """Read current ``cpu.weight`` integer for ``app``."""
        path = self.cgroup_root / app / "cpu.weight"
        raw = path.read_text(encoding="utf-8").strip()
        try:
            return int(raw)
        except ValueError as exc:
            raise ValueError(f"Invalid cpu.weight content in {path}: {raw!r}") from exc

    def write_cpu_weight(self, app: str, weight: int) -> None:
        """Write ``cpu.weight`` (valid cgroups v2 range 1..10000) for ``app``."""
        if not isinstance(weight, int) or isinstance(weight, bool):
            raise TypeError(f"cpu.weight must be an integer, got {type(weight).__name__}")
        if weight < 1 or weight > 10000:
            raise ValueError(f"cpu.weight out of cgroups v2 range (1..10000): {weight}")
        if self.dry_run:
            return
        path = self.cgroup_root / app / "cpu.weight"
        path.write_text(f"{weight}\n", encoding="utf-8")

    def read_cpu_max(self, app: str) -> str:
        """Read current ``cpu.max`` string for ``app``."""
        path = self.cgroup_root / app / "cpu.max"
        return " ".join(path.read_text(encoding="utf-8").strip().split())

    def write_cpu_max(self, app: str, cpu_max: str) -> None:
        """Validate and write ``cpu.max`` for ``app``."""
        normalized = validate_cpu_max(cpu_max)
        if self.dry_run:
            return
        path = self.cgroup_root / app / "cpu.max"
        path.write_text(f"{normalized}\n", encoding="utf-8")

    def apply_allocations(self, allocations: Mapping[str, AppAllocation]) -> None:
        """Apply every app's proposed ``cpu.weight`` and ``cpu.max``."""
        for app, alloc in allocations.items():
            self.write_cpu_weight(app, alloc.weight)
            self.write_cpu_max(app, alloc.cpu_max)

    def restore_defaults(
        self,
        base_weights: Mapping[str, int],
        default_cpu_max: str = "max",
    ) -> None:
        """Restore baseline ``cpu.weight`` and uncapped ``cpu.max`` for all apps."""
        for app, weight in base_weights.items():
            self.write_cpu_max(app, default_cpu_max)
            self.write_cpu_weight(app, weight)
