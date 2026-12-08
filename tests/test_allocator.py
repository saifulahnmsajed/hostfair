"""Unit tests for HostFair core engine (monitor, detector, allocator, cgroup_ctrl).

All tests run without root privileges or live Linux cgroups using temporary
fixture directories and deterministic in-memory metrics.
"""

from __future__ import annotations

from pathlib import Path
import sys

import pytest
import yaml

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.allocator import AllocatorConfig, CpuAllocator
from core.cgroup_ctrl import CgroupController, validate_cpu_max
from core.detector import ContentionDetector, DetectorConfig
from core.monitor import (
    AppMetric,
    CgroupMonitor,
    compute_cpu_percent,
    parse_cpu_pressure,
    parse_cpu_stat,
)


def _load_config() -> dict:
    with (PROJECT_ROOT / "config.yaml").open("r", encoding="utf-8") as fh:
        return yaml.safe_load(fh)


def _write_cgroup_fixtures(
    root: Path,
    app: str,
    usage_usec: int | str,
    psi_text: str,
) -> None:
    app_dir = root / app
    app_dir.mkdir(parents=True, exist_ok=True)
    (app_dir / "cpu.stat").write_text(
        f"usage_usec {usage_usec}\nuser_usec 100\nsystem_usec 50\n",
        encoding="utf-8",
    )
    (app_dir / "cpu.pressure").write_text(psi_text, encoding="utf-8")


def _make_metric(
    app: str,
    cpu_pct: float,
    psi_avg10: float,
    *,
    is_baseline: bool = False,
    valid: bool = True,
) -> AppMetric:
    return AppMetric(
        app=app,
        cpu_pct=cpu_pct,
        psi_avg10=psi_avg10,
        usage_usec=1_000_000,
        timestamp=10.0,
        is_baseline=is_baseline,
        valid=valid,
    )


# ---------------------------------------------------------------------------
# Monitor tests (fixture-based)
# ---------------------------------------------------------------------------


def test_monitor_first_sample_is_baseline_and_second_computes_delta(
    tmp_path: Path,
) -> None:
    root = tmp_path / "hostfair.slice"
    _write_cgroup_fixtures(
        root,
        "app_shop",
        usage_usec=2_000_000,
        psi_text="some avg10=1.50 avg60=0.50 avg300=0.10 total=100\n",
    )
    _write_cgroup_fixtures(
        root,
        "app_blog",
        usage_usec=500_000,
        psi_text="some avg10=18.25 avg60=5.00 avg300=1.00 total=200\n",
    )

    clock_values = iter([100.0, 102.0])
    monitor = CgroupMonitor(
        root,
        ["app_shop", "app_blog"],
        clock=lambda: next(clock_values),
    )

    first = monitor.sample_all()
    assert first["app_shop"].valid is True
    assert first["app_shop"].is_baseline is True
    assert first["app_shop"].cpu_pct == 0.0
    assert first["app_shop"].psi_avg10 == pytest.approx(1.50)
    assert first["app_blog"].is_baseline is True
    assert first["app_blog"].psi_avg10 == pytest.approx(18.25)

    # 2 seconds elapsed: app_shop uses 1,600,000 us -> 80%; app_blog uses 400,000 us -> 20%
    _write_cgroup_fixtures(
        root,
        "app_shop",
        usage_usec=3_600_000,
        psi_text="some avg10=2.00 avg60=0.80 avg300=0.20 total=120\n",
    )
    _write_cgroup_fixtures(
        root,
        "app_blog",
        usage_usec=900_000,
        psi_text="some avg10=22.00 avg60=7.00 avg300=2.00 total=450\n",
    )

    second = monitor.sample_all()
    assert second["app_shop"].valid is True
    assert second["app_shop"].is_baseline is False
    assert second["app_shop"].cpu_pct == pytest.approx(80.0)
    assert second["app_blog"].cpu_pct == pytest.approx(20.0)
    assert second["app_blog"].psi_avg10 == pytest.approx(22.0)


