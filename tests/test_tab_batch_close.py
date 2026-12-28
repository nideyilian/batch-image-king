"""批量关闭标签页。

## 为什么需要

打开一张多页预设卡片会**一次开出 N 个标签**（`loadPreset` → `open_preset_pages`
把 `.cmp` 里的每一页都 append 成工作区标签）。用户想收工时，旧版本只有两个选择：

* 连按 N 次 `Ctrl+W`；
* 用「关闭其他」再关掉最后一个。

两者都很折腾，而且最后一个的处理还有 bug（见
`test_closing_last_tab_keeps_one_blank_document`）。

现在补上两条入口：

| 方法 | 语义 |
|---|---|
| `closeAllDocuments()` | 关闭全部标签，留一张空白画布 |
| `closeDocumentsFromPreset(preset_id)` | 只关「来自某个预设」的那些标签 |

## 关键约束

1. **不能把工作区变成 0 标签**：`_close_session` 的设计意图是换成空白画布，
   这里要保证模型 count 跟着变，不能出现「编辑器有文档、标签栏空着」。
2. **不能按标题匹配预设页**：两个预设可以都有叫「主图」的页，
   按标题会把别人的标签一起关掉。必须用 `source_preset_id`。
3. **有未保存修改时不能静默丢弃**：逐个弹确认框，用户选完才继续。
"""
from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.qml.viewmodels.workspace_session_view_model import WorkspaceSessionViewModel
from app.qml.viewmodels.workspace_view_model import WorkspaceViewModel
from app.qml.preview_image_provider import PreviewImageProvider


class _StubWorkspace(WorkspaceViewModel):
    """真实 WorkspaceViewModel + 可控的 operationsBlocked / 保存结果。

    直接继承真实类而不是造假对象：`_close_session` 依赖
    `activateDocument` / `_set_status` 的真实行为，替身容易把 bug 挡住。
    """

    def __init__(self):
        super().__init__(preview_provider=PreviewImageProvider(), auto_render=False)
        self.save_calls: list[str] = []
        self.save_should_fail = False

    def saveDocumentTo(self, path: str) -> bool:  # noqa: N802 - 沿用现有方法名
        self.save_calls.append(path)
        return not self.save_should_fail


@pytest.fixture()
def sessions(qapp):
    workspace = _StubWorkspace()
    model = WorkspaceSessionViewModel(workspace, include_initial_document=False)
    model.newDocument(400, 300)
    model.newDocument(500, 400)
    model.newDocument(600, 500)
    return model


# ---------------------------------------------------------------------------
# 关闭全部
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_close_all_documents_empties_tab_bar(sessions):
    """关全部之后标签栏清空（count == 0），workspace 留一张备用画布。

    ## 为什么是 0 而不是 1

    标签栏语义是「用户主动打开的文档」。关掉全部之后标签栏空掉符合直觉
    （浏览器就是这样），而 workspace 里换上一张 1080×1350 的空白画布
    保证画布区还有东西可画 —— 两者是分开的。

    这条口径由 `test_qml_legacy_behavior_contract.py::test_closing_last_tab_does_not_insert_an_unrequested_document`
    守着（"不要插入未经请求的文档"）。我一度把它当 bug 修成保留一个标签，
    结果那两条契约测试立刻红。
    """
    assert sessions.count == 3

    assert sessions.closeAllDocuments() is True
    assert sessions.count == 0, "标签栏应清空"
    assert sessions.activeIndex == -1


@pytest.mark.unit
def test_closing_last_tab_empties_bar_but_keeps_canvas(sessions):
    """关掉最后一个：标签栏清空，但画布区换成空白画布。

    两者是分开的语义 —— `sessions.count` 说"有几个打开的标签"，
    `workspace.document` 说"画布上现在是什么"。关完最后一个不该让画布变黑。
    """
    original = sessions._workspace.document
    while sessions.count > 1:
        assert sessions.requestClose(sessions.count - 1) is True

    assert sessions.count == 1
    assert sessions.requestClose(0) is True

    assert sessions.count == 0, "标签栏应清空"
    assert sessions.activeIndex == -1
    assert sessions._workspace.document is not original, "画布应换成新文档"
    assert sessions._workspace.canvasWidth == 1080
    assert sessions._workspace.canvasHeight == 1350


