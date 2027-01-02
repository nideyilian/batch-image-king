"""红框模板识别与占位文档构建测试。"""
from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest
from PIL import Image, ImageDraw

from app.models.document import Document
from app.models.document_serializer import DocumentSerializer
from app.utils.preset_document_loader import create_document_from_preset_data
from app.utils.redbox_template import (
    RedBox,
    build_template_document,
    detect_red_boxes,
    scan_templates,
    strip_mark_suffix,
)

RED = (230, 30, 30)


def _draw_marked(path: Path, *, size=(600, 400), box=(100, 80, 200, 160)) -> None:
    """画一张红框标注图：白底 + 红色矩形边框 + 左上角实心红尺寸标签 + 实心红装饰条。"""
    image = Image.new("RGB", size, "white")
    draw = ImageDraw.Draw(image)
    x, y, w, h = box
    # 尺寸标签：贴在框顶外侧，与框线相连（真实标注图就是这样）
    draw.rectangle((x, y - 24, x + 110, y - 1), fill=RED)
    # 红框：外缘 = box
    draw.rectangle((x, y, x + w - 1, y + h - 1), outline=RED, width=6)
    # 干扰项：实心红色斜条（没有封闭孔洞，不该被当成框）
    draw.polygon([(440, 60), (470, 60), (440, 220), (410, 220)], fill=RED)
    image.save(path)


def _make_background(path: Path, size=(600, 400)) -> None:
    Image.new("RGB", size, "white").save(path)


@pytest.mark.unit
@pytest.mark.parametrize("suffix", ["31_redbox", "32_红框", "33_标注", "34_红框标注", "35"])
def test_strip_mark_suffix(suffix: str):
    stem = strip_mark_suffix(suffix)
    assert stem in {"31", "32", "33", "34", "35"}


@pytest.mark.unit
def test_detect_red_boxes_finds_outer_rect_and_ignores_solid_red(tmp_path: Path):
    marked = tmp_path / "a_redbox.png"
    _draw_marked(marked)
    rgb = np.array(Image.open(marked).convert("RGB"))

    boxes = detect_red_boxes(rgb)

    assert len(boxes) == 1
    box = boxes[0]
    assert box.x == pytest.approx(100, abs=2)
    assert box.y == pytest.approx(80, abs=2)
    assert box.width == pytest.approx(200, abs=2)
    assert box.height == pytest.approx(160, abs=2)


@pytest.mark.unit
def test_detect_red_boxes_returns_empty_without_frame():
    image = Image.new("RGB", (400, 300), "white")
    draw = ImageDraw.Draw(image)
    draw.rectangle((40, 40, 120, 120), fill=RED)  # 实心红块，没有孔洞
    draw.line((200, 250, 350, 250), fill=RED, width=4)
    boxes = detect_red_boxes(np.array(image))
    assert boxes == []


@pytest.mark.unit
def test_scan_templates_pairs_background_and_reports_skips(tmp_path: Path):
    marked_dir = tmp_path / "marked"
    bg_dir = tmp_path / "bg"
    marked_dir.mkdir()
    bg_dir.mkdir()

    _draw_marked(marked_dir / "31_redbox.png")
    _make_background(bg_dir / "31.png")
    _draw_marked(marked_dir / "32_redbox.png")  # 没有对应底图
    Image.new("RGB", (600, 400), "white").save(marked_dir / "33_redbox.png")  # 无红框
    _make_background(bg_dir / "33.png")

    templates, skipped = scan_templates(str(marked_dir), str(bg_dir))

    assert [t.title for t in templates] == ["31"]
    assert templates[0].box == RedBox(100, 80, 200, 160)
    assert templates[0].canvas_size == (600, 400)
    reasons = dict(skipped)
    assert "干净底图" in reasons["32_redbox.png"]
    assert "红框" in reasons["33_redbox.png"]


@pytest.mark.unit
def test_scan_templates_scales_box_when_marked_and_background_sizes_differ(tmp_path: Path):
    marked_dir = tmp_path / "marked"
    bg_dir = tmp_path / "bg"
    marked_dir.mkdir()
    bg_dir.mkdir()
    _draw_marked(marked_dir / "a_redbox.png", size=(600, 400), box=(100, 80, 200, 160))
    _make_background(bg_dir / "a.png", size=(1200, 800))  # 底图是标注图 2 倍大

    templates, _ = scan_templates(str(marked_dir), str(bg_dir))
    assert len(templates) == 1
    box = templates[0].box
    assert box == RedBox(200, 160, 400, 320)
    assert templates[0].canvas_size == (1200, 800)


