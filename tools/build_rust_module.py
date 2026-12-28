#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""构建 Rust 渲染内核的 Python 扩展模块。

把 `rust/crates/btw-py` 编成 `btw_render.pyd`，放到项目根目录，
Python 侧 `import btw_render` 即可。

用法：
    python tools/build_rust_module.py            # release 构建
    python tools/build_rust_module.py --debug    # debug 构建（快但慢 2-3 倍）
    python tools/build_rust_module.py --check    # 只检查能否构建，不落盘

产物：
    <项目根>/btw_render.pyd     ← Python 导入用
    rust/target/<profile>/btw_render.dll

为什么复制成 .pyd 而不是改 sys.path：
    Windows 的扩展模块后缀必须是 .pyd，Python 的 import 机制不会把 .dll
    当成扩展模块。直接复制最省事，也避免下游脚本各自拼 sys.path。
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RUST_DIR = os.path.join(ROOT, "rust")
MODULE_NAME = "btw_render"


def find_cargo() -> str | None:
    """找 cargo。优先 PATH，其次 ~/.cargo/bin。"""
    exe = shutil.which("cargo")
    if exe:
        return exe
    home = os.path.expanduser("~")
    for name in ("cargo.exe", "cargo"):
        p = os.path.join(home, ".cargo", "bin", name)
        if os.path.exists(p):
            return p
    return None


def build(debug: bool = False) -> tuple[bool, str]:
    cargo = find_cargo()
    if not cargo:
        return False, "找不到 cargo（装 Rust 工具链：https://rustup.rs）"

    profile = "dev" if debug else "release"
    args = [cargo, "build", "-p", "btw-py"]
    if not debug:
        args.append("--release")

    env = dict(os.environ)
    env["PATH"] = os.pathsep.join(
        [os.path.join(os.path.expanduser("~"), ".cargo", "bin"), env.get("PATH", "")]
    )

    t0 = time.time()
    r = subprocess.run(args, cwd=RUST_DIR, capture_output=True, text=True, env=env)
    secs = time.time() - t0

    if r.returncode != 0:
        return False, f"cargo 失败（{secs:.1f}s）:\n{r.stderr[-3000:]}"

    src = os.path.join(RUST_DIR, "target", profile, f"{MODULE_NAME}.dll")
    if not os.path.exists(src):
        return False, f"构建成功但找不到产物：{src}"

    return True, src


def install(src: str) -> str:
    """把 dll 复制成项目根目录的 .pyd，并校验真的复制成功。

    ## 为什么要校验

    Windows 上如果某个 Python 进程正持有这个 `.pyd`（比如 IDE 里跑着
    测试、或上一次的 `import btw_render` 还在内存里），`copy2` 会抛
    `PermissionError`；而更隐蔽的是**目标文件存在但没被更新** ——
    随后跑出来的是旧二进制，结论全错。

    这个坑踩过四次（2026-11 期间），所以现在复制完必须核对大小 + 时间。
    """
    dst = os.path.join(ROOT, f"{MODULE_NAME}.pyd")
    try:
        shutil.copy2(src, dst)
    except PermissionError as e:
        raise SystemExit(
            f"[错误] 无法写入 {dst}：文件被占用。\n"
            f"        关掉所有正在跑 批图王 / pytest / IDE 调试会话后重试。\n"
            f"        原始错误：{e}"
        ) from e

    src_size = os.path.getsize(src)
    dst_size = os.path.getsize(dst)
    if src_size != dst_size:
        raise SystemExit(
            f"[错误] 复制不完整：源 {src_size} 字节，目标 {dst_size} 字节"
        )
    if os.path.getmtime(dst) + 1 < os.path.getmtime(src):
        raise SystemExit(
            "[错误] 目标 .pyd 比源文件旧 —— 复制没生效（多半被占用）"
        )
    return dst


def check_import() -> tuple[bool, str]:
    """验证能导入且函数齐全。"""
    try:
        import importlib

        if MODULE_NAME in sys.modules:
            del sys.modules[MODULE_NAME]
        sys.path.insert(0, ROOT)
        m = importlib.import_module(MODULE_NAME)

        # ⚠️ 这份清单必须跟着 lib.rs 的 `add_function` 一起更新。
        # 早先它只列了 12 个旧函数，新加的 gaussian_blur 没进去 ——
        # 于是「验证通过」但函数其实不存在，白跑一轮。
        required = [
            "blend",
            "resize", "resize_straight", "resize_pillow",
            "gaussian_blur", "gaussian_blur_plane",
            "rotate", "rotate_size",
            "composite", "composite_stack",
            "color_overlay", "gradient_overlay", "corner_radius", "stroke",
            "clone_grid_positions", "auto_blend_should_multiply",
            "dirty_region", "effects_outset_px",
            "set_thread_count", "thread_count", "recommended_thread_count",
        ]
        missing = [n for n in required if not hasattr(m, n)]
        if missing:
            return False, f"缺少函数：{missing}"

        n_modes = len(m.BLEND_MODES)
        return True, (
            f"v{m.__version__}，{len(required)} 个函数，"
            f"{n_modes} 种混合模式，{m.thread_count()} 线程"
        )
    except Exception as e:  # noqa: BLE001
        return False, f"导入失败：{type(e).__name__}: {e}"


def main() -> int:
    ap = argparse.ArgumentParser(description="构建 btw_render Python 扩展模块")
    ap.add_argument("--debug", action="store_true", help="debug 构建")
    ap.add_argument("--check", action="store_true", help="只检查构建，不复制产物")
    a = ap.parse_args()

    print("[1/3] 构建 Rust 模块…")
    ok, info = build(debug=a.debug)
    if not ok:
        print(f"  ✗ {info}")
        return 1
    print(f"  ✓ {info}")

    if a.check:
        print("[2/3] --check：跳过复制")
        print("[3/3] 跳过导入验证")
        return 0

    print("[2/3] 安装到项目根…")
    dst = install(info)
    size_kb = os.path.getsize(dst) / 1024
    print(f"  ✓ {dst}  ({size_kb:.1f} KB)")

    print("[3/3] 验证导入…")
    ok, msg = check_import()
    if not ok:
        print(f"  ✗ {msg}")
        return 1
    print(f"  ✓ {msg}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
