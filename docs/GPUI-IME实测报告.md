# GPUI 中文输入法（IME）实测报告

> 实测时间：2026-11-11 22:20–23:10
> 环境：Windows / Rust 1.92.0 (x86_64-pc-windows-msvc) / gpui-ce 0.2.2 + gpui_ce_platform 0.1.0
> 输入法：微软拼音（TSF）
> 产出代码：`spike/gpui-ime-probe/`（可 `cargo run --release` 复现）

---

## 一、结论

**GPUI（gpui-ce 0.2.2）的中文输入完全可用。之前测不出来，是我的用法错了，不是 GPUI 坏了。**

一句话根因：

> 必须在 **paint 阶段**调用 `window.handle_input(...)` 注册 `ElementInputHandler`。
> 否则 GPUI 的 `update_ime_enabled()` 会拿到 `input_handler == None`，
> `unwrap_or(false)` 得到 `false`，于是主动执行
> `ImmAssociateContextEx(hwnd, NULL, 0)` —— **把 IME 关联解除掉**，
> 窗口从此收不到任何 `WM_IME_*` 消息。

这是个**极易踩的坑**：不注册 input handler 时，GPUI 不是「不支持 IME」，而是**主动禁用 IME**。行为上是静默的（无日志、无警告），表现就是「中文打不出来、只能打字母」。

### 1.1 实测通过（真机，微软拼音）

完整事件流（`ime_events.log`）：

```
MOUSE click input
HANDLE_INPUT registered
BOUNDS range=0..0 -> (40.0,230.0)        <- 候选窗定位：起点
COMPOSE text="n"      sel=Some(1..1)
COMPOSE text="ni"     sel=Some(2..2)
COMPOSE text="ni'h"   sel=Some(4..4)
COMPOSE text="ni'ha"  sel=Some(5..5)
COMPOSE text="ni'hao" sel=Some(6..6)
COMMIT text="你好"                        <- 上屏成功
BOUNDS range=2..2 -> (76.0,230.0)        <- 候选窗随光标右移
COMPOSE text="z" ... "zhong"
COMPOSE text=""  sel=None                <- Esc 取消，mark 清空
```

截图佐证：输入框内显示蓝色下划线的组合串 `n i ' h a o`，统计面板「组合 7 次、候选窗 1 次」。

### 1.2 五件事都验证通过

| 能力 | 结果 | 证据 |
|---|---|---|
| **组合串显示**（拼音未上屏） | 通过 | `COMPOSE text="ni'hao"`，截图可见蓝色下划线 |
| **上屏**（选词提交） | 通过 | `COMMIT text="你好"` |
| **候选窗定位** | 通过 | `BOUNDS range=0..0 → (40,230)`，输入推进后 → `range=2..2 → (76,230)`，随光标右移 |
| **Esc 取消清 mark** | 通过 | `COMPOSE text="" sel=None` |
| **长串组合**（`zhong` 5 字符） | 通过 | 逐字符 COMPOSE 正确累进 |

**候选窗位置由 `bounds_for_range` 的返回值决定**，我返回了按字符宽度计算的坐标，实测候选窗跟随正确。

---

## 二、正确用法（可直接抄）

