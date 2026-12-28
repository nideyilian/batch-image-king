"""混合模式完整性回归测试。

## 这个文件防什么

用户在下拉框能看到 **16 种**混合模式（`app/qml/Main.qml::blendModeOptions`），
但默认渲染路径 `UnifiedAlphaCompositor.blend_with_mode` 早期只实现了 **12 种**：

* `hue` / `saturation` / `color` / `luminosity` 被静默回退到 `normal`
* 用户点"色相"，图和"正常"一模一样，**没有任何提示**

这是 2026-11-12 实测确认并修复的缺陷。本文件锁死修复，防止回退。

## 为什么用随机像素而不是固定样例

固定样例很容易构造出"退化了也看不出来"的情况。实测踩过：

    底层纯灰 (128,128,128) + 顶层纯红 (255,0,0)
    正常    -> (255,0,0)
    色相    -> (255,0,0)   ← 看起来一样，但这其实是正确结果
                             （灰的饱和度为 0，取红相后仍是无彩灰/红）

所以必须用随机彩色 + 统计口径验证：既要"与 W3C 一致"，也要"不总是等于 normal"。
"""

from __future__ import annotations

import colorsys

import numpy as np
import pytest
from PIL import Image

from app.utils.blend_modes import BLEND_MODE_NAMES
from app.utils.unified_alpha_compositor import UnifiedAlphaCompositor as UAC

NON_SEPARABLE = ("hue", "saturation", "color", "luminosity")


# ---------------------------------------------------------------------------
# 辅助
# ---------------------------------------------------------------------------


def _solid(rgb: tuple[int, int, int], alpha: int = 255, size=(4, 4)) -> Image.Image:
    return Image.new("RGBA", size, (rgb[0], rgb[1], rgb[2], alpha))


def _w3c_reference(
    base: tuple[int, int, int], over: tuple[int, int, int], mode: str
) -> tuple[int, int, int]:
    """按 W3C Compositing and Blending Level 1 的定义算参考值。

    直接用 ``colorsys``（纯 Python 标准库），与生产实现的向量化路径
    互相独立 —— 两条独立实现印证同一个定义。
    """
    bh, bs, bv = colorsys.rgb_to_hsv(*[c / 255.0 for c in base])
    oh, os_, ov = colorsys.rgb_to_hsv(*[c / 255.0 for c in over])

    if mode == "hue":
        h, s, v = oh, bs, bv
    elif mode == "saturation":
        h, s, v = bh, os_, bv
    elif mode == "color":
        h, s, v = oh, os_, bv
    elif mode == "luminosity":
        h, s, v = bh, bs, ov
    else:
        raise ValueError(mode)

    r, g, b = colorsys.hsv_to_rgb(h, s, v)
    return (round(r * 255), round(g * 255), round(b * 255))


# ---------------------------------------------------------------------------
# 核心：4 种不可分离模式真的生效了
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize("mode", NON_SEPARABLE)
def test_non_separable_matches_w3c(mode: str):
    """4 种模式必须符合 W3C 定义（容差 1，量化误差）。"""
    rng = np.random.RandomState(20261112)
    failures = []

    for _ in range(60):
        base = tuple(int(x) for x in rng.randint(0, 256, 3))
        over = tuple(int(x) for x in rng.randint(0, 256, 3))

        got = UAC.blend_with_mode(_solid(base), _solid(over), mode, 1.0).getpixel((0, 0))
        expected = _w3c_reference(base, over, mode)

        if any(abs(a - b) > 1 for a, b in zip(got[:3], expected)):
            failures.append((base, over, got[:3], expected))

    assert not failures, f"{mode} 有 {len(failures)} 组不符合 W3C，前 3 组：{failures[:3]}"


