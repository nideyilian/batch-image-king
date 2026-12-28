"""应用模式（home / editor）互斥骨架。

## 回归背景（2026-11-16）

杰哥反馈：「工作台模式是后加的，所以交互是混乱的」。

查证确认这是**结构问题**，不是零散 bug。原来只有 `presetWorkbenchVisible: bool`
一个开关，而编辑器始终存在、始终可交互：

* 工作台打开时，`workspaceArea.enabled` 只看 `operationsBlocked`，编辑器照常吃输入；
* 7 个危险快捷键（Delete / Ctrl+S / Ctrl+Z / Ctrl+W …）**全部没有门控**，
  按下去会改到身后看不见的文档；
* 工作台根节点是裸 `Item`，没有遮罩，鼠标从卡片缝隙穿透到画布
  `canvasPointer` 上，"点空白"其实在操作画布。

所以引入单一状态源 `appMode`：

    "home"   -> 预设库，编辑器完全不参与渲染与输入
    "editor" -> 编辑器，预设库隐藏

`presetWorkbenchVisible` 降级为**只读别名**（真值跟随 appMode），
避免两个变量各说各话。

## 本文件锁什么

1. `appMode` 是唯一真值，`presetWorkbenchVisible` 必须是只读派生
2. 编辑器骨架在 home 模式下不渲染、不接受输入
3. 编辑器快捷键统一走 `editorInputEnabled`，不再逐个判断
4. 首屏模式在 QML 加载**前**注入，不靠 `QTimer` 延后切换（否则闪一帧编辑器）
"""
from __future__ import annotations

import os
from pathlib import Path
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

MAIN_QML = REPO_ROOT / "app" / "qml" / "Main.qml"
WORKBENCH_QML = REPO_ROOT / "app" / "qml" / "components" / "PresetWorkbench.qml"


@pytest.fixture(scope="module")
def main_source() -> str:
    return MAIN_QML.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def workbench_source() -> str:
    return WORKBENCH_QML.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# 单一状态源
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_app_mode_is_the_single_source_of_truth(main_source):
    """`presetWorkbenchVisible` 必须是**只读派生**，不能是可写属性。

    可写的话就有两个真值：`appMode` 和它。历史代码里 Python 侧还在
    `setProperty("presetWorkbenchVisible", True)`，一旦它可写就会出现
    「模式是 editor、但工作台可见」这种自相矛盾的状态。
    """
    assert "property string _appMode:" in main_source, "缺少 _appMode 真值"
    assert (
        "readonly property bool presetWorkbenchVisible:" in main_source
    ), "presetWorkbenchVisible 必须是只读派生，否则有两个真值"
    assert (
        'readonly property bool presetWorkbenchVisible: _appMode === "home"' in main_source
    ), "别名必须直接跟随 appMode"


@pytest.mark.unit
def test_editor_skeleton_hidden_in_home_mode(main_source):
    """home 模式下编辑器骨架不渲染。

    只靠 z 覆盖不够：编辑器仍在布局、仍在接收快捷键、鼠标还能从卡片
    缝隙穿透过去。直接不渲染才能从结构上消除"看不见却能操作"。
    """
    assert 'objectName: "captureRoot"' in main_source
    idx = main_source.index('objectName: "captureRoot"')
    block = main_source[idx : idx + 700]

    assert (
        'visible: window.appMode !== "home"' in block
    ), "captureRoot 必须随 appMode 隐藏"
    assert "enabled: window.editorInputEnabled" in block, "captureRoot 应随编辑器输入闸禁用"


@pytest.mark.unit
def test_workbench_visibility_follows_app_mode(main_source):
    """预设库的 visible 绑定必须跟 appMode 走。"""
    idx = main_source.index("id: presetWorkbench")
    block = main_source[idx : idx + 400]
    assert 'visible: window.appMode === "home"' in block


# ---------------------------------------------------------------------------
# 输入互斥
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_editor_input_gate_exists_and_feeds_shortcuts(main_source):
    """`editorInputEnabled` 必须存在，且图层/工具快捷键都从它派生。"""
    assert "readonly property bool editorInputEnabled: !presetWorkbenchVisible" in main_source

    # layerShortcutsEnabled / toolShortcutsEnabled 都应带上它
    for name in ("layerShortcutsEnabled", "toolShortcutsEnabled"):
        idx = main_source.index(f"property bool {name}:")
        block = main_source[idx : idx + 320]
        assert "editorInputEnabled" in block, f"{name} 必须受 editorInputEnabled 约束"


@pytest.mark.unit
def test_dangerous_shortcuts_are_gated(main_source):
    """会写数据的快捷键必须门控，否则工作台里按下去会改到看不见的文档。

    逐条检查（这几条是最容易造成"看不见的破坏"的）：
    Ctrl+S / Ctrl+W / Ctrl+Z / Ctrl+R / Ctrl+0。
    Delete 走 layerShortcutsEnabled，已被上面那条覆盖。
    """
    for seq in ("Ctrl+S", "Ctrl+W", "Ctrl+Z", "Ctrl+R", "Ctrl+0"):
        marker = f'sequence: "{seq}"'
        assert marker in main_source, f"缺少 {seq}"
        idx = main_source.index(marker)
        line_end = main_source.index("\n", idx)
        line = main_source[idx:line_end]
        assert "editorInputEnabled" in line, f"{seq} 没有 editorInputEnabled 门控"


