"""画布拖动图层必须可撤销。

## 回归背景（2026-11-16）

杰哥反馈：「有些操作无法撤回」，具体是**在画布上拖动图层**，
现象是**撤销菜单是灰的**（`canUndo == False`，不是"点了没效果"）。

### 根因：两段逻辑对「值已经一样了」的处理撞在一起

1. 拖动过程中 `previewLiveGeometry()` 每帧把几何写进图层（**故意不写历史**，
   否则每帧一条会把撤销栈撑爆）
2. 松手时 `commitTransform()` → `applySelectedGeometry()` → `_set_layer_attrs`，
   而后者有：

   ```python
   effective_changes = {k: v for k, v in changes.items()
                        if getattr(layer, k) != v}
   if not effective_changes:
       return True        # 值已相同 → 直接返回，历史一条都不写
   ```

   拖动中值已经是终点了，所以这里判定"没变化"，**最终状态从未落进历史**。

实测复现：起始 x=10，拖到 x=90，`get_history_count()` 仍是 **0**，`canUndo=False`。

### 修法

* `previewLiveGeometry()` 首次调用时补一份「拖动前」基线，
  用 `_geometry_gesture_baseline_done` 标记本轮手势是否已记过
* `applySelectedGeometry()` 写入后显式补一条最终状态
* `transformSelectedLayers()`（多选）在收尾时复位标记
* `resetGeometryGestureBaseline()` 供 QML 在 Esc 取消时复位

最终历史形如 `['拖动前', '画布变换图层']`，撤销一次回到拖动起点。

## 本文件锁什么

1. 单选拖动后能撤销，且撤销回到起点
2. 多选拖动后能撤销
3. 连续两次拖动可以分别撤销（标记要复位）
4. Esc 取消后重新拖动仍能撤销
5. 单纯单击（没有真正拖动）不该产生历史垃圾
"""
from __future__ import annotations

import os
from pathlib import Path
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from app.qml.preview_image_provider import PreviewImageProvider
from app.qml.viewmodels.workspace_view_model import WorkspaceViewModel


def _vm(layers=1):
    ws = WorkspaceViewModel(preview_provider=PreviewImageProvider(), auto_render=False)
    document = ws.document
    document.create_new(600, 400)
    for i in range(layers):
        document.add_layer(f"层{i}", 10 + i * 150, 10, 100, 60, image_source=None)
    document._history_manager.clear()
    return ws, document


def _geometry(document, index=0):
    layer = document.layers[index]
    return (
        int(getattr(layer, "x", 0)),
        int(getattr(layer, "y", 0)),
        int(getattr(layer, "width", 0)),
        int(getattr(layer, "height", 0)),
    )


def _drag(ws, frames, final):
    """模拟一次完整拖动：若干帧实时预览 + 一次最终落盘。"""
    for x, y, w, h in frames:
        ws.previewLiveGeometry(x, y, w, h)
    if ws.selectedLayerCount > 1:
        return ws.transformSelectedLayers(*final)
    return ws.applySelectedGeometry(*final)


# ---------------------------------------------------------------------------
# 核心：拖动可撤销
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_single_layer_drag_is_undoable(qapp):
    """单选拖动后，撤销必须可用并回到起点。

    这是本次 bug 的核心断言：修复前 `can_undo()` 为 False。
    """
    ws, document = _vm(1)
    ws.selectLayer(0)
    before = _geometry(document)

    _drag(
        ws,
        [(30, 10, 100, 60), (50, 10, 100, 60), (70, 10, 100, 60)],
        (90, 10, 100, 60),
    )

    assert _geometry(document)[0] == 90, "拖动应先真实生效"
    assert document.can_undo() is True, (
        "拖动画布图层后必须可撤销（修复前这里是 False）"
    )

    document.undo()
    assert _geometry(document) == before, "撤销一次应回到拖动起点"


@pytest.mark.unit
def test_history_contains_baseline_and_final(qapp):
    """历史应包含「拖动前」和最终状态两条。"""
    ws, document = _vm(1)
    ws.selectLayer(0)

    _drag(ws, [(40, 10, 100, 60)], (60, 10, 100, 60))

    actions = document._history_manager.get_history_info()
    assert len(actions) >= 2, f"拖动应至少留 2 条历史，实际 {actions}"
    assert "拖动前" in actions


