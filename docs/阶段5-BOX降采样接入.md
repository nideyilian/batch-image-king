# BOX 降采样接 Rust：首帧省 63.5 ms

> 上一轮我说「下一瓶颈是 resize」，这个判断一半对一半错。
> 这轮查清了真相。

---

## 一、先纠正上一轮的两处判断

### 错的一半：resize 不是持续瓶颈

上一轮我用 cProfile 看到「5 次 resize 共 103ms，是最大项」，据此判断
resize 是下一个瓶颈。

**实际是 cProfile 的假象。** 用钩子精确统计：

```
首帧: 471.2 ms  | _downsample_mask 5 次共 102.4 ms
稳态:  40.6 ms  | _downsample_mask 0 次共 0.0 ms
```

圆角蒙版只在**首帧**生成，之后被 `get_layer_surface_cached` 缓存复用。
稳态 10 帧内调用 **0 次**。

而稳态 40.6ms 的真实构成是：

| 项 | 每帧 |
|---|---|
| 5 次合成 | 33.8 ms |
| 其他 | ~7 ms |

合成 5.41ms/次（1200×900 图层），**已经比 PIL 语义等价的 6.70ms 快**。
没有优化空间了 —— 108 万像素 × 5 层就是这么多活。

### 对的一半：确实漏接了

`vector_layer_effects._downsample_mask` 用的是 `Resampling.BOX`，
而 `rgba_resampler._RUST_FILTER` 只映射了 bilinear / bicubic / lanczos。
**BOX 从来没过 Rust。**

---

## 二、这一缩到底在做什么

圆角 / 矢量路径蒙版走的是「超采样再降回」：

```
1200×900 的圆角蒙版
  → 在 7200×5400 上光栅化（superscale = 6，_vector_raster_supersample）
  → BOX 缩回 1200×900
```

superscale 按描边宽度与像素预算算出（上限 180MB），无描边时是 6。

5 层文档里这一缩约 100ms，**是首帧渲染最大的一笔**。

### 为什么 BOX 而不是 Lanczos

`_downsample_mask` 的注释写得很清楚：

> 面积平均降采样，比 LANCZOS 更少晕边，边缘更干净。

6 倍整数倍降采样，BOX 就是 6×6=36 个像素的算术平均 —— 无负权重、无振铃，
边缘最干净。Lanczos 在整数倍缩小时反而会有轻微过冲。

---

## 三、Pillow 的精确语义（照 `libImaging/Resample.c`）

```c
static inline double box_filter(double x) {
    if (x > -0.5 && x <= 0.5) {   // ⚠️ 左开右闭
        return 1.0;
    }
    return 0.0;
}

static struct filter BOX = {box_filter, 0.5};   // ⚠️ support 精确 0.5，无 epsilon
```

两个容易写错的点：

1. **左开右闭** `-0.5 < x <= 0.5` —— 写成闭区间会在整数倍降采样时
   多取一个像素，结果整体偏一点
2. **support 精确 `0.5`，没有 epsilon** —— 有些移植版会减个 `1e-6`，
   那和 Pillow 就不一致了

实现（`resample_q22.rs`）：

```rust
#[inline]
pub fn box_kernel(x: f64) -> f64 {
    if x > -0.5 && x <= 0.5 { 1.0 } else { 0.0 }
}

pub fn resize_plane_box(src: &[u8], w, h, out_w, out_h) -> Vec<u8> {
    resize_plane(src, w, h, out_w, out_h, 0.5, box_kernel)  // 复用 Q22 管线
}
```

复用了已有的 Q22 定点重采样管线，只多一个 kernel 函数。

---

## 四、验证

### 逐位一致

| 源 → 目标 | 比例 | 最大差 |
|---|---|---|
| 24×18 → 12×9 | 2.00× | 0 |
| 24×18 → 8×6 | 3.00× | 0 |
| 24×18 → 6×4 | 4.00× | 0 |
| 30×20 → 10×7 | 3.00× | 0 |
| 48×36 → 8×6 | **6.00×（真实倍数）** | 0 |
| 12×9 → 12×9 | 1.00× | 0 |
| 5×4 → 2×2 | 2.50× | 0 |
| 7×5 → 3×2 | 2.33× | 0 |
| 5×4 → 10×8 | 0.50×（放大退化为 nearest） | 0 |

**9 项全差 0。**

