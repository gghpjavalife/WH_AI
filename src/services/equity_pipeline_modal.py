"""Modal schedules for the Turso-backed equity scanner producer."""

from __future__ import annotations

import sys

import modal


_APP_DIR = "/root/wh-ai"
_IMAGE = (
    modal.Image.debian_slim(python_version="3.12")
    .add_local_dir("src", remote_path=f"{_APP_DIR}/src")
    .add_local_file("pyproject.toml", remote_path=f"{_APP_DIR}/pyproject.toml")
    .pip_install_from_pyproject(
        f"{_APP_DIR}/pyproject.toml",
        optional_dependencies=["modal-worker"],
    )
)
_SECRETS = [modal.Secret.from_name("equity-pipeline-secrets")]
app = modal.App("wh-ai-equity-pipeline")


@app.function(
    image=_IMAGE,
    secrets=_SECRETS,
    schedule=modal.Cron("30 12 * * 1-5"),
    timeout=7_200,
)
def refresh_equity_scanner() -> None:
    sys.path.insert(0, f"{_APP_DIR}/src")
    from services.equity_pipeline_job import run_pipeline

    run_pipeline()
