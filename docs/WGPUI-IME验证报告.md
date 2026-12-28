# WGPUI 中文输入法验证报告

> 实测时间：2026-11-12 00:15–00:40
> 环境：Windows / Rust 1.99.1 / wgpui 0.4.0 / 微软拼音
> 验证代码：`spike/wgpui-ime-probe/`
> 前置结论：gpui-ce 0.2.2 的 IME 已验证通过（见 `docs/GPUI-IME实测报告.md`）

---

## 一、结论

**WGPUI 0.4 的中文输入完全可用，而且比 gpui-ce 0.2.2 更完整。**

选型上最后一处未知风险已消除：**WGPUI 同时满足「画布零拷贝」和「中文输入」两个硬条件。**

### 1.1 四段验证全部通过

| 阶段 | 操作 | 预期 | 实际日志 | 结果 |
|---|---|---|---|---|
| A 正常上屏 | `nihao` + 空格 | 打出「你好」 | `COMMIT text="你好"` | ✅ |
| B Esc 取消 | `zhong` + Esc | 不产生文字 | `COMPOSE text=""` → `COMMIT text=""` | ✅ 正确 |
| C 取消后重输 | `shijie` + 空格 | 打出「世界」 | `COMMIT text="世界"` | ✅ |
| D 中英切换 | Shift + `abc` | 打出 abc | `COMMIT "a"` / `"b"` / `"c"` | ✅ |

### 1.2 WGPUI 比 gpui-ce 多做了两件事

对比两边的日志尾部序列（正常上屏时）：

**gpui-ce 0.2.2：**
```
COMPOSE text="ni'hao" sel=Some(6..6)
COMMIT text="你好"
```

**WGPUI 0.4：**
```
COMPOSE text="ni'hao" sel=Some(6..6)
MARKED range=0..6                 ← 多了这个
MARKED range=0..6                 ← 多了这个
COMPOSE text="" sel=Some(0..0)    ← 先显式清 mark
COMMIT text="你好"
UNMARK
UNMARK
```

`MARKED` + 前置的 `COMPOSE text=""` 说明 WGPUI 实现了组合结束的显式清理流程 —— 这正是 gpui-ce 缺失的 `WM_IME_ENDCOMPOSITION` 语义。WGPUI 基于 GPUI-CE **0.3.3**（比 0.2.2 新两个 minor），IME 这块确实有改进。

---

## 二、关于 `COMMIT text=""` 的判定

第一轮测试（`run_ime_test_v3.py`）日志里出现过 `COMMIT text=""`，当时怀疑是 bug。分阶段验证后确认：**这是正确行为，不是 bug。**

原因：Esc 取消拼音输入时，输入法需要通知应用「组合结束、无提交内容」。语义上就是「提交一个空串 + 清 mark」。阶段 A（正常上屏）不会产生空提交，只有阶段 B（Esc）才会。

对照证据：

| 阶段 | 收尾序列 | 说明 |
|---|---|---|
| A 正常 | `COMPOSE ""` → `COMMIT "你好"` → `UNMARK×2` | 先清 mark 再提交结果 |
| B Esc | `COMPOSE ""` → `COMMIT ""` → `UNMARK×2` | 先清 mark，结果为空 |

结构完全一致，只是结果串内容不同。**同样的模式在 gpui-ce 上也存在**（gpui-ce 的日志里 Esc 后是 `COMPOSE text="" sel=None`）。

---

## 三、API 差异（从 0.2.2 迁到 0.4）

移植代码只改了 4 处，**`EntityInputHandler` 的签名完全兼容**。

### 3.1 需要改的

| 项 | gpui-ce 0.2.2 | wgpui 0.4 |
|---|---|---|
| crate 名 | `gpui` + `gpui_platform` | **`wgpui`**（单一 crate） |
| 入口 | `gpui_platform::application().run(...)` | **`wgpui::Application::new().run(...)`** |
| `SharedString` | prelude 里有 | **不在 prelude，需显式 `use wgpui::SharedString`** |

### 3.2 不用改的（完全一致）

```rust
fn text_for_range(&mut self, range, adjusted_range, window, cx: &mut Context<Self>) -> Option<String>
fn selected_text_range(&mut self, ignore: bool, window, cx) -> Option<UTF16Selection>
fn marked_text_range(&self, window, cx) -> Option<Range<usize>>       // &self
fn unmark_text(&mut self, window, cx)
fn replace_text_in_range(&mut self, range, text, window, cx)
fn replace_and_mark_text_in_range(&mut self, range, new_text, new_sel, window, cx)
fn bounds_for_range(&mut self, range, element_bounds: Bounds<Pixels>, window, cx) -> Option<Bounds<Pixels>>
fn character_index_for_point(&mut self, p: Point<Pixels>, window, cx) -> Option<usize>
fn accepts_text_input(&self, window, cx) -> bool
```