### 性能

| 源 → 目标 | PIL BOX | Rust | 加速 |
|---|---|---|---|
| 7200×5400 → 1200×900 | 19.6 ms | **9.6 ms** | **2.05×** |
| 4800×3600 → 1200×900 | 11.3 ms | **5.2 ms** | **2.17×** |
| 2400×1800 → 1200×900 | 4.9 ms | **1.9 ms** | **2.53×** |
| 1440×1080 → 1200×900 | 2.9 ms | **1.2 ms** | **2.35×** |

### 真实首帧（5 图层 + 圆角，每次新文档）

| | 耗时 |
|---|---|
| PIL | 269.9 ms |
| Rust | **206.5 ms** |
| **省** | **63.5 ms（1.31×）** |

像素一致性：**最大差 0，差异像素 0**。

---

## 五、验证

### Rust

```
cargo build --release --all-targets  → 零警告
cargo test -p btw-render             → 147 项全过
```

新增 4 项 BOX 单测：
- `box_kernel_interval_is_left_open_right_closed`（左端 0、右端 1）
- `box_2x2_to_1x1_is_mean`
- `box_same_size_is_identity`
- `box_6x_downsample_of_uniform_is_uniform`

### Python

```
pytest                      → 1355 passed
tools/check_architecture.py → 通过
ruff check app/ tests/ ...  → All checks passed
```

新增 5 项：
- `test_downsample_box_matches_pil_bitwise`（6 种尺寸组合含放大）
- `test_downsample_box_identity`
- `test_downsample_box_disabled_returns_none`
- `test_downsample_box_rejects_non_L`
- `test_corner_radius_mask_still_bitwise_identical`（整张圆角渲染逐位一致）

### 13 个对照脚本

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
verify_box_parity         ✓ 9 项   ← 本轮新增
```

---

## 六、这一轮的教训

### 「最大项」要看它是不是每帧都跑

cProfile 会把「一次性的 100ms」和「每帧 20ms」混在一起排序。
**必须区分首帧成本和稳态成本** —— 用户感知完全不同：

- 首帧慢：打开文档时转圈一下，可接受
- 稳态慢：拖动图层时卡顿，不可接受

正确的做法是加钩子统计「每帧调用次数」，看 `count / frames`。

### 上一轮的自我纠错

上一轮我说「resize 是下一瓶颈」，这轮查证后推翻了自己。
**这个纠错本身是有价值的** —— 如果没查，会拿 cProfile 的数字去优化一个
只在首帧跑一次的路径，收益被高估。

---

## 七、当前完整状态

### 已接 Rust 且逐位一致（或 ≥57dB）

| 项 | 加速 | 触发频率 |
|---|---|---|
| **透明边缘出血** | **13.8×** | 每层 |
| **BOX 蒙版降采样** | **2.0~2.6×** | 首帧/改圆角 |
| 三种描边 | 3.6× | 每层 |
| 高斯模糊（L） | 1.8× | 每层（有阴影/光晕时） |
| 文字超采样缩回 | 1.8~2.0× | 首帧/改参数 |
| `normal` 合成（零拷贝） | 1.6~1.9× | 每层 |
| 其它 15 种混合 | 6~9× | 每层 |
| RGBA 缩放 / 旋转 | 1.3~6× | 每层 |
| 圆角 / 颜色叠加 / 渐变 | — | 每层 |
| 脏矩形 / 分身位置 | — | 每层 |

### 仍然不接（都有实测依据）

| 项 | 依据 |
|---|---|
| `alpha_composite` 原生调用 | Rust 慢 3× |
| 非矩形形状蒙版 | Rust 侧未实现形状绘制 |
| 小图（< 200×200） | 线程池开销占主导 |
| 字体栅格化 | 需重造 FreeType |
| 低质量交互预览 | 走降采样分支，未复刻 |

### 现在还有瓶颈吗

**稳态没有明显瓶颈了。** 40.6ms/帧对 2000×1500、5 图层带圆角是合理水平，
其中 33.8ms 是 5 次合成（每次 5.41ms，已快于 PIL）。

首帧 206.5ms，构成：
- 图片解码（5 张 1200×900 PNG）
- 圆角蒙版生成（Rust 后约 40ms）
- 首次 bleed / 首次合成

要再压首帧，方向是**并行解码**或**蒙版复用**，都属于更大的工程。