def test_monitor_handles_missing_and_invalid_metrics(tmp_path: Path) -> None:
    root = tmp_path / "hostfair.slice"
    # app_missing does not exist at all
    # app_bad_stat has invalid usage_usec
    _write_cgroup_fixtures(
        root,
        "app_bad_stat",
        usage_usec="not_an_int",
        psi_text="some avg10=1.00 avg60=0.00 avg300=0.00 total=0\n",
    )
    # app_bad_psi has malformed cpu.pressure
    _write_cgroup_fixtures(
        root,
        "app_bad_psi",
        usage_usec=1000,
        psi_text="full avg10=0.00\n",
    )

    monitor = CgroupMonitor(
        root,
        ["app_missing", "app_bad_stat", "app_bad_psi"],
        clock=lambda: 10.0,
    )
    samples = monitor.sample_all()

    assert samples["app_missing"].valid is False
    assert samples["app_missing"].error is not None
    assert samples["app_bad_stat"].valid is False
    assert samples["app_bad_psi"].valid is False


def test_monitor_handles_counter_regression_and_bad_elapsed_time(tmp_path: Path) -> None:
    root = tmp_path / "hostfair.slice"
    _write_cgroup_fixtures(
        root,
        "app_shop",
        usage_usec=5_000_000,
        psi_text="some avg10=1.00 avg60=0.00 avg300=0.00 total=0\n",
    )
    monitor = CgroupMonitor(root, ["app_shop"])
    first = monitor.sample_app("app_shop", now=10.0)
    assert first.valid is True

    # Non-positive elapsed time
    same_ts = monitor.sample_app("app_shop", now=10.0)
    assert same_ts.valid is False

    # Counter regression (smaller usage_usec than baseline)
    _write_cgroup_fixtures(
        root,
        "app_shop",
        usage_usec=1_000_000,
        psi_text="some avg10=1.00 avg60=0.00 avg300=0.00 total=0\n",
    )
    regressed = monitor.sample_app("app_shop", now=12.0)
    assert regressed.valid is False

    with pytest.raises(ValueError):
        parse_cpu_stat("user_usec 100\n")
    with pytest.raises(ValueError):
        parse_cpu_pressure("some avg10=-1.0\n")
    with pytest.raises(ValueError):
        compute_cpu_percent(100, 200, 5.0, 5.0)


# ---------------------------------------------------------------------------
# Detector tests
# ---------------------------------------------------------------------------


def test_detector_thresholds_and_noisy_victim_classification() -> None:
    cfg = _load_config()["thresholds"]
    detector = ContentionDetector(
        DetectorConfig(
            psi_normal_max=cfg["psi_normal_max"],
            psi_contention_min=cfg["psi_contention_min"],
            cpu_noisy_min=cfg["cpu_noisy_min"],
            psi_cooldown_max=cfg["psi_cooldown_max"],
        )
    )

    # Normal state: all PSI < 10%
    normal = detector.analyze(
        {
            "app_shop": _make_metric("app_shop", 45.0, 3.2),
            "app_blog": _make_metric("app_blog", 25.0, 4.5),
            "app_api": _make_metric("app_api", 20.0, 2.0),
        }
    )
    assert normal.contended is False
    assert normal.all_normal_psi is True
    assert normal.all_cooldown_psi is True

    # Boundary: PSI == 15.0 and CPU == 70.0 are strict '>' thresholds -> no contention
    boundary = detector.analyze(
        {
            "app_shop": _make_metric("app_shop", 70.0, 2.0),
            "app_blog": _make_metric("app_blog", 15.0, 15.0),
            "app_api": _make_metric("app_api", 10.0, 4.0),
        }
    )
    assert boundary.contended is False

    # Contention: app_blog PSI > 15% and another app (app_shop) CPU > 70%
    contention = detector.analyze(
        {
            "app_shop": _make_metric("app_shop", 85.0, 3.0),
            "app_blog": _make_metric("app_blog", 18.0, 22.4),
            "app_api": _make_metric("app_api", 25.0, 8.0),
        }
    )
    assert contention.contended is True
    assert contention.noisy_apps == ["app_shop"]
    assert contention.victim_apps == ["app_blog"]

    # Victim cannot also be flagged as noisy
    self_contended = detector.analyze(
        {
            "app_shop": _make_metric("app_shop", 90.0, 20.0),
            "app_blog": _make_metric("app_blog", 10.0, 2.0),
            "app_api": _make_metric("app_api", 10.0, 1.0),
        }
    )
    assert self_contended.contended is False


