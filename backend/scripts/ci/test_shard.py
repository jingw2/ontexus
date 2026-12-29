"""Fail-closed pytest sharding by complete test file.

The plugin is opt-in. A workflow invocation supplies both shard options, while
subprocesses started by deterministic registry tests do not inherit pytest
plugin arguments and therefore run their requested tests normally.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

import pytest


@dataclass(frozen=True)
class ShardPlan:
    selected: tuple[object, ...]
    deselected: tuple[object, ...]
    loads: tuple[int, ...]


def partition_items(items: Iterable[object], shard_index: int, shard_count: int) -> ShardPlan:
    """Partition collected pytest items by file and preserve every item ID."""

    all_items = tuple(items)
    if shard_count < 1:
        raise ValueError("shard_count must be positive")
    if shard_index < 0 or shard_index >= shard_count:
        raise ValueError("shard_index is outside shard_count")

    by_file: dict[str, list[object]] = defaultdict(list)
    for item in all_items:
        by_file[str(Path(item.path))].append(item)

    loads = [0] * shard_count
    buckets: list[list[object]] = [[] for _ in range(shard_count)]
    for filename, file_items in sorted(by_file.items(), key=lambda pair: (-len(pair[1]), pair[0])):
        target = min(range(shard_count), key=lambda index: (loads[index], index))
        buckets[target].extend(file_items)
        loads[target] += len(file_items)

    selected = tuple(buckets[shard_index])
    deselected = tuple(item for index, bucket in enumerate(buckets) if index != shard_index for item in bucket)
    all_ids = Counter(item.nodeid for item in all_items)
    partition_ids = Counter(item.nodeid for item in (*selected, *deselected))
    if all_ids != partition_ids:
        raise AssertionError("pytest shard partition does not preserve exact node IDs")
    if not selected:
        raise AssertionError(f"pytest shard {shard_index} has no collected tests")
    return ShardPlan(selected=selected, deselected=deselected, loads=tuple(loads))


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("ci-shard")
    group.addoption("--ci-shard-index", action="store", type=int, default=None)
    group.addoption("--ci-shard-count", action="store", type=int, default=None)


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    shard_index = config.getoption("--ci-shard-index")
    shard_count = config.getoption("--ci-shard-count")
    if shard_index is None and shard_count is None:
        return
    if shard_index is None or shard_count is None:
        raise pytest.UsageError("--ci-shard-index and --ci-shard-count must be supplied together")
    plan = partition_items(items, shard_index, shard_count)
    config.hook.pytest_deselected(items=list(plan.deselected))
    items[:] = list(plan.selected)
    config._ci_shard_loads = plan.loads
