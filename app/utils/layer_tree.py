import logging

logger = logging.getLogger(__name__)
import copy
from typing import Dict, Iterable, List, Optional, Tuple

from app.models.layer_group import LayerGroup


def is_layer_group(node) -> bool:
    return isinstance(node, LayerGroup) or getattr(node, "is_layer_group", False) or getattr(node, "type", None) == "group"


def get_parent_group_id(layer) -> Optional[str]:
    value = getattr(layer, "parent_group_id", None)
    if value is None:
        value = getattr(layer, "_parent_group_id", None)
    return str(value) if value else None


def set_parent_group_id(layer, group_id: Optional[str]):
    value = str(group_id) if group_id else None
    try:
        setattr(layer, "parent_group_id", value)
    except Exception:
        logger.warning("静默异常已忽略: except in utils/layer_tree.py", exc_info=True)
        pass
    try:
        setattr(layer, "_parent_group_id", value)
    except Exception:
        logger.warning("静默异常已忽略: except in utils/layer_tree.py", exc_info=True)
        pass


def group_map(nodes: Iterable) -> Dict[str, LayerGroup]:
    return {
        str(node.group_id): node
        for node in nodes or []
        if is_layer_group(node) and getattr(node, "group_id", None)
    }


def is_effectively_visible(layer, nodes: Iterable) -> bool:
    if not getattr(layer, "visible", True):
        return False
    gid = get_parent_group_id(layer)
    if not gid:
        return True
    group = group_map(nodes).get(gid)
    return bool(getattr(group, "visible", True)) if group else True


def is_effectively_locked(layer, nodes: Iterable) -> bool:
    if getattr(layer, "locked", False):
        return True
    gid = get_parent_group_id(layer)
    if not gid:
        return False
    group = group_map(nodes).get(gid)
    return bool(getattr(group, "locked", False)) if group else False


def render_layers(nodes: Iterable) -> List:
    return [
        node for node in nodes or []
        if not is_layer_group(node) and is_effectively_visible(node, nodes)
    ]


def real_layers(nodes: Iterable, include_hidden: bool = True) -> List:
    layers = [node for node in nodes or [] if not is_layer_group(node)]
    if include_hidden:
        return layers
    return [node for node in layers if is_effectively_visible(node, nodes)]


def child_indices_for_group(nodes: Iterable, group_id: str, include_hidden: bool = True) -> List[int]:
    """Return direct child layer indices for a group in document order."""
    node_list = list(nodes or [])
    gid = str(group_id) if group_id else ""
    if not gid:
        return []
    result = []
    for idx, node in enumerate(node_list):
        if is_layer_group(node):
            continue
        if get_parent_group_id(node) != gid:
            continue
        if include_hidden or is_effectively_visible(node, node_list):
            result.append(idx)
    return result


def child_layers_for_group(nodes: Iterable, group_id: str, include_hidden: bool = True) -> List:
    node_list = list(nodes or [])
    return [node_list[idx] for idx in child_indices_for_group(node_list, group_id, include_hidden=include_hidden)]


def group_bounds(nodes: Iterable, group_or_id, include_hidden: bool = False) -> Optional[Tuple[int, int, int, int]]:
    """Return logical (left, top, right, bottom) bounds for a group's children."""
    node_list = list(nodes or [])
    group_id = getattr(group_or_id, "group_id", group_or_id)
    child_indices = child_indices_for_group(node_list, str(group_id), include_hidden=include_hidden)
    bounds = []
    for idx in child_indices:
        layer = node_list[idx]
        try:
            x = int(getattr(layer, "x", 0))
            y = int(getattr(layer, "y", 0))
            w = max(0, int(getattr(layer, "width", 0)))
            h = max(0, int(getattr(layer, "height", 0)))
        except Exception:
            logger.warning("静默异常已忽略: except in utils/layer_tree.py", exc_info=True)
            continue
        bounds.append((x, y, x + w, y + h))
    if not bounds:
        return None
    return (
        min(item[0] for item in bounds),
        min(item[1] for item in bounds),
        max(item[2] for item in bounds),
        max(item[3] for item in bounds),
    )


def expand_group_indices(nodes: Iterable, indices: Iterable[int], include_groups: bool = False) -> List[int]:
    """Expand selected group headers to their child layer indices."""
    node_list = list(nodes or [])
    result = []
    for idx in indices or []:
        if not (0 <= idx < len(node_list)):
            continue
        node = node_list[idx]
        if is_layer_group(node):
            if include_groups and idx not in result:
                result.append(idx)
            for child_idx in child_indices_for_group(node_list, getattr(node, "group_id", ""), include_hidden=True):
                if child_idx not in result:
                    result.append(child_idx)
        elif idx not in result:
            result.append(idx)
    return result


