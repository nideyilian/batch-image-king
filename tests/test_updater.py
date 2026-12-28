"""app/utils/updater.py 自动更新逻辑单元测试。"""

from __future__ import annotations

import hashlib
import http.server
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from app.utils import updater


@pytest.fixture
def no_signing_key(monkeypatch, tmp_path):
    """把「本机完全没有私钥」这个前提显式造出来。

    ## 为什么需要它

    `build.py::_find_signing_key()` 会按顺序查四处：
      1. `BTPW_SIGNING_KEY` 环境变量
      2. 当前目录 `update_private_key.txt`
      3. 仓库根 `update_private_key.txt`
      4. `~/批图王签名密钥/update_private_key.txt`   ← 2026-11-13 补

    第 4 条加上之后，**本机开发者的 home 里通常真有私钥**，
    于是「无密钥」的测试会意外走到签名成功分支 —— 断言就假失败了。

    这个 fixture 把 home 指到临时空目录，保证「真的找不到」。
    """
    import build as build_mod

    empty_home = tmp_path / "empty_home"
    empty_home.mkdir()
    monkeypatch.setattr(build_mod.Path, "home", staticmethod(lambda: empty_home))
    monkeypatch.setenv("BTPW_SIGNING_KEY", str(tmp_path / "no_such_key.txt"))
    monkeypatch.setattr(build_mod, "REPO_ROOT", tmp_path / "no_repo")
    monkeypatch.chdir(tmp_path)
    return empty_home

REPO_ROOT = Path(__file__).resolve().parents[1]

# ---------------------------------------------------------------------------
# 清单签名辅助（2026-11-02 加入签名后新增）
# ---------------------------------------------------------------------------
# 签名生效后，未签名的清单会被 fetch_update_info 拒绝。所以这几条原本
# "造个假 JSON 就能测" 的用例必须真的签一下。
#
# 做法：现场生成一对临时密钥，并用 monkeypatch 把**内置公钥**替换成测试公钥。
# 不依赖仓库里那把真实发布密钥 —— 否则测试会绑死在一份无法复现的私钥上。

def _make_signing_keypair():
    """现场生成 Ed25519 密钥对，返回 (private_key, public_b64)。"""
    crypto_serialization = pytest.importorskip(
        "cryptography.hazmat.primitives.serialization",
        reason="清单签名依赖 cryptography",
    )
    pytest.importorskip("cryptography.hazmat.primitives.asymmetric.ed25519")
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    import base64 as _b64

    private_key = Ed25519PrivateKey.generate()
    public_b64 = _b64.b64encode(
        private_key.public_key().public_bytes(
            encoding=crypto_serialization.Encoding.Raw,
            format=crypto_serialization.PublicFormat.Raw,
        )
    ).decode()
    return private_key, public_b64


