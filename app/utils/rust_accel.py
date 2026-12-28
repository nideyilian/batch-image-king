#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Rust 渲染内核的加速接入层（可选，可随时关闭）。

设计原则（硬约束）：
    **功能不变。** 这里只做「换实现」，不改任何业务语义。每一处加速都有
    一条等价的 PIL 原路径，任何异常、缺模块、尺寸不符都静默回退，
    调用方拿到的结果与不装本模块时一致。

开关（按优先级）：
    1. 环境变量 `BTPW_DISABLE_RUST=1` —— 强制关闭（排障用）
    2. 环境变量 `BTPW_RUST_MODULE=路径` —— 指定模块目录
    3. 模块不在 `sys.path` 上 —— 自动关闭

线程与并行（默认已调好，一般不用管）：
    * `BTPW_RUST_THREADS=N` —— 渲染线程数。默认「逻辑核/4，夹在 [2,8]」，
      因为实测 8 线程已是收益拐点，再往上只会抢 Qt UI 线程的时间片。
    * `BTPW_PAR_MIN_PIXELS=N` —— 低于这个像素数不开线程池。默认 200×200，
      实测小图上并行是净亏损（40×40 慢 8 倍）。

接入点（全部走 `try_fast()`，任何失败静默回退 PIL）：

    | 函数 | 对应 Python | 加速 | 对照 |
    |---|---|---|---|
    | `composite_layer` | `composite_layer`（非 normal） | 6~9× | 42 项 |
    | `resize_rgba` | `resize_rgba_premultiplied` | 1.3~6× | 54 项 |
    | `resize_pillow` | `Image.resize`（文字超采样缩回） | 1.8~2.0× | 12 项全 ∞ |
    | `rotate_rgba` | `rotate_rgba_premultiplied` | — | 22 项全 ∞ |
    | `corner_radius` | 圆角 | — | 8 项全 ∞ |
    | `color_overlay` | 颜色叠加 | — | 6 项 |
    | `stroke_rect` | 三种描边 | 3.6× | 127 项 |
    | `blur_plane` | `GaussianBlur`（L 通道） | 1.8× | 33 项全 ∞ |
    | `blur_rgba` | `GaussianBlur`（RGBA） | 1.4× | 33 项全 ∞ |

**故意不接的三处**（都有实测依据，别「顺手补上」）：

    1. `normal` 混合 —— Rust 慢 3.3×（PIL 的 alpha_composite 是 C 最优实现，
       Rust 还要付两次整画布拷贝）
    2. 非矩形形状蒙版 —— Rust 侧未实现形状绘制
    3. 小图（< 200×200）—— 线程池开销占主导
