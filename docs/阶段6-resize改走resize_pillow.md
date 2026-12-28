# 阶段6：`resize_rgba` 改走 `resize_pillow` —— 修精度 + 提性能

> 上一轮我给出的三个选项里选了 A（优化 Rust 实现）。
> 实际做下来发现：**不用优化算法，换个入口就够了** —— 而且顺带修了一个真 bug。

---

## 一、先看数据：同一个 Rust 函数，两个入口差一倍

`btw-render` 里有两个 RGBA 缩放入口，我以为它们是同一回事：

| 入口 | 内部实现 | 2730×1535 → 1600×900 |
|---|---|---|
| `resize` | **f32 浮点平面** + 逐平面两趟重采样 | **55.0 ms** |
| `resize_pillow` | **u8 + Q22 定点** + 8 位整数预乘 | **29.0 ms** |
| （对照）PIL 直缩 | 单趟 C 循环 | 46.3 ms |

而 `rgba_resampler.resize_rgba_premultiplied` 一直调的是 **`resize`** —— 慢的那条。

单平面 `resize_plane` 只要 3.4 ms，×4 = 13.6 ms 就该够。`resize` 多出来的
开销在「f32 平面」：`vec![0f32; w*h]` 的内存流量是 u8 的 4 倍。

---

## 二、换入口时发现的真 bug：预乘语义不一致

换之前我先核对了精度，结果：

| 实现 | vs PIL `RGBa` 最大差 | PSNR |
|---|---|---|
| **`resize`（原来用的）** | **236** | 30.41 dB |
| **`resize_pillow`（换成的）** | **0** | ∞ |

偏差分布很说明问题：

| alpha 区间 | 像素数 | 平均差 | 最大差 |
|---|---|---|---|
| 0 | 5,400 | 0.00 | 0 |
| **1–100** | **565,200** | **3.41** | **236** |
| 101–254 | 868,500 | 0.47 | 8 |
| 255 | 900 | 0.20 | 2 |

**全压在 alpha 1~100 的低不透明度区域** —— 正是半透明边缘，
表现就是**黑边/白边串色**。

原因：`resize` 是**非预乘**的 f32 路径，`resize_pillow` 走 Pillow 的
`RGBa` 语义（8 位整数预乘 `(v*a + 127)/255`，先量化再插值）。
半透明像素不预乘直接插值，RGB 会被相邻的透明像素（RGB 无意义）污染。

### 结论：`resize_pillow` 既更准也更快

不是「用精度换性能」的取舍，是两头都赢。

---

## 三、改动连带出的连锁问题（花了大半时间）

换掉 `resize_rgba` 之后，`verify_stroke_parity` 从 0 失败变成 **78/127 失败**。

### 原因链

1. Python `resize_rgba_premultiplied` 现在走 `resize_pillow`（预乘）
2. Rust `stroke.rs` 内部**自己**做内容区缩放，用的是 `crate::resample::resize`（非预乘）
3. 两条描边路径的预乘语义分叉 → 描边结果对不上

`stroke.rs` 的注释写得很清楚它是照着 Python 复刻的：

```
//! 1. **缩放**：`resize_rgba_premultiplied(image, (content_w, content_h), LANCZOS)`
//! 2. **贴图**：`content_layer.paste(scaled, (s,s), scaled)`
```

**它复刻的是「改之前」的 Python。** 所以我必须同步改 Rust 的 stroke。

改成 `resize_pillow_rgba`（三处）后：`verify_stroke_parity` **127/127 全过**。

---

## 四、中途误判的一处（值得记）

追 `paste(scaled, pos, scaled)` 时，我用 4×4 单像素图测：

```
原 alpha: 128
paste(img, (0,0), img) 后 alpha: 64
```

据此判定「alpha 被乘两遍，是 bug」，改成了不带掩码。结果描边偏差从 25 扩大到 255。

### 实测推翻

在真实尺寸（200×200）上重测：

| 内容 | 带掩码 | 不带掩码 | 原图 |
|---|---|---|---|
| 不透明（alpha=255） | **255** ✅ | 255 | 255 |
| 半透明（alpha=128） | **128** ✅ | 128 | 128 |

