"""自动抠图拆分：核心算法 + 批量入库行为。

## 这个功能做什么

用户手上常有一张「AI 出图板」：白底、3×3 或任意排布，排着多个素材
（盾牌/锁/伞/房子/车…）。手工一张张抠、一张张拆极费时间。

功能链路：

    选文件夹
      → 逐张图 auto_cutout()（rembg 抠图 + alpha 归一化 + 边缘清理）
      → split_objects()（alpha 连通域拆分，按阅读顺序）
      → 每块裁到紧边界
      → 各建一个图层，网格布局铺开
      → 整批只记 1 条历史

## 本文件锁什么

**算法层**（不依赖 rembg，用合成图验证）：
1. 背景色估计：四边中位数采样
2. 连通域拆分：任意排布都能按阅读顺序拆对
3. 紧边界裁切：不留透明边
4. 邻接物体不粘连：切 A 时不把 B 的碎片带进来
5. rembg 不可用时降级到 OpenCV 而非报错

**批量入库层**：
6. 一次加 N 个图层
7. 整批只 1 条历史（撤销一次撤掉全部）
8. 落盘文件真实存在

## 为什么用合成图而不是真实素材

真实素材要跑 rembg（首次 import ≈120s + 每张 0.5s），进 CI 太慢且不稳定。
合成图能精确控制「几个物体、在哪、什么颜色」，断言是确定的。
真实图的端到端验证在开发时手工跑过（2026-11-17，9 个物体全部正确）。
"""
from __future__ import annotations

import os
import time
from pathlib import Path
import sys

import numpy as np
from PIL import Image, ImageDraw
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from app.utils.auto_cutout import (
    auto_cutout,
    clean_alpha_edge,
    estimate_background_color,
    split_objects,
)


def make_board(positions, size=(400, 400), bg=(255, 255, 255), color=(30, 90, 200)) -> Image.Image:
    """造一张「纯色底 + 若干矩形物体」的图板。"""
    image = Image.new("RGBA", size, (*bg, 255))
    draw = ImageDraw.Draw(image)
    for i, (x, y, w, h) in enumerate(positions):
        shade = (
            color[0] + i * 7 % 40,
            color[1] + i * 11 % 40,
            color[2] + i * 13 % 40,
        )
        draw.rectangle([x, y, x + w - 1, y + h - 1], fill=(*shade, 255))
    return image


# ---------------------------------------------------------------------------
# 背景色估计
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_estimate_background_color_white():
    image = make_board([(50, 50, 60, 60)])
    bg = estimate_background_color(np.array(image))
    assert all(abs(c - 255) <= 2 for c in bg), f"应识别为白色，实际 {bg}"


@pytest.mark.unit
def test_estimate_background_color_custom():
    image = make_board([(50, 50, 60, 60)], bg=(240, 240, 240))
    bg = estimate_background_color(np.array(image))
    assert all(abs(c - 240) <= 2 for c in bg)


# ---------------------------------------------------------------------------
# 连通域拆分
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_split_three_by_three_reads_in_order():
    """3×3 排布应按「先上后下、先左后右」拆成 9 块。"""
    positions = []
    for row in range(3):
        for col in range(3):
            positions.append((40 + col * 120, 40 + row * 120, 70, 70))

    image = make_board(positions)
    result = auto_cutout(image, prefer_rembg=False)

    assert result.ok
    assert result.count == 9, f"应拆出 9 个，实际 {result.count}"

    # 阅读顺序：第一块在左上，最后一块在右下
    first = result.items[0].source_box
    last = result.items[-1].source_box
    assert first[0] < 100 and first[1] < 100, f"第一块应在左上，实际 {first}"
    assert last[0] > 200 and last[1] > 200, f"最后一块应在右下，实际 {last}"


@pytest.mark.unit
def test_split_single_object():
    """单个物体不该被拆成多块。"""
    image = make_board([(150, 150, 100, 100)])
    result = auto_cutout(image, prefer_rembg=False)
    assert result.count == 1