def display_entries(nodes: Iterable) -> List[Tuple[int, object, int]]:
    """Return (document index, node, depth) in panel top-to-bottom order."""
    node_list = list(nodes or [])
    entries: List[Tuple[int, object, int]] = []
    groups = group_map(node_list)
    children_by_group: Dict[str, List[Tuple[int, object]]] = {}
    for idx, node in enumerate(node_list):
        gid = get_parent_group_id(node)
        if gid and gid in groups:
            children_by_group.setdefault(gid, []).append((idx, node))

    for idx in range(len(node_list) - 1, -1, -1):
        node = node_list[idx]
        gid = get_parent_group_id(node)
        if gid and gid in groups:
            # Grouped children are emitted directly under their group header.
            continue
        entries.append((idx, node, 0))
        if is_layer_group(node) and getattr(node, "expanded", True):
            group_id = str(getattr(node, "group_id", "") or "")
            for child_idx, child in reversed(children_by_group.get(group_id, [])):
                entries.append((child_idx, child, 1))
    return entries


def serialize_layer_tree(nodes: Iterable, serialize_layer_func) -> List[dict]:
    """Serialize the linear runtime list into recursive group data.

    运行时是「扁平列表 + parent_group_id」，文件里是「嵌套树 + children」。
    转换规则：

    * 每个节点（图层**或组**）若有 ``parent_group_id`` 且父组存在，就挂到
      父组的 ``children`` 里；否则作为顶层元素。
    * 组的 ``children`` 顺序沿用运行时列表顺序。
    * ``parent_group_id`` 本身不写入文件 —— 嵌套结构已表达了这个关系。

    ⚠️ **组也可以属于另一个组。** 早期实现只把非组图层挂进 children，
    导致「组套组」在保存时层级丢失（内层组被当成顶层元素，读回后
    parent_group_id 全为 None）。这里显式处理了组的嵌套。
    """
    node_list = list(nodes or [])
    groups = group_map(node_list)

    # 第一遍：为每个组生成 dict（children 先留空），并记录它的父组
    group_data: Dict[str, dict] = {}
    group_parent: Dict[str, Optional[str]] = {}
    for node in node_list:
        if not is_layer_group(node):
            continue
        gid = str(getattr(node, "group_id", "") or "")
        if not gid:
            continue
        data = node.serialize() if hasattr(node, "serialize") else {}
        data["children"] = []
        group_data[gid] = data
        parent = get_parent_group_id(node)
        # 父组必须真实存在，否则视为顶层（避免悬挂引用）
        group_parent[gid] = parent if parent in groups else None

    # 第二遍：把每个节点挂到父组的 children，或作为顶层
    result: List[dict] = []
    for node in node_list:
        if is_layer_group(node):
            gid = str(getattr(node, "group_id", "") or "")
            if gid and gid in group_data:
                data = group_data[gid]
                parent = group_parent.get(gid)
                if parent:
                    group_data[parent]["children"].append(data)
                else:
                    result.append(data)
            else:
                # 组没有 group_id（理论上不会发生：LayerGroup 构造时用 uuid4 兜底）。
                # 保守处理：仍作为顶层输出，不退化成丢弃。
                data = node.serialize() if hasattr(node, "serialize") else {}
                data.setdefault("children", [])
                result.append(data)
            continue

        data = serialize_layer_func(node)
        data.pop("parent_group_id", None)
        data.pop("_parent_group_id", None)
        gid = get_parent_group_id(node)
        if gid and gid in groups:
            group_data[gid]["children"].append(data)
        else:
            # 无父组，或父组已不存在（悬挂引用）：作为顶层图层保留，不丢数据
            result.append(data)

    return result


def deserialize_layer_tree(layers_data: Iterable[dict], deserialize_layer_func, parent=None) -> List:
    """Flatten recursive group data into the runtime linear list.

    文件里是嵌套树，运行时是扁平列表 + ``parent_group_id``。这里递归展开：

    * 组本身先加入结果列表，再递归处理它的 children；
    * 每个直接子节点（**包括子组**）都会被打上 ``parent_group_id``；
    * 子组自己的 children 递归时挂到子组的 id 上，不是父组的。

    ⚠️ **必须支持组嵌套**：早期实现只对非组子节点调用
    ``deserialize_layer_func``，子组会被当成普通图层反序列化，类型退化成
    Image 且丢失 children。这里改为对所有子节点递归。
    """
    result: List = []

    def _walk(items: Iterable[dict], owner_group_id: Optional[str]) -> None:
        for item in items or []:
            if not isinstance(item, dict):
                continue
            if item.get("type") == "group":
                group = LayerGroup.deserialize(item, parent=parent)
                if owner_group_id:
                    set_parent_group_id(group, owner_group_id)
                result.append(group)
                # 递归处理该组的子节点，owner 改为自己的 group_id
                _walk(item.get("children", []) or [], group.group_id)
            else:
                layer = deserialize_layer_func(copy.deepcopy(item), parent=parent)
                if owner_group_id:
                    set_parent_group_id(layer, owner_group_id)
                result.append(layer)

    _walk(layers_data, None)
    return result