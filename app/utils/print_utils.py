#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Safe print helpers.

Normal debug-style output is disabled by default because several preview and
render paths call these helpers at very high frequency. Set BTPW_VERBOSE_LOG=1
to restore verbose console output while diagnosing issues.
"""

import os
import sys


_VERBOSE_LOG = os.environ.get("BTPW_VERBOSE_LOG", "0").strip().lower() in (
    "1",
    "true",
    "yes",
    "on",
)
_ALWAYS_PRINT_PREFIXES = (
    "[ERROR]",
    "[CRITICAL]",
    "[严重错误]",
    "[发布]",
    # ⚠️ 语义就是「需要注意」，不该被当成噪音吞掉。
    # 2026-11-13：原本 `⚠️ 未找到签名私钥…` 会被静默过滤 ——
    # 打包的人以为签名成功，实际发出去的是未签名清单。
    "⚠️",
    "⚠",
)
_ALWAYS_PRINT_KEYWORDS = ("错误", "失败", "Exception", "Traceback")

# 发版流程的关键状态（2026-11-13 补）。
#
# 背景：`safe_print` 只放行「错误 / 失败」，成功信息一律静默 —— 这对高频
# 渲染路径是对的，但**签名成功与否是发版的决定性信息**。
# 之前 `_sign_manifest_payload` 成功后一声不吭，打包的人无法确认清单到底
# 签上了没有，只能事后去翻 json。失败反而能看到（因为含「错误」），
# 成功看不到 —— 正好反了。
_RELEASE_STATE_KEYWORDS = (
    "签名",
    "发布门禁",
    "更新清单",
)


def _should_print(message: str, debug: bool = False) -> bool:
    if _VERBOSE_LOG:
        return True
    if debug:
        return False
    text = str(message)
    if text.startswith(_ALWAYS_PRINT_PREFIXES):
        return True
    if any(keyword in text for keyword in _ALWAYS_PRINT_KEYWORDS):
        return True
    # 发版状态：成功也要可见，否则无法确认清单签没签上
    return any(keyword in text for keyword in _RELEASE_STATE_KEYWORDS)


def safe_print(*args, file=sys.stdout, sep=" ", end="\n", flush=False, debug=False):
    """Encoding-safe drop-in replacement for builtin ``print``.

    Accepts the same ``*args`` / ``file`` / ``sep`` / ``end`` / ``flush``
    keyword arguments as the builtin, so ``from ... import safe_print as print``
    is a safe, behavior-preserving alias. Only important messages are emitted by
    default (see ``_should_print``); all output goes through an encoding fallback
    so Chinese paths never crash the console.
    """
    if not args:
        text = ""
    else:
        text = sep.join(str(a) for a in args)
    if not _should_print(text, debug=debug):
        return
    try:
        file.write(text + end)
        if flush:
            file.flush()
    except (UnicodeEncodeError, OSError):
        try:
            ascii_text = text.encode("ascii", "ignore").decode("ascii")
            file.write(f"[ENCODING_ISSUE] {ascii_text}{end}")
        except Exception:
            pass
    except Exception:
        pass


def safe_print_debug(message: str):
    """Verbose debug print controlled by BTPW_VERBOSE_LOG."""
    if not _should_print(message, debug=True):
        return
    try:
        print(f"[DEBUG] {message}")
    except (UnicodeEncodeError, OSError):
        try:
            ascii_message = str(message).encode("ascii", "ignore").decode("ascii")
            print(f"[DEBUG] {ascii_message}")
        except Exception:
            print("[DEBUG] Message encoding failed")
