# 批图王 Rust 重构完整方案

> 编写时间：2026-11-11 · 基线版本 1.4.2
> 方法：本机实测静态扫描（代码规模/桥接面/依赖面）+ 已有性能实测数据（`docs/重写可行性分析报告.md`，2026-11-03）+ 市面 Rust 图形栈取证
> 本文档是**可执行方案**，不是可行性讨论。结论与代价写在第一、二节，路线与排期写在第五至八节。

---

## 一、结论先行

**全量重写（Rust 原生 GUI 替换 QML）不建议做。Rust 内核渐进替换值得做，但必须先过一道门禁。**

三条判断，每条都有本机数据支撑：

**1. 全量重写的作废面积是 15,938 行 QML + 688 个桥接成员，而 QML 恰恰不是瓶颈。**

本机实测：`app/qml` 52 个文件 15,938 行，`Main.qml` 单文件 9,520 行（占 60%）。视图模型对 QML 暴露的接口面是 **315 个 `@Property` + 54 个 `Signal` + 319 个 `@Slot` = 688 个成员**。改成 Rust GUI（egui/iced/Slint/GPUI）意味着这 688 个成员全部重新设计、重写、重调。而 Qt 场景图本身是 C++ 渲染的，UI 层从来不是帧耗时的主要来源。

**2. 真正的性能地板在合成算法，不在语言。换语言只能拿到 35%。**

已有本机实测：8 层 1080×1350 交互帧 31.0 ms，其中 **65% 发生在 Pillow 的 C 层**，Python 业务层（属性访问、缓存键计算、信号、锁）只占 35%。同样逻辑改 Rust 能省掉这 35%，但 Rust 的混合模式实现本身也要做浮点运算，不是零成本。

更要命的是：`unified_alpha_compositor.py:490` 的 `background.copy()` 在 8 层时执行 8 次全画布拷贝，4000×5000 单帧 76 MB × 8 = 608 MB 内存流量。**这一行 copy 的代价与语言无关，Rust 一样踩**。已有实测：去掉这行 398 ms → 240 ms（-40%）；叠脏矩形 24.7 ms（-90%）。这两件事都不需要 Rust。

**3. 但 Rust 有一个 Python 拿不到的东西：真正的零拷贝 + 真正的并行 + 稳定的内存上界。**

Python 侧现在是「先合成成 PIL Image，再编码」，中间必然物化整图。缓存层 13 个 OrderedDict 里 11 个只有条数上限没有字节预算，实测 4000×5000 画布 20 次预览 RSS 涨 1.25 GB，而缓存系统自报「占用 5.5 MB」。这些是 Python 弱类型 + GC + 无法精确控制生命周期导致的，Rust 可以根治。

**所以我的立场：先用 1–2 周把 Python 侧的算法欠账还掉（阶段 0），拿 60–90% 的收益；然后用 2 周做一个 Rust 内核 PoC 验证假设；PoC 达标再往下走 8–11 个月。PoC 不达标就停在 Python。**

这个顺序不是保守，是算术：阶段 0 的投入产出比是 Rust 路线的 10 倍以上。跳过它就是拿 8 个月的工期去买 2 周就能拿到的大部分收益。

**什么条件下我改口，直接跳 Rust 全量重写**：见第十节。

---

## 二、成本与收益对照表

| 路线 | 工期（单人） | 帧时间收益 | 内存收益 | 功能回退风险 | 作废代码 |
|---|---|---|---|---|---|
| **阶段 0**：Python 改算法（去 copy + 脏矩形 + 缓存预算 + libvips） | **1–2 周** | -60%~-90% | -70% | 低 | 0 |
| **路线 C**：Rust 内核渐进（PyO3，QML/Python 保留） | **8–11 个月** | 再 -30%~-50% | 稳定上界 | 中（文本） | 0（增量） |
| **路线 B**：CXX-Qt 换后端（QML 保留，Python 全换 Rust） | **12–18 个月** | 同 C | 同 C | 高 | 69,695 行 Python |
| **路线 A**：Rust 原生 GUI 全量重写 | **12–20 个月** | 同 C | 同 C | 极高 | 69,695 行 + 15,938 行 QML + 1,067 项测试 |

收益口径说明：路线 C/B/A 的「再 -30%~-50%」是在阶段 0 已完成的前提下计算的增量，不是相对现状的绝对值。相对现状，路线 0 之后 Rust 内核的总收益约 **-75%~-95%**。

**增量成本 / 增量收益比**：
- 阶段 0：1–2 周买 60–90% 收益 → 极高
- 路线 C：8–11 个月再买 30–50% → 低
- 路线 A：12–20 个月买同样 30–50%，外加 QML 全部作废 → 极低

---

## 三、现状盘点（本机实测，2026-11-11）

### 3.1 代码规模

| 项 | 数值 |
|---|---|
| `app/` Python | **69,695 行 / 181 文件** |
| `app/qml/` QML | **15,938 行 / 52 文件** |
| ├ `Main.qml` | **9,520 行**（单文件占 QML 总量 60%） |
| ├ 可复用组件 | 51 个，约 6,400 行 |
| ├ Lucide SVG 图标 | 102 个 |
| `tests/` | **24,626 行 / 129 文件 / 1,067 个测试函数** |
| `tools/` | 2,525 行 / 15 文件 |

### 3.2 模块分布（Python 行数）