```rust
use gpui::{canvas, ElementInputHandler, EntityInputHandler, FocusHandle, ...};

struct MyEditor {
    focus_handle: FocusHandle,
    text: String,
}

// 1) 实现 EntityInputHandler（注意：不是 InputHandler）
impl EntityInputHandler for MyEditor {
    fn text_for_range(&mut self, range_utf16: Range<usize>, adjusted_range: &mut Option<Range<usize>>,
                      _window: &mut Window, _cx: &mut Context<Self>) -> Option<String> { ... }
    fn selected_text_range(&mut self, _: bool, _: &mut Window, _: &mut Context<Self>)
                      -> Option<UTF16Selection> { ... }
    // 注意：&self，不是 &mut self
    fn marked_text_range(&self, _: &mut Window, _: &mut Context<Self>) -> Option<Range<usize>> { ... }
    fn unmark_text(&mut self, _: &mut Window, cx: &mut Context<Self>) { ... }
    fn replace_text_in_range(&mut self, _: Option<Range<usize>>, text: &str,
                      _: &mut Window, cx: &mut Context<Self>) { /* 上屏 */ }
    fn replace_and_mark_text_in_range(&mut self, _: Option<Range<usize>>, new_text: &str,
                      _: Option<Range<usize>>, _: &mut Window, cx: &mut Context<Self>) { /* 组合串 */ }
    // 注意：多一个 Bounds<Pixels> 参数
    fn bounds_for_range(&mut self, range_utf16: Range<usize>, element_bounds: Bounds<Pixels>,
                      _: &mut Window, _: &mut Context<Self>) -> Option<Bounds<Pixels>> { /* 候选窗位置 */ }
    fn character_index_for_point(&mut self, p: Point<Pixels>, _: &mut Window,
                      _: &mut Context<Self>) -> Option<usize> { ... }
}

// 2) render 里用 canvas 拿到 paint 阶段，注册 handler
impl Render for MyEditor {
    fn render(&mut self, _window: &mut Window, cx: &mut Context<Self>) -> impl IntoElement {
        let entity = cx.entity().clone();
        let focus = self.focus_handle.clone();
        div()
            .track_focus(&self.focus_handle)
            .child(
                canvas(
                    move |bounds, _window, _cx| bounds,
                    move |bounds, _prepaint, window, cx| {
                        if focus.is_focused(window) {
                            window.handle_input(
                                &focus,
                                ElementInputHandler::new(bounds, entity.clone()),
                                cx,
                            );
                        }
                    },
                )
                .absolute()
                .inset_0(),
            )
    }
}
```

**四个关键点**：

1. `EntityInputHandler` 而不是 `InputHandler`。前者用 `Context<Self>`（可以 `cx.notify()`），后者用 `&mut App`（只能 `cx.refresh_windows()` 全窗口重绘）
2. **必须在 paint 阶段注册**（`canvas` 的 paint 回调里），不能在 render 的构建阶段
3. `focus_handle.is_focused(window)` 必须为真，否则 `handle_input` 内部直接丢弃
4. `marked_text_range` 用 `&self`，`bounds_for_range` 多一个 `element_bounds` 参数 —— 这两个签名网上教程基本都错

---

## 三、仍然存在的缺陷（实测确认）

虽然 IME 能用，但源码层面有几处缺失，会影响体验细节。

### 3.1 五个 WM_IME 消息完全没处理

对照 `gpui_ce_windows-0.1.0/src/events.rs` 的 `handle_msg` switch（120–166 行）：

| 消息 | GPUI | 后果 | 实测是否踩到 |
|---|---|---|---|
| `WM_IME_STARTCOMPOSITION` | 有 | — | — |
| `WM_IME_COMPOSITION` | 有 | — | — |
| **`WM_IME_SETCONTEXT`** | 无（0 次） | 系统默认组合窗没被关掉，**可能重影** | 截图未见明显重影，但风险存在 |
| **`WM_IME_NOTIFY`** | 无（0 次） | 候选窗开关状态不同步 | 实测候选窗正常，中英切换后可能不刷新 |
| **`WM_IME_ENDCOMPOSITION`** | 无（0 次） | Esc 后 mark 不清 | 实测 Esc 后是 `COMPOSE text=""`，**mark 被 `WM_IME_COMPOSITION` 顺带清了**，侥幸没踩 |
| **`WM_IME_CHAR`** | 无（0 次） | 部分输入法直发此消息 | 微软拼音走 COMPOSITION，未踩 |
| **`WM_IME_REQUEST`** | 无（0 次） | 联想/重转换受限 | 未测 |

原生 Win32 对照实验里，同样操作收到 `WM_IME_SETCONTEXT` 2 次 + `WM_IME_NOTIFY` 5 次。GPUI 全丢。

### 3.2 `ImmAssociateContextEx` 的解除逻辑有 bug 级风险

