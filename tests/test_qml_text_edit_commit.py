"""文字编辑的收尾入口（QML 契约）。

## 回归背景（2026-11-16）

杰哥反馈两件事，这是第一件：「文字图层在双击编辑后，没有确认完成编辑的按钮或快捷键」。

查证后是**三个独立缺陷叠加**，任何一个都会让用户觉得"没有确认入口"：

1. **工具栏要「有选中文字」才显示**
   `canvasTextSelectionToolbar.visible` 旧条件是
   `textEditOverlayVisible && !bindingEnabled && selectionStart !== selectionEnd`。
   最常见的操作恰恰是「双击进文字层 → 直接改这段字 → 想收工」，此时**没有选区**，
   整条工具栏连同 ✓/✗ 一起消失。

2. **快捷键只在 TextEdit 内部生效**
   Esc / Ctrl+Enter 写在 `canvasTextEditInput.Keys.onPressed` 里。
   点过右侧检查器的颜色/字号、或切过图层面板之后焦点已经不在 TextEdit 上，
   再按 Esc 什么都不发生，覆盖层挂着关不掉。

3. **工具栏 y 坐标会把按钮顶出可视区**
   `y` 只有 `Math.min`（下界）没有 `Math.max`（上界）。
   文字层贴画布顶部时走「放上方」分支，算出 `0 - 36 - 8 = -44`，
   再按 `1/actualScale` 缩放后实测到 **-146** —— 按钮存在但用户看不到。

本文件锁住这三点。真实几何验证在 `tests/helpers/text_edit_commit_probe.py`
（需要 QML 引擎，跑得慢，不进默认测试集）。
"""
from __future__ import annotations

from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
MAIN_QML = REPO_ROOT / "app" / "qml" / "Main.qml"


def _strip_line_comments(text: str) -> str:
    """去掉 `//` 行注释，只留代码。

    断言不能直接扫原文：这些改动的注释里必然提到 `selectedTextBindingEnabled`、
    `selectionStart !== selectionEnd` 之类关键词，原文扫会误命中注释。
    去掉注释后的代码才是契约本身。
    """
    lines = []
    for line in text.splitlines():
        # 只处理整行/行尾的 // —— QML 字符串里出现 // 的概率极低，这里够用
        idx = line.find("//")
        if idx >= 0:
            line = line[:idx]
        lines.append(line)
    return "\n".join(lines)


@pytest.fixture(scope="module")
def qml_source() -> str:
    """原始 QML 全文（用于查普通代码片段）。"""
    return MAIN_QML.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def qml_code() -> str:
    """剥掉行注释后的 QML（用于断言"某属性不存在"这类否定检查）。"""
    return _strip_line_comments(MAIN_QML.read_text(encoding="utf-8"))


def _toolbar_block(source: str, length: int = 4200) -> str:
    """截取 `canvasTextSelectionToolbar` 组件的属性区。

    长度取 4200：足够覆盖 visible / hasSelection / showStyleControls /
    width / x / y / styleInfo。再长会跨到下一个组件，断言会串味。
    """
    start = source.index("id: canvasTextSelectionToolbar")
    return source[start : start + length]


def _toolbar_full(source: str) -> str:
    """截取整个工具栏组件（从声明行到同级组件结束）。

    按钮在 Row 里、Row 在工具栏里，位置很靠后（离声明约 240 行），
    固定长度不可靠。这里按**缩进层级**找下一个同级 `Rectangle {`：
    工具栏声明行的缩进是 32 空格，同级组件的 `Rectangle {` 也必在那列。
    """
    lines = source.splitlines()
    decl = next(i for i, ln in enumerate(lines) if "id: canvasTextSelectionToolbar" in ln)
    # 找声明行所在组件（上一行的 `Rectangle {`）
    indent = len(lines[decl]) - len(lines[decl].lstrip())
    end = len(lines)
    for i in range(decl + 1, len(lines)):
        line = lines[i]
        if not line.strip():
            continue
        cur = len(line) - len(line.lstrip())
        if cur < indent:
            end = i
            break
    return "\n".join(lines[decl:end])


