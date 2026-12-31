"""批量导出数量上限统一为 1,000,000 的回归测试。"""

from pathlib import Path

import pytest

from app.models.batch_export_coordinator import MAX_EXPORT_COUNT, BatchExportCoordinator
from app.qml.viewmodels.batch_export_view_model import BatchExportViewModel
from app.qml.viewmodels.multi_tab_export_view_model import MultiTabExportViewModel


@pytest.mark.unit
def test_max_export_count_constant():
    assert MAX_EXPORT_COUNT == 1_000_000


@pytest.mark.unit
def test_coordinator_allows_one_million():
    coordinator = BatchExportCoordinator()
    ok, message = coordinator.validate_export_params(
        directory="C:/tmp/batch-image-king-out",
        count=MAX_EXPORT_COUNT,
        filename_template="out_{index}",
        file_format="png",
    )
    assert ok is True
    assert message == ""

    ok, message = coordinator.validate_export_params(
        directory="C:/tmp/batch-image-king-out",
        count=MAX_EXPORT_COUNT + 1,
        filename_template="out_{index}",
        file_format="png",
    )
    assert ok is False
    assert "1000000" in message


@pytest.mark.unit
def test_batch_export_view_model_accepts_one_million(qapp, tmp_path: Path):
    from tests.test_qml_batch_export_view_model import _workspace

    view_model = BatchExportViewModel(workspace=_workspace())
    view_model.outputDirectory = str(tmp_path)
    view_model.count = 10_000
    assert view_model._validate() is True

    view_model.count = MAX_EXPORT_COUNT
    assert view_model._validate() is True

    view_model.count = MAX_EXPORT_COUNT + 1
    assert view_model._validate() is False
    assert "1 到 1000000" in view_model.errorMessage


@pytest.mark.unit
def test_multi_tab_export_view_model_accepts_one_million():
    from tests.test_qml_multi_tab_export import _workspace_sessions

    workspace, sessions = _workspace_sessions()
    view_model = MultiTabExportViewModel(workspace, sessions)
    assert view_model.count > 0
    assert view_model.setDocumentCount(0, 10_000) is True
    assert view_model.setDocumentCount(0, MAX_EXPORT_COUNT) is True
    assert view_model.setDocumentCount(0, MAX_EXPORT_COUNT + 1) is False
