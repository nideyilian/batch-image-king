# `.cmp` 格式规格说明书（供 Rust 建模用）

> 生成时间：2026-11-12
> 方法：用现有 Python 应用造 6 个覆盖真实场景的样本 → 走 `trusted_pickle` 安全解包 → 导出 JSON + 字段统计
> 工具：`spike/cmp-export/make_fixtures.py`（造样本）、`export_cmp.py`（导出+统计）
> 样本：`spike/cmp-export/fixtures/*.cmp`（6 个，2105–5944 字节）
> 输出：`spike/cmp-export/out/*.json` + `field_stats.json`（202 个字段路径）

---

## 一、结论先行

**格式比预想的简单，但有几个必须处理的类型陷阱。**

| 判断 | 依据 |
|---|---|
| **图片只存路径，不内嵌字节** | 全部样本 JSON 无 `__bytes__`；`image_source` / `current_image_path` 都是绝对路径字符串 |
| **文件很小** | 2.1–5.9 KB。因为不含图像数据，只是结构化参数 |
| **字段路径 202 个，图层直接字段 121 个** | `field_stats.json` |
| **4 类图层共用一个扁平 dict** | 所有图层都有 `trapezoid_top_width` 等异形字段，即使它根本不是异形 |
| **`export_settings` 55 键几乎全是运行时参数** | 不是文档内容，可整体平铺成一个 struct |

**对迁移的含义**：Rust 侧不需要实现完整的 pickle 类还原，只需要一个**白名单子集 pickle 解析器** + 一个按类型分派的 enum（因为图层 dict 是扁平的，但文字与图片的字段集几乎不重叠）。

**但有一处真实的坏消息**：图片路径是**绝对路径**（`G:\AI CODE\...`），换机器/换目录就失效。这是现有实现的行为，Rust 侧要面对同样的兼容问题（见第六节）。

**另有一处 ID 类型不一致**（`layer_id` 在图层里是 UUID 字符串、在绑定组里是 Python 内存地址整数），见 4.6 节。

---

## 二、顶层结构

```jsonc
{
  "version": 5,
  "canvas_width": 1080,
  "canvas_height": 1350,
  "layers": [ ... ],
  "selected_layer_index": 0,
  "export_settings": { ... },      // 55 键
  "view_settings": { ... },        // 10 键
  "layer_size_matches": { ... },   // 3 键 + relations 数组
  "binding_groups": { ... }        // 8 键 + groups 字典
}
```

字段路径统计（`field_stats.json` 按顶层分组，**9 个样本合计 235 个路径**）：

| 顶层 | 字段路径数 |
|---|---|
| `layers` | 130+ |
| `export_settings` | 55 |
| `view_settings` | 10 |
| `binding_groups` | 14 |
| `layer_size_matches` | 14 |
| 其余 5 个标量 | 5 |

### 样本覆盖矩阵

| 样本 | 覆盖场景 | 字节 |
|---|---|---|
| `empty` | 最小结构（0 图层） | 2105 |
| `single_image` | 单图片图层 | 4059 |
| `multi_blend` | 5 层 + 5 种混合模式 + 不同不透明度 | 5944 |
| `text_layers` | 2 个文字图层（描边/渐变/阴影/字距） | 3482 |
| `shaped` | **5 种 ShapeType 全部**（矩形/直角梯形/圆形/五边形/六边形） | 5970 |
| `group` | 组 + 3 个子图层 | 5101 |
| `text_binding` | **text_lines 4 行 + text_color_ranges 3 段 + font_size_ranges** | 5492 |
| `size_match` | **尺寸匹配关系 + auto_mask 8 参数** | 5391 |
| `binding_group` | **绑定组 + 4 个成员** | 5706 |

---

## 三、图层结构（核心）

### 3.1 结构特点：扁平，不分类型

所有图层是一个 dict，字段是**全部字段的并集**：

```
一个普通图片图层（121 个直接字段中）包含：
  trapezoid_top_width / trapezoid_bottom_width / trapezoid_slope_side     ← 异形字段
  polygon_rotation / polygon_corner_radius                                ← 多边形字段
  vector_path_points / vector_bezier_nodes / vector_handle_link_mode       ← 矢量字段
  clone_rows / clone_columns / clone_fill_*                                ← 克隆字段
  ... 哪怕这个图层根本不是异形
```

