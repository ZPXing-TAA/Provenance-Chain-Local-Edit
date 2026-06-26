# Local Editing Workflow 规范

**Version:** 0.1-draft  
**Date:** 2026-06-25  
**Status:** local editing pilot 阶段实现规范

本文档定义本项目 `local_editing_workflow/` 的输入、输出、标签、mask 和 QA 契约。它不引入新的顶层标签；所有监督字段必须复用现有溯源链定义中的：

- `initial_digital_event`
- `last_acquisition_event`
- `chain_events`
- `dense_masks`
- `semantic_change_degree`
- `registry_refs`
- `label_status`

本 workflow 的基本角色是：接收已经有来源锚点的图像资产，执行受控的本地编辑或合成，生成新的 child artifact，并把执行过的局部或全局操作追加到 `chain_events`。

## 1. 目标与边界

### 1.1 目标

Local editing 阶段为以下链路家族生成受控衍生样本：

```text
camera/export/AI source
  -> local AI edit, manual local retouch, or source compositing
  -> optional downstream resize/recompression/platform transmission/recapture
```

输出样本必须能回答：

1. 父资产是什么，父资产的文件哈希是什么。
2. 本地编辑做了什么，属于哪个已定义 `event_type`。
3. 操作影响的是全图还是局部区域。
4. 如果是局部 AI 编辑、人工局部修图或合成，因果 dense mask 是什么。
5. 输出文件的哈希、像素哈希、尺寸、格式、软件/模型/参数是什么。

### 1.2 非目标

本 workflow 不负责：

- 创建相机原件入库；相机根资产仍由 `camera_intake_workflow/` 负责。
- 创建 born-digital 非 AI 导出源；该部分仍由 `pilot_export_workflow/` 负责。
- 将离线重压缩伪装为平台重编码；真实平台往返仍由 `internet_transmissions/` 负责。
- 把无可靠 mask 的指令式编辑标成 `local_ai_edit`。
- 从图像差分反推真值 mask。
- 给 detector 暴露文件名、目录、EXIF、C2PA 或 manifest 中的标签捷径。

## 2. 标签契约

### 2.1 保留顶层锚点

Local editing 作用于已存在的数字图像资产，因此通常不改变：

```json
{
  "initial_digital_event": "inherited_from_parent",
  "last_acquisition_event": "none_or_inherited_from_parent"
}
```

规则：

1. 如果父样本是相机照片，编辑后仍保留 `initial_digital_event = physical_to_digital_camera_capture`。
2. 如果父样本是 born-digital export，编辑后仍保留 `initial_digital_event = digital_to_digital_file_export`。
3. 如果父样本是 AI 首先生成图像，编辑后仍保留 `initial_digital_event = model_to_digital_ai_generation`。
4. 本地编辑本身不是 `last_acquisition_event`。
5. 只有当后续真实发生相机、扫描仪或截图重新采集时，才由后续 workflow 更新 `last_acquisition_event`。

### 2.2 允许产生的 chain events

本 workflow 可以直接产生以下 `chain_events`：

| Event Type | 必需 `event_kind` | Scope | Dense Label 要求 | 典型用途 |
|---|---|---|---|---|
| `local_ai_edit` | `manipulation_or_processing` | `local` | required `ai_edited_region`; `ai_origin_region` when AI-origin inserted pixels are known | inpainting, outpainting, object replacement, background replacement |
| `manual_local_retouch` | `manipulation_or_processing` | `local` | required operation mask when `controlled_complete` | clone/heal/paint retouch, local non-AI content removal |
| `splicing_or_compositing` | `manipulation_or_processing` | `local` or `multi-region` | required `spliced_region`; required `source_region_id` for multi-source outputs | deterministic alpha compositing, pasted object/region |
| `color_or_tone_adjustment` | `manipulation_or_processing` | `global` by default | no dense mask | exposure/contrast/color filter controls |
| `denoise_or_sharpen` | `manipulation_or_processing` | `global` by default | no dense mask | blur, sharpen, denoise controls |
| `resize_or_crop` | `manipulation_or_processing` | `global` | 不创建新 dense mask，但既有 mask 必须同步变换 | 可选的 local stage 导出变体 |
| `digital_recompression` | `manipulation_or_processing` | `global` | 不创建新 dense mask | 可选的 local stage JPEG/WebP/AVIF 导出 |

