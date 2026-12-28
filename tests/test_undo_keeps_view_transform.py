"""撤销/重做不应该改变视图变换（缩放 / 平移）。

## 回归背景（2026-11-16）

杰哥反馈：「撤销会改变预览窗口视图位置」。

原因：`Document.save_state()` 把整个 `view_settings` 快照进历史，
而 `view_settings` 里混了两类东西：

* **文档级展示偏好**：`show_rulers` / `show_guides` / `horizontal_guides` /
  `vertical_guides` / `snap_to_guides` / `ruler_size` —— 属于文档内容，该随撤销恢复
* **纯交互态**：`zoom_factor` / `offset_x` / `offset_y` —— 属于「用户现在在看哪」

`_restore_state()` 里 `self.view_settings = copy.deepcopy(...)` 整体替换，
于是撤销一次图层改动，画布会连带缩放/平移到快照时刻的位置。用户感受就是
「撤销完画面跳到别处了」，还以为弄丢了东西。

修法（两层保险）：
1. 快照侧 `_strip_view_transform()` 剔除三个视图变换键
2. 恢复侧用 `update()` 只合并文档级键，**永不覆盖** zoom/offset

## 主流实现对照（这不是本项目独有的偏好）

* **Photoshop** —— History 面板不记录 Hand/Zoom 工具的状态，缩放是纯粹的
  view state，不进 undo stack
* **Figma** —— 撤销不改 viewport，滚动/缩放与文档编辑是两个独立的历史维度
* **GIMP** —— 缩放/滚动保存在独立的 View 状态，与 Image undo 分离

结论：文档 undo 只应还原"文档里有什么"，不应还原"用户正在看哪里"。
"""
from __future__ import annotations

from pathlib import Path
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from app.models.document import Document, _VIEW_TRANSFORM_KEYS, _strip_view_transform


@pytest.fixture()
def document(qapp):
    doc = Document()
    doc.create_new(600, 400)
    doc._history_manager.clear()
    doc.add_layer("底图", 10, 10, 120, 80, image_source=None)
    doc._history_manager.clear()
    return doc


# ---------------------------------------------------------------------------
# 辅助函数本身
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_strip_view_transform_removes_zoom_and_offset():
    settings = {
        "show_rulers": True,
        "show_guides": False,
        "zoom_factor": 2.5,
        "offset_x": -180,
        "offset_y": 95,
    }
    stripped = _strip_view_transform(settings)

    for key in _VIEW_TRANSFORM_KEYS:
        assert key not in stripped, f"{key} 不该留在快照里"
    # 文档级偏好必须保留
    assert stripped["show_rulers"] is True
    assert stripped["show_guides"] is False


@pytest.mark.unit
def test_strip_view_transform_does_not_mutate_original():
    settings = {"zoom_factor": 3.0, "show_rulers": True}
    _strip_view_transform(settings)
    assert settings["zoom_factor"] == 3.0, "辅助函数不能改调用方的 dict"


@pytest.mark.unit
def test_strip_view_transform_tolerates_none():
    assert _strip_view_transform(None) == {}


# ---------------------------------------------------------------------------
# 核心行为：撤销不能动视图
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_undo_keeps_zoom_and_offset(document):
    """改图层 → 放大平移 → 撤销：视图必须保持用户当前的位置。"""
    document.save_state("初始状态")
    document.layers[0].width = 400
    document.save_state("改宽度")

    # 用户此时放大并平移（模拟滚轮 + 拖拽画布）
    document.view_settings["zoom_factor"] = 2.5
    document.view_settings["offset_x"] = -180
    document.view_settings["offset_y"] = 95

    assert document.undo() is True

    assert document.view_settings["zoom_factor"] == 2.5, "撤销不该改变缩放"
    assert document.view_settings["offset_x"] == -180, "撤销不该改变水平平移"
    assert document.view_settings["offset_y"] == 95, "撤销不该改变垂直平移"
    # 内容该还原
    assert document.layers[0].width == 120


@pytest.mark.unit
def test_redo_keeps_zoom_and_offset(document):
    """重做同样不该动视图。"""
    document.save_state("初始状态")
    document.layers[0].height = 300
    document.save_state("改高度")
    document.undo()

    document.view_settings["zoom_factor"] = 0.75
    document.view_settings["offset_x"] = 42
    document.view_settings["offset_y"] = -13

    assert document.redo() is True

    assert document.view_settings["zoom_factor"] == 0.75
    assert document.view_settings["offset_x"] == 42
    assert document.view_settings["offset_y"] == -13
    assert document.layers[0].height == 300


@pytest.mark.unit
def test_undo_restores_document_level_view_settings(document):
    """标尺/参考线属于文档，必须随撤销恢复（别过度修正）。"""
    document.view_settings["show_rulers"] = True
    document.view_settings["show_guides"] = True
    document.save_state("开着参考线")
    document.layers[0].name = "改名"
    document.save_state("改名")

    # 用户关掉参考线并加一条参考线（这些是文档级，该进历史）
    document.view_settings["show_guides"] = False
    document.view_settings["horizontal_guides"] = [100, 200]

    document.undo()

    # 参考线的显示状态与列表应回到"开着参考线"那一份
    assert document.view_settings["show_guides"] is True, "参考线开关属于文档，应随撤销恢复"
    assert document.view_settings["horizontal_guides"] == []


@pytest.mark.unit
def test_legacy_snapshot_with_view_transform_does_not_move_canvas(document):
    """旧版本留下的快照里含 zoom/offset —— 也要防止把画面弹走。

    这是恢复侧 `update()` 而不是整体赋值存在的意义：
    即使历史里存着 `zoom_factor: 1.0`，当前 2.5x 也不该被覆盖。
    """
    document.save_state("初始状态")

    # 手动构造一条「旧格式」快照：含视图变换
    legacy_state = document._history_manager.get_current_state()
    legacy_state["view_settings"]["zoom_factor"] = 1.0
    legacy_state["view_settings"]["offset_x"] = 0
    legacy_state["view_settings"]["offset_y"] = 0

    document.view_settings["zoom_factor"] = 2.5
    document.view_settings["offset_x"] = -180

    # 直接喂给恢复函数，绕过 save_state 的剔除
    document._restore_state(legacy_state)

    assert document.view_settings["zoom_factor"] == 2.5, "旧快照也不能覆盖当前缩放"
    assert document.view_settings["offset_x"] == -180


@pytest.mark.unit
def test_undo_does_not_lose_view_transform_keys(document):
    """撤销后 view_settings 里三个键必须仍然存在（不能整个被替换掉）。"""
    document.save_state("初始状态")
    document.layers[0].opacity = 50
    document.save_state("改透明度")

    document.undo()

    for key in _VIEW_TRANSFORM_KEYS:
        assert key in document.view_settings, f"撤销后 {key} 丢了"
