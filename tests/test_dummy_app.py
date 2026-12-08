"""Tests for demo_apps/dummy_app.py early-SIGTERM CSV flush and BrokenPipeError handling."""

from __future__ import annotations

import csv
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time
from urllib.request import urlopen

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from demo_apps.dummy_app import _WorkHandler, _WorkServer


def _start_test_server(work_iters: int = 1000) -> tuple[_WorkServer, threading.Thread, int]:
    server = _WorkServer(("127.0.0.1", 0), _WorkHandler, "app_test", work_iters)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    return server, thread, port


def test_loadgen_flushes_csv_on_early_sigterm(tmp_path: Path) -> None:
    server, thread, port = _start_test_server(work_iters=1000)
    out_csv = tmp_path / "requests.csv"
    summary_csv = tmp_path / "latency.csv"

    try:
        proc = subprocess.Popen(
            [
                sys.executable,
                str(PROJECT_ROOT / "demo_apps" / "dummy_app.py"),
                "--role",
                "loadgen",
                "--app",
                "app_blog",
                "--mode",
                "adaptive",
                "--phase",
                "pilot_contention",
                "--url",
                f"http://127.0.0.1:{port}/work?iters=1000",
                "--rps",
                "10",
                "--duration",
                "15",
                "--out-csv",
                str(out_csv),
                "--summary-csv",
                str(summary_csv),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

        # Wait until at least a couple of requests have had time to complete.
        with urlopen(f"http://127.0.0.1:{port}/health", timeout=2.0) as resp:
            assert resp.status == 200
        time.sleep(0.45)

        proc.send_signal(signal.SIGTERM)
        stdout, stderr = proc.communicate(timeout=5.0)
        assert proc.returncode == 0, f"stderr={stderr}"
        assert "BrokenPipeError" not in stderr
        assert "[adaptive/app_blog/pilot_contention]" in stdout

        assert out_csv.exists()
        assert summary_csv.exists()

        with out_csv.open("r", encoding="utf-8", newline="") as fh:
            req_rows = list(csv.DictReader(fh))
        with summary_csv.open("r", encoding="utf-8", newline="") as fh:
            sum_rows = list(csv.DictReader(fh))

        assert len(req_rows) >= 1
        assert len(req_rows) < 150  # Stopped early well before 15s * 10rps
        assert all(r["error"] == "0" for r in req_rows)
        assert len(sum_rows) == 1
        assert int(sum_rows[0]["requests"]) == len(req_rows)
        assert int(sum_rows[0]["errors"]) == 0
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def test_http_server_ignores_client_broken_pipe_cleanly() -> None:
    server, thread, port = _start_test_server(work_iters=50_000)
    try:
        # Start a slow /work request and close the client socket immediately to trigger
        # BrokenPipeError on server response write without crashing the server.
        import socket

        with socket.create_connection(("127.0.0.1", port), timeout=2.0) as sock:
            sock.sendall(b"GET /work?iters=50000 HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
            time.sleep(0.01)

        # Server must remain healthy and serve subsequent requests cleanly.
        with urlopen(f"http://127.0.0.1:{port}/health", timeout=2.0) as resp:
            assert resp.status == 200
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)
