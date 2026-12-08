"""HostFair Demo Workload & Latency Load Generator.

Provides three isolated pure-Python roles for benchmarking HostFair without
external dependencies:
1. ``http``:   Lightweight HTTP server for victim/priority apps (``app_blog``,
               ``app_api``) that performs deterministic CPU work per request.
2. ``noisy``:  Repeatable CPU-heavy busy loop for ``app_shop`` (noisy neighbor).
3. ``loadgen``: Fixed-rate HTTP client measuring throughput, error count, p50,
               and p95 latency across benchmark phases.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import csv
from datetime import datetime
try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
from pathlib import Path
import signal
import sys
import threading
import time
from typing import List, Optional, Tuple
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlparse
from urllib.request import urlopen


def cpu_burn_iterations(iterations: int) -> int:
    """Execute deterministic CPU-bound SHA-256 + integer work."""
    acc = 0x9E3779B9
    payload = b"hostfair-cpu-work"
    for i in range(iterations):
        acc = (acc * 1664525 + i + 1013904223) & 0xFFFFFFFF
        if (i & 0x3FF) == 0:
            digest = hashlib.sha256(payload + acc.to_bytes(4, "little")).digest()
            acc ^= int.from_bytes(digest[:4], "little")
    return acc


class _WorkServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_address, handler_cls, app_name: str, default_iters: int):
        self.app_name = app_name
        self.default_iters = default_iters
        super().__init__(server_address, handler_cls)


class _WorkHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        return

    def handle(self) -> None:
        try:
            super().handle()
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    def _send_json(self, status_code: int, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        try:
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            # Client disconnected mid-response (e.g. early loadgen stop); ignore cleanly.
            self.close_connection = True

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        if parsed.path == "/health":
            self._send_json(200, {"status": "ok", "app": self.server.app_name})
            return

        if parsed.path == "/work":
            qs = parse_qs(parsed.query)
            try:
                iters = int(qs.get("iters", [self.server.default_iters])[0])
                iters = max(1000, min(iters, 2_000_000))
            except ValueError:
                iters = self.server.default_iters

            t0 = time.perf_counter()
            checksum = cpu_burn_iterations(iters)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            self._send_json(
                200,
                {
                    "app": self.server.app_name,
                    "iters": iters,
                    "checksum": checksum,
                    "elapsed_ms": round(elapsed_ms, 3),
                },
            )
            return

        self._send_json(404, {"error": "not_found"})


def run_http_server(app_name: str, host: str, port: int, work_iters: int) -> int:
    """Run an HTTP service until SIGINT/SIGTERM."""
    server = _WorkServer((host, port), _WorkHandler, app_name, work_iters)
    stop_event = threading.Event()

    def _stop(_signum, _frame):
        stop_event.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)

    try:
        server.serve_forever(poll_interval=0.2)
    finally:
        server.server_close()
    return 0


def run_noisy_worker(duration: float, batch_iters: int) -> int:
    """Run a repeatable CPU-heavy busy loop for ``app_shop``."""
    stop_event = threading.Event()

    def _stop(_signum, _frame):
        stop_event.set()

    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)

    deadline = (time.monotonic() + duration) if duration > 0 else None
    while not stop_event.is_set():
        if deadline is not None and time.monotonic() >= deadline:
            break
        cpu_burn_iterations(batch_iters)
    return 0


def percentile(sorted_values: List[float], pct: float) -> float:
    """Compute percentile (0..100) using linear interpolation."""
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return sorted_values[0]
    rank = (pct / 100.0) * (len(sorted_values) - 1)
    lo = math.floor(rank)
    hi = math.ceil(rank)
    if lo == hi:
        return sorted_values[lo]
    frac = rank - lo
    return sorted_values[lo] * (1.0 - frac) + sorted_values[hi] * frac


def _send_one_request(url: str, timeout: float) -> Tuple[float, int, int]:
    """Perform one HTTP GET request and return (latency_ms, status_code, error_flag)."""
    t0 = time.perf_counter()
    try:
        with urlopen(url, timeout=timeout) as resp:
            resp.read()
            latency_ms = (time.perf_counter() - t0) * 1000.0
            ok = 200 <= resp.status < 400
            return latency_ms, resp.status, (0 if ok else 1)
    except HTTPError as exc:
        latency_ms = (time.perf_counter() - t0) * 1000.0
        return latency_ms, exc.code, 1
    except (URLError, TimeoutError, OSError):
        latency_ms = (time.perf_counter() - t0) * 1000.0
        return latency_ms, 0, 1


def _append_csv_rows(path: Path, header: List[str], rows: List[List[object]]) -> None:
    """Append rows to a CSV file with advisory file locking, writing header if empty."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+", encoding="utf-8", newline="") as fh:
        if fcntl is not None:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            fh.seek(0, 2)
            write_header = fh.tell() == 0
            writer = csv.writer(fh)
            if write_header:
                writer.writerow(header)
            writer.writerows(rows)
            fh.flush()
        finally:
            if fcntl is not None:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def run_loadgen(
    url: str,
    app_name: str,
    mode: str,
    phase: str,
    rps: float,
    duration: float,
    timeout: float,
    out_csv: Optional[Path],
    summary_csv: Optional[Path],
) -> int:
    """Send fixed-rate HTTP requests and record p50/p95 latency and throughput."""
    total_target = max(1, int(round(rps * duration)))
    interval = 1.0 / rps
    records: List[Tuple[str, str, str, str, float, int, int]] = []
    futures = []
    stop_event = threading.Event()

    def _stop(_signum, _frame) -> None:
        stop_event.set()

    prev_sigint = signal.getsignal(signal.SIGINT)
    prev_sigterm = signal.getsignal(signal.SIGTERM)
    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGINT, _stop)
        signal.signal(signal.SIGTERM, _stop)

    start = time.perf_counter()
    try:
        with ThreadPoolExecutor(max_workers=max(8, int(rps * 2))) as pool:
            for idx in range(total_target):
                if stop_event.is_set():
                    break
                target_t = start + idx * interval
                now = time.perf_counter()
                if target_t > now:
                    if stop_event.wait(timeout=target_t - now):
                        break
                if stop_event.is_set():
                    break
                ts = datetime.now().isoformat(timespec="milliseconds")
                fut = pool.submit(_send_one_request, url, timeout)
                futures.append((ts, fut))

            for ts, fut in futures:
                lat_ms, status_code, err = fut.result()
                records.append((ts, mode, app_name, phase, lat_ms, status_code, err))
    finally:
        if threading.current_thread() is threading.main_thread():
            signal.signal(signal.SIGINT, prev_sigint)
            signal.signal(signal.SIGTERM, prev_sigterm)

    elapsed = max(0.001, time.perf_counter() - start)
    ok_latencies = sorted(r[4] for r in records if r[6] == 0)
    error_count = sum(r[6] for r in records)
    ok_count = len(ok_latencies)
    p50 = percentile(ok_latencies, 50.0)
    p95 = percentile(ok_latencies, 95.0)
    throughput = ok_count / elapsed

    if out_csv is not None and records:
        _append_csv_rows(
            out_csv,
            ["timestamp", "mode", "app", "phase", "latency_ms", "status_code", "error"],
            [[r[0], r[1], r[2], r[3], f"{r[4]:.3f}", r[5], r[6]] for r in records],
        )

    if summary_csv is not None and records:
        _append_csv_rows(
            summary_csv,
            [
                "mode",
                "app",
                "phase",
                "requests",
                "errors",
                "throughput_rps",
                "p50_ms",
                "p95_ms",
            ],
            [
                [
                    mode,
                    app_name,
                    phase,
                    len(records),
                    error_count,
                    f"{throughput:.2f}",
                    f"{p50:.2f}",
                    f"{p95:.2f}",
                ]
            ],
        )

    print(
        f"[{mode}/{app_name}/{phase}] reqs={len(records)} ok={ok_count} "
        f"err={error_count} rps={throughput:.2f} p50={p50:.2f}ms p95={p95:.2f}ms"
    )
    return 0


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="HostFair demo app & load generator")
    parser.add_argument(
        "--role",
        choices=["http", "noisy", "loadgen"],
        required=True,
        help="Execution role: HTTP server, noisy CPU burner, or HTTP loadgen",
    )
    parser.add_argument("--app", default="app_blog", help="App label for logs/responses")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8081)
    parser.add_argument("--work-iters", type=int, default=120_000)
    parser.add_argument("--batch-iters", type=int, default=200_000)
    parser.add_argument("--duration", type=float, default=0.0)
    parser.add_argument("--url", default="http://127.0.0.1:8081/work")
    parser.add_argument("--mode", default="adaptive")
    parser.add_argument("--phase", default="contention")
    parser.add_argument("--rps", type=float, default=20.0)
    parser.add_argument("--timeout", type=float, default=5.0)
    parser.add_argument("--out-csv", type=Path, default=None)
    parser.add_argument("--summary-csv", type=Path, default=None)
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    if args.role == "http":
        return run_http_server(args.app, args.host, args.port, args.work_iters)
    if args.role == "noisy":
        return run_noisy_worker(args.duration, args.batch_iters)
    return run_loadgen(
        url=args.url,
        app_name=args.app,
        mode=args.mode,
        phase=args.phase,
        rps=args.rps,
        duration=args.duration,
        timeout=args.timeout,
        out_csv=args.out_csv,
        summary_csv=args.summary_csv,
    )


if __name__ == "__main__":
    sys.exit(main())
