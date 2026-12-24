"""The headline claim: the buggy shop is caught, the correct one passes, books balance."""

import json
import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

import pytest

from chaospay.chaos import SCENARIOS
from chaospay.config import Settings
from chaospay.runner.suite import FORGED
from tests.conftest import ADMIN_TOKEN
from tests.servers import free_port, serve

FAULTY = [name for name in (*SCENARIOS, FORGED) if name != "happy_path"]


@pytest.fixture
def worker_process(settings: Settings) -> Iterator[None]:
    env = {
        **os.environ,
        "CHAOSPAY_DATABASE_URL": settings.database_url.get_secret_value(),
        "CHAOSPAY_ADMIN_TOKEN": ADMIN_TOKEN,
        "CHAOSPAY_WEBHOOK_ALLOWED_HOSTS": "127.0.0.1",
        "CHAOSPAY_WORKER_POLL_INTERVAL_S": "0.05",
    }
    command = [sys.executable, "-m", "chaospay.cli", "worker"]
    process = subprocess.Popen(command, env=env, stderr=subprocess.DEVNULL)
    yield
    process.kill()
    process.wait()


def _run(
    api_url: str, kind: str, tmp_path: Path, scenarios: list[str], monkeypatch: pytest.MonkeyPatch
) -> tuple[subprocess.CompletedProcess[str], dict[str, Any]]:
    monkeypatch.setenv("SHOP_GATEWAY_URL", api_url)
    from shops import buggy, common, correct  # noqa: PLC0415  # reads the variable set above

    app = common.create_app(buggy.BuggyShop if kind == "buggy" else correct.CorrectShop)
    report, junit = tmp_path / "report.json", tmp_path / "junit.xml"
    with serve(app, free_port()) as shop_url:
        command = [
            *(sys.executable, "-m", "chaospay.cli", "test", "--gateway-url", api_url),
            *("--shop-url", shop_url, "--name", kind, "--seed", "7"),
            *("--json", str(report), "--junit", str(junit)),
            *(part for name in scenarios for part in ("--scenario", name)),
        ]
        env = {**os.environ, "CHAOSPAY_ADMIN_TOKEN": ADMIN_TOKEN}
        finished = subprocess.run(
            command, env=env, capture_output=True, text=True, timeout=180, check=False
        )
    assert report.exists(), finished.stdout + finished.stderr
    assert ET.parse(junit).getroot().get("tests") == str(len(scenarios))  # noqa: S314
    loaded: dict[str, Any] = json.loads(report.read_text())
    return finished, loaded


@pytest.mark.usefixtures("worker_process")
@pytest.mark.parametrize("scenario", FAULTY)
def test_buggy_shop_fails(
    api_url: str, tmp_path: Path, scenario: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    finished, report = _run(api_url, "buggy", tmp_path, [scenario], monkeypatch)
    [result] = report["results"]
    assert finished.returncode == 1, finished.stdout + finished.stderr
    assert result["findings"]
    assert result["ledger_balanced"] is True


@pytest.mark.usefixtures("worker_process")
@pytest.mark.parametrize("scenario", [*SCENARIOS, FORGED])
def test_correct_shop_passes(
    api_url: str, tmp_path: Path, scenario: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    finished, report = _run(api_url, "correct", tmp_path, [scenario], monkeypatch)
    [result] = report["results"]
    assert finished.returncode == 0, finished.stdout + finished.stderr
    assert result["ledger_balanced"] is True
    if scenario not in {"happy_path", FORGED}:
        assert sum(result["faults"].values()) > 0


@pytest.mark.usefixtures("worker_process")
def test_buggy_shop_looks_fine_when_nothing_goes_wrong(
    api_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    finished, _ = _run(api_url, "buggy", tmp_path, ["happy_path"], monkeypatch)
    assert finished.returncode == 0, finished.stdout + finished.stderr


def test_unreachable_shop_is_an_error_not_a_verdict(api_url: str) -> None:
    command = [
        *(sys.executable, "-m", "chaospay.cli", "test", "--gateway-url", api_url),
        *("--shop-url", f"http://127.0.0.1:{free_port()}", "--scenario", "happy_path"),
    ]
    env = {**os.environ, "CHAOSPAY_ADMIN_TOKEN": ADMIN_TOKEN}
    finished = subprocess.run(
        command, env=env, capture_output=True, text=True, timeout=60, check=False
    )
    assert finished.returncode == 2, finished.stdout + finished.stderr
