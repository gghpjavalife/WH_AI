"""Scheduled Modal producers for the Turso-backed equity scanner."""

from __future__ import annotations

import sys
from datetime import datetime
from zoneinfo import ZoneInfo

import modal

APP_DIR = "/root/wh-ai"
IMAGE = (
    modal.Image.debian_slim(python_version="3.12")
    .pip_install_from_pyproject(
        "pyproject.toml",
        optional_dependencies=["modal-worker"],
    )
    .add_local_dir("src", remote_path=f"{APP_DIR}/src")
)
SECRETS = [modal.Secret.from_name("gghp-secrets")]
app = modal.App("gghp-market-pipeline")
IST = ZoneInfo("Asia/Kolkata")


def _job(function_name: str) -> None:
    sys.path.insert(0, f"{APP_DIR}/src")
    from services import pipeline_jobs

    getattr(pipeline_jobs, function_name)()


@app.function(
    image=IMAGE,
    secrets=SECRETS,
    schedule=modal.Cron("30 0 * * 1-5"),
    timeout=7_200,
)
def stage0_and_fundamentals() -> None:
    _job("execute_stage0_and_fundamentals_job")


@app.function(
    image=IMAGE,
    secrets=SECRETS,
    schedule=modal.Cron("*/3 3-10 * * 1-5"),
    timeout=1_200,
)
def full_universe_stage1_stage2() -> None:
    now = datetime.now(IST)
    if not (now.weekday() < 5 and (now.hour, now.minute) >= (9, 15) and (now.hour, now.minute) <= (15, 30)):
        return
    _job("execute_full_universe_stage1_stage2_job")


@app.function(
    image=IMAGE,
    secrets=SECRETS,
    schedule=modal.Cron("*/15 3-10 * * 1-5"),
    timeout=1_200,
)
def priority_stage3() -> None:
    now = datetime.now(IST)
    if not (now.weekday() < 5 and (now.hour, now.minute) >= (9, 15) and (now.hour, now.minute) <= (15, 30)):
        return
    _job("execute_priority_stage3_job")
