from __future__ import annotations

from pathlib import Path
import re

import pytest


REPO_ROOT = Path(__file__).resolve().parents[1]
QML_ROOT = REPO_ROOT / "app" / "qml"


def _qml_component_blocks(source: str, component_name: str) -> list[str]:
    blocks: list[str] = []
    pattern = re.compile(rf"\b{re.escape(component_name)}\s*\{{")
    for match in pattern.finditer(source):
        depth = 0
        for index in range(match.end() - 1, len(source)):
            if source[index] == "{":
                depth += 1
            elif source[index] == "}":
                depth -= 1
                if depth == 0:
                    blocks.append(source[match.start():index + 1])
                    break
    return blocks


@pytest.mark.unit
def test_qml_theme_exposes_the_production_console_tokens():
    source = (QML_ROOT / "components" / "Theme.qml").read_text(encoding="utf-8")

    for token in (
        "bgApp",
        "bgBar",
        "bgPanel",
        "bgRaised",
        "bgControl",
        "bgHover",
        "bgSelected",
        "borderStrong",
        "focusRing",
        "textPrimary",
        "textSecondary",
        "textMuted",
        "textDisabled",
        "accent",
        "accentHover",
        "accentPressed",
        "accentSoft",
        "accentForeground",
        "info",
        "warning",
        "danger",
        "success",
        "overlayModal",
        "errorSurface",
        "errorBorder",
        "errorText",
        "successSurface",
        "successBorder",
        "progressTrack",
        "controlHeight",
        "commandHeight",
        "toolButtonSize",
    ):
        assert f"property color {token}" in source or f"property int {token}" in source


@pytest.mark.unit
def test_qml_component_library_covers_core_controls():
    component_names = {
        path.stem for path in (QML_ROOT / "components").glob("*.qml")
    }

    assert {
        "AppButton",
        "AppDialog",
        "AppDrawer",
        "AppIcon",
        "AppMenu",
        "AppProgressBar",
        "AppTextArea",
        "AppTextField",
        "FontSelectBox",
        "HermesField",
        "HermesPageTabs",
        "IconButton",
        "OptionTile",
        "AppIcons",
        "PropertySection",
        "SegmentedControl",
        "SelectBox",
        "StatusBanner",
        "Theme",
        "ToggleSwitch",
        "ValueBox",
    } <= component_names


@pytest.mark.unit
def test_qml_uses_semantic_lucide_icons_instead_of_raw_codepoints():
    main_source = (QML_ROOT / "Main.qml").read_text(encoding="utf-8")
    icon_source = (QML_ROOT / "components" / "AppIcon.qml").read_text(encoding="utf-8")
    registry_source = (QML_ROOT / "components" / "AppIcons.qml").read_text(encoding="utf-8")

    assert "property string iconName" in icon_source
    assert "import QtQuick.Controls.impl" in icon_source
    assert "IconImage" in icon_source
    assert "MultiEffect" not in icon_source
    assert "function source(iconName)" in registry_source
    assert 'property string circleDot: "circle-dot"' in registry_source
    assert (QML_ROOT / "icons" / "circle-dot.svg").exists()
    assert "iconName:" in main_source
    assert not re.search(r"glyph\s*:\s*[\"']\\u[0-9A-Fa-f]{4}", main_source)


@pytest.mark.unit
def test_main_qml_uses_shared_controls_for_inputs_and_overlays():
    main_source = (QML_ROOT / "Main.qml").read_text(encoding="utf-8")

    assert not re.search(
        r"^\s*(TextField|TextArea|Dialog|Drawer|Menu)\s*\{",
        main_source,
        flags=re.MULTILINE,
    )
    for component in (
        "AppDialog",
        "AppDrawer",
        "AppMenu",
        "AppProgressBar",
        "AppTextArea",
        "AppTextField",
        "StatusBanner",
    ):
        assert f"{component} {{" in main_source


