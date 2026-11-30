"""Bounded, order-preserving parallel map used by the Pass 1 and Pass 2 stages."""

from __future__ import annotations

import contextvars
import threading
from collections.abc import Callable, Iterable
from concurrent.futures import Future, ThreadPoolExecutor, wait


class _AbortedError(RuntimeError):
    """Internal marker for tasks skipped because a sibling task already failed."""


def ordered_parallel_map[T, R](
    fn: Callable[[T], R],
    items: Iterable[T],
    max_workers: int,
    before_task: Callable[[], None] | None = None,
) -> list[R]:
    """Apply ``fn`` to every item with at most ``max_workers`` threads; results keep item order.

    With ``max_workers <= 1`` (or a single item) the items run sequentially on the calling
    thread, which reproduces the legacy sequential behavior exactly. When a task fails, tasks
    that have not started are skipped and the earliest failure by item order is raised, so the
    outcome is deterministic. ``before_task`` runs at the start of each task (used for
    cooperative cancellation checks) and may raise.

    Each task runs in a copy of the caller's ``contextvars`` context, so job-scoped state (such
    as the Gemini job scope) is visible to worker threads.
    """
    materialized = list(items)
    if max_workers <= 1 or len(materialized) <= 1:
        return _run_sequentially(fn, materialized, before_task)

    abort = threading.Event()

    def guarded(item: T) -> R:
        if abort.is_set():
            raise _AbortedError("Skipped because another task failed.")
        try:
            if before_task is not None:
                before_task()
            return fn(item)
        except BaseException:
            # Signal siblings immediately instead of waiting for the done-callback.
            abort.set()
            raise

    futures: list[Future[R]] = []
    with ThreadPoolExecutor(
        max_workers=min(max_workers, len(materialized)),
        thread_name_prefix="va-parallel",
    ) as pool:
        for item in materialized:
            futures.append(pool.submit(contextvars.copy_context().run, guarded, item))
        wait(futures)

    return _collect_results(futures)


def ordered_lagged_map[T, R](
    fn: Callable[[T, list[R]], R],
    items: Iterable[T],
    max_workers: int,
    lag: int,
    before_task: Callable[[], None] | None = None,
) -> list[R]:
    """Like :func:`ordered_parallel_map`, but task ``i`` also receives the results of tasks
    ``0 .. i - lag`` in item order, waiting for them when they are still running.

    What a task sees depends only on ``lag``, never on thread scheduling, so the outcome is
    deterministic for a given ``lag``. The pool starts tasks in item order, so a task only waits
    on tasks that already started and the map cannot deadlock. A failed dependency fails its
    dependants; the earliest real failure by item order is raised.
    """
    materialized = list(items)
    step = max(1, lag)
    if max_workers <= 1 or len(materialized) <= 1:
        return _run_lagged_sequentially(fn, materialized, step, before_task)

    futures: list[Future[R]] = []
    done = [threading.Event() for _ in materialized]
    submitted = threading.Event()
    abort = threading.Event()

    def task(index: int) -> R:
        try:
            submitted.wait()
            if abort.is_set():
                raise _AbortedError("Skipped because another task failed.")
            if before_task is not None:
                before_task()
            visible = _visible_count(index, step)
            for event in done[:visible]:
                event.wait()
            prior = [futures[position].result() for position in range(visible)]
            return fn(materialized[index], prior)
        except BaseException:
            abort.set()
            raise
        finally:
            done[index].set()

    with ThreadPoolExecutor(
        max_workers=min(max_workers, len(materialized)),
        thread_name_prefix="va-parallel",
    ) as pool:
        for index in range(len(materialized)):
            futures.append(pool.submit(contextvars.copy_context().run, task, index))
        submitted.set()
        wait(futures)

    return _collect_results(futures)


def _run_lagged_sequentially[T, R](
    fn: Callable[[T, list[R]], R],
    items: list[T],
    lag: int,
    before_task: Callable[[], None] | None,
) -> list[R]:
    results: list[R] = []
    for index, item in enumerate(items):
        if before_task is not None:
            before_task()
        results.append(fn(item, results[: _visible_count(index, lag)]))
    return results


def _visible_count(index: int, lag: int) -> int:
    """Number of leading results task ``index`` may see: tasks ``0 .. index - lag``."""
    return max(0, index - lag + 1)


def _collect_results[R](futures: list[Future[R]]) -> list[R]:
    """Return results in item order, raising the earliest real (non-skip) failure."""
    for future in futures:
        error = None if future.cancelled() else future.exception()
        if error is not None and not isinstance(error, _AbortedError):
            raise error
    return [future.result() for future in futures]


def _run_sequentially[T, R](
    fn: Callable[[T], R],
    items: list[T],
    before_task: Callable[[], None] | None,
) -> list[R]:
    results: list[R] = []
    for item in items:
        if before_task is not None:
            before_task()
        results.append(fn(item))
    return results
