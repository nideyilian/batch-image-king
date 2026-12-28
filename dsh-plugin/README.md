# 批图王 · 批量出图桥接（dsh-plugin-batch-image-king）

把 Windows 桌面端 [批图王](https://github.com/nideyilian/batch-image-king) v1.5.0 接入 DeepSeek Harness：
让模型可以直接查询安装状态、启动主程序、打开 `.cmp` 模板，或执行无头批量导出。

## 为什么是桥接插件

批图王是 Python + PySide6 + QtQuick 桌面程序，包含 rembg/U2Net 抠图模型、Pillow/OpenCV 渲染管线，
无法在 DeepSeek Harness（Node.js 进程）内用纯 JS 复刻。因此本插件采用**本机进程桥接**：
DSH 负责对话与调度，批图王负责真正的图像合成与导出。

## 注册的工具

| 工具 | 作用 |
| --- | --- |
| `batch_image_king_status` | 查询本机 exe 路径、版本、SHA-256 与下载地址 |
| `batch_image_king_install` | 从 GitHub Release v1.5.0 下载 `batch-image-king.exe`，校验 SHA-256 后装到 `%LOCALAPPDATA%\dsh-batch-image-king\` |
| `batch_image_king_launch` | 启动 GUI；传 `file`（`.cmp` 绝对路径）可直接打开模板 |
| `batch_image_king_batch_export` | 调用 `批图王.exe --export-worker <request.json>` 执行无头批量导出 |

也注册了对应的命令：`batch-image-king:status` / `:install` / `:launch` / `:export`。

## 使用前提

- Windows 10/11（批图王目前仅支持 Windows）。
- 本机已安装批图王 exe，或允许插件从 GitHub Release 下载（约 394 MB，含 168 MB U2Net 抠图模型）。
- 也可通过环境变量 `BATCH_IMAGE_KING_EXE` 指定已有 exe 路径。

## 导出请求 JSON 示例

```json
{
  "document_snapshot": "C:/path/to/template.cmp",
  "directory": "C:/path/to/output",
  "count": 100,
  "manifest_path": "C:/path/to/manifest.json"
}
```

把这些字段直接传给 `batch_image_king_batch_export`，插件会生成临时请求文件并调用 `--export-worker`；
或自行准备好 `requestPath` 传入。执行结果包含 `exitCode`、`stdout`、`stderr`。

## 安全边界

- 所有子进程通过 `spawn(args[], { shell: false })` 启动，不经过 shell。
- 接受的文件路径必须是绝对路径。
- 下载源写死为 `https://github.com/nideyilian/batch-image-king/releases/download/v1.5.0/batch-image-king.exe`，
  下载完成后按 `a04758220a11e90ded5cb06b9f732694ffd5c6213846847941c9bdf43e3a5855` 校验 SHA-256，
  校验失败立即删除临时文件，不覆盖已有安装。

## 版本

对应批图王 `1.5.0`。源码与打包说明见 <https://github.com/nideyilian/batch-image-king>。