**这不是设计缺陷，是「默认值全量序列化」策略。** 好处：Rust 侧只需一个 `Layer` struct，不用 enum 分派。坏处：可读性差、体积略大（但才几 KB，无所谓）。

### 3.2 图层类型标识

两个字段同时存在，**含义不同**：

| 字段 | 取值 | 含义 |
|---|---|---|
| `type` | `image` / `text` / `group` | 语义类型（用于反序列化时选类） |
| `layer_type` | `Layer` | 类名标记（普通图层都是 `Layer`） |

**注意**：`text_layer_serialize.py` 里 `type: 'text'`，`layer_serialize_mixin.py` 里 `layer_type: 'Layer'`。两者不能混用。

`from_dict` 里的判定逻辑（`layer_serialize_mixin.py:53-63`）：

```python
layer_type = data.get('layer_type') or data.get('type')
if layer_type == 'TextLayer' or layer_type == 'text':  → TextLayer
elif layer_type == 'ShapedLayer':                       → ShapedLayer
elif layer_type == 'group':                             → LayerGroup
```

**样本里从没出现过 `ShapedLayer`** —— 异形是靠 `shape_type` 字段区分，不是靠类型。这是个容易踩的坑。

### 3.3 全部 121 个图层字段（按功能分组）

#### 基础（所有图层）
| 字段 | 类型 | 出现次数 | 示例 |
|---|---|---|---|
| `name` | str | 13 | 「组合」「背景图」 |
| `x` / `y` | int | 12 | 0 / 50 |
| `width` / `height` | int | 12 | 1080 / 1350 |
| `visible` | bool | 13 | True |
| `locked` | bool | 13 | False |
| `opacity` | float | 12 | 1.0 / 0.85 |
| `rotation` | float | 10 | 0.0 |
| `flip_horizontal` / `flip_vertical` | bool | 10 | False |
| `aspect_ratio_locked` | bool | 10 | False |
| `layer_id` | str | 10 | UUID |
| `layer_type` | str | 10 | `Layer` |
| `type` | str | 13 | `image`/`text`/`group` |

#### 图片（仅 image 类型有值）
| 字段 | 类型 | 示例 | 备注 |
|---|---|---|---|
| `image_source` | str | 绝对路径 | 源图路径 |
| `current_image_path` | str | 绝对路径 | 当前图路径（绑定后变化） |
| `is_folder` | bool | False | 是否文件夹取图 |
| `use_original_size` | bool | False | 忽略图层尺寸用原图尺寸 |
| `fit_mode` | int | 0 | 适配方式枚举 |
| `crop_direction` | int | 0 | 裁剪方向 |
| `crop_rect` | list[4] | `[0.0,0.0,1.0,1.0]` | 归一化裁剪框 |

#### 描边（所有图层）
| 字段 | 类型 | 示例 |
|---|---|---|
| `stroke_enabled` | bool | True |
| `stroke_width` | int | 4 |
| `stroke_color` | **tuple(4)** | `(0,0,0,255)` |
| `stroke_type` | int | 0 |
| `stroke_join` | str | `miter` |
| `stroke_cap` | str | `butt` |
| `stroke_dash_length` / `stroke_dash_gap` | int | 0 |

#### 混合与叠加（所有图层）
| 字段 | 类型 | 示例 | 备注 |
|---|---|---|---|
| `blend_mode` | **int** | 0/1/2 | **不是字符串**，是 `BlendMode` 枚举的序数 |
| `color_overlay_enabled` | bool | False |
| `color_overlay_color` | tuple(4) | `(255,0,0,255)` |
| `color_overlay_opacity` | float | 1.0 |
| `gradient_overlay_enabled` | bool | False |
| `gradient_overlay_colors` | list | `[]` |
| `gradient_overlay_angle` | float | 90.0 |
| `gradient_overlay_opacity` | float | 1.0 |

#### 圆角与矢量（所有图层）
| 字段 | 类型 |
|---|---|
| `corner_radius` | int |
| `vector_corner_radius_tl/tr/br/bl` | int |
| `vector_path_enabled` | bool |
| `vector_path_points` | list |
| `vector_path_mode` | str（`polygon`） |
| `vector_bezier_nodes` | list |
| `vector_path_closed` | bool |
| `vector_handle_link_mode` | str（`mirror`） |

