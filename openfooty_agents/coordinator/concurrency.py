"""Bounded concurrency helpers shared by the coordinator's audit paths."""
from __future__ import annotations

from collections import deque
from concurrent.futures import ThreadPoolExecutor
from typing import Callable, Iterable, Iterator, TypeVar

T = TypeVar("T")
R = TypeVar("R")


def map_bounded(function: Callable[[T], R], items: Iterable[T], bound: int) -> Iterator[R]:
    """Yield results in input order while keeping at most ``bound`` calls in flight."""
    if bound <= 1:
        for item in items:
            yield function(item)
        return
    with ThreadPoolExecutor(max_workers=bound) as pool:
        pending = deque()
        for item in items:
            pending.append(pool.submit(function, item))
            if len(pending) >= bound:
                yield pending.popleft().result()
        while pending:
            yield pending.popleft().result()
