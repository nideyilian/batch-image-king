"""素材缺失探测的性能约束（不能重建整个文档）。

## 回归背景（2026-11-16）

杰哥反馈「打开预设卡片变得十分费时间」。

cProfile 定位到真实原因：`check_missing_sources()` 为了读出若干条
`image_source` 字符串，调用 `documents_from_preset_data()` 把**整个预设完整
重建**成 `Document` 对象树。代价实测：

    13 个预设 → 38 秒
      ├─ _find_font_path        935 次 / 35.7 秒   ← 文字字体解析
      ├─ render_text             56 次 / 23.9 秒   ← 真的去渲染文字
      └─ _measure_vertical_text  12 次 / 11.3 秒

而这些结果**一个都没用上**。判定素材是否丢失，只需要 `.cmp` pickle 里
每个图层的 `image_source` 字符串还在不在磁盘上。

改成直接读原始 dict 后：**38 秒 → 170 毫秒**（15 个预设）。

## 本文件锁什么

1. 正常 `.cmp` 走快路径 —— 不导入 `preset_document_loader`（那会连带拉进
   字体与渲染依赖），也不构造 Document
2. 判定结果与慢路径一致（同样能找出缺失的图层名）
3. 结构异常（老格式 / 损坏）安全回退到慢路径，不抛异常
"""
from __future__ import annotations

import os
from pathlib import Path
import sys

import pytest
from PIL import Image

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from app.models.document import Document
from app.utils.preset_manager import PresetManager
from app.utils.preset_thumbnail import _raw_cover_layers, check_missing_sources


@pytest.fixture()
def preset_env(qapp, tmp_path):
    """建一个含「1 个有效素材 + 1 个失效素材 + 1 个文字层」的预设。"""
    work_dir = str(tmp_path)
    manager = PresetManager(app_dir=work_dir, copy_initial=False)

    good_image = os.path.join(work_dir, "good.png")
    Image.new("RGBA", (60, 60), (40, 120, 200, 255)).save(good_image)

    document = Document()
    document.create_new(400, 300)
    document.tab_name = "封面"
    document.original_tab_name = "封面"
    document.add_layer("有效素材", 10, 10, 80, 60, image_source=good_image)
    # 这个路径必然不存在
    document.add_layer(
        "失效素材", 20, 20, 80, 60, image_source=os.path.join(work_dir, "gone.png")
    )
    document.add_text_layer_text("标题文字") if hasattr(
        document, "add_text_layer_text"
    ) else None

    preset_id = manager.save_preset_documents("测试预设", "", [document])
    assert preset_id
    return {"manager": manager, "preset_id": preset_id, "work_dir": work_dir}


@pytest.mark.unit
def test_missing_sources_reads_raw_dict_without_rebuilding(preset_env):
    """正常 .cmp 必须走快路径：不导入 preset_document_loader。

    `preset_document_loader` → `preset` 重建 → 字体解析，是最贵的那条链。
    快路径若意外导入它，说明逻辑回退了。
    """
    # 先确保模块没被别处预先导入
    sys.modules.pop("app.utils.preset_document_loader", None)

    missing = check_missing_sources(
        preset_env["preset_id"], preset_env["manager"].presets_dir
    )

    assert "失效素材" in missing
    assert "有效素材" not in missing
    assert (
        "app.utils.preset_document_loader" not in sys.modules
    ), "快路径不该导入 preset_document_loader —— 那会把字体解析整套拉进来"


@pytest.mark.unit
def test_missing_sources_is_fast(preset_env):
    """单次探测应远低于 100ms（原实现单次要 2~3 秒）。"""
    import time

    presets_dir = preset_env["manager"].presets_dir
    # 预热一次（第一次可能含磁盘缓存开销）
    check_missing_sources(preset_env["preset_id"], presets_dir)

    t = time.perf_counter()
    for _ in range(10):
        check_missing_sources(preset_env["preset_id"], presets_dir)
    elapsed = time.perf_counter() - t

    assert elapsed < 1.0, f"10 次探测耗时 {elapsed:.2f}s，预期 < 1s（单次 <100ms）"


@pytest.mark.unit
def test_raw_cover_layers_returns_dicts(preset_env):
    """`_raw_cover_layers` 应直接返回封面页的图层 dict 列表。"""
    from app.utils.trusted_pickle import load_trusted_pickle

    path = os.path.join(
        preset_env["manager"].presets_dir, f"{preset_env['preset_id']}.cmp"
    )
    with open(path, "rb") as handle:
        data = load_trusted_pickle(handle, path)

    layers = _raw_cover_layers(data)
    assert layers is not None, "标准格式应走快路径"
    assert len(layers) >= 2
    assert all(isinstance(layer, dict) for layer in layers)
    assert any("image_source" in layer for layer in layers)


@pytest.mark.unit
def test_raw_cover_layers_returns_none_on_odd_structure():
    """结构异常必须返回 None 让调用方回退，不能抛异常。"""
    assert _raw_cover_layers(None) is None
    assert _raw_cover_layers("not a dict") is None
    assert _raw_cover_layers({}) is None
    assert _raw_cover_layers({"documents": []}) is None
    assert _raw_cover_layers({"documents": ["not a dict"]}) is None
    # 图层里有非 dict（混合结构）也要回退，别赌
    assert _raw_cover_layers({"documents": [{"layers": [{"a": 1}, "odd"]}]}) is None


@pytest.mark.unit
def test_missing_sources_tolerates_missing_file(tmp_path):
    """预设文件不存在时返回空列表，不抛异常。"""
    assert check_missing_sources("no-such-preset", str(tmp_path)) == []
    assert check_missing_sources("", str(tmp_path)) == []


@pytest.mark.unit
def test_missing_sources_tolerates_corrupt_file(tmp_path):
    """损坏的 .cmp 不能让探测崩溃（它只是给卡片加个角标）。"""
    bad = tmp_path / "broken.cmp"
    bad.write_bytes(b"\x00\x01\x02 not a pickle")
    assert check_missing_sources("broken", str(tmp_path)) == []