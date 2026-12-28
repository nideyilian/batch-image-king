"""初始预设必须能被导入成「界面上看得见」的条目。

## 事故背景（2026-11-18）

用户反馈「打开时预设库空白」。

## 完整因果链（三层叠加，缺一层都不会空白）

**第 1 层：打包错位**
`批图王.spec` 写的是 `('presets', 'presets')`，但源码里的 `presets`
是一个**文件**（803 字节 pickle），不是目录。
PyInstaller 把源文件当成"目录内容"，产物变成 `_internal/presets/presets`
—— 多套了一层。
而 `_copy_initial_presets()` 查的是 `_internal/presets` 并要求 `os.path.isfile()`：
那里实际是**目录**，判定失败。

**第 2 层：只复制不注册**
即便文件找到了，旧代码只做 `shutil.copy2` 复制成 `initial_presets` 就结束。
但 UI 列出预设的路径是：

    扫 presets_dir 里的 *.cmp 文件  +  查 presets_index.json

`initial_presets` **既没有 .cmp 后缀、也没进索引** —— 数据躺在目录里，
界面上一个都不显示。这就是用户看到的"空白"。

**第 3 层：初始化顺序错误**
`_copy_initial_presets()` 在 `_load_index()` **之前**执行，
所以复制那一步手里根本没有 `presets_index` 可用
（实测报错 `'PresetManager' object has no attribute 'presets_index'`）。
这正是旧代码"只敢复制文件、不敢写索引"的根本原因。

## 修法

1. spec 改成 `('presets', '.')`，产物就是 `_internal/presets`（文件）
2. 兼容旧结构：同时尝试 `presets` 和 `presets/presets` 两个候选路径
3. 新增 `_import_initial_preset()`：读数据 → 校验 → 落成 `.cmp` → **写索引**
4. 初始化顺序改成 `_load_index()` → `_copy_initial_presets()` → 再 `_load_index()`

## 本文件锁什么

预设空白是「数据在但界面看不到」，最有欺骗性。所以断言必须覆盖**两个层面**：
* 文件层面：`.cmp` 真的落在预设目录
* 索引层面：`presets_index.json` 里真的有这个键

只断言其中一个，都可能漏掉另一半的回归。
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))


def _make_initial_preset_file(directory: Path) -> Path:
    """造一份合法的初始预设 pickle（单文档格式）。

    格式与真实 `presets` 文件一致：
    {canvas_width, canvas_height, layers, selected_layer_index, export_settings}
    """
    import pickle

    data = {
        "canvas_width": 1280,
        "canvas_height": 720,
        "layers": [
            {"name": "图层 1", "x": 0, "y": 0, "width": 100, "height": 100,
             "visible": True, "opacity": 100},
            {"name": "图层 2", "x": 50, "y": 50, "width": 80, "height": 80,
             "visible": True, "opacity": 100},
        ],
        "selected_layer_index": 0,
        "export_settings": {},
    }
    target = directory / "presets"
    with open(target, "wb") as handle:
        pickle.dump(data, handle)
    return target


@pytest.fixture()
def fake_env(tmp_path, monkeypatch):
    """模拟「打包版程序目录 + 全新用户数据目录」。"""
    prog_dir = tmp_path / "prog"
    prog_dir.mkdir()
    user_dir = tmp_path / "user"
    user_dir.mkdir()

    _make_initial_preset_file(prog_dir)

    # 让 _copy_initial_presets 走打包分支
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(prog_dir), raising=False)

    return prog_dir, user_dir


# ---------------------------------------------------------------------------
# 核心：预设必须真的出现在索引里
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_initial_preset_becomes_visible_entry(fake_env):
    """包里有初始预设 → 启动后必须产生一个界面可见的条目。

    「可见」的定义：`.cmp` 文件存在 **且** 索引里有对应键。
    只满足一个都不算 —— 那正是旧 bug 的形态。
    """
    _prog_dir, user_dir = fake_env

    from app.utils.preset_manager import PresetManager

    manager = PresetManager(app_dir=str(user_dir))

    presets_dir = user_dir / "presets"
    cmp_files = list(presets_dir.glob("*.cmp"))
    assert cmp_files, f"应有 .cmp 预设文件，实际目录内容: {list(presets_dir.iterdir())}"

    index_path = presets_dir / "presets_index.json"
    assert index_path.exists(), "必须写出索引文件，否则界面读不到"

    with open(index_path, encoding="utf-8") as handle:
        index = json.load(handle)

    assert index, "索引不能为空"
    assert manager.presets_index, "内存里的索引也应有条目"


@pytest.mark.unit
def test_index_entry_has_required_metadata(fake_env):
    """索引条目要有界面渲染需要的最小字段集。"""
    _prog_dir, user_dir = fake_env

    from app.utils.preset_manager import PresetManager

    manager = PresetManager(app_dir=str(user_dir))
    assert manager.presets_index

    for preset_id, entry in manager.presets_index.items():
        assert isinstance(entry, dict), f"{preset_id} 的索引项不是 dict"
        assert entry.get("name"), f"{preset_id} 缺少 name（界面要显示）"
        assert entry.get("file"), f"{preset_id} 缺少 file（要知道读哪个 .cmp）"
        assert entry.get("canvas_sizes"), f"{preset_id} 缺少 canvas_sizes（卡片要显示尺寸）"


@pytest.mark.unit
def test_imported_cmp_contains_original_document_data(fake_env):
    """导入的 .cmp 内容要和原始预设数据一致，不能被转换丢内容。"""
    _prog_dir, user_dir = fake_env

    from app.utils.preset_manager import PresetManager
    from app.utils.trusted_pickle import load_trusted_pickle

    PresetManager(app_dir=str(user_dir))

    cmp_files = list((user_dir / "presets").glob("*.cmp"))
    assert cmp_files

    with open(cmp_files[0], "rb") as handle:
        restored = load_trusted_pickle(handle, str(cmp_files[0]))

    assert restored["canvas_width"] == 1280
    assert restored["canvas_height"] == 720
    assert len(restored["layers"]) == 2


# ---------------------------------------------------------------------------
# 兼容旧结构（已装旧版用户的升级路径）
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_legacy_nested_presets_layout_is_imported(tmp_path, monkeypatch):
    """旧版打包结构 `presets/presets`（多套一层）也要能导入。

    已经装了旧版的用户，程序目录里就是这么放的。
    不兼容的话他们升完级还是空白 —— 修了等于没修。
    """
    prog_dir = tmp_path / "prog_legacy"
    prog_dir.mkdir()
    nested = prog_dir / "presets"
    nested.mkdir()
    _make_initial_preset_file(nested)   # 产物是 presets/presets

    user_dir = tmp_path / "user_legacy"
    user_dir.mkdir()

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(prog_dir), raising=False)

    from app.utils.preset_manager import PresetManager

    manager = PresetManager(app_dir=str(user_dir))

    cmp_files = list((user_dir / "presets").glob("*.cmp"))
    assert cmp_files, "旧结构也应被识别并导入"
    assert manager.presets_index, "索引也应有条目"


# ---------------------------------------------------------------------------
# 幂等与健壮性
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_import_is_idempotent(fake_env):
    """重复启动不该重复导入或产生重复条目。"""
    _prog_dir, user_dir = fake_env

    from app.utils.preset_manager import PresetManager

    first = PresetManager(app_dir=str(user_dir))
    count_after_first = len(first.presets_index)
    files_after_first = sorted(p.name for p in (user_dir / "presets").iterdir())

    second = PresetManager(app_dir=str(user_dir))
    count_after_second = len(second.presets_index)
    files_after_second = sorted(p.name for p in (user_dir / "presets").iterdir())

    assert count_after_first == count_after_second, "索引条目数不该增长"
    assert files_after_first == files_after_second, "目录不该多出文件"


@pytest.mark.unit
def test_corrupt_initial_preset_does_not_crash(tmp_path, monkeypatch):
    """初始预设损坏时不该让程序启动失败（只是没有预设）。"""
    prog_dir = tmp_path / "prog_bad"
    prog_dir.mkdir()
    (prog_dir / "presets").write_bytes(b"this is not a valid pickle")

    user_dir = tmp_path / "user_bad"
    user_dir.mkdir()

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(prog_dir), raising=False)

    from app.utils.preset_manager import PresetManager

    # 不抛出即通过
    manager = PresetManager(app_dir=str(user_dir))
    assert isinstance(manager.presets_index, dict)


@pytest.mark.unit
def test_no_initial_preset_file_is_fine(tmp_path, monkeypatch):
    """包里没有初始预设时，正常启动、预设库就是空的。"""
    prog_dir = tmp_path / "prog_empty"
    prog_dir.mkdir()
    user_dir = tmp_path / "user_empty"
    user_dir.mkdir()

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(prog_dir), raising=False)

    from app.utils.preset_manager import PresetManager

    manager = PresetManager(app_dir=str(user_dir))
    assert manager.presets_index == {}


@pytest.mark.unit
def test_user_presets_are_not_overwritten(fake_env):
    """用户自己已有的预设不能被初始预设覆盖。"""
    _prog_dir, user_dir = fake_env

    from app.utils.preset_manager import PresetManager
    from app.utils.trusted_pickle import load_trusted_pickle

    # 第一次：导入初始预设
    PresetManager(app_dir=str(user_dir))

    presets_dir = user_dir / "presets"
    cmp_files = list(presets_dir.glob("*.cmp"))
    assert cmp_files

    # 模拟用户改了这个预设
    target = cmp_files[0]
    with open(target, "rb") as handle:
        data = load_trusted_pickle(handle, str(target))
    data["canvas_width"] = 999
    import pickle
    with open(target, "wb") as handle:
        pickle.dump(data, handle)

    # 第二次启动：不应把用户的修改覆盖回 1280
    PresetManager(app_dir=str(user_dir))
    with open(target, "rb") as handle:
        after = load_trusted_pickle(handle, str(target))
    assert after["canvas_width"] == 999, "用户修改被初始预设覆盖了"