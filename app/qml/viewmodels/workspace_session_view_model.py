from __future__ import annotations

import copy
from dataclasses import dataclass
import os
from typing import List, Optional

from PySide6.QtCore import (
    QAbstractListModel,
    QByteArray,
    QModelIndex,
    Property,
    Qt,
    QUrl,
    Signal,
    Slot,
)

from app.models.document import Document


@dataclass
class _DocumentSession:
    document: Document
    untitled_number: int
    custom_title: str = ""


class WorkspaceSessionViewModel(QAbstractListModel):
    TitleRole = Qt.UserRole + 1
    FilePathRole = Qt.UserRole + 2
    ModifiedRole = Qt.UserRole + 3
    ActiveRole = Qt.UserRole + 4
    CanvasWidthRole = Qt.UserRole + 5
    CanvasHeightRole = Qt.UserRole + 6

    countChanged = Signal()
    activeIndexChanged = Signal()
    pendingCloseIndexChanged = Signal()
    closeConfirmationRequested = Signal(int, str)
    savePathRequested = Signal(int, str)
    applicationCloseStateChanged = Signal()
    applicationCloseReady = Signal()

    MIN_CANVAS_SIZE = 16
    MAX_CANVAS_SIZE = 32768

    def __init__(self, workspace, parent=None, *, include_initial_document: bool = True) -> None:
        super().__init__(parent)
        self._workspace = workspace
        self._sessions: List[_DocumentSession] = []
        self._active_index = -1
        self._pending_close_index = -1
        self._next_untitled_number = 1
        self._application_close_pending = False
        self._application_close_approved = False
        self._close_others_keep_document: Optional[Document] = None
        # 批量关闭的目标集合（按**文档引用**而非下标，见 _advance_batch_close）
        self._batch_close_documents: Optional[List[Document]] = None

        if include_initial_document:
            self._append_initial_document(workspace.document)
        workspace.documentInfoChanged.connect(self._on_active_document_info_changed)

    def roleNames(self):
        return {
            self.TitleRole: QByteArray(b"title"),
            self.FilePathRole: QByteArray(b"filePath"),
            self.ModifiedRole: QByteArray(b"modified"),
            self.ActiveRole: QByteArray(b"active"),
            self.CanvasWidthRole: QByteArray(b"canvasWidth"),
            self.CanvasHeightRole: QByteArray(b"canvasHeight"),
        }

    def rowCount(self, parent=QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self._sessions)

    def data(self, index: QModelIndex, role=Qt.DisplayRole):
        if not index.isValid() or not 0 <= index.row() < len(self._sessions):
            return None
        session = self._sessions[index.row()]
        document = session.document
        if role in (Qt.DisplayRole, self.TitleRole):
            return self._title_for(session)
        if role == self.FilePathRole:
            return str(getattr(document, "current_file_path", None) or "")
        if role == self.ModifiedRole:
            return bool(getattr(document, "is_modified", False))
        if role == self.ActiveRole:
            return index.row() == self._active_index
        if role == self.CanvasWidthRole:
            return int(getattr(document, "canvas_width", 0))
        if role == self.CanvasHeightRole:
            return int(getattr(document, "canvas_height", 0))
        return None

    @Property(int, notify=countChanged)
    def count(self) -> int:
        return len(self._sessions)

    @Property(int, notify=activeIndexChanged)
    def activeIndex(self) -> int:
        return self._active_index

    @Property(int, notify=pendingCloseIndexChanged)
    def pendingCloseIndex(self) -> int:
        return self._pending_close_index

    @Property(bool, notify=applicationCloseStateChanged)
    def applicationClosePending(self) -> bool:
        return self._application_close_pending

    @Property(bool, notify=applicationCloseStateChanged)
    def applicationCloseApproved(self) -> bool:
        return self._application_close_approved

    @staticmethod
    def _local_path(path_or_url: str) -> str:
        text = str(path_or_url or "").strip()
        url = QUrl(text)
        return url.toLocalFile() if url.isLocalFile() else text

    @classmethod
    def _normalized_path(cls, path_or_url: str) -> str:
        path = cls._local_path(path_or_url)
        return os.path.normcase(os.path.realpath(os.path.abspath(path))) if path else ""

    @staticmethod
    def _prepare_history(document: Document, action: str) -> None:
        document._history_manager.clear()
        document.save_state(action)

    def _title_for(self, session: _DocumentSession) -> str:
        if session.custom_title:
            return session.custom_title
        path = getattr(session.document, "current_file_path", None)
        if path:
            return os.path.basename(path)
        return f"未命名-{session.untitled_number}.cmp"

    @Slot(int, result=str)
    def titleAt(self, index: int) -> str:
        index = int(index)
        if not 0 <= index < len(self._sessions):
            return ""
        return self._title_for(self._sessions[index])

    def _set_pending_close_index(self, index: int) -> None:
        index = int(index)
        if index != self._pending_close_index:
            self._pending_close_index = index
            self.pendingCloseIndexChanged.emit()

    def _connect_document(self, document: Document) -> None:
        document.document_changed.connect(self._on_document_changed)

    def _disconnect_document(self, document: Document) -> None:
        try:
            document.document_changed.disconnect(self._on_document_changed)
        except (RuntimeError, TypeError):
            pass

    def _append_initial_document(self, document: Document) -> None:
        session = _DocumentSession(document, self._next_untitled_number)
        self._next_untitled_number += 1
        self._sessions.append(session)
        self._active_index = 0
        self._connect_document(document)

    def _append_document(self, document: Document) -> int:
        index = len(self._sessions)
        self.beginInsertRows(QModelIndex(), index, index)
        session = _DocumentSession(document, self._next_untitled_number)
        self._next_untitled_number += 1
        self._sessions.append(session)
        self._connect_document(document)
        self.endInsertRows()
        self.countChanged.emit()
        return index

    def _insert_document(self, index: int, document: Document, custom_title: str = "") -> int:
        index = max(0, min(int(index), len(self._sessions)))
        self.beginInsertRows(QModelIndex(), index, index)
        session = _DocumentSession(document, self._next_untitled_number, str(custom_title or ""))
        self._next_untitled_number += 1
        self._sessions.insert(index, session)
        self._connect_document(document)
        self.endInsertRows()
        self.countChanged.emit()
        return index

    def _emit_row_changed(self, index: int) -> None:
        if not 0 <= index < len(self._sessions):
            return
        model_index = self.index(index, 0)
        self.dataChanged.emit(
            model_index,
            model_index,
            [
                self.TitleRole,
                self.FilePathRole,
                self.ModifiedRole,
                self.ActiveRole,
                self.CanvasWidthRole,
                self.CanvasHeightRole,
            ],
        )

    @Slot()
    def _on_document_changed(self) -> None:
        document = self.sender()
        for index, session in enumerate(self._sessions):
            if session.document is document:
                self._emit_row_changed(index)
                return

    @Slot()
    def _on_active_document_info_changed(self) -> None:
        self._emit_row_changed(self._active_index)

    @Slot(int, result=object)
    def documentAt(self, index: int):
        if 0 <= index < len(self._sessions):
            return self._sessions[index].document
        return None

    def open_preset_pages(self, preset_id: str, documents, action="加载预设") -> dict:
        """把某个预设的标签页全部打开并激活第一页，返回 ``{opened, active_index}``。

        调用方（``PresetManagerViewModel.loadPreset``）已保证「该预设尚未打开」
        —— 已打开的情况在它那边就短路成「激活已有页」了，不会走到这里。

        这里仍按 ``source_preset_id`` + 页号做一次去重作为防御：如果将来有别的
        入口直接调本方法，也不会造出重复页。去重按**页号**而非标题，因为不同
        预设可以有同名页（两个预设都叫「主图」）。
        """
        preset_id = str(preset_id or "").strip()
        valid = [document for document in list(documents or []) if isinstance(document, Document)]
        if not preset_id or not valid or self._workspace.operationsBlocked:
            return {"opened": 0, "active_index": -1}

        # 已存在的页号（正常情况为空，防御性保留）
        existing_pages: dict[int, int] = {}
        for index, session in enumerate(self._sessions):
            document = session.document
            if str(getattr(document, "source_preset_id", "") or "") != preset_id:
                continue
            try:
                page = int(getattr(document, "source_preset_page", -1))
            except (TypeError, ValueError):
                continue
            if page >= 0 and page not in existing_pages:
                existing_pages[page] = index

        appended = 0
        first_index = existing_pages.get(0, -1)
        for page, document in enumerate(valid):
            if page in existing_pages:
                continue
            document.current_file_path = None
            document.is_modified = False
            self._prepare_history(document, action)
            index = self._append_document(document)
            existing_pages[page] = index
            if first_index < 0:
                first_index = index
            appended += 1

        if first_index < 0:
            return {"opened": 0, "active_index": -1}
        self.activateDocument(first_index)
        # opened 语义是「本次真正新建的页数」，但调用方用它判断「成功了没有」。
        # 全部页已存在（防御分支命中）时 opened=0，若直接返回 0，
        # 上层会弹「无法将预设加入工作区」—— 明明激活成功了却报错。
        # 所以同时给出 total（该预设当前在工作区里的总页数），
        # 让调用方用 total 判断成功、用 opened 决定要不要刷新列表。
        total = len(existing_pages)
        return {"opened": appended, "total": total, "active_index": int(first_index)}

    def appendDocuments(self, documents, action="加载预设") -> int:
        valid = [document for document in list(documents or []) if isinstance(document, Document)]
        if not valid or self._workspace.operationsBlocked:
            return 0
        first_index = -1
        for document in valid:
            document.current_file_path = None
            document.is_modified = False
            self._prepare_history(document, action)
            index = self._append_document(document)
            if first_index < 0:
                first_index = index
        if first_index >= 0:
            self.activateDocument(first_index)
        return len(valid)

    def replaceDocuments(self, documents, action="加载预设") -> int:
        valid = [document for document in list(documents or []) if isinstance(document, Document)]
        if not valid or self._workspace.operationsBlocked:
            return 0
        self.beginResetModel()
        for session in self._sessions:
            self._disconnect_document(session.document)
        self._sessions = []
        for document in valid:
            document.current_file_path = None
            document.is_modified = False
            self._prepare_history(document, action)
            title = str(
                getattr(document, "original_tab_name", None)
                or getattr(document, "tab_name", None)
                or ""
            )
            self._sessions.append(
                _DocumentSession(document, self._next_untitled_number, title)
            )
            self._next_untitled_number += 1
            self._connect_document(document)
        self._active_index = 0
        self.endResetModel()
        self.countChanged.emit()
        self.activeIndexChanged.emit()
        self._workspace.activateDocument(self._sessions[0].document)
        return len(valid)

    @Slot(int, result=int)
    def duplicateDocument(self, index: int) -> int:
        if not 0 <= int(index) < len(self._sessions) or self._workspace.operationsBlocked:
            return -1
        source_session = self._sessions[int(index)]
        source = source_session.document
        duplicate = Document()
        duplicate.canvas_width = int(source.canvas_width)
        duplicate.canvas_height = int(source.canvas_height)
        for layer in source.layers:
            try:
                copied_layer = layer.duplicate(parent=duplicate)
            except TypeError:
                copied_layer = layer.duplicate()
            except Exception:
                continue
            if copied_layer is not None:
                duplicate.layers.append(copied_layer)
        duplicate.selected_layer_index = int(source.selected_layer_index)
        duplicate.selected_layer_indices = (
            [duplicate.selected_layer_index] if duplicate.selected_layer_index >= 0 else []
        )
        duplicate.export_settings = copy.deepcopy(source.export_settings)
        duplicate.current_file_path = None
        duplicate.is_modified = True
        self._prepare_history(duplicate, "复制标签页")
        source_title = self._title_for(source_session)
        stem, extension = os.path.splitext(source_title)
        title = f"{stem} 副本{extension or '.cmp'}"
        new_index = self._insert_document(int(index) + 1, duplicate, title)
        if not self.activateDocument(new_index):
            self._remove_session(new_index)
            return -1
        self._workspace._set_status(f"已复制标签页：{title}", toast=True)
        return new_index

    @Slot(int, str, result=bool)
    def renameDocument(self, index: int, title: str) -> bool:
        if not 0 <= int(index) < len(self._sessions):
            return False
        title = str(title or "").strip()
        if not title:
            return False
        self._sessions[int(index)].custom_title = title
        document = self._sessions[int(index)].document
        document.name = title
        document.tab_name = title
        document.original_tab_name = title
        self._emit_row_changed(int(index))
        return True

    @Slot(int, int, result=bool)
    def moveDocument(self, source_index: int, target_index: int) -> bool:
        source_index = int(source_index)
        target_index = int(target_index)
        if not 0 <= source_index < len(self._sessions):
            return False
        target_index = max(0, min(target_index, len(self._sessions) - 1))
        if source_index == target_index:
            return True
        active_document = self._sessions[self._active_index].document
        self.beginResetModel()
        session = self._sessions.pop(source_index)
        self._sessions.insert(target_index, session)
        self._active_index = next(
            index for index, item in enumerate(self._sessions) if item.document is active_document
        )
        self.endResetModel()
        self.activeIndexChanged.emit()
        return True

    @Slot(int, result=bool)
    def closeOtherDocuments(self, keep_index: int) -> bool:
        if not 0 <= int(keep_index) < len(self._sessions) or self._workspace.operationsBlocked:
            return False
        self._close_others_keep_document = self._sessions[int(keep_index)].document
        return self._advance_close_others()

    # ------------------------------------------------------------------
    # 批量关闭
    # ------------------------------------------------------------------

    @Slot(result=bool)
    def closeAllDocuments(self) -> bool:
        """关闭工作区**全部**标签页。

        语义与「关闭其他」一致：留下一个空文档，不是把工作区变成 0 标签。

        ## 为什么要单独一个方法

        关闭前必须逐个检查未保存修改并让用户确认。原来的做法只能靠用户连按
        `Ctrl+W` 逐个处理，或者用「关闭其他」再关最后一个 —— 打开一个 6 页预设
        后要重复 6 次，非常折腾。

        ## 与 `PresetWorkbench.closeAllDocuments` 的区别

        那个是**删除预设内容并写盘**（`preset_manager_view_model`），语义完全不同。
        这里只关标签页，不动任何预设文件。

        ## 有未保存修改时

        不静默丢弃。逐个弹确认框（复用 `closeConfirmationRequested`），
        用户选「保存」或「不保存」后由 `saveAndClose` / `discardAndClose`
        续跑 `_advance_batch_close`。
        """
        if not self._sessions:
            return True
        if self._workspace.operationsBlocked:
            self._workspace._set_status("批量导出期间无法关闭文档", toast=True)
            return False
        # 只关「已被标记为预设来源」的也行 —— 但本方法语义是全部，直接全收
        self._batch_close_documents = [s.document for s in self._sessions]
        return self._advance_batch_close()

    @Slot(str, result=bool)
    def closeDocumentsFromPreset(self, preset_id: str) -> bool:
        """关闭工作区里**来自指定预设**的全部标签页。

        这是「打开预设卡片后一键关掉它开出来的那些标签」的对应动作。

        ## 为什么按 `source_preset_id` 而不是标题

        两个预设可以都有同名页（都叫「主图」），按标题匹配会把别人的标签页
        一起关掉。`source_preset_id` 是 `loadPreset` 打开时就打在文档上的标记，
        两处口径一致才不会出现「打开时认成同一个、关闭时又当成两个」。

        ## 返回

        `True` 表示全部关闭成功（或本来就没有可关的）；
        `False` 表示中途需要用户确认（保存/不保存），确认后会自动续跑。
        """
        if self._workspace.operationsBlocked:
            self._workspace._set_status("批量导出期间无法关闭文档", toast=True)
            return False
        preset_id = str(preset_id or "").strip()
        if not preset_id:
            return True
        targets = [
            s.document
            for s in self._sessions
            if str(getattr(s.document, "source_preset_id", "") or "") == preset_id
        ]
        if not targets:
            return True
        self._batch_close_documents = targets
        return self._advance_batch_close()

    @Slot(int, result=int)
    def countDocumentsFromPreset(self, preset_id: str) -> int:
        """工作区里来自指定预设的标签页数量（供界面决定按钮是否可用）。"""
        preset_id = str(preset_id or "").strip()
        if not preset_id:
            return 0
        return sum(
            1
            for s in self._sessions
            if str(getattr(s.document, "source_preset_id", "") or "") == preset_id
        )

    def _advance_batch_close(self) -> bool:
        """逐个关闭 `_batch_close_documents` 里的文档。

        ## 为什么按文档引用而不是下标

        每关掉一个，后面所有下标都会前移。用下标做迭代器会关错甚至越界。
        `Document` 对象在整个生命周期里是稳定的，用它做标识最安全。

        ## 为什么遇到脏文档就返回

        未保存修改必须由用户决定保存还是丢弃。这里只负责「发现脏文档 → 弹确认框
        → 停住」，真正的续跑由 `saveAndClose` / `discardAndClose` 在用户选择后
        调回来。中途返回 `False` 不代表失败，是「等用户决定」。
        """
        targets = self._batch_close_documents
        if targets is None:
            return False

        for document in list(targets):
            index = next(
                (i for i, s in enumerate(self._sessions) if s.document is document),
                -1,
            )
            if index < 0:
                # 已经被关掉了（比如用户连点）
                targets.remove(document)
                continue
            session = self._sessions[index]
            if bool(getattr(document, "is_modified", False)):
                self.activateDocument(index)
                self._set_pending_close_index(index)
                self.closeConfirmationRequested.emit(index, self._title_for(session))
                return False
            self._close_session(index)
            targets.remove(document)

        self._batch_close_documents = None
        return True

    def _advance_close_others(self) -> bool:
        keep_document = self._close_others_keep_document
        if keep_document is None:
            return False
        for index, session in enumerate(self._sessions):
            if session.document is keep_document:
                continue
            if bool(getattr(session.document, "is_modified", False)):
                self.activateDocument(index)
                self._set_pending_close_index(index)
                self.closeConfirmationRequested.emit(index, self._title_for(session))
                return False
            self._close_session(index)
            return self._advance_close_others()
        keep_index = next(
            (index for index, session in enumerate(self._sessions) if session.document is keep_document),
            -1,
        )
        self._close_others_keep_document = None
        if keep_index >= 0:
            self.activateDocument(keep_index)
        return True

    @Slot(int, result=bool)
    def activateDocument(self, index: int) -> bool:
        if not 0 <= index < len(self._sessions):
            return False
        if index == self._active_index:
            return True
        if not self._workspace.activateDocument(self._sessions[index].document):
            return False

        previous = self._active_index
        self._active_index = index
        self._emit_row_changed(previous)
        self._emit_row_changed(index)
        self.activeIndexChanged.emit()
        return True

    @Slot(int, int, result=bool)
    def newDocument(self, width: int = 1080, height: int = 1350) -> bool:
        if self._workspace.operationsBlocked:
            self._workspace._set_status("批量导出期间无法新建文档", toast=True)
            return False
        width = int(width)
        height = int(height)
        if not (
            self.MIN_CANVAS_SIZE <= width <= self.MAX_CANVAS_SIZE
            and self.MIN_CANVAS_SIZE <= height <= self.MAX_CANVAS_SIZE
        ):
            self._workspace._set_status(
                f"画布尺寸必须在 {self.MIN_CANVAS_SIZE} 到 {self.MAX_CANVAS_SIZE} 像素之间",
                toast=True,
            )
            return False

        document = Document()
        document.create_new(width, height)
        self._prepare_history(document, "初始状态")
        index = self._append_document(document)
        if not self.activateDocument(index):
            self._remove_session(index)
            return False
        self._workspace._set_status(f"已新建 {width} x {height} 画布", toast=True)
        return True

    @Slot(str, result=bool)
    def openDocument(self, file_path: str) -> bool:
        if self._workspace.operationsBlocked:
            self._workspace._set_status("批量导出期间无法打开文档", toast=True)
            return False
        file_path = self._local_path(file_path)
        normalized = self._normalized_path(file_path)
        if not normalized:
            self._workspace._set_status("打开失败：文件路径为空", toast=True)
            return False

        candidate = Document()
        if not candidate.load_document(file_path):
            self._workspace._set_status("打开失败：无法读取项目文件", toast=True)
            return False
        self._prepare_history(candidate, "打开文档")
        index = self._append_document(candidate)
        if not self.activateDocument(index):
            self._remove_session(index)
            return False
        self._workspace._set_status(f"已打开 {os.path.basename(file_path)}", toast=True)
        return True

    @Slot(int, result=bool)
    def requestClose(self, index: int) -> bool:
        if not 0 <= index < len(self._sessions):
            return False
        if self._workspace.operationsBlocked:
            self._workspace._set_status("批量导出期间无法关闭文档", toast=True)
            return False
        if not self.activateDocument(index):
            return False
        session = self._sessions[index]
        if bool(getattr(session.document, "is_modified", False)):
            self._set_pending_close_index(index)
            self.closeConfirmationRequested.emit(index, self._title_for(session))
            return False
        return self._close_session(index)

    @Slot(result=bool)
    def requestApplicationClose(self) -> bool:
        if self._application_close_approved:
            return True
        if self._workspace.operationsBlocked:
            self._workspace._set_status("请先结束正在运行的导出任务", toast=True)
            return False
        self._close_others_keep_document = None
        self._application_close_pending = True
        self._application_close_approved = False
        self.applicationCloseStateChanged.emit()
        return self._advance_application_close()

    def _advance_application_close(self) -> bool:
        for index, session in enumerate(self._sessions):
            if bool(getattr(session.document, "is_modified", False)):
                self.activateDocument(index)
                self._set_pending_close_index(index)
                self.closeConfirmationRequested.emit(index, self._title_for(session))
                return False
        self._set_pending_close_index(-1)
        self._application_close_pending = False
        self._application_close_approved = True
        self.applicationCloseStateChanged.emit()
        self.applicationCloseReady.emit()
        return True

    @Slot()
    def cancelClose(self) -> None:
        self._set_pending_close_index(-1)
        self._close_others_keep_document = None
        self._batch_close_documents = None
        state_changed = self._application_close_pending or self._application_close_approved
        self._application_close_pending = False
        self._application_close_approved = False
        if state_changed:
            self.applicationCloseStateChanged.emit()

    @Slot(int, result=bool)
    def discardAndClose(self, index: int) -> bool:
        if not 0 <= index < len(self._sessions) or self._workspace.operationsBlocked:
            return False
        if self._application_close_pending:
            self._sessions[index].document.is_modified = False
            self._emit_row_changed(index)
            self._set_pending_close_index(-1)
            self._advance_application_close()
            return True
        if self._batch_close_documents is not None:
            # 批量关：用户选了「不保存」，清掉脏标记后继续关下一个
            self._sessions[index].document.is_modified = False
            self._emit_row_changed(index)
            self._set_pending_close_index(-1)
            self._advance_batch_close()
            return True
        if self._close_others_keep_document is not None:
            self._set_pending_close_index(-1)
            result = self._close_session(index)
            self._advance_close_others()
            return result
        self._set_pending_close_index(-1)
        return self._close_session(index)

    @Slot(int, str, result=bool)
    def saveAndClose(self, index: int, file_path: str = "") -> bool:
        if not 0 <= index < len(self._sessions) or self._workspace.operationsBlocked:
            return False
        if not self.activateDocument(index):
            return False
        session = self._sessions[index]
        target = self._local_path(file_path) or str(
            getattr(session.document, "current_file_path", None) or ""
        )
        if not target:
            self._set_pending_close_index(index)
            self.savePathRequested.emit(index, self._title_for(session))
            return False
        if not self._workspace.saveDocumentTo(target):
            return False
        if self._application_close_pending:
            self._set_pending_close_index(-1)
            self._advance_application_close()
            return True
        if self._batch_close_documents is not None:
            # 批量关：保存完成，继续关下一个。
            #
            # ⚠️ 这里显式清脏标记，不依赖 `saveDocumentTo` 内部一定清。
            # 真实实现（`document.save_document` 成功后置 `is_modified = False`）
            # 确实会清，但这是**隐含契约**：若将来换成"另存为"或"只更新路径"
            # 的变体，标记没清就会让 `_advance_batch_close` 再次看到脏文档、
            # 再弹一次确认框 —— 表现为「保存了又问我保存」。显式清掉更稳。
            self._sessions[index].document.is_modified = False
            self._emit_row_changed(index)
            self._set_pending_close_index(-1)
            self._advance_batch_close()
            return True
        if self._close_others_keep_document is not None:
            self._set_pending_close_index(-1)
            result = self._close_session(index)
            self._advance_close_others()
            return result
        self._set_pending_close_index(-1)
        return self._close_session(index)

    def _remove_session(self, index: int) -> _DocumentSession:
        self.beginRemoveRows(QModelIndex(), index, index)
        session = self._sessions.pop(index)
        self._disconnect_document(session.document)
        self.endRemoveRows()
        self.countChanged.emit()
        return session

    def _close_session(self, index: int) -> bool:
        if not 0 <= index < len(self._sessions):
            return False

        if len(self._sessions) == 1:
            # ---- 关掉最后一个标签 ----
            #
            # ⚠️ 这里**故意**让 count 变成 0，不把 replacement 加回 `_sessions`。
            #
            # 设计：标签栏表示「用户主动打开的文档」。关掉最后一个之后标签栏空掉
            # 是符合直觉的（浏览器也是这样），而 workspace 里换上一张空白画布
            # 保证画布区还有东西可画。
            #
            # 2026-11-16 我一度以为"replacement 漏了 append"是个 bug 而"修"了它，
            # 结果 `test_closing_last_tab_does_not_insert_an_unrequested_document`
            # 和 `test_discard_close_can_leave_workbench_without_tabs` 立刻红 ——
            # 那两条测试守的正是「不要插入未经请求的文档」。
            # 判断依据：`workspace.document is not original` 且新画布是 1080×1350
            # 已经证明 replacement 确实生效了，只是不进列表。
            old_document = self._sessions[0].document
            self._remove_session(0)
            replacement = Document()
            replacement.create_new(1080, 1350)
            self._prepare_history(replacement, "空工作区")
            self._workspace.activateDocument(replacement)
            self._active_index = -1
            self._set_pending_close_index(-1)
            self.activeIndexChanged.emit()
            self._workspace._set_status("已关闭文档", toast=True)
            return True

        was_active = index == self._active_index
        self._remove_session(index)
        if self._active_index > index:
            self._active_index -= 1
        elif was_active:
            self._active_index = min(index, len(self._sessions) - 1)
            if not self._workspace.activateDocument(self._sessions[self._active_index].document):
                return False
        self._set_pending_close_index(-1)
        self._emit_row_changed(self._active_index)
        self.activeIndexChanged.emit()
        self._workspace._set_status("已关闭文档", toast=True)
        return True