@pytest.mark.unit
def test_split_handles_uneven_layout():
    """不规则排布（2 上 1 下）也要正确拆成 3 块。

    这是选连通域而不是固定网格的理由 —— 网格法在 2+1 排布上会切错。
    """
    positions = [(30, 30, 60, 60), (200, 30, 60, 60), (110, 200, 80, 80)]
    image = make_board(positions)
    result = auto_cutout(image, prefer_rembg=False)
    assert result.count == 3


@pytest.mark.unit
def test_split_skips_tiny_noise():
    """极小的噪点不应成为独立物体。"""
    positions = [(50, 50, 100, 100), (350, 350, 3, 3)]  # 第二个是噪点
    image = make_board(positions)
    result = auto_cutout(image, prefer_rembg=False)
    assert result.count == 1, "3x3 的噪点应被面积阈值过滤"


@pytest.mark.unit
def test_blank_image_returns_no_items():
    """纯色图（没有物体）应返回空结果而不是报错。"""
    image = Image.new("RGBA", (200, 200), (255, 255, 255, 255))
    result = auto_cutout(image, prefer_rembg=False)
    assert result.count == 0
    assert result.warnings, "应给出「没有检测到物体」的提示"


# ---------------------------------------------------------------------------
# 裁切质量
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_cropped_item_has_no_transparent_border():
    """切出来的每块都应裁到内容紧边界，不留透明边。"""
    image = make_board([(100, 100, 80, 60)])
    result = auto_cutout(image, prefer_rembg=False)
    assert result.count == 1

    arr = np.array(result.items[0].image)
    alpha = arr[:, :, 3]
    # 四条边都应该有实心像素（贴边裁切）
    assert alpha[0].max() > 100, "上边不该全是透明"
    assert alpha[-1].max() > 100, "下边不该全是透明"
    assert alpha[:, 0].max() > 100, "左边不该全是透明"
    assert alpha[:, -1].max() > 100, "右边不该全是透明"


@pytest.mark.unit
def test_adjacent_objects_do_not_bleed():
    """切出的块里不该混入相邻物体的像素。"""
    # 两个物体紧挨着，中间只隔 8px
    image = make_board([(50, 100, 70, 70), (128, 100, 70, 70)])
    result = auto_cutout(image, prefer_rembg=False)
    assert result.count == 2

    for item in result.items:
        assert item.width <= 90, (
            f"单块宽度 {item.width} 明显超过物体宽度 70，可能带进了邻接物体"
        )


@pytest.mark.unit
def test_clean_alpha_edge_removes_isolated_islands():
    """边缘清理应移除孤立小岛。"""
    rgba = np.zeros((200, 200, 4), dtype=np.uint8)
    # 主体：60x60 实心块
    rgba[70:130, 70:130, :3] = 200
    rgba[70:130, 70:130, 3] = 255
    # 孤立小噪点：3x3
    rgba[10:13, 10:13, 3] = 200

    cleaned = clean_alpha_edge(rgba, min_island=24)
    assert cleaned[11, 11, 3] == 0, "孤立小岛应被清掉"
    assert cleaned[100, 100, 3] > 200, "主体应保留"


# ---------------------------------------------------------------------------
# 后端降级
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_falls_back_when_rembg_unavailable(monkeypatch):
    """rembg 不可用时必须降级到 OpenCV，而不是失败。"""
    import app.utils.auto_cutout as module

    # 模拟「rembg 不可用」
    monkeypatch.setattr(module, "_get_rembg_session", lambda *a, **k: None)
    monkeypatch.setattr(module, "cutout_by_rembg", lambda *a, **k: None)

    image = make_board([(50, 50, 80, 80)])
    result = auto_cutout(image, prefer_rembg=True)

    assert result.backend == "opencv", f"应降级到 opencv，实际 {result.backend}"
    assert result.ok, "降级后仍应能拆出结果"
    assert any("精细抠图" in w for w in result.warnings), "应告知用户已降级"


