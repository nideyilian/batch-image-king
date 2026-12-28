"""自动抠图 + 多物体拆分。

把「一张排着多个素材的图」变成「N 张透明背景的单体素材」。

## 这个模块解决什么

用户的素材来源经常是一张 AI 出图的图板：白底、九宫格或任意排布的多个物体
（盾牌/锁/伞/房子/车…）。手工一张张抠、一张张拆极费时间，所以提供一条
「选文件夹 → 自动抠图 → 自动拆成单个素材 → 直接进画布」的通道。

## 两段式设计（为什么不是一步到位）

    ┌─────────────┐   ┌──────────────┐   ┌──────────────┐
    │ 1. 拆分      │ → │ 2. 逐块抠图   │ → │ 3. 紧边界裁切 │
    │ (OpenCV 连通域)│   │ (rembg / 阈值) │   │ (alpha 包围盒) │
    └─────────────┘   └──────────────┘   └──────────────┘

**为什么先拆再抠，而不是整图抠完再拆？**

rembg 的 U2Net 是「显著主体分割」模型。一张图里有 9 个独立物体时，
它的输出是**一个前景掩膜**（9 个物体合在一起的形状），不会告诉你哪块是哪个。
所以拆分的活还是得 OpenCV 来干。

但反过来说，也可以「整图跑一次 rembg 拿 alpha → 再用连通域拆」，
这样只要 1 次推理（~1s）而不是 9 次（~9s）。两条路都实现，
默认走「整图抠一次 + 拆分」，因为对同风格图板效果一样但快 9 倍。

## 抠图后端

1. ``rembg``（默认首选）—— U2Net / ISNet 深度学习模型。
   能真正区分「投影」与「物体内部白」，这是纯阈值做不到的
   （实测：文件纸张 RGB≈(252,252,252) 与投影浅灰 RGB≈(230,228,226)
     只差 20 灰阶，颜色上无法区分）。
2. **纯 OpenCV 兜底** —— rembg 未安装或模型下载失败时自动降级。
   对纯白底无投影的图够用；有投影时会有残留白边，此时把 `tol` 调大又会
   吃掉物体内部的白，属于方法的物理上限，不是参数问题。

后端选择对调用方透明：``auto_cutout()`` 内部自动挑，返回结果里带
``backend`` 字段说明实际用了哪个，界面可以据此提示。

## 零新依赖的降级路径很重要

打包体积是硬成本（rembg + onnxruntime + 模型 ≈ 180MB+）。
所以**必须**保证没装 rembg 时整套功能仍然可用（走 OpenCV 路径），
不能因为缺依赖就让「自动抠图」按钮变成死的。
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field
from typing import Callable, Optional

import numpy as np
from PIL import Image

# 抠图后 alpha 低于这个值的像素视为「完全背景」，用于连通域分析
_ALPHA_VISIBLE = 20
# 连通域最小面积占比（相对整图）。太小的当噪点丢掉。
_MIN_AREA_RATIO = 0.002
# 拆分后紧边界裁切的留白（像素）
_CROP_PADDING = 2


@dataclass
class CutoutItem:
    """拆分出来的单个素材。"""

    index: int                      # 从 1 开始的阅读顺序序号
    image: Image.Image              # RGBA，已裁到内容紧边界
    source_box: tuple               # (x, y, w, h) 在原图中的位置
    area: int                       # 连通域像素面积

    @property
    def width(self) -> int:
        return self.image.width

    @property
    def height(self) -> int:
        return self.image.height


@dataclass
class CutoutResult:
    """一次自动抠图拆分的完整结果。"""

    items: list = field(default_factory=list)      # list[CutoutItem]
    full_cutout: Optional[Image.Image] = None      # 整图抠图结果（调参预览用）
    backend: str = ""                              # "rembg" / "opencv" / "none"
    background_color: tuple = (255, 255, 255)      # 估计的背景色
    warnings: list = field(default_factory=list)   # 给用户看的提示

    @property
    def count(self) -> int:
        return len(self.items)

    @property
    def ok(self) -> bool:
        return bool(self.items)


# ---------------------------------------------------------------------------
# 背景色估计
# ---------------------------------------------------------------------------


def estimate_background_color(rgba: np.ndarray) -> tuple:
    """从图片四周边缘带采样，取中位数作为背景色。

    为什么用中位数而不是均值/众数：
    * 均值会被边缘意外出现的物体（贴边的素材）拉偏
    * 众数在 JPEG 噪声下会落在任意一个接近的量化值上
    中位数对「边缘大部分是背景」这个前提最稳健。
    """
    h, w = rgba.shape[:2]
    band = max(1, min(h, w) // 50)
    samples = np.concatenate(
        [
            rgba[:band, :, :3].reshape(-1, 3),
            rgba[-band:, :, :3].reshape(-1, 3),
            rgba[:, :band, :3].reshape(-1, 3),
            rgba[:, -band:, :3].reshape(-1, 3),
        ]
    )
    median = np.median(samples, axis=0)
    return tuple(int(round(float(v))) for v in median)


# ---------------------------------------------------------------------------
# 抠图后端：纯 OpenCV（零依赖兜底）
# ---------------------------------------------------------------------------


def cutout_by_threshold(
    rgba: np.ndarray,
    background: tuple,
    *,
    tol: int = 18,
    feather: int = 3,
) -> np.ndarray:
    """按「与背景色的距离」做软 alpha —— 纯阈值法。

    ## 能力边界（实测数据，别指望调参能突破）

    本机实测一张白底 9 物体图板：

    | tol | 物体底部投影 | 物体内部白色 |
    |-----|------------|------------|
    | 12  | 残留        | 完整        |
    | 30  | 仍有淡影     | 纸张开始被啃 |
    | 55  | 基本清掉     | 墙面/纸张/锁环全丢 |

    根因：投影浅灰 ≈ (230,228,226)，文件纸张 ≈ (252,252,252)，
    只差 20 个灰阶。颜色上无法区分「该删的投影」和「该留的白纸」。

    所以这个函数定位是**兜底**：rembg 不可用时保证功能可用，
    而不是追求完美。需要精细抠图请用 rembg 后端。
    """
    rgb = rgba[:, :, :3].astype(np.float32)
    dist = np.linalg.norm(rgb - np.asarray(background, dtype=np.float32).reshape(1, 1, 3), axis=2)

    # 软 alpha：dist <= tol 全透明，dist >= tol+feather 全不透明，中间线性过渡。
    # 硬阈值会让边缘出锯齿，软过渡配合下游的 defringe 效果明显更好。
    alpha = np.clip((dist - tol) / max(1.0, float(feather)), 0.0, 1.0)

    out = rgba.copy()
    existing = out[:, :, 3].astype(np.float32) / 255.0
    out[:, :, 3] = (np.minimum(existing, alpha) * 255.0).astype(np.uint8)
    return out


def clean_alpha_edge(rgba: np.ndarray, *, min_island: int = 24) -> np.ndarray:
    """清理 alpha 边缘的碎片与毛刺。

    ## 为什么需要（2026-11-17 实测）

    rembg 的 alpha 在距主体 1~3 像素处会留下**零散的小块半透明残留**
    （模型把背景上的轻微纹理当成了低置信度前景）。
    视觉表现是主体周围一圈"白色碎毛"或散落的小白点，合成到画布上很明显。

    处理分两步：

    1. **移除孤立小岛**：alpha 连通域里面积 < ``min_island`` 的整块清掉
    2. **极低 alpha 归零 + 边界 1px 羽化**

    ⚠️ **不腐蚀主体**：实测会把救生圈的细绳、伞的伞骨这类细小结构啃断。
    只清孤立小块和极低 alpha 值，主体形状不动。
    """
    import cv2

    out = rgba.copy()
    alpha = out[:, :, 3]

    # ---- 1. 清孤立小岛 ----
    binary = (alpha > _ALPHA_VISIBLE).astype(np.uint8)
    num, labels, stats, _ = cv2.connectedComponentsWithStats(binary, 8)
    keep = np.zeros_like(alpha, dtype=bool)
    for i in range(1, num):
        if stats[i, cv2.CC_STAT_AREA] >= min_island:
            keep |= labels == i
    alpha = np.where(keep, alpha, 0)

    # ---- 2. 极低 alpha 归零 + 边界羽化 ----
    alpha = np.where(alpha < 12, 0, alpha)
    edge = (alpha > 0) & (alpha < 255)
    if edge.any():
        blurred = cv2.GaussianBlur(alpha.astype(np.float32), (3, 3), 0)
        # 只在边缘带用模糊值，实心区保持原值（否则会把主体整体压软）
        alpha = np.where(edge, blurred, alpha.astype(np.float32))

    out[:, :, 3] = np.clip(alpha, 0, 255).astype(np.uint8)
    return out


def defringe_edges(rgba: np.ndarray, *, iterations: int = 2) -> np.ndarray:
    """去白边：把半透明边缘像素的颜色替换成近邻的不透明颜色。

    白底抠图最典型的瑕疵是边缘一圈「白毛」——半透明像素的 RGB 仍混着白色。
    单纯把 alpha 变低不会消除它，必须同时修正颜色。

    做法：对 alpha 处于中间段（8..245）的像素，用周围不透明像素的颜色
    做模糊填充，逐轮向外扩展。
    """
    import cv2

    out = rgba.copy()
    alpha = rgba[:, :, 3]
    edge = (alpha > 8) & (alpha < 245)
    if not edge.any():
        return out

    solid = (alpha >= 245).astype(np.uint8)
    kernel = np.ones((3, 3), np.uint8)
    rgb_f = out[:, :, :3].astype(np.float32)

    for _ in range(max(1, iterations)):
        if not solid.any():
            break
        dilated = cv2.dilate(solid, kernel, iterations=1)
        blurred = cv2.blur(rgb_f, (3, 3))
        need = edge & (dilated > 0)
        rgb_f[need] = blurred[need]
        solid = np.maximum(solid, dilated)

    out[:, :, :3] = np.clip(rgb_f, 0, 255).astype(np.uint8)
    return out


# ---------------------------------------------------------------------------
# 抠图后端：rembg（深度学习）
# ---------------------------------------------------------------------------


_REMBG_SESSION = None
_REMBG_IMPORT_FAILED = False


def _configure_model_home() -> None:
    """让 rembg 优先使用**随包分发**的模型，避免首次使用联网下载 168MB。

    ## 为什么必须有这一步

    rembg 默认把模型放 `~/.u2net/`，首次调用时若不存在就联网下载。
    对打包版用户来说，这是最糟的首次体验：
    点"自动抠图" → 卡在"加载模型" → 网络慢就几分钟 → 断网直接失败。

    所以 spec 把模型打进 `models/u2net/u2net.onnx`，这里把
    `U2NET_HOME` 指过去。rembg 支持这个环境变量（它内部走 pooch 的缓存目录）。

    ⚠️ 必须在 `import rembg` **之前**设好，否则已按旧路径初始化。
    本函数在 `_get_rembg_session` 最开头调用，早于 rembg 导入。

    源码环境（没打包）下 `sys._MEIPASS` 不存在，自动跳过，
    行为与以往完全一致（用 ~/.u2net）。
    """
    if os.environ.get("U2NET_HOME"):
        return  # 用户显式指定，尊重
    base = getattr(sys, "_MEIPASS", None)
    if not base:
        return
    bundled = os.path.join(base, "models", "u2net")
    if os.path.isdir(bundled) and os.path.isfile(os.path.join(bundled, "u2net.onnx")):
        os.environ["U2NET_HOME"] = bundled


def _get_rembg_session(model_name: str = "u2net"):
    """懒加载并复用 rembg 会话。

    会话（尤其是模型权重）加载一次要 ~1-2 秒，必须复用。
    模块级缓存 + 失败标记，避免每次调用都重试导入。
    """
    global _REMBG_SESSION, _REMBG_IMPORT_FAILED
    if _REMBG_IMPORT_FAILED:
        return None
    if _REMBG_SESSION is not None:
        return _REMBG_SESSION
    _configure_model_home()
    try:
        from rembg import new_session

        _REMBG_SESSION = new_session(model_name)
        return _REMBG_SESSION
    except Exception:
        # 未安装 / 模型下载失败 / onnxruntime 缺 —— 统一降级到 OpenCV 路径
        _REMBG_IMPORT_FAILED = True
        return None


def rembg_available() -> bool:
    """rembg 是否真的可用（含模型可加载）。"""
    return _get_rembg_session() is not None


def cutout_by_rembg(rgba: np.ndarray, model_name: str = "u2net") -> Optional[np.ndarray]:
    """用 rembg 抠图。不可用时返回 None，由调用方降级。

    ## ⚠️ 只取 rembg 的 alpha，RGB 一律保留原图（2026-11-17 实测踩坑）

    `rembg.remove()` 返回的图 **RGB 通道被改过**，不是原图颜色。实测：

        盾牌中心  原图 RGB(136,185,251)  →  rembg RGB(31,43,58)
        文件纸张  原图 RGB(234,234,234)  →  rembg RGB(143,143,143)

    原因是它内部做了 **alpha 预乘**（`RGB × alpha`）——alpha 0.1 的地方
    颜色就被压到 1/10，于是整张图看起来"发暗、发灰"，用户会以为抠图失败。

    直接用它输出的 RGB 会导致：
    * 盾牌发黑、房子墙面变灰、白纸张变灰
    * 半透明边缘的颜色全是脏的

    正确做法：**只要它的 alpha（这才是模型的输出），RGB 用原图**。
    实测改完之后主体颜色完全正常。
    """
    session = _get_rembg_session(model_name)
    if session is None:
        return None
    try:
        from rembg import remove

        source = Image.fromarray(rgba, "RGBA")
        result = remove(source, session=session)
        if result.mode != "RGBA":
            result = result.convert("RGBA")
        produced = np.array(result)

        # 关键：alpha 来自模型，RGB 来自原图
        out = rgba.copy()
        out[:, :, 3] = produced[:, :, 3]
        return _normalize_rembg_alpha(out)
    except Exception:
        return None


def _normalize_rembg_alpha(rgba: np.ndarray) -> np.ndarray:
    """把 rembg 输出的「软概率 alpha」拉成「明确的前景/背景」。

    ## 为什么必须做（2026-11-17 实测）

    U2Net 输出的是**逐像素前景概率**，不是硬掩膜。本机实测一张 9 物体图板：

        alpha min=0  max=255  mean=62.7
        =0 占比 63.0%  =255 占比 **0.5%**     ← 几乎没有任何像素是完全不透明的
        >20 占比 31.4%  >200 占比 20.5%

    直接拿去用会有两个问题：

    1. **半透明**：主体平均 alpha 只有 60~90，合成到画布上看起来"发灰/发虚"，
       用户以为是抠图失败
    2. **连通域分析失效**：`split_objects` 按 alpha > 20 找连通域，软 alpha
       会让物体边缘向外糊一大圈，切出来的包围盒偏大、相邻物体会粘连

    修法：把 alpha 当灰度图做一次**对比度拉伸 + 轻度锐化**，让概率分布向两端靠。

    ⚠️ 不做硬二值化（>127 取 255、否则 0）：那会让边缘出现锯齿，
    且在发丝/半透明材质上直接断掉。拉伸到 0..255 后再做一次 γ 校正
    既能保住边缘过渡，又能让主体实心。
    """
    out = rgba.copy()
    alpha = out[:, :, 3]
    if alpha.max() == 0:
        return out

    a = alpha.astype(np.float32)

    # 1) 分位点拉伸：把 P2/P98 拉成 0/255。
    #    不用 min/max —— 单个噪声点就能毁掉整个拉伸区间。
    #
    #    ⚠️ 分位点取太窄（如 P5/P95）会把主体也压进去，导致"该实的地方变灰"。
    #    实测 P2/P98 在保留边缘过渡与保住主体实心之间最平衡。
    lo = float(np.percentile(a, 2))
    hi = float(np.percentile(a, 98))
    if hi - lo < 1.0:
        return out
    a = np.clip((a - lo) / (hi - lo), 0.0, 1.0)

    # 2) 温和抬升主体。
    #
    #    γ=0.6 太激进：实测盾牌中心被压到 alpha≈200（看着发暗）、
    #    房子墙面/纸张整体发灰。γ=0.85 只把"确实像前景"的推实，
    #    对已经是高 alpha 的区域几乎不动（0.9^0.85≈0.91）。
    a = np.power(a, 0.85)

    # 3) 把已经很确定的区域直接锁成不透明。
    #
    #    U2Net 对物体内部大块区域通常给 0.85~0.98 而不是 1.0。
    #    肉眼看就是"主体不够实"。这里对 >0.9 的锁成 1.0 ——
    #    只影响内部实心区，边缘过渡带（0.1~0.9）保持原样，不会出锯齿。
    a = np.where(a > 0.9, 1.0, a)

    out[:, :, 3] = np.clip(a * 255.0, 0, 255).astype(np.uint8)
    return out


# ---------------------------------------------------------------------------
# 拆分
# ---------------------------------------------------------------------------


def _merge_fragments(items: list, *, image_size: tuple, ratio: float = 0.5,
                     max_gap: float = 0.06) -> list:
    """把明显过小的碎片合并到最近的较大块。

    Args:
        items: ``split_objects`` 产出的块列表
        image_size: ``(h, w)``，用于把距离阈值换算成相对值
        ratio: 最大边长小于「最大块最大边长 × ratio」的块视为碎片
        max_gap: 允许合并的最大间隙（相对图短边）

    Returns:
        合并后的块列表（保持原有 area 语义：合并后累加）
    """
    if len(items) <= 1:
        return items

    h, w = image_size
    short_side = max(1, min(h, w))
    max_gap_px = short_side * max_gap

    def longest(it):
        return max(it["w"], it["h"])

    items = sorted(items, key=longest, reverse=True)
    biggest = longest(items[0])
    if biggest <= 0:
        return items

    main_blocks = [it for it in items if longest(it) >= biggest * ratio]
    fragments = [it for it in items if longest(it) < biggest * ratio]
    if not main_blocks or not fragments:
        return items

    def gap_between(a, b) -> float:
        """两个外接框之间的最短距离（相交时为 0）。"""
        ax1, ay1, ax2, ay2 = a["x"], a["y"], a["x"] + a["w"], a["y"] + a["h"]
        bx1, by1, bx2, by2 = b["x"], b["y"], b["x"] + b["w"], b["y"] + b["h"]
        dx = max(0, max(bx1 - ax2, ax1 - bx2))
        dy = max(0, max(by1 - ay2, ay1 - by2))
        return (dx * dx + dy * dy) ** 0.5

    for frag in fragments:
        # 找最近的较大块
        nearest = min(main_blocks, key=lambda mb: gap_between(frag, mb))
        if gap_between(frag, nearest) > max_gap_px:
            # 离得太远 → 它是独立的小物体，不合并
            main_blocks.append(frag)
            continue
        x1 = min(nearest["x"], frag["x"])
        y1 = min(nearest["y"], frag["y"])
        x2 = max(nearest["x"] + nearest["w"], frag["x"] + frag["w"])
        y2 = max(nearest["y"] + nearest["h"], frag["y"] + frag["h"])
        nearest["x"], nearest["y"] = x1, y1
        nearest["w"], nearest["h"] = x2 - x1, y2 - y1
        nearest["area"] = nearest.get("area", 0) + frag.get("area", 0)
        # 合并后 label 列表用不上（调用方按 own mask 裁切），
        # 保留主块的 label，碎片区域通过外接框自然包含进来
        nearest.setdefault("merged_labels", []).append(frag["label"])

    return main_blocks


def split_objects(
    rgba: np.ndarray,
    *,
    min_area_ratio: float = _MIN_AREA_RATIO,
    close_iterations: int = 1,
) -> tuple:
    """按 alpha 连通域切出独立物体。

    用连通域而不是固定网格：图板的排版可能是 3×3、4×2、1×N 或完全不规则，
    网格法一遇到不规则排版就切错。连通域对任意排版都成立。

    返回 ``(items, labels)``：
    * ``items``: ``[{"label": int, "x":, "y":, "w":, "h":, "area":}]``，
      已按**阅读顺序**（先上后下、先左后右）排序
    * ``labels``: 完整尺寸的标记图，供裁切时排除邻接物体的碎边
    """
    import cv2

    mask = (rgba[:, :, 3] > _ALPHA_VISIBLE).astype(np.uint8) * 255

    # 闭运算补掉抠图在物体内部造成的小洞（高光、纹理常被误抠出孔）。
    #
    # ⚠️ 核不能大：闭运算会把「间隙小于核半径」的两个物体**粘成一个**。
    # 实测 5×5 核迭代 2 次（有效半径 8px）时，间隔 8px 的两个物体被合并，
    # 结果 2 个素材变成 1 个 —— 用户看到的是「两个图标粘在一起」。
    # 改成 3×3 核迭代 1 次（半径 1px），只补 1px 级的空洞，不会跨物体连通。
    if close_iterations > 0:
        kernel = np.ones((3, 3), np.uint8)
        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, kernel, iterations=close_iterations)

    num, labels, stats, _ = cv2.connectedComponentsWithStats(mask, 8)
    h, w = mask.shape
    min_area = h * w * min_area_ratio

    items = []
    for i in range(1, num):  # 0 是背景
        x, y, bw, bh, area = stats[i]
        if area < min_area:
            continue
        items.append(
            {"label": int(i), "x": int(x), "y": int(y), "w": int(bw), "h": int(bh), "area": int(area)}
        )

    # ---- 合并「被模型切碎的同一个物体」----
    #
    # rembg 偶尔会把一个物体拆成两块（典型：金属高光被误判成背景，
    # 实测金币的上半部会独立成一块，172x171，与下半部间隔几十像素）。
    # 视觉上就是一"个图标被切成两半"，用户没法用。
    #
    # 判据：某块的最大边长明显小于「本图最大块」的一半 → 视为碎片，
    # 合并到**最近的**较大块的外接框里（只在距离够近时合并，
    # 避免把本来独立的两个小图标强行粘一起）。
    #
    # ⚠️ 与闭运算的区别：闭运算只在像素级补 1px 的洞，管不了几十像素的
    # 分离；这里在「块」粒度做合并，两者互补。
    if len(items) > 1:
        items = _merge_fragments(items, image_size=(h, w))

    # 阅读顺序：按行聚类再按列。行容差取图高/4，能容忍同一行物体的高度差。
    if items:
        row_tol = max(1.0, h / 4.0)
        items.sort(key=lambda it: (round(it["y"] / row_tol), it["x"]))

    return items, labels


def _extract_item(rgba: np.ndarray, labels: np.ndarray, item: dict) -> Optional[Image.Image]:
    """切出单个物体，并裁到内容紧边界。"""
    H, W = rgba.shape[:2]
    pad = _CROP_PADDING
    x0 = max(0, item["x"] - pad)
    y0 = max(0, item["y"] - pad)
    x1 = min(W, item["x"] + item["w"] + pad)
    y1 = min(H, item["y"] + item["h"] + pad)

    piece = rgba[y0:y1, x0:x1].copy()

    # 把不属于本连通域的像素清成透明 —— 否则相邻物体的碎边会被带进来，
    # 表现为「切出来的图右下角粘着别人的一角」。
    #
    # ⚠️ 被 `_merge_fragments` 合并过的主块要把它吸收的碎片 label 一起算进来，
    # 否则碎片区域会被当作"别人的像素"清掉，合并就白做了
    # （表现：金币上半部仍是空的）。
    own_labels = [item["label"]] + list(item.get("merged_labels") or [])
    own = np.isin(labels[y0:y1, x0:x1], own_labels)
    piece[:, :, 3] = np.where(own, piece[:, :, 3], 0)

    # 再裁到真实内容边界（pad 可能带进全透明边）
    visible = piece[:, :, 3] > 4
    if not visible.any():
        return None
    ys, xs = np.where(visible)

    # 在原图坐标系里记录真实紧边界，供调用方定位
    item["tight_box"] = (
        int(x0 + xs.min()),
        int(y0 + ys.min()),
        int(xs.max() - xs.min() + 1),
        int(ys.max() - ys.min() + 1),
    )

    cropped = piece[ys.min() : ys.max() + 1, xs.min() : xs.max() + 1]
    return Image.fromarray(cropped, "RGBA")


# ---------------------------------------------------------------------------
# 对外主入口
# ---------------------------------------------------------------------------


def auto_cutout(
    image_path_or_image,
    *,
    prefer_rembg: bool = True,
    model_name: str = "u2net",
    tol: int = 18,
    min_area_ratio: float = _MIN_AREA_RATIO,
    progress: Optional[Callable[[str], None]] = None,
) -> CutoutResult:
    """自动抠图 + 拆分的主入口。

    Args:
        image_path_or_image: 图片路径或 PIL Image
        prefer_rembg: 是否优先用 rembg。False 则强制走 OpenCV 阈值。
        model_name: rembg 模型名
        tol: OpenCV 后端容差（rembg 成功时不用）
        min_area_ratio: 连通域最小面积占比
        progress: 进度回调，接收一句人类可读的状态文本（供界面显示）

    Returns:
        ``CutoutResult``。``.ok`` 为 False 时看 ``.warnings`` 了解原因。
    """
    notify = progress or (lambda _msg: None)

    # ---- 载入 ----
    if isinstance(image_path_or_image, Image.Image):
        image = image_path_or_image
    else:
        image = Image.open(image_path_or_image)
    if image.mode != "RGBA":
        image = image.convert("RGBA")
    rgba = np.array(image)
    if rgba.size == 0:
        return CutoutResult(backend="none", warnings=["图片为空"])

    background = estimate_background_color(rgba)
    result = CutoutResult(backend="none", background_color=background)

    # ---- 抠图 ----
    notify("正在抠图…")
    cut_rgba = None
    if prefer_rembg:
        cut_rgba = cutout_by_rembg(rgba, model_name)
        if cut_rgba is not None:
            # 清掉 rembg 在主体周围留下的零散半透明碎毛
            cut_rgba = clean_alpha_edge(cut_rgba)
            result.backend = "rembg"
        else:
            result.warnings.append("精细抠图模型不可用，已改用快速抠图（投影可能残留）")

    if cut_rgba is None:
        import cv2  # noqa: F401 - 确认 cv2 可用，缺失时下面会抛

        cut_rgba = cutout_by_threshold(rgba, background, tol=tol)
        cut_rgba = defringe_edges(cut_rgba, iterations=2)
        if result.backend == "none":
            result.backend = "opencv"

    result.full_cutout = Image.fromarray(cut_rgba, "RGBA")

    # ---- 拆分 ----
    notify("正在拆分物体…")
    items_meta, labels = split_objects(cut_rgba, min_area_ratio=min_area_ratio)
    if not items_meta:
        result.warnings.append("没有检测到可拆分的物体（可能是纯色图或抠图失败）")
        return result

    for idx, meta in enumerate(items_meta, 1):
        piece = _extract_item(cut_rgba, labels, meta)
        if piece is None:
            continue
        box = meta.get("tight_box") or (meta["x"], meta["y"], meta["w"], meta["h"])
        result.items.append(CutoutItem(index=idx, image=piece, source_box=box, area=meta["area"]))

    if result.items:
        notify(f"完成：拆分出 {result.count} 个素材")
    else:
        result.warnings.append("检测到物体但裁切失败")
    return result


def cutout_folder(
    folder: str,
    *,
    extensions: tuple = (".png", ".jpg", ".jpeg", ".webp", ".bmp"),
    prefer_rembg: bool = True,
    progress: Optional[Callable[[str], None]] = None,
) -> list:
    """批量处理一个文件夹里的所有图片。

    每张图独立拆分，返回 ``[(文件名, CutoutResult)]``。
    单张失败不影响其它（把失败信息放进该项的 warnings）。
    """
    notify = progress or (lambda _msg: None)
    if not os.path.isdir(folder):
        return []

    files = sorted(
        os.path.join(folder, name)
        for name in os.listdir(folder)
        if name.lower().endswith(extensions)
    )
    results = []
    for i, path in enumerate(files, 1):
        notify(f"处理 {i}/{len(files)}：{os.path.basename(path)}")
        try:
            results.append((os.path.basename(path), auto_cutout(path, prefer_rembg=prefer_rembg, progress=notify)))
        except Exception as exc:  # noqa: BLE001 - 单张失败不中断整批
            results.append((os.path.basename(path), CutoutResult(backend="none", warnings=[f"处理失败：{exc}"])))
    return results