#### 异形（所有图层，默认值）
| 字段 | 类型 | 默认 | 备注 |
|---|---|---|---|
| `shape_type` | **枚举对象** | `ShapeType.RECTANGLE` | JSON 里是 `{"__enum__":"ShapeType","name":"RECTANGLE","value":"rectangle"}` |
| `trapezoid_top_width` | int | 100 | **注意**：默认是**像素值**，设成 0.6/1.0 会被存成 0/1 |
| `trapezoid_bottom_width` | int | 80 |
| `trapezoid_slope_side` | str | `right` |
| `polygon_rotation` | float | 0.0 |
| `polygon_corner_radius` | int | 0 |

#### 克隆（所有图层，默认值）
| 字段 | 类型 | 默认 |
|---|---|---|
| `clone_enabled` | bool | False |
| `clone_rows` / `clone_columns` | int | 1 |
| `clone_row_spacing` / `clone_column_spacing` | int | 0 |
| `clone_mirror_mode` | str | `none` |
| `clone_fill_enabled` | bool | False |
| `clone_fill_mode` | str | `grid` |
| `clone_fill_spacing` / `clone_fill_margin` | int | 0 |
| `clone_fill_angle` | float | 0.0 |
| `clone_custom_size_enabled` | bool | False |
| `clone_custom_width` / `clone_custom_height` | int | 0 |

#### 随机变换（所有图层）
| 字段 | 类型 | 默认 |
|---|---|---|
| `random_position_enabled` | bool | False |
| `random_position_range` | int | 10 |
| `random_scale_enabled` | bool | False |
| `random_scale_min` / `random_scale_max` | float | 0.9 / 1.1 |
| `random_rotation_enabled` | bool | False |
| `random_rotation_range` | float | 5.0 |

#### 绑定（所有图层）
| 字段 | 类型 | 默认 |
|---|---|---|
| `bind_enabled` | bool | False |
| `bind_group` | None | None |
| `bind_strategy` | str | `filename` |

#### 组（仅 group 类型）
| 字段 | 类型 | 示例 |
|---|---|---|
| `children` | list | 子图层数组 |
| `group_id` | str | UUID |
| `expanded` | bool | True |

### 3.4 文字图层（52 个字段）

文字图层**不继承图层的 121 个字段**，是独立的 52 字段集合。这与图片图层**完全不重叠的字段集**是关键差异。

| 分类 | 字段 |
|---|---|
| 基础（10） | `type`(=text) `name` `x` `y` `width` `height` `visible` `opacity` `locked` `use_original_size` |
| 文本内容（4） | `text_lines` `current_text` `random_mode` `text_binding_enabled` |
| 字体（5） | `font_family` `font_face` `font_size` `font_style` `text_color`(tuple) |
| 富文本（2） | `text_color_ranges` `font_size_ranges` |
| 排版（6） | `text_align` `line_spacing` `letter_spacing` `text_box_padding` `auto_fit_text_box` `vertical_layout` |
| 描边（3） | `stroke_enabled` `stroke_width` `stroke_color`(tuple) |
| 背景（3） | `background_enabled` `background_color`(tuple) `background_padding` |
| 渐变（7） | `gradient_enabled` `gradient_type` `gradient_direction` `gradient_angle` `gradient_start_color`(tuple) `gradient_end_color`(tuple) `gradient_center_x/y` |
| 超采样（2） | `supersample_enabled` `supersample_scale` |
| 阴影（5） | `shadow_enabled` `shadow_offset_x/y` `shadow_blur` `shadow_color`(tuple) |
| 发光（4） | `glow_enabled` `glow_strength` `glow_radius` `glow_color`(tuple) |

**注意**：文字图层**没有** `blend_mode`、`stroke_join`、`clone_*`、`random_position_*`、`layer_id`。混用 struct 会丢数据。

---

## 四、必须处理的类型陷阱（Rust 建模关键）

### 4.1 `shape_type` 是枚举对象，不是字符串

JSON 导出后是：

```json
"shape_type": {"__enum__": "ShapeType", "name": "RECTANGLE", "value": "rectangle"}
```

pickle 里是一个 `app.models.shaped_layer_new.ShapeType` 枚举实例。

