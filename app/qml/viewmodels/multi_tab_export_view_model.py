from __future__ import annotations

import os
import re
import threading
from pathlib import Path
from typing import Callable, Optional

from PySide6.QtCore import (
    QAbstractListModel,
    QByteArray,
    QModelIndex,
    QObject,
    Property,
    QRunnable,
    QThreadPool,
    Qt,
    QUrl,
    Signal,
    Slot,
)

from app.models.batch_export_coordinator import MAX_EXPORT_COUNT

_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".bmp", ".gif", ".webp", ".tif", ".tiff"}


class _MultiTabExportSignals(QObject):
    documentStarted = Signal(int)
    documentFinished = Signal(int, bool, str, bool)
    finished = Signal(bool, bool)


class _MultiTabExportTask(QRunnable):
    def __init__(self, jobs, runner: Callable, cancel_event: threading.Event) -> None:
        super().__init__()
        self.jobs = jobs
        self.runner = runner
        self.cancel_event = cancel_event
        self.signals = _MultiTabExportSignals()

    def run(self) -> None:
        all_succeeded = True
        for job in self.jobs:
            if self.cancel_event.is_set():
                break
            index = int(job["index"])
            document = job["document"]
            self.signals.documentStarted.emit(index)
            try:
                success = bool(
                    self.runner(
                        document,
                        **job["parameters"],
                        cancel_callback=self.cancel_event.is_set,
                    )
                )
                error = str(getattr(document, "_last_export_error", "") or "")
            except Exception as exc:
                success = False
                error = str(exc)
            canceled = self.cancel_event.is_set()
            all_succeeded = all_succeeded and success
            self.signals.documentFinished.emit(index, success, error, canceled)
            if canceled:
                break
        self.signals.finished.emit(all_succeeded and not self.cancel_event.is_set(), self.cancel_event.is_set())


