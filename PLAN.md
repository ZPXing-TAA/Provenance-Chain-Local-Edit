# Local Editing Workflow 总体计划

**Date:** 2026-06-25  
**Status:** pilot implementation plan  
**Paired spec:** `local_editing_workflow/SPEC.md`

本文档给出 local editing 阶段的落地路线。核心原则是：先建立可审计的因果 mask 体系，再用这些 mask 执行本地编辑或合成。所有输出必须继续使用现有 `provenance_chain_v1` 标签体系，不引入新的顶层类别。

## 1. 总体目标

Local editing workflow 接收已有来源锚点的父图像，产出带完整审计记录的 child artifact：

```text
parent image + parent manifest
  -> causal mask
  -> local retouch / compositing / local AI edit
  -> child image + child manifest + dense masks + QA report
```

必须保证：

- 父图像不被改写。
- 父级 `initial_digital_event` 通常保持不变。
- 本地编辑只追加到 `chain_events`。
- 受控局部事件必须有因果 mask。
- mask 先于编辑冻结、哈希、登记，不能从编辑后的差分图反推真值。
- 输出文件名和 detector-facing 路径不泄漏标签、recipe 或模型名称。

## 2. 阶段路线

### Phase 0: 冻结标签和目录契约

当前已完成 `SPEC.md` 初版，后续实现按它执行。

需要确认的最小契约：

- `local_ai_edit`：需要 `dense_masks.ai_edited_region`。
- `manual_local_retouch`：需要操作 mask 作为 hard negative 的因果区域。
- `splicing_or_compositing`：需要 `dense_masks.spliced_region`，多来源时还需要 `source_region_id`。
- `global_ai_regeneration` 不放入 MVP local-editing runner。
- 没有可靠 mask 的局部编辑不得标为 `controlled_complete`。

产物：

```text
local_editing_workflow/SPEC.md
```

### Phase 1: 建立 mask ledger

先把 mask 当成第一等资产管理，而不是编辑脚本的临时中间文件。

新增：

```text
local_editing_workflow/
  runs/<run-id>/
    masks_manifest.jsonl
    outputs/masks/
    qa/mask_validation.jsonl
```

每条 mask 记录建议包含：

```json
{
  "schema_version": "local_edit_mask_v1",
  "mask_id": "mask_000001",
  "parent_sample_id": "sample_000001",
  "parent_asset_hash": "sha256:...",
  "mask_source": "synthetic_blob | alpha_channel | sam_assisted | manual_selection",
  "mask_path": "outputs/masks/mask_000001.png",
  "mask_asset_hash": "sha256:...",
  "coordinate_space": "parent_image_pixels",
  "area_fraction": 0.08,
  "bbox_xywh": [120, 240, 180, 140],
  "model_or_tool_ref": null,
  "prompt_type": null,
  "qa_status": "accepted"
}
```

最小验证：

- mask 文件存在。
- mask 是 PNG。
- mask 尺寸匹配父图像。
- mask 非空。
- mask 面积在 recipe 阈值内，初始建议 `0.01 <= area_fraction <= 0.30`。
- mask 哈希可复验。

### Phase 2: 先做 synthetic masks

Synthetic masks 用于最快打通工程链路。它们不是为了模拟所有真实编辑选区，而是为了验证 manifest、hash、QA、split 和下游传播。

支持策略：

- rectangle
- ellipse
- polygon
- brush blob
- multi-blob
- text-block rectangle，适合 born-digital export

生成规则：

- 使用固定 seed。
- 记录 mask strategy、参数和随机种子。
- 避免极小区域、整图区域、只贴边区域。
- 每张父图最多先生成 1-3 个候选 mask。

第一批目标：

```text
50 parent images
-> 100 synthetic masks
-> masks_manifest.jsonl
```

### Phase 3: 实现非 AI MVP runner

先不接 AI 模型，优先做可复现的非 AI 本地编辑。

#### 3.1 `manual_local_retouch`

目标：构造非 AI 局部编辑 hard negatives。

可选操作：

- mask 内 blur
- mask 内 sharpen
- mask 内 denoise-like smoothing
- mask 内 median fill
- mask 内 sampled color paint
- mask 内 simple heal-like fill

Manifest 追加：

```json
{
  "event_type": "manual_local_retouch",
  "event_kind": "manipulation_or_processing",
  "order": 1,
  "scope": "local",
  "semantic_change_degree": "low",
  "mask_path": "outputs/masks/mask_000001.png",
  "operation_registry_ref": "local_manual_retouch_runner_v1"
}
```

#### 3.2 `splicing_or_compositing`

目标：构造来源明确的局部合成样本。

输入：

```text
background parent image
foreground image with alpha channel
alpha mask
placement transform
```

输出 dense masks：

- `spliced_region`: alpha 所覆盖区域。
- `source_region_id`: 多来源实例图。
- `ai_origin_region`: 如果 foreground 是 AI 来源，则使用同一 alpha 区域或其变换结果。