def test_detector_baseline_invalid_and_sustained_cycles() -> None:
    detector = ContentionDetector(DetectorConfig(contention_cycles_required=2))

    # Baseline sample with high CPU should NOT trigger noisy classification
    baseline = detector.analyze(
        {
            "app_shop": _make_metric("app_shop", 95.0, 1.0, is_baseline=True),
            "app_blog": _make_metric("app_blog", 10.0, 20.0),
        }
    )
    assert baseline.contended is False

    # Cycle 1 of contention (pending when contention_cycles_required=2)
    c1 = detector.analyze(
        {
            "app_shop": _make_metric("app_shop", 88.0, 1.0),
            "app_blog": _make_metric("app_blog", 12.0, 19.0),
        }
    )
    assert c1.contended is False
    assert c1.contention_streak == 1

    # Cycle 2 confirms sustained contention
    c2 = detector.analyze(
        {
            "app_shop": _make_metric("app_shop", 90.0, 1.0),
            "app_blog": _make_metric("app_blog", 12.0, 21.0),
        }
    )
    assert c2.contended is True
    assert c2.contention_streak == 2

    # Invalid metrics never report all_cooldown_psi or all_normal_psi
    invalid = detector.analyze(
        {
            "app_shop": _make_metric("app_shop", 0.0, 0.0, valid=False),
            "app_blog": _make_metric("app_blog", 5.0, 1.0),
        }
    )
    assert invalid.all_valid is False
    assert invalid.all_cooldown_psi is False
    assert invalid.all_normal_psi is False
    assert invalid.invalid_apps == ["app_shop"]


# ---------------------------------------------------------------------------
# Allocator tests (Normal, Contention, Bounds, 3-Cycle Cooldown, Recovery)
# ---------------------------------------------------------------------------


def _build_allocator_from_yaml(mode: str = "adaptive") -> tuple[ContentionDetector, CpuAllocator]:
    cfg = _load_config()
    t = cfg["thresholds"]
    c = cfg["controls"]
    base_weights = {app: info["base_weight"] for app, info in cfg["apps"].items()}
    detector = ContentionDetector(
        DetectorConfig(
            psi_normal_max=t["psi_normal_max"],
            psi_contention_min=t["psi_contention_min"],
            cpu_noisy_min=t["cpu_noisy_min"],
            psi_cooldown_max=t["psi_cooldown_max"],
        )
    )
    allocator = CpuAllocator(
        base_weights=base_weights,
        mode=mode,
        config=AllocatorConfig(
            weight_min=c["weight_min"],
            weight_max=c["weight_max"],
            weight_step=c["weight_step"],
            noisy_cpu_max=c["noisy_cpu_max"],
            static_cpu_max=c["static_cpu_max"],
            default_cpu_max=c["default_cpu_max"],
            cooldown_cycles_required=t["cooldown_cycles_required"],
        ),
    )
    return detector, allocator


