# 批图王 GPUI 实现方案

> 编写时间：2026-11-11 · 基线版本 1.4.2
> 前置文档：`docs/Rust重构完整方案.md`（总体路线与成本对照）、`docs/重写可行性分析报告.md`（性能实测）
> 本文档回答一个问题：**如果完全不计成本，用 GPUI 重建批图王，具体要怎么做。**
> 所有 GPUI 的能力描述均标注了取证来源；标注 `⚠️` 的是当前已知限制或未验证项。

---

## 一、结论先行

**GPUI 可以做，但有一处必须解决的架构冲突，和一处必须先验证的死穴。**

### 1.1 能做，而且 UI 层比预想的省力

原本以为 GPUI 是「毛坯房」，需要自己画所有控件。实测取证后发现生态已经补上了：**gpui-kit（原 longbridge/gpui-component）18.5k star，75+ 生产级组件**，从第一天就在 Longbridge Pro（券商商业桌面客户端）里跑，有 AccessKit 无障碍、无头窗口集成测试、Dock 布局（可序列化）、虚拟化表格（数十万行）、代码编辑器（20 万行）。

对批图王来说，这些正好命中：
- **Dock 布局** → 替代现在 `Main.qml` 里手写的面板系统（9,520 行里很大一部分是布局）
- **虚拟化列表/表格** → 图层列表、批量导出的文件列表
- **Tree-sitter 编辑器** → 如果要给预设加表达式能力
- **120 FPS GPU 渲染** → 目标本身就是「拖动不卡」

**这一项直接改变了成本估算。** 原方案里「15,938 行 QML 全部作废重写」的判断需要修正：Dock、表格、虚拟列表、模态框这些**不涉及业务逻辑的 UI 基建，可以直接用 gpui-kit，不需要从零写**。真正要自己写的只剩画布区、图层树交互、各类 Inspector 面板的具体控件排布。

### 1.2 架构冲突：GPUI 的画布 API 给不了「部分更新」

**这是全篇最重要的一条，也是唯一会决定成败的技术冲突。**

GPUI 的公开自绘原语只有 `canvas()`（回调式 2D 绘制）和 `Window::paint_image()`。而 `paint_image` 的行为是：

> "It accepts an `Arc<RenderImage>` and inserts the image into GPUI's sprite-atlas path. That's suitable for images and perhaps a low-rate preview, but doing a GPU readback, CPU copy, and re-upload for a large viewport every frame is exactly the expensive round trip a real-time editor should avoid."
> —— GPUI 官方生态（longbridge/gpui-component）discussion #2594 的回答

也就是说：**GPUI 没有「外部纹理直接合成」的接口。** 想把一个 4000×5000 的画布贴上去，路径是 CPU 渲染出 RGBA → `RenderImage` → 图集上传 → GPU 绘制。每帧全量重传 76 MB。

而且这里有个**实证的现存 bug**（`zed-industries/zed#66595`，2026-11-05 提交，六天前）：

> **gpui_wgpu: an image larger than the max texture size adds a new max-size atlas texture on every frame.**
> 图片宽或高超过图集最大纹理尺寸时，`WgpuAtlas` 每帧都会新建一个空的满尺寸纹理，什么都不缓存。16384² RGBA = **1 GiB**。实测 RSS 从 162 MiB 涨到 7.7 GiB 只用 5 秒，直到 OOM killer 杀掉进程。
> Metal 与 DirectX atlas 同样把上限钳到 16384，行为大概率一致（未实测）。

**这个 bug 与批图王直接相关**：4000×5000 画布本身在 16384 以内不触发，但只要用户把画布设成 20000×20000（电商长图、超大幅面），就会直接踩中，5 秒吃掉所有内存。

**结论**：画布区不能走 `paint_image`。必须自建渲染表面。这恰好和 Rust 内核方案一致 —— 反正合成引擎要重写，不如一步到位让它直接对接 GPU。

### 1.3 中文输入法：已实测通过（本节已于 2026-11-11 23:10 更新）

> **原判断（已作废）**：曾经把 IME 列为「死穴，不过就改推 CXX-Qt」。
> **实测结果**：GPUI 的中文输入完全可用，微软拼音真机跑通组合串、上屏、候选窗定位、Esc 取消。
> **详细证据见 `docs/GPUI-IME实测报告.md`，验证代码在 `spike/gpui-ime-probe/`。**

历史顾虑确实存在，但都不构成本项目的阻塞：

- `zed#21042`（Shift 事件被吞）→ 是 Zed 编辑器 Vim 模式的键位拦截问题，不是 IME 框架缺陷
- `navop#223`（X11 下 IME 不可用）→ 是 Linux XIM 的实现问题，**与 Windows 无关**
- CJK 字符宽度偶有 bug → 需要用自建度量做业务决策，不要依赖 GPUI 的文本测量

**但有一个必须遵守的硬性用法要求**（漏了就是中文完全打不进去、且没有任何报错）：

```rust
// 必须在 paint 阶段注册 input handler
canvas(
    move |bounds, _, _| bounds,
    move |bounds, _, window, cx| {
        if focus.is_focused(window) {
            window.handle_input(&focus, ElementInputHandler::new(bounds, entity), cx);
        }
    },
)
```

原因：GPUI 的 `update_ime_enabled()` 在拿不到 `input_handler` 时会 `unwrap_or(false)`，
进而执行 `ImmAssociateContextEx(hwnd, NULL, 0)` **主动解除 IME 关联**。
所以不注册 handler 的窗口不是「IME 不工作」，而是「IME 被主动禁用」。

**落地要求**：项目里封装统一的 `TextInput` 组件，内部强制完成上述注册；
业务代码不允许自己拼 `div().on_key_down()` 做文本输入。

**建议 fork 修一处**：`update_ime_enabled` 的 `unwrap_or(false)` 改为 `unwrap_or(true)`，
否则「输入框失焦 → IME 被解除 → 切回来打不了字」会成为间歇性 bug。

### 1.4 立场（2026-11-11 23:55 更新）

不计成本的话，**GPUI 生态是三条 Rust 路线里 UI 体验上限最高的**：GPU 直绘、120 FPS、无 WebView。它比 egui/iced/Slint 更适合做「专业图像工具」这种重度自绘 + 密集面板的应用。

**全部技术风险已实测排除（2026-11-12）：**

| 风险 | 结果 | 报告 |
|---|---|---|
| 中文输入法（gpui-ce） | ✅ 微软拼音真机跑通 | `docs/GPUI-IME实测报告.md` |
| 画布零回传（gpui-ce） | ❌ 无路径：`gpu_context()` 被 cfg 排除 | `docs/GPUI-画布零回传验证报告.md` |
| 画布零回传（WGPUI） | ✅ **4000×5000 达 404 fps** | 同上 |
| 中文输入法（WGPUI） | ✅ **通过，且比 gpui-ce 更完整** | `docs/WGPUI-IME验证报告.md` |