**Rust 侧**：pickle 解析器遇到 `GLOBAL` 引用 `ShapeType` 时，不能报错也不能当普通对象 —— 需要映射成一个 `String`（取 `value` 字段，即 `rectangle`），或建一个 `ShapeType` enum 并 `from_str`。**这是白名单必须包含 `app.*` 的原因。**

### 4.2 颜色是 `tuple(4)`，不是 list

```json
"stroke_color": [0, 0, 0, 255]     ← JSON 里成了数组
"text_color": [0, 0, 0, 255]
```

pickle 里存的是 Python tuple。JSON 序列化后看起来像数组，但**精确类型是 tuple**。

**Rust 侧**：用 `[u8; 4]` 可以直接接。但如果 pickle 解析器把 tuple 和 list 混为一谈，注意区分（本项目的样本里颜色都是 tuple，列表类字段都是 list）。

### 4.3 `letter_spacing` 有时 int、有时 float

`field_stats.json` 记录：

```json
"letter_spacing": {"types": ["float", "int"], "samples": [2.0, 0]}
```

**Rust 侧**：必须用 `f32`/`f64` 并在反序列化时接受整数（serde 的 `f64` 默认能接受整数，但要注意 `deserialize_with` 或用 `#[serde(untagged)]`）。

### 4.4 `blend_mode` 是 int 序数，不是字符串名

`blend_mode` 取值 `0` / `1` / `2`。对应 `BlendMode` 枚举的声明顺序（`professional_blends.py:23`）：

```
0=NORMAL, 1=DISSOLVE, 2=DARKEN, 3=MULTIPLY, 4=COLOR_BURN, ...
```

**风险**：如果我改了枚举声明顺序，旧文件全错。这是**隐式契约**，Rust 侧必须用同一份序数表，且**永远不能重排**。

**更稳妥的做法**：Rust 侧存 `u8` 原样透传，只在渲染时映射到 `BlendMode`。这样即使顺序变了也不会静默错乱。

### 4.5 `text_lines` 是多行文案数组

```json
"text_lines": ["第一批文案内容", "第二批文案内容", "第三批文案内容", "第四批文案内容"],
"current_text": "第一批文案内容",
"text_binding_enabled": true
```

结构是 `Vec<String>`。`current_text` 是当前显示的那一行（批量导出时每次从 `text_lines` 随机取）。

**注意**：`text_lines` 为空但 `text_binding_enabled: true` 是允许的（表示「启用绑定但还没录入文案」）。Rust 侧不能把空数组当作「未启用」。

### 4.6 ⚠️ `layer_id` 两处类型不同（真实隐患）

| 位置 | 类型 | 示例 |
|---|---|---|
| 图层里（`layers[].layer_id`） | **str（UUID）** | `"12d3fded-2464-4893-80a7-214adcbd1947"` |
| 绑定组里（`binding_groups.groups.*.layers[].layer_id`） | **int（Python 内存地址）** | `1636345616704` |

源码里有明确注释（`layer_binding_manager.py:987`）：

```python
'layer_id': id(layer),  # 运行时ID（反序列化时可能变化）
```

**开发者自己知道这个 ID 反序列化后会变，但仍写进了文件。** 后果：

- 这个整数是**进程内内存地址**，跨进程完全不具可比性
- 重新打开 `.cmp` 后，这些数字全是**垃圾值**，没有任何参考意义
- 绑定组恢复时**不能靠它匹配图层**，只能靠 `name` + `type`

**对 Rust 建模的建议**：
1. 绑定组的 `layers[].layer_id` **不要建模成 ID 引用**，当作 `Option<i64>` 的遗留字段直接忽略
2. 恢复绑定关系时用 `(name, type)` 二元组匹配，与现有 Python 行为一致
3. 如果要做「稳定 ID」，应该用图层的 UUID（`layers[].layer_id`），而不是内存地址 —— 但这是**行为改进**，不是迁移必须，建议单独评估

### 4.7 `shape_type` 的 5 个取值（已实测全覆盖）

```json
{"__enum__": "ShapeType", "name": "RECTANGLE",       "value": "rectangle"}
{"__enum__": "ShapeType", "name": "RIGHT_TRAPEZOID", "value": "right_trapezoid"}
{"__enum__": "ShapeType", "name": "CIRCLE",          "value": "circle"}
{"__enum__": "ShapeType", "name": "PENTAGON",        "value": "pentagon"}
{"__enum__": "ShapeType", "name": "HEXAGON",         "value": "hexagon"}
```

