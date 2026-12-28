# 阶段 1 交付：`.cmp` 数据模型与受限 pickle 解析器

> **代码位置**：`rust/crates/btpw-doc/`
> **状态**：已完成，59 个测试全通过
> **日期**：2026-11-12

---

## 一、这一阶段解决了什么

阶段 0 的四项验证证明了「技术可行」。阶段 1 的第一件事是**让 Rust 侧能读懂现有文件**——这是所有后续工作的地基。

现在这件事做完了，而且比预期好：

| 指标 | 结果 |
|---|---|
| 与 Python 侧输出的差异 | **0**（raw 模式逐字保真 / model 模式无损） |
| 纯 pickle 解析 | **55.5 µs/文件** |
| 完整加载（含模型映射） | **121.8 µs/文件** |
| 解析吞吐 | **70–136 MB/s** |
| 对抗样本拦截 | **14/14 全部拒绝** |
| 测试数量 | **59 个，全通过** |

**完整加载一个 `.cmp` 只要 0.12 毫秒。** 打开项目时这个环节完全不可感知。

---

## 二、代码结构

```
rust/
├── Cargo.toml                          workspace
├── crates/btpw-doc/
│   ├── src/
│   │   ├── lib.rs                      入口 load_document / load_raw_json
│   │   ├── pickle/mod.rs               受限 pickle 解析器
│   │   ├── model/mod.rs                数据模型 + Maybe/ShapeType/Rgba
│   │   └── bin/cmp2json.rs             转换工具
│   └── tests/
│       ├── pickle_tests.rs             31 个解析器测试（含安全性）
│       ├── fixture_tests.rs            16 个真实文件端到端测试
│       └── bench.rs                    性能基准
└── tools/compare_sides.py              与 Python 侧的对照工具
```

### 分三层，职责清晰

**1. `pickle`** —— 只做「字节 → `Value`」。不支持完整 pickle 协议，只支持 `.cmp` 实际用到的 **26 个 opcode**。类引用走极窄白名单。

**2. `model`** —— 只做「`Value` → `Document`」。忠实于文件的扁平结构，未知字段原样保留。

**3. `cmp2json`** —— 命令行工具。两个模式：`--raw`（只解析不校验，用于探查）和默认模式（模型校验）。

---

## 三、最关键的一个设计决定：`Maybe<T>` 三态

这是我在实现过程中**先做错、后修正**的地方，值得单独写。

### 错在哪

第一版我用 `Option<T>` 接所有可空字段，结果模型模式比对出 **1336 处差异**，全是「只在 Rust 有」。原因是 `#[serde(default)]` 给所有未出现的字段补了默认值。

我改成 `skip_serializing_if = "Option::is_none"`，差异降到 22 处。剩下的全是同一个字段：

```
layers[0].bind_group: Rust 丢失了 Python 里存在的键 = null
```

**`bind_group` 在文件里存在且为 `null`，而 `font_family` 在图片图层上根本不存在。** `Option<T>` 把两者压成同一个 `None`，无法区分。

### 为什么这不是吹毛求疵

如果两者混同，会有两个真实后果：

1. **「打开-保存」一轮就改动了文件**。原本 `bind_group: null` 的键会被删掉。用户看不出来，但文件已经变了。
2. **无法判断「这个字段是用户没设」还是「用户设成了空」**。对 `bind_group` 来说，`null` 表示「明确不绑定」，字段缺失表示「这个版本的格式没这个概念」——语义完全不同。

### 解决方案

```rust
pub enum Maybe<T> {
    Absent,      // 键在文件中不存在
    Null,        // 键存在，值为 null
    Value(T),    // 键存在且有值
}
```

配合 `skip_serializing_if = "maybe_is_absent"`：`Absent` 不序列化（键不出现），`Null` 输出 `null`。

改完后 **model 模式差异归零**。

---

## 四、`shape_type` 也踩了一个坑

Python 侧的表示是一个带标记的三元组：

```json
{"__enum__": "ShapeType", "name": "RECTANGLE", "value": "rectangle"}
```

我第一版只输出 `"rectangle"`，看起来更干净，但**丢了 `name`**。

为什么 `name` 不能丢：Python 侧写回时用 `getattr(ShapeType, "RECTANGLE")` 重建枚举实例。只存 value 的话，写回只能得到裸字符串，类型就退化了。

现在的实现保留完整三元组，同时兼容裸字符串输入（`#[serde(untagged)]`），遇到未来新增形状值也不会解析失败。

---

## 五、安全性：白名单比 Python 侧更严

### 设计

Python 侧的 `RestrictedUnpickler` 放行**整个 `app.*` 命名空间**。Rust 侧只放行一项：

```rust
const ALLOWED_CLASSES: &[(&str, &str)] = &[
    ("app.models.layer_properties", "ShapeType"),
];
```

理由是实测：**9 个样本里唯一出现的自定义类就是 `ShapeType`**（通过 `pickletools` 逐字节扫描确认，共 11 次 `REDUCE` 调用全部指向它）。

范围更窄，安全边界更紧。将来若要支持新的自定义类，必须显式加一行并补测试。