Manifest 追加：

```json
{
  "event_type": "splicing_or_compositing",
  "event_kind": "manipulation_or_processing",
  "order": 1,
  "scope": "local",
  "semantic_change_degree": "medium",
  "mask_path": "outputs/masks/spliced_mask_000001.png",
  "operation_registry_ref": "local_alpha_composite_runner_v1"
}
```

第一批目标：

```text
50 parent images
-> 50 manual_local_retouch samples
-> 50 splicing_or_compositing samples
-> local_edit_samples.jsonl
```

### Phase 4: 加入 alpha mask asset flow

Alpha mask 是合成时最干净的因果 mask 来源。

实现内容：

- 接收透明 PNG foreground。
- 从 alpha channel 提取 `spliced_region`。
- 记录 foreground asset hash。
- 记录 placement transform。
- 生成 `source_region_id`。
- 如果 foreground 是 AI 生成或 AI 来源，填充 `ai_origin_region`。

需要避免：

- 只保存最终合成图而丢掉 alpha。
- 用合成后差分图替代 alpha。
- 让 foreground 文件名泄漏 AI 或标签信息到 detector-facing 输出路径。

### Phase 5: SAM-assisted mask queue

SAM/SAM2/SAM3 适合作为选区助手，不适合作为无人工确认的真值 oracle。

推荐流程：

```text
parent image
  -> SAM proposes candidate masks
  -> automatic area/shape filtering
  -> human accept/refine/reject
  -> freeze accepted mask
  -> hash + register
  -> downstream edit
```

Mask source:

```text
sam_assisted
```

需要记录：

- SAM family/version 或 local checkpoint hash。
- prompt type，例如 points、box、text、auto mask。
- prompt 参数或引用。
- 候选 mask 排名或选择原因。
- 人工 QA 状态。

过滤建议：

- 面积小于 1% 的 mask 暂时丢弃。
- 面积大于 30% 的 mask 暂时丢弃。
- 过度贴边的 mask 暂时丢弃。
- 细碎连通域过多的 mask 暂时进入人工复核。
- 与已有 mask 过度重叠的候选去重。

第一批目标：

```text
100 parent images
-> SAM candidate masks
-> 100 accepted masks
-> masks_manifest.jsonl
```

### Phase 6: 接入 local AI edit

等 mask ledger、非 AI runner 和 QA 稳定后，再接 AI inpainting。

推荐链路：

```text
parent image
  -> frozen causal mask
  -> local inpainting editor
  -> composite edited region back onto parent by mask
  -> child image
  -> chain_events += local_ai_edit
```

关键规则：

- AI 编辑使用已冻结 mask。
- 如果模型输出整图，runner 必须用 mask 把编辑区域贴回父图，保留 mask 外父图像像素。
- 如果 mask 外不可避免发生变化，必须扩大 mask 或写入 `uncertain_region`。
- 无法保证局部因果区域的结果不能标为 `local_ai_edit`。

Manifest 追加：

```json
{
  "event_type": "local_ai_edit",
  "event_kind": "manipulation_or_processing",
  "order": 1,
  "scope": "local",
  "semantic_change_degree": "medium",
  "mask_path": "outputs/masks/mask_000001.png",
  "operation_registry_ref": "local_ai_editor_registry_id"
}
```

第一批目标：

```text
50 accepted masks
-> 50 local_ai_edit samples
-> human QA
```

### Phase 7: Mask propagation

Local editing 输出进入下游后，mask 必须随链路传播。

规则：

| Downstream Event | Mask 处理 |
|---|---|
| `digital_recompression` | mask 不变 |
| `resize_or_crop` | mask 使用同一几何变换，binary/instance mask 用 nearest-neighbor |
| `platform_reencoding` | 若仅重编码则 mask 不变；若平台 resize/crop，则按测得几何变换 |
| `digital_to_physical_print` | mask 随打印资产记录 |
| recapture | 只有配准通过后才保留 dense mask |

如果几何配准或平台变换无法可靠确定：

- 保留全局 chain labels。
- 将不可靠区域写入 `uncertain_region`。
- 不把失配 mask 用作 dense ground truth。

## 3. 目录结构建议

```text
local_editing_workflow/
  SPEC.md
  PLAN.md
  recipes/
    local_edit_recipes.yaml
  registries/
    operations.json
    editors.json
    rights.jsonl
  runs/
    <run-id>/
      run_manifest.json
      masks_manifest.jsonl
      build_ledger.jsonl
      inputs/
        source_queue.jsonl
        foreground_queue.jsonl
      outputs/
        images/
        masks/
        source_region_ids/
      manifests/
        local_edit_samples.jsonl
      qa/
        mask_validation.jsonl
        validation.jsonl
        summary.json
        review_sheet.csv
```

## 4. 实现顺序

### Milestone 1: Mask ledger and synthetic masks

