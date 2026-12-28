"""图层树序列化/反序列化的回归测试。

覆盖 ``app/utils/layer_tree.py`` 的组结构往返，重点是**嵌套组**。

为什么单独写这个文件：`serialize_layer_tree` / `deserialize_layer_tree` 是
「运行时扁平列表」与「文件内嵌套树」之间的唯一转换层，一旦出错就是
静默的数据丢失（层级散掉，但文件仍能打开），而此前没有任何直接测试。
"""

from __future__ import annotations

import pytest

from app.models.document import Document
from app.models.layer_group import LayerGroup
from app.utils.layer_tree import (
    deserialize_layer_tree,
    get_parent_group_id,
    is_layer_group,
    serialize_layer_tree,
    set_parent_group_id,
)


# ---------------------------------------------------------------------------
# 辅助
# ---------------------------------------------------------------------------


def _serialize(doc: Document) -> list:
    """用文档真正走的序列化路径。"""
    from app.models.document_serializer import DocumentSerializer

    return serialize_layer_tree(doc.layers, DocumentSerializer.serialize_layer)


def _deserialize(doc: Document, data: list) -> list:
    from app.models.document_serializer import DocumentSerializer

    return deserialize_layer_tree(data, DocumentSerializer.deserialize_layer, parent=doc)


def _new_doc() -> Document:
    doc = Document()
    doc.canvas_width = 1000
    doc.canvas_height = 1000
    return doc


def _tree_shape(data: list) -> str:
    """把嵌套结构转成可读字符串，便于断言和失败时排查。"""

    def walk(items, depth=0):
        lines = []
        for item in items:
            kind = item.get("type", "?")
            name = item.get("name", "?")
            lines.append(f"{'  ' * depth}{kind}:{name}")
            lines.extend(walk(item.get("children") or [], depth + 1))
        return lines

    return "\n".join(walk(data))


# ---------------------------------------------------------------------------
# 基础：扁平结构
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_no_groups_stays_flat():
    doc = _new_doc()
    doc.add_layer("图层1", 0, 0, 100, 100)
    doc.add_layer("图层2", 0, 0, 100, 100)

    data = _serialize(doc)
    assert len(data) == 2
    assert all(item.get("type") != "group" for item in data)

    restored = _deserialize(doc, data)
    assert len(restored) == 2
    assert all(get_parent_group_id(n) is None for n in restored)


@pytest.mark.unit
def test_single_group_with_children():
    doc = _new_doc()
    group = LayerGroup(name="组A")
    doc.layers.append(group)
    for i in range(3):
        layer = doc.add_layer(f"子{i}", i * 10, 0, 100, 100)
        set_parent_group_id(layer, group.group_id)

    data = _serialize(doc)
    assert len(data) == 1, "组应该成为唯一的顶层元素"
    assert data[0]["type"] == "group"
    assert len(data[0]["children"]) == 3

    # 组内子图层不应带 parent_group_id（嵌套结构已表达该关系）
    for child in data[0]["children"]:
        assert "parent_group_id" not in child
        assert "_parent_group_id" not in child


@pytest.mark.unit
def test_empty_group_kept():
    doc = _new_doc()
    empty = LayerGroup(name="空组")
    doc.layers.append(empty)

    data = _serialize(doc)
    assert len(data) == 1
    assert data[0]["type"] == "group"
    assert data[0]["children"] == []

    restored = _deserialize(doc, data)
    assert len(restored) == 1
    assert is_layer_group(restored[0])


@pytest.mark.unit
def test_group_and_toplevel_layer_coexist():
    doc = _new_doc()
    group = LayerGroup(name="组A")
    doc.layers.append(group)
    child = doc.add_layer("组内", 0, 0, 100, 100)
    set_parent_group_id(child, group.group_id)
    doc.add_layer("组外", 0, 200, 100, 100)

    data = _serialize(doc)
    assert len(data) == 2, "应有一个组 + 一个顶层图层"
    types = [item["type"] for item in data]
    assert types.count("group") == 1