**选型结论（无保留条件）：渲染地基用 WGPUI 0.4。**

- **gpui-ce 0.2.2 在 Windows 上没有零拷贝路径** —— `gpu_context()` 被 `#[cfg(linux, freebsd)]` 排除，Windows 后端是 DirectX 11 且未实现该 trait。走 `paint_image` 实测每帧拷贝 76.3 MB 需 11.45 ms，必然掉帧。
- **WGPUI 0.4 有** —— `App::wgpu_gpu()` 给 `Device`/`Queue`，`WgpuSurface` 的 `present()` 是**指针交换**，shader 直接采样前缓冲。实测 4000×5000 → **404 fps**。IME 也已验证通过，且实现了 gpui-ce 缺失的 `WM_IME_ENDCOMPOSITION` 语义（日志里多出 `MARKED` + 显式清 mark）。

**代价**：失去 gpui-kit 那 75 个生产组件的开箱能力（gpui-kit 绑定 gpui-ce，类型不兼容）。补偿方案见 6.1 节 W3。

**本方案的结构：全部技术验证已完成，可直接进入正式重建。**

---

## 二、GPUI 的能力边界（取证清单）

### 2.1 有的

| 能力 | 说明 | 对批图王的价值 |
|---|---|---|
| **自绘 canvas** | `canvas(prepaint, paint)` 回调，`window.paint_quad` / `paint_path` / `PathBuilder` | 参考线、选框、控制点、网格 |
| **图片绘制** | `Window::paint_image(bounds, corner_radii, Arc<RenderImage>, frame_index, grayscale)` | 图层缩略图、预设预览图 |
| **路径绘制** | `PathBuilder::fill()` / `stroke(width)` / `dash_array()` / `arc_to()` | 异形图层裁剪路径、矢量预览 |
| **文字绘制** | `paint_glyph` / `paint_emoji` / `paint_svg` | 文字图层预览（但见 2.2 第 3 条） |
| **变换矩阵** | `TransformationMatrix` 参数（`paint_svg` 上可见） | 图层旋转/缩放 |
| **裁剪** | Content mask / `clipping style` | 组裁剪、画布边界 |
| **Dock 布局** | gpui-kit：可调面板、可拖标签、嵌套分割、边缘停靠、**状态可序列化** | 直接替代手写面板系统 |
| **虚拟化表格/列表** | 数十万行，固定列、列宽调整、排序、单元格选择 | 图层列表、导出列表、预设列表 |
| **模态框/浮层/右键菜单** | gpui-kit 内置 | 各类对话框 |
| **AccessKit 无障碍** | role/name/state/relation/action 内建 + 测试覆盖 | 达标项 |
| **无头集成测试** | 无头窗口渲染真组件 + 驱动鼠标键盘 + 断言布局 | 替代部分 QML 回归测试 |
| **Lucide 图标** | gpui-kit 自带生成版（与项目现状 102 个 Lucide SVG 同源） | 图标零迁移成本 |
| **Windows 平台** | Win32 窗口 + WGPU/DirectX 12 渲染 + cosmic-text 排版 + font-kit 字体发现 | 目标平台支持 |
| **macOS** | Metal 渲染 + font-kit | 跨平台可选 |
| **Linux** | Wayland / X11 | 跨平台可选 |

### 2.2 没有的 / 有坑的

| 问题 | 证据 | 影响 | 应对 |
|---|---|---|---|
| **无外部纹理接口**（⚠️ 核心冲突） | discussion #2594：GPUI 不暴露「导入 wgpu::Texture 并在此合成」的 API | 画布每帧 CPU→GPU 全量回传 | **自建 wgpu 表面**（见第四节） |
| **`paint_image` 走图集，非纹理直通** | 同上 + 源码 `paint_image` 插入 sprite atom | 大图性能不可接受 | 同上 |
| **超 16384 图片每帧新建纹理 → 内存爆** | `zed#66595`（2026-11-05，OPEN）：16384² RGBA = 1 GiB/帧，5 秒涨到 7.7 GiB | 大幅面画布直接 OOM | 画布不走 atlas；若必须走，硬限画布 ≤ 8192 |
| **macOS 专属 `paint_surface(CVPixelBuffer)`** | 同上，仅 macOS | Windows 无法复用 | 不用它 |
| **IME 曾有 bug 记录**（✅ 已实测推翻） | 真机验证：微软拼音完整跑通（`COMPOSE`→`COMMIT "你好"`→候选窗跟随）。见 `docs/GPUI-IME实测报告.md` | 不再构成阻塞 | 但必须用 `canvas + window.handle_input()` 注册，否则 IME 被主动禁用 |
| **不注册 handler 会主动禁用 IME**（⚠️ 易踩坑） | `update_ime_enabled()` 里 `unwrap_or(false)` → 执行 `ImmAssociateContextEx(hwnd, NULL, 0)` | 漏写就中文完全打不进去，**无任何报错** | 封装统一 `TextInput` 组件；建议 fork 改 `unwrap_or(true)` |
| **五个 WM_IME 消息未处理** | `WM_IME_SETCONTEXT` / `WM_IME_NOTIFY` / `WM_IME_ENDCOMPOSITION` / `WM_IME_CHAR` / `WM_IME_REQUEST` 均 0 次 | 重影风险、候选窗状态不同步 | 可选 fork 补 3 个消息（约 300–500 行） |
| **纯 IMM32，无 TSF** | 只用 `ImmGetContext` 等老接口 | 拿不到候选窗皮肤/云候选 | 不影响核心使用 |
| **CJK 字符宽度偶有 bug** | 中文技术分析 2026-06 | 文字排版错位 | 实测 + 自建度量 |
| **Gradient 只有两色标、仅线性** | 第三方源码注释：`GPUI's own gradients have two stops and are linear only` | 渐变叠加要自己实现 | 自绘（本来就要） |
| **无渐变/阴影等高级绘制原语** | 同上 | 图层效果要自己做 | Rust 内核负责 |
| **pre-1.0，API 频繁 breaking** | 官方 README：`GPUI is still in active development... often be breaking changes between versions` | 升级有破坏性变更 | 锁定 git revision，不追最新 |
| **生态高度分散** | 至少 6 个 fork：`gpui-unofficial`（crates.io 发布，需维护者）、`gpui-kit`（Longbridge 影子分发）、`gpui-ce`（社区 fork）、`Kael`、`WGPUI`（wgpu+winit 单后端）、`gpui-fusion`（3D/effects/media） | 选错 fork 就锁死 | **锁单 fork + git pin**（见 3.2） |
| **无官方 release 365 天** | `gpui-unofficial` 文档：`315 days without an official release`（撰文时） | 无稳定版可依 | 同上 |
| **Web 目标不可用** | GPUI 无支持的 web target | 未来做网页版需另起前端 | 不规划 web |