def test_allocator_normal_operation_keeps_uncapped_cpu_and_base_weights() -> None:
    detector, allocator = _build_allocator_from_yaml("adaptive")
    det = detector.analyze(
        {
            "app_shop": _make_metric("app_shop", 40.0, 2.0),
            "app_blog": _make_metric("app_blog", 20.0, 3.0),
            "app_api": _make_metric("app_api", 15.0, 1.0),
        }
    )
    plan = allocator.allocate(det)

    assert plan.system_state == "NORMAL"
    assert plan.allocations["app_shop"].weight == 100
    assert plan.allocations["app_blog"].weight == 100
    assert plan.allocations["app_api"].weight == 200
    for alloc in plan.allocations.values():
        assert alloc.cpu_max == "max"
        assert alloc.status == "NORMAL"


def test_allocator_sustained_contention_enforces_bounds() -> None:
    detector, allocator = _build_allocator_from_yaml("adaptive")
    contention_metrics = {
        "app_shop": _make_metric("app_shop", 92.0, 2.0),
        "app_blog": _make_metric("app_blog", 12.0, 25.0),
        "app_api": _make_metric("app_api", 20.0, 6.0),
    }

    # Cycle 1: noisy 100 -> 75, victim 100 -> 125
    plan = allocator.allocate(detector.analyze(contention_metrics))
    assert plan.system_state == "CONTENTION"
    assert plan.allocations["app_shop"].weight == 75
    assert plan.allocations["app_shop"].cpu_max == "60000 100000"
    assert plan.allocations["app_shop"].status == "THROTTLED"
    assert plan.allocations["app_blog"].weight == 125
    assert plan.allocations["app_blog"].cpu_max == "max"
    assert plan.allocations["app_blog"].status == "BOOSTED"
    assert plan.allocations["app_api"].weight == 200

    # Sustained contention: run enough cycles to hit weight_min (20) and weight_max (500)
    for _ in range(25):
        plan = allocator.allocate(detector.analyze(contention_metrics))

    assert plan.allocations["app_shop"].weight == 20
    assert plan.allocations["app_shop"].cpu_max == "60000 100000"
    assert plan.allocations["app_blog"].weight == 500
    assert plan.allocations["app_blog"].cpu_max == "max"


def test_allocator_three_cycle_cooldown_and_gradual_recovery() -> None:
    detector, allocator = _build_allocator_from_yaml("adaptive")
    contention_metrics = {
        "app_shop": _make_metric("app_shop", 90.0, 2.0),
        "app_blog": _make_metric("app_blog", 15.0, 22.0),
        "app_api": _make_metric("app_api", 20.0, 4.0),
    }

    # Two contention cycles: app_shop 100 -> 50, app_blog 100 -> 150
    allocator.allocate(detector.analyze(contention_metrics))
    p2 = allocator.allocate(detector.analyze(contention_metrics))
    assert p2.allocations["app_shop"].weight == 50
    assert p2.allocations["app_blog"].weight == 150

    quiet_metrics = {
        "app_shop": _make_metric("app_shop", 20.0, 2.0),
        "app_blog": _make_metric("app_blog", 20.0, 3.0),
        "app_api": _make_metric("app_api", 15.0, 1.5),
    }
    moderate_psi_metrics = {
        "app_shop": _make_metric("app_shop", 25.0, 2.0),
        "app_blog": _make_metric("app_blog", 20.0, 7.0),  # >= 5% resets cooldown
        "app_api": _make_metric("app_api", 15.0, 1.5),
    }

    # Cooldown cycle 1 and 2 (< 5% PSI) should hold throttled settings
    c1 = allocator.allocate(detector.analyze(quiet_metrics))
    assert c1.system_state == "COOLDOWN_WAIT"
    assert c1.cooldown_cycles == 1
    assert c1.allocations["app_shop"].weight == 50
    assert c1.allocations["app_shop"].cpu_max == "60000 100000"

    c2 = allocator.allocate(detector.analyze(quiet_metrics))
    assert c2.system_state == "COOLDOWN_WAIT"
    assert c2.cooldown_cycles == 2

    # Spike to 7% PSI resets cooldown streak back to 0
    interrupted = allocator.allocate(detector.analyze(moderate_psi_metrics))
    assert interrupted.system_state == "COOLDOWN_WAIT"
    assert interrupted.cooldown_cycles == 0
    assert interrupted.allocations["app_shop"].weight == 50

    # Three consecutive <5% cycles now trigger recovery
    allocator.allocate(detector.analyze(quiet_metrics))  # 1/3
    allocator.allocate(detector.analyze(quiet_metrics))  # 2/3
    r1 = allocator.allocate(detector.analyze(quiet_metrics))  # 3/3 -> step 25 & cpu.max=max

    assert r1.system_state == "RECOVERING"
    assert r1.allocations["app_shop"].weight == 75
    assert r1.allocations["app_shop"].cpu_max == "max"
    assert r1.allocations["app_blog"].weight == 125
    assert r1.allocations["app_blog"].cpu_max == "max"

    # Next low-PSI cycle completes restoration to baseline 100 / 100
    r2 = allocator.allocate(detector.analyze(quiet_metrics))
    assert r2.system_state == "NORMAL"
    assert r2.allocations["app_shop"].weight == 100
    assert r2.allocations["app_blog"].weight == 100
    assert r2.allocations["app_api"].weight == 200
    assert r2.allocations["app_shop"].cpu_max == "max"