@pytest.mark.unit
@pytest.mark.parametrize("mode", NON_SEPARABLE)
def test_non_separable_is_not_normal(mode: str):
    """这些模式不能退化成 normal —— 这正是原来的 bug。"""
    rng = np.random.RandomState(7)
    same_count = 0
    total = 80

    for _ in range(total):
        base = tuple(int(x) for x in rng.randint(0, 256, 3))
        over = tuple(int(x) for x in rng.randint(0, 256, 3))
        b, t = _solid(base), _solid(over)

        normal_px = UAC.blend_with_mode(b, t, "normal", 1.0).getpixel((0, 0))
        mode_px = UAC.blend_with_mode(b, t, mode, 1.0).getpixel((0, 0))
        if normal_px == mode_px:
            same_count += 1

    # 允许极小比例巧合（随机数据下 color 偶尔等于 normal）
    assert same_count <= total * 0.05, (
        f"{mode} 有 {same_count}/{total} 组结果与 normal 完全相同，"
        "疑似又回退了（应只在极小概率下巧合相同）"
    )


@pytest.mark.unit
def test_hue_with_gray_base_keeps_gray():
    """灰底 + 红顶，色相模式的正确结果仍是灰（饱和度为 0）。

    这一条专门锁住"看起来像回退但其实是正确"的情况 ——
    防止后来者把它当 bug 改坏。
    """
    bottom = _solid((128, 128, 128))
    top = _solid((255, 0, 0))
    got = UAC.blend_with_mode(bottom, top, "hue", 1.0).getpixel((0, 0))
    # 灰的 S=0，取红相后 S 仍是 0 -> 无彩色
    assert abs(got[0] - got[1]) <= 1 and abs(got[1] - got[2]) <= 1, (
        f"灰底取色相应仍为灰，实际 {got}"
    )


@pytest.mark.unit
def test_luminosity_with_gray_base_takes_overlay_brightness():
    """灰底 + 红顶，明度模式应取红色的明度（255）-> 白。"""
    bottom = _solid((128, 128, 128))
    top = _solid((255, 0, 0))
    got = UAC.blend_with_mode(bottom, top, "luminosity", 1.0).getpixel((0, 0))
    # 灰的 H/S + 红顶的 V(255) -> 白
    assert all(c >= 250 for c in got[:3]), f"应为接近白色，实际 {got}"


# ---------------------------------------------------------------------------
# 全部 16 种模式都存在且可调用
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_all_16_modes_are_distinct_on_rich_colors():
    """16 种模式在同一组输入上应产生足够多的不同结果。

    如果某几种模式全退回 normal，不同结果的数量会明显少于 16。
    """
    base = (200, 100, 50)
    over = (50, 100, 200)
    b, t = _solid(base), _solid(over)

    seen = {}
    for mode in BLEND_MODE_NAMES:
        px = UAC.blend_with_mode(b, t, mode, 1.0).getpixel((0, 0))
        seen.setdefault(px, []).append(mode)

    # 允许少量模式在这组特定颜色上巧合相同，但不应大面积重合
    assert len(seen) >= 12, (
        f"16 种模式只产生 {len(seen)} 种不同结果，疑似有模式回退到 normal。"
        f"重合情况：{[v for v in seen.values() if len(v) > 1]}"
    )


@pytest.mark.unit
@pytest.mark.parametrize("mode", BLEND_MODE_NAMES)
def test_every_declared_mode_runs(mode: str):
    """每个声明过的模式都必须能跑，不能抛异常。"""
    img = UAC.blend_with_mode(_solid((120, 80, 40)), _solid((40, 80, 120)), mode, 1.0)
    assert img.mode == "RGBA"
    assert img.size == (4, 4)


# ---------------------------------------------------------------------------
# 第二条路径：document_blend.Blender（真实渲染走这里）
# ---------------------------------------------------------------------------

# .cmp 里 blend_mode 以 int 存储，12-15 是后 4 个不可分离模式
_MODE_INT = {"hue": 12, "saturation": 13, "color": 14, "luminosity": 15}