@pytest.mark.unit
def test_toolbar_visible_without_selection(qml_code):
    """工具栏不能要求「有选中文字」才显示。

    样式控件（颜色/字号/清除）可以只在有选区时出现 —— 它们的语义就是改那段选区。
    但 ✗/✓ 必须常驻，否则用户改完一段字找不到确认入口。
    """
    block = _toolbar_block(qml_code)

    assert "visible: workspace.textEditOverlayVisible" in block, "工具栏应由编辑态驱动"
    assert (
        "selectionStart !== canvasTextEditInput.selectionEnd" not in block.split("readonly property bool hasSelection")[0]
    ), "visible 里不能再要求有选区 —— 那会让无选区时整条工具栏消失"


@pytest.mark.unit
def test_commit_and_cancel_buttons_always_present(qml_source):
    """✓ 与 ✗ 两个按钮必须存在，且不受选区条件控制。"""
    block = _toolbar_full(qml_source)

    assert "canvasTextEditOverlay.commit()" in block, "缺少完成按钮的处理"
    assert "canvasTextEditOverlay.cancel()" in block, "缺少取消按钮的处理"

    # 按钮的 tooltip 要写明快捷键 —— 用户找不到按钮时至少能在悬停提示里看到键位
    assert "完成编辑（Ctrl+Enter）" in block, "完成按钮提示应带快捷键"
    assert "取消编辑（Esc）" in block, "取消按钮提示应带快捷键"


@pytest.mark.unit
def test_global_escape_and_ctrl_enter_shortcuts(qml_source):
    """窗口级 Esc / Ctrl+Enter 兜底必须注册。

    只靠 TextEdit 内部的 Keys.onPressed 不够：焦点一旦离开输入框
    （点检查器、切图层面板、Alt+Tab 回来），那两条就失效了。
    """
    escape_shortcut = 'sequence: "Escape"'
    assert escape_shortcut in qml_source, "缺少全局 Esc"

    # 找到这条 Shortcut 后三行内应有 enabled 与 cancel 调用
    idx = qml_source.index(escape_shortcut)
    nearby = qml_source[idx : idx + 260]
    assert "workspace.textEditOverlayVisible" in nearby, "Esc 只在文字编辑态生效"
    assert "canvasTextEditOverlay.cancel()" in nearby, "Esc 应调 cancel"

    assert 'sequence: "Ctrl+Return"' in qml_source, "缺少 Ctrl+Return"
    assert 'sequence: "Ctrl+Enter"' in qml_source, "缺少 Ctrl+Enter（两者都要，不同键盘发不同 codepoint）"


@pytest.mark.unit
def test_toolbar_position_clamped_on_both_axes(qml_code):
    """工具栏 x/y 必须双向夹紧，不能只夹一侧。

    旧实现 `y: cond ? selY - h - 8 : Math.min(...)` —— 上半分支没有下界保护，
    图层贴顶时算出负数，按钮被顶出可视区（实测 -146）。
    现在两个方向都应是 `Math.max(边距, Math.min(...))`。
    """
    block = _toolbar_block(qml_code, 4200)

    assert "x: Math.max(" in block, "x 应有下界夹紧"
    assert "y: Math.max(" in block, "y 应有下界夹紧（旧实现缺这个，按钮会跑到窗口外）"
    # 防御：确认不再存在「三元表达式直接给 y」的老写法
    assert "y: workspace.selectedY >= " not in block, (
        "y 不能直接用三元表达式赋值 —— 上半分支会算出负数"
    )


@pytest.mark.unit
def test_style_controls_gated_but_commit_visible_for_bound_text(qml_code):
    """绑定文字也要给「完成」按钮。

    曾把 `!selectedTextBindingEnabled` 放进工具栏的 visible 里，理由是
    「内容来自候选列表，给完成会误导」。这个判断是错的：

    * `_commit_text_edit_html` 明确支持绑定文字提交（只丢弃局部样式范围）
    * 「快速文字图层」默认就是绑定状态

    于是最常见的文字层完全看不到完成按钮。正确做法是：工具栏照常显示，
    只把样式控件（改局部颜色/字号）藏起来。
    """
    block = _toolbar_block(qml_code)

    assert "showStyleControls" in block, "应有独立的样式控件开关"
    # visible 里不该再排除绑定文字
    visible_block = block.split("readonly property bool hasSelection")[0]
    assert "selectedTextBindingEnabled" not in visible_block, (
        "工具栏可见性不能排除绑定文字 —— 那会让快速文字图层看不到完成按钮"
    )