定义在 `app/models/layer_properties.py:8`。**只有这 5 个**，没有梯形/多边形等其它值。

顺带发现一个设置陷阱：`shape_type` 必须赋 `ShapeType` 枚举成员，传字符串 `"trapezoid"` 会被静默忽略（值停在默认 `RECTANGLE`）。Rust 侧如果用 `String` 反序列化，要注意只接受这 5 个 value。

---

## 五、非图层部分

### 5.1 `export_settings`（55 键）

几乎全是**导出时的运行时策略**，不是文档内容：

| 类别 | 字段示例 |
|---|---|
| 格式 | `format`(jpg) `format_index` `png_compress_level_override` `jpeg_quality_override` |
| 命名 | `template` `filename_template` `count` `use_date` `date_format` `number_format` `use_layer_name` `custom_text` |
| 目录 | `directory` `last_directory` `use_current_time_for_path` |
| 体积控制 | `max_file_size_kb`(299) `allow_lossy_size_reduction` `force_opaque` |
| 动态预算 | `dynamic_budget_*`（10 个，`min_ratio` 0.8 / `max_ratio` 3.0 / 各种阈值） |
| IO/质量档案 | `io_profile`(balanced) `export_quality_profile`(quality) `export_backend`(auto) |
| 预加载 | `batch_preload_enabled` `batch_preload_max_images`(120) `batch_preload_memory_mb`(384) |
| 独立进程 | `export_external_worker_enabled` `export_worker_min_count`(200) `export_worker_resume_enabled` |
| 安全 | `export_safety_enabled` `export_safety_memory_guard_ratio`(0.4) `export_safety_max_consecutive_failures`(8) `export_safety_failure_rate_limit`(0.45) `export_safety_stall_timeout_seconds`(180) |
| 报告 | `export_report_history_limit`(80) `auto_runtime_tuning_enabled` |

**这些是用户偏好，要保留**（否则打开旧文档会丢失用户的导出配置），但**不是渲染所需的**。

### 5.2 `view_settings`（10 键）

```json
{
  "show_rulers": true, "show_guides": true,
  "horizontal_guides": [], "vertical_guides": [],
  "snap_to_guides": true,
  "ruler_size": 20, "zoom_factor": 1.0,
  "offset_x": 0, "offset_y": 0
}
```

`zoom_factor` / `offset_x/y` 是**视口状态**，属于「上次看到哪」，不是文档内容。可以考虑不迁移（打开时重置为适合窗口）。

### 5.3 `binding_groups`（14 键 + groups 字典）

空状态：

```json
{
  "global_enabled": true, "groups": {},
  "file_restrictions_enabled": true, "file_restrictions": {},
  "combination_history": {},
  "global_not_repeat_enabled": true,
  "serialization_version": "2.0"
}
```

**非空状态**（`binding_group.cmp` 实测）：

```jsonc
"groups": {
  "group_1_测试绑定组": {
    "group_id": "group_1_测试绑定组",
    "name": "测试绑定组",
    "layers": [
      {
        "name": "绑定图层1",
        "type": "image",              // image / text
        "layer_id": 1636345616704,    // ⚠️ Python id() 内存地址，见 4.6
        "has_text_lines": false,
        "current_text": ""
      }
      // ... 4 个成员
    ],
    "categories": [],
    "layer_count": 4
  }
}
```

`serialization_version: "2.0"` 说明这块有自己的版本号，**独立于文档 `version: 5`**。两级版本要分开处理。

### 5.4 `layer_size_matches`（14 键 + relations 数组）

空状态：`{"global_enabled": false, "relations": []}`

**非空状态**（`size_match.cmp` 实测）：

```jsonc
{
  "global_enabled": true,
  "relations": [{
    "id": "2a9010ae-b6ea-4214-9048-e9c4126887c5",
    "source_layer_name": "尺寸源",
    "target_layer_name": "跟随者A",        // 主目标（= target_layer_names[0]）
    "target_layer_names": ["跟随者A", "跟随者B"],
    "enabled": true,
    "padding": 4,
    "one_to_many": true,
    "auto_rotate": true,
    // === 自动遮罩 / 内孔检测 8 个参数 ===
    "auto_mask_enabled": false,
    "auto_mask_mode": "black_placeholder",
    "auto_mask_threshold": 32,
    "auto_mask_tolerance": 18,
    "auto_mask_min_area_ratio": 0.002,
    "auto_mask_max_area_ratio": 0.75,
    "auto_mask_keep_border": true,
    "auto_mask_edge_refine": true
  }]
}
```