@pytest.mark.unit
def test_app_dialogs_have_deterministic_geometry_and_content_item():
    """AppDialog 必须居中，且每个实例都要显式给出高度与 contentItem。

    Popup 默认定位在父项左上角。2026-11-04 预设工作台 4 个弹窗三样都漏了：
    贴在窗口左上角；默认 contentItem 的隐式高度与 ColumnLayout 的
    ``anchors.fill: parent`` 互相依赖导致尺寸塌缩，背景边框都没画出来，
    输入框/说明/按钮各按自己的坐标系散开、按钮垂直也不对齐。

    居中在 AppDialog 组件层统一兜底，调用点就不必各自记得写；但尺寸与
    内容容器必须由每个实例显式给出，没法在组件层代劳。
    """
    dialog_source = (QML_ROOT / "components" / "AppDialog.qml").read_text(encoding="utf-8")
    assert "anchors.centerIn: parent" in dialog_source

    for relative in ("Main.qml", "components/PresetWorkbench.qml"):
        source = (QML_ROOT / relative).read_text(encoding="utf-8")
        blocks = _qml_component_blocks(source, "AppDialog")
        assert blocks, f"{relative} 里没有 AppDialog 实例"
        for index, block in enumerate(blocks, start=1):
            assert "contentItem:" in block, (
                f"{relative} 第 {index} 个 AppDialog 缺显式 contentItem"
            )
            # 只检查属性声明区，避免把内部控件的 height: 误算成弹窗自身高度
            header = block.split("contentItem:", 1)[0]
            lines = [line.strip() for line in header.splitlines()]
            assert any(line.startswith("height:") for line in lines), (
                f"{relative} 第 {index} 个 AppDialog 缺显式 height"
            )


@pytest.mark.unit
def test_rename_category_dialog_has_a_reproducible_debug_entry():
    """漂移必须能用一条命令复现，否则回归测试只能靠肉眼看。"""
    launcher = "\n".join(
        (QML_ROOT / name).read_text(encoding="utf-8")
        for name in ("qml_main.py", "qml_debug_entries.py")
    )
    assert '"--show-rename-category"' in launcher
    assert 'setProperty("pendingRenameCategory", "促销卡券")' in launcher
    assert "args.show_rename_category" in launcher


@pytest.mark.unit
def test_layer_model_exposes_semantic_icon_name_and_keeps_legacy_glyph():
    source = (QML_ROOT / "viewmodels" / "layer_list_model.py").read_text(encoding="utf-8")

    assert 'QByteArray(b"iconName")' in source
    assert "def layer_icon_name" in source
    assert 'QByteArray(b"glyph")' in source


@pytest.mark.unit
def test_qml_icon_assets_are_included_in_both_packaging_paths():
    """QML 图标资源必须被打包。

    打包入口已收敛到 ``批图王.spec``（build.py 只负责按模式调用它），
    因此资源清单只维护一份、位于 spec 的 datas 里。这里断言「清单存在
    且图标真的在磁盘上」，两条打包路径共用它，不可能只覆盖其中一条。
    """
    build_source = (REPO_ROOT / "build.py").read_text(encoding="utf-8")
    spec_source = (REPO_ROOT / "批图王.spec").read_text(encoding="utf-8")

    assert "批图王.spec" in build_source, "build.py 必须走 spec，否则资源清单会双份维护"
    assert "app/qml/icons" in spec_source
    assert any((QML_ROOT / "icons").glob("*.svg"))


@pytest.mark.unit
def test_all_toggle_switches_have_accessible_names():
    main_source = (QML_ROOT / "Main.qml").read_text(encoding="utf-8")
    toggle_blocks = _qml_component_blocks(main_source, "ToggleSwitch")
    trailing_toggle_blocks = _qml_component_blocks(main_source, "TrailingToggle")

    assert toggle_blocks
    assert len(trailing_toggle_blocks) >= 4
    assert all("accessibleName:" in block for block in toggle_blocks + trailing_toggle_blocks)