def _write_signed_manifest(path, payload: dict, private_key) -> Path:
    """把 payload 签名后写入 path，返回 path。"""
    import base64 as _b64

    from app.utils.updater_signature import SIGNATURE_ALGORITHM, canonical_payload

    signed = dict(payload)
    signed["signature"] = _b64.b64encode(private_key.sign(canonical_payload(signed))).decode()
    signed["signature_algorithm"] = SIGNATURE_ALGORITHM
    path.write_text(
        json.dumps(signed, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return path


@pytest.fixture
def signing(monkeypatch):
    """把内置公钥换成临时测试公钥，返回 (private_key, write_signed_manifest)。

    用 fixture 而不是在每个测试里重复 monkeypatch，避免漏改导致测试
    意外走"过渡期"分支而"假装通过"。
    """
    private_key, public_b64 = _make_signing_keypair()
    from app.utils import updater_signature as sig_module

    monkeypatch.setattr(sig_module, "UPDATE_PUBLIC_KEY_B64", public_b64)
    monkeypatch.delenv("BTPW_UPDATE_ALLOW_UNSIGNED", raising=False)
    return private_key, _write_signed_manifest




@pytest.mark.unit
def test_get_current_version_matches_app_version():
    from app.version import APP_VERSION

    assert updater.get_current_version() == str(APP_VERSION)


@pytest.mark.unit
def test_normalize_version():
    assert updater.normalize_version("1.2.3") == (1, 2, 3)
    assert updater.normalize_version("v2.0.0") == (2, 0, 0)
    assert updater.normalize_version("1.2.3.4") == (1, 2, 3, 4)
    assert updater.normalize_version("") == (0,)
    assert updater.normalize_version("abc") == (0,)


@pytest.mark.unit
def test_is_newer():
    assert updater.is_newer("1.1.0", "1.0.0") is True
    assert updater.is_newer("1.0.0", "1.0.0") is False
    assert updater.is_newer("1.0.0", "1.1.0") is False
    assert updater.is_newer("2.0", "1.9.9") is True
    assert updater.is_newer("1.0.1", "1.0") is True
    assert updater.is_newer("0.9.9", "1.0.0") is False


@pytest.mark.unit
def test_fetch_update_info_from_local_file(tmp_path, signing):
    private_key, write_signed = signing
    payload = {
        "version": "2.0.0",
        "release_notes": "test notes",
        "download_url": "https://example.com/app.exe",
        "installer_url": "https://example.com/setup.exe",
        "required": True,
        "published_at": "2026-08-07",
    }
    manifest = write_signed(tmp_path / "update.json", payload, private_key)
    url = manifest.as_uri()
    info = updater.fetch_update_info(url)
    assert info.version == "2.0.0"
    assert info.release_notes == "test notes"
    assert info.required is True
    assert info.download_url == "https://example.com/app.exe"
    assert info.installer_url == "https://example.com/setup.exe"
    assert info.published_at == "2026-08-07"
    assert info.manifest_url == url


@pytest.mark.unit
def test_fetch_update_info_missing_fields_default(tmp_path, signing):
    private_key, write_signed = signing
    manifest = write_signed(tmp_path / "update.json", {"version": "2.0.0"}, private_key)
    info = updater.fetch_update_info(manifest.as_uri())
    assert info.release_notes == ""
    assert info.download_url == ""
    assert info.installer_url == ""
    assert info.required is False


@pytest.mark.unit
def test_check_for_update_detects_newer(tmp_path, signing):
    private_key, write_signed = signing
    manifest = write_signed(
        tmp_path / "update.json",
        {"version": "1.1.0", "download_url": "https://example.com/u"},
        private_key,
    )
    info = updater.check_for_update(manifest.as_uri(), current_version="1.0.0")
    assert info is not None
    assert info.version == "1.1.0"


@pytest.mark.unit
def test_check_for_update_returns_none_when_same_or_older(tmp_path, signing):
    private_key, write_signed = signing
    manifest = write_signed(tmp_path / "update.json", {"version": "1.0.0"}, private_key)
    assert updater.check_for_update(manifest.as_uri(), current_version="1.0.0") is None
    write_signed(manifest, {"version": "0.9.0"}, private_key)
    assert updater.check_for_update(manifest.as_uri(), current_version="1.0.0") is None


@pytest.mark.unit
def test_download_file_from_local(tmp_path):
    source = tmp_path / "source.bin"
    payload = b"0123456789" * 100
    source.write_bytes(payload)
    dest = tmp_path / "out" / "file.bin"
    progress = []
    result = updater.download_file(
        source.as_uri(),
        dest,
        progress_cb=lambda received, total: progress.append((received, total)),
    )
    assert result == dest
    assert dest.read_bytes() == payload
    assert progress[-1][0] == len(payload)


@pytest.mark.unit
def test_committed_update_manifest_is_in_sync():
    manifest_path = REPO_ROOT / "update" / "update.json"
    assert manifest_path.exists()
    payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert payload["version"] == updater.get_current_version()
    assert payload["download_url"].startswith("https://github.com/")
    assert payload["installer_url"].startswith("https://github.com/")


@pytest.mark.unit
def test_committed_update_manifest_has_valid_signature():
    """仓库里这份清单必须能被**真实发布公钥**验签通过。

    这条守的是发版流程最容易漏的一步：改了 update.json 里的版本号 / 下载地址
    却忘记重新签名。漏签的后果不是"报错"，而是所有已升级的客户端
    **静默拒绝这次更新** —— 用户只会看到"已是最新版本"，永远收不到新版。

    注意：这里刻意不 monkeypatch 公钥，用的是源码里内置的那把。
    """
    crypto = pytest.importorskip(
        "cryptography", reason="清单签名依赖 cryptography"
    )
    from app.utils.updater_signature import (
        ManifestSignatureError,
        is_public_key_configured,
        verify_manifest,
    )

    if not is_public_key_configured():
        pytest.skip("尚未配置发布公钥（过渡期），跳过签名校验")

    manifest_path = REPO_ROOT / "update" / "update.json"
    payload = json.loads(manifest_path.read_text(encoding="utf-8"))

    try:
        verify_manifest(payload, allow_unsigned=False)
    except ManifestSignatureError as error:
        pytest.fail(
            f"仓库清单签名无效：{error}\n"
            f"改过 update/update.json 后必须重新签名：\n"
            f"  python tools/sign_update_manifest.py update/update.json"
        )


@pytest.mark.unit
def test_parse_apply_update_args():
    new_exe, wait_pid, relaunch = updater.parse_apply_update_args(
        ["--apply-update", r"C:\tmp\批图王_new.exe", "--wait-pid", "1234"]
    )
    assert new_exe == r"C:\tmp\批图王_new.exe"
    assert wait_pid == 1234
    assert relaunch is True

    new_exe, wait_pid, relaunch = updater.parse_apply_update_args(["--no-relaunch"])
    assert new_exe == ""
    assert wait_pid == 0
    assert relaunch is False

    new_exe, wait_pid, _ = updater.parse_apply_update_args(["--wait-pid", "abc"])
    assert wait_pid == 0
    assert new_exe == ""


@pytest.mark.unit
def test_main_forwards_apply_update_flag_to_argument_parser():
    source = (REPO_ROOT / "main.py").read_text(encoding="utf-8")

    assert "parse_apply_update_args(sys.argv[1:])" in source


@pytest.mark.unit
def test_apply_update_stops_when_main_process_does_not_exit(tmp_path, monkeypatch):
    current_exe = tmp_path / "batch-image-king.exe"
    new_exe = tmp_path / "batch-image-king_new.exe"
    current_exe.write_bytes(b"old")
    new_exe.write_bytes(b"new")
    monkeypatch.setattr(updater, "is_frozen", lambda: True)
    monkeypatch.setattr(updater, "wait_for_process", lambda *args, **kwargs: False)

    result = updater.apply_update(
        new_exe,
        current_exe=current_exe,
        wait_pid=1234,
        relaunch=False,
    )

    assert result == 4
    assert current_exe.read_bytes() == b"old"
    assert new_exe.read_bytes() == b"new"


@pytest.mark.unit
def test_wait_for_process_returns_when_pid_gone():
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    assert updater.wait_for_process(proc.pid, timeout=5) is True


@pytest.mark.unit
def test_qml_registers_update_manager():
    qml_main = (REPO_ROOT / "app" / "qml" / "qml_main.py").read_text(encoding="utf-8")
    main_qml = (REPO_ROOT / "app" / "qml" / "Main.qml").read_text(encoding="utf-8")

    assert "UpdateViewModel" in qml_main
    assert 'setContextProperty("updateManager", update_manager)' in qml_main
    assert "checkForUpdatesSilent" in qml_main
    assert 'id: "updateDialog"' in main_qml or "id: updateDialog" in main_qml
    # 2026-11-04：helpMenu 是无入口死菜单，已删除；「检查更新」改由 commandMenu
    # 的文本别名 + 工具栏按钮承载，两处均带真实快捷键标注。
    assert "id: helpMenu" not in main_qml
    assert 'text: "检查更新\\tCtrl+Shift+U"' in main_qml
    assert "id: updateBanner" in main_qml
    assert "updateManager.readyToInstall" in main_qml
    assert "updateManager.installDownloadedUpdate()" in main_qml
    assert "pendingUpdateInstall" in main_qml
    # 2026-11-04：restartRequested 曾经没有任何接收者，spawn 出更新进程后
    # 只能靠 window.close() 软退出，进程不退导致更新静默失败。
    assert "restartRequested.connect" in qml_main
    assert "QTimer.singleShot(3000, app.quit)" in qml_main
    assert "consumeUpdateResult" in qml_main


@pytest.mark.unit
def test_quit_policy_restored_before_event_loop():
    """退出策略必须在事件循环开始之前恢复，且晚于启动画面收起。

    2026-11-04 实测：恢复语句写在 qml_main() 返回之后（app.exec 已结束），
    全生命周期 quitOnLastWindowClosed=False → 关窗口后进程变无窗口僵尸，
    updater_tool 的 --wait-pid 永远等不到，更新静默失败。
    """
    source = (REPO_ROOT / "main.py").read_text(encoding="utf-8")
    restore = "app.setQuitOnLastWindowClosed(True)"
    call = "qml_main(app=app, on_ready=_finish_splash)"
    assert source.count(restore) == 1, "恢复语句有且只能有一处"
    assert source.index(restore) < source.index(call), (
        "恢复退出策略必须发生在 qml_main() 启动事件循环之前"
    )
    # 但也不能太早：启动画面还开着时恢复，splash 关闭会误触发退出
    assert source.index("splash.finish_with(qml_window)") < source.index(restore)


@pytest.mark.unit
def test_download_completion_waits_for_explicit_install(tmp_path, monkeypatch):
    from app.qml.viewmodels.update_view_model import UpdateViewModel

    downloaded_exe = tmp_path / "batch-image-king_new.exe"
    downloaded_exe.write_bytes(b"new")
    spawn_calls = []
    finished = []
    restarts = []
    monkeypatch.setattr(updater, "new_exe_path", lambda: downloaded_exe)
    monkeypatch.setattr(
        updater,
        "spawn_apply_update",
        lambda **kwargs: spawn_calls.append(kwargs) or True,
    )
    view_model = UpdateViewModel()
    view_model.updateFinished.connect(lambda ok, message: finished.append((ok, message)))
    view_model.restartRequested.connect(lambda: restarts.append(True))

    view_model._on_download_done(True, "")

    assert view_model.readyToInstall is True
    assert spawn_calls == []
    assert finished and finished[-1][0] is True

    assert view_model.installDownloadedUpdate() is True
    assert len(spawn_calls) == 1
    assert spawn_calls[0]["new_exe"] == downloaded_exe
    assert restarts == [True]


@pytest.mark.unit
def test_install_failure_keeps_application_open(tmp_path, monkeypatch):
    from app.qml.viewmodels.update_view_model import UpdateViewModel

    downloaded_exe = tmp_path / "batch-image-king_new.exe"
    downloaded_exe.write_bytes(b"new")
    monkeypatch.setattr(updater, "new_exe_path", lambda: downloaded_exe)
    monkeypatch.setattr(updater, "spawn_apply_update", lambda **kwargs: False)
    view_model = UpdateViewModel()
    failures = []
    restarts = []
    view_model.updateFinished.connect(lambda ok, message: failures.append((ok, message)))
    view_model.restartRequested.connect(lambda: restarts.append(True))
    view_model._on_download_done(True, "")

    assert view_model.installDownloadedUpdate() is False
    assert view_model.readyToInstall is True
    assert view_model.errorMessage
    assert failures[-1][0] is False
    assert restarts == []


@pytest.mark.unit
def test_nsis_installer_script_has_utf8_bom():
    script = REPO_ROOT / "installer" / "批图王.nsi"
    assert script.exists()
    assert script.read_bytes()[:3] == b"\xef\xbb\xbf"


@pytest.mark.unit
def test_nsis_downgrade_guard_aborts_only_when_installed_is_higher():
    """降级保护必须仅在「本机版本高于安装包」时中止。

    VersionCompare 返回：0=相等，1=第一个参数(本机)更高，2=第二个参数(安装包)更高。
    因此中止条件必须是 $1 == 1；写成 $1 > 0 会把「安装包更高」(2) 也误判为降级。
    """
    script = REPO_ROOT / "installer" / "批图王.nsi"
    text = script.read_text(encoding="utf-8-sig")
    assert '${VersionCompare} "$0" "${APP_VERSION}" $1' in text
    assert "${If} $1 == 1" in text
    assert "${If} $1 > 0" not in text


@pytest.mark.unit
def test_manifest_candidates_include_default_and_mirrors(monkeypatch):
    monkeypatch.delenv("BTPW_UPDATE_URL", raising=False)
    urls = updater._manifest_url_candidates()
    assert urls[0] == updater.DEFAULT_MANIFEST_URL
    assert updater.MANIFEST_MIRRORS[0] in urls


@pytest.mark.unit
def test_manifest_candidates_prefers_explicit_and_env(monkeypatch):
    monkeypatch.setenv("BTPW_UPDATE_URL", "https://mirror.example/update.json")
    urls = updater._manifest_url_candidates("https://explicit.example/update.json")
    assert urls[0] == "https://explicit.example/update.json"
    assert urls[1] == "https://mirror.example/update.json"
    assert updater.DEFAULT_MANIFEST_URL in urls


@pytest.mark.unit
def test_expand_download_urls_adds_proxies():
    official = (
        "https://github.com/nideyilian/batch-image-king/releases/download/"
        "v1.2.0/batch-image-king.exe"
    )
    urls = updater.expand_download_urls(official)
    assert urls[0] == official
    assert len(urls) == 1 + len(updater.GITHUB_PROXY_PREFIXES)
    for prefix in updater.GITHUB_PROXY_PREFIXES:
        assert prefix + official in urls


@pytest.mark.unit
def test_expand_download_urls_keeps_non_github():
    url = "https://example.com/app.exe"
    assert updater.expand_download_urls(url) == [url]


@pytest.mark.unit
def test_download_update_falls_back_to_next_url(tmp_path):
    good = tmp_path / "good.bin"
    payload = b"hello" * 100
    good.write_bytes(payload)
    missing = (tmp_path / "missing.bin").as_uri()
    dest = tmp_path / "out" / "app.bin"
    result = updater.download_update([missing, good.as_uri()], dest)
    assert result == dest
    assert dest.read_bytes() == payload


@pytest.mark.unit
def test_download_update_all_fail_raises(tmp_path):
    missing1 = (tmp_path / "m1.bin").as_uri()
    missing2 = (tmp_path / "m2.bin").as_uri()
    dest = tmp_path / "out" / "app.bin"
    with pytest.raises(Exception):
        updater.download_update([missing1, missing2], dest)


@pytest.mark.unit
def test_download_update_verifies_sha256(tmp_path):

    good = tmp_path / "good.bin"
    payload = b"payload" * 50
    good.write_bytes(payload)
    digest = hashlib.sha256(payload).hexdigest()
    dest = tmp_path / "out" / "app.bin"
    assert updater.download_update([good.as_uri()], dest, sha256=digest) == dest
    assert dest.read_bytes() == payload


@pytest.mark.unit
def test_download_update_rejects_wrong_sha256(tmp_path):
    good = tmp_path / "good.bin"
    good.write_bytes(b"payload" * 50)
    dest = tmp_path / "out" / "app.bin"
    with pytest.raises(updater.UpdateIntegrityError):
        updater.download_update([good.as_uri()], dest, sha256="0" * 64)
    assert not dest.exists()


@pytest.mark.unit
def test_check_for_update_falls_back_to_mirror(tmp_path, monkeypatch, signing):
    private_key, write_signed = signing
    manifest = write_signed(
        tmp_path / "update.json",
        {"version": "2.0.0", "download_url": "https://example.com/u"},
        private_key,
    )
    missing = (tmp_path / "missing.json").as_uri()
    monkeypatch.setattr(updater, "DEFAULT_MANIFEST_URL", missing)
    monkeypatch.setattr(updater, "MANIFEST_MIRRORS", [manifest.as_uri()])
    monkeypatch.delenv("BTPW_UPDATE_URL", raising=False)
    info = updater.check_for_update(missing, current_version="1.0.0")
    assert info is not None
    assert info.version == "2.0.0"


# ---------------------------------------------------------------- 安装形态与分流


class _RangeHandler(http.server.BaseHTTPRequestHandler):
    payload = b""
    support_range = True
    requested_ranges = []

    def do_GET(self):  # noqa: N802
        type(self).requested_ranges.append(self.headers.get("Range", ""))
        if not self.support_range:
            body = self.payload
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        rng = self.headers.get("Range")
        if rng:
            start = int(rng.split("=")[1].split("-")[0])
            body = self.payload[start:]
            self.send_response(206)
            self.send_header(
                "Content-Range",
                f"bytes {start}-{len(self.payload) - 1}/{len(self.payload)}",
            )
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            body = self.payload
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    def log_message(self, *args):  # noqa: A002
        pass


@pytest.fixture
def range_server():
    _RangeHandler.payload = os.urandom(200 * 1024)
    _RangeHandler.support_range = True
    _RangeHandler.requested_ranges = []
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _RangeHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_port}/file.bin"
    try:
        yield url
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


@pytest.mark.unit
def test_download_file_resumes_from_partial(tmp_path, range_server):
    url = range_server
    payload = _RangeHandler.payload
    dest = tmp_path / "app.bin"
    tmp = dest.with_name(dest.name + ".download")
    tmp.write_bytes(payload[:1000])  # 模拟已有部分下载
    assert updater.download_file(url, dest) == dest
    assert dest.read_bytes() == payload
    assert _RangeHandler.requested_ranges[-1] == "bytes=1000-"


@pytest.mark.unit
def test_download_file_restarts_when_server_no_range(tmp_path, range_server):
    url = range_server
    payload = _RangeHandler.payload
    _RangeHandler.support_range = False
    dest = tmp_path / "app.bin"
    tmp = dest.with_name(dest.name + ".download")
    tmp.write_bytes(b"garbage-partial")
    assert updater.download_file(url, dest) == dest
    assert dest.read_bytes() == payload


@pytest.mark.unit
def test_download_file_resume_progress_starts_at_offset(tmp_path, range_server):
    url = range_server
    payload = _RangeHandler.payload
    dest = tmp_path / "app.bin"
    tmp = dest.with_name(dest.name + ".download")
    tmp.write_bytes(payload[:1000])
    progress = []
    updater.download_file(url, dest, progress_cb=lambda r, t: progress.append((r, t)))
    # 进度从已有偏移之后开始累计，最终等于完整大小
    assert progress[0][0] > 1000
    assert progress[-1][0] == len(payload)


@pytest.mark.unit
def test_download_update_keeps_partial_for_resume(tmp_path, monkeypatch):
    good = tmp_path / "good.bin"
    good.write_bytes(b"x" * 100)
    dest = tmp_path / "out" / "app.bin"
    tmp = dest.with_name(dest.name + ".download")

    def fake_download(url, dest, progress_cb=None):
        tmp.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_bytes(b"partial")
        raise ConnectionError("broken")

    monkeypatch.setattr(updater, "download_file", fake_download)
    with pytest.raises(Exception):
        updater.download_update([good.as_uri()], dest)
    assert tmp.exists()  # 部分下载保留，供续传
    assert not dest.exists()


@pytest.mark.unit
def test_fetch_update_info_parses_installer_sha256(tmp_path, signing):
    private_key, write_signed = signing
    manifest = write_signed(
        tmp_path / "update.json",
        {"version": "2.0.0", "installer_sha256": "abc123"},
        private_key,
    )
    info = updater.fetch_update_info(manifest.as_uri())
    assert info.installer_sha256 == "abc123"
    assert info.sha256 == ""


@pytest.mark.unit
def test_is_onedir_install(tmp_path):
    onedir_exe = tmp_path / "app" / "批图王.exe"
    onedir_exe.parent.mkdir(parents=True)
    (onedir_exe.parent / "_internal").mkdir()
    assert updater.is_onedir_install(onedir_exe) is True
    assert updater.is_onedir_install(tmp_path / "portable.exe") is False


@pytest.mark.unit
def test_update_download_target_installer(tmp_path, monkeypatch):
    info = updater.UpdateInfo(
        version="2.0.0",
        download_url="https://example.com/a.exe",
        installer_url="https://example.com/setup.exe",
        sha256="aa",
        installer_sha256="bb",
    )
    exe = tmp_path / "批图王.exe"
    (tmp_path / "_internal").mkdir()
    (tmp_path / "updater_tool.exe").write_bytes(b"MZ")
    monkeypatch.setattr(updater, "exe_path", lambda: exe)
    target = updater.update_download_target(info)
    assert target.kind == "installer"
    assert target.url == info.installer_url
    assert target.sha256 == "bb"
    assert target.dest.name == "批图王-Setup_new.exe"


@pytest.mark.unit
def test_update_download_target_portable(tmp_path, monkeypatch):
    info = updater.UpdateInfo(
        version="2.0.0",
        download_url="https://example.com/a.exe",
        installer_url="https://example.com/setup.exe",
        sha256="aa",
    )
    exe = tmp_path / "批图王.exe"
    monkeypatch.setattr(updater, "exe_path", lambda: exe)  # 无 _internal → 便携版
    target = updater.update_download_target(info)
    assert target.kind == "portable"
    assert target.url == info.download_url
    assert target.sha256 == "aa"
    assert target.dest.name == "批图王_new.exe"


@pytest.mark.unit
def test_find_local_update_returns_newer(tmp_path, monkeypatch):
    local = tmp_path / "批图王_new.exe"
    local.write_bytes(b"MZ")
    monkeypatch.setattr(updater, "new_exe_path", lambda: local)
    monkeypatch.setattr(updater, "get_current_version", lambda: "1.0.0")
    monkeypatch.setattr(updater, "read_exe_version", lambda path: "1.2.0")
    assert updater.find_local_update() == local


@pytest.mark.unit
def test_find_local_update_ignores_older(tmp_path, monkeypatch):
    local = tmp_path / "批图王_new.exe"
    local.write_bytes(b"MZ")
    monkeypatch.setattr(updater, "new_exe_path", lambda: local)
    monkeypatch.setattr(updater, "get_current_version", lambda: "2.0.0")
    monkeypatch.setattr(updater, "read_exe_version", lambda path: "1.2.0")
    assert updater.find_local_update() is None


@pytest.mark.unit
def test_spawn_installer_update_command(monkeypatch, tmp_path):
    tool = tmp_path / "updater_tool.exe"
    tool.write_bytes(b"MZ")
    setup = tmp_path / "setup_new.exe"
    setup.write_bytes(b"MZ")
    monkeypatch.setattr(updater, "updater_tool_path", lambda: tool)
    spawns = []

    def fake_popen(cmd, **kwargs):
        spawns.append(cmd)
        return None

    monkeypatch.setattr(updater.subprocess, "Popen", fake_popen)
    assert updater.spawn_installer_update(setup, install_dir=r"C:\Apps", wait_pid=42) is True
    assert spawns[0][0] == str(tool)
    assert "--apply-installer" in spawns[0]
    assert str(setup) in spawns[0]
    assert "--install-dir" in spawns[0]
    assert r"C:\Apps" in spawns[0]


# ---------------------------------------------------------------- ViewModel 分流


@pytest.mark.unit
def test_launch_installer_update_uses_tool(tmp_path, monkeypatch):
    from app.qml.viewmodels.update_view_model import UpdateViewModel

    setup = tmp_path / "setup_new.exe"
    setup.write_bytes(b"MZ")
    target = updater.DownloadTarget(kind="installer", url="", sha256="", dest=setup)
    calls = []
    monkeypatch.setattr(
        updater,
        "installed_dir",
        lambda: r"C:\Apps\批图王",
    )
    monkeypatch.setattr(
        updater,
        "spawn_installer_update",
        lambda setup_exe, install_dir="", wait_pid=0, relaunch=True: calls.append(
            (str(setup_exe), install_dir, wait_pid)
        )
        or True,
    )
    vm = UpdateViewModel()
    vm._target = target
    restarts = []
    vm.restartRequested.connect(lambda: restarts.append(True))
    assert vm._launch_apply_update() is True
    assert calls and calls[0][0] == str(setup)
    assert calls[0][1] == r"C:\Apps\批图王"
    assert restarts == [True]


@pytest.mark.unit
def test_install_local_update_spawns_apply(tmp_path, monkeypatch):
    from app.qml.viewmodels.update_view_model import UpdateViewModel

    local = tmp_path / "批图王_new.exe"
    local.write_bytes(b"MZ")
    calls = []
    monkeypatch.setattr(
        updater,
        "spawn_apply_update",
        lambda wait_pid, new_exe, current_exe=None: calls.append(str(new_exe)) or True,
    )
    vm = UpdateViewModel()
    vm._local_update_path = local
    vm.prepareLocalInstall()
    assert vm.installDownloadedUpdate() is True
    assert calls == [str(local)]


# ---------------------------------------------------------------- build.py 清单


@pytest.mark.unit
def test_build_manifest_includes_installer_sha256(tmp_path, monkeypatch):
    import build as build_module

    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "批图王.exe").write_bytes(b"portable")
    (dist / "批图王-Setup.exe").write_bytes(b"setup")
    monkeypatch.setattr(build_module, "REPO_ROOT", tmp_path)
    manifest = build_module.write_update_manifest("9.9.9")
    payload = json.loads(manifest.read_text(encoding="utf-8"))
    assert payload["version"] == "9.9.9"
    assert payload["sha256"] == build_module._sha256_hex(dist / "批图王.exe")
    assert payload["installer_sha256"] == build_module._sha256_hex(
        dist / "批图王-Setup.exe"
    )


