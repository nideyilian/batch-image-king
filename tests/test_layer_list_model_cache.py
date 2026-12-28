"""图层列表模型的展平缓存：既要快，更要对。

## 回归背景（2026-11-16）

杰哥反馈「图层选择、图层移动变得十分卡顿」。

cProfile 定位到 `LayerListModel.data()` **每读一个 role 就重建整棵图层树**：

    data() → _display_entries() → layer_tree.display_entries()
             ↑ 内部 group_map() + 两次全量遍历

实测 3 个图层时，选中一次 → `display_entries` 被调用 **14582 次**，
`is_layer_group` 87567 次，单次选中卡 **196ms**（正常应 <16ms = 60fps）。

修法：加展平缓存 `_entries_cache`，只在结构变化时失效。

## ⚠️ 缓存最容易出的错是「该失效没失效」

那类 bug 比卡顿更难查：图层面板看着"没反应"或显示旧顺序，
日志一切正常。所以本文件的重点是**正确性**，不是性能：

1. 图层增删后必须能看到新结构
2. 图层排序后顺序必须更新
3. 组展开/折叠后层级必须变化
4. 换文档后必须重建
5. 只改属性（改名/显隐/选中）不该丢结构

性能断言只放一条兜底（防止有人把缓存删了）。
"""
from __future__ import annotations

import os
from pathlib import Path
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from app.models.document import Document
from app.qml.viewmodels.layer_list_model import LayerListModel


def _document_with_layers(count: int = 3) -> Document:
    document = Document()
    document.create_new(400, 300)
    document._history_manager.clear()
    for i in range(count):
        document.add_layer(f"图层{i}", 10, 10 + i * 20, 80, 60, image_source=None)
    return document


def _names(model: LayerListModel) -> list[str]:
    return [
        model.data(model.index(row, 0), Qt.DisplayRole)
        for row in range(model.rowCount())
    ]


from PySide6.QtCore import Qt  # noqa: E402 - 放在 helper 之后避免与 qapp fixture 顺序冲突


# ---------------------------------------------------------------------------
# 正确性：该失效的时候必须失效
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_cache_reflects_new_layer(qapp):
    """新增图层后必须立刻可见 —— 缓存不能挡住新结构。"""
    document = _document_with_layers(2)
    model = LayerListModel(document)

    before = _names(model)
    assert len(before) == 2

    document.add_layer("新图层", 10, 10, 60, 60, image_source=None)
    model.reset_from_document()

    after = _names(model)
    assert len(after) == 3, f"新增图层后面板应显示 3 行，实际 {len(after)}：{after}"
    assert "新图层" in after


@pytest.mark.unit
def test_cache_reflects_deleted_layer(qapp):
    """删除图层后行数必须减少。"""
    document = _document_with_layers(3)
    model = LayerListModel(document)
    assert len(_names(model)) == 3

    del document.layers[0]
    model.reset_from_document()

    assert len(_names(model)) == 2


@pytest.mark.unit
def test_cache_reflects_reorder(qapp):
    """排序后顺序必须更新（这是最容易被缓存挡住的一类）。"""
    document = _document_with_layers(3)
    model = LayerListModel(document)

    before = _names(model)
    document.layers.reverse()
    model.reset_from_document()
    after = _names(model)

    assert after == list(reversed(before)), f"排序后顺序不对：{before} -> {after}"


@pytest.mark.unit
def test_cache_reflects_group_expand_collapse(qapp):
    """组的展开/折叠会改变行数，缓存必须跟着变。"""
    from app.models.layer_group import LayerGroup
    from app.utils.layer_tree import set_parent_group_id

    document = Document()
    document.create_new(400, 300)
    document._history_manager.clear()
    group = LayerGroup(name="组A")
    document.layers.append(group)
    child = document.add_layer("子层", 10, 10, 50, 50, image_source=None)
    # set_parent_group_id 是 layer_tree 里的模块级函数（Layer 上没有同名方法）
    set_parent_group_id(child, group.group_id)

    model = LayerListModel(document)
    expanded_rows = model.rowCount()

    group.expanded = False
    model.reset_from_document()
    collapsed_rows = model.rowCount()

    assert collapsed_rows < expanded_rows, (
        f"折叠后行数应减少：展开 {expanded_rows} -> 折叠 {collapsed_rows}"
    )

    group.expanded = True
    model.reset_from_document()
    assert model.rowCount() == expanded_rows, "重新展开后行数应恢复"


@pytest.mark.unit
def test_cache_reset_on_document_switch(qapp):
    """换文档必须重建展平结果。"""
    a = _document_with_layers(2)
    b = _document_with_layers(5)
    model = LayerListModel(a)
    assert model.rowCount() == 2

    model.set_document(b)
    assert model.rowCount() == 5, "换文档后行数应跟随新文档"


@pytest.mark.unit
def test_property_change_keeps_structure(qapp):
    """只改名字/显隐不该改变行数（缓存应命中，但不影响正确性）。"""
    document = _document_with_layers(3)
    model = LayerListModel(document)
    rows_before = model.rowCount()

    document.layers[0].name = "改了名"
    model.reset_from_document()

    assert model.rowCount() == rows_before
    names = _names(model)
    assert "改了名" in names, f"改名后面板应显示新名字：{names}"


# ---------------------------------------------------------------------------
# 性能：缓存真的生效
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_display_entries_is_cached(qapp):
    """连续读取多行不应反复重建展平结果。

    用 `layer_tree.display_entries` 的调用次数做计数 —— 这是缓存的直接证据。
    """
    import app.utils.layer_tree as layer_tree_module

    document = _document_with_layers(6)
    model = LayerListModel(document)
    # 先跑一次建立缓存
    model.rowCount()

    calls = {"n": 0}
    original = layer_tree_module.display_entries

    def counting(nodes):
        calls["n"] += 1
        return original(nodes)

    layer_tree_module.display_entries = counting
    try:
        # 模拟 QML 读所有行所有 role
        for row in range(model.rowCount()):
            for role in (
                Qt.DisplayRole,
                LayerListModel.TypeNameRole,
                LayerListModel.GlyphRole,
                LayerListModel.ShownRole,
                LayerListModel.DepthRole,
            ):
                model.data(model.index(row, 0), role)
    finally:
        layer_tree_module.display_entries = original

    assert calls["n"] == 0, (
        f"缓存命中时不该再调 display_entries，实际调了 {calls['n']} 次"
    )