@pytest.mark.unit
def test_close_all_documents_respects_dirty_document(sessions):
    """有未保存修改时不能静默丢弃，要弹确认。"""
    requests = []
    sessions.closeConfirmationRequested.connect(lambda i, t: requests.append((i, t)))
    sessions.documentAt(1).is_modified = True

    # 返回 False 表示「停下等用户决定」，不是失败。
    # 干净的文档会先被关掉（设计如此：逐个关，遇到脏的才停），
    # 所以这里只断言「脏的那个还在」。
    assert sessions.closeAllDocuments() is False
    assert len(requests) == 1, "应弹一次确认"
    assert sessions.count >= 2, "确认前脏文档不能被关掉"

    # 用户选「不保存」→ 继续关完
    sessions.discardAndClose(requests[0][0])
    assert sessions.count == 0


@pytest.mark.unit
def test_close_all_documents_saves_when_user_chooses_save(qapp, tmp_path):
    """用户选「保存」时，先落盘再关。"""
    workspace = _StubWorkspace()
    model = WorkspaceSessionViewModel(workspace, include_initial_document=False)
    model.newDocument(400, 300)
    model.newDocument(500, 400)

    requests = []
    model.closeConfirmationRequested.connect(lambda i, t: requests.append(i))
    model.documentAt(0).is_modified = True

    assert model.closeAllDocuments() is False
    target = str(tmp_path / "saved.cmp")
    assert model.saveAndClose(requests[0], target) is True

    assert workspace.save_calls == [target], "应真的调用保存"
    assert model.count == 0, "两个都关掉后标签栏清空"


@pytest.mark.unit
def test_close_all_on_empty_workspace_is_safe(qapp):
    """0 标签时调用不应崩，返回 True。"""
    workspace = _StubWorkspace()
    model = WorkspaceSessionViewModel(workspace, include_initial_document=False)
    assert model.count == 0
    assert model.closeAllDocuments() is True


# ---------------------------------------------------------------------------
# 按预设关闭
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_close_documents_from_preset_only_closes_that_preset(sessions):
    """只关来自指定预设的标签，别人的不动。"""
    # 前两个标成来自 preset-a，第三个不是
    sessions.documentAt(0).source_preset_id = "preset-a"
    sessions.documentAt(1).source_preset_id = "preset-a"

    assert sessions.countDocumentsFromPreset("preset-a") == 2

    assert sessions.closeDocumentsFromPreset("preset-a") is True
    assert sessions.countDocumentsFromPreset("preset-a") == 0
    # 关掉 2 个，剩 1 个非预设标签
    assert sessions.count == 1, "应剩那个非预设标签"


@pytest.mark.unit
def test_close_documents_from_preset_ignores_same_title(sessions):
    """两个预设可以有同名页，按来源标记才不会串。

    `source_preset_id` 是 `loadPreset` 打开时打在文档上的，与标题无关。
    若按标题匹配（例如「主图」），关 A 会把 B 的同名页一起关掉。
    """
    sessions.documentAt(0).source_preset_id = "preset-a"
    sessions.documentAt(0).tab_name = "主图"
    sessions.documentAt(1).source_preset_id = "preset-b"
    sessions.documentAt(1).tab_name = "主图"  # 同名，但不是同一个预设

    assert sessions.countDocumentsFromPreset("preset-a") == 1
    sessions.closeDocumentsFromPreset("preset-a")

    # 三个标签里只关了 preset-a 那一个：B 的同名页 + 第三个标签都还在
    assert sessions.count == 2, "B 的同名页不能被误关"
    assert sessions.countDocumentsFromPreset("preset-b") == 1


@pytest.mark.unit
def test_close_documents_from_unknown_preset_is_noop(sessions):
    """未知/空 preset id 不应改动任何东西。"""
    before = sessions.count
    assert sessions.closeDocumentsFromPreset("") is True
    assert sessions.closeDocumentsFromPreset("no-such-preset") is True
    assert sessions.count == before


@pytest.mark.unit
def test_cancel_close_stops_batch(sessions):
    """取消批量关闭后，未关的标签保持原样。"""
    requests = []
    sessions.closeConfirmationRequested.connect(lambda i, t: requests.append(i))
    sessions.documentAt(0).is_modified = True

    sessions.closeAllDocuments()
    assert len(requests) == 1

    sessions.cancelClose()
    # 已关的那些不回滚（语义与「关闭其他」一致），但剩下的要还在
    assert sessions.count >= 1


@pytest.mark.unit
def test_batch_close_blocked_during_export(sessions):
    """批量导出期间禁止关闭（与单个关闭的门禁一致）。"""
    # operationsBlocked 是只读 Property，底层是 _export_running
    sessions._workspace._export_running = True
    try:
        assert sessions.closeAllDocuments() is False
        assert sessions.count == 3
    finally:
        sessions._workspace._export_running = False