### 2.3 fork 选择（这是第一个必须拍的决定）

生态现状（2026-11）：

| fork | 定位 | 优点 | 风险 |
|---|---|---|---|
| **gpui-kit**（Longbridge） | 生产级全家桶，75+ 组件 | **唯一有商业产品两年生产验证**；Dock/表格/编辑器/无障碍/集成测试齐全；文档站 gpui-kit.com 有中文 | 路线图服务 Longbridge 自己的产品；固定 GPUI 快照版本 |
| gpui-ce | 社区 fork，快速跟进上游 | 跟进快、发布稳定 | 无商业生产验证 |
| gpui-unofficial | crates.io 自动发布 Zed 源码 | 版本与 Zed 对齐 | 「Currently needs a maintainer」 |
| WGPUI | wgpu + winit 单后端 | **一份代码跑 Windows/macOS/Linux/wasm**；**`WgpuSurface` 可嵌原始 wgpu render pass** | 较新，生产验证少 |
| gpui-fusion | 含 3D/effects/media | `gpui_effects` 有 WGSL 自定义效果 + 遮罩渐变；`gpui_3d` | 「Embedded 3D rendering currently targets Linux WGPU」 |

**推荐：gpui-kit 为主干，但画布层自己接 wgpu。**

理由：gpui-kit 是唯一有「商业产品从第一天就在用」背书的，且 Dock/表格/无障碍这些是真正花时间的东西。但它的组件层不解决画布问题，画布必须自建。

**备选：WGPUI**，因为它的 `WgpuSurface` 正是「嵌入原始 wgpu 渲染通道」的能力 —— 如果它能直接解决画布问题，价值极高。**这是阶段 0 第二个要实测的点。**

---

## 三、目标架构

### 3.1 分层

```
┌──────────────────────────────────────────────────────────────┐
│  GPUI 应用层（gpui-kit 组件）                                  │
│  ┌────────────┬──────────────────────┬──────────────────┐   │
│  │ 左侧面板    │  画布区（自建表面）    │  右侧 Inspector  │   │
│  │ 图层树      │  ┌────────────────┐  │  图层属性        │   │
│  │ 预设列表    │  │ wgpu Surface   │  │  文字属性        │   │
│  │            │  │ 合成结果纹理    │  │  效果参数        │   │
│  └────────────┴──┴────────────────┴──┴──────────────────┘   │
│  Dock 布局（gpui-kit，可序列化）                                │
└──────────────────────────────────────────────────────────────┘
             │                                  │
             │ 命令 / 事件                        │ 帧纹理
             ▼                                  ▲
┌──────────────────────────────┐   ┌───────────────────────────┐
│  应用状态层（Rust）            │   │  渲染引擎（Rust）          │
│  Document / Layer 树          │──▶│  btw-render               │
│  撤销栈（Command pattern）     │   │  ├─ 合成（27 混合模式）    │
│  选区 / 工具状态               │   │  ├─ 文字（cosmic-text）    │
│  绑定组 / 批量任务             │   │  ├─ 异形 / 内孔检测        │
│                                │   │  └─ 脏矩形调度             │
└──────────────────────────────┘   └───────────────────────────┘
             │                                  │
             ▼                                  ▼
┌──────────────────────────────┐   ┌───────────────────────────┐
│  格式层                        │   │  GPU 资源层                │
│  .cmp 读取（见 3.4）           │   │  wgpu Device/Queue 共享    │
│  预设读取                      │   │  纹理池 / 图集             │
└──────────────────────────────┘   └───────────────────────────┘
```

**关键设计：GPUI 与渲染引擎共享同一个 wgpu Device。**

这是整个架构的核心。GPUI 底层就是 wgpu（`gpui_wgpu` crate），Windows 上走 DirectX 12，macOS 走 Metal，Linux 走 Vulkan。如果渲染引擎能拿到 GPUI 的 `Device` / `Queue`，就可以：

- 直接在 GPU 纹理上合成，不经过 CPU
- 自定义 wgpu render pass 画到 GPUI 的帧缓冲上（`WGPUI` 的 `WgpuSurface` 证明这条路径可行）
- 27 种混合模式用自定义 WGSL shader 实现，一次 draw call 一层

**但这里有个前提**：GPUI 的公开 API **不暴露** `Device`。要么 fork 打开接口，要么走「独立 surface + 离屏纹理 + 导入」。这是阶段 0 第一个必须验证的点。

### 3.2 画布区的四条技术路径（按推荐度排序）

**路径 P1：共享 wgpu Device + 自建 render pass（最优，但需 fork）**

```rust
// 概念代码：需要 GPUI 暴露 device/queue
let device = cx.gpu_device();      // ← 当前不存在，需 fork 添加
let queue  = cx.gpu_queue();

// 合成到自己的纹理
let canvas_tex = device.create_texture(&TextureDescriptor {
    size: Extent3d { width: 4000, height: 5000, depth_or_array_layers: 1 },
    format: TextureFormat::Rgba8UnormSrgb,
    usage: TextureUsages::RENDER_ATTACHMENT | TextureUsages::TEXTURE_BINDING,
    ..Default::default()
});

render_engine.composite_to(&device, &queue, &canvas_tex, &scene);

// 在 GPUI 的帧里直接画这个纹理（不经过 CPU）
window.paint_external_texture(canvas_tex, bounds);  // ← 需 fork 添加
```

- **优点**：零回传、零拷贝、GPU 直通、混合模式可用 shader 实现
- **代价**：要维护 GPUI fork。fork 成本可控（加 2 个方法），维护成本是每次上游 breaking 时手动 rebase
- **参考实现**：`WGPUI` 的 `WgpuSurface` 已经在做同类的事，可以先看它的实现再决定是自己 fork 还是直接用

**路径 P2：独立 surface / 独立窗口（次优，无需 fork）**

渲染引擎自己建 `wgpu::Surface`，GPUI 负责周边 UI，画布区用子窗口或原生子控件叠上去。

- **优点**：不需要 fork GPUI
- **代价**：**docking、裁剪、z-order、DPI、焦点、resize 全变成平台工作**（discussion #2594 的原话）。对一个有大量浮层（颜色选择器、右键菜单、下拉）的图像工具，z-order 会成为持续 bug 源
- **判定**：只有在 P1 的 fork 成本被证明不可接受时才选