# ---------------------------------------------------------------- 自升级结果标记


@pytest.mark.unit
def test_record_update_result_writes_and_clears(tmp_path):
    marker = tmp_path / updater.UPDATE_RESULT_NAME
    updater.record_update_result(False, 3, "主进程未退出", directory=tmp_path)
    payload = json.loads(marker.read_text(encoding="utf-8"))
    assert payload["ok"] is False
    assert payload["code"] == 3
    assert "主进程未退出" in payload["message"]
    assert payload["time"]

    updater.record_update_result(True, 0, "", directory=tmp_path)
    assert not marker.exists()


@pytest.mark.unit
def test_record_update_result_never_breaks_on_unwritable_dir(tmp_path):
    """写标记失败必须被吞掉，绝不能影响更新主流程。"""
    blocked = tmp_path / "missing" / "nested"
    updater.record_update_result(False, 4, "安装失败", directory=blocked)
    updater.record_update_result(True, 0, "", directory=blocked)


@pytest.mark.unit
def test_apply_update_records_timeout_and_clears_on_success(tmp_path, monkeypatch):
    current = tmp_path / "批图王.exe"
    new = tmp_path / "批图王_new.exe"
    marker = tmp_path / updater.UPDATE_RESULT_NAME
    current.write_bytes(b"old")
    new.write_bytes(b"new")
    monkeypatch.setattr(updater, "is_frozen", lambda: True)
    monkeypatch.setattr(updater, "wait_for_process", lambda *a, **k: False)

    assert (
        updater.apply_update(new, current_exe=current, wait_pid=1234, relaunch=False)
        == 4
    )
    payload = json.loads(marker.read_text(encoding="utf-8"))
    assert payload["code"] == 4
    assert "1234" in payload["message"]

    # 成功替换后标记必须清掉，避免下次启动误报上一次的失败
    new.write_bytes(b"new")
    monkeypatch.setattr(updater, "wait_for_process", lambda *a, **k: True)
    assert (
        updater.apply_update(new, current_exe=current, wait_pid=0, relaunch=False) == 0
    )
    assert current.read_bytes() == b"new"
    assert not marker.exists()


