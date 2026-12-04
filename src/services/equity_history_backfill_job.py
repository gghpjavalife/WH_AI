"""Scheduled end-of-day candle backfill for the shared equity history cache."""

from __future__ import annotations

import time
from typing import Any
from uuid import uuid4

from services.stage0_bootstrap import (
    canonical_equity_instrument_key,
    read_stage0_cache,
    request_stage0_refresh,
)
from services.stage0_history_sync import sync_daily_history_sync
from services.stage_cache import acquire_pipeline_job, finish_pipeline_job
from core.config import configured_value


def run_history_backfill() -> dict[str, Any]:
    token = str(configured_value("UPSTOX_ANALYTICS_TOKEN", "") or "").strip()
    if not token:
        raise RuntimeError("UPSTOX_ANALYTICS_TOKEN is required for history backfill.")
    snapshot = read_stage0_cache()
    if not isinstance(snapshot, dict) or not snapshot.get("universe"):
        future = request_stage0_refresh(force=True, hydrate_fundamentals=False)
        if future is not None:
            future.result()
        snapshot = read_stage0_cache()
    if not isinstance(snapshot, dict) or not isinstance(snapshot.get("universe"), list):
        raise RuntimeError("The Stage 0 catalog is unavailable for history backfill.")
    keys = []
    seen_keys = set()
    for item in snapshot["universe"]:
        if not isinstance(item, dict):
            continue
        segment = str(item.get("segment") or "").strip().upper()
        key = canonical_equity_instrument_key(
            item.get("instrument_key") or item.get("key")
        )
        if key is None or key.split("|", 1)[0] != segment:
            continue
        if key not in seen_keys:
            keys.append(key)
            seen_keys.add(key)
    if not keys:
        raise RuntimeError("Stage 0 contains no equity keys to backfill.")
    return sync_daily_history_sync(keys, token)


def main() -> int:
    job_key = "equity_eod_history_backfill"
    owner = uuid4().hex
    acquired = acquire_pipeline_job(
        job_key, owner, time.time(), time.time() + 6 * 60 * 60
    )
    if acquired is not True:
        raise RuntimeError("Another worker owns the EOD history-backfill lease.")
    try:
        run_history_backfill()
    except Exception as error:
        finish_pipeline_job(
            job_key, owner, finished_at=time.time(), error=str(error)
        )
        raise
    finish_pipeline_job(job_key, owner, finished_at=time.time())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