任务：

- 写 `masks_manifest.jsonl` schema。
- 实现 synthetic mask generator。
- 计算 mask hash、area fraction、bbox。
- 输出 mask QA summary。

验收：

- 100 个 synthetic masks。
- 全部可复验哈希。
- 全部尺寸匹配父图像。
- mask 面积分布报告可读。

### Milestone 2: Manual retouch runner

任务：

- 读取 parent manifest。
- 读取 accepted masks。
- 在 mask 内执行 deterministic non-AI edit。
- 写 `manual_local_retouch` manifest rows。

验收：

- 50 个 `manual_local_retouch` 样本。
- `chain_events[].mask_path` 全部存在。
- 父哈希验证通过。
- 输出图像可解码。

### Milestone 3: Alpha compositing runner

任务：

- 接收 foreground PNG。
- 提取 alpha mask。
- 合成到 background。
- 写 `splicing_or_compositing` manifest rows。
- 生成 `source_region_id`。

验收：

- 50 个 `splicing_or_compositing` 样本。
- 每个样本有 `spliced_region`。
- 多来源样本有 `source_branches` 和 `source_region_id`。

### Milestone 4: SAM-assisted masks

任务：

- 批量生成 SAM candidate masks。
- 自动过滤候选。
- 输出人工 review sheet。
- 接受后的 mask 进入 mask ledger。

验收：

- 100 个 accepted `sam_assisted` masks。
- 每个 mask 有 model/tool ref。
- 每个 mask 有 QA 状态。

### Milestone 5: Local AI edit runner

任务：

- 使用 accepted masks 执行 local inpainting。
- 将编辑区域按 mask 合成回父图。
- 写 `local_ai_edit` manifest rows。
- 记录 editor registry refs 和参数。

验收：

- 50 个 `local_ai_edit` 样本。
- 每个样本有 `dense_masks.ai_edited_region`。
- mask 外父像素保留策略可审计。
- 人工 QA 通过率达到 pilot 阈值。

### Milestone 6: Downstream handoff

任务：

- 生成 `upload_queue.jsonl` 或 platform probe source queue。
- 标记 content origin 为 `locally_edited`。
- 验证下游追加 `platform_reencoding` 后仍保留上游 chain。
- 验证 resize/crop 后 mask propagation。

验收：

- 下游 manifest 保留 local editing chain。
- mask propagation 结果尺寸正确。
- 无 split 泄漏。

## 5. QA 门槛

每个 run 必须输出：

```text
qa/
  mask_validation.jsonl
  validation.jsonl
  summary.json
  review_sheet.csv
```

最小自动检查：

- 父文件存在。
- 父哈希匹配。
- 输出图像存在且可解码。
- 输出哈希和 decoded pixel hash 已记录。
- mask 文件存在。
- mask 非空。
- mask 尺寸匹配。
- mask 面积在阈值内。
- local event 的 `mask_path` 不为空。
- split 继承有效。
- rights gate 通过。
- detector-facing 路径不泄漏标签。

人工复核：

- 输出是否破损。
- 编辑是否在预期区域。
- mask 是否大致覆盖操作区域。
- `manual_local_retouch` 是否明确非 AI。
- `local_ai_edit` 是否未出现明显 mask 外改动。
- 是否存在敏感身份或文档风险。
- `semantic_change_degree` 是否合理。

## 6. 首批 pilot 配额建议

```text
synthetic masks: 100
manual_local_retouch: 50
splicing_or_compositing: 50
sam_assisted masks: 100 accepted
local_ai_edit: 50
```

总计第一轮 edited outputs：

```text
150 local editing samples
```

其中：

- 100 个非 AI hard negative 或合成样本用于先跑通工程链路。
- 50 个 local AI edit 样本用于验证 AI 编辑接入。

## 7. 风险与处理

| 风险 | 处理 |
|---|---|
| SAM 自动 mask 不稳定 | 只作为候选生成，必须 human accept/refine |
| AI editor 改动 mask 外区域 | 用 mask 合成回父图；无法处理时扩大 mask 或拒绝样本 |
| synthetic mask 不够真实 | 只用于工程 smoke 和初期 hard negative，不作为长期唯一来源 |
| alpha foreground 来源不清 | foreground 必须有 rights 和 source branch |
| 多来源合成 split 泄漏 | 所有 source branches 必须同 split |
| 文件名泄漏标签 | detector-facing 输出使用 opaque sample id |
| 事后差分被误当真值 | 差分只用于 QA，不进入 dense ground truth |

## 8. 下一步

建议马上做 Milestone 1 和 Milestone 2：

```text
1. masks_manifest.jsonl schema
2. synthetic mask generator
3. manual_local_retouch deterministic runner
4. 5-10 sample smoke test
```

这条路最短，可以最快验证 `SPEC.md` 是否足够可执行，再决定 SAM 和 AI inpainting 的接入细节。