`global_ai_regeneration` 不属于 MVP local-editing runner。如果指令或模型重写整张图，或者无法保证局部因果 mask，该样本必须进入单独的 global-regeneration workflow，并标注为：

```json
{
  "event_type": "global_ai_regeneration",
  "scope": "global"
}
```

不能把这类样本强行标成 `local_ai_edit`。

### 2.3 事件顺序

每个输出事件必须包含：

```json
{
  "event_type": "local_ai_edit",
  "event_kind": "manipulation_or_processing",
  "order": 1,
  "scope": "local",
  "semantic_change_degree": "medium",
  "mask_path": "masks/sample_000001_ai_edited.png",
  "operation_registry_ref": "editor_registry_id_or_operation_id",
  "parameters": {}
}
```

`order` 在所有父级 chain events 之后继续编号：

```text
new_order = max(parent.chain_events.order) + 1
```

如果父样本已经有 `chain_events`，local editing 只能追加到列表末尾。除非为新的数据集发布生成规范化 manifest 副本，否则不得重写或重新编号父级事件；即使做规范化，语义顺序也必须保持不变，并在 build ledger 中记录规范化过程。

## 3. Dense Mask 契约

### 3.1 Mask 是因果记录，不是视觉差分

Dense mask 只有在由操作设计产生时才是真值：

- 提供给 AI 编辑模型的 mask
- 模型输出并被 QA 接受的 mask
- 确定性合成使用的 alpha mask
- 人工局部修图前记录的笔刷或选区 mask
- resize、crop 或 recapture registration 后变换得到的既有 mask

像素差分图可以作为 QA 产物保存，但不是权威标签。

### 3.2 Mask 文件

Mask 文件必须是 PNG，并存放在 local editing 输出根目录下：

```text
outputs/
  images/
  masks/
  source_region_ids/
```

二值语义 mask：

- 文件格式：PNG
- 位深：8-bit grayscale
- 尺寸：与它所标注的图像状态一致
- 像素值：`0` 表示不属于该区域，`255` 表示属于该区域
- 几何变换插值：nearest neighbor

软 mask 或 alpha mask：

- 仅当操作本身使用 alpha blending 或 soft AI edit masks 时允许
- 存储为 8-bit grayscale PNG
- 如果派生出二值 evaluation mask，阈值策略必须记录在 QA 中

实例/source map：

- `source_region_id` 必须使用整数 ID，并以 PNG 无损编码。
- `0` 表示背景或未分配来源。
- 每个非零 ID 必须映射到 manifest 或 sidecar 中的一个 source branch。
- 如果可能超过 255 个 ID，使用 16-bit PNG，并记录 `bit_depth = 16`。

### 3.3 Dense label 字段

每条输出 manifest 必须包含完整 dense mask 对象：

```json
{
  "dense_masks": {
    "ai_origin_region": null,
    "ai_edited_region": null,
    "spliced_region": null,
    "source_region_id": null,
    "uncertain_region": null
  }
}
```

规则：

1. `local_ai_edit` 必须提供 `dense_masks.ai_edited_region`。
2. 只有当 AI 来源插入像素已知时，`local_ai_edit` 才填写 `dense_masks.ai_origin_region`。对于 inpainting，它通常与 `ai_edited_region` 是同一区域；对于仅改变局部风格的编辑，它可以是 `null`，但必须记录理由。
3. `manual_local_retouch` 若要标为 `controlled_complete`，必须提供操作 mask，但不得填写 `ai_origin_region`。
4. `splicing_or_compositing` 必须提供 `spliced_region`。
5. 多来源合成必须提供 `source_region_id` 和 `source_branches`。
6. 如果后续几何变换导致 mask 边界不可靠，受影响边界或区域必须分配给 `uncertain_region`。

## 4. 输入契约

### 4.1 可接受的父级 manifest

Runner 可以接受以下父级记录：

1. 来自 `pilot_export_workflow/` 的 `provenance_chain_v1` manifest。
2. 未来由 `camera_intake_workflow/` 派生出的 `provenance_chain_v1` camera-root manifest。
3. 原始 `camera_sha256_intake_v1` asset records，但只能通过显式 adapter 映射：

```json
{
  "root_source_ids": ["root_<digest>"],
  "parent_asset_hashes": [],
  "output_asset_hash": "sha256:<digest>",
  "initial_digital_event": "physical_to_digital_camera_capture",
  "last_acquisition_event": "none",
  "chain_events": []
}
```