@pytest.mark.unit
def test_opencv_backend_makes_background_transparent():
    """OpenCV 后端必须真的把背景做成透明。"""
    image = make_board([(100, 100, 80, 80)])
    result = auto_cutout(image, prefer_rembg=False)
    arr = np.array(result.full_cutout)
    alpha = arr[:, :, 3]

    # 角落是背景 → 应透明
    assert alpha[0, 0] < 30, "左上角背景应透明"
    assert alpha[-1, -1] < 30, "右下角背景应透明"
    # 物体中心 → 应不透明
    assert alpha[140, 140] > 200, "物体中心应不透明"


# ---------------------------------------------------------------------------
# 批量入库（走 WorkspaceViewModel）
# ---------------------------------------------------------------------------


def _wait_cutout_done(ws, timeout_s: float = 120.0) -> None:
    """等后台抠图任务跑完。

    `addCutoutFolder` 是**异步**的（见其 docstring：首次 import rembg 要 120 秒，
    同步做界面会白屏）。测试里必须显式等待，否则断言时图层还没建出来。
    """
    from PySide6.QtCore import QEventLoop, QTimer

    deadline = time.time() + timeout_s
    loop = QEventLoop()
    while getattr(ws, "cutoutRunning", False) and time.time() < deadline:
        QTimer.singleShot(50, loop.quit)
        loop.exec()


@pytest.fixture()
def board_folder(tmp_path):
    """造一个含 2 张图板的素材文件夹。"""
    folder = tmp_path / "素材"
    folder.mkdir()
    make_board([(40, 40, 70, 70), (200, 40, 70, 70)]).save(folder / "板A.png")
    make_board([(60, 60, 90, 90)]).save(folder / "板B.png")
    return str(folder)


@pytest.mark.unit
def test_add_cutout_folder_creates_layers(qapp, board_folder, monkeypatch):
    """一次调用应把两张图板的 3 个物体全部加成图层。"""
    import app.utils.auto_cutout as module

    # 强制走 OpenCV，避免测试依赖 rembg 模型
    monkeypatch.setattr(module, "_get_rembg_session", lambda *a, **k: None)
    monkeypatch.setattr(module, "cutout_by_rembg", lambda *a, **k: None)

    from app.qml.preview_image_provider import PreviewImageProvider
    from app.qml.viewmodels.workspace_view_model import WorkspaceViewModel

    ws = WorkspaceViewModel(preview_provider=PreviewImageProvider(), auto_render=False)
    document = ws.document
    document.create_new(1200, 1200)
    document._history_manager.clear()

    assert ws.addCutoutFolder(board_folder) is True
    _wait_cutout_done(ws)
    # 板A 2 个 + 板B 1 个
    assert len(document.layers) == 3, f"应加 3 个图层，实际 {len(document.layers)}"

    for layer in document.layers:
        assert layer.image_source, "每个图层都应有真实图片路径"
        assert os.path.isfile(layer.image_source), f"图片应已落盘：{layer.image_source}"


@pytest.mark.unit
def test_add_cutout_folder_is_single_undo_step(qapp, board_folder, monkeypatch):
    """整批只记一条历史：撤销一次撤掉全部新增图层。

    这是本功能的历史契约 —— 用户点一次 Ctrl+Z 就该回到"加之前"，
    而不是要按 N 次（每个图层一次）。
    """
    import app.utils.auto_cutout as module

    monkeypatch.setattr(module, "_get_rembg_session", lambda *a, **k: None)
    monkeypatch.setattr(module, "cutout_by_rembg", lambda *a, **k: None)

    from app.qml.preview_image_provider import PreviewImageProvider
    from app.qml.viewmodels.workspace_view_model import WorkspaceViewModel

    ws = WorkspaceViewModel(preview_provider=PreviewImageProvider(), auto_render=False)
    document = ws.document
    document.create_new(1200, 1200)
    document._history_manager.clear()

    ws.addCutoutFolder(board_folder)
    _wait_cutout_done(ws)
    added = len(document.layers)
    assert added == 3

    assert document.can_undo()
    document.undo()
    assert len(document.layers) == 0, (
        f"撤销一次应撤掉全部 {added} 个图层，实际剩 {len(document.layers)}"
    )