@pytest.mark.unit
def test_consume_update_result_reports_failure(tmp_path, monkeypatch):
    from app.qml.viewmodels.update_view_model import UpdateViewModel

    marker = tmp_path / updater.UPDATE_RESULT_NAME
    marker.write_text(
        json.dumps({"ok": False, "code": 3, "message": "主进程 42272 未退出", "time": "x"}),
        encoding="utf-8",
    )
    monkeypatch.setattr(updater, "update_result_path", lambda: marker)
    vm = UpdateViewModel()
    finished = []
    vm.updateFinished.connect(lambda ok, message: finished.append((ok, message)))

    vm.consumeUpdateResult()

    assert not marker.exists(), "标记必须被消费掉，不能反复弹"
    assert finished and finished[-1][0] is False
    assert "42272" in finished[-1][1]
    assert "42272" in vm.errorMessage
    vm.consumeUpdateResult()
    assert len(finished) == 1, "标记已删，第二次消费不应重复提示"


@pytest.mark.unit
def test_consume_update_result_ignores_success_marker(tmp_path, monkeypatch):
    from app.qml.viewmodels.update_view_model import UpdateViewModel

    marker = tmp_path / updater.UPDATE_RESULT_NAME
    marker.write_text(json.dumps({"ok": True, "code": 0}), encoding="utf-8")
    monkeypatch.setattr(updater, "update_result_path", lambda: marker)
    vm = UpdateViewModel()
    finished = []
    vm.updateFinished.connect(lambda ok, message: finished.append((ok, message)))

    vm.consumeUpdateResult()
    assert finished == []
    assert not marker.exists()