@pytest.mark.unit
def test_multi_layer_drag_is_undoable(qapp):
    """多选拖动（transformSelectedLayers）同样可撤销。"""
    ws, document = _vm(2)
    ws.selectLayer(0)
    ws.selectLayerWithModifiers(1, True, False)
    assert ws.selectedLayerCount == 2

    before = [_geometry(document, i) for i in range(2)]
    _drag(
        ws,
        [(30, 10, 250, 60), (50, 10, 250, 60)],
        (70, 10, 250, 60),
    )
    after = [_geometry(document, i) for i in range(2)]
    assert after != before, "多选拖动应先真实生效"

    assert document.can_undo() is True, "多选拖动后必须可撤销"
    document.undo()
    assert [_geometry(document, i) for i in range(2)] == before


@pytest.mark.unit
def test_two_consecutive_drags_undo_separately(qapp):
    """连续两次拖动应能分别撤销 —— 手势基线标记必须复位。"""
    ws, document = _vm(1)
    ws.selectLayer(0)
    start = _geometry(document)

    # 第一次拖到 50
    _drag(ws, [(30, 10, 100, 60), (50, 10, 100, 60)], (50, 10, 100, 60))
    assert _geometry(document)[0] == 50

    # 第二次拖到 90（不手动复位，靠 applySelectedGeometry 自动复位）
    _drag(ws, [(70, 10, 100, 60), (90, 10, 100, 60)], (90, 10, 100, 60))
    assert _geometry(document)[0] == 90

    document.undo()
    assert _geometry(document)[0] == 50, "撤销一次应回到第一次拖动终点"
    document.undo()
    assert _geometry(document) == start, "再撤销应回到最初起点"


@pytest.mark.unit
def test_cancel_then_drag_is_still_undoable(qapp):
    """Esc 取消拖动后，下一次拖动仍必须可撤销。"""
    ws, document = _vm(1)
    ws.selectLayer(0)
    start = _geometry(document)

    # 拖到一半按 Esc
    ws.previewLiveGeometry(60, 10, 100, 60)
    ws.resetGeometryGestureBaseline()
    ws.restoreSelectedGeometry(*start)

    # 重新拖
    _drag(ws, [(40, 10, 100, 60), (70, 10, 100, 60)], (80, 10, 100, 60))
    assert _geometry(document)[0] == 80

    assert document.can_undo() is True, "取消后重拖仍要能撤销"
    document.undo()
    assert _geometry(document) == start


@pytest.mark.unit
def test_click_without_drag_does_not_pollute_history(qapp):
    """单纯单击（没有 previewLiveGeometry）不该产生历史垃圾。

    `applySelectedGeometry` 只有在「本轮手势记过基线」时才补快照，
    所以程序化/单击路径不会塞空操作进撤销栈。
    """
    ws, document = _vm(1)
    ws.selectLayer(0)
    depth_before = document._history_manager.get_history_count()

    # 直接调 applySelectedGeometry（没有前置 previewLiveGeometry）
    ws.applySelectedGeometry(10, 10, 100, 60)  # 参数与现状完全一致

    assert document._history_manager.get_history_count() == depth_before, (
        "没有真实拖动时不该新增历史"
    )


@pytest.mark.unit
def test_drag_keeps_view_transform_unaffected(qapp):
    """拖动 + 撤销不该改变缩放/平移（与 test_undo_keeps_view_transform 呼应）。"""
    ws, document = _vm(1)
    ws.selectLayer(0)

    _drag(ws, [(40, 10, 100, 60), (70, 10, 100, 60)], (90, 10, 100, 60))

    document.view_settings["zoom_factor"] = 2.0
    document.view_settings["offset_x"] = -100
    document.view_settings["offset_y"] = 50

    document.undo()

    assert document.view_settings["zoom_factor"] == 2.0
    assert document.view_settings["offset_x"] == -100
    assert document.view_settings["offset_y"] == 50