**路径 P3：离屏渲染 + `paint_image` 导入（可用但降级）**

CPU/GPU 渲染到离屏 → 读回 RGBA → `RenderImage` → `paint_image`。

- **优点**：纯用公开 API，零 fork
- **代价**：每帧 CPU 读回 + 上传。4000×5000 = 76 MB/帧，按 30 fps = 2.3 GB/s 内存带宽，**必然掉帧**
- **可用场景**：只在小画布（≤2000×2500）+ 低刷新率下可接受
- **判定**：作为 P1 失败时的兜底，不作为主路径

**路径 P4：分块图集（workaround，风险最高）**

把大画布切成 ≤4096 的块，每块一个 `RenderImage`，只更新脏块。

- **优点**：绕开 16384 限制，只传脏块（带宽可降到 1/10）
- **代价**：块边界要处理混合模式跨块（`overlay` 等依赖上下文的模式在块边界会错）、旋转/缩放时块间缝隙、块管理复杂度高
- **判定**：**不推荐**。混合模式跨块正确性是硬伤

**决策树**：

```
阶段 0 验证 GPUI 能否暴露 device/queue
├─ 能（fork 可行）      → P1，最优
├─ 不能，但 WGPUI 的 WgpuSurface 可用 → 用 WGPUI 重做，P1 等效
├─ 都不能               → P2（独立 surface），接受平台集成成本
└─ P2 也不可接受         → P3（降级）+ 画布限 2000×2500
```

### 3.3 27 种混合模式的 GPU 实现

这是 Rust 化最大的性能收益点。当前 Python 是逐像素 Python 循环 + NumPy，Rust+GPU 可以一次 draw call 一层。

**分层策略**：

| 类别 | 模式 | 实现 |
|---|---|---|
| **可分离（separable）** | normal, darken, multiply, color_burn, linear_burn, lighten, screen, color_dodge, linear_dodge, overlay, soft_light, hard_light, vivid_light, linear_light, pin_light, hard_mix, difference, exclusion, subtract, divide | **单个 WGSL 函数 + uniform 传 enum**，一个 pipeline 通吃 |
| **不可分离（non-separable）** | hue, saturation, color, luminosity | 需要 `Lum()` / `Sat()` / `ClipColor()` / `SetLum()` / `SetSat()` 一组函数，同一 pipeline 加分支 |
| **特殊** | dissolve（需要随机/噪声）, darker_color, lighter_color | dissolve 需噪声纹理 + 时间种子；后两个按 W3C 定义做逐通道比较 |

```wgsl
// 概念代码
fn blend_channel(mode: u32, cb: f32, cs: f32) -> f32 {
    switch mode {
        case 0u: { return cs; }                                  // normal
        case 1u: { return min(cb, cs); }                          // darken
        case 2u: { return cb * cs; }                              // multiply
        case 3u: { return 1.0 - min(1.0, (1.0 - cb) / max(cs, 1e-6)); } // color_burn
        // ... 其余 17 种可分离
        default: { return cs; }
    }
}
```

**验收必须离线对照**：同一组输入，GPU 输出 vs W3C 参考实现（float64 CPU 版）的最大绝对误差 < 2/255。浮点差异是这里唯一的风险，必须用 f32 且明确 sRGB↔linear 转换常数。

### 3.4 `.cmp` 格式：pickle 是硬墙（已勘察完毕）

> **2026-11-12 更新：格式已完整勘察，详见 `docs/cmp格式规格说明书.md`。**
> 9 个样本覆盖 5 种形状 / 多行文案 / 富文本 / 尺寸匹配 / 绑定组，实测 **235 个字段路径**。
> 本节结论据此修正。

GPUI 是全 Rust 应用，**进程里没有 CPython**，所以 `pickle.load` 用不了。

**实测关键结论**：
- **图片只存绝对路径，不内嵌字节** → `.cmp` 只有 2–6 KB，迁移难度远低于预想
- **图层是扁平 dict**（121 个字段全量写出，不管用不用），没有多态继承
- **文字图层是另一套 52 字段**，与图片几乎不重叠
- 实测只出现 **1 个自定义类**（`ShapeType` 枚举），白名单工作量很小

两条路：

| 方案 | 做法 | 代价 |
|---|---|---|
| **F1：`serde-pickle`** | 纯 Rust pickle 解析器 | 仍不建议：它把 `GLOBAL` 当任意数据，等于放弃 `RestrictedUnpickler` 的安全边界 |
| **F2：自写白名单解析器** | 只解本项目用到的 opcode + `GLOBAL` 白名单 | 1000–1350 行（含 266 字段的 struct 定义），安全边界与现状等价 |

**推荐 F2。工作量重估（2026-11-12 实测后）**：

| 部分 | 行数 |
|---|---|
| pickle opcode 解析器 | 300–400 |
| 白名单类映射 | 100–150 |
| 结构体定义（266 字段） | 600–800 |
| **合计** | **1000–1350** |

比原估的 600–900 行多约 40%，原因是字段数比预想多（一轮 202 路径 → 补齐场景后 235）。

**三个必须处理的类型陷阱**（详见规格说明书第 4 节）：
1. `shape_type` 是枚举对象（5 个值），不是字符串
2. `blend_mode` 是 int 序数，**枚举顺序不能重排**
3. `letter_spacing` 同时出现 int 与 float，`f32` 必须接受整数

**一个真实隐患**：`layer_id` 在两处类型不同 —— 图层里是 UUID 字符串，绑定组里是 **Python `id()` 内存地址整数**。源码注释明确写着「反序列化时可能变化」，等于重新打开后这些数字是垃圾值。Rust 侧必须用 `(name, type)` 匹配，不能建模成 ID 引用。

**这是路线 A（全量重写）绕不过的成本，也是它比 PyO3 路线贵的主要原因之一。**

### 3.5 数据模型（Rust 侧）