def test_write_manifest_keeps_signed_file_when_no_key(tmp_path, no_signing_key):
    """没私钥时不能把已签名的清单覆盖成未签名版本。

    2026-11-13 踩过的坑：本地 `python build.py` 没有私钥，原实现无条件重写
    `update/update.json`，把仓库里那份已签名清单洗成了未签名版本 ——
    `test_committed_update_manifest_has_valid_signature` 立刻红掉；
    万一提交，全体已升级客户端会因为验签失败而**静默收不到更新**。

    现在要求：目标文件已带签名 + 本次没签上 → 保留原文件。
    """
    import json

    import build as build_mod

    manifest = tmp_path / "update" / "update.json"
    manifest.parent.mkdir(parents=True)
    signed = {
        "version": "1.0.0",
        "download_url": "https://example.invalid/a.exe",
        "signature": "AAAA",
        "signature_algorithm": "ed25519",
    }
    manifest.write_text(json.dumps(signed), encoding="utf-8")

    build_mod.REPO_ROOT = tmp_path  # 让清单写到 tmp，不动真实仓库

    build_mod.write_update_manifest("2.0.0")

    kept = json.loads(manifest.read_text(encoding="utf-8"))
    assert kept["version"] == "1.0.0", "已签名清单被未签名内容覆盖了"
    assert kept["signature"] == "AAAA"