@pytest.mark.unit
def test_option_tile_supports_compact_and_accessible_selection_modes():
    source = (QML_ROOT / "components" / "OptionTile.qml").read_text(encoding="utf-8")

    for declaration in (
        "property string title",
        "property string detail",
        "property bool selected",
        "property bool compact",
        "property bool exclusive",
        "signal activated()",
    ):
        assert declaration in source
    assert "Keys.onSpacePressed: activated()" in source
    assert "Keys.onReturnPressed: activated()" in source
    assert "exclusive ? Accessible.RadioButton : Accessible.CheckBox" in source
    assert "Accessible.checked: selected" in source


@pytest.mark.unit
def test_new_canvas_dialog_offers_editable_quick_presets():
    main_source = (QML_ROOT / "Main.qml").read_text(encoding="utf-8")

    for preset in (
        '{ name: "方形图", width: 800, height: 800 }',
        '{ name: "横版 16:9", width: 1280, height: 720 }',
        '{ name: "竖版 9:16", width: 1080, height: 1920 }',
    ):
        assert preset in main_source
    assert 'property string quickPresetsJson: ""' in main_source
    assert "function replaceQuickCanvasPreset(" in main_source
    assert 'objectName: "quickCanvasPresetDialog"' in main_source
    assert 'tooltip: "编辑常用尺寸"' in main_source
    assert "buttonSize: 32" in main_source


@pytest.mark.unit
def test_canvas_quick_actions_and_image_drop_contract():
    main_source = (QML_ROOT / "Main.qml").read_text(encoding="utf-8")

    assert "iconName: AppIcons.fileNew" not in main_source
    # tooltip 在 2026-11-16 补上了快捷键后缀「新建文档（Ctrl+N）」。
    # 用前缀匹配，避免以后微调文案就误报。
    assert 'tooltip: "新建文档' in main_source
    assert 'label: "新建画布"' in main_source
    assert 'tooltip: "添加素材文件夹"' not in main_source
    assert "DropArea {" in main_source
    assert "drag.hasUrls && window.hasSupportedImageUrl(drag.urls)" in main_source
    assert "window.addDroppedImages(drop.urls)" in main_source
    assert "workspace.addImageLayer(String(urlValue))" in main_source


@pytest.mark.unit
def test_binding_drawer_keeps_empty_state_and_creation_footer_accessible():
    main_source = (QML_ROOT / "Main.qml").read_text(encoding="utf-8")

    assert 'objectName: "bindingEmptyState"' in main_source
    assert 'text: "请先选择至少 2 个图层"' in main_source
    assert 'text: "返回选择图层"' in main_source
    assert 'objectName: "bindingCreationFooter"' in main_source
    assert "Layout.preferredHeight: Math.max(140, dataRelationsDrawer.height - 470)" in main_source


@pytest.mark.unit
def test_compact_inspector_fields_keep_readable_layout_widths():
    main_source = (QML_ROOT / "Main.qml").read_text(encoding="utf-8")
    value_box_source = (QML_ROOT / "components" / "ValueBox.qml").read_text(encoding="utf-8")
    paired_source = (QML_ROOT / "components" / "PairedInspectorValue.qml").read_text(encoding="utf-8")
    theme_source = (QML_ROOT / "components" / "Theme.qml").read_text(encoding="utf-8")

    assert "import QtQuick.Layouts" in value_box_source
    assert "Layout.minimumWidth: 64" in value_box_source
    assert "inspectorLabelColWidth: 64" in theme_source
    assert "inspectorCompactLabelColWidth: 52" in theme_source
    assert "inspectorColSpacing: 12" in theme_source
    assert "inspectorPairBreakpoint: 320" in theme_source
    assert "inspectorTextEditorMaxWidth: 400" in theme_source
    assert "inspectorRowHeight: compactControlHeight" in theme_source
    assert "Layout.fillWidth: true" in value_box_source
    # P1-5 拆分：内联 component 迁入 components/（独立 .qml 根类型）
    assert "ValueBox {" in paired_source
    assert "Layout.fillWidth: true" in main_source