### `REDUCE` 只接受一种形态

```rust
// 只接受：白名单类 + TUPLE1(字符串)
// 即 ShapeType('rectangle') 这一种
```

任何其他形态直接报错，不做兜底。这堵住了「用任意可调用对象做 REDUCE」这条经典利用路径。

### 实测拦截结果

| 载荷 | 结果 |
|---|---|
| `os.system("echo pwned")` | 拒绝 ✓ |
| `builtins.eval("1+1")` | 拒绝 ✓ |
| `builtins.__import__("os")` | 拒绝 ✓ |
| `builtins.open("calc.exe")` | 拒绝 ✓ |
| `builtins.getattr` | 拒绝 ✓ |
| `subprocess.Popen(["calc"])` | 拒绝 ✓ |
| `app.models.text_layer.TextLayer` | 拒绝 ✓（Python 侧会放行，这里更严） |
| `REDUCE` 参数个数错误 | 拒绝 ✓ |
| `REDUCE` 参数类型错误 | 拒绝 ✓ |
| `REDUCE` callable 非类引用 | 拒绝 ✓ |
| 超大 list（20 万元素） | 拒绝 ✓ |
| 深度嵌套（500 层） | 拒绝 ✓ |
| 截断文件 | 拒绝 ✓ |
| 随机字节 | 拒绝 ✓ |
| 空文件 | 拒绝 ✓ |
| 缺必需字段 | 拒绝 ✓ |

**全部拒绝，无 panic。**

另外做了一个真实文件的篡改测试：把 `shaped.cmp` 里的模块名 `app.models.layer_properties` 改成 `osp.models.layer_properties`（等长替换，不破坏长度前缀），解析器正确拒绝并指出被拒的类名。这证明白名单在**真实文件结构**上生效，而不只是在构造用例里。

---

## 六、过程中发现的三个真实格式问题

这三个都不在我原先的预期里，是实测暴露出来的。

### 1. ~~组关系不是树，是扁平列表~~ 【本条已作废，见更正】

> ## ⚠️ 更正（2026-11-12）：这一节的结论是**错的**
>
> 组**确实是嵌套树**。我当时的判断基于自己造的样本，而样本本身有 bug
> （建组时没调 `set_parent_group_id()`，所以 `children` 全空）。
>
> **我把自己的样本缺陷当成了格式真相，还下了「需要真实文件才能定案」的结论。**
> 实际上读 `app/utils/layer_tree.py` 就能确认。
>
> 正确结论见 `docs/阶段1-组结构与预设格式.md`：
> - 文件里 `group.children` 是**递归嵌套树**
> - `parent_group_id` 是 Python **运行时字段，不写入文件**
> - 子图层**没有** `group_id`，`group_id` 只在组上
> - 顺带发现并修复了一个真实 bug：**嵌套组保存时会丢失层级**
>
> 下面的原文保留，作为判断失误的记录。

我原本以为 `group.children` 会包含子图层。实测：

```
layers[0] type=group  name=组合      layer_id=None       group_id=183e4754-...
layers[1] type=image  name=组内图层1  layer_id=940d2eb8... group_id=None
layers[2] type=image  name=组内图层2  layer_id=90bfb414... group_id=None
layers[3] type=image  name=组内图层3  layer_id=0977f171... group_id=None
```

**（当时观察到）`children` 恒为空数组。** 而且：

- `group` 图层**自己带 `group_id`**（指向它所属的组）
- 子图层的 `group_id` 是 `None`

**（当时的错误推论）** Rust 侧不能靠 `group.children` 或 `layer.group_id` 找组成员。

**（当时的错误结论）** 需要一份真实用户文件来判定，这是目前最大的未知项。

### 2. `shape_type` 传字符串会被静默忽略

我造样本时写 `layer.shape_type = "trapezoid"`，结果存出来还是 `RECTANGLE`。**不报错，不警告。** 必须传枚举值。

这个坑对 Rust 侧的含义：写回时如果传错类型，Python 侧会静默用默认值。所以 Rust → Python 的写回路径必须严格校验。

### 3. `trapezoid_top_width` 是像素值不是比例

Python 里我设 0.6，存出来是 100（默认值）。查下来是 int 字段，0.6 被拒后保留默认。

Rust 模型老老实实用 `i64`。

---

## 七、验证手段：与 Python 侧双向对照

这是这一阶段最要紧的方法论。**不能自己说自己对，要跟现存实现比。**

`tools/compare_sides.py` 做两个方向的比对，标准不同：

| 模式 | 标准 | 结果 |
|---|---|---|
| `raw` | pickle → JSON **逐字保真**，键集/类型/值全一致 | **0 差异** |
| `model` | Python 有的键 Rust 必须有且相等；Rust 独有键允许（模型补的默认值） | **0 差异** |

为什么分两个标准：`raw` 是「解析器正确性」的判据，`model` 是「类型化视图是否丢失数据」的判据。混成一个标准会得出错误结论——我第一版就是这么错的。

### 复现方式