| 模块 | 行数 | 说明 |
|---|---|---|
| `app/utils/` | 31,127 | 渲染器、批量导出、预设、缓存 —— 最大头 |
| `app/models/` | 16,529 | 文档/图层/文字/绑定/历史 |
| `app/qml/viewmodels/` | 13,221 | QML 桥接层 |
| `app/ui/` | 3,941 | 仅剩 QWidget 弹窗 + 主题令牌 |
| `app/engines/` | 2,315 | 合成、混合、质量 |
| `app/controllers/` | 1,034 | |
| `app/services/` | 800 | RenderService / PreviewRenderService / ExportService |
| `app/workers/` | 300 | 批量导出独立进程 |

**最大的 5 个文件**（Rust 化的首批目标）：

| 行数 | 文件 | 职责 |
|---|---|---|
| 2,294 | `app/utils/fast_renderer_surface.py` | 图层表面、内孔检测、尺寸匹配 |
| 1,733 | `app/qml/viewmodels/workspace_view_model.py` | 工作台 VM |
| 1,561 | `app/utils/batch_export_precomputer_v2.py` | 批量预计算 |
| 1,503 | `app/utils/preset_manager.py` | 预设管理 |
| 1,412 | `app/qml/viewmodels/preset_manager_view_model.py` | 预设 VM |

### 3.3 桥接面（决定路线 A 成本的关键数字）

| 类型 | 数量 |
|---|---|
| `@Property` | 315 |
| `Signal` | 54 |
| `@Slot` | 319 |
| **合计** | **688** |

QML 侧对 Python 的调用点（`workspace.xxx()` 形式）去重后 182 个方法名。

### 3.4 功能复杂度（决定工期估算的关键数字）

| 功能 | 数量 | 备注 |
|---|---|---|
| 混合模式 | **27 种** | `BlendMode` 枚举；含 HUE/SATURATION/COLOR/LUMINOSITY 等依赖上下文颜色空间的模式 |
| 图层类型 | 4 类 | 图片 / 文字 / 异形（ShapedLayer）/ 组 |
| 文字图层方法 | 91 + 34 + 38 = **163 个** | 拆分在 `text_layer.py` / `text_layer_render.py` / `text_layer_font.py` |
| 文字效果参数 | 22 个 | 阴影 5、发光 4、描边 2、渐变 7、字距/行距 2、对齐/样式 2 |
| 导出格式 | PNG / JPEG | 含透明度与质量参数 |
| 依赖 Pillow API | 30 种 | `LANCZOS` 34 处、`ImageDraw` 33 处、`GaussianBlur` 21 处 |
| 依赖 OpenCV API | 12 种 | `GaussianBlur`/`Canny`/`filter2D`/`bilateralFilter`/形态学/`calcHist`/`resize` |

### 3.5 数据格式

- 项目文件 `.cmp` = **pickle 序列化的 dict**，当前 `version = 5`
- 结构：`{version, canvas_width, canvas_height, layers[], selected_layer_index, export_settings, view_settings, layer_size_matches, binding_groups}`
- 读取走 `app/utils/trusted_pickle.py::load_trusted_pickle`，`RestrictedUnpickler` + 严格白名单（`builtins` 纯数据类型 + `enum`/`collections`/`datetime`/`copyreg` + `app.*`）
- 预设文件 `presets/` 同格式，pickle 二进制

**这个格式是路线 A/B 的硬墙**：Rust 进程若不含 CPython，无法直接读 pickle（需 `serde-pickle` 或内嵌解释器）；若走路线 C（PyO3），Python 侧照旧解 pickle 再传结构体给 Rust，**零迁移成本**。这是路线 C 相对 B/A 的决定性优势之一。

### 3.6 打包体积（当前基线）

| 形态 | 体积 |
|---|---|
| `dist/批图王`（onedir） | **334 MB** |
| `dist/批图王.exe`（onefile） | **126 MB** |
| `dist/批图王-Setup.exe` | **92 MB** |

Rust 全量重写的理论体积约 15–30 MB（含 libvips/Skia 则 40–60 MB），但这是路线 A 唯一确定能拿到的硬收益。

---

## 四、三条 Rust 路线横向对比

| 维度 | 路线 A：Rust 原生 GUI | 路线 B：CXX-Qt 换后端 | 路线 C：PyO3 内核渐进 |
|---|---|---|---|
| **UI 层** | 全部重写（egui/iced/Slint/GPUI） | QML 一行不动 | QML 一行不动 |
| **Python 业务层** | 全部重写 | 全部重写 | 保留，逐步搬 |
| **`.cmp` 格式** | 必须迁移（serde-pickle 或内嵌 CPython） | 同左 | **零迁移**（Python 侧解包后传结构体） |
| **桥接面工作量** | 688 成员重新设计 | 688 成员用 CXX-Qt 重实现 | **0**（接口面只有渲染函数） |
| **中文输入法（IME）** | **高风险**：egui/iced 的 IME 支持弱于 Qt 一档，需实测 | 无风险（Qt 原生） | 无风险 |
| **首期可交付** | 12 个月后 | 12 个月后 | **2 周一个可测量切片** |
| **失败可回退** | 不可回退 | 不可回退 | **随时可回退**（feature flag） |
| **崩溃隔离** | 好 | 好 | 中（.pyd 崩则主进程崩，可用 `catch_unwind` + panic=abort 隔离策略） |
| **启动时间** | ~200 ms | ~300 ms | 1.2 s（受 Python 导入支配，无改善） |
| **体积** | 15–30 MB | 30–50 MB | 334 MB → 约 350 MB（多一个 .pyd） |
| **依赖成熟度风险** | 中（框架迭代快） | **高**（CXX-Qt 官方自称 early development、API 频繁变化，2026-08 为 0.10.0，17 个不稳定版本含 6 个 breaking） | 低（PyO3 / image / rayon 均为成熟 crate） |
| **结论** | 不推荐 | 中期选项 | **推荐** |

