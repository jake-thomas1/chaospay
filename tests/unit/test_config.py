"""Configuration mistakes must be explained without printing any secret."""

import os
import subprocess
import sys

import pytest

SECRET = "hunter2-do-not-print"


@pytest.mark.parametrize(
    "variables",
    [
        {"CHAOSPAY_ADMIN_TOKEN": SECRET},  # the database URL is missing
        {
            "CHAOSPAY_ADMIN_TOKEN": SECRET[:10],
            "CHAOSPAY_DATABASE_URL": f"postgresql://{SECRET}@h/d",
        },
        {
            "CHAOSPAY_ADMIN_TOKEN": SECRET,
            "CHAOSPAY_DATABASE_URL": f"postgresql://u:{SECRET}@h/d",
            "CHAOSPAY_WEBHOOK_MAX_ATTEMPTS": "many",
        },
    ],
)
def test_bad_settings_do_not_print_secrets(variables: dict[str, str]) -> None:
    env = {k: v for k, v in os.environ.items() if not k.startswith("CHAOSPAY_")}
    finished = subprocess.run(
        [sys.executable, "-m", "chaospay.cli", "migrate"],
        env={**env, **variables},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    output = finished.stdout + finished.stderr
    assert finished.returncode == 2, output
    assert SECRET[:10] not in output
    assert "CHAOSPAY_" in output  # names the setting to fix
    assert "Traceback" not in output
