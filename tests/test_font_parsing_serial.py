"""字体解析必须串行 —— 并发会导致进程级崩溃。

## 事故背景（2026-11-18）

用户「打开软件直接闪退」。crash 日志：

    Windows fatal exception: code 0x80010012
    Thread 0x0000aa10 (most recent call first):
      File "fontTools\\ttLib\\ttFont.py", line 289 in __init__
      File "app\\models\\text_layer_font.py", line 742 in _read_embedded_font_names_all
      File "app\\models\\text_layer_font.py", line 558 in _extract_font_info_all
      File "app\\models\\text_layer_font.py", line 383 in _safe_extract
      File "concurrent\\futures\\thread.py", line 59 in run

    Windows fatal exception: access violation

## 根因

原实现用 `ThreadPoolExecutor(max_workers=16)` 并发解析字体。
`TTFont(..., lazy=True)` 是延迟解包 —— 构造时不读表，真正访问
`font['name']` 才去 `sfnt.py` 做内存映射解析。多个线程各自触发解包时，
fontTools 的 C 扩展（`_n_a_m_e.decompile` 等）不是线程安全的，
会在同一块文件映射上打架 → 野指针 → **access violation**。

关键：这是 **C 层崩溃，Python 的 `except Exception` 完全拦不住**，
进程直接死。用户看到的就是"双击后闪一下没了"，连日志都只有崩溃转储。

本机 1251 个字体文件、16 线程持续并发解包，几乎每次启动都能撞上。

## 修法

1. **串行解析**：去掉 ThreadPoolExecutor，for 循环逐个处理
2. **全局 RLock**：`_FONTTOOLS_LOCK` 包住所有 fontTools 解析。
   单靠"串行循环"不够 —— 这个扫描可能被多个地方同时调用
   （启动预扫描 / 打开字体下拉框 / 渲染时按需查字体），
   三条路径在不同线程里仍会撞车。
3. **落盘缓存**：串行全量实测 59.4 秒（本机 1251 个文件），
   缓存后二次加载 294ms。没有缓存的话串行化不可接受。

## 本文件锁什么

因为崩溃发生在 C 层、无法用 try/except 测「不崩」，所以改为**结构性断言**：
确认代码里不存在并发字体解析路径。这是能自动化的最强保证。
"""
from __future__ import annotations

from pathlib import Path
import re
import sys
import time

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

FONT_SOURCE = REPO_ROOT / "app" / "models" / "text_layer_font.py"


def _real_font_files(min_count: int = 1):
    """返回本机真实存在的字体文件路径列表。

    缓存读回时会逐个 `os.path.exists()` 校验，用假路径会被全部过滤掉，
    让测试变成"断言自己造的空数据" —— 那是在测错东西。
    """
    import glob
    import os

    roots = [
        os.path.join(os.environ.get("WINDIR", r"C://Windows"), "Fonts"),
        os.path.expanduser(r"~\AppData\Local\Microsoft\Windows\Fonts"),
    ]
    found = []
    for root in roots:
        if not os.path.isdir(root):
            continue
        for ext in ("*.ttf", "*.otf", "*.ttc"):
            found.extend(glob.glob(os.path.join(root, ext)))
    found = sorted(set(found))
    return found if len(found) >= min_count else []


# ---------------------------------------------------------------------------
# 结构性约束：不允许并发解析字体
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_no_thread_pool_in_font_parsing():
    """字体解析代码里不允许出现线程池。

    注解：这条是**防回退**。将来若有人觉得"串行太慢"又加回 ThreadPoolExecutor，
    会立刻让软件变成一启动就闪退 —— 这个测试就是那道闸门。
    """
    source = FONT_SOURCE.read_text(encoding="utf-8")

    # 允许出现在注释里（说明历史原因），但不允许出现在可执行代码中
    code_lines = [
        line for line in source.splitlines()
        if not line.strip().startswith("#")
    ]
    code = "\n".join(code_lines)

    assert "ThreadPoolExecutor" not in code, (
        "字体解析不允许用线程池 —— 会触发 fontTools C 层 access violation，"
        "进程直接崩溃（2026-11-18 事故）。需要加速请用多进程或落盘缓存。"
    )
    assert "as_completed" not in code, "同上，as_completed 属于并发解析路径"


@pytest.mark.unit
def test_fonttools_lock_exists():
    """必须存在全局 fontTools 互斥锁。

    单靠串行 for 循环不够：扫描入口可能被启动预扫描 / 字体下拉框 /
    渲染查询三条路径并发调用，需要锁把「所有 fontTools 解析」串成一条道。
    """
    import app.models.text_layer_font as module

    assert hasattr(module, "_FONTTOOLS_LOCK"), (
        "缺少 _FONTTOOLS_LOCK —— 并发调用字体扫描时仍会崩"
    )
    # 必须是可重入锁：同一线程内嵌套调用不能自锁死
    lock = module._FONTTOOLS_LOCK
    assert hasattr(lock, "acquire") and hasattr(lock, "release")
    with lock:
        with lock:  # 可重入验证：不卡住即通过
            pass