**这 8 个 `auto_mask_*` 参数就是 `fast_renderer_surface.py`（2294 行）里内孔检测算法的输入。** Rust 迁移时这些参数必须原样保留，否则同一份 `.cmp` 渲染结果会不同。

注意 `target_layer_name`（单数）和 `target_layer_names`（复数）**同时存在**，单数是复数的第一个元素 —— 冗余字段，Rust 侧只用一个即可，但要保证写入时两者一致。

---

## 六、图片路径问题（真实存在的兼容性风险）

样本里：

```
image_source        = "G:\AI CODE\批图王新版\spike\cmp-export\assets\test1.png"
current_image_path  = "G:\AI CODE\批图王新版\spike\cmp-export\assets\test1.png"
```

**存的是绝对路径，不带任何相对化处理。**

后果：
- 用户 A 存的项目文件，拷给用户 B → 路径全失效
- 用户自己改了素材目录名 → 全部失效
- 网络共享路径（`\\server\share`）→ 换网络环境失效

**这是现有行为，不是我的样本问题**（`document_layers.py:33-48` 的 `_normalize_path` 只做路径规范化，不做相对化）。

**Rust 侧迁移要面对两个选项**：

| 方案 | 做法 | 代价 |
|---|---|---|
| **R1 保持现状** | 存绝对路径，行为与现在一致 | 不引入新问题，但老问题还在 |
| **R2 改为相对路径 + 源目录** | 存相对于 `.cmp` 的路径 | 需要迁移所有旧文件；跨目录场景要重构 |

**建议 R1**：迁移的目标是「不改变用户可见行为」，路径失效是老问题，不该在这个项目里顺手改。改成相对路径会让「同一批素材放不同目录」的现有工作流跑不通。

---

## 七、对 Rust 建模的建议

### 7.1 结构设计

```rust
// btw-model

pub struct Document {
    pub version: u32,              // 5
    pub canvas: CanvasSize,
    pub layers: Vec<LayerNode>,    // 扁平 + 递归（group 有 children）
    pub selected_layer_index: usize,
    pub export_settings: ExportSettings,   // 55 键平铺
    pub view_settings: ViewSettings,       // 10 键
    pub layer_size_matches: SizeMatchTable,
    pub binding_groups: BindingGroups,
}

/// 图层用 enum 而不是扁平 struct？
/// 不建议 —— 因为文字图层与图片图层的字段集完全不同（52 vs 121，几乎不重叠），
/// 用 tagged enum 更清晰：
#[derive(Serialize, Deserialize)]
#[serde(tag = "type")]
pub enum LayerNode {
    #[serde(rename = "image")]
    Image(ImageLayer),      // 121 字段
    #[serde(rename = "text")]
    Text(TextLayer),        // 52 字段
    #[serde(rename = "group")]
    Group(GroupLayer),      // common + children
}

// 但 CommonLayer 里 121 个字段全在 Image/Group 里，Text 没有 —— 
// 所以 CommonLayer 不能完全共用，Text 要单独定义基础字段。
```

**关键设计决策**：

1. **不要用「一个超大 struct + 大量 Option」**。文字和图片的字段集不重叠，合并会得到 ~160 个 Option 字段，既难维护又容易静默丢数据。
2. **用 `#[serde(tag = "type")]` 分派**，但注意 `ShapedLayer` 在 9 个样本里从没作为类型出现 —— 异形是靠 `shape_type` 字段区分，不是类型。所以 `Image` 分支里必须包含 `shape_type`。
3. **`shape_type` 用 `String`**（取枚举的 `value`），不要用 Rust enum，否则遇到未知枚举值会整个反序列化失败。
4. **`blend_mode` 用 `u8` 原样透传**，渲染时再映射。**不要重排 BlendMode 枚举顺序**，因为文件里存的是序数。
5. **所有 `f32` 字段要能接受整数**（`letter_spacing` 实测同时出现 `2.0` 和 `0`）。
6. **绑定组的 `layer_id` 忽略**，用 `(name, type)` 匹配图层（见 4.6）。
7. **`binding_groups.serialization_version` 独立处理**，它与文档 `version` 是两套版本号。

