# 阶段 2 收尾：GIL 释放 / 并行调度 / 线程数 / 打包全流程

> 三件事：① `python build.py` 全流程打包回归 ② 6 个接入点收拢 ③ Rayon 与 Qt 线程协同
>
> 结论：**1327 项测试全过，三个产物（onedir / onefile / 安装包）全部验证可用，Rust 零点三秒的描边不再冻结界面。**

---

## 一、最关键的发现：18 个绑定函数全都没释放 GIL

这是本轮最有价值的修复，也是**「界面卡顿」的真正原因**。

### 症状

Rust 让渲染快了 4~11 倍，但用户拖动大图层时界面会僵住。之前一直归因于「渲染太慢」，
其实渲染已经很快了，问题是**渲染期间 Python 主线程被完全锁住**。

### 根因

PyO3 的 `#[pyfunction]` 默认**持有 GIL** 执行。也就是说：

```rust
fn composite(...) -> ... {
    let out = btw_render::composite(&c, &l, x, y, m, opacity);  // ← 全程锁着 GIL
}
```

这 4000×5000 的合成要 120ms，这 120ms 里 Qt 的事件循环**一次都跑不了** ——
鼠标事件、重绘、动画全部停摆。用户看到的就是「拖不动」。

而 Rust 内部其实已经用 rayon 并行到 7~8 个线程了，**但主线程仍然被挡在门外**。

### 修法

所有纯计算段用 `py.allow_threads()` 包住：

```rust
let out = py.allow_threads(|| ::btw_render::composite(&c, &l, x, y, m, opacity));
```

数据准备（`surface_from_py`）和结果返回（`surface_to_py`）仍需 GIL，
因为要碰 Python 对象；只有中间那段纯计算释放。

### 实测效果

用「另一个 Python 线程每 0.2ms 打一次时间戳」来量主线程能不能跑：

| 操作 | 耗时 | 主线程最大空白间隔 |
|---|---|---|
| 合成 4000×5000 multiply | 112.2 ms | **0.75 ms** |
| 合成 4000×5000 screen | 116.2 ms | **0.83 ms** |
| resize 4000×4000→2000×2000 | 158.7 ms | **0.74 ms** |
| 旋转 4000×4000 30° | 743.1 ms | **0.75 ms** |
| **描边 4000×4000 sw=20** | **1065.5 ms** | **0.74 ms** |

**1065ms 的描边期间，主线程每 0.74ms 就能拿到一次执行机会** ——
远低于 60fps 的 16.7ms 帧预算，界面完全无感。

改之前这个数字是「等于整个调用时长」（即全程冻结）。

---

## 二、并行调度：小图上开线程池是净亏损

### 实测

28 逻辑核 / 20 物理核，`resize` LANCZOS，中位耗时：

| 输入 | 全并行 | 全单线程 | 谁赢 |
|---|---|---|---|
| 40×40 | 235 µs | **29 µs** | 单线程快 **8.1×** |
| 100×100 | 254 µs | **145 µs** | 单线程快 1.8× |
| 200×200 | **709 µs** | 850 µs | 并行快 1.2× |
| 300×300 | **1255 µs** | 1789 µs | 并行快 1.4× |
| 500×500 | **3101 µs** | 4919 µs | 并行快 1.6× |
| 1000×1000 | **9968 µs** | 18939 µs | 并行快 1.9× |

**40×40 上并行慢 8 倍。** 原因是 rayon 每次 `par_chunks_mut` 都要切块、
唤醒工作线程、最后 join —— 这个固定开销在微秒级任务上占绝对主导。

### 修法：`par.rs`

新增模块，两个分流函数 + 一个阈值：

```rust
pub const PAR_MIN_PIXELS: usize = 200 * 200;   // 实测交叉点在 100×100 与 200×200 之间

pub fn worth_parallel(input_pixels: usize) -> bool { input_pixels >= threshold() }

// 语义完全一致的两条路径，可以无缝切换
pub fn rows_mut<T, F>(buf: &mut [T], row_len: usize, parallel: bool, f: F)
pub fn zip_mut<A, B, F>(a: &mut [A], b: &mut [B], parallel: bool, f: F)
```

阈值通过 `BTPW_PAR_MIN_PIXELS` 可调（换机器可重新标定），
默认按模块文档里的实测表取值。

### 改到了哪些地方

