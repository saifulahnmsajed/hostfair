"""HostFair Live Terminal Dashboard using Rich.

Displays a real-time table of monitored applications (App, CPU%, PSI, Weight,
cpu.max, Status) along with an Events Log panel summarizing contention,
throttling, cooldown, and recovery transitions.
"""

from __future__ import annotations

from collections import deque
from datetime import datetime
from typing import Deque, Mapping, Optional, Tuple

from rich.console import Console, Group
from rich.live import Live
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from core.allocator import AllocationPlan
from core.monitor import AppMetric


_STATUS_STYLES = {
    "NORMAL": "bold green",
    "BOOSTED": "bold cyan",
    "THROTTLED": "bold red",
    "RECOVERING": "bold yellow",
    "STATIC_CAP": "bold magenta",
    "COOLDOWN": "yellow",
    "COOLDOWN_WAIT": "yellow",
}

_STATE_STYLES = {
    "NORMAL": "bold green",
    "CONTENTION": "bold red",
    "COOLDOWN_WAIT": "bold yellow",
    "RECOVERING": "bold cyan",
    "STATIC": "bold magenta",
    "DEFAULT": "bold blue",
    "RESET": "bold white",
}


class DashboardUI:
    """Manages Rich Live terminal rendering and a rolling event log."""

    def __init__(
        self,
        mode: str,
        dry_run: bool,
        interval_seconds: float,
        cooldown_required: int = 3,
        console: Optional[Console] = None,
        max_events: int = 8,
    ) -> None:
        self.mode = mode
        self.dry_run = dry_run
        self.interval_seconds = interval_seconds
        self.cooldown_required = cooldown_required
        self.console = console or Console()
        self._events: Deque[Tuple[str, str, str]] = deque(maxlen=max_events)
        self._last_event_text: Optional[str] = None
        self._live: Optional[Live] = None

    def add_event(self, message: str, style: str = "white") -> None:
        """Append a timestamped event (suppressing immediate duplicate lines)."""
        if not message or message == self._last_event_text:
            return
        self._last_event_text = message
        ts = datetime.now().strftime("%H:%M:%S")
        self._events.append((ts, message, style))

    def build_renderable(
        self,
        cycle: int,
        metrics: Mapping[str, AppMetric],
        plan: AllocationPlan,
    ) -> Group:
        """Build the complete Rich renderable (header, metrics table, event log)."""
        state_style = _STATE_STYLES.get(plan.system_state, "bold white")
        header_text = Text.assemble(
            ("HostFair ", "bold white"),
            ("Adaptive CPU Resource Manager  ", "dim"),
            ("Mode: ", "bold"),
            (f"{self.mode.upper()}  ", "cyan"),
            ("Dry-Run: ", "bold"),
            ("YES  " if self.dry_run else "NO  ", "yellow" if self.dry_run else "green"),
            ("Cycle: ", "bold"),
            (f"{cycle}  ", "white"),
            ("State: ", "bold"),
            (f"{plan.system_state}  ", state_style),
            ("Cooldown: ", "bold"),
            (f"{plan.cooldown_cycles}/{self.cooldown_required}  ", "white"),
            ("Interval: ", "bold"),
            (f"{self.interval_seconds:g}s", "white"),
        )
        header_panel = Panel(header_text, border_style="blue")

        table = Table(expand=True, border_style="bright_black")
        table.add_column("App", style="bold white", no_wrap=True)
        table.add_column("CPU%", justify="right")
        table.add_column("PSI (avg10)", justify="right")
        table.add_column("Weight", justify="right")
        table.add_column("cpu.max", justify="center")
        table.add_column("Status", justify="center")

        for app, alloc in plan.allocations.items():
            metric = metrics.get(app)
            if metric is None or not metric.valid:
                cpu_str = "ERR"
                psi_str = "ERR"
            elif metric.is_baseline:
                cpu_str = f"{metric.cpu_pct:5.1f}% (base)"
                psi_str = f"{metric.psi_avg10:5.2f}%"
            else:
                cpu_str = f"{metric.cpu_pct:5.1f}%"
                psi_str = f"{metric.psi_avg10:5.2f}%"

            status_style = _STATUS_STYLES.get(alloc.status, "white")
            table.add_row(
                app,
                cpu_str,
                psi_str,
                str(alloc.weight),
                alloc.cpu_max,
                Text(alloc.status, style=status_style),
            )

        if self._events:
            log_text = Text()
            for idx, (ts, msg, style) in enumerate(self._events):
                if idx > 0:
                    log_text.append("\n")
                log_text.append(f"[{ts}] ", style="dim")
                log_text.append(msg, style=style)
        else:
            log_text = Text("Waiting for control-loop events...", style="dim")

        events_panel = Panel(log_text, title="Events Log", border_style="bright_black")
        return Group(header_panel, table, events_panel)

    def __enter__(self) -> DashboardUI:
        self._live = Live(
            console=self.console,
            refresh_per_second=2,
            auto_refresh=False,
            screen=False,
        )
        self._live.__enter__()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        if self._live is not None:
            self._live.__exit__(exc_type, exc_val, exc_tb)
            self._live = None

    def update(
        self,
        cycle: int,
        metrics: Mapping[str, AppMetric],
        plan: AllocationPlan,
    ) -> None:
        """Refresh the live terminal view with the latest cycle metrics and plan."""
        renderable = self.build_renderable(cycle=cycle, metrics=metrics, plan=plan)
        if self._live is not None:
            self._live.update(renderable, refresh=True)
        else:
            self.console.print(renderable)
