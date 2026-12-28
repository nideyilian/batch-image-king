# 导出链路 & `normal` 模式：追到底了，结论是「修好一个真 bug，但接不上」

> 杰哥说「开始」。我按上一轮的判断去接导出链路，结果一路追下去，
> 发现两件比「接通」更重要的事。

---

## 一、先纠正上一轮的一个判断

上一轮我说：

> 「导出链路（`advanced_compositor` → `photoshop_compositor` → `professional_blends`）**完全没有接 Rust**」

**这个判断是基于 `grep rust_accel app/engines/` 为空得出的，但它是错的。**

实际调用链是：

```
Document.render_document()
  → RenderService.render()            ← 唯一出口
    → FastRenderer.render_batch()      ← 正常走这里（已接 Rust）
    → render_document_legacy_fallback() ← 仅在 FastRenderer 抛异常时
      → render_composition(use_advanced_quality=(quality_profile=="quality"))
        → engines/photoshop_compositor  ← 这才是 engines 那套
```

`engines/` 那套**只是 FastRenderer 失败后的兜底**，正常导出不走它。

而且导出的图层效果（圆角/描边/颜色叠加）走的是 `layer.apply_effects()`，
那里**早就接了 Rust**。

所以「导出链路零 Rust 覆盖」是我上一轮的误判。真正的问题是另一个。

---

## 二、真正的问题：`normal` 被排除，而它是绝大多数图层

实测真实导出（2000×1500，6 图层）：

```
Rust 命中: {'blur_plane': 8, 'composite_layer': 1}
Rust 回退: {'composite_layer': 5}
```

**5 次合成里 4 次回退**，全部是 `normal`。

原因写在旧的注释里：

```
| normal | PIL 51.5ms | Rust 172.8ms | Rust 慢 3.3 倍 |
```

这个数据是对的 —— 但当时没深究**为什么慢**。
慢在两次整画布拷贝（numpy → Surface → numpy），不在算法。

---

## 三、做了 `composite_in_place_raw`：真零拷贝

### 设计

新增 `btw-render/src/composite.rs::composite_in_place_raw`：

```rust
pub fn composite_in_place_raw(
    canvas: &mut [u8],       // 直接借用调用方的缓冲
    canvas_w: u32, canvas_h: u32,
    layer: &Surface, pos_x: i64, pos_y: i64,
    mode: BlendMode, opacity: f64,
) -> usize
```

只在**重叠区域**做 `crop → blend → blit`，不碰整图。

配套新增 `blend_row_inplace`（`btw-surface/src/blend.rs`）：
`buf` 同时作为底层与输出，逐像素读改写。这是 PIL 的 C 实现做法，
Rust 里需要一小段**有界 `unsafe`**（裸指针读写同一像素，读写不重叠）。

### 结果：Rust 侧赢了

| 4000×4000，normal | 耗时 | vs PIL |
|---|---|---|
| PIL `alpha_composite` | 50.0 ms | 1.00× |
| **Rust 零拷贝（ndarray 载体）** | **30.8 ms** | **1.63×** |
| Rust 零拷贝 + `np.array()` 拷一次 | 69.0 ms | 0.72× |
| 旧 `composite`（两次拷贝） | 106.3 ms | 0.47× |

---

## 四、但接不进 Python 侧 —— 卡在一个不经意的事实上

### 卡点

```python
arr = np.asarray(pil_image)
arr.flags['WRITEABLE']   # ← False
```

**`np.asarray(PIL.Image)` 返回的是只读视图。** Rust 写不进去。

### 三条出路都不行

| 尝试 | 结果 |
|---|---|
| 用 `np.array()` 转可写 | 拷贝一次 → 4000×4000 变 69ms（0.72×，仍输给 PIL） |
| 从 `__array_interface__` 取指针强转 | **段错误**（那个 `data` 字段不是裸地址） |
| 把渲染画布改成 ndarray 载体 | 要动缓存 / 脏矩形 / 返回契约，跨模块 |

**只有第三条能拿到 1.63×**，但那是架构改动。

### 决定：不接

理由：收益在「整画布对齐的 normal 合成」这一种情形上，
而真实场景里**图层几乎都不是整画布尺寸**（实测 1200×900 的图层放在 2000×1500 画布上）。

改架构的风险（缓存失效、脏矩形错位、预览/导出一致性）明显大于收益。

Rust 侧的函数**保留**（已测、有对照脚本），将来真做 ndarray 画布时可直接复用。
Python 侧不接，并在 `unified_alpha_compositor.py` 里写清原因，避免后人重复踩。

---

## 五、意外收获：修掉一个**长期存在**的 1 色阶偏差

追查过程中发现，慢路径（非全画布对齐）的 `normal` 混合**系统性差 1**。

### 定位

```python
bottom=[30, 254, 73, 233]  top=[184, 162, 72, 14]
老公式 = 249    PIL 公式 = 248    PIL 实际 = 248
```

不是我新写的代码有问题 —— 是**老的 `blend_normal_slice` 一直在算错**。

### 原因

老公式用「放大 255×255 + 末尾一次四舍五入」近似 Pillow。
但 Pillow 实际用的是 **Q7 定点 + coef1/coef2 双系数**：

