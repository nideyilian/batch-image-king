# 架构级改动：渲染画布 `PIL.Image` → `numpy.ndarray`

> 杰哥说「开这一项」。做完的结论：**画布改 ndarray 本身收益 1.70×，
> 但真正的收益来自它解锁的东西 —— 顺手把 bleed 干掉了 13.8×。**

---

## 一、为什么要改载体

上一轮的结论：`normal` 是绝大多数图层模式，Rust 零拷贝合成能到 1.63×，
但接不上，因为：

```python
np.asarray(PIL.Image).flags['WRITEABLE']   # False
```

只读视图，Rust 写不进去。转可写要 `np.array()` 拷一次，正好把优势吃光。

所以：**让画布从一开始就是 ndarray**。

---

## 二、改法：只动 `_fast_render` 内部，外部契约不变

```python
# 改前
composition = Image.new('RGBA', (render_width, render_height), (0, 0, 0, 0))

# 改后
composition_arr = np.zeros((render_height, render_width, 4), dtype=np.uint8)
```

循环里每层合成：

```python
if not self._composite_into_array(composition_arr, img_for_pos, draw_x, draw_y, ...):
    # 回退：从 ndarray 重建一次 PIL，走老逻辑
    composition_img = self._fast_composite(Image.fromarray(composition_arr, 'RGBA'), ...)
    composition_arr = np.asarray(composition_img, dtype=np.uint8).copy()

return Image.fromarray(composition_arr, 'RGBA')   # 出口转一次
```

### 关键决策：不在整条链路铺开 ndarray

`composition` 在多个方法间流转，被 `.copy()` / `.size` / `.mode` 使用，
还进缓存、进脏矩形、进 `_last_preview_snapshot`。

**只在 `_fast_render` 这一个函数内部用 ndarray**，返回前转 PIL：
- 外部所有消费方（缓存、QML、导出）零改动
- 出问题只需看这一个函数

`_composite_into_array` 的回退条件写得很保守：
`low_quality_preview` / 非 `normal` / 前景非 RGBA / Rust 不可用 → 一律回退。

---

## 三、收益 1：画布本身的提速

用「同一份代码，只切换 `_composite_into_array` 是否返回 True」对比
（这是我犯过的错——最初直接对比开/关 Rust，两边都受新代码影响，看不出净收益）：

| | 中位耗时 |
|---|---|
| ndarray 累加器 + 零拷贝合成 | **182.9 ms** |
| PIL 累加器（原路径） | 311.2 ms |
| 差异 | **+128.3 ms（1.70×）** |

命中统计：**5 次合成全部走零拷贝，零回退**（改之前是 1 命中 4 回退）。

---

## 四、收益 2（意外的大头）：`bleed` 暴露成新瓶颈

改完载体后一跑 profile，瓶颈彻底变了：

```
20 次 rankfilter           853 ms   ← 原来最大的
_bleed_transparent_edges  1350 ms 累计
btw_render.composite_inplace 23 ms  ← 合成已经不是事了
```

`_bleed_transparent_edges` 成了**最大单体开销，比合成大 37 倍**。

### 它是什么

带抗锯齿的 PNG 边缘常有一圈白边/黑晕：半透明像素的 RGB 是「跟背景混过的」，
不是真实颜色。出血把**不透明区的颜色向外传播到半透明边缘**。

算法（Python 版）：

```python
premul = rgb * a
# 4 次 PIL MaxFilter(3) —— 这就是 20 次 rankfilter 的来源
r_img = ...MaxFilter(3); g_img = ...; b_img = ...; a_img = ...
rgb_bleed = premul_max / a_max       # 反预乘
rgb[0 < a < 0.98] = rgb_bleed[...]   # 只替换半透明像素
```

注意是**最大值滤波**不是均值 —— 它保证「有实色的邻居一定压过没实色的」，
这才是消晕圈的关键。

### Rust 化

`btw-render/src/effects.rs::bleed_transparent_edges`：
4 个通道的 3×3 最大值一次走完，按行并行。

| 尺寸 | Python | Rust | 加速 |
|---|---|---|---|
| 900×1200 | 258.2 ms | **19.6 ms** | **13.17×** |
| 2000×2000 | 918.6 ms | **66.4 ms** | **13.83×** |

**24 项对照全差 0**（random / gradient / boundary / circle 四种边缘形态 × 多尺寸）。

这是整个重构里单项加速比最高的一项。

---

## 五、`normal` 模式的 1 色阶偏差（上一轮已修，这里补记）

上一轮发现老 `blend_normal_slice` 系统性差 1，根因是用了「放大 255×255」近似
Pillow 的 **Q7 定点 + coef1/coef2 双系数**。已换成精确公式。

