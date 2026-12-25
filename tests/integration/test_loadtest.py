import json
import os
import subprocess
import sys

import pytest

from chaospay.loadtest import OPERATIONS
from tests.conftest import ADMIN_TOKEN
from tests.servers import free_port


def _run(url: str, token: str = ADMIN_TOKEN) -> subprocess.CompletedProcess[str]:
    command = [
        *(sys.executable, "-m", "chaospay.cli", "loadtest", "--gateway-url", url),
        *("--concurrency", "2", "--duration", "1", "--warmup", "0.2", "--json"),
    ]
    env = {**os.environ, "CHAOSPAY_ADMIN_TOKEN": token}
    return subprocess.run(command, env=env, capture_output=True, text=True, timeout=60, check=False)


def test_load_test_measures_every_operation_and_checks_the_books(api_url: str) -> None:
    finished = _run(api_url)
    assert finished.returncode == 0, finished.stdout + finished.stderr
    result = json.loads(finished.stdout)
    assert result["errors"] == {}
    assert result["ledger_ok"] is True
    rows = {row["operation"]: row for row in result["latencies"]}
    assert set(OPERATIONS) < set(rows)
    for row in rows.values():
        assert row["requests"] > 0
        assert 0 < row["p50_ms"] <= row["p95_ms"] <= row["p99_ms"] <= row["max_ms"]


@pytest.mark.parametrize("problem", ["unreachable", "wrong token"])
def test_a_load_test_that_cannot_run_reports_no_numbers(api_url: str, problem: str) -> None:
    unreachable = f"http://127.0.0.1:{free_port()}"
    finished = _run(unreachable) if problem == "unreachable" else _run(api_url, "wrong-token")
    assert finished.returncode == 2
    assert finished.stdout == ""
    assert "error:" in finished.stderr