@pytest.mark.unit
def test_inspector_field_labels_never_elide_and_follow_the_four_pixel_grid():
    main_source = (QML_ROOT / "Main.qml").read_text(encoding="utf-8")
    theme_source = (QML_ROOT / "components" / "Theme.qml").read_text(encoding="utf-8")
    field_source = (QML_ROOT / "components" / "HermesField.qml").read_text(encoding="utf-8")
    section_source = (QML_ROOT / "components" / "PropertySection.qml").read_text(encoding="utf-8")
    inspector_row_source = (QML_ROOT / "components" / "InspectorRow.qml").read_text(encoding="utf-8")
    compact_field_source = (QML_ROOT / "components" / "CompactInspectorField.qml").read_text(encoding="utf-8")

    assert "elide: Text.ElideNone" in field_source
    assert "wrapMode: Text.NoWrap" in field_source
    assert "elide: Text.ElideRight" not in field_source
    assert "horizontalAlignment: Text.AlignLeft" in field_source
    assert "horizontalAlignment: root.compact && root.horizontal" not in field_source
    assert "GridLayout {" in field_source
    assert "Layout.preferredWidth: root.horizontal ? root.labelWidth : -1" in field_source

    for declaration in (
        "inspectorPanelWidth: 320",
        "sectionHeaderHeight: 40",
        "inspectorLabelColWidth: 64",
        "inspectorCompactLabelColWidth: 52",
        "inspectorColSpacing: 12",
        "inspectorRowSpacing: 8",
        "inspectorSectionGutter: 12",
    ):
        assert declaration in theme_source

    assert "anchors.leftMargin: Theme.inspectorSectionGutter" in section_source
    assert "anchors.rightMargin: Theme.inspectorSectionGutter" in section_source
    assert "anchors.topMargin: Theme.inspectorRowSpacing" in section_source
    assert "spacing: Theme.inspectorRowSpacing" in section_source
    assert "color: Theme.bgRaised" in section_source
    assert "font.pixelSize: Theme.fontSizeSm" in section_source
    assert "property int minimumControlHeight: 0" in field_source
    assert "Layout.minimumHeight: root.minimumControlHeight" in field_source
    assert "minimumControlHeight: Theme.inputHeightMd" in inspector_row_source
    assert "minimumControlHeight: Theme.inputHeightMd" in compact_field_source
    assert "spacing: 3" not in section_source


@pytest.mark.unit
def test_inspector_uses_hermes_upstream_component_contracts():
    main_source = (QML_ROOT / "Main.qml").read_text(encoding="utf-8")
    theme_source = (QML_ROOT / "components" / "Theme.qml").read_text(encoding="utf-8")
    field_source = (QML_ROOT / "components" / "HermesField.qml").read_text(encoding="utf-8")
    tabs_source = (QML_ROOT / "components" / "HermesPageTabs.qml").read_text(encoding="utf-8")
    button_source = (QML_ROOT / "components" / "AppButton.qml").read_text(encoding="utf-8")
    switch_source = (QML_ROOT / "components" / "ToggleSwitch.qml").read_text(encoding="utf-8")
    inspector_row_source = (QML_ROOT / "components" / "InspectorRow.qml").read_text(encoding="utf-8")
    compact_field_source = (QML_ROOT / "components" / "CompactInspectorField.qml").read_text(encoding="utf-8")

    for token in (
        "space1",
        "space2",
        "buttonHeightXs",
        "buttonHeightSm",
        "buttonHeightMd",
        "buttonHeightLg",
        "inputHeightSm",
        "inputHeightMd",
        "inputHeightLg",
        "inputPaddingX",
        "tabHeight",
        "switchWidth",
        "switchHeight",
        "switchThumbSize",
    ):
        assert f"property int {token}" in theme_source

    for declaration in (
        'property string orientation: "vertical"',
        "property string label",
        "property string hint",
        "property string error",
        "property bool required",
        "default property alias controls",
    ):
        assert declaration in field_source
    assert "font.pixelSize: Theme.fieldLabelFontSize" in field_source
    assert "font.pixelSize: Theme.fieldHintFontSize" in field_source

    assert "Accessible.role: Accessible.PageTabList" in tabs_source
    assert "Keys.onLeftPressed" in tabs_source
    assert "Keys.onRightPressed" in tabs_source
    assert "height: Theme.tabHeight" in tabs_source

    for variant in ('"solid"', '"soft"', '"outline"', '"ghost"', '"plain"'):
        assert variant in button_source
    assert "property string tone" in button_source
    assert "property string size" in button_source

    assert "implicitWidth: Theme.switchWidth" in switch_source
    assert "implicitHeight: Theme.switchHeight" in switch_source
    assert "width: Theme.switchThumbSize" in switch_source

    # P1-5 拆分：内联 component 迁入 components/（独立 .qml 根类型为 HermesField）
    assert "HermesField {" in inspector_row_source
    assert "HermesField {" in compact_field_source
    assert "HermesPageTabs {" in main_source
    assert 'items: ["基本参数", "更多参数"]' in main_source