@pytest.mark.unit
@pytest.mark.parametrize("mode", NON_SEPARABLE)
def test_blender_path_matches_w3c(mode: str):
    """``document_blend.Blender`` 这条路径也必须正确。

    **这是原本真正的 bug 所在**：``Blender._blend_hue`` 等四个方法的
    实现是 ``Image.alpha_composite(bottom, top)`` 加注释"简化实现，返回顶层"
    —— 等于 normal 且**忽略 opacity**。而 ``UnifiedAlphaCompositor``
    那条路径是回退到 normal。两条路径都有问题，必须都修。
    """
    from app.models.document_blend import Blender

    rng = np.random.RandomState(31415)
    failures = []

    for _ in range(50):
        base = tuple(int(x) for x in rng.randint(0, 256, 3))
        over = tuple(int(x) for x in rng.randint(0, 256, 3))

        got = Blender.apply_blend_mode(
            _solid(base), _solid(over), _MODE_INT[mode], 1.0
        ).getpixel((0, 0))
        expected = _w3c_reference(base, over, mode)

        if any(abs(a - b) > 1 for a, b in zip(got[:3], expected)):
            failures.append((base, over, got[:3], expected))

    assert not failures, f"Blender 路径 {mode} 有 {len(failures)} 组不符，前 3：{failures[:3]}"


@pytest.mark.unit
@pytest.mark.parametrize("mode", NON_SEPARABLE)
def test_blender_path_respects_opacity(mode: str):
    """Blender 路径必须处理 opacity —— 原「简化实现」直接丢弃了它。"""
    from app.models.document_blend import Blender

    base = (200, 100, 50)
    over = (50, 100, 200)
    bottom, top = _solid(base), _solid(over)

    got = Blender.apply_blend_mode(bottom, top, _MODE_INT[mode], 0.0).getpixel((0, 0))
    assert all(abs(got[i] - base[i]) <= 2 for i in range(3)), (
        f"{mode}: opacity=0 应完全保留底层 {base}，实际 {got}"
    )


@pytest.mark.unit
def test_both_paths_agree_for_all_16_modes():
    """两条路径对同一输入应给出一致结果（容差 2）。

    这是最重要的集成断言：预览/导出如果走了不同路径，用户会看到
    "预览和导出不一样"。两条路径必须汇聚到同一套算法。
    """
    from app.models.document_blend import Blender

    rng = np.random.RandomState(2718)
    mismatches = []

    for mode_idx, mode in enumerate(BLEND_MODE_NAMES):
        for _ in range(10):
            base = tuple(int(x) for x in rng.randint(0, 256, 3))
            over = tuple(int(x) for x in rng.randint(0, 256, 3))
            b, t = _solid(base), _solid(over)

            via_uac = UAC.blend_with_mode(b, t, mode, 1.0).getpixel((0, 0))
            via_blender = Blender.apply_blend_mode(b, t, mode_idx, 1.0).getpixel((0, 0))

            if any(abs(a - c) > 2 for a, c in zip(via_uac, via_blender)):
                mismatches.append((mode, base, over, via_uac, via_blender))

    assert not mismatches, (
        f"{len(mismatches)} 组两条路径结果不一致，前 3：{mismatches[:3]}"
    )


# ---------------------------------------------------------------------------
# 不透明度与 alpha 行为
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize("mode", NON_SEPARABLE)
def test_opacity_zero_keeps_bottom(mode: str):
    """不透明度为 0 时应完全保留底层。"""
    bottom = _solid((200, 100, 50))
    top = _solid((50, 100, 200))
    got = UAC.blend_with_mode(bottom, top, mode, 0.0).getpixel((0, 0))
    assert all(abs(got[i] - (200, 100, 50)[i]) <= 2 for i in range(3)), (
        f"opacity=0 应保留底层，实际 {got}"
    )


@pytest.mark.unit
@pytest.mark.parametrize("mode", NON_SEPARABLE)
def test_transparent_top_keeps_bottom(mode: str):
    """顶层全透明时应保留底层。"""
    bottom = _solid((200, 100, 50), 255)
    top = _solid((50, 100, 200), 0)
    got = UAC.blend_with_mode(bottom, top, mode, 1.0).getpixel((0, 0))
    assert all(abs(got[i] - (200, 100, 50)[i]) <= 2 for i in range(3)), (
        f"顶层透明应保留底层，实际 {got}"
    )


