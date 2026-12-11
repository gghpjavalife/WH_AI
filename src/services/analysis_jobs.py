"""Background execution for scoped workspace AI requests."""

from concurrent.futures import Future, ThreadPoolExecutor
from collections.abc import Callable
from functools import partial
from typing import Any

_ANALYSIS_EXECUTOR = ThreadPoolExecutor(
    max_workers=4,
    thread_name_prefix="portfolio-analysis",
)


def submit_analysis_task(
    function: Callable[..., Any],
    *arguments: Any,
    **keyword_arguments: Any,
) -> Future:
    task = partial(function, *arguments, **keyword_arguments)
    return _ANALYSIS_EXECUTOR.submit(task)