@pytest.mark.unit
def test_inspector_tab_switch_keeps_a_stable_single_axis_layout():
    main_source = (QML_ROOT / "Main.qml").read_text(encoding="utf-8")
    scroll_block = next(
        block
        for block in _qml_component_blocks(main_source, "ScrollView")
        if 'objectName: "inspectorScroll"' in block
    )
    grid_block = next(
        block
        for block in _qml_component_blocks(main_source, "GridLayout")
        if "id: propertyInspectorColumn" in block
    )
    ordered_sections = [
        block
        for block in _qml_component_blocks(grid_block, "PropertySection")
        if "Layout.row:" in block
    ]

    assert "contentWidth: availableWidth" in scroll_block
    assert "width: inspectorScroll.contentWidth" in grid_block
    assert len(ordered_sections) >= 10
    assert all("Layout.fillWidth: true" in block for block in ordered_sections)
    assert "contentItem.contentX = 0" in main_source
    assert "contentItem.contentY = Math.max(0" in main_source


@pytest.mark.unit
def test_inspector_uses_one_section_title_layer_and_hairline_rules():
    main_source = (QML_ROOT / "Main.qml").read_text(encoding="utf-8")

    assert "component InspectorModuleHeader" not in main_source
    assert "InspectorModuleHeader {" not in main_source
    assert "height: 1" in main_source
    assert "Layout.fillWidth: true" in main_source


@pytest.mark.unit
def test_field_controls_fill_the_flexible_column_by_default():
    component_sources = {
        path.name: path.read_text(encoding="utf-8")
        for path in (QML_ROOT / "components").glob("*.qml")
    }

    for name in ("AppTextArea.qml", "FontSelectBox.qml", "ValueBox.qml"):
        assert "Layout.fillWidth: true" in component_sources[name]
        assert "import QtQuick.Layouts" in component_sources[name]
    # SegmentedControl 仍默认填满所在列，但必须允许调用方关掉：
    # 顶栏「网格/列表」和导出「PNG/JPG」是固定宽度，靠的是 fillWidth: false。
    segmented = component_sources["SegmentedControl.qml"]
    assert "property bool fillWidth: true" in segmented
    assert "Layout.fillWidth: root.fillWidth" in segmented
    assert "Layout.fillWidth: true" not in segmented
    assert "import QtQuick.Layouts" in segmented
    for name in ("AppTextField.qml", "SelectBox.qml"):
        assert "property bool fullWidth: true" in component_sources[name]
        assert "Layout.fillWidth: fullWidth" in component_sources[name]
        assert "import QtQuick.Layouts" in component_sources[name]
    for name in ("FontSelectBox.qml", "SelectBox.qml", "SegmentedControl.qml"):
        assert "Layout.minimumWidth: 0" in component_sources[name]