Adapter 必须在审计元数据中保留原始 camera intake manifest 路径和 manifest 哈希。

### 4.2 父级验证

编辑源图像之前，runner 必须验证：

- 父文件存在
- 父文件哈希等于 manifest 中声明的哈希
- 父级 `label_status` 是 `controlled_complete`，除非 recipe 明确允许 `verified_partial`
- 父级 split 已知
- 父级 rights 允许生成衍生样本并进行目标分发
- 父图像可以在不重写文件的情况下解码
- detector-facing 输出文件名不泄漏事件标签或 recipe family

### 4.3 Split 继承

Local edited 衍生样本继承父样本 split。一个 root asset 及其所有编辑、重压缩、平台传输或翻拍后代不得跨 split。

如果多个父来源被合成，所有 source branches 必须属于同一个 split。跨 split 合成无效。

## 5. 目录结构

推荐结构：

```text
local_editing_workflow/
  SPEC.md
  recipes/
    local_edit_recipes.yaml
  registries/
    operations.json
    editors.json
    rights.jsonl
  runs/
    <run-id>/
      run_manifest.json
      build_ledger.jsonl
      inputs/
        source_queue.jsonl
      outputs/
        images/
        masks/
        source_region_ids/
      manifests/
        local_edit_samples.jsonl
      qa/
        validation.jsonl
        summary.json
        review_sheet.csv
```

当数据量增长后，生成的图像和 mask 文件应放在版本控制之外。只有在权利和体积都合适时，小型 smoke-test fixtures 才可以进入仓库。

## 6. Recipe 契约

`local_edit_recipes.yaml` 定义确定性或受控的编辑家族。

示例：

```yaml
schema_version: local_edit_recipes_v1
recipes:
  - recipe_id: local_ai_inpaint_sdxl_v1
    event_type: local_ai_edit
    source_selector:
      allowed_initial_events:
        - physical_to_digital_camera_capture
        - digital_to_digital_file_export
      allowed_splits:
        - train
        - validation
        - controlled_test
    mask_strategy:
      type: geometric_or_semantic_preselected
      min_area_fraction: 0.01
      max_area_fraction: 0.30
      allow_soft_edges: true
    editor:
      generator_editor_id: local_diffusers_inpaint_sdxl_001
      access_mode: local_weights
    parameters:
      prompt_family: object_remove_or_replace
      seed_policy: recorded_per_sample
      output_composite_policy: preserve_parent_outside_mask
    semantic_change_degree: medium
```

每个 recipe 必须声明：

- `recipe_id`
- expected `event_type`
- expected `scope`
- parent selection rules
- mask strategy
- operation/editor registry reference
- parameter ranges
- output format
- QA thresholds
- rights constraints

## 7. Registry 契约

### 7.1 Operations registry

`registries/operations.json` 记录非模型操作：

```json
[
  {
    "operation_registry_ref": "pillow_alpha_composite_v1",
    "operation_type": "splicing_or_compositing",
    "software_name": "Pillow",
    "software_version": "recorded_at_run_time",
    "implementation_notes": "Deterministic alpha compositing with recorded source masks."
  }
]
```

### 7.2 Editors registry

`registries/editors.json` 记录 AI 或应用编辑器，并与项目 generator/editor registry 结构对齐：

```json
[
  {
    "generator_editor_id": "local_diffusers_inpaint_sdxl_001",
    "provider": "local",
    "model_family": "SDXL inpainting",
    "model_or_api_version": "checkpoint_revision_or_local_hash",
    "algorithm_family": "diffusion",
    "role": "local_edit",
    "access_mode": "local_weights",
    "collection_period": {
      "start": "2026-06-25",
      "end": "2026-06-25"
    },
    "rights_review_ref": "rights_or_model_terms_ref"
  }
]
```

GIMP、Krita、Affinity Photo、Photoshop、Lightroom 或移动端原生编辑器等人工软件 workflow 必须记录为 tool 或 application workflow。除非确实由 AI 模型执行编辑，否则不能表示为 AI editor。

## 8. Manifest 契约

### 8.1 单来源局部 AI 编辑