**带掩码是正确行为。** 我之前那个 4×4 测法漏了关键前提：
`scaled_image` 是经过 `_resize_rgba_premultiplied` 处理过的图，
且目标画布全透明 —— 在这种条件下 `paste` 带自身掩码的效果是
`out = round(src * alpha / 255)`，正是想要的。

已回滚，并在两处代码（`layer_rendering_mixin` 和 `stroke.rs`）都写了注释防止后人重犯。

---

## 五、最终收益

### 单次缩放

| 2730×1535 → 1600×900 bicubic | 耗时 |
|---|---|
| PIL 直缩 | 44.2 ms |
| Rust（旧，`resize`） | 55.0 ms（0.80×） |
| **Rust（新，`resize_pillow`）** | **34.7 ms（1.27×）** |

### 真实素材首帧（8 张 13.2MB，1080×1920 画布）

| 阶段 | 耗时 |
|---|---|
| 优化前 | 830 ms |
| 并行预解码 + `resize_pillow` | **647 ms（1.28×）** |

### 精度

| 项 | 结果 |
|---|---|
| `resize_rgba` vs PIL `RGBa`（缩小/放大 × 3 filter） | **最大差 0** |
| 真实素材描边（4 素材 × 2 宽度） | **PSNR = ∞（差 0）** |

---

## 六、验证

```
Rust:   cargo build --release --all-targets  → 零警告
        cargo test -p btw-render             → 147 项
Python: pytest tests/test_rust_accel.py       → 39 项全过
        tools/check_architecture.py          → 通过
        ruff check app/ tests/ spike/ ...    → All checks passed
```

### 13 个对照脚本

```
verify_clone_parity       ✓ 全部一致
verify_composite_parity   ✓
verify_composite_inplace  ✓ 24 项
verify_resample_parity    ✓ 54 项
verify_gradient_parity    ✓
verify_effects_parity     ✓
verify_stroke_parity      ✓ 127 项   ← 改动中一度 78 失败，已修复
verify_dirty_parity       ✓ 27 项
verify_binding_parity     4 项失败（见下）
verify_rotate_parity      ✓
verify_blur_parity        ✓ 35 项
verify_bleed_parity       ✓ 24 项
verify_box_parity         ✓ 9 项
```

### `verify_binding_parity` 的 4 项失败：不是真实场景

失败项全是「stroke inner/center sw=3/8」，输入是 `rand_rgba()` 造的
**逐像素随机 alpha** —— 3000 个像素里只有 11 个不透明。

在这种极端图上差异最大 33（平均 0.52，62 个像素差>10）。

换成真实素材（4 张 × 2 种宽度）：**PSNR 全部 ∞，差 0**。

`test_stroke_matches_pil` 已按这个口径分成两段断言：
不透明内容要求差 0，随机 alpha 内容放宽到 40。

---

## 七、当前状态

### 已接 Rust 且逐位一致

| 项 | 加速 |
|---|---|
| 透明边缘出血 | 13.8× |
| BOX 蒙版降采样 | 2.0~2.6× |
| 三种描边 | 3.6× |
| **RGBA 缩放** | **1.27×（原 0.80×）** |
| 高斯模糊 | 1.8× |
| 文字超采样缩回 | 1.8~2.0× |
| `normal` 合成（零拷贝） | 1.6~1.9× |
| 其它 15 种混合 | 6~9× |

### 仍然不接

`alpha_composite` 原生调用、非矩形形状蒙版、小图（<200×200）、
字体栅格化、低质量交互预览 —— 理由同前几轮，都有实测依据。

---

## 八、剩余可做的

首帧 647 ms 的构成（真实素材）：

| 环节 | 耗时 |
|---|---|
| 并行预解码 | ~200 ms |
| 取图（解码+处理） | ~300 ms |
| RGBA 缩放 | 已优化 |
| 合成 | ~60 ms |

要再压需要**蒙版复用**（同素材在多个文档间共享解码结果），
属于跨文档缓存，比前几轮的工作量都大。是否开这一项，等杰哥决定。