@pytest.mark.unit
def test_scan_loop_is_wrapped_in_lock():
    """解析循环必须持锁（防止锁定义存在但没被使用）。"""
    source = FONT_SOURCE.read_text(encoding="utf-8")

    # 找 `with _FONTTOOLS_LOCK:` 后紧跟 for 循环的形态
    pattern = re.compile(
        r"with\s+_FONTTOOLS_LOCK:\s*\n\s*for\s+",
        re.MULTILINE,
    )
    assert pattern.search(source), (
        "解析循环没有被 _FONTTOOLS_LOCK 包住 —— 锁形同虚设"
    )


# ---------------------------------------------------------------------------
# 缓存：串行化后的性能保证
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_cache_file_property_is_stable():
    """缓存路径应稳定指向用户数据目录下的 fonts_cache.json。"""
    from app.models.text_layer_font import TextLayerFontMixin

    class Probe(TextLayerFontMixin):
        pass

    probe = Probe()
    path = probe._fonts_cache_file
    assert path.endswith("fonts_cache.json"), f"缓存路径异常: {path}"


@pytest.mark.unit
def test_cache_save_and_load_roundtrip(tmp_path):
    """缓存能写能读，且内容一致。

    这是串行化可用的前提：全量串行要 59 秒，靠缓存把二次加载压到毫秒级。
    """
    from app.models.text_layer_font import TextLayerFontMixin

    class Probe(TextLayerFontMixin):
        pass

    probe = Probe()
    cache_file = tmp_path / "fonts_cache.json"
    probe._fonts_cache_file = str(cache_file)

    # ⚠️ 必须用**真实存在**的字体文件路径：
    # `_load_fonts_from_cache()` 会逐个 `os.path.exists(path)` 校验，
    # 路径不存在的条目会被丢弃（这是合理设计 —— 用户删了字体后缓存要自动失效）。
    real_fonts = _real_font_files(min_count=2)
    assert len(real_fonts) >= 2, "本机没找到足够字体文件，无法测缓存往返"

    fonts = ["测试家族A", "测试家族B"]
    faces = {
        fonts[0]: [{"style": "Regular", "path": real_fonts[0], "weight": 400, "italic": False}],
        fonts[1]: [{"style": "Regular", "path": real_fonts[1], "weight": 400, "italic": False}],
    }
    cn_names = {fonts[1]: "测试中文名"}
    paths = {fonts[0]: real_fonts[0], fonts[1]: real_fonts[1]}

    probe._save_fonts_to_cache(fonts, cn_names, paths, faces)
    assert cache_file.exists(), "缓存文件应被创建"

    loaded = probe._load_fonts_from_cache()
    assert loaded is not None, "刚写的缓存应能读回"
    got_fonts, got_cn, got_paths, got_faces = loaded
    assert set(got_fonts) == set(fonts)
    assert got_cn.get(fonts[1]) == "测试中文名"
    assert fonts[0] in got_paths


@pytest.mark.unit
def test_cache_is_fast_on_second_load(tmp_path):
    """缓存命中时加载必须明显快于全量扫描。

    不断言具体毫秒数（机器差异大），只断言"比扫描快一个数量级"：
    缓存加载 < 1 秒，而实测全量扫描 59 秒。
    """
    from app.models.text_layer_font import TextLayerFontMixin

    class Probe(TextLayerFontMixin):
        pass

    probe = Probe()
    cache_file = tmp_path / "fonts_cache.json"
    probe._fonts_cache_file = str(cache_file)

    # 用真实字体文件造一份大缓存：同一个真实文件挂到 900 个家族名下。
    # 加载时会逐个 exists 校验，所以不能用假路径。
    real = _real_font_files(min_count=1)
    assert real, "本机没找到字体文件"
    font_path = real[0]

    fonts = [f"Font{i}" for i in range(900)]
    faces = {
        f: [{"style": "Regular", "path": font_path, "weight": 400, "italic": False}]
        for f in fonts
    }
    probe._save_fonts_to_cache(fonts, {}, {}, faces)

    start = time.perf_counter()
    loaded = probe._load_fonts_from_cache()
    elapsed = time.perf_counter() - start

    assert loaded is not None
    assert len(loaded[0]) == 900, f"应保留 900 个家族，实际 {len(loaded[0])}"
    assert elapsed < 1.0, f"缓存加载耗时 {elapsed:.2f}s，超过 1 秒（异常）"