@pytest.mark.unit
def test_add_cutout_folder_rejects_non_folder(qapp):
    """传一个不存在的路径应友好失败，不崩。"""
    from app.qml.preview_image_provider import PreviewImageProvider
    from app.qml.viewmodels.workspace_view_model import WorkspaceViewModel

    ws = WorkspaceViewModel(preview_provider=PreviewImageProvider(), auto_render=False)
    ws.document.create_new(800, 800)
    assert ws.addCutoutFolder("Z:/definitely/not/a/folder") is False


@pytest.mark.unit
def test_add_cutout_folder_handles_blank_images(qapp, tmp_path, monkeypatch):
    """文件夹里全是纯色图（抠不出东西）时应友好失败。"""
    import app.utils.auto_cutout as module

    monkeypatch.setattr(module, "_get_rembg_session", lambda *a, **k: None)
    monkeypatch.setattr(module, "cutout_by_rembg", lambda *a, **k: None)

    folder = tmp_path / "空白"
    folder.mkdir()
    Image.new("RGBA", (200, 200), (255, 255, 255, 255)).save(folder / "空.png")

    from app.qml.preview_image_provider import PreviewImageProvider
    from app.qml.viewmodels.workspace_view_model import WorkspaceViewModel

    ws = WorkspaceViewModel(preview_provider=PreviewImageProvider(), auto_render=False)
    document = ws.document
    document.create_new(800, 800)
    document._history_manager.clear()

    # 纯色图仍会进入处理流程（不预先判断），但后台跑完没有可拆物体，
    # 最终不该建任何图层
    ws.addCutoutFolder(str(folder))
    _wait_cutout_done(ws)
    assert len(document.layers) == 0, "抠不出东西时不该留下半成品图层"


# ---------------------------------------------------------------------------
# 碎片合并（2026-11-17 实测踩到的问题）
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_fragment_near_main_block_is_merged():
    """被模型切碎的同一物体应合并回一块。

    ## 真实案例

    rembg 把「手托金币」里的金币上半部判成背景，金币被切成两半：

        #07  499x228 @ (110, 1496)   ← 手 + 金币下半
        #08  172x171 @ (296, 1372)   ← 金币上半（被当成独立物体）

    视觉上就是一个图标被切两半，用户没法用。修复前拆出 10 个，
    修复后 9 个，且 #07 高度从 228 恢复到 352。

    这个测试用合成图复现同类结构：一个大的主体 + 一个紧邻的小碎片。
    """
    image = Image.new("RGBA", (400, 400), (255, 255, 255, 255))
    draw = ImageDraw.Draw(image)
    # 主体
    draw.rectangle([100, 200, 199, 299], fill=(30, 90, 200, 255))
    # 紧邻上方 12px 处的小碎片（模拟被切断的一半）
    draw.rectangle([140, 170, 179, 189], fill=(30, 90, 200, 255))

    result = auto_cutout(image, prefer_rembg=False)
    assert result.count == 1, (
        f"紧邻的碎片应合并进主体，实际拆出 {result.count} 块"
    )
    # 合并后高度应覆盖两块的范围（约 130px）
    assert result.items[0].height > 100, (
        f"合并后应覆盖主体+碎片的高度，实际 {result.items[0].height}"
    )


@pytest.mark.unit
def test_far_small_object_is_not_merged():
    """离得远的小物体是独立素材，不该被合并掉。"""
    image = Image.new("RGBA", (400, 400), (255, 255, 255, 255))
    draw = ImageDraw.Draw(image)
    # 大主体
    draw.rectangle([30, 30, 169, 169], fill=(30, 90, 200, 255))
    # 远处的小图标（合法的独立素材，不是碎片）
    draw.rectangle([330, 330, 369, 369], fill=(200, 60, 60, 255))

    result = auto_cutout(image, prefer_rembg=False)
    assert result.count == 2, (
        f"远处的独立小物体不该被合并，实际 {result.count} 块"
    )