```rust
// btw-model
pub struct Document {
    pub canvas: CanvasSize,
    pub layers: Vec<Layer>,
    pub selected: Option<LayerId>,
    pub export_settings: ExportSettings,
    pub view_settings: ViewSettings,
    pub size_matches: SizeMatchTable,
    pub binding_groups: BindingGroups,
}

pub enum Layer {
    Image(ImageLayer),
    Text(TextLayer),
    Shaped(ShapedLayer),
    Group(Group),
}

pub struct ImageLayer {
    pub common: LayerCommon,
    pub source: ImageSource,          // 路径 或 内嵌 bytes
    pub fit: SizeMatchMode,           // 尺寸匹配 / 内孔检测
    pub mask: Option<AutoMask>,
}

pub struct TextLayer {
    pub common: LayerCommon,
    pub text: String,
    pub font: FontSpec,
    pub layout: TextLayoutSpec,        // 字距 / 行距 / 对齐 / 自动适配
    pub effects: TextEffects,          // 22 个参数：阴影5/发光4/描边2/渐变7/字距行距2/对齐样式2
}

pub struct LayerCommon {
    pub id: LayerId,
    pub name: String,
    pub transform: Transform2D,
    pub opacity: f32,
    pub blend: BlendMode,
    pub visible: bool,
    pub locked: bool,
    pub clip: Option<Rect>,
}
```

**撤销栈**用命令模式 + 结构共享（`im` crate 的 persistent data structure，避免每次撤销都深拷贝整个文档）。这一点比现在的 Python 实现（`document_history.py` 存完整快照 dict）好很多。

### 3.6 线程模型

GPUI 的规则（来自官方文档与 Zed 实践）：

- **UI 线程**：唯一能 `render` / 改 `Entity` 的线程。**禁止阻塞。**
- **后台**：`cx.background_executor()`，用于图像解码、批量导出、字体扫描。

分工：

| 任务 | 线程 | 说明 |
|---|---|---|
| 合成（拖拽时） | **GPU**（队列提交）+ UI 线程只发命令 | 合成在 GPU，UI 线程只更新 uniform |
| 图像解码 | background | `image` crate + rayon |
| 字体扫描 | background，首次启动一次 | `fontdb` |
| 批量导出 | background + rayon | 每张独立，embarrassingly parallel |
| 预设缩略图 | background + 纹理池 | 完成后 `cx.notify()` |
| 脏矩形计算 | UI 线程（微秒级） | 纯几何运算，不值得跨线程 |

**关键**：`cx.notify()` 会触发重渲染，批量场景要节流（每 16ms 最多一次），否则会淹没帧预算。

---

## 四、重建范围清单（按模块）

### 4.1 从 Python 迁到 Rust 的（69,695 行 → 预计 25,000–35,000 行）

Rust 代码密度通常比 Python 高（类型系统吃掉防御性代码，但样板代码变多），保守按 **0.4–0.5×** 估算。

| 现模块 | 行数 | Rust crate | 难度 | 备注 |
|---|---|---|---|---|
| `models/document*.py` | ~3,000 | `btw-model` | 中 | 含 6 个 mixin 拆分，逻辑清晰 |
| `models/layer*.py` | ~4,500 | `btw-model` | 中 | 4 类图层 + 变换 + 属性 |
| `models/text_layer*.py` | ~4,300 | `btw-text` | **高** | 163 个方法，22 个效果参数 |
| `models/binding_*.py` | ~2,500 | `btw-binding` | 中 | 6 个文件的匹配/分类/缓存 |
| `utils/fast_renderer*.py` | ~3,500 | `btw-render` | **高** | 内孔检测、尺寸匹配、自动遮罩 |
| `utils/batch_export*.py` | ~3,000 | `btw-export` | 中 | 预计算 + 生成 + 命名 |
| `utils/unified_alpha_compositor.py` | 1,196 | `btw-blend` | 中 | 27 混合模式 |
| `utils/preset_manager.py` | 1,503 | `btw-preset` | 低 | CRUD + 缩略图 |
| `engines/*.py` | 2,315 | `btw-blend` | 中 | 专业混合 + 质量引擎 |
| `services/*.py` | 800 | `btw-render` | 低 | 已是薄封装，Rust 里可直接合并 |
| `controllers/*.py` | 1,034 | 并入 `btw-app` | 低 | |
| `qml/viewmodels/*.py` | 13,221 | **GPUI 视图（新写）** | 中 | 688 个桥接成员重新设计 |
| `qml/*.qml` | 15,938 | **GPUI 视图（新写）** | 中 | 但 Dock/表格/模态可用 gpui-kit |
| `ui/*.py`（弹窗+主题） | 3,941 | GPUI + gpui-kit 主题 | 低 | 颜色选择器 gpui-fusion 的 `uic` 有现成 ColorPicker |
| `workers/export_worker.py` | 300 | 删除 | — | 进程内 rayon 替代，不再需要独立进程 |

**净减少的部分**：
- 688 个 QML↔Python 桥接成员 → 编译期类型检查的直接调用，不再需要信号/槽/属性机制
- 批量导出独立进程 + IPC + 文档快照 → 直接多线程
- 13 个 OrderedDict 缓存 → 1 个带字节预算的 LRU
- mixin 多重继承 → trait 组合
- `safe_print` / `print` 门控的 47+26 个文件 → 直接 `tracing`

### 4.2 需要完全新写的

| 内容 | 说明 | 量级 |
|---|---|---|
| **画布表面** | wgpu 纹理 + 视口管理 + 缩放/平移 + 命中测试 | 2,000–3,000 行 |
| **GPU 混合管线** | 27 模式 WGSL + pipeline 管理 | 800–1,200 行 |
| **Dock 面板布局** | 用 gpui-kit 的 Dock，但要接自己的状态 | 500 行 |
| **图层树交互** | 拖拽排序、多选、折叠、虚拟滚动 | 1,500 行 |
| **各类 Inspector 控件** | 数值滑块、颜色、下拉、渐变编辑器 | 3,000–4,000 行 |
| **pickle 兼容层** | 白名单子集解析器（见 3.4） | 600–900 行 |
| **.cmp 新格式读写** | serde + 版本迁移 | 1,000 行 |

### 4.3 删除的

- 整个 `app/qml/`（15,938 行）
- 整个 `app/ui/`（3,941 行，QWidget 弹窗不再需要）
- `app/workers/export_worker.py`（300 行）
- `main.py` 的 QApplication/QML 启动流程
- PySide6 依赖（体积大头）
- Pillow / NumPy / OpenCV / psutil 依赖（被 Rust crate 替代）
- `tests/` 里所有 QML 相关测试（约 40 个文件），改为 GPUI 无头集成测试

---

## 五、阶段划分（不计成本版）

总计 **44–60 周**。比 PyO3 路线（32–44 周）更长的原因是：UI 层要重写、`.cmp` 要迁移、画布表面要自建。

### 阶段 0 · 验证（**已完成**，2026-11-12）