### 4.1 为什么不选路线 A

1. **收益错配**：拿 12–20 个月去换 30–50% 的增量帧时间，而这 30–50% 里有相当部分是脏矩形带来的，与语言无关。
2. **作废面积过大**：15,938 行 QML + 688 个桥接成员 + 1,067 项测试全部重来。
3. **IME 是未验证的死穴**：这是中文桌面应用的必需功能。Qt 的 IME 经过几十年打磨；`egui`/`iced` 的中文输入在复杂场景（组合串、候选窗口定位、光标跟随）历史问题较多。**这一项不实测就不能选路线 A**，而实测成本已经接近路线 C 的前两个阶段。
4. **打包体积是唯一确定收益**，但这个收益有更便宜的拿法：onedir 精简 + 裁 PySide6 未用模块（QtWebEngine / QtQuick3D / QtMultimedia 等），实测通常能砍 40–50% 体积。

### 4.2 为什么不选路线 B

CXX-Qt 技术上是最优雅的（QML 保留 + Rust 全栈），但：

- 官方 README 明确写 "early development and the API changes frequently"
- 2026-08 的 0.10.0 是第 17 个不稳定版本，其中 6 个含 breaking change
- 团队成员 30 人，commit 频率稳定但无加速迹象
- **最致命**：它要求把 69,695 行 Python 一次性搬到 Rust 才能有第一批收益，中间没有可交付的中间态

如果团队已有 Rust 经验且能接受 API 波动，路线 B 是长期正解。**当前不建议**。

### 4.3 为什么推荐路线 C

**接口面极小。** 渲染内核本质是纯函数：

```
(图层树, 画布尺寸, 渲染区域, 质量参数) -> RGBA 像素缓冲
```

现有代码已经有清晰边界（`RenderService` / `FastRenderer` / `unified_alpha_compositor` / `alpha_compositor`），`tools/check_architecture.py` 已守护分层方向，抽出来不难。

**失败可回退。** 每个阶段都能用 feature flag 灰度，出问题切回 Python 路径。没有「改到一半回不去」的风险。

**`.cmp` 零迁移。** Python 解 pickle 后把结构体传给 Rust，用户既有文件全部可用 —— 这一条就砍掉了路线 A/B 里最不可控的一块。

**可以按文件粒度切分收益。** 先做混合模式（27 种，纯像素运算，最容易对照验证），再做重采样，最后做文本（最难）。每一步都有独立可测量的收益，不需要等 12 个月才知道对不对。

---

## 五、路线 C 目标架构

### 5.1 分层

```
┌─────────────────────────────────────────────────────────┐
│  QML 工作台（15,938 行，一行不动）                        │
└─────────────────────────────────────────────────────────┘
                          │ 688 个 Property/Signal/Slot
┌─────────────────────────────────────────────────────────┐
│  Python 业务层（保留）                                    │
│  viewmodels / models / controllers / preset / 格式读写    │
│  ├─ 文档模型、撤销栈、绑定组、批量调度                     │
│  └─ .cmp pickle 读写（含 RestrictedUnpickler 白名单）      │
└─────────────────────────────────────────────────────────┘
                          │ 窄接口：Scene struct + 像素 buffer
┌─────────────────────────────────────────────────────────┐
│  Rust 渲染内核（.pyd，PyO3）                              │
│  btw-surface / btw-blend / btw-text / btw-render / ...   │
└─────────────────────────────────────────────────────────┘
```

**关键设计：Python 侧的模型对象永远是唯一真相源。** Rust 不持有文档状态，每次渲染接收一份快照（flat 结构体数组），渲染完即释放。这样撤销/重做、绑定组、UI 状态全部留在 Python，Rust 只是纯计算。

这个设计牺牲一点性能（每帧要 flatten 一次图层树），但换来三个好处：
- 不需要在 Rust 里实现版本化的文档模型
- 不需要双向同步
- Rust 崩溃时 Python 侧状态完好

flatten 成本实测：10 层 × 约 60 个字段 → 微秒级，相对帧时间可忽略。

### 5.2 Cargo workspace 结构

```
rust/
├── Cargo.toml                 # workspace + profile 调优
├── crates/
│   ├── btw-surface/           # 像素缓冲、色彩空间、SIMD 基元
│   ├── btw-blend/             # 27 种混合模式 + alpha 合成
│   ├── btw-text/              # 整形 / 排版 / 栅格化 / 效果链
│   ├── btw-render/            # 图层树 → 帧，脏矩形调度
│   ├── btw-export/            # 批量导出、编码、命名模板
│   ├── btw-format/            # 结构体 ↔ 序列化（阶段 5 才用）
│   ├── btw-py/                # PyO3 绑定层（唯一对外 .pyd）
│   └── btw-bench/             # criterion 基准 + 黄金图对照
└── xtask/                     # 构建/对照/发布脚本
```