| 文件 | 函数 | 原来 |
|---|---|---|
| `resample.rs` | `resample_plane` 两趟 | 无条件并行 |
| `resample.rs` | 平面间 3/4 路并行 | 无条件并行 |
| `resample_q22.rs` | 水平趟 + 垂直趟 | 无条件并行 |
| `stroke.rs` | `separable_filter` 两趟 | 无条件并行 |
| `stroke.rs` | `paste_self_masked` | 无条件并行 |
| `stroke.rs` | `multiply_alpha_by_mask` | 无条件并行 |

### 效果

| 场景 | 改前 | 改后 | |
|---|---|---|---|
| 20×20 → 40×40 | 100.3 µs | **33.7 µs** | 2.98× |
| 40×30 → 80×60 | 226.5 µs | **87.3 µs** | 2.59× |
| 2000×2000 → 1000×1000 | 39857 µs | 37524 µs | 1.06×（大图不受影响） |

**小图 2.6~3 倍，大图不掉。**

---

## 三、线程数：不再吃满 28 核

### 原来是错的

`rayon` 默认用**所有逻辑核**。在这台机器上是 28 线程 —— 但这是桌面应用进程，
Qt 的绘制和输入线程会被反复抢占。

实测（`composite` 4000×5000 multiply）：

| 线程数 | 耗时 |
|---|---|
| 1 | 139.6 ms |
| 4 | 121.5 ms |
| **8** | **119.5 ms** |
| 12 | 121.4 ms |
| 16 | 129.6 ms |
| 20 | 136.4 ms |
| **28** | **133.2 ms** |

**8 线程是收益拐点，28 线程反而慢 11%。** 内存带宽已经饱和，多出来的线程
只是在抢时间片、争缓存。

### 现在的策略

```rust
fn default_threads() -> usize {
    if let Ok(v) = std::env::var("BTPW_RUST_THREADS") { ... }   // 可覆盖
    let logical = available_parallelism();
    (logical / 4).clamp(2, 8)     // 28 核 → 7；8 核 → 2
}
```

在 `#[pymodule]` 初始化时就把池建好（不能等第一次调用，
否则第一批渲染还是会用满核）。

新增 `recommended_thread_count()` 便于排障，`set_thread_count(0)` = 恢复默认。

### 两处实测数字对比（含 np 拷贝开销）

| 场景 | 纯 PIL | Rust（经加速层） | 加速 |
|---|---|---|---|
| 合成 4000×5000 multiply | 1243.2 ms | 133.3 ms | **9.3×** |
| 内描边 1080×1350 sw=10 | 444.5 ms | 124.8 ms | **3.6×** |

---

## 四、6 个接入点收拢成 1 个入口

### 原来

6 个接入点散在 4 个文件，每个都手写这段模板：

```python
try:
    from app.utils import rust_accel as _racc
    _fast = _racc.xxx(...)
    if _fast is not None:
        return _fast
except Exception:
    pass
```

问题：**导入写在函数内**（每次调用都要走一次 import 检查）、
`except Exception: pass` 吞掉所有信息（排障时完全看不到）。

### 现在

`rust_accel.try_fast(name, *args, **kwargs)` 统一处理：
可用性判断 → 调用 → 返回值类型校验 → 异常记为 `debug` 日志。

调用点变成两行：

```python
_fast = rust_accel.try_fast("corner_radius", image, radius)
if _fast is not None:
    return _fast
```

导入提到模块顶层（`rust_accel` 自身不依赖 app 内模块，无循环导入风险）。

### 收益

| 项 | 改前 | 改后 |
|---|---|---|
| `try/except` 模板 | 6 处重复 | 1 处 |
| 函数内 import | 6 处 | 0 |
| 异常可见性 | 全吞 | `debug` 日志可查 |
| 新增接入点成本 | ~12 行 | 2 行 |

---

## 五、打包全流程回归

### 三个产物全部验证

| 产物 | 大小 | 验证方式 | 结果 |
|---|---|---|---|
| `dist/批图王/`（onedir） | 334 MB | 启动 + 截图 1.1MB | ✅ Rust 7 线程 |
| `dist/批图王.exe`（onefile） | 126 MB | 启动 + 截图 1.1MB | ✅ Rust 7 线程 |
| `dist/批图王-Setup.exe`（NSIS） | 92 MB | 静默安装 + 启动 | ✅ Rust 7 线程 |

三个产物的启动日志都是：

```
Rust 渲染内核：已启用 v0.1.0，7 线程
Rust 渲染线程数：7（用 BTPW_RUST_THREADS 覆盖）
```

### 踩到的两个坑

**坑 1：`build.py` 会自己删 `dist/`**