### 7.2 pickle 解析器工作量重估

原方案（`docs/Rust重构完整方案.md` 3.4 节）估 600–900 行。按实测的字段规模重估：

| 部分 | 行数 | 依据 |
|---|---|---|
| pickle opcode 解析器 | 300–400 | 只需支持 `PROTO`/`FRAME`/`EMPTY_DICT`/`EMPTY_LIST`/`MARK`/`BININT`/`BINFLOAT`/`BINUNICODE`/`SHORT_BINUNICODE`/`BINBYTES`/`TUPLE`/`LIST`/`DICT`/`SETITEM`/`SETITEMS`/`APPEND`/`APPENDS`/`BUILD`/`REDUCE`/`GLOBAL`/`STOP` |
| 白名单类映射 | 100–150 | 实测只出现 **`ShapeType` 一个自定义类**；白名单要含 `app.*` 以防遗漏 |
| 结构体反序列化 | 600–800 | 图片 121 + 文字 52 + 导出 55 + 视图 10 + 绑定 14 + 尺寸匹配 14 ≈ **266 字段**，比第一轮估的 250 多 |
| **合计** | **1000–1350** | 比原方案估的 600–900 多约 40% |

**多出来的原因不是结构变复杂，而是字段数比预想多**（一轮 202 路径 → 补齐场景后 235 路径）。

**但要强调**：字段多不等于难。结构是扁平的、没有继承多态，绝大多数是「照 JSON 抄字段名 + 类型」的机械劳动。

### 7.3 可以直接丢弃的字段（减负）

| 字段 | 理由 |
|---|---|
| `export_settings` 里的 `dynamic_budget_*`（10 个） | 运行时自适应策略，Rust 侧可以重新设计，不需要兼容旧调参 |
| `export_settings` 里的 `*_index`（`format_index` / `date_format_index` / `number_format_index`） | QML 下拉框的选中索引，纯 UI 状态 |
| `view_settings.zoom_factor` / `offset_x` / `offset_y` | 视口状态，打开时重置 |
| `layer_type`（图层里） | 与 `type` 重复，`type` 更准 |
| `supersample_*`（文字里） | 是 Pillow 特定的超采样实现细节；cosmic-text 有自己的栅格化策略 |

**丢弃这些可以省约 20 个字段，但要谨慎** —— 丢弃意味着打开旧文档时这些设置丢失。用户能感知的是 `export_settings`（导出配置），所以那个别丢。

---

## 八、复现

```powershell
# 1. 造样本（会写 fixtures/*.cmp 和 assets/test1.png）
python spike\cmp-export\make_fixtures.py

# 2. 导出 JSON + 字段统计
python spike\cmp-export\export_cmp.py spike\cmp-export\fixtures\*.cmp

# 3. 看结果
#    out/*.json          —— 每个样本的可读结构
#    out/field_stats.json —— 202 个字段路径的类型与样例
#    out/summary.json    —— 样本清单
```

---

## 九、已知局限（必须说明）

这轮已把主要场景补上了（9 个样本覆盖了 5 种形状、多行文案、富文本、尺寸匹配、绑定组）。
**仍然没有覆盖的**：

| 未覆盖 | 影响 | 怎么补 |
|---|---|---|
| **`file_restrictions` 非空** | 文件白名单结构未知（这个是绑定组的子功能，实际使用频率待确认） | 需要在 QML 界面里设一次文件限制再存盘 |
| **`combination_history` 非空** | 全局组合历史结构未知（防重复逻辑的持久化） | 跑一轮批量导出后存盘 |
| **`ShapedLayer` 独立类实例** | 代码里有 `ShapedLayer` 类，但样本证明异形是靠 `shape_type` 字段，没有独立序列化路径。是否真的存在独立路径未验证 | 查 `shaped_layer_new.py` 的 serialize 是否被调用 |
| **预设文件 `presets/`** | 是 pickle，但走 `preset_manager` 而非 `document_serializer`，结构可能不同 | 单独导出一份预设看看 |
| **真实用户项目** | 我造的样本只覆盖结构骨架，覆盖不到「用了三年攒下的奇怪组合」 | **需要杰哥提供一个真实 `.cmp`** |
| **Windows 以外的字体** | 只测了 Microsoft YaHei | 换字体再跑一次 |

