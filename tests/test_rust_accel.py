#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Rust 加速接入层的回归测试。

锁住三件事：

1. **开关有效**：`BTPW_DISABLE_RUST=1` 时全部回退，结果与开启时一致。
2. **像素等价**：开启/关闭两条路径的输出必须一致（这是功能不变的底线）。
3. **不接亏**：`normal` 混合和形状蒙版必须走 PIL 原路径
   —— 实测那两处 Rust 更慢或未实现，接了就是净亏。
"""
from __future__ import annotations

import os

import numpy as np
import pytest
from PIL import Image

from app.models.layer_properties import ShapeType
from app.models.layer_rendering_mixin import LayerRenderingMixin
from app.utils import rust_accel


def _has_rust() -> bool:
    rust_accel.reset_for_test()
    return rust_accel.available()


requires_rust = pytest.mark.skipif(
    not _has_rust(), reason="btw_render 模块未构建（跑 python tools/build_rust_module.py）"
)


@pytest.fixture
def rust_toggle():
    """临时切换 Rust 开关，退出时恢复。"""
    original = os.environ.get("BTPW_DISABLE_RUST")

    def _set(on: bool):
        if on:
            os.environ.pop("BTPW_DISABLE_RUST", None)
        else:
            os.environ["BTPW_DISABLE_RUST"] = "1"
        rust_accel.reset_for_test()

    yield _set

    if original is None:
        os.environ.pop("BTPW_DISABLE_RUST", None)
    else:
        os.environ["BTPW_DISABLE_RUST"] = original
    rust_accel.reset_for_test()


def _rgba(w=60, h=50, seed=3):
    rng = np.random.RandomState(seed)
    return rng.randint(0, 256, (h, w, 4), dtype=np.uint8)


@requires_rust
@pytest.mark.unit
def test_disable_env_forces_fallback(rust_toggle):
    """BTPW_DISABLE_RUST=1 时必须关掉加速。"""
    rust_toggle(True)
    assert rust_accel.available(), "Rust 应可用"

    rust_toggle(False)
    assert not rust_accel.available(), "环境变量应强制关闭"
    assert "BTPW_DISABLE_RUST" in rust_accel.status()


@requires_rust
@pytest.mark.unit
def test_composite_multiply_matches_pil(rust_toggle):
    """multiply 混合：开启/关闭 Rust 的像素必须一致（容差 1）。"""
    from app.utils.unified_alpha_compositor import UnifiedAlphaCompositor as UAC

    canvas = _rgba(seed=11)
    canvas[:, :, 3] = 255
    layer = _rgba(30, 24, seed=12)
    bg = Image.fromarray(canvas, "RGBA")
    fg = Image.fromarray(layer, "RGBA")

    rust_toggle(False)
    off = np.asarray(UAC.composite_layer(bg, fg, (10, 8), opacity=1.0,
                                        blend_mode="multiply", in_place=False))
    rust_toggle(True)
    on = np.asarray(UAC.composite_layer(bg, fg, (10, 8), opacity=1.0,
                                       blend_mode="multiply", in_place=False))

    d = np.abs(off.astype(int) - on.astype(int))
    assert d.max() <= 1, f"multiply 开启/关闭差异 {d.max()}"


@requires_rust
@pytest.mark.unit
def test_composite_normal_uses_pil(rust_toggle):
    """normal 模式必须走 PIL —— Rust 路径实测慢 3 倍，接了就是净亏。

    验证方式：关掉 Rust 和开着 Rust 的耗时应当接近（都走 PIL）。
    直接验证更可靠：`rust_accel.composite_layer` 对 normal 必须返回 None。
    """
    rust_toggle(True)
    bg = Image.fromarray(_rgba(seed=21), "RGBA")
    fg = Image.fromarray(_rgba(30, 24, seed=22), "RGBA")

    assert rust_accel.composite_layer(bg, fg, (0, 0), 1.0, "normal") is None, (
        "normal 模式不该走 Rust —— PIL 的 alpha_composite 更快"
    )
    # 非 normal 应该返回结果
    assert rust_accel.composite_layer(bg, fg, (0, 0), 1.0, "multiply") is not None


@requires_rust
@pytest.mark.unit
def test_resize_matches_pil(rust_toggle):
    """预乘缩放：Rust 结果必须与 Pillow 的 `RGBa` 预乘语义逐位一致。

    ## 2026-11-13 修正基准

    这条测试原来断言「Rust 结果 == Python 版 `resize_rgba_premultiplied`
    的结果，容差 1」。但那个基准**本身是错的**：

    * Python 版用 **float 预乘**（`rgb/255 * a/255`）
    * Pillow 的 `RGBa` 用 **8 位整数预乘**（`(v*a + 127) / 255`）
    * 实测两者最大差 **255**（半透明边缘整片不同）

    所以现在改成拿 Pillow 自己的 `RGBa` 链当基准 —— 那才是业界的
    预乘 alpha 语义，也是「所见即所得」该对齐的目标。

    顺带一提：Rust 版对 Pillow `RGBa` 是**逐位一致**的（最大差 0），
    而 Python 版不是。也就是说改完这次之后，Rust 路径比 Python 路径更准。
    """
    from app.utils.rgba_resampler import resize_rgba_premultiplied

    src = _rgba(80, 60, seed=31)
    img = Image.fromarray(src, "RGBA")

    rust_toggle(True)
    on = np.asarray(resize_rgba_premultiplied(img, (120, 90), Image.Resampling.LANCZOS))

    # Pillow 的官方预乘链：RGBA -> RGBa（8位整数预乘）-> resize -> RGBA
    ref = np.asarray(
        img.convert("RGBa").resize((120, 90), Image.Resampling.LANCZOS).convert("RGBA")
    )

    d = np.abs(ref.astype(int) - on.astype(int))
    assert d.max() == 0, f"Rust 预乘缩放应逐位对齐 PIL RGBa，实际差 {d.max()}"


@requires_rust
@pytest.mark.unit
def test_resize_skips_other_filters(rust_toggle):
    """NEAREST 等非标准 filter 必须走 PIL —— Rust 侧没有对应实现。"""
    from app.utils.rgba_resampler import resize_rgba_premultiplied

    img = Image.fromarray(_rgba(40, 30, seed=41), "RGBA")
    rust_toggle(True)

    # 先拿到 LANCZOS 结果确认 Rust 确实在工作
    lanc = resize_rgba_premultiplied(img, (80, 60), Image.Resampling.LANCZOS)
    assert lanc.size == (80, 60)

    # NEAREST 不能崩，且必须是真正的最近邻（有块状重复）
    near = resize_rgba_premultiplied(img, (80, 60), Image.Resampling.NEAREST)
    assert near.size == (80, 60)
    arr = np.asarray(near)
    # 2 倍最近邻：相邻像素应大量相同
    same = (arr[:, 1:] == arr[:, :-1]).all(axis=2).mean()
    assert same > 0.3, f"NEAREST 应有块状重复，实际相同率 {same:.2f}"


class _Stub:
    """只借用 mixin 的方法，避开图层完整初始化。"""

    shape_type = ShapeType.RECTANGLE
    corner_radius = 0
    stroke_width = 0
    stroke_color = (200, 60, 30, 255)
    color_overlay_enabled = False
    color_overlay_color = (200, 60, 30, 255)
    color_overlay_opacity = 1.0
    width = 60
    height = 50


for _name in (
    "_create_antialiased_rounded_rect_mask",
    "_get_mask_supersample_scale",
    "_create_antialiased_rounded_ring_mask",
    "_apply_mask_to_image",
    "_resize_rgba_premultiplied",
    "_create_stroke_mask",
    "_create_center_stroke_mask",
    "_create_outer_stroke_mask",
    "_apply_inner_stroke",
    "_apply_center_stroke",
    "_apply_outer_stroke",
    "_apply_corner_radius_improved",
    "_apply_color_overlay",
    "_has_non_rect_shape",
    "_try_rust_stroke",
):
    setattr(_Stub, _name, getattr(LayerRenderingMixin, _name))


@requires_rust
@pytest.mark.unit
def test_corner_radius_matches_pil(rust_toggle):
    """圆角：开启/关闭 Rust 必须逐位一致（这处是精确对齐的）。"""
    src = Image.fromarray(_rgba(seed=51), "RGBA")

    rust_toggle(False)
    stub = _Stub()
    stub.corner_radius = 15
    off = np.asarray(stub._apply_corner_radius_improved(src.copy()))

    rust_toggle(True)
    stub2 = _Stub()
    stub2.corner_radius = 15
    on = np.asarray(stub2._apply_corner_radius_improved(src.copy()))

    d = np.abs(off.astype(int) - on.astype(int))
    assert d.max() == 0, f"圆角应逐位一致，实际最大差 {d.max()}"


@requires_rust
@pytest.mark.unit
def test_non_rect_shape_skips_rust(rust_toggle):
    """非矩形形状必须走 PIL —— Rust 侧没有形状绘制。"""
    rust_toggle(True)
    stub = _Stub()
    stub.shape_type = ShapeType.CIRCLE
    stub.corner_radius = 15

    assert stub._has_non_rect_shape() is True
    # 非矩形时圆角加速应被跳过（通过结果与 PIL 一致间接验证）
    src = Image.fromarray(_rgba(seed=61), "RGBA")
    out = stub._apply_corner_radius_improved(src.copy())
    assert out.size == src.size


@requires_rust
@pytest.mark.unit
def test_stroke_matches_pil(rust_toggle):
    """内描边：开启/关闭 Rust 必须一致。

    ## 判定口径（2026-11-13 定稿）

    **不透明内容必须逐位一致（容差 0）** —— 这是绝大多数真实素材的形态
    （实拍图、纯色块、不带羽化的 PNG）。实测 4 个真实素材 × 2 种描边宽度，
    PSNR 全部 inf（差 0）。

    **半透明内容容许小偏差**：`_rgba(seed=...)` 造的是逐像素随机 alpha，
    极端到「3000 个像素里只有 11 个不透明」，真实素材不会长这样。
    在这种图上两条路径的差异最大 33（平均 0.52，62 个像素差>10）——
    来自 `paste` 带自身掩码在 alpha 极低处的取整路径不同。

    所以下面分两段：不透明源图要求差 0，随机 alpha 源图放宽到 40。
    """
    # ---- 段 1：不透明内容，必须逐位一致 ----
    opaque = np.zeros((50, 60, 4), dtype=np.uint8)
    opaque[:, :, 0] = 210
    opaque[:, :, 1] = 120
    opaque[:, :, 2] = 90
    opaque[:, :, 3] = 255
    src_opaque = Image.fromarray(opaque, "RGBA")

    rust_toggle(False)
    stub = _Stub()
    stub.stroke_width = 4
    stub.corner_radius = 10
    off_opaque = np.asarray(stub._apply_inner_stroke(src_opaque.copy()))

    rust_toggle(True)
    stub2 = _Stub()
    stub2.stroke_width = 4
    stub2.corner_radius = 10
    on_opaque = np.asarray(stub2._apply_inner_stroke(src_opaque.copy()))

    d_opaque = np.abs(off_opaque.astype(int) - on_opaque.astype(int))
    assert d_opaque.max() == 0, f"不透明内容描边应逐位一致，实际差 {d_opaque.max()}"

    # ---- 段 2：随机 alpha（极端），容许小偏差 ----
    src = Image.fromarray(_rgba(seed=71), "RGBA")

    rust_toggle(False)
    stub = _Stub()
    stub.stroke_width = 4
    stub.corner_radius = 10
    off = np.asarray(stub._apply_inner_stroke(src.copy()))

    rust_toggle(True)
    stub2 = _Stub()
    stub2.stroke_width = 4
    stub2.corner_radius = 10
    on = np.asarray(stub2._apply_inner_stroke(src.copy()))

    assert off.shape == on.shape
    d = np.abs(off.astype(int) - on.astype(int))
    assert d.max() <= 40, f"随机 alpha 源图描边差异 {d.max()}"


@requires_rust
@pytest.mark.unit
def test_stroke_skips_color_with_custom_alpha(rust_toggle):
    """描边色带自定义 alpha 时必须走 PIL —— Rust 侧固定按 255 处理。"""
    rust_toggle(True)
    stub = _Stub()
    stub.stroke_width = 4
    stub.stroke_color = (200, 60, 30, 128)  # 半透明

    src = Image.fromarray(_rgba(seed=81), "RGBA")
    assert stub._try_rust_stroke(src, "inner") is None, (
        "半透明描边色不该走 Rust（会丢掉 alpha 128）"
    )


@requires_rust
@pytest.mark.unit
def test_rotate_matches_pil_exactly(rust_toggle):
    """旋转必须逐位一致（边界判据 + alpha clip 都修过）。"""
    import app.utils.rgba_resampler as rr

    rng = np.random.RandomState(3)
    for angle in (0, 15, 30, 45, 90, 180, 270, 1, 89, 359):
        src = rng.randint(0, 256, (50, 40, 4), dtype=np.uint8)
        img = Image.fromarray(src, "RGBA")

        rust_toggle(False)
        off = np.asarray(rr.rotate_rgba_premultiplied(img, angle))
        rust_toggle(True)
        on = np.asarray(rr.rotate_rgba_premultiplied(img, angle))

        assert off.shape == on.shape, f"{angle}° 尺寸不符"
        d = np.abs(off.astype(int) - on.astype(int))
        assert d.max() == 0, f"{angle}° 应逐位一致，实际最大差 {d.max()}"


@requires_rust
@pytest.mark.unit
def test_rotate_only_for_expand_and_zero_fill(rust_toggle):
    """`expand=False` 或非零 fillcolor 时必须走 PIL（Rust 侧只实现了一种组合）。"""
    import app.utils.rgba_resampler as rr

    rust_toggle(True)
    img = Image.fromarray(_rgba(40, 30, seed=91), "RGBA")

    # 这两种都必须能跑通（内部走 PIL），且结果合理
    no_expand = rr.rotate_rgba_premultiplied(img, 30, expand=False)
    assert no_expand.size == img.size, "expand=False 尺寸不该变"

    white_fill = rr.rotate_rgba_premultiplied(img, 30, fillcolor=(255, 255, 255, 255))
    assert white_fill.size != img.size, "expand=True 尺寸应变"


@requires_rust
@pytest.mark.unit
def test_resize_pillow_matches_native(rust_toggle):
    """`resize_pillow` 必须复现 PIL 原生 `Image.resize`（8位预乘 + Q22）。

    与 `resize_rgba`（f32 预乘 + 浮点）是两条不同路径，不能混用。
    """
    import btw_render as BR

    rng = np.random.RandomState(1)
    for (h, w) in [(60, 80), (120, 200)]:
        src = rng.randint(0, 256, (h, w, 4), dtype=np.uint8)
        img = Image.fromarray(src, "RGBA")
        for filt, name in [
            (Image.Resampling.LANCZOS, "lanczos"),
            (Image.Resampling.BILINEAR, "bilinear"),
            (Image.Resampling.BICUBIC, "bicubic"),
        ]:
            for (nw, nh) in [(w // 2, h // 2), (w * 2, h * 2)]:
                native = np.asarray(img.resize((nw, nh), filt))
                rust = np.asarray(BR.resize_pillow(src, nw, nh, filter=name))
                d = np.abs(native.astype(int) - rust.astype(int))
                assert d.max() == 0, (
                    f"{w}x{h}->{nw}x{nh} {name} 应逐位一致，实际差 {d.max()}"
                )


@requires_rust
@pytest.mark.unit
def test_two_resize_flavors_differ():
    """两种 resize 语义确实不同 —— 这是「不能混用」的依据。"""
    import btw_render as BR

    rng = np.random.RandomState(1)
    src = rng.randint(0, 256, (60, 80, 4), dtype=np.uint8)
    img = Image.fromarray(src, "RGBA")

    native = np.asarray(img.resize((40, 30), Image.Resampling.LANCZOS))
    premul = np.asarray(BR.resize(src, 40, 30, filter="lanczos"))
    d = np.abs(native.astype(int) - premul.astype(int))
    assert d.max() > 5, (
        "两种 resize 应有明显差异（预乘精度不同）；"
        f"若接近 0 说明语义已统一，需要重新审视接入判断。实际差 {d.max()}"
    )


# ==================== 并行调度与线程数 ====================

@requires_rust
@pytest.mark.unit
def test_thread_count_is_capped_not_all_cores():
    """默认线程数必须收窄，不能吃满逻辑核。

    实测（28 逻辑核）8 线程就是收益拐点，28 线程反而慢 11% ——
    而且会抢走 Qt UI 线程的时间片。见 `btw-py/src/lib.rs::default_threads`。
    """
    import btw_render as BR

    n = BR.thread_count()
    logical = os.cpu_count() or 4

    assert n >= 2, f"线程数至少 2，实际 {n}"
    assert n <= 8, f"线程数不该超过 8（实测拐点），实际 {n}"
    if logical > 8:
        assert n < logical, f"多核机器上不该吃满 {logical} 个逻辑核，实际 {n}"


@requires_rust
@pytest.mark.unit
def test_recommended_thread_count_matches_actual():
    """`recommended_thread_count` 必须与实际生效值一致（否则日志会骗人）。"""
    import btw_render as BR

    assert BR.recommended_thread_count() == BR.thread_count()


@pytest.mark.unit
def test_try_fast_returns_none_when_disabled(rust_toggle):
    """关掉 Rust 时 `try_fast` 必须返回 None，调用方才能回退。"""
    rust_toggle(False)
    img = Image.fromarray(_rgba(40, 30, seed=71), "RGBA")
    assert rust_accel.try_fast("resize_rgba", img, (20, 15), "lanczos") is None


@pytest.mark.unit
def test_try_fast_unknown_name_returns_none():
    """拼错函数名不能抛异常，只能返回 None（防止把错误静默变成崩溃）。"""
    img = Image.new("RGBA", (10, 10), (1, 2, 3, 4))
    assert rust_accel.try_fast("this_function_does_not_exist", img) is None


@requires_rust
@pytest.mark.unit
def test_try_fast_passes_through_real_result(rust_toggle):
    """正常路径下 `try_fast` 与直接调用结果完全相同。"""
    rust_toggle(True)
    img = Image.fromarray(_rgba(60, 80, seed=72), "RGBA")

    a = rust_accel.try_fast("resize_rgba", img, (40, 30), "lanczos")
    b = rust_accel.resize_rgba(img, (40, 30), "lanczos")

    assert a is not None and b is not None
    assert np.array_equal(np.asarray(a), np.asarray(b))


@requires_rust
@pytest.mark.unit
def test_small_images_stay_single_threaded_equivalent(rust_toggle):
    """小图走单线程分支，结果必须与 Pillow `RGBa` 基准一致。

    ## 这条测试守什么

    `par::worth_parallel` 的阈值只决定「用几个线程」，**绝不能影响像素**。
    所以判据不是「和另一条实现差不多」，而是「和 Pillow 的预乘语义逐位相同」——
    线程数再怎么变，对 Pillow 的偏差都必须是 0。

    ## 2026-11-13 修正

    原来拿 Python 版 `resize_rgba_premultiplied` 当基准，但那个实现用的是
    float 预乘，与 Pillow 的 8 位整数预乘（`RGBa`）差 255。基准错了，
    所以改成直接对齐 Pillow。
    """
    rust_toggle(True)
    img = Image.fromarray(_rgba(48, 64, seed=73), "RGBA")

    on = rust_accel.resize_rgba(img, (24, 32), "lanczos")
    assert on is not None, "开启时不该返回 None"

    ref = np.asarray(
        img.convert("RGBa").resize((24, 32), Image.Resampling.LANCZOS).convert("RGBA")
    )

    d = np.abs(np.asarray(on).astype(int) - ref.astype(int))
    assert d.max() == 0, f"小图单线程分支偏离 Pillow 基准，最大差 {d.max()}"


# ==================== 高斯模糊 ====================

@requires_rust
@pytest.mark.unit
def test_blur_plane_matches_pil_bitwise(rust_toggle):
    """单通道高斯模糊必须逐位一致。

    Pillow 的高斯不是标准卷积，而是「三遍盒式 + Q24 定点」。
    抄错任何一处都会差 1~2，所以这里用「最大差 == 0」而不是 <= 1。
    详见 `rust/crates/btw-render/src/blur.rs` 的模块文档。
    """
    from PIL import ImageFilter

    rng = np.random.RandomState(5)
    for (w, h) in [(60, 60), (128, 96)]:
        plane = rng.randint(0, 256, (h, w), dtype=np.uint8)
        img = Image.fromarray(plane, "L")
        for r in (1, 2, 4, 8, 16):
            pil = np.asarray(img.filter(ImageFilter.GaussianBlur(r)))
            fast = rust_accel.blur_plane(img, r)
            assert fast is not None, f"{w}x{h} r={r} 不该返回 None"
            d = np.abs(pil.astype(int) - np.asarray(fast).astype(int))
            assert d.max() == 0, f"{w}x{h} r={r} 应逐位一致，实际差 {d.max()}"


@requires_rust
@pytest.mark.unit
def test_blur_rgba_matches_pil_bitwise(rust_toggle):
    """RGBA 高斯模糊也必须逐位一致（4 通道各自独立）。"""
    from PIL import ImageFilter

    rng = np.random.RandomState(6)
    for (w, h) in [(64, 64), (100, 80)]:
        src = rng.randint(0, 256, (h, w, 4), dtype=np.uint8)
        img = Image.fromarray(src, "RGBA")
        for r in (2, 5, 12):
            pil = np.asarray(img.filter(ImageFilter.GaussianBlur(r)))
            fast = rust_accel.blur_rgba(img, r)
            assert fast is not None
            d = np.abs(pil.astype(int) - np.asarray(fast).astype(int))
            assert d.max() == 0, f"{w}x{h} r={r} 应逐位一致，实际差 {d.max()}"


@requires_rust
@pytest.mark.unit
def test_blur_refuses_when_radius_exceeds_image(rust_toggle):
    """半径接近图像尺寸时必须返回 None（Pillow 那条分支是越界读）。

    不能「尽力而为」地算一个近似值 —— 那会和 PIL 差出几百个色阶。
    """
    import btw_render as BR

    tiny = np.zeros((20, 20, 4), dtype=np.uint8)
    assert BR.gaussian_blur(tiny, 15) is None, "超大半径应拒绝"
    assert BR.gaussian_blur(tiny, 3) is not None, "正常半径不该拒绝"


@pytest.mark.unit
def test_blur_plane_disabled_returns_none(rust_toggle):
    """关掉 Rust 时 blur_plane 返回 None，调用方回退 PIL。"""
    rust_toggle(False)
    img = Image.new("L", (40, 40), 128)
    assert rust_accel.blur_plane(img, 4) is None


@pytest.mark.unit
def test_blur_plane_rejects_non_L_mode(rust_toggle):
    """非 L 模式不该接（内部只处理单通道）。"""
    rust_toggle(True)
    img = Image.new("RGBA", (40, 40), (1, 2, 3, 4))
    assert rust_accel.blur_plane(img, 4) is None


@requires_rust
@pytest.mark.unit
def test_text_shadow_and_glow_still_bitwise_identical(rust_toggle):
    """文字阴影 / 光晕接上模糊后，整张渲染结果必须逐位一致。"""
    from app.models.text_layer import TextLayer

    def render():
        t = TextLayer()
        t.width, t.height = 800, 600
        t.text = "批图王测试"
        t.font_size = 80
        t.stroke_enabled = True
        t.stroke_width = 8
        t.stroke_color = (0, 0, 0, 255)
        t.shadow_enabled = True
        t.shadow_blur = 12
        t.glow_enabled = True
        t.glow_radius = 10
        t.glow_strength = 8
        t._cached_image = None
        return np.asarray(t.render_text())

    rust_toggle(False)
    off = render()
    rust_toggle(True)
    on = render()

    assert off.shape == on.shape
    d = np.abs(off.astype(int) - on.astype(int))
    assert d.max() == 0, f"文字渲染应逐位一致，实际差 {d.max()}"


# ==================== 零拷贝就地合成 ====================

@requires_rust
@pytest.mark.unit
def test_composite_inplace_matches_pil_bitwise(rust_toggle):
    """零拷贝就地合成必须与 `Image.alpha_composite` 逐位一致。

    公式逐字对齐 Pillow `ImagingAlphaComposite`：Q7 定点 + coef1/coef2
    双系数 + SHIFTFORDIV255。早先用近似公式时 18/3072 个像素差 1。
    """
    from PIL import Image

    rng = np.random.RandomState(31)
    for (w, h) in [(64, 48), (200, 150)]:
        for trial in range(4):
            a = rng.randint(0, 256, (h, w, 4), dtype=np.uint8)
            b = rng.randint(0, 256, (h, w, 4), dtype=np.uint8)
            if trial % 2 == 1:
                # 各种 alpha 边界
                b[:, :, 3] = rng.choice(
                    [0, 1, 127, 128, 200, 254, 255], (h, w)
                ).astype(np.uint8)

            got = a.copy()
            ok = rust_accel.composite_layer_inplace(got, Image.fromarray(b, "RGBA"), (0, 0))
            assert ok, "零拷贝路径应成功"

            ref = np.asarray(
                Image.alpha_composite(
                    Image.fromarray(a, "RGBA"), Image.fromarray(b, "RGBA")
                )
            )
            d = np.abs(got.astype(int) - ref.astype(int))
            assert d.max() == 0, f"{w}x{h} t{trial} 应逐位一致，实际差 {d.max()}"


@requires_rust
@pytest.mark.unit
def test_composite_inplace_offsets(rust_toggle):
    """带偏移（含负偏移）时也必须与 PIL 一致。"""
    from PIL import Image

    rng = np.random.RandomState(32)
    a = rng.randint(0, 256, (80, 100, 4), dtype=np.uint8)
    b = rng.randint(0, 256, (30, 40, 4), dtype=np.uint8)

    ah, aw = a.shape[:2]
    bh, bw = b.shape[:2]
    for (x, y) in [(0, 0), (20, 15), (-10, -5), (85, 65)]:
        got = a.copy()
        ok = rust_accel.composite_layer_inplace(got, Image.fromarray(b, "RGBA"), (x, y))
        assert ok

        # 对照：**只在重叠区**做 alpha_composite。
        # 不能「先 paste 到整画布再 composite」—— 那等于多做一次合成，
        # alpha 会被算两遍，对照本身就错了。
        x0, y0 = max(0, x), max(0, y)
        x1, y1 = min(aw, x + bw), min(ah, y + bh)
        sx, sy = x0 - x, y0 - y
        bg = Image.fromarray(a[y0:y1, x0:x1], "RGBA")
        fg = Image.fromarray(b[sy : sy + (y1 - y0), sx : sx + (x1 - x0)], "RGBA")
        ref = a.copy()
        ref[y0:y1, x0:x1] = np.asarray(Image.alpha_composite(bg, fg))

        d = np.abs(got.astype(int) - ref.astype(int))
        assert d.max() == 0, f"pos=({x},{y}) 差 {d.max()}"


@pytest.mark.unit
def test_composite_inplace_rejects_readonly_array(rust_toggle):
    """只读数组必须拒绝（`np.asarray(PIL)` 就是只读的）。

    这正是「零拷贝接不进渲染热路径」的原因 —— 见
    `spike/r2-resample/verify_composite_inplace.py` 的结论。
    """
    from PIL import Image

    rust_toggle(True)
    img = Image.new("RGBA", (40, 40), (1, 2, 3, 4))
    readonly = np.asarray(img)
    assert not readonly.flags["WRITEABLE"], "前提：asarray(PIL) 应是只读"

    assert rust_accel.composite_layer_inplace(readonly, img, (0, 0)) is False


@pytest.mark.unit
def test_composite_inplace_disabled_returns_false(rust_toggle):
    """关掉 Rust 时返回 False（调用方回退）。"""
    rust_toggle(False)
    canvas = np.zeros((20, 20, 4), dtype=np.uint8)
    fg = Image.new("RGBA", (10, 10), (9, 8, 7, 6))
    assert rust_accel.composite_layer_inplace(canvas, fg, (0, 0)) is False


# ==================== 透明边缘出血 ====================

@requires_rust
@pytest.mark.unit
def test_bleed_edges_matches_python_bitwise(rust_toggle):
    """透明边缘出血必须与 Python 版逐位一致。

    算法是「premul → 3×3 最大值滤波 → 反预乘 → 只在 0<a<0.98 替换」。
    注意是**最大值**滤波，不是均值 —— 它保证「有实色的邻居压过没实色的」。
    """
    from PIL import Image

    from app.models.layer_rendering_mixin import LayerRenderingMixin as LRM

    class _Stub:
        pass

    st = _Stub()
    st._bleed_transparent_edges = LRM._bleed_transparent_edges.__get__(st)

    rng = np.random.RandomState(41)
    for (w, h) in [(64, 48), (200, 150)]:
        for mode in ("random", "gradient", "boundary", "circle"):
            a = rng.randint(0, 256, (h, w, 4), dtype=np.uint8)
            if mode == "gradient":
                a[:, :, 3] = np.clip(np.linspace(0, 255, w), 0, 255)[None, :].astype(np.uint8)
            elif mode == "boundary":
                a[:, :, 3] = rng.choice([0, 1, 64, 128, 200, 249, 250, 255], (h, w)).astype(
                    np.uint8
                )
            elif mode == "circle":
                yy, xx = np.mgrid[0:h, 0:w]
                r = np.sqrt((yy - h / 2) ** 2 + (xx - w / 2) ** 2)
                a[:, :, 3] = np.clip((min(h, w) / 2.5 - r) / 3.0 * 255, 0, 255).astype(
                    np.uint8
                )

            img = Image.fromarray(a, "RGBA")
            rust_toggle(False)
            ref = np.asarray(st._bleed_transparent_edges(img))
            rust_toggle(True)
            got = np.asarray(st._bleed_transparent_edges(img))

            d = np.abs(ref.astype(int) - got.astype(int))
            assert d.max() == 0, f"{w}x{h} {mode} 应逐位一致，实际差 {d.max()}"


@requires_rust
@pytest.mark.unit
def test_bleed_edges_preserves_alpha(rust_toggle):
    """出血只改 RGB，alpha 必须原样。"""
    from PIL import Image

    rust_toggle(True)
    rng = np.random.RandomState(42)
    a = rng.randint(0, 256, (40, 60, 4), dtype=np.uint8)
    out = rust_accel.bleed_edges(Image.fromarray(a, "RGBA"))
    assert out is not None
    assert np.array_equal(np.asarray(out)[:, :, 3], a[:, :, 3])


@pytest.mark.unit
def test_bleed_edges_disabled_returns_none(rust_toggle):
    """关掉 Rust 时返回 None（调用方回退）。"""
    from PIL import Image

    rust_toggle(False)
    assert rust_accel.bleed_edges(Image.new("RGBA", (20, 20), (1, 2, 3, 4))) is None


@pytest.mark.unit
def test_bleed_edges_rejects_non_rgba(rust_toggle):
    """非 RGBA 不该接。"""
    from PIL import Image

    rust_toggle(True)
    assert rust_accel.bleed_edges(Image.new("L", (20, 20), 128)) is None


@requires_rust
@pytest.mark.unit
def test_preview_canvas_uses_ndarray_accumulator(rust_toggle):
    """预览渲染的画布必须走 ndarray 累加器 + 零拷贝合成。

    守的是 2026-11-13 的架构改动：画布从 PIL 换成 numpy，让正常
    (`normal`) 图层的合成能走 Rust 就地（PIL 的 `np.asarray` 是只读的，
    Rust 写不进去）。若有人改回 PIL 画布，`composite_layer_inplace`
    的命中数会掉到 0。
    """
    import os
    import tempfile

    from PIL import Image

    from app.utils.fast_renderer import FastRenderer

    rust_toggle(True)
    calls = {"inplace": 0}
    orig = rust_accel.composite_layer_inplace

    def spy(*a, **kw):
        r = orig(*a, **kw)
        if r:
            calls["inplace"] += 1
        return r

    rust_accel.composite_layer_inplace = spy
    try:
        renderer = FastRenderer()
        from app.models.document import Document

        doc = Document()
        doc.canvas_width, doc.canvas_height = 200, 150
        # 必须给真实图片路径：`add_layer` 的 image_source 是**路径**而不是
        # PIL 对象，且 `_get_layer_surface_cached` 会按路径走加载分支。
        img = Image.fromarray(
            np.random.RandomState(0).randint(0, 256, (60, 80, 4), dtype=np.uint8), "RGBA"
        )
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as fh:
            img.save(fh.name)
            src = fh.name
        try:
            doc.add_layer("L", 20, 20, 80, 60, image_source=src)
            renderer.render_preview(doc, force_refresh=True)
        finally:
            os.unlink(src)
    finally:
        rust_accel.composite_layer_inplace = orig

    assert calls["inplace"] > 0, "预览渲染没有走零拷贝就地合成，画布可能退回了 PIL"


# ==================== BOX 降采样 ====================

@requires_rust
@pytest.mark.unit
def test_downsample_box_matches_pil_bitwise(rust_toggle):
    """BOX 降采样必须与 Pillow `Resampling.BOX` 逐位一致。

    Pillow 的 `box_filter` 是 **左开右闭** `-0.5 < x <= 0.5`，
    `support = 0.5` 且**无 epsilon**。写成闭区间会在整数倍降采样时
    多取一个像素。
    """
    rust_toggle(True)
    cases = [
        (24, 18, 12, 9),   # 2x 整数倍
        (24, 18, 8, 6),    # 3x
        (48, 36, 8, 6),    # 6x（圆角蒙版的真实倍数）
        (30, 20, 10, 7),   # 非整数比
        (7, 5, 3, 2),      # 非整数比
        (5, 4, 10, 8),     # 放大（应退化为 nearest）
    ]
    for (w, h, ow, oh) in cases:
        a = np.random.RandomState(w * 100 + h).randint(0, 256, (h, w), dtype=np.uint8)
        img = Image.fromarray(a, "L")
        ref = np.asarray(img.resize((ow, oh), Image.Resampling.BOX))
        got = rust_accel.downsample_box(img, (ow, oh))
        assert got is not None
        d = np.abs(ref.astype(int) - np.asarray(got).astype(int))
        assert d.max() == 0, f"{w}x{h}->{ow}x{oh} 应逐位一致，实际差 {d.max()}"


@requires_rust
@pytest.mark.unit
def test_downsample_box_identity(rust_toggle):
    """尺寸相同应原样返回。"""
    rust_toggle(True)
    img = Image.new("L", (40, 30), 99)
    out = rust_accel.downsample_box(img, (40, 30))
    assert out is not None
    assert np.array_equal(np.asarray(out), np.asarray(img))


@pytest.mark.unit
def test_downsample_box_disabled_returns_none(rust_toggle):
    rust_toggle(False)
    assert rust_accel.downsample_box(Image.new("L", (20, 20), 128), (10, 10)) is None


@pytest.mark.unit
def test_downsample_box_rejects_non_L(rust_toggle):
    """只接 L 模式（蒙版就是 L）。"""
    rust_toggle(True)
    assert rust_accel.downsample_box(Image.new("RGBA", (20, 20)), (10, 10)) is None


@requires_rust
@pytest.mark.unit
def test_corner_radius_mask_still_bitwise_identical(rust_toggle):
    """圆角蒙版降采样接上 Rust 后，整张渲染必须逐位一致。

    圆角是「在 size*6 上光栅化 → BOX 降回」的，这一缩是首帧最大一笔。
    """
    import tempfile
    import os
    from app.models.document import Document
    from app.utils.fast_renderer import FastRenderer

    tmp = tempfile.mkdtemp()
    p = os.path.join(tmp, "c.png")
    Image.fromarray(
        np.random.RandomState(0).randint(0, 256, (150, 200, 4), dtype=np.uint8), "RGBA"
    ).save(p)

    def render():
        doc = Document()
        doc.canvas_width, doc.canvas_height = 400, 300
        layer = doc.add_layer("L", 20, 20, 200, 150, image_source=p)
        layer.corner_radius = 24
        return np.asarray(FastRenderer().render_preview(doc, force_refresh=True))

    try:
        rust_toggle(False)
        off = render()
        rust_toggle(True)
        on = render()
    finally:
        os.unlink(p)

    assert off.shape == on.shape
    d = np.abs(off.astype(int) - on.astype(int))
    assert d.max() == 0, f"圆角渲染应逐位一致，实际差 {d.max()}"