@pytest.mark.unit
def test_fixed_width_controls_opt_out_of_stretching_explicitly():
    """顶栏/导出行的控件宽度由内容决定，必须显式关掉填满。

    回归背景：SelectBox 与 SegmentedControl 曾在根节点写死 `Layout.fillWidth: true`，
    调用方的 Layout.preferredWidth 被静默忽略 —— 预设工作台排序框 116 被拉成 389，
    「网格/列表」86 被拉成 291，批量导出的「299」输入框被挤到约 67px。
    """
    workbench = (QML_ROOT / "components" / "PresetWorkbench.qml").read_text(encoding="utf-8")
    main_source = (QML_ROOT / "Main.qml").read_text(encoding="utf-8")

    assert "fullWidth: false" in workbench
    assert "fillWidth: false" in workbench
    # 批量导出的格式切换是固定 158px，同排还有体积输入框，不能吃掉整行
    format_block_start = main_source.index("id: batchFormatControl")
    assert "fillWidth: false" in main_source[format_block_start - 120:format_block_start + 160]


@pytest.mark.unit
def test_layer_sidebar_resizes_while_inspector_uses_a_fixed_compact_width():
    main_source = (QML_ROOT / "Main.qml").read_text(encoding="utf-8")
    theme_source = (QML_ROOT / "components" / "Theme.qml").read_text(encoding="utf-8")
    resize_handle_source = (QML_ROOT / "components" / "SidebarResizeHandle.qml").read_text(encoding="utf-8")

    for token in (
        "layerPanelMinWidth",
        "layerPanelMaxWidth",
        "inspectorPanelWidth",
        "canvasMinWidth",
        "sidebarResizeHandleWidth",
        "sidebarResizeStep",
    ):
        assert f"property int {token}" in theme_source

    for marker in (
        'category: "sidebarLayout"',
        "property real layerPanelWidth: -1",
        "function setLayerPanelWidth(value)",
        "function resetLayerPanelWidth()",
        "id: layerPanelResizeHandle",
        "Layout.preferredWidth: window.layerPanelWidth",
        "Layout.minimumWidth: Theme.inspectorPanelWidth",
        "Layout.preferredWidth: Theme.inspectorPanelWidth",
        "Layout.maximumWidth: Theme.inspectorPanelWidth",
    ):
        assert marker in main_source
    # P1-5 拆分：SidebarResizeHandle 组件体内标记迁入 components/SidebarResizeHandle.qml
    for marker in (
        "onDoubleClicked: resizeHandle.resetRequested()",
        "onPositionChanged: mouse =>",
        "previousX = resizeMouse.mapToItem(null, mouse.x, mouse.y).x",
        "var sceneX = resizeMouse.mapToItem(null, mouse.x, mouse.y).x",
        "var delta = sceneX - previousX",
        "resizeHandle.dragMoved(delta)",
    ):
        assert marker in resize_handle_source
    for obsolete_marker in (
        "property real inspectorPanelWidth",
        "function setInspectorPanelWidth(value)",
        "function resetInspectorPanelWidth()",
        "id: inspectorResizeHandle",
        "objectName: \"inspectorResizeHandle\"",
        "inspectorPanelMinWidth",
        "inspectorPanelMaxWidth",
    ):
        assert obsolete_marker not in main_source
        assert obsolete_marker not in theme_source
    assert "inspectorPanelWidth: 320" in theme_source
    assert "Layout.maximumWidth: Theme.inspectorTextEditorMaxWidth" in main_source


@pytest.mark.unit
def test_inspector_uses_adaptive_semantic_pair_grids_without_collapsed_sections():
    main_source = (QML_ROOT / "Main.qml").read_text(encoding="utf-8")
    grid_source = (QML_ROOT / "components" / "HermesAdaptiveFieldGrid.qml").read_text(encoding="utf-8")

    assert "component AdaptiveInspectorGrid: HermesAdaptiveFieldGrid" not in main_source
    adaptive_grid_source = (QML_ROOT / "components" / "AdaptiveInspectorGrid.qml").read_text(encoding="utf-8")
    assert "HermesAdaptiveFieldGrid {" in adaptive_grid_source
    assert "columns: width >= pairBreakpoint ? 2 : 1" in grid_source
    for grid_id in (
        "vectorPathCompactGrid",
        "layerTransformCompactGrid",
        "randomPositionCompactGrid",
        "randomScaleCompactGrid",
        "randomRotationCompactGrid",
        "overlayCompactGrid",
    ):
        assert f"id: {grid_id}" in main_source

    assert "expanded: false" not in main_source