@pytest.mark.integration
def test_build_template_document_layers_and_roundtrip(qapp, tmp_path: Path):
    marked_dir = tmp_path / "marked"
    bg_dir = tmp_path / "bg"
    assets_dir = tmp_path / "assets"
    for d in (marked_dir, bg_dir, assets_dir):
        d.mkdir()
    _draw_marked(marked_dir / "31_redbox.png")
    _make_background(bg_dir / "31.png")
    for i in range(3):
        Image.new("RGB", (120, 80), (i * 60, 90, 130)).save(assets_dir / f"p{i}.png")

    templates, _ = scan_templates(str(marked_dir), str(bg_dir))
    assert len(templates) == 1
    doc = build_template_document(templates[0], str(assets_dir))

    assert isinstance(doc, Document)
    assert (doc.canvas_width, doc.canvas_height) == (600, 400)
    assert doc.tab_name == "31"
    assert len(doc.layers) == 2

    background, holder = doc.layers
    assert background.name == "模板底图"
    assert (background.x, background.y, background.width, background.height) == (0, 0, 600, 400)
    assert background.image_source == str(bg_dir / "31.png")
    assert background.fit_mode == 3
    # 两个图层都不锁定，生成后可在编辑器里自由选中/编辑
    assert background.locked is False

    assert holder.name == "素材图"
    assert holder.locked is False
    assert (holder.x, holder.y, holder.width, holder.height) == (100, 80, 200, 160)
    assert holder.image_source == str(assets_dir)
    assert holder.is_folder is True
    assert holder.fit_mode == 1  # 等比完整放入，不足留白

    # 遍历组合数 = 素材数（底图层是单文件，乘 1）
    assert doc._calculate_possible_combinations() == 3

    # 存成预设再加载后，占位图层的 fit_mode / 文件夹源 / 位置尺寸都要保留
    data = DocumentSerializer.prepare_document_data(doc)
    restored = create_document_from_preset_data(data)
    assert len(restored.layers) == 2
    bg2, holder2 = restored.layers
    assert bg2.fit_mode == 3
    assert holder2.fit_mode == 1
    assert holder2.is_folder is True
    assert holder2.image_source == str(assets_dir)
    assert (holder2.x, holder2.y, holder2.width, holder2.height) == (100, 80, 200, 160)
    assert restored._calculate_possible_combinations() == 3


@pytest.mark.integration
def test_build_template_document_custom_canvas_scales_box_and_layer_count(qapp, tmp_path: Path):
    marked_dir = tmp_path / "marked"
    bg_dir = tmp_path / "bg"
    assets_dir = tmp_path / "assets"
    for d in (marked_dir, bg_dir, assets_dir):
        d.mkdir()
    _draw_marked(marked_dir / "31_redbox.png", size=(600, 400), box=(100, 80, 200, 160))
    _make_background(bg_dir / "31.png", size=(600, 400))
    for i in range(3):
        Image.new("RGB", (120, 80), (i * 60, 90, 130)).save(assets_dir / f"p{i}.png")

    templates, _ = scan_templates(str(marked_dir), str(bg_dir))
    doc = build_template_document(
        templates[0], str(assets_dir), canvas_size=(1200, 800), layer_count=3
    )

    assert (doc.canvas_width, doc.canvas_height) == (1200, 800)
    # 底图铺满新画布；红框位置/尺寸按 2 倍等比放大
    background = doc.layers[0]
    assert (background.x, background.y, background.width, background.height) == (0, 0, 1200, 800)
    assert [layer.name for layer in doc.layers] == ["模板底图", "素材图", "素材图2", "素材图3"]
    for holder in doc.layers[1:]:
        assert (holder.x, holder.y, holder.width, holder.height) == (200, 160, 400, 320)
        assert holder.image_source == str(assets_dir)
        assert holder.is_folder is True
        assert holder.fit_mode == 1
        assert holder.locked is False
    # 3 个素材图层各自枚举 3 张素材 → 3^3 = 27 种组合
    assert doc._calculate_possible_combinations() == 27

    # 自定义画布比红框还小时，红框被裁进画布内
    tiny = build_template_document(templates[0], str(assets_dir), canvas_size=(80, 60))
    tiny_holder = tiny.layers[1]
    assert tiny_holder.x >= 0 and tiny_holder.y >= 0
    assert tiny_holder.x + tiny_holder.width <= 80
    assert tiny_holder.y + tiny_holder.height <= 60