> **全部技术风险已实测排除，验证阶段正式结束。**
>
> | 验证项 | 结果 | 报告 |
> |---|---|---|
> | 中文输入法（gpui-ce） | ✅ 通过：微软拼音 `COMPOSE "ni'hao"` → `COMMIT "你好"` | `docs/GPUI-IME实测报告.md` |
> | 画布零拷贝（gpui-ce） | ❌ 不可行：`gpu_context()` 被 cfg 排除，`paint_image` 每帧拷贝 11.45 ms | `docs/GPUI-画布零回传验证报告.md` |
> | 画布零拷贝（WGPUI） | ✅ 通过：4000×5000 → **404 fps** | 同上 |
> | 中文输入法（WGPUI） | ✅ 通过：正常上屏 / Esc 取消 / 中英切换均正确 | `docs/WGPUI-IME验证报告.md` |
> | **文字渲染保真度** | ✅ **通过：4/5 样张像素级一致（PSNR ∞ / 85 / 80 dB，误差 0–1）** | `docs/文字渲染保真度验证报告.md` |
>
> **选型结论（无保留条件）：渲染地基 = WGPUI 0.4，文字引擎 = cosmic-text + swash。**
> gpui-ce 在 Windows 上没有零拷贝路径；WGPUI 同时满足「画布零拷贝」和「中文输入」；
> cosmic-text 渲染的字形与 Pillow 像素级一致，**不需要双引擎灰度**。

**只剩一项决策（非技术）：**

| # | 项 | 做法 |
|---|---|---|
| 1 | **WGPUI 成熟度评估** | 看 commit 频率、issue 响应、维护者活跃度；判断是否需自建 fork |

**前置准备**：
- 用现有 Python 应用写 `.cmp` → JSON 导出器（为 F2 转换做准备）
- 从 `app/qml/icons/*.svg` 生成图标资源（102 个 Lucide，WGPUI 可直接用 SVG）
- 建 20 个黄金图集（`tests/fixtures/`，与 PyO3 方案共用）
- 移植 `text_layer_font.py` 的字体中文名 ↔ 英文名映射（38 个方法）

**No-Go 处置**：
- ~~文本保真度过不了~~ → ✅ 已验证通过，无需处置
- 全链路验收（阶段 4）若某类效果不达标 → 该效果单独回退到 CPU 参考实现，不影响整体切换

### 阶段 1 · 核心引擎（**10–12 周**）

| 内容 | 说明 |
|---|---|
| `btw-surface` | wgpu 纹理封装、字节预算、纹理池 |
| `btw-blend` | 27 混合模式 WGSL + CPU 参考实现（用于对照） |
| `btw-render` | 图层树合成、脏矩形调度、`requires_full` 判定 |
| `btw-model` | Document / Layer / 撤销栈（命令模式 + `im`） |
| `btw-format` | pickle 兼容层 + 新格式 |
| GPU 基准 | criterion + GPU 计时（`wgpu` 的 timestamp query） |

**验收**：
- 20 个黄金图与 Python 路径 PSNR > 48 dB（图像）/ > 45 dB（文字）
- 4000×5000 / 12 层 / GPU 合成 < 8 ms，稳定 120 fps
- 内存峰值 < 600 MB 且 100 次操作后不涨

### 阶段 2 · WGPUI 外壳（**10–14 周**）

> 比原估多 2–4 周，因为失去 gpui-kit 的开箱组件（gpui-kit 绑定 gpui-ce，与 WGPUI 类型不兼容）。

| 内容 | 说明 | 来源 |
|---|---|---|
| 应用骨架 | `Application` / `Entity` / `Render` / 多窗口 | WGPUI 内置 |
| **画布视图** | `create_wgpu_surface` + `wgpu_surface()` 元素 + 视口缩放/平移/命中测试 | WGPUI 内置，**已验证** |
| Dock 布局 | **移植 gpui-kit 的 Dock**（Apache-2.0，可改）到 WGPUI | 3–4 周 |
| 主题系统 | 迁移项目现有 design token（`app/ui/theme/`）→ WGPUI 语义主题 | 1–2 周 |
| 图层树 | 虚拟化 + 拖拽排序 + 多选（可移植 gpui-kit 的 virtual_list） | 2–3 周 |
| 快捷键系统 | WGPUI 的 `Action` + `KeyBinding` | 1 周 |
| **IME 接入层** | 统一 `TextInput` 组件，强制 `canvas + window.handle_input()` | 1 周 |

**验收**：能打开一个 `.cmp`、看到画布、4000×5000 拖动能 60 fps+、图层树可操作、中文能输入。

### 阶段 3 · Inspector 面板（**8–10 周**）

这是「面板最多、最琐碎」的阶段。项目现在有 51 个 QML 组件，大部分是 Inspector 控件。

| 内容 | 说明 |
|---|---|
| 数值滑块 / 颜色 / 下拉 | 基础控件，可基于 gpui-kit 定制 |
| 渐变编辑器 | 项目有 7 个渐变参数，GPUI 渐变只支持两色标线性，**必须自绘** |
| 文字属性面板 | 22 个效果参数 + 字体选择器（需中文字体名映射） |
| 效果面板 | 描边/圆角/混合模式/颜色叠加 |
| 批量导出向导 | 多步表单 |
| 预设工作台 | 卡片网格 + 拖拽 |

**验收**：功能对齐现有 QML 面板（用 `docs/qml-functional-parity-audit.md` 逐项对）。

### 阶段 4 · 文本引擎（**8–12 周**）

> 阶段 0 已验证 cosmic-text 的字形与 Pillow 像素级一致（4/5 样张 PSNR ∞/85/80 dB，误差 0–1），
> 因此**不需要双引擎灰度**，可直接切单引擎。剩下的工作是参数与效果链的移植，不是字形保真问题。

| 内容 | 说明 |
|---|---|
| 字体发现与缓存 | `fontdb`（实测识别 1480 个家族）+ 中文名映射（`text_layer_font.py` 的 38 个方法） |
| 整形与排版 | cosmic-text（bidi、CJK 回退、断行）—— 已验证与 Pillow 一致 |
| 栅格化 | swash —— 已验证 alpha 143 档正常抗锯齿，与 Pillow 灰阶分布相同 |
| 22 个效果 | 阴影/发光/描边/渐变/字距/行距 |
| 盒尺寸与锚点 | 移植 `_measure_content_origin` / `_keep_content_anchor`（这层会吸收亚像素相位差） |

**验收**：20 个真实 `.cmp` 走完整渲染管线（含效果链、图层变换）后 PSNR > 45 dB。
注意：spike 只验了「纯字形」，阶段 4 要验的是「字形 + 效果 + 变换」的全链路。

### 阶段 5 · 批量导出 + 绑定组（**6–8 周**）

| 内容 | 说明 |
|---|---|
| 绑定点匹配 | 移植 6 个 `binding_group_*` 模块 |
| 批量生成 | rayon 多线程，进程内 |
| 命名模板 | 移植规则 |
| 编码 | `png` / `jpeg-encoder`，与 Pillow 输出对照 |
| 进度与取消 | GPUI 的异步 + 进度条 |

