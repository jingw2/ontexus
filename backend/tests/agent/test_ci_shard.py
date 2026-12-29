from collections import Counter
from types import SimpleNamespace

import pytest

from scripts.ci.test_shard import partition_items


def _items():
    return [
        SimpleNamespace(path="tests/agent/test_top.py", nodeid="tests/agent/test_top.py::test_a"),
        SimpleNamespace(path="tests/agent/test_top.py", nodeid="tests/agent/test_top.py::test_b"),
        SimpleNamespace(path="evals/test_top_level.py", nodeid="evals/test_top_level.py::test_c"),
        SimpleNamespace(path="tests/runtime/test_other.py", nodeid="tests/runtime/test_other.py::test_d"),
        SimpleNamespace(path="tests/runtime/test_other.py", nodeid="tests/runtime/test_other.py::test_e"),
    ]


def test_partition_preserves_exact_ids_and_keeps_files_together():
    items = _items()
    plans = [partition_items(items, index, 3) for index in range(3)]
    selected = [item for plan in plans for item in plan.selected]
    assert Counter(item.nodeid for item in selected) == Counter(item.nodeid for item in items)
    for plan in plans:
        selected_paths = {str(item.path) for item in plan.selected}
        deselected_paths = {str(item.path) for item in plan.deselected}
        assert selected_paths.isdisjoint(deselected_paths)
        assert selected_paths | deselected_paths == {str(item.path) for item in items}
        assert Counter(item.nodeid for item in (*plan.selected, *plan.deselected)) == Counter(
            item.nodeid for item in items
        )


def test_partition_rejects_invalid_shards():
    with pytest.raises(ValueError):
        partition_items(_items(), 0, 0)
    with pytest.raises(ValueError):
        partition_items(_items(), 3, 3)