@pytest.mark.unit
def test_non_separable_alpha_matches_separable_behaviour():
    """不可分离模式的 alpha 合成应与可分离模式用同一套公式。

    具体表现：半透明顶层与不透明底层混合，输出 alpha 应为 255。

    注意这里**不能**断言"半透明结果 != 完全不透明结果"。
    实测反例：``saturation`` 模式下，底层橙(S=60%) + 顶层蓝(S=75%)，
    无论顶层是 50% 还是 100% 不透明，结果都是底层橙 —— 因为该模式
    只取顶层的饱和度，而混合后的饱和度映射回 RGB 恰好等于底层。
    这属于正常的退化情形，不是 bug。
    """
    bottom = _solid((200, 100, 50), 255)
    half_top = _solid((50, 100, 200), 128)

    for mode in NON_SEPARABLE:
        got = UAC.blend_with_mode(bottom, half_top, mode, 1.0).getpixel((0, 0))
        assert got[3] == 255, f"{mode}: 底层不透明，输出 alpha 应为 255，实际 {got[3]}"


@pytest.mark.unit
def test_half_transparent_top_changes_result_for_at_least_one_mode():
    """半透明顶层确实参与混合（至少要有一个模式能体现出差别）。

    比上一条更弱的断言：逐模式可能退化，但不该四个都退化。
    """
    bottom = _solid((200, 100, 50), 255)
    half_top = _solid((50, 100, 200), 128)
    full_top = _solid((50, 100, 200), 255)

    differing = 0
    for mode in NON_SEPARABLE:
        half = UAC.blend_with_mode(bottom, half_top, mode, 1.0).getpixel((0, 0))
        full = UAC.blend_with_mode(bottom, full_top, mode, 1.0).getpixel((0, 0))
        if half != full:
            differing += 1

    assert differing >= 1, (
        "4 种模式下，半透明顶层与不透明顶层的结果全都相同，"
        "说明 alpha 没有参与混合（可能漏乘了 a_s）"
    )


# ---------------------------------------------------------------------------
# 向量化 HSV 转换的正确性
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_vectorized_hsv_matches_colorsys():
    """向量化 RGB<->HSV 必须与 colorsys 逐位一致。

    这是性能修复（3920ms -> 121ms）的前提：快但不能算错。
    """
    from app.engines.professional_blends import ProfessionalBlender

    blender = ProfessionalBlender()
    rng = np.random.RandomState(31)

    for shape in [(3, 4, 3), (17, 13, 3), (64, 48, 3)]:
        arr = rng.rand(*shape)

        got = blender._rgb_to_hsv(arr)
        ref = np.array(
            [colorsys.rgb_to_hsv(*p) for p in arr.reshape(-1, 3)]
        ).reshape(shape)
        assert np.abs(got - ref).max() < 1e-12, f"rgb->hsv 误差过大 shape={shape}"

        back = blender._hsv_to_rgb(got)
        assert np.abs(back - arr).max() < 1e-12, f"hsv->rgb 往返误差过大 shape={shape}"


@pytest.mark.unit
def test_vectorized_hsv_handles_edge_cases():
    """灰度、纯黑、纯白、纯色这些边界不能出 NaN 或错值。"""
    from app.engines.professional_blends import ProfessionalBlender

    blender = ProfessionalBlender()
    cases = np.array(
        [
            [[0.0, 0.0, 0.0]],      # 纯黑
            [[1.0, 1.0, 1.0]],      # 纯白
            [[0.5, 0.5, 0.5]],      # 中灰
            [[1.0, 0.0, 0.0]],      # 纯红
            [[0.0, 1.0, 0.0]],      # 纯绿
            [[0.0, 0.0, 1.0]],      # 纯蓝
        ]
    )
    hsv = blender._rgb_to_hsv(cases)
    assert not np.isnan(hsv).any(), "不应产生 NaN"

    back = blender._hsv_to_rgb(hsv)
    assert np.abs(back - cases).max() < 1e-12, "边界色往返应精确"