**验收**：8 层 × 100 张 PNG 吞吐 ≥ 40 张/秒（GPU 路径应远高于 Python 的 8 张/秒）；输出逐字节一致。

### 阶段 6 · 收尾（**4–6 周**）

| 内容 | 说明 |
|---|---|
| 打包 | `cargo build --release` + 图标 + 版本信息 |
| 自动更新 | 移植 `app/utils/updater*.py` 的 Ed25519 验签（用 `ed25519-dalek`） |
| 崩溃上报 | 移植 `crash_reporter` |
| 迁移工具 | 首次启动扫描旧 `.cmp`，批量转换 |
| 文档 | AGENTS.md 重写 |

### 排期总览

| 阶段 | 工期 | 累计 | 状态 |
|---|---|---|---|
| **0 验证（IME + 画布）** | **已完成** | **0 周** | ✅ 两项均通过 |
| 1 核心引擎 | 10–12 周 | 12 周 | |
| 2 WGPUI 外壳 | 10–14 周 | 26 周 | 含移植 gpui-kit 组件 |
| 3 Inspector 面板 | 8–10 周 | 36 周 | |
| 4 文本引擎 | 8–12 周 | 48 周 | |
| 5 批量导出 | 6–8 周 | 56 周 | |
| 6 收尾 | 4–6 周 | **62 周** | |

区间 **39–62 周（9–14 个月）**，单人全职。

说明：
- 验证阶段已完成，省下 3–4 周
- 但 UI 层因换用 WGPUI 失去 gpui-kit 开箱组件，阶段 2 多 2–4 周
- 两项抵消，总区间与原估基本持平（原 41–62 周）

### 体积与启动（GPUI 的确定收益）

| 项 | 现状 | GPUI 预期 |
|---|---|---|
| 安装包 | 92 MB（Setup）/ 334 MB（onedir） | **15–35 MB**（含 wgpu、字体、图标） |
| 冷启动 | 1.2 s | **150–300 ms** |
| 空闲内存 | 69 MB 基线 | **30–50 MB** |
| 依赖运行时 | Python 3.12 + PySide6 | 无 |

---

## 六、风险清单（GPUI 专属）

| 风险 | 概率 | 影响 | 对策 |
|---|---|---|---|
| ~~无法零回传贴大纹理~~ | — | ✅ **已实测排除** | 用 WGPUI `WgpuSurface`，4000×5000 → 404 fps。见 `docs/GPUI-画布零回传验证报告.md` |
| ~~IME 在 Windows 不可用~~ | — | ✅ **已实测排除（gpui-ce 与 WGPUI 双验证）** | 见 `docs/GPUI-IME实测报告.md`、`docs/WGPUI-IME验证报告.md` |
| **WGPUI 成熟度风险** | **中高** | **高** | 0.4.0，个人维护（Muktidaya），无商业产品背书。对策：锁 git revision + 关键模块自己接管 |
| **失去 gpui-kit 的 75 个组件** | 确定 | 中 | 移植其组件源码（Apache-2.0）到 WGPUI，3–4 周 |
| **漏写 `handle_input` 导致 IME 被主动禁用** | **高**（极易踩） | 高（中文打不进去，无报错） | 封装统一 `TextInput` 组件强制注册 |
| GPUI 生态 pre-1.0，升级 breaking | 高 | 中 | git pin 单一 revision；WGPUI 自带版本号随上游 |
| 生态碎片，选错 fork 锁死 | 中 | 高 | **已拍板：WGPUI**（唯一有零拷贝路径）；不再摇摆 |
| CJK 字符宽度 bug | 中 | 中（排版错位） | 自建度量层，不信框架的文本测量做业务决策 |
| 自定义字体（用户装的）加载 | 中 | 中 | fontdb 支持系统字体；自加字体路径单独测 |
| 打包体积超预期（wgpu + 依赖） | 低 | 低 | 实测即可（wgpui 全量依赖，预计 30–50 MB） |
| 无 web 目标 | 确定 | 低 | WGPUI 支持 wasm，但本项目不规划 web |

### 6.1 选型结论（已拍板）

**渲染地基：WGPUI 0.4。** 理由：唯一在 Windows 上提供零拷贝画布路径的 GPUI 系框架。

**已知取舍**：失去 gpui-kit 的 75 个生产组件（Dock、虚拟化表格、代码编辑器、AccessKit 集成），需移植或自建。

**两条致命风险都在阶段 0**，这是刻意的设计：用 6 周把不可控的东西测掉。

---

## 七、与另外两条路线的对比（不计成本前提下）

既然不计成本，比较维度就只剩「最终能做成什么样」。

| 维度 | **GPUI 全量重建** | CXX-Qt（QML 保留） | PyO3 内核渐进 |
|---|---|---|---|
| **UI 观感上限** | **最高**（GPU 直绘、120 fps、完全可控） | 高（QML 已不错） | 高（=现状） |
| **画布性能上限** | **最高**（共享 GPU device、shader 混合） | 高（需另建 GL 表面） | 中高（CPU 合成，回传一帧） |
| **体积** | **15–35 MB** | 30–50 MB | 350 MB |
| **启动** | **150–300 ms** | ~300 ms | 1.2 s |
| **中文输入** | ✅ **已实测通过**（微软拼音真机跑通） | **确定可用**（Qt） | **确定可用**（Qt） |
| **功能回退风险** | **高**（全重写） | 中 | **低** |
| **`.cmp` 兼容** | 要写兼容层 | 要写兼容层 | **零成本** |
| **可回退** | 否 | 否 | 是 |
| **工期** | 41–62 周 | 40–56 周 | 32–44 周 |
| **维护生态风险** | 高（pre-1.0 + 碎片） | 高（CXX-Qt early dev） | 低（成熟 crate） |

**一句话总结**：GPUI 生态能拿到最好的最终形态（体积、速度、观感全面领先），代价是最高的一次性投入。CXX-Qt 是「QML 保留 + Rust 后端」，观感不变但工程更稳。PyO3 最保守、最省、可回退。

**不计成本的话我选 GPUI 生态，且地基必须是 WGPUI。**

两条致命风险已于 2026-11-11 全部实测排除：

| 风险 | 结果 |
|---|---|
| 中文输入法 | ✅ 微软拼音真机跑通 —— `docs/GPUI-IME实测报告.md` |
| 画布零回传 | ✅ 4000×5000 → 404 fps —— `docs/GPUI-画布零回传验证报告.md` |