def test_release_gate_blocks_build_without_key(monkeypatch, no_signing_key):
    """没有私钥、也没声明本地自用包时，打包必须中止。

    2026-11-13 加的发布门禁。守的是这条链：没私钥 → 清单没签名 →
    客户端验签失败 → **静默认为「已是最新版本」**。
    用户永远收不到更新，发版的人却以为发出去了。

    前提由 `no_signing_key` fixture 构造（包括屏蔽 home 密钥目录）。
    """
    import build as build_mod

    monkeypatch.delenv("BTPW_SKIP_UPDATE_MANIFEST", raising=False)

    with pytest.raises(SystemExit) as exc:
        build_mod._check_release_signing_key()
    assert exc.value.code == 1


def test_release_gate_allows_local_build(monkeypatch):
    """声明了本地自用包就该放行（不动线上清单）。"""
    import build as build_mod

    monkeypatch.setenv("BTPW_SKIP_UPDATE_MANIFEST", "1")
    monkeypatch.setenv("BTPW_SIGNING_KEY", "/nonexistent/no_such_key.txt")
    build_mod._check_release_signing_key()  # 不抛就算过


def test_release_gate_allows_signed_build(monkeypatch):
    """有配对私钥就放行。

    注意：现在门禁会校验「私钥 ↔ 内置公钥」是否配对，
    所以不能随便造一个 dummy 文件 —— 必须用本机那把真钥匙。
    """
    import build as build_mod

    real_key = build_mod._find_signing_key()
    if real_key is None:
        pytest.skip("本机没有签名私钥")

    monkeypatch.delenv("BTPW_SKIP_UPDATE_MANIFEST", raising=False)
    monkeypatch.setenv("BTPW_SIGNING_KEY", str(real_key))
    build_mod._check_release_signing_key()  # 不抛就算过