```c
/* src/libImaging/AlphaComposite.c, PRECISION_BITS = 7 */
UINT32 blend   = dst->a * (255 - src->a);
UINT32 outa255 = src->a * 255 + blend;
UINT32 coef1 = src->a * 255 * 255 * (1 << 7) / outa255;
UINT32 coef2 = 255 * (1 << 7) - coef1;
tmpr = src->r * coef1 + dst->r * coef2;
out->r = SHIFTFORDIV255(tmpr + (0x80 << 7)) >> 7;
out->a = SHIFTFORDIV255(outa255 + 0x80);
```

单次放大无法模拟这种「先算两个系数再分别加权」的舍入路径。

### 修法

把 `blend_normal_slice` 的半透明分支换成 PIL 的精确公式，
并抽出 `shift_for_div255()`（对应 PIL 的同名宏）。

### 效果

| 场景 | 修前 | 修后 |
|---|---|---|
| 100×80 + 40×30 @(0,0) | 差 1（7 像素） | **差 0** |
| 100×80 + 40×30 @(20,15) | 差 1（5 像素） | **差 0** |
| 100×80 + 120×90 @(0,0) | 差 1（36 像素） | **差 0** |
| 旧 `composite` 全画布 | 差 1 | **差 0** |
| 8 个偏移/尺寸组合 | 3 项失败 | **8/8 全差 0** |

**这个修复影响所有 `normal` 混合，不只是新代码。**

---

## 六、实测收益

### 真实导出（2000×1500，6 图层，圆角+描边+multiply+文字效果）

| | 耗时 |
|---|---|
| PIL（纯 Python 路径） | 549 ms |
| Rust | 246 ms |
| **加速** | **2.23×** |

### 全链路像素一致性

| 场景 | 最大差 |
|---|---|
| 1 / 2 / 3 图层 | **0** |
| +圆角 | **0** |
| +描边 | **0** |
| +`multiply` 混合 | 1（24974 像素，PSNR **57.18 dB**） |

`multiply` 走浮点路径（`blend_float_slice`），1 色阶差是**既有的**、
肉眼不可见、且远高于 48dB 门槛。不是本轮引入。

---

## 七、验证

### Rust

```
cargo build --release --all-targets  → 零警告
cargo test -p btw-render -p btw-surface → 139 项全过
```

新增 Rust 测试：
- `raw_inplace_matches_surface_inplace` —— 零拷贝版与 Surface 版逐位相同
- `raw_inplace_no_overlap_is_noop` —— 无重叠时画布不变
- `raw_inplace_rejects_wrong_buffer_len` —— 缓冲长度不符返回 0

### Python

```
pytest                      → 1345 passed
tools/check_architecture.py → 通过
ruff check app/ tests/ ...  → All checks passed
```

新增 Python 测试：
- `test_composite_inplace_matches_pil_bitwise` —— 逐位一致（含各种 alpha 边界）
- `test_composite_inplace_offsets` —— 带偏移/负偏移/出界
- `test_composite_inplace_rejects_readonly_array` —— 只读数组必须拒绝
- `test_composite_inplace_disabled_returns_false` —— 关闭时回退

### 对照脚本

新增 `spike/r2-resample/verify_composite_inplace.py`：
正确性 24 项全差 0，性能对比三个方案全列出。

---

## 八、两个测试自身踩的坑（值得记）

### 坑 1：`paste` 之后再 `alpha_composite` ≠ 直接合成

我最初这样写对照：

```python
layer = Image.new("RGBA", canvas.size, (0,0,0,0))
layer.paste(b, (x, y))
ref = Image.alpha_composite(canvas, layer)
```

结果差 1。原因：`paste` 会按 alpha 混合一次，`alpha_composite` 又算一次 ——
**alpha 被算了两遍**，对照本身就错了。

正确做法是只在重叠区做一次合成：

```python
bg = a[y0:y1, x0:x1]
fg = b[sy:sy+h, sx:sx+w]
ref[y0:y1, x0:x1] = Image.alpha_composite(bg, fg)
```

### 坑 2：查「PIL 的公式」必须读源码

我先按「放大 255×255」推了一个公式，逐像素验证时看着对，
但有 18/3072 个像素差 1。读了 `AlphaComposite.c` 才发现是 Q7 双系数。

**这是同一类问题的第四次**（Q22 定点 resize、Catmull-Rom transform、Q24 盒式模糊、
现在是 Q7 alpha composite）—— 凡是要「逐位复现 Pillow」，先读源码，别推。

---

## 九、当前状态与真正剩下的

### 已接 Rust 且逐位一致

圆角、颜色叠加、三种描边、RGBA 缩放、旋转、文字超采样缩回、
高斯模糊（单通道 + RGBA）、`normal` 以外 15 种混合模式、脏矩形、分身位置。

### 明确不接（都有实测依据）

| 项 | 依据 |
|---|---|
| `normal` 零拷贝 | ndarray 载体才能 1.63×，改架构风险 > 收益 |
| `alpha_composite`（PIL 原生调用） | Rust 慢 3 倍，PIL 是 C 最优实现 |
| 非矩形形状蒙版 | Rust 侧未实现形状绘制 |
| 小图（< 200×200） | 线程池开销占主导 |
| 字体栅格化 | 需重造 FreeType，收益未知 |

### 唯一剩下的架构级优化

**把渲染画布从 `PIL.Image` 改成 `numpy.ndarray`**，能让：
- `normal` 合成 1.63×
- 省掉每层 `np.asarray` 的重复转换

但这要动 `FastRenderer` 的整条链路（缓存键、脏矩形坐标、`render_preview` 返回类型、
QML 侧 `QImage` 构造）。**建议单独评估，不要和渲染优化混在一起做。**