```rust
// events.rs:699-728
fn update_ime_enabled(&self, handle: HWND) {
    let ime_enabled = self
        .with_input_handler(|h| h.query_accepts_text_input())
        .unwrap_or(false);                        // <- input_handler 为 None 时是 false
    if ime_enabled == self.state.ime_enabled.get() { return; }
    self.state.ime_enabled.set(ime_enabled);
    if ime_enabled {
        ImmAssociateContextEx(handle, HIMPC::default(), IACE_DEFAULT)
    } else {
        ImmNotifyIME(...CPS_COMPLETE...);
        ImmAssociateContextEx(handle, HIMPC::default(), 0)   // <- 解除关联
    }
}
```

`input_handler` 初始值是 `None`（`window.rs:165`）。所以**任何一帧 render 之后 `input_handler` 仍为 `None`，IME 就会被永久解除**，直到下次成功注册才恢复。

这意味着：

- 一个只有 `div` + `on_key_down`、没有 `handle_input` 的界面 → **中文完全打不进去**
- 焦点切走（`is_focused` 变 false）→ `handle_input` 不注册 → `input_handler` 为 None → **IME 被解除**
- 焦点切回 → 需要至少一帧完整 render 才恢复

**建议 fork 修一处**：把 `unwrap_or(false)` 改成 `unwrap_or(true)`，或改成「只在显式 `accepts_text_input() == false` 时才解除」。否则任何输入框失焦都会连带把 IME 关掉，形成间歇性 bug。

### 3.3 纯 IMM32，没有 TSF

`gpui_ce_windows` 用的是老式 IMM32（`ImmGetContext` / `ImmSetCandidateWindow` / `ImmGetCompositionStringW`），没有 `ITfThreadMgr` 那套 TSF 接口。

好在 Windows 有 `msctfime.ime` 兼容层，微软拼音/搜狗/微信这些 TSF 输入法在 IMM32 下**基础输入能用**（本次实测就是证据）。但拿不到：

- 候选窗自定义皮肤
- 云候选、输入统计
- 部分高级输入模式（双拼的某些方案、手写、语音）

对批图王来说这些都不影响核心使用。

---

## 四、对「用 GPUI 重建批图王」的影响

### 4.1 修正上一版方案的结论

上一版 `docs/GPUI实现方案.md` 把 IME 列为「死穴，不过就改推 CXX-Qt」。

**现在撤回这个判断。**

| 原判断 | 修正后 |
|---|---|
| IME 是死穴，可能推翻整个 GPUI 路线 | **IME 可用。基础中文输入实测通过，不是阻塞项** |
| 需要 fork 补 300–500 行才能用 | **不需要补就能用**（只要正确注册 handler）。可选 fork 补 `WM_IME_SETCONTEXT` 消除重影风险 |
| 中文输入是产品底线，不敢赌 | 底线守住了 |

### 4.2 两个必须写进方案的实际要求

**要求 1：所有文本输入控件必须走 `handle_input` 路径。**

这不是「注意一下」的级别 —— 漏了就是**中文完全打不进去，且没有任何报错**。批图王的文字图层编辑、命名、预设名、命名模板输入框，全部依赖这个。

建议在项目里封装一个 `TextInput` 组件，内部强制完成 `canvas + handle_input` 注册，业务代码只用这个组件。**不允许业务代码自己拼 `div().on_key_down()`。**

**要求 2：fork 修 `update_ime_enabled` 的解除逻辑。**

否则「输入框失焦 → IME 被解除 → 切回来打不了字」会成为间歇性 bug，且极难定位。改动很小（一个 `unwrap_or`），但收益大。

### 4.3 工作量修正

| 项 | 原估 | 修正 |
|---|---|---|
| IME 基础可用 | 2–3 周（fork 补消息） | **0 周（已可用）** |
| 消除重影/状态同步风险 | 包含在上述 | 1 周（fork 补 3 个消息） |
| 自绘候选窗（可选，追平 Qt 观感） | 4–6 周 | 3–4 周（只在需要品牌化候选窗时做） |

**GPUI 路线的最大不确定性已经消除。** 剩下的是常规工程工作量。

---

## 五、复现指南

在一台装了微软拼音的 Windows 上：

```
cd spike\gpui-ime-probe
cargo build --release
python run_ime_test_v3.py
```