class MultiTabExportViewModel(QAbstractListModel):
    TitleRole = Qt.UserRole + 1
    EnabledRole = Qt.UserRole + 2
    CountRole = Qt.UserRole + 3
    StartIndexRole = Qt.UserRole + 4
    SubdirectoryRole = Qt.UserRole + 5
    StatusRole = Qt.UserRole + 6
    ProgressRole = Qt.UserRole + 7
    ErrorRole = Qt.UserRole + 8
    CanvasSizeRole = Qt.UserRole + 9

    configChanged = Signal()
    stateChanged = Signal()
    countChanged = Signal()

    def __init__(self, workspace, sessions, *, runner: Optional[Callable] = None, parent=None) -> None:
        super().__init__(parent)
        self._workspace = workspace
        self._sessions = sessions
        self._runner = runner or self._run_document_export
        self._entries = []
        self._output_directory = ""
        self._filename_template = "image_{number:04d}"
        self._file_format = "png"
        self._avoid_duplicates = True
        self._traverse_mode = False
        self._flat_output = False
        self._running = False
        self._canceled = False
        self._succeeded = False
        self._active_document_index = -1
        self._failure_summary = ""
        self._cancel_event = threading.Event()
        self._task = None
        self._progress_slots = {}
        sessions.countChanged.connect(self.refreshDocuments)
        sessions.dataChanged.connect(lambda *_args: self.refreshDocuments())
        self.refreshDocuments()

    @staticmethod
    def _run_document_export(document, **kwargs) -> bool:
        return bool(document.batch_export(**kwargs))

    @staticmethod
    def _document_combo_count(document) -> int:
        """标签页在遍历模式下的组合数（各可见图层候选池大小的乘积）。

        ⚠️ 不能直接用 ``document._calculate_possible_combinations()``：
        那张表对「没有任何候选池的空文档」返回 1（乘法单位元），而遍历导出
        实际产出 0 张（V2 预计算里没有素材池就返回 0 组合）。拿 1 当数量
        会让空标签页也排进导出队列并报失败。
        """
        try:
            from app.utils.layer_tree import is_effectively_visible, is_layer_group

            layers = list(getattr(document, "layers", []) or [])
            if not layers:
                return 0
            pools = []
            for layer in layers:
                if is_layer_group(layer) or not is_effectively_visible(layer, layers):
                    continue
                if hasattr(layer, "get_text_lines") or hasattr(layer, "text_content"):
                    candidates = 0
                    try:
                        lines = layer.get_text_lines() or [] if hasattr(layer, "get_text_lines") else []
                        candidates = len([line for line in lines if str(line).strip()])
                    except Exception:
                        candidates = 0
                    if candidates <= 0:
                        text = str(
                            getattr(layer, "current_text", "")
                            or getattr(layer, "text_content", "")
                            or ""
                        )
                        candidates = len([line for line in text.splitlines() if line.strip()])
                    if candidates > 0:
                        pools.append(candidates)
                    continue
                source = str(getattr(layer, "image_source", "") or "")
                if not source:
                    continue
                if getattr(layer, "is_folder", False) and os.path.isdir(source):
                    try:
                        count = sum(
                            1
                            for name in os.listdir(source)
                            if os.path.splitext(name)[1].lower() in _IMAGE_EXTENSIONS
                            and os.path.isfile(os.path.join(source, name))
                        )
                    except OSError:
                        count = 0
                    if count > 0:
                        pools.append(count)
                elif os.path.isfile(source):
                    pools.append(1)
            if not pools:
                return 0
            total = 1
            for pool in pools:
                total *= pool
                if total > MAX_EXPORT_COUNT:
                    return MAX_EXPORT_COUNT
            return total
        except Exception:
            return 0

    def _entry_count(self, entry: dict) -> int:
        """标签页本次要导出的数量。

        遍历模式默认导出全部组合（combo_count）；用户可以在「数量」里填一个
        上限（traverse_limit），此时每个标签页最多导出该数量，超过组合数按
        组合数封顶。「数量」留空/未改时仍是全组合，不会只导出前 10 张。
        """
        if self._traverse_mode:
            combo = int(entry.get("combo_count") or 0)
            limit = int(entry.get("traverse_limit") or 0)
            if limit > 0:
                return min(limit, combo) if combo > 0 else 0
            return combo
        return int(entry.get("count") or 0)

    def _refresh_traverse_counts(self) -> None:
        for entry in self._entries:
            entry["combo_count"] = (
                self._document_combo_count(entry["document"])
                if self._traverse_mode
                else 0
            )

    @staticmethod
    def _local_path(path_or_url: str) -> str:
        text = str(path_or_url or "").strip()
        url = QUrl(text)
        return url.toLocalFile() if url.isLocalFile() else text

    def roleNames(self):
        return {
            self.TitleRole: QByteArray(b"title"),
            self.EnabledRole: QByteArray(b"selectedForExport"),
            self.CountRole: QByteArray(b"exportCount"),
            self.StartIndexRole: QByteArray(b"startIndex"),
            self.SubdirectoryRole: QByteArray(b"subdirectory"),
            self.StatusRole: QByteArray(b"status"),
            self.ProgressRole: QByteArray(b"progress"),
            self.ErrorRole: QByteArray(b"error"),
            self.CanvasSizeRole: QByteArray(b"canvasSize"),
        }

    def rowCount(self, parent=QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self._entries)

    def data(self, index: QModelIndex, role=Qt.DisplayRole):
        if not index.isValid() or not 0 <= index.row() < len(self._entries):
            return None
        entry = self._entries[index.row()]
        mapping = {
            Qt.DisplayRole: entry["title"],
            self.TitleRole: entry["title"],
            self.EnabledRole: entry["enabled"],
            self.CountRole: self._entry_count(entry),
            self.StartIndexRole: entry["start_index"],
            self.SubdirectoryRole: entry["subdirectory"],
            self.StatusRole: entry["status"],
            self.ProgressRole: entry["progress"],
            self.ErrorRole: entry["error"],
            self.CanvasSizeRole: entry["canvas_size"],
        }
        return mapping.get(role)

    def _emit_row(self, row: int) -> None:
        if not 0 <= row < len(self._entries):
            return
        index = self.index(row, 0)
        self.dataChanged.emit(index, index, list(self.roleNames().keys()))
        self.stateChanged.emit()

    @Property(int, notify=countChanged)
    def count(self) -> int:
        return len(self._entries)

    @Property(str, notify=configChanged)
    def outputDirectory(self) -> str:
        return self._output_directory

    @outputDirectory.setter
    def outputDirectory(self, value: str) -> None:
        value = self._local_path(value)
        if value != self._output_directory:
            self._output_directory = value
            self.configChanged.emit()

    @Property(str, notify=configChanged)
    def filenameTemplate(self) -> str:
        return self._filename_template

    @filenameTemplate.setter
    def filenameTemplate(self, value: str) -> None:
        value = str(value or "")
        if value != self._filename_template:
            self._filename_template = value
            self.configChanged.emit()

    @Property(str, notify=configChanged)
    def fileFormat(self) -> str:
        return self._file_format

    @fileFormat.setter
    def fileFormat(self, value: str) -> None:
        value = str(value or "").lower()
        if value != self._file_format:
            self._file_format = value
            self.configChanged.emit()

    @Property(bool, notify=configChanged)
    def avoidDuplicates(self) -> bool:
        return self._avoid_duplicates

    @avoidDuplicates.setter
    def avoidDuplicates(self, value: bool) -> None:
        value = bool(value)
        if value != self._avoid_duplicates:
            self._avoid_duplicates = value
            self.configChanged.emit()

    @Property(bool, notify=configChanged)
    def traverseMode(self) -> bool:
        return self._traverse_mode

    @traverseMode.setter
    def traverseMode(self, value: bool) -> None:
        value = bool(value)
        if value != self._traverse_mode:
            self._traverse_mode = value
            self._refresh_traverse_counts()
            if self._entries:
                top = self.index(0, 0)
                bottom = self.index(len(self._entries) - 1, 0)
                self.dataChanged.emit(top, bottom, [self.CountRole, self.ProgressRole])
            self.configChanged.emit()

    @Property(bool, notify=configChanged)
    def flatOutput(self) -> bool:
        return self._flat_output

    @flatOutput.setter
    def flatOutput(self, value: bool) -> None:
        value = bool(value)
        if value != self._flat_output:
            self._flat_output = value
            self.configChanged.emit()

    @Property(bool, notify=stateChanged)
    def running(self) -> bool:
        return self._running

    @Property(bool, notify=stateChanged)
    def canceled(self) -> bool:
        return self._canceled

    @Property(bool, notify=stateChanged)
    def succeeded(self) -> bool:
        return self._succeeded

    @Property(int, notify=configChanged)
    def selectedDocumentCount(self) -> int:
        return sum(1 for entry in self._entries if entry["enabled"])

    @Property(int, notify=configChanged)
    def totalImages(self) -> int:
        return sum(self._entry_count(entry) for entry in self._entries if entry["enabled"])

    @Property(int, notify=stateChanged)
    def completedImages(self) -> int:
        return sum(entry["progress"] for entry in self._entries if entry["enabled"])

    @Property(float, notify=stateChanged)
    def progress(self) -> float:
        return self.completedImages / self.totalImages if self.totalImages else 0.0

    @Property(str, notify=stateChanged)
    def statusText(self) -> str:
        if self._running:
            return "正在取消队列" if self._cancel_event.is_set() else "正在导出标签页队列"
        if self._canceled:
            return "多标签导出已取消"
        if self._succeeded:
            return "全部标签页导出完成"
        if self._failure_summary:
            return "部分标签页导出失败"
        return "配置多标签导出"

    @Property(str, notify=stateChanged)
    def failureSummary(self) -> str:
        return self._failure_summary

    @Slot()
    def refreshDocuments(self) -> None:
        if self._running:
            return
        old = {id(entry["document"]): entry for entry in self._entries}
        entries = []
        for index in range(self._sessions.count):
            document = self._sessions.documentAt(index)
            if document is None:
                continue
            previous = old.get(id(document), {})
            model_index = self._sessions.index(index, 0)
            title = self._sessions.data(model_index, self._sessions.TitleRole)
            entries.append(
                {
                    "document": document,
                    "title": str(title or f"标签页 {index + 1}"),
                    "enabled": previous.get("enabled", True),
                    "count": int(previous.get("count", 10)),
                    "combo_count": 0,
                    "traverse_limit": int(previous.get("traverse_limit", 0)),
                    "start_index": int(previous.get("start_index", 1)),
                    "subdirectory": str(previous.get("subdirectory", f"tab_{index + 1:02d}")),
                    "status": "等待",
                    "progress": 0,
                    "error": "",
                    "canvas_size": f"{int(document.canvas_width)} x {int(document.canvas_height)}",
                }
            )
        self.beginResetModel()
        self._entries = entries
        self.endResetModel()
        self._refresh_traverse_counts()
        self.countChanged.emit()
        self.configChanged.emit()
        self.stateChanged.emit()

    @Slot(int, bool, result=bool)
    def setDocumentEnabled(self, row: int, enabled: bool) -> bool:
        if self._running or not 0 <= int(row) < len(self._entries):
            return False
        self._entries[int(row)]["enabled"] = bool(enabled)
        self._emit_row(int(row))
        self.configChanged.emit()
        return True

    @Slot(int, int, result=bool)
    def setDocumentCount(self, row: int, count: int) -> bool:
        if self._running or not 0 <= int(row) < len(self._entries) or not 1 <= int(count) <= MAX_EXPORT_COUNT:
            return False
        entry = self._entries[int(row)]
        entry["count"] = int(count)
        if self._traverse_mode:
            combo = int(entry.get("combo_count") or 0)
            entry["traverse_limit"] = min(int(count), combo) if combo > 0 else int(count)
        self._emit_row(int(row))
        self.configChanged.emit()
        return True

    @Slot(int, result=int)
    def distributeTotalCount(self, total: int) -> int:
        """把「总张数」自动均分到已勾选的标签页，返回实际分配出去的总张数。

        - 普通模式：每页上限就是 MAX_EXPORT_COUNT，直接按总张数均分，
          余数从第一页起每页多 1 张（例如 10000 张 / 20 页 → 每页 500；
          10001 张 → 第 1 页 501，其余 500）。
        - 遍历模式：每页上限是各自可用组合数 combo_count，按“水位”均分：
          份额超过某页上限的按上限封顶，剩余再分给还有空间的页；
          没有可用组合的页分到 0（导出时自动跳过）。
        请求总数超过全部可用上限时，按上限封顶返回（调用方据此提示）。
        """
        if self._running or int(total) <= 0:
            return 0
        selected = [(row, entry) for row, entry in enumerate(self._entries) if entry["enabled"]]
        if not selected:
            return 0
        caps = {}
        for row, entry in selected:
            if self._traverse_mode:
                caps[row] = max(0, int(entry.get("combo_count") or 0))
            else:
                caps[row] = MAX_EXPORT_COUNT
        result = {row: 0 for row, _entry in selected}
        active = [row for row, _entry in selected if caps[row] > 0]
        remaining = int(total)
        while active and remaining > 0:
            share, extra = divmod(remaining, len(active))
            saturated = []
            for position, row in enumerate(active):
                wish = share + (1 if position < extra else 0)
                if wish > 0 and wish >= caps[row]:
                    result[row] = caps[row]
                    remaining -= caps[row]
                    saturated.append(row)
            if saturated:
                active = [row for row in active if row not in saturated]
                continue
            for position, row in enumerate(active):
                result[row] = share + (1 if position < extra else 0)
            remaining = 0
            break
        # 未参与本次分配的页（未勾选）保留原值；已勾选但没分到的置 0。
        for row, entry in selected:
            value = int(result.get(row, 0))
            entry["count"] = value
            if self._traverse_mode:
                entry["traverse_limit"] = value
            self._emit_row(row)
        self.configChanged.emit()
        return sum(result.values())

    @Slot(int, result=int)
    def setAllDocumentCounts(self, count: int) -> int:
        """把所有标签页的「数量」统一设为 count，返回实际设置的行数。

        遍历模式下每个标签页的最大输出张数会被 combo_count 封顶。
        红框模板弹窗里的「生成数量」用它一次性套用到全部模板页。
        """
        if self._running or not 1 <= int(count) <= MAX_EXPORT_COUNT:
            return 0
        applied = 0
        for row, entry in enumerate(self._entries):
            entry["count"] = int(count)
            if self._traverse_mode:
                combo = int(entry.get("combo_count") or 0)
                entry["traverse_limit"] = min(int(count), combo) if combo > 0 else int(count)
            self._emit_row(row)
            applied += 1
        if applied:
            self.configChanged.emit()
        return applied

    @Slot(result=int)
    def clearTraverseLimits(self) -> int:
        """清除遍历模式下所有标签页的数量上限（恢复为「全部组合」）。

        红框模板弹窗里把「生成张数」清空后再提交时用：留空 = 全部素材，
        不能留着上一次设置的上限。
        """
        if self._running:
            return 0
        changed = 0
        for row, entry in enumerate(self._entries):
            if int(entry.get("traverse_limit") or 0) != 0:
                entry["traverse_limit"] = 0
                self._emit_row(row)
                changed += 1
        if changed:
            self.configChanged.emit()
        return changed

    @Slot(int, int, result=bool)
    def setDocumentStartIndex(self, row: int, start_index: int) -> bool:
        if self._running or not 0 <= int(row) < len(self._entries) or int(start_index) < 0:
            return False
        self._entries[int(row)]["start_index"] = int(start_index)
        self._emit_row(int(row))
        return True

    @Slot(int, str, result=bool)
    def setDocumentSubdirectory(self, row: int, subdirectory: str) -> bool:
        if self._running or not 0 <= int(row) < len(self._entries):
            return False
        text = str(subdirectory or "").strip().replace("\\", "/").strip("/")
        if not text or ".." in Path(text).parts:
            return False
        self._entries[int(row)]["subdirectory"] = text
        self._emit_row(int(row))
        return True

    @staticmethod
    def _safe_subdirectory(name: str) -> str:
        """把标题清成合法的单层子目录名；不合法返回空串。"""
        text = str(name or "").strip().replace("\\", "/").strip("/")
        text = re.sub(r'[<>:"|?*]', "_", text).strip(" .")
        if not text or ".." in Path(text).parts:
            return ""
        return text

    @Slot(result=int)
    def useTitlesAsSubdirectories(self) -> int:
        """把每个标签页的输出子目录名设为标签页标题（模板名）。

        红框模板批量贴图会一次打开 20 个模板标签页，按模板名分目录（31/、
        32/…）比默认的 tab_01/ 更容易对上模板；返回被改动的行数。
        """
        if self._running:
            return 0
        changed = 0
        for row, entry in enumerate(self._entries):
            safe = self._safe_subdirectory(entry.get("title", ""))
            if safe and safe != entry["subdirectory"]:
                entry["subdirectory"] = safe
                self._emit_row(row)
                changed += 1
        if changed:
            self.configChanged.emit()
        return changed

    def _disconnect_progress(self) -> None:
        for document, slot in list(self._progress_slots.items()):
            try:
                document.export_progress_updated.disconnect(slot)
            except (RuntimeError, TypeError):
                pass
        self._progress_slots.clear()

    @Slot(result=bool)
    def startExport(self) -> bool:
        if self._running or not self._output_directory or not self._filename_template.strip():
            return False
        if self._file_format not in {"png", "jpg", "jpeg", "webp", "bmp", "tiff"}:
            return False
        selected = [(index, entry) for index, entry in enumerate(self._entries) if entry["enabled"]]
        if not selected:
            return False
        try:
            Path(self._output_directory).mkdir(parents=True, exist_ok=True)
        except OSError:
            return False

        self._cancel_event = threading.Event()
        self._running = True
        self._canceled = False
        self._succeeded = False
        self._failure_summary = ""
        if self._flat_output:
            # 平铺到同一文件夹时所有页共用文件名模板，必须给每页分配连续
            # 的起始序号，否则各页都从 1 开始会互相覆盖。
            next_index = 1
            for _index, entry in selected:
                count = max(0, self._entry_count(entry))
                entry["start_index"] = next_index
                next_index += count
            if self._entries:
                self.dataChanged.emit(
                    self.index(0, 0),
                    self.index(len(self._entries) - 1, 0),
                    [self.StartIndexRole],
                )
        jobs = []
        for index, entry in selected:
            entry.update(status="排队", progress=0, error="")
            count = self._entry_count(entry)
            if count <= 0:
                entry["status"] = "跳过（没有可导出的组合）"
                self._emit_row(index)
                continue
            directory = (
                self._output_directory
                if self._flat_output
                else os.path.join(self._output_directory, entry["subdirectory"])
            )
            jobs.append(
                {
                    "index": index,
                    "document": entry["document"],
                    "parameters": {
                        "directory": directory,
                        "count": count,
                        "filename_template": self._filename_template.strip(),
                        "file_format": self._file_format,
                        "start_index": entry["start_index"],
                        "use_high_performance": True,
                        "traverse_mode": self._traverse_mode,
                        "use_smart_sampling": self._avoid_duplicates,
                    },
                }
            )
            slot = lambda current, row=index: self._on_document_progress(row, current)
            entry["document"].export_progress_updated.connect(slot)
            self._progress_slots[entry["document"]] = slot
        if not jobs:
            self._failure_summary = "没有可导出的标签页组合"
            self._succeeded = False
            self._running = False
            self.stateChanged.emit()
            return False

        self._workspace.setExportRunning(True)
        self.stateChanged.emit()
        task = _MultiTabExportTask(jobs, self._runner, self._cancel_event)
        task.signals.documentStarted.connect(self._on_document_started)
        task.signals.documentFinished.connect(self._on_document_finished)
        task.signals.finished.connect(self._on_finished)
        self._task = task
        QThreadPool.globalInstance().start(task)
        return True

    @Slot(result=bool)
    def cancelExport(self) -> bool:
        if not self._running or self._cancel_event.is_set():
            return False
        self._cancel_event.set()
        if 0 <= self._active_document_index < len(self._entries):
            self._entries[self._active_document_index]["document"].cancel_export()
        self.stateChanged.emit()
        return True

    @Slot(int)
    def _on_document_started(self, row: int) -> None:
        self._active_document_index = int(row)
        self._entries[int(row)]["status"] = "导出中"
        self._emit_row(int(row))

    @Slot(int, int)
    def _on_document_progress(self, row: int, current: int) -> None:
        if 0 <= int(row) < len(self._entries):
            entry = self._entries[int(row)]
            entry["progress"] = max(0, min(self._entry_count(entry), int(current)))
            self._emit_row(int(row))

    @Slot(int, bool, str, bool)
    def _on_document_finished(self, row: int, success: bool, error: str, canceled: bool) -> None:
        entry = self._entries[int(row)]
        entry["status"] = "已取消" if canceled else ("完成" if success else "失败")
        entry["error"] = str(error or "")
        if success:
            entry["progress"] = self._entry_count(entry)
        self._emit_row(int(row))

    @Slot(bool, bool)
    def _on_finished(self, success: bool, canceled: bool) -> None:
        self._disconnect_progress()
        self._task = None
        self._running = False
        self._canceled = bool(canceled)
        self._succeeded = bool(success)
        self._active_document_index = -1
        failures = [entry for entry in self._entries if entry["enabled"] and entry["status"] == "失败"]
        if failures:
            self._failure_summary = "；".join(
                f"{entry['title']}：{entry['error'] or '未知错误'}" for entry in failures
            )
        self._workspace.setExportRunning(False)
        self.stateChanged.emit()
