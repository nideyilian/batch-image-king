"""红框模板 → 预设 → 多标签遍历导出 全链路测试。"""
from __future__ import annotations

import time
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from app.models.document import Document
from app.qml.viewmodels.multi_tab_export_view_model import MultiTabExportViewModel
from app.qml.viewmodels.preset_manager_view_model import PresetManagerViewModel
from app.qml.viewmodels.workspace_session_view_model import WorkspaceSessionViewModel
from app.qml.viewmodels.workspace_view_model import WorkspaceViewModel
from app.utils.preset_manager import PresetManager

RED = (230, 30, 30)


def _wait_until(qapp, predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        qapp.processEvents()
        if predicate():
            return
        time.sleep(0.01)
    qapp.processEvents()
    assert predicate(), "等待多标签导出状态超时"


def _draw_marked(path: Path, box=(100, 80, 200, 160)) -> None:
    image = Image.new("RGB", (600, 400), "white")
    draw = ImageDraw.Draw(image)
    x, y, w, h = box
    draw.rectangle((x, y - 24, x + 110, y - 1), fill=RED)
    draw.rectangle((x, y, x + w - 1, y + h - 1), outline=RED, width=6)
    image.save(path)


def _make_inputs(tmp_path: Path, templates=("t1", "t2"), assets=3):
    marked_dir = tmp_path / "marked"
    bg_dir = tmp_path / "bg"
    assets_dir = tmp_path / "assets"
    for d in (marked_dir, bg_dir, assets_dir):
        d.mkdir()
    for name in templates:
        _draw_marked(marked_dir / f"{name}_redbox.png")
        Image.new("RGB", (600, 400), "white").save(bg_dir / f"{name}.png")
    for i in range(assets):
        Image.new("RGB", (120, 80), (i * 50, 90, 130)).save(assets_dir / f"p{i}.png")
    return marked_dir, bg_dir, assets_dir


def _build_workspace():
    document = Document()
    document.create_new(320, 240)
    workspace = WorkspaceViewModel(document=document, auto_render=False)
    sessions = WorkspaceSessionViewModel(workspace=workspace)
    return workspace, sessions


@pytest.mark.integration
def test_generate_redbox_preset_creates_pages_and_opens_tabs(qapp, tmp_path: Path):
    workspace, sessions = _build_workspace()
    manager = PresetManager(app_dir=tmp_path / "data", copy_initial=False)
    view_model = PresetManagerViewModel(workspace, sessions, manager=manager)
    marked, bg, assets = _make_inputs(tmp_path, templates=("t1", "t2"), assets=3)

    result = view_model.generateRedboxPreset(str(marked), str(bg), str(assets), "红框批量模板")

    assert result["ok"] is True, result
    assert result["presetName"] == "红框批量模板"
    assert result["pages"] == 2
    assert result["assets"] == 3
    assert result["total"] == 6
    assert result["titles"] == ["t1", "t2"]
    # 原 1 个初始标签页 + 新打开 2 页
    assert sessions.count == 3
    assert sessions.documentAt(1).tab_name == "t1"
    assert sessions.documentAt(2).tab_name == "t2"
    for index in (1, 2):
        document = sessions.documentAt(index)
        assert [layer.name for layer in document.layers] == ["模板底图", "素材图"]
        holder = document.layers[1]
        assert holder.fit_mode == 1
        assert holder.is_folder is True
        assert holder.image_source == str(assets)

    # 换一个预设名再生成：按新名字保存新预设，不覆盖旧预设
    again = view_model.generateRedboxPreset(str(marked), str(bg), str(assets), "红框批量模板二")
    assert again["ok"] is True
    assert again["reused"] is False
    assert again["presetName"] == "红框批量模板二"

    # 同一组源文件夹 + 同一预设名再提交：复用已生成的页，不新建标签页/预设
    tabs_before = sessions.count
    reused = view_model.generateRedboxPreset(str(marked), str(bg), str(assets), "红框批量模板")
    assert reused["ok"] is True
    assert reused["reused"] is True
    assert reused["presetId"] == result["presetId"]
    assert reused["pages"] == 2
    assert sessions.count == tabs_before


@pytest.mark.integration
def test_clear_traverse_limits_restores_full_combinations(qapp, tmp_path: Path):
    workspace, sessions = _build_workspace()
    manager = PresetManager(app_dir=tmp_path / "data", copy_initial=False)
    view_model = PresetManagerViewModel(workspace, sessions, manager=manager)
    marked, bg, assets = _make_inputs(tmp_path, templates=("t1",), assets=3)
    assert view_model.generateRedboxPreset(str(marked), str(bg), str(assets), "红框上限")["ok"] is True

    export_model = MultiTabExportViewModel(workspace, sessions)
    export_model.outputDirectory = str(tmp_path / "out")
    export_model.traverseMode = True
    row = next(
        index for index in range(export_model.count)
        if export_model.data(export_model.index(index, 0), export_model.TitleRole) == "t1"
    )
    assert export_model.setAllDocumentCounts(2) > 0
    assert export_model.data(export_model.index(row, 0), export_model.CountRole) == 2
    assert export_model.clearTraverseLimits() > 0
    assert export_model.data(export_model.index(row, 0), export_model.CountRole) == 3


@pytest.mark.integration
def test_generate_redbox_preset_reports_invalid_inputs(qapp, tmp_path: Path):
    workspace, sessions = _build_workspace()
    manager = PresetManager(app_dir=tmp_path / "data", copy_initial=False)
    view_model = PresetManagerViewModel(workspace, sessions, manager=manager)
    marked, bg, assets = _make_inputs(tmp_path, templates=("t1",), assets=1)

    assert view_model.generateRedboxPreset(str(tmp_path / "missing"), str(bg), str(assets), "")["ok"] is False
    empty_assets = tmp_path / "empty"
    empty_assets.mkdir()
    assert view_model.generateRedboxPreset(str(marked), str(bg), str(empty_assets), "")["ok"] is False
    assert view_model.count == 0


@pytest.mark.integration
def test_multi_tab_traverse_uses_each_page_combination_count(qapp, tmp_path: Path):
    workspace, sessions = _build_workspace()
    manager = PresetManager(app_dir=tmp_path / "data", copy_initial=False)
    view_model = PresetManagerViewModel(workspace, sessions, manager=manager)
    marked, bg, assets = _make_inputs(tmp_path, templates=("t1", "t2"), assets=3)
    assert view_model.generateRedboxPreset(str(marked), str(bg), str(assets), "红框遍历")["ok"] is True

    calls = []

    def runner(document, **kwargs):
        calls.append((document.tab_name, kwargs["count"], kwargs["traverse_mode"], kwargs["directory"]))
        document.export_progress_updated.emit(kwargs["count"])
        return True

    export_model = MultiTabExportViewModel(workspace, sessions, runner=runner)
    export_model.outputDirectory = str(tmp_path / "out")
    export_model.filenameTemplate = "img_{number:02d}"
    export_model.traverseMode = True
    assert export_model.useTitlesAsSubdirectories() >= 2

    rows = {
        export_model.data(export_model.index(row, 0), export_model.TitleRole): (
            export_model.data(export_model.index(row, 0), export_model.CountRole),
            export_model.data(export_model.index(row, 0), export_model.SubdirectoryRole),
        )
        for row in range(export_model.count)
    }
    # 初始空白文档没有素材池 → 遍历组合数为 0（不应把空页排进导出队列）
    assert rows["未命名-1.cmp"][0] == 0
    # 两个红框模板页各 3 个组合
    assert rows["t1"] == (3, "t1")
    assert rows["t2"] == (3, "t2")
    assert export_model.totalImages == 6

    # 关掉空的初始标签页（无素材池，遍历模式组合数为 0）
    first_title = export_model.data(export_model.index(0, 0), export_model.TitleRole)
    if first_title not in ("t1", "t2"):
        assert export_model.setDocumentEnabled(0, False) is True
    assert export_model.totalImages == 6

    assert export_model.startExport() is True
    _wait_until(qapp, lambda: not export_model.running)

    assert sorted(calls) == [
        ("t1", 3, True, str(tmp_path / "out" / "t1")),
        ("t2", 3, True, str(tmp_path / "out" / "t2")),
    ]
    assert export_model.succeeded is True
    assert export_model.completedImages == 6

    # 关闭遍历模式后回到每页自定义数量（默认 10），便于确认不污染原有行为
    export_model.traverseMode = False
    assert export_model.totalImages == 10 * export_model.selectedDocumentCount


@pytest.mark.integration
def test_multi_tab_traverse_count_is_editable_and_capped(qapp, tmp_path: Path):
    """遍历模式下也能设置生成数量：按页设上限、不得超过组合数、可批量套用。"""
    workspace, sessions = _build_workspace()
    manager = PresetManager(app_dir=tmp_path / "data", copy_initial=False)
    view_model = PresetManagerViewModel(workspace, sessions, manager=manager)
    marked, bg, assets = _make_inputs(tmp_path, templates=("t1", "t2"), assets=4)
    assert view_model.generateRedboxPreset(str(marked), str(bg), str(assets), "红框数量")["ok"] is True

    export_model = MultiTabExportViewModel(workspace, sessions)
    export_model.outputDirectory = str(tmp_path / "out")
    export_model.traverseMode = True
    rows = {
        export_model.data(export_model.index(row, 0), export_model.TitleRole): row
        for row in range(export_model.count)
    }
    t1, t2 = rows["t1"], rows["t2"]
    assert export_model.data(export_model.index(t1, 0), export_model.CountRole) == 4

    # 修改单页数量为 2 → 只导出前 2 张
    assert export_model.setDocumentCount(t1, 2) is True
    assert export_model.data(export_model.index(t1, 0), export_model.CountRole) == 2
    # 超过组合数按组合数封顶
    assert export_model.setDocumentCount(t2, 99) is True
    assert export_model.data(export_model.index(t2, 0), export_model.CountRole) == 4

    # 批量设置（红框弹窗的「生成数量」）：全部页套用且封顶
    assert export_model.setAllDocumentCounts(1) == export_model.count
    assert export_model.data(export_model.index(t1, 0), export_model.CountRole) == 1
    assert export_model.data(export_model.index(t2, 0), export_model.CountRole) == 1
    assert export_model.setDocumentCount(t1, 0) is False

    calls = []

    def runner(document, **kwargs):
        calls.append((document.tab_name, kwargs["count"]))
        document.export_progress_updated.emit(kwargs["count"])
        return True

    export_model._runner = runner
    export_model.setDocumentEnabled(0, False) if export_model.data(export_model.index(0, 0), export_model.TitleRole) not in ("t1", "t2") else None
    assert export_model.startExport() is True
    _wait_until(qapp, lambda: not export_model.running)
    assert sorted(calls) == [("t1", 1), ("t2", 1)]
    assert export_model.completedImages == export_model.totalImages


@pytest.mark.unit
def test_redbox_dialog_can_be_reopened_after_generate_and_export():
    """生成并导出之后必须还能再次打开弹窗修改参数。

    - 多标签导出抽屉里要有可见的「红框模板设置…」入口（导出中也可点击）；
    - 「更多命令」里的入口不再被 operationsBlocked 卡死（只打开弹窗，不改文档）；
    - 提交时若导出仍在跑，给出明确提示而不是静默失败。
    """
    qml = (Path(__file__).resolve().parents[1] / "app/qml/Main.qml").read_text(encoding="utf-8")
    assert 'objectName: "redboxReopenButton"' in qml
    assert 'label: "红框模板设置…"' in qml
    assert "onClicked: redboxTemplateDialog.openFresh()" in qml

    menu_start = qml.index('text: "红框模板批量贴图…"')
    menu_block = qml[menu_start : menu_start + 160]
    assert "onTriggered: redboxTemplateDialog.openFresh()" in menu_block
    assert "operationsBlocked" not in menu_block

    dialog_start = qml.index("id: redboxTemplateDialog")
    submit_start = qml.index("function submit()", dialog_start)
    submit_block = qml[submit_start : qml.index("\n        contentItem:", submit_start)]
    assert "multiTabExport.running" in submit_block
    assert "clearTraverseLimits()" in submit_block


@pytest.mark.integration
def test_distribute_total_count_splits_across_selected_tabs(qapp, tmp_path: Path):
    """「总张数」自动均分：普通模式按总数平分带余数，遍历模式按各页组合数封顶。"""
    workspace, sessions = _build_workspace()
    manager = PresetManager(app_dir=tmp_path / "data", copy_initial=False)
    view_model = PresetManagerViewModel(workspace, sessions, manager=manager)
    marked, bg, assets = _make_inputs(tmp_path, templates=("t1", "t2", "t3"), assets=4)
    assert view_model.generateRedboxPreset(str(marked), str(bg), str(assets), "红框总张数")["ok"] is True

    export_model = MultiTabExportViewModel(workspace, sessions)
    export_model.outputDirectory = str(tmp_path / "out")
    title_rows = {
        export_model.data(export_model.index(row, 0), export_model.TitleRole): row
        for row in range(export_model.count)
    }
    if "未命名-1.cmp" in title_rows:
        assert export_model.setDocumentEnabled(title_rows["未命名-1.cmp"], False) is True
    selected = sorted(title_rows[name] for name in ("t1", "t2", "t3"))

    def counts():
        return [
            export_model.data(export_model.index(row, 0), export_model.CountRole)
            for row in selected
        ]

    # 普通模式：100 张均分到 3 页 → 34 / 33 / 33
    assert export_model.distributeTotalCount(100) == 100
    assert counts() == [34, 33, 33]
    assert export_model.totalImages == 100

    # 遍历模式：每页最多 4 个组合（共 12 张），10 张 → 4 / 3 / 3
    export_model.traverseMode = True
    assert export_model.distributeTotalCount(10) == 10
    assert counts() == [4, 3, 3]
    # 请求超出可用组合 → 按上限封顶并返回实际分配总数
    assert export_model.distributeTotalCount(100) == 12
    assert counts() == [4, 4, 4]
    assert export_model.distributeTotalCount(0) == 0


@pytest.mark.integration
def test_generate_redbox_preset_custom_canvas_and_layer_count_rebuilds_in_place(
    qapp, tmp_path: Path
):
    workspace, sessions = _build_workspace()
    manager = PresetManager(app_dir=tmp_path / "data", copy_initial=False)
    view_model = PresetManagerViewModel(workspace, sessions, manager=manager)
    marked, bg, assets = _make_inputs(tmp_path, templates=("t1", "t2"), assets=3)

    first = view_model.generateRedboxPreset(str(marked), str(bg), str(assets), "红框尺寸图层")
    assert first["ok"] is True
    assert first["rebuilt"] is False
    assert first["total"] == 6

    # 只填宽不填高 → 拒绝
    bad = view_model.generateRedboxPreset(
        str(marked), str(bg), str(assets), "红框尺寸图层", 1200, 0, 1
    )
    assert bad["ok"] is False
    # 图层数量越界 → 拒绝
    bad_layers = view_model.generateRedboxPreset(
        str(marked), str(bg), str(assets), "红框尺寸图层", 0, 0, 99
    )
    assert bad_layers["ok"] is False

    tabs_before = sessions.count
    presets_before = view_model.count
    rebuilt = view_model.generateRedboxPreset(
        str(marked), str(bg), str(assets), "红框尺寸图层", 1200, 800, 2
    )
    assert rebuilt["ok"] is True
    assert rebuilt["rebuilt"] is True
    assert rebuilt["presetId"] == first["presetId"]
    assert rebuilt["pages"] == 2
    assert rebuilt["assets"] == 3
    assert rebuilt["total"] == 2 * (3 ** 2)
    # 原地重建：不新增标签页、不新增预设卡片
    assert sessions.count == tabs_before
    assert view_model.count == presets_before

    page = next(
        sessions.documentAt(i)
        for i in range(sessions.count)
        if getattr(sessions.documentAt(i), "tab_name", "") == "t1"
    )
    assert (page.canvas_width, page.canvas_height) == (1200, 800)
    assert [layer.name for layer in page.layers] == ["模板底图", "素材图", "素材图2"]
    # 原红框 (100, 80, 200, 160) 在 600×400 → 1200×800 下翻倍
    for holder in page.layers[1:]:
        assert (holder.x, holder.y, holder.width, holder.height) == (200, 160, 400, 320)

    # 参数不变再提交 → 直接复用，不再重建
    reused = view_model.generateRedboxPreset(
        str(marked), str(bg), str(assets), "红框尺寸图层", 1200, 800, 2
    )
    assert reused["ok"] is True
    assert reused["reused"] is True
    assert reused["rebuilt"] is False
    assert sessions.count == tabs_before


@pytest.mark.integration
def test_flat_output_exports_all_pages_into_one_folder_with_continuous_numbering(
    qapp, tmp_path: Path
):
    workspace, sessions = _build_workspace()
    manager = PresetManager(app_dir=tmp_path / "data", copy_initial=False)
    view_model = PresetManagerViewModel(workspace, sessions, manager=manager)
    marked, bg, assets = _make_inputs(tmp_path, templates=("t1", "t2"), assets=3)
    assert view_model.generateRedboxPreset(str(marked), str(bg), str(assets), "红框平铺")["ok"] is True

    calls = []

    def runner(document, **kwargs):
        calls.append(
            (document.tab_name, kwargs["directory"], kwargs["start_index"], kwargs["count"])
        )
        document.export_progress_updated.emit(kwargs["count"])
        return True

    export_model = MultiTabExportViewModel(workspace, sessions, runner=runner)
    export_model.outputDirectory = str(tmp_path / "out")
    export_model.filenameTemplate = "img_{number:04d}"
    export_model.traverseMode = True
    export_model.flatOutput = True
    first_title = export_model.data(export_model.index(0, 0), export_model.TitleRole)
    if first_title not in ("t1", "t2"):
        assert export_model.setDocumentEnabled(0, False) is True
    assert export_model.totalImages == 6

    assert export_model.startExport() is True
    _wait_until(qapp, lambda: not export_model.running)
    assert export_model.succeeded is True

    out_dir = str(tmp_path / "out")
    # 所有模板都写到同一个目录，起始序号首尾相接（1、4），互不覆盖
    assert sorted(calls) == [
        ("t1", out_dir, 1, 3),
        ("t2", out_dir, 4, 3),
    ]
    rows = {
        export_model.data(export_model.index(row, 0), export_model.TitleRole): export_model.data(
            export_model.index(row, 0), export_model.StartIndexRole
        )
        for row in range(export_model.count)
    }
    assert rows["t1"] == 1 and rows["t2"] == 4


@pytest.mark.unit
def test_redbox_dialog_exposes_size_layer_controls_and_flat_export():
    qml = (Path(__file__).resolve().parents[1] / "app/qml/Main.qml").read_text(encoding="utf-8")
    dialog_start = qml.index("id: redboxTemplateDialog")
    dialog_end = qml.index("FileDialog {", dialog_start)
    dialog = qml[dialog_start:dialog_end]
    for token in ("输出尺寸", "图层数量", "outputWidth", "outputHeight", "layerCount", "flatOutput = true"):
        assert token in dialog
    assert "useTitlesAsSubdirectories()" not in dialog
    assert "合并输出" in qml
    assert "multiTabExport.flatOutput" in qml