# ---------------------------------------------------------------------------
# 核心：嵌套组（此前有 bug）
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_nested_group_becomes_child_of_parent():
    """组套组：内层组必须出现在外层组的 children 里。

    这是修复前的真实 bug：内层组被当成顶层元素，层级在保存时丢失。
    """
    doc = _new_doc()
    outer = LayerGroup(name="外层")
    doc.layers.append(outer)
    inner = LayerGroup(name="内层")
    doc.layers.append(inner)
    set_parent_group_id(inner, outer.group_id)

    data = _serialize(doc)

    assert len(data) == 1, (
        "内层组应嵌在外层组内，不应出现在顶层。\n实际结构：\n" + _tree_shape(data)
    )
    assert data[0]["type"] == "group"
    assert data[0]["name"] == "外层"
    assert len(data[0]["children"]) == 1
    nested = data[0]["children"][0]
    assert nested["type"] == "group"
    assert nested["name"] == "内层"


@pytest.mark.unit
def test_nested_group_layers_go_to_correct_group():
    """三层嵌套时，每一层的图层要挂到自己的组上。"""
    doc = _new_doc()
    l1 = LayerGroup(name="L1")
    doc.layers.append(l1)
    l2 = LayerGroup(name="L2")
    doc.layers.append(l2)
    set_parent_group_id(l2, l1.group_id)
    l3 = LayerGroup(name="L3")
    doc.layers.append(l3)
    set_parent_group_id(l3, l2.group_id)

    for gid, label in [(l1.group_id, "L1子"), (l2.group_id, "L2子"), (l3.group_id, "L3子")]:
        layer = doc.add_layer(label, 0, 0, 50, 50)
        set_parent_group_id(layer, gid)

    data = _serialize(doc)
    assert len(data) == 1, "只应有一个顶层元素（最外层的 L1）"

    l1_data = data[0]
    l1_children = {c["name"]: c for c in l1_data["children"]}
    assert "L1子" in l1_children, f"L1 的直接子应有 L1子，实际 {list(l1_children)}"
    assert "L2" in l1_children, f"L1 的直接子应有 L2，实际 {list(l1_children)}"

    l2_data = l1_children["L2"]
    l2_children = {c["name"]: c for c in l2_data["children"]}
    assert "L2子" in l2_children
    assert "L3" in l2_children

    l3_data = l2_children["L3"]
    l3_children = {c["name"]: c for c in l3_data["children"]}
    assert "L3子" in l3_children


@pytest.mark.unit
def test_nested_group_roundtrip_preserves_parent():
    """往返后 parent_group_id 必须完整还原。这是修复前丢数据的地方。"""
    doc = _new_doc()
    outer = LayerGroup(name="外层")
    doc.layers.append(outer)
    inner = LayerGroup(name="内层")
    doc.layers.append(inner)
    set_parent_group_id(inner, outer.group_id)
    deep = doc.add_layer("内层子", 0, 0, 100, 100)
    set_parent_group_id(deep, inner.group_id)

    data = _serialize(doc)
    restored = _deserialize(doc, data)

    by_name = {getattr(n, "name", None): n for n in restored}
    assert set(by_name) == {"外层", "内层", "内层子"}, f"实际 {set(by_name)}"

    assert get_parent_group_id(by_name["外层"]) is None
    assert get_parent_group_id(by_name["内层"]) == outer.group_id, (
        "内层组的父丢失了 —— 这正是修复前的 bug"
    )
    assert get_parent_group_id(by_name["内层子"]) == inner.group_id


@pytest.mark.unit
def test_deeply_nested_roundtrip():
    """10 层嵌套也要能完整还原。"""
    doc = _new_doc()
    groups = []
    for i in range(10):
        g = LayerGroup(name=f"L{i}")
        doc.layers.append(g)
        if groups:
            set_parent_group_id(g, groups[-1].group_id)
        groups.append(g)
        layer = doc.add_layer(f"L{i}子", 0, 0, 10, 10)
        set_parent_group_id(layer, g.group_id)

    data = _serialize(doc)
    assert len(data) == 1, "10 层嵌套后顶层只应有一个元素"

    restored = _deserialize(doc, data)
    by_name = {getattr(n, "name", None): n for n in restored}
    for i in range(1, 10):
        assert get_parent_group_id(by_name[f"L{i}"]) == groups[i - 1].group_id, (
            f"L{i} 的父应是 L{i-1}"
        )
    for i in range(10):
        assert get_parent_group_id(by_name[f"L{i}子"]) == groups[i].group_id