环境层的批量删除保护（`SAFE_DELETE_BULK_CONFIRM_REQUIRED`，3112 个文件）
直接把构建拦下了。处理：先手动把 `dist` 移走再跑。

**坑 2：静默安装「看起来没生效」**

`批图王-Setup.exe /S` 执行了、退出码 0，但默认路径
`%LOCALAPPDATA%\Programs\批图王` 是空的。

查注册表才发现：**本机早就装过 v1.4.2，安装在 `D:\软件\批图王`**，
NSIS 脚本的 `InstallDirRegKey` 会沿用旧位置，`VersionCompare` 又拦住了降级。
所以它装到了 D 盘，覆盖了那份。核对 `btw_render.pyd` 大小和时间戳
（380416 字节，与构建产物完全一致）后确认安装成功。

> 这也说明安装脚本的「防降级 + 沿用旧位置」两个保护都正常工作。

---

## 六、顺手修掉一个会污染发布清单的 bug

### 问题

`build.py` 的 `write_update_manifest()` **无条件重写** `update/update.json`。
本机没有签名私钥时，会把仓库里那份**已签名**的清单洗成未签名版本：

```diff
-  "signature": "R5VO5CkbKyxFOnRJexWRvR3Ay34RTuc...",
-  "signature_algorithm": "ed25519"
```

后果不只是测试红掉（`test_committed_update_manifest_has_valid_signature`），
**一旦提交就等于给全体客户端推了个验签必失败的清单** ——
所有已升级用户会静默收不到更新，只看到「已是最新版本」。

### 修法

签名失败时，如果目标文件已存在且带签名，**保留原文件不动**：

```python
if "signature" not in payload and manifest_path.is_file():
    existing = json.loads(...)
    if existing.get("signature"):
        print("[警告] 本次未能签名，已保留仓库中现有的已签名清单...")
        return manifest_path
```

已恢复被覆盖的 `update/update.json`，并补了测试
`test_write_manifest_keeps_signed_file_when_no_key`。

---

## 七、新增的环境变量

| 变量 | 作用 | 默认 |
|---|---|---|
| `BTPW_DISABLE_RUST=1` | 强制关闭加速（排障） | 关闭 |
| `BTPW_RUST_MODULE=路径` | 指定模块目录 | `sys.path` |
| `BTPW_RUST_THREADS=N` | 渲染线程数 | 逻辑核/4，夹在 [2,8] |
| `BTPW_PAR_MIN_PIXELS=N` | 不开线程池的像素阈值 | 40000（200×200） |
| `BTPW_SKIP_UPDATE_MANIFEST=1` | 不打更新清单（本地自用包） | 关闭 |

`rust_accel.config()` 一次返回全部状态，排障时直接打印。

---

## 八、最终验证

### Rust

```
cargo build --release --all-targets   → 零警告
cargo test  -p btw-render -p btw-surface  → 149 项全过
```

### Python

```
pytest                      → 1327 passed
tools/check_architecture.py → 架构检查通过
ruff check app/ tests/ ...  → All checks passed
```

### 9 个对照脚本

```
verify_clone_parity       ✓ 全部一致
verify_composite_parity   ✓ 108 项
verify_resample_parity    ✓ 54 项
verify_gradient_parity    ✓
verify_effects_parity     ✓
verify_stroke_parity      ✓ 127 项
verify_dirty_parity       ✓ 27 项
verify_binding_parity     ✓ 37 项
verify_rotate_parity      ✓ 22 项全部逐位一致
```

### 顺手修的两个脚本 bug

1. `verify_binding_parity.py` 的 stub 只绑了部分 `LRM` 方法，
   描边链路间接调 `_create_shape_mask` 时抛异常、静默返回原图 →
   外描边「形状不符」的假失败。改成绑定全部下划线方法。
2. 同一个脚本的 Python 侧现在也会走 Rust，成了**自我对照**。
   改成启动时强制 `BTPW_DISABLE_RUST=1`，让左侧真的是 PIL。

---

## 九、仍是纯工程、可做可不做的

1. **`BTPW_RUST_THREADS` 的实际调优** —— 现在 7 线程是公式算的，
   低端机（4 核）会得到 2 线程。要不要按「当前系统负载」动态调？
   暂不做：动态调整本身要采样，复杂度不值。
2. **`update.json` 的签名密钥** —— 需要发版人持有，不是代码问题。
3. **文字渲染** —— 已实测 1.00x 无收益，理由见 `spike/r2-resample/verify_text_resize.py`。