```json
{
  "schema_version": "provenance_chain_v1",
  "sample_id": "sample_000001_local_ai_edit_0001",
  "root_source_ids": ["root_000001"],
  "source_branches": null,
  "parent_sample_id": "sample_000001",
  "parent_asset_hashes": ["sha256:parent"],
  "output_asset_hash": "sha256:output",
  "decoded_pixel_hash": "sha256:decoded_pixels",
  "split": "train",
  "recipe_id": "local_ai_inpaint_sdxl_v1",
  "label_status": "controlled_complete",
  "initial_digital_event": "physical_to_digital_camera_capture",
  "last_acquisition_event": "none",
  "chain_events": [
    {
      "event_type": "local_ai_edit",
      "event_kind": "manipulation_or_processing",
      "order": 1,
      "scope": "local",
      "semantic_change_degree": "medium",
      "mask_path": "outputs/masks/sample_000001_ai_edited.png",
      "operation_registry_ref": "local_diffusers_inpaint_sdxl_001",
      "parameters": {
        "prompt_family": "object_replace",
        "seed": 18421,
        "preserve_parent_outside_mask": true
      }
    }
  ],
  "dense_masks": {
    "ai_origin_region": "outputs/masks/sample_000001_ai_origin.png",
    "ai_edited_region": "outputs/masks/sample_000001_ai_edited.png",
    "spliced_region": null,
    "source_region_id": null,
    "uncertain_region": null
  },
  "registry_refs": {
    "generator_editor_ids": ["local_diffusers_inpaint_sdxl_001"],
    "tool_ids": [],
    "device_ids": [],
    "platform_workflow_ids": []
  },
  "rights_record_ids": ["rights_000001"],
  "secondary_context": {
    "content_family": "optional",
    "claim_context": "optional"
  }
}
```

### 8.2 人工局部修图 hard negative

```json
{
  "schema_version": "provenance_chain_v1",
  "sample_id": "sample_000001_manual_retouch_0001",
  "parent_sample_id": "sample_000001",
  "parent_asset_hashes": ["sha256:parent"],
  "output_asset_hash": "sha256:output",
  "split": "train",
  "recipe_id": "manual_heal_retouch_v1",
  "label_status": "controlled_complete",
  "initial_digital_event": "digital_to_digital_file_export",
  "last_acquisition_event": "none",
  "chain_events": [
    {
      "event_type": "manual_local_retouch",
      "event_kind": "manipulation_or_processing",
      "order": 1,
      "scope": "local",
      "semantic_change_degree": "low",
      "mask_path": "outputs/masks/sample_000001_manual_retouch.png",
      "operation_registry_ref": "gimp_heal_brush_workflow_v1",
      "parameters": {
        "tool_family": "heal_or_clone",
        "operator_ref": "local_operator_alias"
      }
    }
  ],
  "dense_masks": {
    "ai_origin_region": null,
    "ai_edited_region": null,
    "spliced_region": null,
    "source_region_id": null,
    "uncertain_region": null
  },
  "manual_retouch_mask": "outputs/masks/sample_000001_manual_retouch.png",
  "registry_refs": {
    "generator_editor_ids": [],
    "tool_ids": ["gimp_heal_brush_workflow_v1"],
    "device_ids": [],
    "platform_workflow_ids": []
  }
}
```

顶层 `manual_retouch_mask` 是审计便利字段，不能替代 `chain_events[].mask_path`。

### 8.3 多来源合成