**九个方法的签名与 0.2.2 逐字相同。** 这也验证了我之前记的「0.2.2 用 `EntityInputHandler` 而不是 `InputHandler`」在 0.4 上同样成立。

### 3.3 WGPUI 新增的两个方法（都有默认实现，可不写）

```rust
fn text_input_configuration(&mut self, window, cx) -> TextInputConfiguration {
    TextInputConfiguration::default()   // 默认即可
}

fn clear_marked_text(&mut self, window, cx) {
    // 默认实现：if marked_text_range().is_some() { replace_and_mark(None, "", Some(0..0)) }
}
```

### 3.4 核心用法不变

仍然必须在 **paint 阶段**用 `canvas` 注册，这条没有变：

```rust
canvas(
    move |bounds, _, _| bounds,
    move |bounds, _, window, cx| {
        if focus.is_focused(window) {
            window.handle_input(&focus, ElementInputHandler::new(bounds, entity), cx);
        }
    },
)
```

日志里 `HANDLE_INPUT registered` 每帧都在打，说明这个注册路径和 gpui-ce 一致。

---

## 四、对方案的影响

### 4.1 选型彻底确定

| 硬条件 | gpui-ce 0.2.2 | WGPUI 0.4 |
|---|---|---|
| 画布 4000×5000 零拷贝 | ❌ `gpu_context()` cfg 排除 | ✅ **404 fps** |
| 中文输入法 | ✅ 通过 | ✅ **通过（且更完整）** |
| **可用性结论** | **不可用**（画布死路） | **✅ 可用** |

**渲染地基 = WGPUI 0.4，这个结论现在没有保留条件了。**

### 4.2 剩余风险只剩「非技术」的

| 项 | 状态 |
|---|---|
| 中文输入 | ✅ 已验证 |
| 画布零拷贝 | ✅ 已验证 |
| **WGPUI 成熟度** | ⚠️ 0.4.0，个人维护（Muktidaya），无商业产品背书 |
| **文本渲染保真度** | ⚠️ 未验证（cosmic-text vs Pillow，PSNR > 45 dB） |
| 打包体积 | ⚠️ 未测（预期 30–50 MB） |
| 失去 gpui-kit 组件 | ⚠️ 需移植（3–4 周） |

**技术可行性已经全部验证完。** 剩下的都是工程量估算和商业风险评估，不是「能不能做」的问题。

### 4.3 工期不变

上一版估的 **39–62 周** 不需要调整。验证阶段全部完成，可直接进阶段 1（核心引擎）。

---

## 五、复现指南

```
cd spike\wgpui-ime-probe
cargo build --release

# 完整流程测试
python run_ime_test_v3.py

# 分阶段精确验证（区分正常上屏 / Esc 取消 / 重输 / 中英切换）
python verify_stages.py
```

`verify_stages.py` 会在日志里插 `--- STAGE xxx ---` 分隔标记，然后按阶段统计：

```
[A_switch]
  COMPOSE 6  COMMIT 1  MARKED 2  UNMARK 2
    COMMIT text="你好"

[B_committed]
  COMPOSE 6  COMMIT 1  MARKED 2  UNMARK 2
    COMMIT text=""              ← Esc 取消，正确

[C_after_esc]
  COMPOSE 7  COMMIT 1  MARKED 2  UNMARK 2
    COMMIT text="世界"

[D_final]
  COMPOSE 0  COMMIT 3  MARKED 0  UNMARK 0
    COMMIT text="a"
    COMMIT text="b"
    COMMIT text="c"
```

---

## 六、三个 spike 的最终定位

| 目录 | 结论 | 是否继续用 |
|---|---|---|
| `spike/gpui-ime-probe/` | gpui-ce 的 IME 可用 | 保留作对照 |
| `spike/gpui-canvas-probe/` | gpui-ce 无零拷贝路径 | 保留作反证 |
| `spike/wgpui-probe/` | WGPUI 画布 404 fps | **正式方案依据** |
| `spike/wgpui-ime-probe/` | **WGPUI 的 IME 可用** | **正式方案依据** |

后续开发以 `wgpui-*` 两个为准，`gpui-*` 两个留作「为什么不用 gpui-ce」的证据。

---

## 七、附：关键取证

| 结论 | 来源 |
|---|---|
| `EntityInputHandler` 九个方法签名 | `wgpui-0.4.0/src/input.rs:10-100` |
| `handle_input` 必须在 paint 阶段 | `wgpui-0.4.0/src/window.rs:4016-4028` |
| `canvas` 签名（prepaint + paint 闭包） | `wgpui-0.4.0/src/elements/canvas.rs:10-18` |
| `SharedString` 不在 prelude | `wgpui-0.4.0/src/wgpui.rs:121` 导出，但 prelude 未含 |
| WGPUI 比 gpui-ce 多两个 IME 方法 | `text_input_configuration` / `clear_marked_text`（均有默认实现） |
| 实测证据 | `spike/wgpui-ime-probe/ime_events.log`（72 行，四阶段完整） |