# ==================== 私钥定位与配对校验 ====================
#
# 2026-11-13：上一轮误判「本机没有私钥」，实际一直在
# `~/批图王签名密钥/update_private_key.txt`。原因是 build.py 的查找
# 只覆盖「当前目录 + 仓库根」，没查用户目录下的固定密钥目录。


def test_find_signing_key_covers_home_key_dir(monkeypatch, tmp_path):
    """必须能找到 `~/批图王签名密钥/update_private_key.txt`。

    私钥不进仓库（.gitignore 屏蔽，正确），但发版人一直放在这个
    项目外目录里。只查项目根 = 每次都「找不到私钥」，只能靠记性
    手动设 BTPW_SIGNING_KEY，迟早漏。
    """
    import build as build_mod

    fake_home = tmp_path / "home"
    key_dir = fake_home / "批图王签名密钥"
    key_dir.mkdir(parents=True)
    (key_dir / "update_private_key.txt").write_text("dummy", encoding="utf-8")

    monkeypatch.setattr(build_mod.Path, "home", staticmethod(lambda: fake_home))
    # 排除环境变量与当前目录的干扰
    monkeypatch.delenv("BTPW_SIGNING_KEY", raising=False)
    monkeypatch.setattr(build_mod, "REPO_ROOT", tmp_path / "no_repo")
    monkeypatch.chdir(tmp_path)

    found = build_mod._find_signing_key()
    assert found is not None, "没找到 home 密钥目录里的私钥"
    assert found == key_dir / "update_private_key.txt"