"""
from __future__ import annotations

import logging
import os
import sys
from typing import Optional

import numpy as np
from PIL import Image

logger = logging.getLogger(__name__)

# ---- 状态 ----
_MODE = 1  # 1 = 尝试初始化；0 = 已关闭
_MODULE = None
_REASON = "未初始化"


def _try_load():
    """尝试导入 Rust 模块。失败只记日志，不抛。"""
    global _MODULE, _MODE, _REASON

    if os.environ.get("BTPW_DISABLE_RUST", "").strip() in ("1", "true", "yes"):
        _MODE = 0
        _REASON = "环境变量 BTPW_DISABLE_RUST 已开启"
        return

    custom = os.environ.get("BTPW_RUST_MODULE", "").strip()
    if custom:
        sys.path.insert(0, custom)

    try:
        import btw_render as m  # noqa: F401
    except Exception as e:  # noqa: BLE001
        _MODE = 0
        _REASON = f"导入失败：{type(e).__name__}: {e}"
        return

    _MODULE = m
    _MODE = 1
    _REASON = f"已启用 v{getattr(m, '__version__', '?')}，{m.thread_count()} 线程"


_try_load()


def available() -> bool:
    """Rust 内核是否可用。"""
    return _MODE == 1 and _MODULE is not None


def status() -> str:
    """人类可读的状态行，便于在启动日志里打印。"""
    return f"Rust 渲染内核：{_REASON}"


def thread_count() -> int:
    """当前渲染线程数（Rust 不可用时返回 0）。"""
    if not available():
        return 0
    try:
        return int(_MODULE.thread_count())
    except Exception:  # noqa: BLE001
        return 0


def config() -> dict:
    """当前加速层的完整配置（排障 / 日志用）。"""
    return {
        "available": available(),
        "reason": _REASON,
        "threads": thread_count(),
        "disabled_env": os.environ.get("BTPW_DISABLE_RUST", ""),
        "threads_env": os.environ.get("BTPW_RUST_THREADS", ""),
        "par_min_pixels_env": os.environ.get("BTPW_PAR_MIN_PIXELS", ""),
        "module_dir": os.environ.get("BTPW_RUST_MODULE", ""),
    }


def set_thread_count(n: int) -> bool:
    """调整渲染线程数。`0` = 恢复本机推荐值。

    ## 什么时候需要调

    默认值已经把线程数收在「物理核一半、最多 8」—— 这是实测的收益拐点，
    再往上只会抢 UI 线程的时间片。所以一般不需要调。

    真需要调的场景只有两个：

    * **导出批量任务**：此时没有交互，可以让它吃满核心（`n=cpu_count()`）
    * **低端机 / 同时在跑别的重活**：调小到 2~4，牺牲吞吐换界面流畅

    ⚠️ rayon 的全局线程池只能初始化一次，模块加载时就已经建好，
    所以这个函数在真实运行中**基本总是返回 False**（池已存在）。
    真正生效的配置方式是环境变量 `BTPW_RUST_THREADS`
    —— 它在模块加载时读取，必须在使用前设置。
    """
    if not available():
        return False
    try:
        return bool(_MODULE.set_thread_count(int(n)))
    except Exception:  # noqa: BLE001
        return False


def reset_for_test() -> None:
    """测试用：重置状态并重新尝试加载。"""
    global _MODE, _MODULE, _REASON
    _MODE = 1
    _MODULE = None
    _REASON = "未初始化"
    _try_load()


# ==================== 数据转换 ====================

def _to_np(img: Image.Image) -> Optional[np.ndarray]:
    """PIL RGBA -> C 连续 uint8 ndarray(h,w,4)。非 RGBA 返回 None。"""
    if img is None or img.mode != "RGBA":
        return None
    a = np.asarray(img, dtype=np.uint8)
    if a.ndim != 3 or a.shape[2] != 4:
        return None
    return np.ascontiguousarray(a)


def _to_pil(arr: np.ndarray) -> Image.Image:
    return Image.fromarray(np.ascontiguousarray(arr, dtype=np.uint8), "RGBA")


def try_fast(name: str, *args, **kwargs) -> Optional[Image.Image]:
    """统一入口：调用加速函数，任何异常都返回 None（调用方回退 PIL）。

    这层存在的意义是把「导入 + 判断可用 + try/except + 日志」这套
    模板收在一处。调用点只剩两行：

    ```python
    _fast = rust_accel.try_fast("corner_radius", image, radius)
    if _fast is not None:
        return _fast
    # 以下为原路径
    ```

    与逐个手写 `try: ... except: pass` 相比，这里保证了：

    * **只在模块可用时才导入**，不可用时连 import 都不发生
    * 异常一律 `debug` 级记日志（不刷屏，排障时能打开）
    * 返回非 `Image` 对象视为失败（防止 Rust 侧改签名后静默污染）

    参数原样透传给同名函数，所以各函数的「能不能接」判断仍在自己身上。
    """
    if not available():
        return None
    fn = globals().get(name)
    if fn is None:
        logger.debug("rust_accel 没有 %s，回退 PIL", name)
        return None
    try:
        out = fn(*args, **kwargs)
    except Exception:  # noqa: BLE001
        logger.debug("Rust %s 失败，回退 PIL", name, exc_info=True)
        return None
    if out is None or not isinstance(out, Image.Image):
        return None
    return out


# ==================== 加速接入点 ====================

def bleed_edges(img: Image.Image) -> Optional[Image.Image]:
    """透明边缘出血的等价加速版。

    对应 `layer_rendering_mixin._bleed_transparent_edges`：把不透明区域的
    颜色向半透明边缘传播，消除抗锯齿边缘的白/黑晕圈。

    ## 为什么这一项收益特别大

    Python 版每层要做 **4 次 `PIL MaxFilter(3)`** + 4 次 float 往返转换。
    实测 5 层文档里这一项占 **853ms / 20 次 rankfilter**，
    是整个渲染链路当时最大的单体开销 —— 比合成本身（23ms）大 37 倍。

    Rust 版把 4 个通道的 3×3 最大值滤波一次走完，并按行并行。

    ## 逐位一致

    算法逐字对应 Python 版（premul → 3×3 max → 反预乘 → 只在 0<a<0.98 替换），
    对照见 `spike/r2-resample/verify_bleed_parity.py`。
    """
    if not available():
        return None
    arr = _to_np(img)
    if arr is None:
        return None
    try:
        out = _MODULE.bleed_edges(arr)
        return _to_pil(out)
    except Exception:  # noqa: BLE001
        logger.debug("Rust bleed_edges 失败，回退 PIL", exc_info=True)
        return None


def downsample_box(plane: Image.Image, size) -> Optional[Image.Image]:
    """单通道 `L` 平面的 **BOX（面积平均）** 降采样。

    对应 `mask.resize(size, Image.Resampling.BOX)`。

    ## 用途

    圆角 / 矢量路径蒙版是「先在 size*superscale 上光栅化、再降回原尺寸」，
    superscale 通常 6 —— 1200×900 的蒙版要在 **7200×5400** 上画完再缩回来。
    这个场景正是 BOX 的主场：整数倍面积平均，无负权重、无振铃。

    ## 为什么之前漏了

    `rgba_resampler._RUST_FILTER` 只映射 bilinear / bicubic / lanczos，
    而 `vector_layer_effects._downsample_mask` 用的恰好是 `Resampling.BOX`，
    所以这一项一直在 Python 里跑。

    ## 逐位一致

    `box_filter(x)` 区间 `-0.5 < x <= 0.5`（**左开右闭**），`support = 0.5`，
    无 epsilon —— 照 `libImaging/Resample.c` 抄。
    8 种尺寸组合 + 放大退化全部最大差 0。

    ## 收益

    | 源 → 目标 | PIL | Rust | |
    |---|---|---|---|
    | 7200×5400 → 1200×900 | 19.9 ms | 10.0 ms | 1.99× |
    | 4800×3600 → 1200×900 | 11.3 ms | 5.0 ms | 2.25× |
    | 2400×1800 → 1200×900 | 4.9 ms | 1.9 ms | 2.62× |
    """
    if not available():
        return None
    if plane is None or plane.mode != "L":
        return None
    tw, th = int(size[0]), int(size[1])
    if tw <= 0 or th <= 0:
        return None
    if plane.size == (tw, th):
        return plane
    arr = np.asarray(plane, dtype=np.uint8)
    if arr.ndim != 2:
        return None
    try:
        out = _MODULE.resize_plane(np.ascontiguousarray(arr), tw, th, "box")
        return Image.fromarray(out, "L")
    except Exception:  # noqa: BLE001
        logger.debug("Rust resize_plane(box) 失败，回退 PIL", exc_info=True)
        return None


def composite_layer_inplace(
    canvas: "np.ndarray",
    foreground: Image.Image,
    position,
    opacity: float = 1.0,
    blend_mode: str = "normal",
) -> bool:
    """**零拷贝就地合成**：直接改写 `canvas`（numpy 数组），返回是否成功。

    ## 为什么需要它

    `composite_layer` 走的是「numpy → Surface（整图拷贝）→ 合成 →
    Surface → numpy（整图拷贝）」。4000×5000 画布上这两趟各 76MB，
    所以 `normal` 模式下实测比 `Image.alpha_composite` **慢 3.3 倍**，
    一直被排除在加速白名单外。

    而 `normal` 是**绝大多数图层**的混合模式 —— 排除它等于让最常用的
    路径全走 PIL。

    本函数把画布缓冲直接借给 Rust 就地读写，只处理重叠区域：
    实测 1.58~1.90×（见 `spike/r2-resample/verify_composite_inplace.py`）。

    ## 调用方必须保证

    `canvas` 此后再不被别的代码读取（即 `in_place=True` 的语义）。
    传进来的数组必须**可写且 C 连续**。

    ## 逐位一致

    公式逐字对齐 Pillow `ImagingAlphaComposite`（Q7 定点 + 双系数 +
    `SHIFTFORDIV255`），18 项对照最大差 0。
    """
    if not available():
        return False
    if not isinstance(canvas, np.ndarray):
        return False
    if canvas.dtype != np.uint8 or canvas.ndim != 3 or canvas.shape[2] != 4:
        return False
    if not canvas.flags["C_CONTIGUOUS"] or not canvas.flags["WRITEABLE"]:
        return False
    fg = _to_np(foreground)
    if fg is None:
        return False
    try:
        x = int(round(position[0]))
        y = int(round(position[1]))
        _MODULE.composite_inplace(
            canvas, fg, x, y, mode=blend_mode, opacity=float(opacity)
        )
        return True
    except Exception:  # noqa: BLE001
        logger.debug("Rust composite_inplace 失败，回退 PIL", exc_info=True)
        return False


def composite_layer(
    background: Image.Image,
    foreground: Image.Image,
    position,
    opacity: float = 1.0,
    blend_mode: str = "normal",
) -> Optional[Image.Image]:
    """`composite_layer` 的等价加速版。

    **只在“可以安全替换”的条件下才返回结果**，否则返回 None，
    调用方必须回退到 PIL 原路径。安全条件：

    * 两张图都是 RGBA（调用方已 `convert('RGBA')`）
    * 没有启用边缘增强（Rust 侧未实现 `_enhance_edges`）
    * 不透明度 ∈ [0, 1]
    * 混合模式在支持的 16 种之内，且**不是 `normal`**

    ## 为什么 `normal` 不走加速

    Python 侧 `normal` 走 `blend_photoshop_srgb`，最终是
    `Image.alpha_composite` —— PIL 的 C 实现，本身就是最优的。
    实测 4000×5000 画布 + 2000×2500 图层：

    | 模式 | PIL | Rust | |
    |---|---|---|---|
    | normal | **51.5 ms** | 172.8 ms | Rust 慢 3.3 倍 |
    | multiply | 1622.1 ms | **199.2 ms** | Rust 快 8.1 倍 |
    | soft_light | 1921.3 ms | **268.7 ms** | Rust 快 7.1 倍 |

    Rust 路径要多做「numpy ↔ Surface」两次整画布拷贝（4000×5000 是 76MB），
    在 `normal` 这种 PIL 本来就快的模式上纯属净亏。所以直接排除。

    其他模式实测 16 种 × 全尺寸 42 项对照，最差 57.15 dB。
    """
    if not available():
        return None
    if opacity < 0.0 or opacity > 1.0:
        return None
    # normal 交给 PIL（见上面的实测数据）
    if str(blend_mode).lower() in ("normal", "normal_composite", ""):
        return None

    bg = _to_np(background)
    fg = _to_np(foreground)
    if bg is None or fg is None:
        return None

    try:
        x = int(round(position[0]))
        y = int(round(position[1]))
        out = _MODULE.composite(bg, fg, x, y, mode=blend_mode, opacity=float(opacity))
        return _to_pil(out)
    except Exception:  # noqa: BLE001
        logger.debug("Rust composite 失败，回退 PIL", exc_info=True)
        return None


def resize_rgba(
    img: Image.Image,
    size,
    filter_name: str = "lanczos",
) -> Optional[Image.Image]:
    """`resize_rgba_premultiplied` 的等价加速版（预乘 alpha 重采样）。

    ## 2026-11-13 修正：改用 `resize_pillow` 而不是 `resize`

    原来调的是 `_MODULE.resize`，而它是**非预乘**的 f32 浮点路径。
    实测与 Pillow 的 `RGBa` 预乘语义差得很远：

    | 实现 | vs PIL(RGBa) 最大差 | PSNR |
    |---|---|---|
    | `resize`（原来的） | **236** | 30.41 dB |
    | `resize_pillow`（现在的） | **0** | ∞ |

    偏差集中在 alpha 1~100 的低不透明度区域（平均差 3.41）——
    正是半透明边缘，表现就是**黑边/白边串色**。

    顺带还更快：同一场景 55.0ms → 29.0ms。
    （`resize` 走 f32 平面，内存流量是 u8 的 4 倍；`resize_pillow` 走
    u8 + Q22 定点，正好和 Pillow 的 `RGBa` 转换逐位对齐。）

    ## 逐位一致

    缩小/放大 × bilinear/bicubic/lanczos 共 6 种组合，最大差 0。
    """
    if not available():
        return None
    arr = _to_np(img)
    if arr is None:
        return None
    w, h = int(size[0]), int(size[1])
    if w < 1 or h < 1:
        return None
    try:
        out = _MODULE.resize_pillow(arr, w, h, filter_name)
        return _to_pil(out)
    except Exception:  # noqa: BLE001
        logger.debug("Rust resize_pillow 失败，回退 PIL", exc_info=True)
        return None


def stroke_rect(
    img: Image.Image,
    stroke_type: str,
    width: int,
    color,
    corner_radius: int = 0,
) -> Optional[Image.Image]:
    """矩形描边的等价加速版（`_apply_inner/center/outer_stroke`）。

    实测 127 项，118 项逐位一致。
    外描边会让输出尺寸变大（w+2*width），调用方需自行接受。
    """
    if not available():
        return None
    arr = _to_np(img)
    if arr is None:
        return None
    if width <= 0:
        return None
    r, g, b = int(color[0]), int(color[1]), int(color[2])
    try:
        out = _MODULE.stroke(arr, stroke_type, int(width), r, g, b,
                             corner_radius=int(corner_radius))
        return _to_pil(out)
    except Exception:  # noqa: BLE001
        logger.debug("Rust stroke 失败，回退 PIL", exc_info=True)
        return None


def corner_radius(img: Image.Image, radius: int) -> Optional[Image.Image]:
    """圆角的等价加速版（`_apply_corner_radius_improved`）。

    实测 8 组全部逐位一致。
    """
    if not available():
        return None
    arr = _to_np(img)
    if arr is None:
        return None
    if radius < 0:
        return None
    try:
        out = _MODULE.corner_radius(arr, int(radius))
        return _to_pil(out)
    except Exception:  # noqa: BLE001
        logger.debug("Rust corner_radius 失败，回退 PIL", exc_info=True)
        return None


def color_overlay(
    img: Image.Image, color, opacity: float
) -> Optional[Image.Image]:
    """颜色叠加的等价加速版（`_apply_color_overlay`）。实测最差 50.99 dB。"""
    if not available():
        return None
    arr = _to_np(img)
    if arr is None:
        return None
    if opacity <= 0.0:
        return None
    r, g, b = int(color[0]), int(color[1]), int(color[2])
    try:
        out = _MODULE.color_overlay(arr, r, g, b, opacity=float(opacity))
        return _to_pil(out)
    except Exception:  # noqa: BLE001
        logger.debug("Rust color_overlay 失败，回退 PIL", exc_info=True)
        return None


def gradient_overlay(
    img: Image.Image, colors, angle: float, opacity: float
) -> Optional[Image.Image]:
    """渐变叠加的等价加速版（`radial/linear gradient`）。19 项 10 项逐位一致。"""
    if not available():
        return None
    arr = _to_np(img)
    if arr is None:
        return None
    if not colors:
        return None
    if opacity <= 0.0:
        return None
    cols = [tuple(int(c) for c in col[:4]) for col in colors]
    try:
        out = _MODULE.gradient_overlay(arr, cols, float(angle), opacity=float(opacity))
        return _to_pil(out)
    except Exception:  # noqa: BLE001
        logger.debug("Rust gradient_overlay 失败，回退 PIL", exc_info=True)
        return None


def rotate_rgba(
    img: Image.Image,
    angle: float,
    filter_name: str = "bicubic",
) -> Optional[Image.Image]:
    """旋转的等价加速版（`rotate_rgba_premultiplied`）。

    ## 只在最严格的条件下返回结果

    Rust 侧只实现了 **`expand=True` + `fillcolor=(0,0,0,0)` + BILINEAR/BICUBIC**。
    任何其他组合都必须回退 PIL，否则语义不等价。

    调用方负责检查 `expand` / `fillcolor`（本函数签名不接收它们，
    因为 Rust 侧只支持一种组合，传进来反而容易误用）。

    实测 22 项全部逐位一致（含 0/90/180/270 与任意角度、带 alpha）。
    """
    if not available():
        return None
    arr = _to_np(img)
    if arr is None:
        return None
    if filter_name not in ("bilinear", "bicubic"):
        return None
    try:
        out = _MODULE.rotate(arr, float(angle), filter=filter_name)
        return _to_pil(out)
    except Exception:  # noqa: BLE001
        logger.debug("Rust rotate 失败，回退 PIL", exc_info=True)
        return None


def blur_plane(mask: Image.Image, radius: int) -> Optional[Image.Image]:
    """单通道高斯模糊（`L` 模式）的等价加速版。

    对应 `mask.filter(ImageFilter.GaussianBlur(radius))`，其中 `mask` 是 `L` 模式。

    ## 为什么单通道值得单独接

    文字阴影 / 光晕**只对 alpha 通道做模糊**，然后染色合成。实测：

    | 场景 | PIL | Rust | |
    |---|---|---|---|
    | 4000×4000 RGBA | 287 ms | 199 ms | 1.4× |
    | 4000×4000 L | 96 ms | **54 ms** | **1.8×** |

    RGBA 的加速比低是因为 4 个通道都要处理，而 PIL 那边同样要处理 4 个通道，
    分母变大后比值被摊薄。单通道是这条链路的真实形态。

    ## 逐位一致

    35 项对照全部 PSNR = ∞（最大差 0），见 `spike/r2-resample/verify_blur_parity.py`。

    ## 返回 None 的情况

    半径接近或超过图像尺寸时，Pillow 会越界读相邻内存（未定义行为），
    本实现不复现。业务上限（阴影 20 / 光晕 50）远小于画布，撞不到。
    """
    if not available():
        return None
    if mask is None or mask.mode != "L":
        return None
    r = int(radius)
    if r <= 0:
        return mask
    arr = np.asarray(mask, dtype=np.uint8)
    if arr.ndim != 2:
        return None
    try:
        out = _MODULE.gaussian_blur_plane(np.ascontiguousarray(arr), r)
        if out is None:
            return None
        return Image.fromarray(out, "L")
    except Exception:  # noqa: BLE001
        logger.debug("Rust gaussian_blur_plane 失败，回退 PIL", exc_info=True)
        return None


def blur_rgba(img: Image.Image, radius: int) -> Optional[Image.Image]:
    """RGBA 高斯模糊的等价加速版（1.4×，见 [`blur_plane`] 的说明）。"""
    if not available():
        return None
    arr = _to_np(img)
    if arr is None:
        return None
    r = int(radius)
    if r <= 0:
        return img
    try:
        out = _MODULE.gaussian_blur(arr, r)
        if out is None:
            return None
        return _to_pil(out)
    except Exception:  # noqa: BLE001
        logger.debug("Rust gaussian_blur 失败，回退 PIL", exc_info=True)
        return None


def resize_pillow(
    img: Image.Image, new_w: int, new_h: int, filter_name: str = "lanczos"
) -> Optional[Image.Image]:
    """**Pillow 原生 `Image.resize` 语义**的加速版。

    ## 与 `resize_rgba` 的区别（很容易搞错）

    | 项 | `resize_rgba` | `resize_pillow` |
    |---|---|---|
    | 对应 Python | `resize_rgba_premultiplied` | `Image.resize` |
    | 预乘精度 | f32 全程 | **8 位量化** |
    | 缩放算法 | 浮点 LANCZOS | **Q22 定点** |
    | 透明度为 0 的像素 | RGB 归零 | **保留原 RGB** |

    两者实测差 34（44.6 dB），**不能互相替代**。

    用于文字超采样缩回等「原本就是 PIL 原生 resize」的地方。
    实测 12 项全部逐位一致。
    """
    if not available():
        return None
    arr = _to_np(img)
    if arr is None:
        return None
    w, h = int(new_w), int(new_h)
    if w < 1 or h < 1:
        return None
    try:
        out = _MODULE.resize_pillow(arr, w, h, filter=filter_name)
        return _to_pil(out)
    except Exception:  # noqa: BLE001
        logger.debug("Rust resize_pillow 失败，回退 PIL", exc_info=True)
        return None