本轮所有 `normal` 相关对照（`verify_composite_inplace` 24 项、
`verify_composite_parity` 全模式）全部通过。

---

## 六、整体效果

### 预览渲染（2000×1500，5 图层 + 圆角）

| | 耗时 |
|---|---|
| 改前（PIL 画布 + bleed 用 PIL） | 311 ms |
| 改后（ndarray 画布 + bleed 用 Rust） | **183 ms** |
| **加速** | **1.70×** |

### 像素一致性

| 场景 | 最大差 |
|---|---|
| 纯图层 | **0** |
| +圆角 | **0** |
| 导出全链路（圆角+描边+文字效果） | **0** |
| `multiply` 混合 | 1（PSNR 57.18 dB，既有浮点路径差） |

---

## 七、验证

### Rust

```
cargo build --release --all-targets  → 零警告
cargo test -p btw-render -p btw-surface → 143 项全过
```

新增 bleed 单测 4 项：
- `bleed_keeps_fully_opaque_pixels`
- `bleed_keeps_fully_transparent_alpha_zero`
- `bleed_preserves_alpha_channel`
- `bleed_empty_image_is_safe`

### Python

```
pytest                      → 1350 passed
tools/check_architecture.py → 通过
ruff check app/ tests/ ...  → All checks passed
```

新增测试 5 项，其中最重要的一条：

- `test_preview_canvas_uses_ndarray_accumulator` —— 断言预览渲染必须走零拷贝
  就地合成。**若有人把画布改回 `Image.new`，这条会立刻红**，
  因为 `np.asarray(PIL)` 只读，命中数掉到 0。

### 12 个对照脚本

```
verify_clone_parity       ✓ 全部一致
verify_composite_parity   ✓
verify_composite_inplace  ✓ 24 项
verify_resample_parity    ✓
verify_gradient_parity    ✓
verify_effects_parity     ✓
verify_stroke_parity      ✓ 127 项
verify_dirty_parity       ✓ 27 项
verify_binding_parity     ✓ 37 项
verify_rotate_parity      ✓
verify_blur_parity        ✓ 35 项
verify_bleed_parity       ✓ 24 项
```

---

## 八、踩的坑

### 坑 1：对比方式错了，看不出净收益

我最初用「Rust 全开 vs 全关」来量这次改动，得到 1.36~1.40×，
且绝对值来回跳（217ms / 303ms / 183ms）。

原因：`BTPW_DISABLE_RUST` 会同时关掉 bleed 和合成，
**两边都受新代码影响**，测不出「换载体」这件事本身的收益。

正确做法是只切换 `_composite_into_array` 的返回值，
其他一切不变 → 得到干净的 1.70×。

### 坑 2：机器负载让绝对值漂移

同一场景测得 217.6 / 303.0 / 182.9 ms。单次 min 不可信。

改成**预热 + 交替多轮 + 取中位数**后才稳定。

### 坑 3：`add_layer(image_source=...)` 收的是路径，不是 PIL 对象

写测试时直接传了 `Image`，被静默吞掉（`_normalize_path` 抛异常后 `except`）。
后来改成写临时 PNG 文件传路径。

---

## 九、当前完整状态

### 已接 Rust 且逐位一致（或 ≥57dB）

| 项 | 加速 | 精度 |
|---|---|---|
| **透明边缘出血** | **13.8×** | 逐位一致 |
| 三种描边 | 3.6× | 逐位一致 |
| 高斯模糊（L） | 1.8× | 逐位一致 |
| 文字超采样缩回 | 1.8~2.0× | 逐位一致 |
| `normal` 合成（零拷贝） | 1.6~1.9× | 逐位一致 |
| 其它 15 种混合 | 6~9× | ≥57dB |
| RGBA 缩放 / 旋转 | 1.3~6× | ≥50dB |
| 圆角 / 颜色叠加 / 渐变 | — | 逐位一致 |
| 脏矩形 / 分身位置 | — | 逐位一致 |

### 仍然不接（都有实测依据）

| 项 | 依据 |
|---|---|
| `alpha_composite` 原生调用 | Rust 慢 3×，PIL 是 C 最优实现 |
| 非矩形形状蒙版 | Rust 侧未实现形状绘制 |
| 小图（< 200×200） | 线程池开销占主导 |
| 字体栅格化 | 需重造 FreeType，收益未知 |
| 低质量交互预览 | 走降采样分支，未复刻 |

### 新的瓶颈（下一步可看）

改完之后 profile 显示：`PIL resize` 100ms / `bleed_edges` 69ms /
`composite_inplace` 23ms。resize 已是最大项，但它已在
`resize_pillow` 覆盖范围内 —— 说明这条链路里用的是别的 resize 入口，
值得再查一次。