def test_allocator_default_and_static_modes() -> None:
    detector, default_alloc = _build_allocator_from_yaml("default")
    _, static_alloc = _build_allocator_from_yaml("static")

    det = detector.analyze(
        {
            "app_shop": _make_metric("app_shop", 95.0, 1.0),
            "app_blog": _make_metric("app_blog", 10.0, 25.0),
            "app_api": _make_metric("app_api", 15.0, 3.0),
        }
    )

    d_plan = default_alloc.allocate(det)
    assert d_plan.allocations["app_shop"].weight == 100
    assert d_plan.allocations["app_shop"].cpu_max == "max"

    s_plan = static_alloc.allocate(det)
    assert s_plan.allocations["app_shop"].cpu_max == "33000 100000"
    assert s_plan.allocations["app_blog"].cpu_max == "33000 100000"
    assert s_plan.allocations["app_api"].cpu_max == "33000 100000"


# ---------------------------------------------------------------------------
# CgroupController tests (temporary filesystem only)
# ---------------------------------------------------------------------------


def test_cgroup_controller_read_write_and_restore_on_tmp_files(tmp_path: Path) -> None:
    parent_ctrl = tmp_path / "cgroup.subtree_control"
    parent_ctrl.write_text("memory\n", encoding="utf-8")

    slice_dir = tmp_path / "hostfair.slice"
    slice_dir.mkdir()
    (slice_dir / "cgroup.subtree_control").write_text("", encoding="utf-8")

    ctrl = CgroupController(slice_dir)
    ctrl.ensure_hierarchy(["app_shop", "app_blog", "app_api"])

    assert "+cpu" in parent_ctrl.read_text(encoding="utf-8")
    assert "+cpu" in (slice_dir / "cgroup.subtree_control").read_text(encoding="utf-8")
    assert (slice_dir / "app_shop").is_dir()

    ctrl.write_cpu_weight("app_shop", 75)
    ctrl.write_cpu_max("app_shop", "60000 100000")
    assert ctrl.read_cpu_weight("app_shop") == 75
    assert ctrl.read_cpu_max("app_shop") == "60000 100000"

    ctrl.restore_defaults({"app_shop": 100, "app_blog": 100, "app_api": 200})
    assert ctrl.read_cpu_weight("app_shop") == 100
    assert ctrl.read_cpu_max("app_shop") == "max"

    with pytest.raises(ValueError):
        ctrl.write_cpu_weight("app_shop", 0)
    with pytest.raises(ValueError):
        validate_cpu_max("bad_quota")