看两个东西：

1. 终端打印的 `ime_events.log` 里有没有 `COMPOSE` / `COMMIT`
2. `v3_04_nihao.png` 里输入框是否有蓝色下划线组合串、统计面板计数是否非零

**如果还是只有 `KEY` 没有 `COMPOSE`**，按顺序查：

| 检查 | 方法 |
|---|---|
| handler 注册了吗 | 日志里有没有 `HANDLE_INPUT registered` |
| 焦点拿到了吗 | 有 `HANDLE_INPUT registered` 才说明 `is_focused` 为真 |
| 输入法是中文模式吗 | `Win+Space` 切，或看任务栏是「中」还是「英」 |
| 键盘布局几个 | `GetKeyboardLayoutList`（TSF 输入法共享一个 HKL，只有 1 个是正常的） |

---

## 六、附：本次踩过的坑（供后续复用）

### 6.1 环境

| 项 | 值 |
|---|---|
| Rust | 1.92.0 stable-x86_64-pc-windows-msvc |
| cargo 位置 | `%USERPROFILE%\.cargo\bin`，**不在 PATH**，需手动加 |
| crates 源 | `index.crates.io` / `static.crates.io` **均不通**，必须用镜像 |
| 镜像配置 | `%USERPROFILE%\.cargo\config.toml`（原文件已备份 `.bak`）：`sparse+https://mirrors.tuna.tsinghua.edu.cn/crates.io-index/` |
| 代理 | `https_proxy=http://127.0.0.1:50066`；curl 的 schannel 在此代理下 TLS 握手失败 |
| PowerShell `Add-Type` | **被安全策略禁止**，不能用来截图/调 Win32 |
| 截图替代 | `python -c "from PIL import ImageGrab; ImageGrab.grab(all_screens=True).save('x.png')"` |

### 6.2 ctypes 调 Win32 必须声明签名

64 位下不声明 `restype`/`argtypes`，指针会被按 `int` 截断：

```python
u.CreateWindowExW.restype = wt.HWND
u.CreateWindowExW.argtypes = [wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD,
                              ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                              wt.HWND, wt.HMENU, wt.HINSTANCE, wt.LPVOID]
```

否则 `CreateWindowExW` 静默返回 0，看起来像「窗口创建失败」，实际是参数错。

### 6.3 GPUI 0.2.2 的 API 差异（网上教程基本都错）

| 项 | 正确写法 |
|---|---|
| 入口 | `gpui_platform::application().run(...)`，**没有** `Application::new()` |
| 窗口标题 | 必须显式设 `TitlebarOptions { title: ... }`，否则为空，`EnumWindows` 找不到 |
| 窗口类名 | `Zed::Window` |
| `marked_text_range` | `&self`（不是 `&mut self`） |
| `bounds_for_range` | 多一个 `Bounds<Pixels>` 参数（紧跟在 range 后面） |
| `EntityInputHandler` vs `InputHandler` | 用前者，`Context<Self>` 可 `notify()` |
| `InputHandler` 的方法 | `cx` 是 `&mut App`，只能 `cx.refresh_windows()` |

### 6.4 测试方法教训

**别用 `GetKeyboardLayoutList` 判断有没有中文输入法。** TSF 输入法（微软拼音、搜狗、微信）共享同一个 HKL，列表里永远只有 1 项，看起来像「没装输入法」，实际装了。正确做法：直接 `Win+Space` 试，或 `winreg` 枚举 `HKLM\SOFTWARE\Microsoft\CTF\TIP`。

**必须有原生 Win32 对照组。** 本次就是靠 `native_baseline.py` 证明「环境能打中文」（`COMPOSE COMP="ni'hao"` → `COMMIT RESULT='你好'`），才把问题定位到 GPUI 的用法上，而不是继续怀疑本机环境。

**别急着下结论。** 我上一版报告写了「IME 是本机环境问题、无法验证」，实际是我自己的程序漏了 `handle_input`。用户一句「我本身就有安装微软拼音」就推翻了。教训：环境证据要交叉验证，不能只看一个 API 的返回值。