`btw-py` 是唯一编译成 `.pyd` 的 crate，其余都是普通 Rust 库，可以独立用 `cargo test` / `cargo bench` 测试，不依赖 Python。

### 5.3 Crate 选型

| 能力 | 选用 crate | 替代的现状 | 备注 |
|---|---|---|---|
| 像素缓冲 | `image` 0.25 + 自研 `Surface`（compact row-major RGBA8） | `PIL.Image` | 自研 Surface 是为了字节预算与零拷贝 |
| SIMD | `std::simd`（nightly）或 `wide`（stable） | NumPy | 混合模式热循环用 |
| 重采样 | **`fast_image_resize`**（SIMD，支持 LANCZOS3/BICUBIC/BILINEAR） | `Image.resize(LANCZOS)` 34 处 | 需实测对齐 Pillow 的 LANCZOS 采样核 |
| 混合模式 | **自研**（27 种，参照 W3C Compositing & Blending Level 1） | `professional_blends.py` | 不引 `image-blend`：它只覆盖基础几种，且不支持 16 位与颜色空间模式 |
| 文本整形 | `rustybuzz`（HarfBuzz 移植） | `ImageFont` + 自研排版 | |
| 文本排版 | `cosmic-text`（含 bidi、字体回退、CJK 回退表） | 自研 | 或用 `swash` 自建轻量版 |
| 字形栅格化 | `swash` | `ImageFont.getmask` | 支持 hinting、彩色 emoji |
| 字体发现 | `fontdb` | `text_layer_font.py` 自研扫描 | |
| 模糊/形态学 | `imageproc` + 自研 separable Gaussian | `cv2.GaussianBlur` 21 处 | `imageproc` 的高斯是 O(n²) 可分离优化需自己补 |
| 边缘检测 | `imageproc::edges::canny` | `cv2.Canny` | |
| 编码 PNG | `png` crate | Pillow encoder | 需对比压缩率/速度 |
| 编码 JPEG | `zune-jpeg`（编码用 `jpeg-encoder`） | Pillow encoder | |
| 并行 | `rayon` | `concurrent.futures` | 批量导出按张并行 + 合成按条带并行 |
| Python 绑定 | `pyo3` 0.22+ + `numpy`（可选） | — | 关键：`py.allow_threads()` 释放 GIL |
| LRU 缓存 | `lru` + 自研字节预算层 | 13 个 OrderedDict | |
| 基准 | `criterion` | 自研计时脚本 | |
| 模糊测试 | `cargo-fuzz` | — | .cmp 与字体解析 |

**不引入 libvips 绑定**：`libvips` 的 Rust 绑定（`libvips-sys`）需要系统 libvips，打包会带回 glib/gobject 一串 DLL，抵消掉体积收益。Rust 侧自研管线可以做到「合成 + 编码一体化」，不再需要 libvips 的 demand-driven 优势。

### 5.4 核心数据结构

```rust
// btw-surface
pub struct Surface {
    pub width: u32,
    pub height: u32,
    /// RGBA8，紧凑行优先，无 padding
    pub data: Vec<u8>,
}

impl Surface {
    pub fn as_slice(&self) -> &[u8] { &self.data }
    /// 用于 PyO3 零拷贝导出
    pub fn into_pybuffer(self) -> (Vec<u8>, u32, u32);
}

// btw-render
pub struct Scene {
    pub canvas: CanvasSize,
    pub layers: Vec<FlatLayer>,
    pub quality: Quality,
}

pub struct FlatLayer {
    pub id: u64,
    /// 图层树展开后的绘制顺序（后写覆盖先写）
    pub z: i32,
    pub kind: LayerKind,
    pub transform: Transform2D,   // 平移/缩放/旋转（含旋转中心）
    pub opacity: f32,
    pub blend: BlendMode,
    pub clip_rect: Option<Rect>,  // 组裁剪
    /// 图像源：外部传入的已解码 Surface 索引
    pub image_idx: Option<usize>,
    /// 文字参数（仅 Text 类型）
    pub text: Option<TextSpec>,
    /// 异形参数（仅 Shaped 类型）
    pub shape: Option<ShapeSpec>,
}

pub enum LayerKind { Image, Text, Shaped, Group }

pub struct Rect { pub x: i32, pub y: i32, pub w: u32, pub h: u32 }

impl Rect {
    /// 效果外扩：描边宽度、阴影偏移+模糊半径、发光半径
    pub fn inflate_by_effects(&self, e: &Effects) -> Rect;
    pub fn union(&self, other: &Rect) -> Rect;
    pub fn intersects(&self, other: &Rect) -> bool;
}
```

```rust
// btw-render 脏矩形调度
pub struct RenderEngine {
    cache: LayerCache,          // 字节预算 LRU
    prev_bounds: HashMap<u64, Rect>,
    persistent_canvas: Surface, // 持久画布，不每帧 Image::new
}

impl RenderEngine {
    /// 全量渲染（导出路径）
    pub fn render_full(&mut self, scene: &Scene, images: &[Surface]) -> &Surface;

    /// 脏矩形渲染（预览路径）
    /// 只重合成 changed 图层的旧包围盒 ∪ 新包围盒
    pub fn render_dirty(
        &mut self,
        scene: &Scene,
        images: &[Surface],
        changed: &[u64],
    ) -> &Surface;

    /// 强制全量的条件（混合模式依赖上下文时）
    fn requires_full(&self, scene: &Scene) -> bool;
}
```