```json
{
  "schema_version": "provenance_chain_v1",
  "sample_id": "sample_000001_composite_0001",
  "root_source_ids": ["root_background", "root_insert"],
  "source_branches": [
    {
      "source_id": "background",
      "root_source_id": "root_background",
      "parent_asset_hash": "sha256:background",
      "initial_digital_event": "physical_to_digital_camera_capture"
    },
    {
      "source_id": "inserted_object",
      "root_source_id": "root_insert",
      "parent_asset_hash": "sha256:insert",
      "initial_digital_event": "model_to_digital_ai_generation"
    }
  ],
  "parent_asset_hashes": ["sha256:background", "sha256:insert"],
  "output_asset_hash": "sha256:output",
  "split": "train",
  "recipe_id": "alpha_composite_insert_object_v1",
  "label_status": "controlled_complete",
  "initial_digital_event": "physical_to_digital_camera_capture",
  "last_acquisition_event": "none",
  "chain_events": [
    {
      "event_type": "splicing_or_compositing",
      "event_kind": "manipulation_or_processing",
      "order": 1,
      "scope": "local",
      "semantic_change_degree": "medium",
      "mask_path": "outputs/masks/sample_000001_spliced.png",
      "operation_registry_ref": "pillow_alpha_composite_v1",
      "parameters": {
        "blend_mode": "normal",
        "geometric_transform": "recorded_in_build_ledger"
      }
    }
  ],
  "dense_masks": {
    "ai_origin_region": "outputs/masks/sample_000001_ai_origin.png",
    "ai_edited_region": null,
    "spliced_region": "outputs/masks/sample_000001_spliced.png",
    "source_region_id": "outputs/source_region_ids/sample_000001_source_region_id.png",
    "uncertain_region": null
  },
  "registry_refs": {
    "generator_editor_ids": ["insert_source_generator_id_if_applicable"],
    "tool_ids": ["pillow_alpha_composite_v1"],
    "device_ids": [],
    "platform_workflow_ids": []
  }
}
```

对于扁平化单输出样本，`initial_digital_event` 可以代表主导/背景分支，同时由 `source_branches` 保留完整来源图。如果发布版本为合成图选择其他约定，该约定必须冻结在数据集 release notes 中并保持一致。

## 9. Build Ledger

`build_ledger.jsonl` 是每次样本尝试的审计轨迹，可以包含不暴露给训练的字段。

每条记录必须包含：

```json
{
  "schema_version": "local_edit_build_ledger_v1",
  "run_id": "uuid",
  "attempt_id": "uuid",
  "sample_id": "sample_000001_local_ai_edit_0001",
  "parent_sample_ids": ["sample_000001"],
  "parent_asset_hashes": ["sha256:parent"],
  "input_paths": ["path/to/input.png"],
  "output_path": "outputs/images/sample.png",
  "mask_paths": ["outputs/masks/sample_ai_edited.png"],
  "recipe_id": "local_ai_inpaint_sdxl_v1",
  "operation_registry_refs": ["local_diffusers_inpaint_sdxl_001"],
  "random_seed": 18421,
  "parameters": {},
  "started_at_utc": "2026-06-25T00:00:00Z",
  "completed_at_utc": "2026-06-25T00:00:10Z",
  "status": "completed | rejected | failed",
  "rejection_reason": null
}
```

失败和被拒绝的尝试应保留在 ledger 中，但不得作为可训练的 `controlled_complete` 样本出现在 `local_edit_samples.jsonl`。

## 10. QA 门槛

### 10.1 必需自动检查

输出 manifest row 之前，runner 必须验证：

- 输出图像存在且可解码
- 输出文件哈希和 decoded pixel hash 已计算
- 输出尺寸已记录
- 父级哈希验证通过
- 输出路径此前不存在，除非显式设置 `--overwrite`
- 每个事件都有 `event_type`、`event_kind`、`order`、`scope`、`semantic_change_degree`、`mask_path` 和 `operation_registry_ref`
- event type 属于现有 label vocabulary
- 每个需要 mask 的 local event 都有对应 mask 文件
- mask 尺寸与输出图像尺寸一致，或存在记录好的 transform 可映射到输出尺寸
- mask 非空，除非 recipe 明确允许 empty control
- mask 面积位于 recipe 阈值范围内
- 没有发生跨 split 父来源组合
- rights records 允许该衍生样本
- detector-facing 输出文件名不编码 `ai`、`edit`、`splice`、`manual`、`retouch`、`fake` 或 generator family 等标签信息

### 10.2 局部性检查

对于 `local_ai_edit` 和 `manual_local_retouch`：

1. 如果 editor 输出整张图，runner 应使用因果 mask 将编辑结果合成回父图，并保留 mask 外的父图像像素。
2. 如果无法保留 mask 外像素，recipe 必须扩展 mask 以覆盖所有受影响像素，或将不可靠区域放入 `uncertain_region`。
3. QA diff 可以确认大部分变化发生在因果区域内，但 diff heuristic 的失败本身不能定义标签。

### 10.3 人工复核

Pilot run 中，每个输出样本都应获得轻量人工 QA 状态：

```text
accepted
accepted_with_notes
rejected_broken_output
rejected_bad_mask
rejected_rights_or_safety
```

复核应检查：