**最值得做的一件事**：拿一个真实的用户项目文件来验证。我造的样本能证明「格式骨架是什么样」，但证明不了「真实数据里有没有我没预想到的组合」。

比如：如果一个文档同时开了「克隆 + 随机变换 + 尺寸匹配 + 绑定」，字段之间会不会有我没见过的联动值？样本覆盖不到。

---

## 十、图片路径问题补充

`_normalize_path`（`document_layers.py:33-48`）只做三件事：

1. `/` → `\`
2. `\\`（UNC）前缀规范化
3. `os.path.normpath`

**不做相对化、不做存在性检查、不做失效回退。** 所以 `.cmp` 里存的就是用户当时的绝对路径原样。

---

## 十、附：给 Rust 的字段清单（可直接拿去写 struct）

### 10.1 ImageLayer（121 字段）

```
name: String
x, y, width, height: i32
visible, locked: bool
opacity: f32
rotation: f32
flip_horizontal, flip_vertical, aspect_ratio_locked: bool
layer_id: String
image_source, current_image_path: String
is_folder, use_original_size: bool
fit_mode, crop_direction: u8
crop_rect: [f64; 4]
stroke_enabled: bool
stroke_width: i32
stroke_color: [u8; 4]
stroke_type: u8
stroke_join, stroke_cap: String
stroke_dash_length, stroke_dash_gap: i32
blend_mode: u8
color_overlay_enabled: bool
color_overlay_color: [u8; 4]
color_overlay_opacity: f32
gradient_overlay_enabled: bool
gradient_overlay_colors: Vec<[u8; 4]>
gradient_overlay_angle: f32
gradient_overlay_opacity: f32
corner_radius: i32
vector_corner_radius_tl, _tr, _br, _bl: i32
vector_path_enabled: bool
vector_path_points: Vec<[f64; 2]>
vector_path_mode: String
vector_bezier_nodes: Vec<...>
vector_path_closed: bool
vector_handle_link_mode: String
shape_type: String
trapezoid_top_width, trapezoid_bottom_width: i32
trapezoid_slope_side: String
polygon_rotation: f32
polygon_corner_radius: i32
clone_enabled: bool
clone_rows, clone_columns: i32
clone_row_spacing, clone_column_spacing: i32
clone_mirror_mode: String
clone_fill_enabled: bool
clone_fill_mode: String
clone_fill_spacing, clone_fill_margin: i32
clone_fill_angle: f32
clone_custom_size_enabled: bool
clone_custom_width, clone_custom_height: i32
random_position_enabled: bool
random_position_range: i32
random_scale_enabled: bool
random_scale_min, random_scale_max: f32
random_rotation_enabled: bool
random_rotation_range: f32
bind_enabled: bool
bind_group: Option<String>
bind_strategy: String
```

### 10.2 TextLayer（52 字段）

```
type: "text"
name: String
x, y, width, height: i32
visible, locked, use_original_size: bool
opacity: f32
text_lines: Vec<String>
current_text: String
random_mode, text_binding_enabled: bool
font_family: String
font_face: String
font_size: i32
font_style: String        // NORMAL / BOLD / ITALIC
text_color: [u8; 4]
text_color_ranges: Vec<...>
font_size_ranges: Vec<...>
text_align: String        // LEFT / CENTER / RIGHT
line_spacing, letter_spacing: f32   // ← int 也可能是
text_box_padding: i32
auto_fit_text_box, vertical_layout: bool
stroke_enabled: bool
stroke_width: i32
stroke_color: [u8; 4]
background_enabled: bool
background_color: [u8; 4]
background_padding: i32
gradient_enabled: bool
gradient_type: String     // LINEAR
gradient_direction: String // HORIZONTAL
gradient_angle: i32
gradient_start_color, gradient_end_color: [u8; 4]
gradient_center_x, gradient_center_y: f32
supersample_enabled: bool
supersample_scale: i32
shadow_enabled: bool
shadow_offset_x, shadow_offset_y: i32
shadow_blur: i32
shadow_color: [u8; 4]
glow_enabled: bool
glow_strength, glow_radius: i32
glow_color: [u8; 4]
```