**`requires_full` 的判定规则**（照抄已有报告的风险项，写进代码而不是留在文档里）：
- 混合模式属于 `{HUE, SATURATION, COLOR, LUMINOSITY, OVERLAY, SOFT_LIGHT, HARD_LIGHT, VIVID_LIGHT, LINEAR_LIGHT, PIN_LIGHT, HARD_MIX, DIFFERENCE, EXCLUSION}` → 全量
- 图层启用组裁剪且裁剪区与脏区相交 → 该组全量
- 图层启用自动遮罩（内孔检测）且遮罩结果未缓存 → 该图层全量

其余（`NORMAL`/`MULTIPLY`/`SCREEN`/`DARKEN`/`LIGHTEN` 等无上下文依赖的模式）走脏矩形。

### 5.5 PyO3 接口设计（唯一对外面）

原则：**接口越窄越好，参数用数组而不是嵌套对象。**

```rust
#[pymodule]
fn btw_core(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<PyRenderEngine>()?;
    m.add_function(wrap_pyfunction!(flatten_scene, m)?)?;
    Ok(())
}

#[pyclass]
pub struct PyRenderEngine { inner: RenderEngine }

#[pymethods]
impl PyRenderEngine {
    #[new]
    fn new(max_cache_bytes: usize) -> Self;

    /// 渲染一帧。images 是已解码的图层源图（按 image_idx 索引）。
    /// 返回 (像素 bytes, width, height)，Python 侧用 memoryview 零拷贝读。
    #[pyo3(signature = (scene, images, changed=None))]
    fn render<'py>(
        &mut self,
        py: Python<'py>,
        scene: ScenePayload,
        images: Vec<PyBuffer<u8>>,
        changed: Option<Vec<u64>>,
    ) -> PyResult<(Bound<'py, PyBytes>, u32, u32)>;

    fn clear_cache(&mut self);
    fn cache_stats(&self) -> (usize, usize);   // (bytes, entries)
}
```

`ScenePayload` 用 PyO3 的 `#[pyclass]` + `FromPyObject`，由 Python 侧的 `scene_bridge.py` 从文档模型 flatten 出来。这层 Python 适配代码约 200–300 行，是整个方案里最需要在维护期盯住的部分。

**GIL 处理**：`render` 内部用 `py.allow_threads(|| ...)` 包住整个渲染，让批量导出时多线程能真正并行。这是 Python 路径现在做不到的 —— 当前批量导出靠多进程绕开 GIL，Rust 化之后可以在进程内多线程，省掉进程启动的 1.5 s 和文档快照成本。

### 5.6 文本渲染的兼容性策略（最大风险项）

现状：`PIL ImageFont` + 自研排版，163 个方法，22 个效果参数。Rust 化必然改变像素输出：
- 字形栅格化器不同（FreeType 版本/参数不同）
- 排版舍入规则不同（`cosmic-text` 的 subpixel binning vs PIL 的整数像素）
- 描边/阴影/发光的膨胀核不同

**硬事实**：用户既有的 `.cmp` 项目打开后文字外观会变。这是不可避免的，只能控制变化幅度和提供切换。

策略（三选一，按阶段 3 实测结果定）：

| 方案 | 做法 | 代价 |
|---|---|---|
| **T1 双引擎**（推荐首期） | 文字图层默认继续走 Pillow，Rust 版作为可选开关，命名 `BTPW_TEXT_ENGINE=rust` | 两套文本代码并存，维护成本高；但零视觉回归 |
| **T2 一次性切换 + 迁移工具** | 全部切 Rust，发版说明 + 提供「旧版对照导出」功能让用户自己确认 | 有视觉回归，用户要接受 |
| **T3 只在导出路径用 Rust** | 预览走 Pillow 保真，导出走 Rust 提速 | 预览与导出不一致，违背项目「所见即所得」原则，**不推荐** |

首期选 T1。等 Rust 文本引擎的 PSNR 相对 Pillow 稳定在 45 dB 以上（即肉眼难辨），再切 T2。

---

## 六、阶段划分与排期

总工期 **32–44 周（8–11 个月）**，单人全职。每阶段有独立可验收的交付物，任一阶段不达标即停在原地、保留已得收益。

### 阶段 0 · 前置门禁（**1–2 周**，必做，不属于 Rust）

**这不是可选项。** 阶段 0 的收益会直接吃掉 Rust 路线的一部分收益，如果不先做，Rust 化的收益会被高估。

| 动作 | 位置 | 预期 | 验收口径 |
|---|---|---|---|
| 去掉每层全画布 copy，改局部区域合成 | `unified_alpha_compositor.py:490` | 帧时间 -40% | 4000×5000 8 层 398→240ms |
| 交互帧引入脏矩形 | `fast_renderer_preview.py` + `workspace_vm_preview.py` | 大画布 -90% | 4000×5000 8 层 ≥ 30 fps |
| 持久画布，不每帧 `Image.new` | `document_render.py:789` | 省 76MB memset/帧 | 同上 |
| 剩余 11 个缓存补字节预算 + 驱逐时 `close()` | `fast_renderer.py:243–310` | 峰值 1.3GB → ~300MB | 20 次预览 RSS 增幅 < 200MB |
| 提高并发上限（28 核只跑 5 线程） | `obe_memory_guard.py:267` | 吞吐 +30~60% | 批量 ≥ 8 张/秒 |
| 导出进程常驻 | `export_worker_client.py` | 省 1.5s/次 | 第 2 次导出无进程启动开销 |

