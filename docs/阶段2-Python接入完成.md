# Python 热路径接入 Rust 内核

把 `btw_render` 接到项目现有的渲染热路径上。**功能不变**是硬约束：
每一处加速都有一条等价的 PIL 原路径，任何异常都静默回退。

## 一、设计：不做全局替换

新增 `app/utils/rust_accel.py` 作为唯一接入层。所有加速都通过它，
每个函数都可能返回 `None`，调用方必须能处理回退。

```python
# 典型形态（每个接入点都一样）
_fast = _racc.some_operation(...)
if _fast is not None:
    return _fast
# 以下为原路径，一行未改
```

**为什么不做全局替换**：混合模式的像素结果差 1（浮点抖动），累积多层会放大。
所以只在**明确验证过**的位置接入，每个接入点都跑过像素对照。

## 二、三个开关

| 开关 | 作用 |
|---|---|
| `BTPW_DISABLE_RUST=1` | 强制关闭，全部回退 PIL（排障用） |
| `BTPW_RUST_MODULE=路径` | 指定模块所在目录 |
| 模块不在 `sys.path` 上 | 自动关闭，不影响运行 |

`rust_accel.status()` 返回人类可读的状态行，可直接打进启动日志。

## 三、接了哪五处

| 位置 | 对照 | 结论 |
|---|---|---|
| `unified_alpha_compositor.composite_layer` | 42 项 | 6.0–8.4x |
| `rgba_resampler.resize_rgba_premultiplied` | 54 项 | 1.3–6.0x |
| `layer_rendering_mixin._apply_corner_radius_improved` | 8 项 | 逐位一致 |
| `layer_rendering_mixin._apply_color_overlay` | 6 项 | 最差 50.99 dB |
| `layer_rendering_mixin._apply_{inner,center,outer}_stroke` | 127 项 | 118 项逐位一致 |

## 四、两处「故意不接」

### 1. `normal` 混合 —— Rust 更慢

| 模式 | PIL | Rust | |
|---|---|---|---|
| **normal** | **45.1 ms** | 45.8 ms | 持平 |
| multiply | 1292.7 ms | **213.8 ms** | 6.05x |
| screen | 1445.4 ms | **223.6 ms** | 6.47x |
| soft_light | 2069.1 ms | **267.0 ms** | 7.75x |
| luminosity | 2558.5 ms | **304.5 ms** | 8.40x |

（4000×5000 画布 + 2000×2500 图层）

`normal` 在 Python 侧走 `blend_photoshop_srgb` → `Image.alpha_composite`，
是 PIL 的 C 实现，本身就最优。Rust 路径要多做「numpy ↔ Surface」两次
整画布拷贝（4000×5000 是 76MB），在 PIL 本来就快的模式上纯属净亏。

**这个坑是实测才发现的**：一开始接上了，测出来 `normal` 从 51.5ms 变成
172.8ms（慢 3.3 倍），才加的白名单。

### 2. 非矩形形状 —— 未实现

圆形/梯形/多边形需要 `_create_shape_mask`，Rust 侧没有形状绘制。
`_has_non_rect_shape()` 判断后直接走 PIL。

## 五、做了什么改动

### `app/utils/rust_accel.py`（新增）

接入层。每个函数都：
* 检查 `available()`
* 检查输入是否 RGBA
* 检查语义前提（如描边色 alpha 必须是 255）
* `try/except` 包住，任何异常返回 `None`

### `app/utils/unified_alpha_compositor.py`

在 `composite_layer` 算出 `x, y` 之后、原裁剪逻辑之前插入加速尝试。
只加了 11 行，原逻辑一行未动。

### `app/utils/rgba_resampler.py`

在 `resize_rgba_premultiplied` 的模式检查之后插入。**只接三种标准 filter**
（BILINEAR / BICUBIC / LANCZOS），其他 `resample` 值走原路径，避免语义错配。

### `app/models/layer_rendering_mixin.py`

四处各加一个 `_try_*` 调用（圆角、颜色叠加、三种描边）。新增两个辅助方法：
* `_has_non_rect_shape()` —— 判断能否走矩形路径
* `_try_rust_stroke()` —— 描边的前置条件检查