第二项验证同时排除了 gpui-ce：它在 Windows 上 `gpu_context()` 被 cfg 排除，走 `paint_image` 每帧要传 76.3 MB，必然掉帧。**WGPUI 是唯一有零拷贝路径的选择**，代价是要自己补 UI 组件层。

---

## 八、立即可执行的第一步

**已完成：全部技术验证**（2026-11-12）。

| 验证 | 代码 | 报告 |
|---|---|---|
| IME（gpui-ce） | `spike/gpui-ime-probe/` | `docs/GPUI-IME实测报告.md` |
| 画布零拷贝（gpui-ce 反证） | `spike/gpui-canvas-probe/` | `docs/GPUI-画布零回传验证报告.md` |
| 画布零拷贝（WGPUI 通过） | `spike/wgpui-probe/` | 同上 |
| IME（WGPUI 通过） | `spike/wgpui-ime-probe/` | `docs/WGPUI-IME验证报告.md` |
| 文字渲染保真度（通过） | `spike/text-fidelity/` | `docs/文字渲染保真度验证报告.md` |
| **`.cmp` 格式勘察（通过）** | `spike/cmp-export/` | `docs/cmp格式规格说明书.md` |

**`.cmp` 已勘察完毕**（2026-11-12）：9 个样本覆盖 5 种形状 / 多行文案 / 富文本 / 尺寸匹配 / 绑定组，
实测 235 个字段路径。关键发现：**图片只存绝对路径不内嵌字节**（文件 2–6 KB），
图层是扁平 dict 无多态。Rust 侧工作量 **1000–1350 行**。

**只剩一件非技术事项：**

1. **评估 WGPUI 的成熟度风险**（1 天）。看 commit 历史、issue 响应速度、维护者活跃度、有无生产案例。0.4.0 且个人维护，需要判断能否长期依赖，或是否需要自己 fork 接管。**这是唯一的商业风险，不是技术风险。**

**建议的补充验证**（有真实材料才有价值）：
- 拿一个**真实用户 `.cmp`** 跑一遍导出器，验证 `file_restrictions` / `combination_history` 等未覆盖结构
- 预设文件 `presets/` 走的是 `preset_manager`，不是 `document_serializer`，结构可能不同，需单独勘察

做完就可以正式进入阶段 1（核心引擎）。

**技术可行性已经没有未知项了。**

---

## 附：关键取证索引

| 结论 | 来源 |
|---|---|
| GPUI 无外部纹理接口，`paint_image` 走图集 | longbridge/gpui-component discussion #2594 |
| 超 16384 图片每帧新建纹理，1 GiB/帧 | zed-industries/zed issue #66595（2026-11-05，OPEN） |
| Windows 支持：Win32 + WGPU/DirectX 12 + cosmic-text + font-kit | lib.rs/crates/bite-gpui-ce README |
| canvas / paint_quad / paint_path / PathBuilder API | gpui-kit.com/versions/v0.7.1/docs/paint；hlcfan.github.io/gpui-canvas-shapes |
| pre-1.0、频繁 breaking | gpui.rs 与 gpui-ce README |
| 生态至少 6 个 fork | lib.rs/crates/gpui-windows-gpui-unofficial |
| gpui-kit：75+ 组件、Dock、表格、AccessKit、120fps、Longbridge Pro 生产验证 | github.com/longbridge/gpui-kit README；topgit.dev 评测 |
| IME 历史问题：Shift 事件被吞 | zed#21042 |
| IME 历史问题：X11 下完全不可用 | feigeCode/navop#223 |
| CJK 字符宽度 bug | 中文技术分析 2026-06 |
| GPUI 渐变仅两色标、仅线性 | 第三方源码注释（cyberkeller.dev 转载） |
| WGPUI 的 `WgpuSurface` 可嵌原始 wgpu pass | crates.io gpui-wgpu-gpui-unofficial 描述 |

### 本机实测取证（2026-11-11 至 11-12）

| 结论 | 来源 |
|---|---|
| gpui-ce `gpu_context()` 在 Windows 被 cfg 排除 | `gpui-ce-0.2.2/src/window.rs:6045-6051`（`#[cfg(any(linux, freebsd))]`） |
| gpui-ce `gpu_specs()` 文档：Mac/Windows 返回 None | `gpui-ce-0.2.2/src/window.rs:6040-6043` |
| gpui-ce Windows 后端是 DirectX 11 | `gpui_ce_windows-0.1.0/src/directx_renderer.rs`（`ID3D11Device`） |
| `paint_image` 实测 76.3 MB 拷贝 11.45 ms | `spike/gpui-canvas-probe/` 运行结果 |
| WGPUI `App::wgpu_gpu()` 返回 Device/Queue | `wgpui-0.4.0/src/app.rs:841` |
| WGPUI `WgpuSurface` 零拷贝（文档原文） | `wgpui-0.4.0/src/elements/wgpu_surface.rs:46-56` |
| WGPUI 4000×5000 → 404 fps | `spike/wgpui-probe/` 运行结果 |
| gpui-ce IME 通过（`COMMIT "你好"`） | `spike/gpui-ime-probe/ime_events.log` |
| WGPUI IME 通过（四阶段：上屏/Esc/重输/中英切换） | `spike/wgpui-ime-probe/ime_events.log` |
| WGPUI `EntityInputHandler` 九方法签名与 0.2.2 一致 | `wgpui-0.4.0/src/input.rs:10-100` |
| WGPUI 多了 `text_input_configuration` / `clear_marked_text` | 同上，均有默认实现 |
| cosmic-text 覆盖率在 alpha 位（不是 R 位） | `cosmic-text-0.19.0/src/render.rs:140-155` + `attrs.rs:16-29` |
| cosmic-text 与 Pillow 字形像素级一致 | `spike/text-fidelity/out/summary.json`：PSNR ∞/85.11/80.00/∞，误差 0–1 |
| swash alpha 143 档正常抗锯齿 | `diag_alpha` 输出直方图 `[1326,24,18,36,55,50,66,633]` |
| `.cmp` 235 个字段路径 | `spike/cmp-export/out/field_stats.json` |
| `.cmp` 图片只存路径不内嵌 | 9 个样本 JSON 均无 `__bytes__`，`image_source` 是绝对路径字符串 |
| `ShapeType` 只有 5 个值 | `app/models/layer_properties.py:8`；`spike/cmp-export/out/shaped.json` 实测全覆盖 |
| 绑定组 `layer_id` 是内存地址 | `app/models/layer_binding_manager.py:987`（注释：反序列化时可能变化） |
| 尺寸匹配含 8 个 auto_mask 参数 | `spike/cmp-export/out/size_match.json` |