@pytest.mark.unit
def test_escape_and_new_canvas_stay_global(main_source):
    """Esc 与 Ctrl+N 不受编辑器闸约束 —— 它们要在两个模式下都能用。

    * Esc 在 home 模式是「退出预设库回编辑器」
    * Ctrl+N 在 home 模式建完画布要自动切到编辑器
    """
    # Esc：home 模式下关闭工作台
    idx = main_source.index('sequence: "Escape"\n        enabled: window.presetWorkbenchVisible')
    block = main_source[idx : idx + 200]
    assert "workbenchHasOpenPopup" in block, "Esc 要排除「有弹窗开着」的情况"
    assert "closeProjectPresetWorkbench" in block

    # Ctrl+N：不能带 editorInputEnabled
    idx2 = main_source.index('sequence: "Ctrl+N"')
    line = main_source[idx2 : main_source.index("\n", idx2)]
    assert "editorInputEnabled" not in line, "Ctrl+N 在工作台里也该能用"


@pytest.mark.unit
def test_new_canvas_switches_to_editor(main_source):
    """从预设库新建画布后必须自动切到编辑器。

    否则画布建在"人身后"，界面上什么都没变，用户以为没反应。
    """
    idx = main_source.index("function createCanvas()")
    block = main_source[idx : idx + 700]
    assert "closeProjectPresetWorkbench()" in block, "新建画布后应切到编辑器"


# ---------------------------------------------------------------------------
# 输入遮罩
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_workbench_has_full_page_input_mask(workbench_source):
    """预设库必须有整页遮罩，挡住穿到下层画布的鼠标事件。

    根节点是裸 `Item` 时，卡片之间的空白没有事件接收者，点击会一路穿到
    画布上 —— "点空白"其实在选中/框选图层。
    """
    # 遮罩是一个铺满的透明 Rectangle + MouseArea，z 垫在内容之下
    assert 'color: "transparent"\n        z: -1' in workbench_source, "缺少整页遮罩（z 必须为 -1，垫在内容下）"
    assert "acceptedButtons: Qt.AllButtons" in workbench_source, "遮罩要吃所有按键"
    assert "onWheel:" in workbench_source, "滚轮也要吃掉，否则下层画布跟着缩放"


# ---------------------------------------------------------------------------
# 首屏不闪
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_initial_mode_injected_before_qml_load():
    """首屏模式必须在 `engine.load()` **之前**注入。

    原来首页靠 `QTimer.singleShot(80, ...)` 延后切，启动时先完整渲染一遍
    编辑器（含"没有打开的文档"空态页）再被盖住，肉眼能看到闪动。
    """
    src = (REPO_ROOT / "app" / "qml" / "qml_main.py").read_text(encoding="utf-8")

    assert 'setContextProperty("initialAppMode"' in src, "缺少 initialAppMode 注入"
    inject_at = src.index('setContextProperty("initialAppMode"')
    load_at = src.index("engine.load(QUrl.fromLocalFile(str(qml_path)))")
    assert inject_at < load_at, "initialAppMode 必须在 engine.load 之前注入，否则首帧还是编辑器"


@pytest.mark.unit
def test_qml_reads_initial_mode_with_fallback(main_source):
    """QML 读 initialAppMode 要有兜底。

    单独跑 `python -m app.qml.qml_main` 或在测试里直接 load Main.qml 时
    没有这个上下文属性，不能因此报错。
    """
    assert "typeof initialAppMode" in main_source, "读取时必须用 typeof 判存在"


@pytest.mark.unit
def test_home_routing_does_not_double_switch():
    """`open_debug_overlays` 里若已是 home 模式就不要再切一次。"""
    src = (REPO_ROOT / "app" / "qml" / "qml_debug_entries.py").read_text(encoding="utf-8")
    assert 'window.property("appMode")' in src, "缺少判断当前模式的读取"
    assert "already in home mode" in src, "缺少「已是 home 就跳过」的短路"


# ---------------------------------------------------------------------------
# QML 语法陷阱
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_no_python_style_bool_call_in_qml():
    """QML 里不能出现 `bool(...)` —— 那是 Python 写法，QML 没有这个函数。

    ## 这条是真实踩坑后加的

    2026-11-16 改造时我写了：

    ```qml
    readonly property bool busy: vm ? bool(vm.busy) : false
    ```

    QML 的 `QQmlComponent.status()` 返回 **Ready**（语法完全合法），
    但运行到属性求值时抛 `ReferenceError: bool is not defined`。
    表现是预设库整页不渲染 / 按钮状态不更新，而语法检查一路绿灯。

    同类还有 `str()` / `int()` / `len()` —— 都是 Python 内建，QML 没有。
    这里只查最容易手滑的 `bool(`，因为它是本次真实事故。

    ⚠️ 光靠这条静态检查不够（还要靠 `tests/helpers/app_mode_shell_probe.py`
       起真实引擎跑一遍）。静态检查只能拦住"写出来"的，拦不住"写歪"的。
    """
    import re

    offenders = []
    for qml in (REPO_ROOT / "app" / "qml").rglob("*.qml"):
        for lineno, line in enumerate(qml.read_text(encoding="utf-8").splitlines(), 1):
            # 跳过注释行
            stripped = line.strip()
            if stripped.startswith("//"):
                continue
            # 去掉行尾注释后再匹配，避免注释里的示例代码误报
            code = line.split("//")[0]
            if re.search(r"\bbool\s*\(", code):
                offenders.append(f"{qml.relative_to(REPO_ROOT)}:{lineno}: {stripped[:70]}")

    assert not offenders, "QML 里出现 Python 风格的 bool() 调用：\n" + "\n".join(offenders)