def test_env_var_takes_priority_over_home(monkeypatch, tmp_path):
    """`BTPW_SIGNING_KEY` 优先于默认目录（便于 CI / 多把钥匙切换）。"""
    import build as build_mod

    explicit = tmp_path / "explicit_key.txt"
    explicit.write_text("dummy", encoding="utf-8")
    monkeypatch.setenv("BTPW_SIGNING_KEY", str(explicit))

    assert build_mod._find_signing_key() == explicit


def test_private_key_mismatch_is_rejected(monkeypatch, tmp_path):
    """私钥与内置公钥不配对时必须拒绝签名。

    用错私钥签出来的清单**语法完全合法**，客户端却验签失败，
    然后静默认为「已是最新版本」—— 用户永远收不到更新且没有报错。
    这是最难排查的一类故障，必须在签名前拦下。
    """
    import base64

    import build as build_mod
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    fresh = Ed25519PrivateKey.generate()
    raw = fresh.private_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PrivateFormat.Raw,
        encryption_algorithm=serialization.NoEncryption(),
    )
    key = tmp_path / "update_private_key.txt"
    key.write_text(base64.b64encode(raw).decode(), encoding="utf-8")

    assert not build_mod._private_key_matches_public_key(key), "新生成的私钥不该匹配内置公钥"

    # 配对校验属于「发布策略」，由门禁把关（签名函数本身只管机械地签）
    monkeypatch.setenv("BTPW_SIGNING_KEY", str(key))
    monkeypatch.delenv("BTPW_SKIP_UPDATE_MANIFEST", raising=False)
    with pytest.raises(SystemExit) as exc:
        build_mod._check_release_signing_key()
    assert exc.value.code == 1, "用不配对的私钥必须被门禁拦住"


def test_real_key_signs_and_verifies():
    """若本机存在配对私钥，签出来的清单必须能被内置公钥验签通过。"""
    import build as build_mod
    from app.utils.updater_signature import verify_manifest

    key = build_mod._find_signing_key()
    if key is None:
        pytest.skip("本机没有签名私钥")

    payload = {
        "version": "1.4.2",
        "download_url": "https://example.invalid/a.exe",
        "installer_url": "https://example.invalid/s.exe",
        "published_at": "2026-11-13",
    }
    signed = build_mod._sign_manifest_payload(dict(payload))
    assert "signature" in signed, f"用 {key} 没能签出清单"
    verify_manifest(signed)  # 不抛就算通过


def test_release_state_is_visible_in_normal_mode():
    """发版关键状态（签名 / 发布门禁 / 更新清单）必须能打印出来。

    背景：`safe_print` 只放行「错误 / 失败」等关键词，其余静默 ——
    这对高频渲染路径是对的，但导致「签名成功」一声不吭，「签名失败」
    反而看得见，正好反了。发版的人无法确认清单到底签上没有，
    只能事后去翻 json。
    """
    from app.utils.print_utils import _should_print

    # 必须可见
    assert _should_print("发布门禁通过：将用 xxx 签名更新清单")
    assert _should_print("更新清单已签名: abc123...")
    assert _should_print("[发布] 本地自用包模式")

    # 高频渲染噪音仍需抑制
    assert not _should_print("渲染完成 100 帧")
    assert not _should_print("preview cache hit")