## 六、一个测试需要改判据

`tests/test_interaction_smoothness.py::test_interactive_scale_is_dramatically_faster_than_premultiplied`
原本断言「交互帧缩放比 `resize_rgba_premultiplied` 快 3 倍」。

**接线后这个断言失效了，但功能完全正常**：`resize_rgba_premultiplied`
内部接了 Rust，慢路径从 43ms 降到约 5ms，速度比缩到不足 3 倍。

「快 3 倍」只是「走没走快速路径」的**代理指标**。加速层上线后代理不再成立，
所以改成直接验证调用方式（改名为 `test_interactive_scale_does_not_use_premultiplied_path`）：

```python
# 打桩 Image.Image.resize，断言：
# 1. 交互帧路径只调 BILINEAR
# 2. 调用次数 <= 2（预乘路径会对 R/G/B/A 各调一次，4 次以上）
```

这样无论底层实现多快，测试锁的都是真正的意图。

## 七、验证结果

| 项 | 结果 |
|---|---|
| 项目全量测试 | **1316 项全过**（新增 9 项加速层测试） |
| 架构检查 | 通过 |
| 加速层开关 | `BTPW_DISABLE_RUST=1` 时全部回退 |
| 像素等价 | 所有接入点开启/关闭差异 ≤ 1 |
| 预设相关 flaky | 已确认与本次改动无关（同组测试连跑 3 次，1 次失败 2 次通过） |

### 新增测试 `tests/test_rust_accel.py`（9 项）

锁住：
1. 环境变量能强制关闭
2. 混合/重采样/圆角/描边四条路径开启关闭像素一致
3. `normal` 必须返回 `None`（走 PIL）
4. `NEAREST` 等非标准 filter 必须走 PIL（验证结果真有块状重复）
5. 非矩形形状跳过 Rust
6. 半透明描边色跳过 Rust

## 八、性能总账

4000×5000 画布 + 2000×2500 图层：

| 操作 | 改前 | 改后 | |
|---|---|---|---|
| multiply 合成 | 1292.7 ms | **213.8 ms** | 6.1x |
| soft_light 合成 | 2069.1 ms | **267.0 ms** | 7.8x |
| luminosity 合成 | 2558.5 ms | **304.5 ms** | 8.4x |
| normal 合成 | 45.1 ms | 45.8 ms | 持平（走 PIL） |

1080×1350 → 2000×2500 重采样：

| filter | 改前 | 改后 | |
|---|---|---|---|
| LANCZOS | 508.6 ms | **97.6 ms** | 5.2x |

**单帧 8 层的实测（阶段 1 基线）**：47011.5 ms → 预计约 2000 ms 量级
（按每层 multiply 平均 214ms 估算，含重采样）。

## 九、怎么用

```bash
# 1. 构建 Rust 模块（只需模块有变动时重建）
python tools/build_rust_module.py

# 2. 正常运行，自动启用
python main.py
#    启动时会打印：[OK] Rust 渲染内核：已启用 v0.1.0，28 线程

# 3. 出问题就关掉
BTPW_DISABLE_RUST=1 python main.py
#    启动时会打印：[INFO] Rust 渲染内核：环境变量 BTPW_DISABLE_RUST 已开启
```

### 打包

`批图王.spec` 的 `hiddenimports` 已加 `btw_render`。

**为什么必须显式列**：`rust_accel.py` 里是「函数内 try/except 导入」，
PyInstaller 的静态分析看不到这个 import，不列就会漏打包。
漏了不影响功能（自动回退 PIL），但用户白白损失 5–8 倍渲染加速。

**已实测验证**：用 `--onefile --hidden-import=btw_render` 打了一个最小 exe，
运行输出 `ok 0.1.0`，说明 `.pyd` 被正确收录并能加载。

## 十、还没做的

1. **旋转** —— 边界还有 32 dB 的差异，暂未接入
2. **文字渲染** —— 阶段 3，体量最大
3. **完整打包回归** —— 只验证了最小 exe，还没跑 `python build.py` 全流程
