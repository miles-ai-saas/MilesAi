"""``flow_runtime.subflow`` 包级懒加载导出。

``validate_subflow_references`` 会牵进 ``validate`` → ``resolve`` → 仓储契约；
用 ``__getattr__`` 延迟加载，纯运行期调用方（SubFlow/LoopNode）不必为此付导入成本。
懒导出最容易出的错是 ``__all__`` 与 ``__getattr__`` 不同步：``from x import *`` 或
静态分析成功、运行时 AttributeError。
"""

import pytest

import miles_ai.flow_runtime.subflow as pkg
from miles_ai.flow_runtime.constants import MAX_SUBFLOW_DEPTH as CONST_DEPTH
from miles_ai.flow_runtime.subflow import (
    MAX_SUBFLOW_DEPTH,
    build_child_context,
    resolve_subflow_graph,
    validate_subflow_references,
)


def test_all_names_resolve():
    for name in pkg.__all__:
        assert getattr(pkg, name) is not None, name


def test_public_exports_are_real_objects():
    assert MAX_SUBFLOW_DEPTH is CONST_DEPTH
    assert callable(build_child_context)
    assert callable(resolve_subflow_graph)
    assert callable(validate_subflow_references)


def test_unknown_attribute_raises_attribute_error():
    with pytest.raises(AttributeError):
        _ = pkg.not_a_thing


def test_private_name_is_not_exported():
    assert not any(name.startswith("_") for name in pkg.__all__)