**阶段 0 完成后记录新基线**，这是 Rust PoC 的对照基准。

### 阶段 1 · PoC（**2 周**，Go / No-Go 门禁）

**目标：用 2 周验证 8 个月的假设，而不是用 8 个月发现假设错了。**

交付物（3 个）：

1. **`btw-surface` + `btw-blend` 的最小可用版**：`Surface` 类型 + 27 种混合模式全部实现 + 单次 alpha 合成。
2. **基准对照程序**：固定 5 组输入（1K/2K/4K 三档画布 × 4/8/12 层），跑：
   - Python 阶段 0 后的耗时
   - Rust 单线程耗时
   - Rust rayon 并行耗时
3. **像素级对照报告**：同一组输入，Python 与 Rust 输出的 PSNR / 最大绝对误差 / 不一致像素占比。

**Go 判定线（三条全过才继续）**：

| 指标 | 门槛 | 理由 |
|---|---|---|
| 8 层 1080×1350 合成耗时（含 Python 往返） | **< 12 ms** | 阶段 0 后约 20 ms，Rust 要证明还能再砍 40% |
| 4000×5000 8 层合成耗时 | **< 120 ms** | 阶段 0 后约 240 ms |
| 输出像素与 Python 路径的 PSNR | **> 48 dB** | 肉眼不可辨；混合模式是纯浮点运算，理应能到 55+ |

**No-Go 处置**：任一指标未过，说明合成算法本身已到地板，Rust 只是在重复阶段 0 的工作。此时**停止 Rust 路线**，把 2 周投入沉没掉，回到 Python 继续优化（阶段 0 已拿到的收益不受影响）。这 2 周买到的是「以后不再纠结要不要用 Rust」。

### 阶段 2 · 图像图层渲染 + 重采样（**6–8 周**）

| 内容 | 说明 |
|---|---|
| 单图层变换（平移/缩放/旋转 + 旋转中心） | `Transform2D`，双线性/LANCZOS |
| 重采样 | `fast_image_resize` 对齐 Pillow 的 LANCZOS 采样核，做像素对照 |
| 图层效果 | 描边、圆角、颜色叠加、渐变叠加、不透明度 |
| 脏矩形调度 | `render_dirty` + `requires_full` 规则 |
| 字节预算 LRU | 替换 13 个 OrderedDict |
| PyO3 绑定 + Python 适配层 | `scene_bridge.py`，用 feature flag 灰度 |

**验收**：
- `tests/` 新增 `test_rust_render_parity.py`：20 个固定 `.cmp` → 双路径渲染 → PSNR > 48 dB
- 4000×5000 8 层拖动 ≥ 55 fps（阶段 0 是 30）
- 内存峰值 < 350 MB 且**稳定不涨**（跑 100 次预览后 RSS 增幅 < 20 MB）
- 全量 `python -m pytest` 仍全绿

**灰度策略**：`BTPW_RENDER_ENGINE=rust|python`，默认 python。内部用 2 周，无 crash 后默认 rust。

### 阶段 3 · 文本渲染（**8–12 周**，最难的阶段，占总量 25%）

| 内容 | 说明 |
|---|---|
| 字体发现与缓存 | `fontdb`，替换 `text_layer_font.py` 的磁盘扫描；保留中文名映射 |
| 整形与排版 | `rustybuzz` + `cosmic-text`，中文断行、字距、行距、对齐 |
| 字形栅格化 | `swash`，含 hinting 参数对照 |
| 22 个效果参数 | 阴影(5) / 发光(4) / 描边(2) / 渐变(7) / 字距行距(2) / 对齐样式(2) |
| 文字盒尺寸计算与锚点补偿 | 照搬 `_measure_content_origin` / `_keep_content_anchor` 的逻辑 |
| 双引擎灰度 | `BTPW_TEXT_ENGINE=rust|python`，默认 python |

**验收**：
- 20 个文字密集 `.cmp` 双引擎对照，PSNR > 45 dB（文本比图像宽松，栅格化器差异难免）
- 中文、英文、混排、emoji 四类各 5 个样例肉眼一致
- 字体加载 100 次后内存不涨

**这一阶段最可能失控。**如果 8 周后 PSNR 还在 40 dB 以下，建议直接停在双引擎状态（T1），不要强行切 T2。

### 阶段 4 · 异形图层 + 高级效果（**4–6 周**）

| 内容 | 说明 |
|---|---|
| 异形图层路径 | 梯形、多边形、圆角多边形（`polygon_corner_radius`） |
| 内孔检测（尺寸匹配） | 替换 `fast_renderer_surface.py` 的 OpenCV 路径 |
| 自动遮罩 | `black_placeholder` 模式 |
| 自动倾斜检测 | `_AUTO_ROTATE_MIN_DEG = 4.0` 的逻辑移植 |
| 边缘检测/形态学 | `imageproc::edges::canny` + 自研形态学，对齐 `cv2` 结果 |

**验收**：异形图层 10 个样例 PSNR > 45 dB；内孔检测结果与原路径 100% 一致（这是布尔判定，不能有误差）。

### 阶段 5 · 批量导出 + 绑定组（**4–6 周**）

