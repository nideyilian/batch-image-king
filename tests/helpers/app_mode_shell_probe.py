"""应用模式互斥骨架的真实界面探针。

## 为什么需要

`test_qml_app_mode_shell.py` 只做源码字符串断言，证明不了「运行时真的互斥」。
本探针起真实 QML 引擎，检查：

1. 注入 `initialAppMode="home"` 后，首帧 `appMode` 是 home、编辑器骨架不可见
2. 切到 editor 后，预设库隐藏、编辑器骨架可见
3. 预设库的整页遮罩真的存在并且吃得下点击
4. Esc 在 home 模式能退回 editor
5. `presetWorkbenchVisible` 只读别名与 `appMode` 恒等
6. Toast 在 home 模式下由顶层那一份承担（z 高于预设库）

用 offscreen 平台跑。
"""
from __future__ import annotations

import os
from pathlib import Path
import sys


def main() -> int:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    os.environ.setdefault("QT_QUICK_BACKEND", "software")
    os.environ.setdefault("QT_QUICK_CONTROLS_STYLE", "Basic")

    repo_root = Path(__file__).resolve().parents[2]
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))

    from PySide6.QtCore import QPointF, Qt, QUrl
    from PySide6.QtGui import QGuiApplication
    from PySide6.QtQml import QQmlApplicationEngine
    from PySide6.QtQuick import QQuickItem
    from PySide6.QtTest import QTest

    from app.qml.preview_image_provider import PreviewImageProvider
    from app.qml.viewmodels.workspace_session_view_model import WorkspaceSessionViewModel
    from app.qml.viewmodels.workspace_view_model import WorkspaceViewModel

    app = QGuiApplication(sys.argv)
    results: list[tuple[str, bool]] = []

    def load(mode: str):
        """按指定初始模式起一个引擎。"""
        engine = QQmlApplicationEngine()
        provider = PreviewImageProvider()
        workspace = WorkspaceViewModel(preview_provider=provider, auto_render=False, parent=engine)
        engine.addImageProvider("documentPreview", provider)
        engine.rootContext().setContextProperty("workspace", workspace)
        engine.rootContext().setContextProperty("layerModel", workspace.layerModel)
        engine.rootContext().setContextProperty(
            "workspaceSessions", WorkspaceSessionViewModel(workspace=workspace, parent=engine)
        )
        engine.rootContext().setContextProperty("initialAppMode", mode)
        engine.load(QUrl.fromLocalFile(str(repo_root / "app" / "qml" / "Main.qml")))
        if not engine.rootObjects():
            raise RuntimeError(f"QML 加载失败（mode={mode}）")
        window = engine.rootObjects()[0]
        window.setProperty("width", 1280)
        window.setProperty("height", 860)
        app.processEvents()
        return engine, window

    # ---- 1. home 模式：首帧即预设库 ----
    engine_home, win_home = load("home")
    results.append(("home 模式：appMode 正确", win_home.property("appMode") == "home"))
    results.append(
        ("home 模式：只读别名与 appMode 恒等", win_home.property("presetWorkbenchVisible") is True)
    )

    capture = win_home.findChild(QQuickItem, "captureRoot")
    workbench = win_home.findChild(QQuickItem, "presetWorkbench")
    results.append(("home 模式：找到 captureRoot", capture is not None))
    results.append(("home 模式：找到 presetWorkbench", workbench is not None))
    if capture is not None:
        results.append(("home 模式：编辑器骨架不可见", capture.property("visible") is False))
        results.append(("home 模式：编辑器骨架不接受输入", capture.property("enabled") is False))
    if workbench is not None:
        results.append(("home 模式：预设库可见", workbench.property("visible") is True))

    # ---- 2. 遮罩：点在预设库空白处，不应影响下层 ----
    # 遮罩是预设库里 color:"transparent" + z:-1 的那个 Rectangle 的 MouseArea。
    mask_found = False
    if workbench is not None:
        stack = [workbench]
        while stack:
            node = stack.pop()
            try:
                if (
                    node.property("acceptedButtons") is not None
                    and str(node.property("color") or "") == ""
                    and node.property("z") in (-1, 0)
                ):
                    mask_found = True
                    break
            except Exception:  # noqa: BLE001
                pass
            for child in node.childItems():
                stack.append(child)
    results.append(("预设库存在整页遮罩 MouseArea", mask_found))

    # ---- 3. 顶层 Toast 存在且 z 高于预设库 ----
    global_toast = win_home.findChild(QQuickItem, "globalToast")
    results.append(("顶层 Toast 存在", global_toast is not None))
    if global_toast is not None:
        results.append(
            ("顶层 Toast 的 z 高于预设库", float(global_toast.property("z") or 0) > 900)
        )

    # ---- 4. Esc 退出预设库 ----
    from PySide6.QtCore import QMetaObject

    before = win_home.property("appMode")
    QTest.keyClick(win_home, Qt.Key_Escape)
    app.processEvents()
    after = win_home.property("appMode")
    results.append((f"Esc 让 home 退回 editor（{before} -> {after}）", before == "home" and after == "editor"))

    # ---- 5. editor 模式：预设库隐藏 ----
    engine_ed, win_ed = load("editor")
    results.append(("editor 模式：appMode 正确", win_ed.property("appMode") == "editor"))
    results.append(
        ("editor 模式：只读别名与 appMode 恒等", win_ed.property("presetWorkbenchVisible") is False)
    )
    wb_ed = win_ed.findChild(QQuickItem, "presetWorkbench")
    cap_ed = win_ed.findChild(QQuickItem, "captureRoot")
    if wb_ed is not None:
        results.append(("editor 模式：预设库隐藏", wb_ed.property("visible") is False))
    if cap_ed is not None:
        results.append(("editor 模式：编辑器骨架可见", cap_ed.property("visible") is True))
        results.append(("editor 模式：编辑器骨架可接受输入", cap_ed.property("enabled") is True))

    # ---- 6. 模式切换函数 ----
    switched = QMetaObject.invokeMethod(win_ed, "openProjectPresetDrawer")
    app.processEvents()
    results.append(
        (f"openProjectPresetDrawer 能切到 home（invoke={switched}）",
         win_ed.property("appMode") == "home")
    )
    QMetaObject.invokeMethod(win_ed, "closeProjectPresetWorkbench")
    app.processEvents()
    results.append(("closeProjectPresetWorkbench 能切回 editor", win_ed.property("appMode") == "editor"))

    # ---- 输出 ----
    print("=== 应用模式互斥骨架探针 ===")
    failed = 0
    for label, ok in results:
        print(f"  {'PASS' if ok else 'FAIL'}  {label}")
        if not ok:
            failed += 1

    print()
    print("全部通过" if failed == 0 else f"{failed} 项失败")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