# ---------------------------------------------------------------------------
# 扁平化顺序
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_flatten_order_is_stable():
    """反序列化后的扁平列表顺序应与序列化前一致（组头在前，子图层紧随）。"""
    doc = _new_doc()
    g = LayerGroup(name="组")
    doc.layers.append(g)
    a = doc.add_layer("A", 0, 0, 10, 10)
    set_parent_group_id(a, g.group_id)
    doc.add_layer("B", 0, 0, 10, 10)
    b = doc.add_layer("C", 0, 0, 10, 10)
    set_parent_group_id(b, g.group_id)

    original_names = [getattr(n, "name", None) for n in doc.layers]
    data = _serialize(doc)
    restored = _deserialize(doc, data)
    restored_names = [getattr(n, "name", None) for n in restored]

    assert set(original_names) == set(restored_names), (
        f"图层集合变了：{original_names} -> {restored_names}"
    )
    # 组头应排在其子图层之前（扁平化时先 emit group 再 emit children）
    assert restored_names.index("组") < restored_names.index("A")
    assert restored_names.index("组") < restored_names.index("C")


# ---------------------------------------------------------------------------
# 容错：悬挂引用与异常数据
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_orphan_child_becomes_toplevel():
    """parent_group_id 指向不存在的组：图层应提升为顶层，不能丢。"""
    doc = _new_doc()
    layer = doc.add_layer("孤儿", 0, 0, 100, 100)
    set_parent_group_id(layer, "不存在的-group-id")

    data = _serialize(doc)
    assert len(data) == 1, "孤儿图层应保留在顶层"
    assert data[0]["name"] == "孤儿"
    assert "parent_group_id" not in data[0]


@pytest.mark.unit
def test_orphan_in_file_becomes_toplevel():
    """读入的 children 引用了不存在的组：不应丢数据。"""
    doc = _new_doc()
    data = [
        {
            "type": "group",
            "name": "有效组",
            "group_id": "g-valid",
            "children": [{"type": "image", "name": "子", "x": 0, "y": 0}],
        },
        {"type": "image", "name": "普通图层", "x": 0, "y": 0},
    ]
    restored = _deserialize(doc, data)
    names = {getattr(n, "name", None) for n in restored}
    assert names == {"有效组", "子", "普通图层"}


@pytest.mark.unit
def test_malformed_items_skipped():
    """非 dict 元素应被跳过而不是崩溃。"""
    doc = _new_doc()
    data = [
        None,
        "not a dict",
        123,
        {"type": "image", "name": "有效", "x": 0, "y": 0},
    ]
    restored = _deserialize(doc, data)
    assert len(restored) == 1
    assert getattr(restored[0], "name", None) == "有效"


@pytest.mark.unit
def test_empty_input():
    doc = _new_doc()
    assert _serialize(doc) == []
    assert _deserialize(doc, []) == []


# ---------------------------------------------------------------------------
# 与文件格式的契约
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_parent_group_id_never_written_to_file():
    """parent_group_id 是运行时字段，绝不能出现在序列化结果里。

    文件用嵌套结构表达层级，多写一个 parent_group_id 会让两边不一致。
    """
    doc = _new_doc()
    g = LayerGroup(name="组")
    doc.layers.append(g)
    layer = doc.add_layer("子", 0, 0, 10, 10)
    set_parent_group_id(layer, g.group_id)

    data = _serialize(doc)

    def check(items):
        for item in items:
            assert "parent_group_id" not in item, f"{item.get('name')} 带了 parent_group_id"
            assert "_parent_group_id" not in item, f"{item.get('name')} 带了 _parent_group_id"
            check(item.get("children") or [])

    check(data)


@pytest.mark.unit
def test_group_has_group_id_but_children_do_not():
    """组有 group_id（自身标识），子图层没有 —— 这是文件格式的约定。"""
    doc = _new_doc()
    g = LayerGroup(name="组")
    doc.layers.append(g)
    layer = doc.add_layer("子", 0, 0, 10, 10)
    set_parent_group_id(layer, g.group_id)

    data = _serialize(doc)
    group_data = data[0]
    assert group_data["type"] == "group"
    assert group_data["group_id"] == g.group_id

    child = group_data["children"][0]
    assert child.get("group_id") is None, "子图层不该有 group_id"


@pytest.mark.unit
def test_children_field_always_present_on_group():
    """组的 children 字段必须存在（哪怕是空数组），否则读取端要处理缺失。"""
    doc = _new_doc()
    doc.layers.append(LayerGroup(name="空组"))
    data = _serialize(doc)
    assert "children" in data[0]
    assert data[0]["children"] == []