```powershell
cd rust
cargo build --release
$exe = "target\release\cmp2json.exe"
$fx  = "..\spike\cmp-export\fixtures"
& $exe $fx --raw -o out\rust_raw.json
& $exe $fx       -o out\rust_model.json

cd ..
python rust/tools/compare_sides.py
```

---

## 八、性能数据

```
纯 pickle 解析（100 次平均）
  binding_group.cmp    5706 B     77.7 µs    70.00 MB/s
  empty.cmp            2105 B     14.8 µs   135.79 MB/s
  group.cmp            5101 B     58.2 µs    83.54 MB/s
  multi_blend.cmp      5944 B     79.5 µs    71.27 MB/s
  shaped.cmp           5970 B     78.3 µs    72.67 MB/s
  single_image.cmp     4059 B     37.0 µs   104.71 MB/s
  size_match.cmp       5391 B     59.3 µs    86.67 MB/s
  text_binding.cmp     5492 B     59.1 µs    88.55 MB/s
  text_layers.cmp      3482 B     35.3 µs    93.96 MB/s

  平均 55.5 µs/文件，9 个文件合计 0.499 ms

完整加载（pickle + 模型映射，50 次平均）
  平均 121.8 µs/文件
```

**注意**：之前我测「单文件 148ms」是错的——那几乎全是 Windows 进程启动开销。基准测试在进程内循环，才是真实解析成本。

模型映射耗时是解析的两倍（55.5 → 121.8 µs），因为 serde 要逐字段校验类型。这个开销可以接受，但如果将来要频繁场景（如批量导入几万个文件），可以优化成直接构造而非走 JSON 中转。

---

## 九、测试清单

### `pickle_tests.rs`（31 个）

- **正确性 14 个**：None/bool/int/long1/float/string/中文/空容器/dict/append/tuple/memo/frame
- **安全性 9 个**：白名单通过、os.system、builtins.eval、任意 app 类、REDUCE 参数个数/类型/callable
- **健壮性 8 个**：未知 opcode、截断、坏 proto、缺 STOP、MARK 不匹配、SETITEMS 奇数、坏 memo 索引、容器上限、输入上限、随机字节模糊测试、万层嵌套

### `fixture_tests.rs`（16 个）

- 9 个真实样本全部能解析
- 空文档 / 单图片 / 5 种形状 / 文字图层 / 多行文案+富文本 / 组关系 / 尺寸匹配 / 绑定组 / 混合模式
- **`Maybe` 三态**：`bind_group` 为 Null、`font_family` 为 Absent
- **无损往返**：解析 → 序列化 → 再解析，结果必须一致
- 损坏文件不 panic
- 真实文件篡改后拒绝

### `bench.rs`（2 个）

- 解析吞吐，含 1ms 硬门槛断言
- 完整加载吞吐

---

## 十、还剩什么没做

> **⚠️ 本节已过时（2026-11-12 更新）**：下面五项中，「写回」「组关系」
> 「预设文件」都已完成。当前状态见 `docs/阶段1-组结构与预设格式.md`。
> 原文保留作为当时的进度记录。

这一阶段只做了**读取**。以下都没做：

| 项 | 说明 | 后续状态 |
|---|---|---|
| **写回（Rust → `.cmp`）** | 需要 pickle 序列化器 | ✅ 已完成（`docs/阶段1-写回与闭环验证.md`） |
| **组关系的正确建模** | ~~需要真实用户文件才能定案~~ | ✅ 已完成（嵌套树，`docs/阶段1-组结构与预设格式.md`） |
| **`export_settings` 的强类型化** | 现在用 `BTreeMap<String, Value>` 接住 55 个键 | 未做，够用 |
| **`presets/` 预设文件** | 走的是另一个管理器 | ✅ 已完成（`.cmp` 子集） |
| **`file_restrictions` / `combination_history`** | 样本里是空的，结构未知 | 未做 |

### 我的建议

**下一步做写回，优先级高于其他所有事。**

理由很直接：现在只有「读」，「无损往返」的验证只做到 JSON 层面——**证明不了写出的 `.cmp` 能被 Python 侧正确读回**。这是迁移可行性的最后一块拼图，而且是能靠现有 9 个样本完全验证的。

写回做完后，验证闭环是：

```
Python 生成 .cmp
  → Rust 读取
  → Rust 写回
  → Python 读取
  → 比对两次 Python 读到的数据必须完全相同
```

这个闭环一旦通过，`.cmp` 兼容性就没有未知项了。

组关系那个问题可以并行——但**它需要你提供一个真实用户文件**，我造的样本判定不了。

---

## 十一、怎么用

```powershell
cd rust
cargo build --release

# 转换单个文件（模型校验）
.\target\release\cmp2json.exe ..\spike\cmp-export\fixtures\shaped.cmp

# 只解析不校验（探查未知文件）
.\target\release\cmp2json.exe unknown.cmp --raw

# 批量统计字段路径
.\target\release\cmp2json.exe ..\spike\cmp-export\fixtures\ --raw --stats

# 写入文件
.\target\release\cmp2json.exe in.cmp -o out.json

# 跑全部测试
cargo test --release

# 看性能
cargo test --release --test bench -- --nocapture
```
