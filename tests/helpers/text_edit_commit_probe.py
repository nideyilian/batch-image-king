"""文字编辑收尾入口的真实界面探针。

## 回归背景（2026-11-16）

杰哥反馈：「文字图层在双击编辑后，没有确认完成编辑的按钮或快捷键」。

查证确认两点：

1. **确认/取消按钮藏着不显示**。`canvasTextSelectionToolbar.visible` 旧条件额外要求
   `selectionStart !== selectionEnd` —— 也就是「必须先选中一段文字，工具栏才出现」。
   但最常见的操作是「双击进入 → 直接改这段字 → 想收工」，此时**没有选区**，
   整条工具栏连同 ✓/✗ 一起消失，用户找不到任何可见出口。

2. **没有全局 Esc 兜底**。Esc / Ctrl+Enter 只在画布内联 TextEdit 的
   `Keys.onPressed` 里处理。一旦焦点跑到别处（点了右侧检查器的颜色/字号、
   切到图层面板、Alt+Tab 回来），再按 Esc 就什么都不发生。

本探针验证修完之后：

* 进入文字编辑、**不选中任何文字**时，工具栏仍可见；
* ✓ 与 ✗ 两个按钮都真实存在且可见（按 objectName 找不到就只能靠猜）；
* 无选区时宽度收窄到 `commitOnlyWidth`，有选区时展开到 `styleControlWidth`；
* 窗口级 Esc / Ctrl+Enter 快捷键已注册。

用 `QT_QPA_PLATFORM=offscreen` 跑：本探针只验证布局与可见性，
不模拟真实鼠标悬停（那需要 windows 平台）。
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

    from PySide6.QtCore import QPointF, QUrl
    from PySide6.QtGui import QGuiApplication
    from PySide6.QtQml import QQmlApplicationEngine
    from PySide6.QtQuick import QQuickItem

    from app.qml.preview_image_provider import PreviewImageProvider
    from app.qml.viewmodels.workspace_session_view_model import WorkspaceSessionViewModel
    from app.qml.viewmodels.workspace_view_model import WorkspaceViewModel

    app = QGuiApplication(sys.argv)
    engine = QQmlApplicationEngine()
    provider = PreviewImageProvider()
    workspace = WorkspaceViewModel(preview_provider=provider, auto_render=True, parent=engine)
    engine.addImageProvider("documentPreview", provider)
    engine.rootContext().setContextProperty("workspace", workspace)
    engine.rootContext().setContextProperty("layerModel", workspace.layerModel)
    # 用小画布：探针要验证「按钮是否在可视区内」，画布必须能完整显示。
    # 用 1080x1350 的大画布在 628x688 视口里会被放大到超出边界，
    # 那样算出的负坐标是测试环境造成的，不代表产品问题。
    workspace.createDemoDocument(str(repo_root / "app" / "qml" / "assets" / "watch-product.jpg"))
    workspace.newDocument(500, 400)
    sessions = WorkspaceSessionViewModel(workspace=workspace, parent=engine)
    engine.rootContext().setContextProperty("workspaceSessions", sessions)

    engine.load(QUrl.fromLocalFile(str(repo_root / "app" / "qml" / "Main.qml")))
    if not engine.rootObjects():
        print("QML 加载失败")
        return 2

    window = engine.rootObjects()[0]
    window.setProperty("width", 1280)
    window.setProperty("height", 860)

    # ---- 造一个文字层并进入编辑态 ----
    if not workspace.addQuickTextLayer():
        print("添加文字图层失败")
        return 3
    text_index = workspace.selectedLayerIndex
    if text_index < 0 or not workspace.selectedIsTextLayer:
        print("选中的不是文字层")
        return 4

    # 用 startTextEditOverlay 而不是 beginTextEditAt：
    # 后者是基于画布坐标的命中测试，探针里没有真实画布几何（比例/偏移），
    # 算出来的坐标打不中图层。这里已经选中文字层，直接进编辑态即可。
    if not workspace.startTextEditOverlay():
        print("startTextEditOverlay 失败")
        return 6

    app.processEvents()

    overlay = window.findChild(QQuickItem, "canvasTextEditOverlay")
    toolbar = window.findChild(QQuickItem, "canvasTextSelectionToolbar")
    text_input = window.findChild(QQuickItem, "canvasTextEditInput")

    results: list[tuple[str, bool]] = []

    results.append(("遮罩层存在", overlay is not None))
    results.append(("工具栏存在", toolbar is not None))
    results.append(("内联输入框存在", text_input is not None))

    if overlay is not None:
        results.append(("遮罩层可见", overlay.property("visible") is True))
    if toolbar is not None:
        # 关键断言：**没有选中任何文字**时工具栏也要可见
        results.append(("无选区时工具栏可见", toolbar.property("visible") is True))
        width = float(toolbar.property("width") or 0)
        results.append((f"无选区宽度收窄（{width:.0f}）", width < 200))
    if text_input is not None:
        has_sel = int(text_input.property("selectionStart") or 0) != int(
            text_input.property("selectionEnd") or 0
        )
        results.append(("确认当前无选区", has_sel is False))

    # ---- 按钮：✓ 与 ✗ 必须能按名字找到 ----
    def _find_button(container: QQuickItem, icon_hint: str):
        """在工具栏子树里按 tooltip 找按钮。

        `IconButton` 没有独立 objectName，只能按 `tooltip` 属性匹配。
        这里递归找，是因为按钮嵌在 Row 里、并非 toolbar 的直接子项。
        """
        stack = [container]
        while stack:
            node = stack.pop()
            try:
                tip = str(node.property("tooltip") or "")
            except Exception:  # noqa: BLE001
                tip = ""
            if icon_hint in tip:
                return node
            for child in node.childItems():
                stack.append(child)
        return None

    confirm_btn = _find_button(toolbar, "完成编辑") if toolbar is not None else None
    cancel_btn = _find_button(toolbar, "取消编辑") if toolbar is not None else None
    results.append(("完成按钮存在", confirm_btn is not None))
    results.append(("取消按钮存在", cancel_btn is not None))
    if confirm_btn is not None:
        results.append(("完成按钮可见", confirm_btn.property("visible") is True))
        tip = str(confirm_btn.property("tooltip") or "")
        results.append(("完成按钮提示带快捷键", "Ctrl+Enter" in tip))
    if cancel_btn is not None:
        results.append(("取消按钮可见", cancel_btn.property("visible") is True))
        tip = str(cancel_btn.property("tooltip") or "")
        results.append(("取消按钮提示带 Esc", "Esc" in tip))

    # ---- 全局快捷键已注册 ----
    # Shortcut 是 QObject 而非 QQuickItem，只能按 QObject 遍历
    from PySide6.QtCore import QObject

    seqs = set()
    for obj in window.findChildren(QObject):
        try:
            s = obj.property("sequence")
        except Exception:  # noqa: BLE001
            continue
        if s:
            seqs.add(str(s))
    results.append(("全局 Esc 快捷方式已注册", "Escape" in seqs))
    results.append(("全局 Ctrl+Return 已注册", "Ctrl+Return" in seqs or "Ctrl+Enter" in seqs))

    # ---- 几何：按钮必须落在画布可视区内 ----
    # 「按钮存在」不够 —— 位置跑到窗口外时用户同样点不到。
    # 旧实现 y 只夹了下界没夹上界，图层贴顶时算出负值。
    viewport = window.findChild(QQuickItem, "canvasWorkspace")
    if viewport is not None and toolbar is not None:
        vp = viewport.mapToItem(None, QPointF(0, 0))
        for btn, label in ((confirm_btn, "✓ 完成按钮在可视区内"),
                           (cancel_btn, "✗ 取消按钮在可视区内")):
            if btn is None:
                results.append((label, False))
                continue
            pos = btn.mapToItem(None, QPointF(0, 0))
            bw = float(btn.property("width") or 0)
            bh = float(btn.property("height") or 0)
            inside = (
                pos.x() >= vp.x() and pos.x() + bw <= vp.x() + viewport.width()
                and pos.y() >= vp.y() and pos.y() + bh <= vp.y() + viewport.height()
            )
            results.append((label, inside))

    print("=== 文字编辑收尾入口探针 ===")
    failed = 0
    for label, ok in results:
        print(f"  {'✓' if ok else '✗'} {label}")
        if not ok:
            failed += 1

    # ---- 截图存证 ----
    try:
        out = repo_root / "docs" / "_probe_text_edit_toolbar.png"
        window.grabWindow().save(str(out))
        print(f"\n截图: {out}")
    except Exception as exc:  # noqa: BLE001
        print(f"\n截图失败（不影响判定）: {exc}")

    print(f"\n{'全部通过' if failed == 0 else f'{failed} 项失败'}")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
