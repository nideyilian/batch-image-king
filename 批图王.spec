# -*- mode: python ; coding: utf-8 -*-

# 该 spec 是唯一打包入口（build.py 通过 PyInstaller 调用本文件）。
# 模式由环境变量控制：
#   BTK_BUILD_MODE=onefile  → 便携版单文件（exe 内嵌全部二进制）
#   BTK_BUILD_MODE=onedir   → 安装版目录（默认，启动无需解压）
import os

# 排除清单与 build.py 共用同一份（见 build_excludes.py 里的用途说明）
from build_excludes import EXCLUDES, _strip_binaries, dedupe

BUILD_MODE = os.environ.get("BTK_BUILD_MODE", "onedir")
ONEFILE = BUILD_MODE == "onefile"

# 版本信息资源：优先用 build.py 按 app/version.py 实时生成的那份。
# 历史问题：这里原先写死 version='version_info.txt'（仓库内提交的旧文件，
# 版本号恒为 1.0.0.0），而 build.py 生成的是 build/version_info_generated.txt，
# 两者从未接上 —— 导致打出来的 exe 属性里永远是 1.0.0.0。
_generated = os.path.join('build', 'version_info_generated.txt')
VERSION_FILE = _generated if os.path.exists(_generated) else 'version_info.txt'


# U2Net 模型源目录。rembg 默认缓存在 ~/.u2net/；找不到就让打包跳过模型
# （此时打包版首次使用会自动联网下载，行为与源码环境一致）。
_U2NET_SRC = os.path.join(os.path.expanduser("~"), ".u2net")

a = Analysis(
    ['main.py'],
    pathex=[],
    binaries=[],
    datas=[
        # ⚠️ `presets` 是一个**文件**（pickle 格式的初始预设包），不是目录。
        #
        # ## 2026-11-18 修：预设库空白
        #
        # 原来写 `('presets', 'presets')`，PyInstaller 把源文件当成"目录内容"，
        # 结果打成 `_internal/presets/presets` —— 多套了一层。
        # 而 `preset_manager._copy_initial_presets()` 找的是
        # `_internal/presets` 并要求 `os.path.isfile()`：
        # 那里实际是个**目录**，判定失败 → 初始预设永远不会被复制到用户目录
        # → 用户打开软件看到预设库空白。
        #
        # 正确写法是把目标写成 `.` 表示"放到 _internal 根下、保持原文件名"，
        # 也就是让打包产物是 `_internal/presets`（文件）。
        ('presets', '.'),
        ('app/resources', 'app/resources'),
        ('app/qml/Main.qml', 'app/qml'),
        ('app/qml/components', 'app/qml/components'),
        ('app/qml/icons', 'app/qml/icons'),
        ('app/qml/assets', 'app/qml/assets'),
        # ---- 自动抠图模型（U2Net）----
        #
        # `rembg` 默认把模型缓存在 `~/.u2net/u2net.onnx`，**首次使用会联网下载**
        # 167.8MB。对用户意味着：装好软件、点一次"自动抠图"、然后卡在
        # "正在加载模型"等几分钟（网络差就彻底失败）。
        #
        # 所以把模型随包分发，运行时由 `app/utils/auto_cutout.py`
        # 设置 `U2NET_HOME` 指向包内目录，不再联网。
        #
        # 代价：安装包 +168MB。功能（深度学习抠图）本身就是这个量级，
        # 把它做成"可选下载"会让离线用户永远用不了 —— 这里选择随包。
        *(
            [(os.path.join(_U2NET_SRC, 'u2net.onnx'), 'models/u2net')]
            if os.path.isfile(os.path.join(_U2NET_SRC, 'u2net.onnx'))
            else []
        ),
    ],
    hiddenimports=[
        'PySide6',
        'PySide6.QtQml',
        'PySide6.QtQuick',
        'PySide6.QtQuickControls2',
        'PySide6.QtWidgets',
        'PIL',
        'pyvips',
        'app.workers.export_worker',
        'cv2',
        'numpy',
        # 更新清单签名验证（Ed25519）。必须显式列入：
        # cryptography 是"用到才导入"的延迟依赖，PyInstaller 静态分析容易漏收，
        # 一旦漏收，老用户升级时验签会 ImportError，更新链路直接断掉。
        'cryptography',
        'cryptography.hazmat.primitives.asymmetric.ed25519',
        'cryptography.hazmat.primitives.serialization',
        'cryptography.exceptions',
        # Rust 渲染内核（可选加速层）。必须显式列入：
        # 它是「运行时 try/except 导入」的扩展模块（app/utils/rust_accel.py），
        # PyInstaller 的静态分析看不到这个 import，不列就会漏打包。
        # 漏了不影响功能（自动回退 PIL），但用户会白白损失 5-8 倍渲染加速。
        'btw_render',
        # ---- 自动抠图（rembg + U2Net）----
        #
        # 这些必须是 hiddenimports：auto_cutout 里是「try/except 延迟导入」
        # （rembg 缺失时降级到纯 OpenCV），PyInstaller 静态分析看不到，
        # 不列就整条抠图链在所有打包版里失效。
        #
        # 代价：onnxruntime 的 DLL ≈ 50MB。已从 build_excludes 的排除清单
        # 里移除 onnx/onnxruntime，否则这里列了也会被 exclude 覆盖掉。
        'rembg',
        'rembg.sessions',
        'rembg.sessions.u2net',
        'onnxruntime',
        'onnxruntime.capi',
        'onnxruntime.capi._pybind_state',
        'pymatting',
        'numba',
        'llvmlite',
        'scipy.special',
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=dedupe(EXCLUDES),
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

# 剔除用不到的 Qt 原生库与 cv2 视频解码器。
# spec 没有 `--exclude-binary` 的等价参数，只能在 Analysis 之后过滤；过滤
# 规则集中在 build_excludes._strip_binaries，与命令行路径共用同一份。
a.binaries = _strip_binaries(a.binaries)

# onefile 模式下把 binaries/datas 塞进 exe；onedir 模式交给 COLLECT
_extra = (a.binaries + a.datas) if ONEFILE else []

exe = EXE(
    pyz,
    a.scripts,
    _extra,
    [],
    name='批图王',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    version=VERSION_FILE,
    icon=['app\\resources\\app_icon.ico'],
    exclude_binaries=not ONEFILE,
)

if ONEFILE:
    # 单文件模式不需要 COLLECT
    pass
else:
    coll = COLLECT(
        exe,
        a.binaries,
        a.datas,
        strip=False,
        upx=True,
        upx_exclude=[],
        name='批图王',
    )
