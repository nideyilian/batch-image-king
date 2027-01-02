"""红框标注模板识别与占位图层构建。

## 背景

一批版式模板图（文案已排好）用**红色矩形框 + 左上角红色尺寸标签**标出
「图片贴这里」（下称红框标注图），另有一一对应的**不带红框的干净底图**。
需求是「模板 × 素材」一次性批量出图：把素材贴到红框位置、等比完整放入、
不足处留白，不做手工摆层。

本模块提供整条链路里与界面无关的部分：

1. ``detect_red_boxes``    —— 从红框标注图识别红框占位区（位置 + 尺寸）；
2. ``scan_templates``      —— 红框标注图与干净底图按文件名配对，批量识别；
3. ``build_template_document`` —— 为每张模板建一个 ``Document``：
   底图图层铺满画布；「素材图」占位图层位于红框位置 / 红框大小、
   ``fit_mode = 1``（等比完整放入，不足留白）、``image_source = 素材文件夹``
   （``is_folder=True``）。批量导出「遍历组合」会枚举素材文件夹内
   全部图片 → 模板 × 素材全组合。

## 红框怎么识别（为什么这么写）

红框是一个**封闭的红色矩形边框**，连通域内部必然围出一个空白孔洞：

- 孔洞的 bbox 就是框内区域（≈ 标注尺寸减去线宽）；
- 从孔洞四周向外数红色像素，得到四边线宽；
- 外扩得到**框外缘矩形**——也就是设计师画出的占位区（≈ 尺寸标签标注值，
  实测 380×380 的框外缘 381×381，差 1 像素来自线宽取整）。

这样不依赖 OCR 读标签上的数字，也不依赖固定网格；红色标题斜杠、红色装饰线
这类实心红色块没有封闭孔洞，会被自然排除。JPG 压缩把边框打断时，用一次
3×3 闭运算后再试。
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple

import cv2
import numpy as np
from PIL import Image

IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".bmp", ".webp", ".tif", ".tiff"}

# 标注图相对干净底图多出来的后缀：31_redbox.jpg / 31_红框.jpg / 31_标注.jpg
_MARK_SUFFIX_RE = re.compile(
    r"(?:[_\-\s]*(?:redbox|red[_\-\s]?box|红框标注|红框版|红框|标注))$",
    re.IGNORECASE,
)

_MIN_COMPONENT_AREA = 1200   # 红框组件最小面积（整圈边框像素数）
_MIN_HOLE_SIDE = 24          # 孔洞最小边长
_MIN_HOLE_AREA = 400         # 孔洞最小面积

MAX_LAYER_COUNT = 20         # 每个模板最多生成的「素材图」图层数
MAX_CANVAS_SIDE = 20000      # 自定义输出画布单边最大像素


@dataclass
class RedBox:
    """红框占位区（框外缘矩形，像素坐标）。"""

    x: int
    y: int
    width: int
    height: int


@dataclass
class RedboxTemplate:
    """一张红框标注模板的识别结果。"""

    marked_path: str
    background_path: str
    title: str                       # 标签页名（干净底图文件名 stem）
    box: RedBox                      # 占位区（已换算到干净底图坐标系）
    marked_size: Tuple[int, int]     # 标注图 (宽, 高)
    canvas_size: Tuple[int, int]     # 干净底图 (宽, 高)
    warnings: List[str] = field(default_factory=list)


def natural_sort_key(name: str) -> tuple:
    """自然排序 key：31_redbox < 32_redbox < 100_redbox。"""
    return tuple(
        (0, int(part)) if part.isdigit() else (1, part.casefold())
        for part in re.split(r"(\d+)", str(name or ""))
    )


def is_image_file(path: str) -> bool:
    return os.path.splitext(str(path or ""))[1].lower() in IMAGE_EXTENSIONS


def list_image_files(directory: str) -> List[str]:
    """目录内图片文件（自然排序）。目录不存在返回空列表。"""
    try:
        names = os.listdir(directory)
    except OSError:
        return []
    files = [
        os.path.join(directory, name)
        for name in names
        if is_image_file(name) and os.path.isfile(os.path.join(directory, name))
    ]
    files.sort(key=lambda p: natural_sort_key(os.path.basename(p)))
    return files


def strip_mark_suffix(stem: str) -> str:
    """去掉标注后缀（_redbox / _红框 / _标注 …），得到底图文件名 stem。"""
    stripped = _MARK_SUFFIX_RE.sub("", str(stem or "")).strip()
    return stripped or str(stem or "")


def build_background_index(background_dir: str) -> Dict[str, str]:
    """{底图文件名 stem(小写): 路径}；同名不同扩展名取自然排序第一个。"""
    index: Dict[str, str] = {}
    for path in list_image_files(background_dir):
        stem = os.path.splitext(os.path.basename(path))[0]
        index.setdefault(stem.casefold(), path)
    return index


def find_background_for(marked_path: str, index: Dict[str, str]) -> str:
    """给一张红框标注图找对应的干净底图；找不到返回空串。"""
    stem = os.path.splitext(os.path.basename(marked_path))[0]
    for candidate in (strip_mark_suffix(stem), stem):
        path = index.get(candidate.casefold())
        if path:
            return path
    return ""


def _red_mask(rgb: np.ndarray) -> np.ndarray:
    """红色像素掩码（uint8 0/1）。"""
    r = rgb[:, :, 0].astype(np.int16)
    g = rgb[:, :, 1].astype(np.int16)
    b = rgb[:, :, 2].astype(np.int16)
    return ((r >= 140) & (r - g >= 60) & (r - b >= 60)).astype(np.uint8)


def _find_inner_hole(component_mask: np.ndarray) -> Optional[Tuple[int, int, int, int]]:
    """组件掩码内面积最大的**封闭**空洞（不接触组件 bbox 边界）。"""
    h, w = component_mask.shape
    not_red = (~component_mask).astype(np.uint8)
    count, _labels, stats, _ = cv2.connectedComponentsWithStats(not_red, 4, cv2.CV_32S)
    best: Optional[Tuple[int, int, int, int]] = None
    best_area = 0
    for i in range(1, count):
        hx, hy, hw, hh, area = (int(v) for v in stats[i])
        if hx == 0 or hy == 0 or hx + hw >= w or hy + hh >= h:
            continue  # 与外背景连通 → 不是封闭孔洞
        if hw < _MIN_HOLE_SIDE or hh < _MIN_HOLE_SIDE or area < _MIN_HOLE_AREA:
            continue
        if area > best_area:
            best_area = area
            best = (hx, hy, hw, hh)
    return best


def _border_thickness(
    component_mask: np.ndarray,
    hole: Tuple[int, int, int, int],
    *,
    horizontal: bool,
    from_start: bool,
) -> int:
    """从孔洞边缘向外测红框线宽（多点采样取中位数，抗局部噪点）。"""
    hx, hy, hw, hh = hole
    h, w = component_mask.shape
    samples: List[int] = []
    if horizontal:
        # 左右边框：沿水平方向量，在孔洞的 25% / 50% / 75% 高度采样
        for y in (hy + int(hh * 0.25), hy + int(hh * 0.5), hy + int(hh * 0.75)):
            x = hx - 1 if from_start else hx + hw
            step = -1 if from_start else 1
            count = 0
            while 0 <= x < w and component_mask[y, x]:
                count += 1
                x += step
            samples.append(max(1, count))
    else:
        # 上下边框：沿竖直方向量；采样靠右的列，避开左上角实心尺寸标签
        for x in (hx + int(hw * 0.5), hx + int(hw * 0.75), hx + int(hw * 0.9)):
            y = hy - 1 if from_start else hy + hh
            step = -1 if from_start else 1
            count = 0
            while 0 <= y < h and component_mask[y, x]:
                count += 1
                y += step
            samples.append(max(1, count))
    samples.sort()
    return max(1, samples[len(samples) // 2]) if samples else 1


def _detect_boxes_from_mask(mask: np.ndarray) -> List[RedBox]:
    count, labels, stats, _ = cv2.connectedComponentsWithStats(mask, 8, cv2.CV_32S)
    boxes: List[RedBox] = []
    for i in range(1, count):
        bx, by, bw, bh, area = (int(v) for v in stats[i])
        if area < _MIN_COMPONENT_AREA or bw < _MIN_HOLE_SIDE * 2 or bh < _MIN_HOLE_SIDE * 2:
            continue
        sub = labels[by:by + bh, bx:bx + bw] == i
        hole = _find_inner_hole(sub)
        if hole is None:
            continue
        hx, hy, hw, hh = hole
        left = _border_thickness(sub, hole, horizontal=True, from_start=True)
        right = _border_thickness(sub, hole, horizontal=True, from_start=False)
        top = _border_thickness(sub, hole, horizontal=False, from_start=True)
        bottom = _border_thickness(sub, hole, horizontal=False, from_start=False)
        boxes.append(
            RedBox(
                x=bx + hx - left,
                y=by + hy - top,
                width=hw + left + right,
                height=hh + top + bottom,
            )
        )
    return boxes


def detect_red_boxes(rgb: np.ndarray) -> List[RedBox]:
    """识别图里所有红框占位区（按面积从大到小）。"""
    mask = _red_mask(rgb)
    boxes = _detect_boxes_from_mask(mask)
    if not boxes:
        closed = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8))
        boxes = _detect_boxes_from_mask(closed)
    boxes.sort(key=lambda box: box.width * box.height, reverse=True)
    return boxes


def _read_rgb(path: str) -> np.ndarray:
    with Image.open(path) as image:
        return np.array(image.convert("RGB"))


def _clamp_box(box: RedBox, canvas_w: int, canvas_h: int) -> RedBox:
    x0 = max(0, min(canvas_w - 1, int(box.x)))
    y0 = max(0, min(canvas_h - 1, int(box.y)))
    x1 = max(x0 + 1, min(canvas_w, int(box.x) + int(box.width)))
    y1 = max(y0 + 1, min(canvas_h, int(box.y) + int(box.height)))
    return RedBox(x0, y0, x1 - x0, y1 - y0)


def scan_templates(
    marked_dir: str,
    background_dir: str,
    progress: Optional[Callable[[int, int, str], None]] = None,
) -> Tuple[List[RedboxTemplate], List[Tuple[str, str]]]:
    """扫描红框标注目录，配对干净底图并识别占位框。

    Returns:
        (templates, skipped)
        templates: 可用模板（每个含底图、占位框、标题）
        skipped:   [(文件名, 跳过原因)]
    """
    marked_files = list_image_files(marked_dir)
    background_index = build_background_index(background_dir)
    templates: List[RedboxTemplate] = []
    skipped: List[Tuple[str, str]] = []
    title_counter: Dict[str, int] = {}
    total = len(marked_files)

    for index, marked_path in enumerate(marked_files):
        name = os.path.basename(marked_path)
        if progress:
            progress(index, total, name)
        background_path = find_background_for(marked_path, background_index)
        if not background_path:
            skipped.append((name, "未找到对应的干净底图"))
            continue
        try:
            rgb = _read_rgb(marked_path)
        except Exception as error:  # noqa: BLE001 - 单张坏图不拖垮整批
            skipped.append((name, f"读取图片失败：{error}"))
            continue
        boxes = detect_red_boxes(rgb)
        if not boxes:
            skipped.append((name, "未识别到红框"))
            continue
        try:
            with Image.open(background_path) as bg_image:
                canvas_w, canvas_h = bg_image.size
        except Exception as error:  # noqa: BLE001
            skipped.append((name, f"底图读取失败：{error}"))
            continue

        mark_h, mark_w = rgb.shape[:2]
        box = boxes[0]
        warnings: List[str] = []
        if len(boxes) > 1:
            warnings.append(f"检测到 {len(boxes)} 个红框，已采用面积最大的一个")
        if (mark_w, mark_h) != (canvas_w, canvas_h):
            # 标注图与底图尺寸不同：坐标按比例换算到底图坐标系
            sx = canvas_w / float(mark_w)
            sy = canvas_h / float(mark_h)
            box = RedBox(
                round(box.x * sx),
                round(box.y * sy),
                max(1, round(box.width * sx)),
                max(1, round(box.height * sy)),
            )
        box = _clamp_box(box, canvas_w, canvas_h)

        title = os.path.splitext(os.path.basename(background_path))[0]
        key = title.casefold()
        seen = title_counter.get(key, 0) + 1
        title_counter[key] = seen
        if seen > 1:
            title = f"{title}-{seen}"

        templates.append(
            RedboxTemplate(
                marked_path=marked_path,
                background_path=background_path,
                title=title,
                box=box,
                marked_size=(mark_w, mark_h),
                canvas_size=(canvas_w, canvas_h),
                warnings=warnings,
            )
        )

    if progress:
        progress(total, total, "")
    return templates, skipped


def build_template_document(
    template: RedboxTemplate,
    assets_dir: str,
    *,
    canvas_size: Optional[Tuple[int, int]] = None,
    layer_count: int = 1,
):
    """把一张识别出的模板建成可批量导出的 ``Document``。

    参数：
        canvas_size: 自定义输出画布 (宽, 高)；None = 沿用干净底图原尺寸。
            底图按新画布拉伸铺满，红框位置/尺寸按横纵比例同步缩放。
        layer_count: 每页生成的「素材图」图层数量（1~MAX_LAYER_COUNT）。
            多个素材图层初始都放在红框位置、尺寸相同，生成后可在编辑器里
            分别移动/改尺寸；导出遍历时各图层各自枚举素材文件夹。

    图层结构（自上而下）：
    - 「素材图」/「素材图2」…占位图层：位置/尺寸 = 红框（按画布比例缩放）；
      ``fit_mode=1`` 等比完整放入留白；``image_source=assets_dir``（文件夹）
      → 遍历导出时枚举全部素材。
    - 「模板底图」：干净底图铺满画布。

    所有图层都不锁定，生成后可在编辑器里自由选中、移动、改尺寸或替换素材源。

    注意：必须调用方保证当前线程有 QApplication（Document 是 QObject）。
    """
    from app.models.document import Document

    doc = Document()
    orig_w, orig_h = template.canvas_size
    if canvas_size is None:
        canvas_w, canvas_h = int(orig_w), int(orig_h)
    else:
        canvas_w, canvas_h = int(canvas_size[0]), int(canvas_size[1])
        if canvas_w <= 0 or canvas_h <= 0:
            raise ValueError("输出画布尺寸必须为正整数")
    doc.canvas_width = canvas_w
    doc.canvas_height = canvas_h

    background = doc.add_layer(
        "模板底图",
        0,
        0,
        canvas_w,
        canvas_h,
        image_source=template.background_path,
        use_original_size=False,
        is_folder=False,
        save_history=False,
    )
    # 3 = 拉伸铺满画布（画布未改尺寸时底图逐像素还原；改尺寸时等比/拉伸铺满）
    background.fit_mode = 3

    box = template.box
    sx = canvas_w / float(orig_w) if orig_w else 1.0
    sy = canvas_h / float(orig_h) if orig_h else 1.0
    box_x = round(box.x * sx)
    box_y = round(box.y * sy)
    box_w = max(1, round(box.width * sx))
    box_h = max(1, round(box.height * sy))
    # 裁到画布内，避免自定义尺寸时缩到边界外
    box_x = max(0, min(canvas_w - 1, box_x))
    box_y = max(0, min(canvas_h - 1, box_y))
    box_w = max(1, min(canvas_w - box_x, box_w))
    box_h = max(1, min(canvas_h - box_y, box_h))

    try:
        count = int(layer_count)
    except (TypeError, ValueError):
        count = 1
    count = max(1, min(MAX_LAYER_COUNT, count))
    for index in range(count):
        name = "素材图" if index == 0 else f"素材图{index + 1}"
        holder = doc.add_layer(
            name,
            box_x,
            box_y,
            box_w,
            box_h,
            image_source=assets_dir,
            use_original_size=False,
            is_folder=True,
            save_history=False,
        )
        # 1 = 智能缩放不裁剪：等比完整放入方框，不足部分留白（透明，露出底图）
        holder.fit_mode = 1

    title = str(getattr(template, "title", "") or "模板")
    doc.tab_name = title
    doc.original_tab_name = title
    return doc