- 可见输出没有损坏
- 局部编辑出现在预期区域内
- mask 大致对应预期操作
- manual retouch 明确是非 AI 操作
- 敏感身份或文档编辑没有进入 pilot 输出
- semantic change degree 合理

人工复核不能补造缺失的因果 mask。

## 11. Label Status 规则

只有满足以下条件时，才允许标为 `controlled_complete`：

1. 所有父级锚点已知或被显式受控。
2. 所有已执行操作均被记录。
3. 每个需要 dense supervision 的 local operation 都有有效因果 mask。
4. 输出哈希和 decoded pixel hash 已记录。
5. rights 与 safety gates 均通过。
6. split inheritance 有效。

`verified_partial` 保留给部分验证的自然或外部样本。Local editing runner 通常应拒绝不完整的受控衍生样本，而不是将其降级为 `verified_partial`。

`unknown` 只能用于允许的 partial-evaluation 切片中确实未知的事实，不能用来掩盖受控 local edits 中缺失的 runner 元数据。

## 12. 下游兼容性

### 12.1 Platform transmission

当 local-edited 样本进入 `internet_transmissions/` 时，platform probe panel 可以将其 content origin 标为：

```text
locally_edited
```

下游平台输出必须保留上游链路并追加：

```json
{
  "event_type": "platform_reencoding",
  "event_kind": "manipulation_or_processing",
  "order": "next",
  "scope": "global",
  "semantic_change_degree": "none",
  "mask_path": null,
  "operation_registry_ref": "platform_workflow_id"
}
```

Platform transmission 不创建新的 local mask。如果没有几何变化，现有 mask 原样向后传递；如果尺寸改变，则通过记录的 resize/crop 几何进行变换。

### 12.2 Resize、crop、recompression

对于下游 `resize_or_crop`：

- 图像几何变换必须记录
- 所有既有 dense masks 必须用同一几何变换同步变换
- 二值和实例 mask 使用 nearest-neighbor interpolation
- soft mask 使用 recipe 定义的 interpolation policy

对于下游 `digital_recompression`：

- 图像字节和 decoded pixels 会改变
- dense masks 通常不改变
- chain 追加 `digital_recompression`

### 12.3 Recapture

如果 local-edited 输出后续被打印、显示、拍照、扫描或截图，recapture workflows 必须遵守现有 mask propagation 和 registration gates。如果配准失败，样本可以保留全局链路标签，但不能把不可靠 dense mask 继续作为真值。

## 13. MVP 实现范围

第一版实现应以小规模、可审计 pilot 为目标：

1. 从 `provenance_chain_v1` JSONL manifest 读取父级 rows。
2. 验证父级哈希和 split 继承。
3. 生成或加载简单因果 masks。
4. 产生以下任一类型：
   - 确定性 local blur/paint/heal-style hard negative，标为 `manual_local_retouch`
   - 确定性 alpha composite，标为 `splicing_or_compositing`
   - local AI inpainting，标为 `local_ai_edit`，但仅在模型和权利审查就绪后启用
5. 写出图像、mask、manifest row、build ledger 和 QA summary。
6. 扩展前先在 5-10 个样本上运行 smoke test。

推荐的第一个非 AI smoke target：

```text
digital export PNG parent
  -> deterministic alpha composite or manual local retouch
  -> local_edit_samples.jsonl
```

推荐的第一个 AI smoke target：

```text
camera or export parent
  -> preselected binary mask
  -> local inpainting editor
  -> preserve parent outside mask
  -> local_edit_samples.jsonl
```

## 14. 验收标准

当满足以下条件时，local editing run 可以交给 pilot 下游使用：

- `local_edit_samples.jsonl` 通过 manifest contract 校验
- 每个可训练 row 都有 `schema_version = provenance_chain_v1`
- 每个 local AI row 都有 `local_ai_edit` 和 `dense_masks.ai_edited_region`
- 每个 manual local retouch row 都有 `manual_local_retouch`，且事件中带有因果 operation mask
- 每个 composite row 都有 `splicing_or_compositing` 和 `dense_masks.spliced_region`
- 每个输出都有 `output_asset_hash` 和 `decoded_pixel_hash`
- 所有父级哈希均验证通过
- split inheritance report 中有零个违规
- QA summary 报告 accepted/rejected 数量和 rejection reasons
- detector-facing 图像路径不泄漏标签或 generator/editor 名称