| 内容 | 说明 |
|---|---|
| 批量生成调度 | 替换 `batch_export_generation.py` / `batch_export_precomputer_v2.py` |
| 绑定点匹配 | 按 `binding_group_*` 的逻辑移植分组、取图、取文案 |
| 命名模板 | `document_export_filename.py` 的规则 |
| 编码 | `png` / `jpeg-encoder`，对照 Pillow 的文件体积与速度 |
| 进程内并行 | rayon 按张并行（省掉 multiprocessing 的进程启动 + 文档快照） |

**验收**：
- 8 层 × 100 张 PNG，吞吐 ≥ 20 张/秒（阶段 0 后约 8）
- 输出文件与 Python 路径逐字节相同（同编码参数下必须完全相同）
- 1000 张压测无内存泄漏、无失败

### 阶段 6 · 收尾（**4 周**）

| 内容 | 说明 |
|---|---|
| 打包 | `.pyd` 进 PyInstaller `binaries`，验证 onedir / onefile 双模式 |
| 体积优化 | 裁 PySide6 未用模块（QtWebEngine/QtQuick3D/QtMultimedia/QtCharts 等） |
| 回归 | 全量 1,067 项测试 + 新增 Rust 对照测试 |
| 文档 | AGENTS.md 补 Rust 内核章节、构建说明、feature flag 说明 |
| 回退预案 | 保留 Python 全路径，`.pyd` 缺失时自动降级（沿用现有「不可用即降级」契约） |

### 排期总览

| 阶段 | 工期 | 累计 | Go/No-Go |
|---|---|---|---|
| 0 前置门禁（Python） | 1–2 周 | 2 周 | — |
| 1 PoC | 2 周 | 4 周 | **硬门禁** |
| 2 图像图层 + 重采样 | 6–8 周 | 12 周 | — |
| 3 文本渲染 | 8–12 周 | 24 周 | 软门禁 |
| 4 异形 + 高级效果 | 4–6 周 | 30 周 | — |
| 5 批量导出 | 4–6 周 | 36 周 | — |
| 6 收尾打包 | 4 周 | **40 周** | — |

区间下界 32 周 / 上界 44 周。**这是单人全职、且已有 Rust 基础的估算。若边学边做，乘 1.5。**

---

## 七、数据格式策略

**路线 C 的核心优势就在这里：零迁移。**

### 7.1 读（不变）

```
.cmp (pickle)
  → Python: load_trusted_pickle() + RestrictedUnpickler 白名单
  → Python 模型对象（Document / Layer / TextLayer / ShapedLayer）
  → scene_bridge.py: flatten 成 Rust 可读的 flat 数组
  → Rust: render
```

用户既有文件 100% 可用，不需要转换工具，不需要版本迁移。

### 7.2 写（不变）

Python 侧照旧 `pickle.dump` + `version = 5`。Rust 不参与序列化。

### 7.3 为什么不趁机换格式

有诱惑力，但：

- 换格式 = 所有用户既有文件需要迁移 = 一次高风险发版
- pickle + 白名单在当前威胁模型下已够用（`RestrictedUnpickler` 堵掉了 RCE）
- 换 JSON 会让文件体积涨 3–5 倍（图层里有大量嵌套参数）
- 换自定义二进制格式 = 自己维护一套 schema 版本化，收益只有加载速度，而加载不是瓶颈（实测 `import 业务模型` 679 ms 远大于读文件）

如果要做，作为独立项目（`docs/cmp-format-security-roadmap.md` 已有规划），不要和 Rust 化绑在一起。

---

## 八、测试与验收体系

### 8.1 三层对照

| 层 | 内容 | 判定 |
|---|---|---|
| **像素对照** | 固定 20 个 `.cmp` + 期望 PNG（Python 路径生成），Rust 输出逐像素比 | PSNR > 48 dB（图像）/ > 45 dB（文本） |
| **差分对照** | 同一 `Scene`，双路径渲染，比对 `max_abs_diff` 与不一致像素占比 | 不一致像素 < 0.01% |
| **性能基准** | `criterion`，3 组图 × 4 个层数 × 2 个质量档 | 回归 > 15% 则 CI 报警 |

### 8.2 黄金图集的构建

现有 `tests/` 有 1,067 项测试但不是像素级的（多为逻辑/交互/像素抽样回归）。需要新建：

```
tests/fixtures/rust_parity/
├── 01_solid_layers.cmp        # 纯色块多层，验证基础合成
├── 02_blend_all27.cmp         # 27 种混合模式各一层
├── 03_text_cn.cmp             # 中文文本 + 全部效果
├── 04_text_mixed.cmp          # 中英混排 + emoji
├── 05_shaped_polygon.cmp      # 异形多边形
├── 06_size_match.cmp          # 尺寸匹配 + 内孔
├── 07_group_clip.cmp          # 组裁剪
├── 08_gradient.cmp            # 渐变叠加
├── 09_rotate.cmp              # 旋转 + 非整数缩放
├── 10_large_4k.cmp            # 4000×5000
└── ... 共 20 个
```

每个配 `.expected.png`（Python 路径产出）。这个图集**先于 Rust 代码建立** —— 没有对照基准就开始写 Rust 是没法验收的。

### 8.3 必须新增的测试

| 文件 | 覆盖 |
|---|---|
| `test_rust_render_parity.py` | 20 个黄金图的像素对照 |
| `test_rust_dirty_rect.py` | 脏矩形路径与全量路径输出必须逐像素相等 |
| `test_rust_cache_budget.py` | 字节预算生效、驱逐时释放、100 次预览内存不涨 |
| `test_rust_fallback.py` | `.pyd` 缺失 / 加载失败 / panic 时自动降级 Python，不崩溃 |
| `test_rust_text_both_engines.py` | 双文本引擎切换正确、参数互不污染 |

### 8.4 模糊测试

```
cargo fuzz run fuzz_scene_flatten   # Python 传来的结构体边界
cargo fuzz run fuzz_font_load       # 恶意/损坏字体文件
cargo fuzz run fuzz_shape_path      # 异形路径退化输入（0 面积、自交）
```

---

## 九、风险清单

| 风险 | 概率 | 影响 | 对策 |
|---|---|---|---|
| **文本视觉回归**（栅格化器差异） | **高** | 高 | 双引擎灰度（T1），PSNR 门槛 45 dB，不到就不切 |
| `.pyd` panic 拖崩主进程 | 中 | 高 | `catch_unwind` + 所有 `extern "C"` 边界返回 `Result`；`panic = "abort"` 与 `unwind` 二选一需实测；关键路径加 Python 侧 try/except 兜底 |
| PyO3 ABI 与 Python 版本绑定 | 中 | 中 | 用 `abi3-py38` feature 编译稳定 ABI，一个 .pyd 通吃 3.8+ |
| 混合模式浮点差异累积 | 中 | 中 | 统一用 f32 线性空间计算，与 Python 侧对齐 sRGB↔linear 转换常数 |
| 脏矩形算错 → 残影/漏画 | 中 | 高 | 保留全量路径作对照；`test_rust_dirty_rect.py` 做逐像素相等断言；`requires_full` 规则保守优先 |
| 打包后 .pyd 加载失败 | 中 | 高 | 沿用项目既有「不可用即降级」契约，缺失时全量回 Python，功能不中断 |
| 工期失控（文本阶段） | **高** | 中 | 阶段 3 设 8 周软门禁，超期停在双引擎，不强行推进 |
| 两套渲染代码维护成本 | 高 | 中 | 阶段 2–5 完成后删除 Python 快路径（保留全量路径作对照），不长期双轨 |
| 字体授权/分发 | 低 | 中 | 不内嵌字体，只用系统字体，与现状一致 |

---

## 十、改口条件（什么情况下直接跳路线 A 或放弃 Rust）

**直接跳到路线 A（Rust 原生 GUI 全量重写）的条件，任意一条成立：**

1. **体积成为硬约束**。例如客户要求绿色单文件 < 30 MB，或要嵌进第三方宿主进程。当前 onefile 126 MB，Rust 原生可到 15–30 MB，这是唯一必须换 GUI 才能拿到的收益。
2. **IME 实测通过且 UI 需求大幅简化**。如果未来产品方向砍掉复杂面板（多标签、预设工作台、批量导出向导），剩下的 UI 简单到 Rust GUI 能轻松表达，且中文输入实测无问题 —— 此时路线 A 的成本会从 12–20 个月降到 4–6 个月。
3. **需要跨平台**（macOS / Linux）。QML 跨平台可用，但 PySide6 的 Linux 打包（AppImage/Flatpak）体积与依赖比 Rust 原生麻烦一个量级。

**放弃 Rust、停在 Python 的条件：**

1. 阶段 1 PoC 三条门禁任一未过。
2. 阶段 0 完成后，4000×5000 8 层已能稳定 30 fps 以上，且用户反馈的卡顿场景消失 —— 说明性能问题已解决，Rust 只是锦上添花。
3. 未来 12 个月内产品重心转向功能而非性能。

**唯一确定要规避的做法：跳过阶段 0 直接上 Rust。** 那等于用 8 个月重做一遍阶段 0 用 2 周就能做完的事，而且做完才发现基线已经被阶段 0 拉高了，收益对不上账。

---

## 十一、立即可执行的下一步

如果决定推进，第一周就做这三件事：

1. **建黄金图集**（2–3 天）。20 个 `.cmp` + Python 路径产出的 `.expected.png`。这件事无论如何都要做 —— 即使最后不上 Rust，它也是现有测试体系的缺口（1,067 项测试里没有像素级全链路对照）。

2. **跑阶段 0**（1–2 周）。按第六节表格逐项改，记录新基线。这部分收益与 Rust 无关，独立成立。

3. **做阶段 1 PoC**（2 周）。只实现 `Surface` + 27 种混合模式 + 合成，跑基准。三条门禁过了再谈后面 8 个月的事。

三件事做完约 4 周，成本可控，且无论 Go 还是 No-Go 都有确定的产出。

---

## 附：与既有文档的关系

- `docs/重写可行性分析报告.md`（2026-11-03）：结论是「不建议用 Java 或任何语言重写，留在 Python 改算法」。本文档与之**不矛盾** —— 同样把全量重写排在最后，但补齐了 Rust 路线的完整技术方案、crate 选型、阶段排期与 Go/No-Go 门禁，供决策时对照。
- `docs/优化实施清单.md`：阶段 0 的各项动作在该文档已有详细条目，本文档第六节阶段 0 直接引用，不重复展开。
- `docs/cmp-format-security-roadmap.md`：格式演进独立推进，不与 Rust 化绑定。
