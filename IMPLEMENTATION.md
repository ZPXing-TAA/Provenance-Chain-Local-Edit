# Local Editing Workflow Implementation Guide

**Date:** 2026-06-25  
**Status:** Milestone 1-2 complete (synthetic masks + manual_local_retouch runner)  
**Purpose:** Document the implementation of the three-step foundation for local editing workflow

---

## Overview

This implementation completes the foundation for `local_editing_workflow/` as specified in SPEC.md and PLAN.md:

1. **Step 1:** Backfill pilot_export manifests to full `provenance_chain_v1` schema
2. **Step 2:** Shared pixel hash utility with `srgba8-exif-transposed-v1` normalization
3. **Step 3:** Synthetic mask generator + manual_local_retouch runner + 5-sample smoke test

All three steps produce auditable, hash-verified, QA-gated outputs that conform to the project's provenance chain contract.

---

## Problem Context

### What Was Blocking Local Editing?

The `pilot_export_workflow/` generated 1000 born-digital export samples, but their manifests were missing fields required by `local_editing_workflow/SPEC.md §4` (parent manifest validation):

**Missing fields:**
- `label_status` — local editing requires `controlled_complete` parents
- `split` — local editing inherits parent split (SPEC §4.3)
- `root_source_ids` — required for provenance graph
- `dense_masks` — null object for non-AI samples
- `registry_refs` — tool/device/platform references
- `rights_record_ids`, `c2pa_manifest_ref`, `secondary_context`

**Algorithm mismatch:**
- `decoded_pixel_hash` in pilot_export used `rgba8-width-height-bytes-v0` (no EXIF transpose, no ICC handling)
- `internet_transmissions/SPEC.md §9.1` requires `srgba8-exif-transposed-v1`
- Cross-workflow hash verification would fail

**Label leakage:**
- `html_path` field revealed construction method (HTML→PNG rasterization)
- SPEC §10.1: detector-facing paths must not encode origin labels

---

## Implementation Architecture

### File Structure

```
pilot_export_workflow/
  backfill_manifests.py       # Step 1: migrate old manifests to v2
  generated_pilot_v2_1000/
    manifests/
      samples.jsonl             # old schema (missing fields)
      samples_v2.jsonl          # ← backfilled, ready for local editing

local_editing_workflow/
  pixel_hash.py                 # Step 2: canonical pixel hash utility
  mask_generator.py             # Step 3a: synthetic mask generation
  manual_retouch_runner.py      # Step 3b: manual_local_retouch runner
  registries/
    operations.json             # Operation registry per SPEC §7.1
  runs/
    <run-id>/
      masks_manifest.jsonl      # Phase 1 output (PLAN §Phase 1)
      build_ledger.jsonl        # Audit trail (SPEC §9)
      outputs/
        images/NNNNNN.png       # Opaque filenames (no label leakage)
        masks/mask_NNNNNN.png   # Binary 8-bit grayscale PNG
      manifests/
        local_edit_samples.jsonl # provenance_chain_v1 training manifest
      qa/
        mask_validation.jsonl
        validation.jsonl
        summary.json
```

---

## Step 1: Backfill Manifests

### `backfill_manifests.py`

**Purpose:** Add missing `provenance_chain_v1` fields to pilot_export manifests.

**Key decisions:**

1. **Split assignment:** Deterministic 80/10/10 split by sample index
   - `index % 10 < 8` → train
   - `index % 10 == 8` → validation
   - `index % 10 == 9` → controlled_test

2. **Root source IDs:** Born-digital exports are their own root
   - `root_{output_asset_hash_hex[:16]}`

3. **Label status:** All pilot exports are `controlled_complete` (fully controlled generation)

4. **Registry refs:** Playwright Chromium is the rendering tool

5. **Remove training leakage:** `html_path`, `ai_inference_used`, `external_assets_used`, `non_ai_generation` excluded from training manifests

6. **Pixel hash version:** Old algorithm documented as `rgba8-width-height-bytes-v0` (honest about what was computed)

**Usage:**

```bash
cd pilot_export_workflow
python3 backfill_manifests.py \
  --input  generated_pilot_v2_1000/manifests/samples.jsonl \
  --output generated_pilot_v2_1000/manifests/samples_v2.jsonl
```

**Output:**
```
Backfilled 1000 records → generated_pilot_v2_1000/manifests/samples_v2.jsonl
  controlled_test: 100
  train: 800
  validation: 100
```

**Verification:**

```bash
# Check one backfilled record
jq . generated_pilot_v2_1000/manifests/samples_v2.jsonl | head -50
```

Expected fields: `schema_version`, `label_status`, `split`, `root_source_ids`, `dense_masks`, `registry_refs`, etc.

---

## Step 2: Pixel Hash Utility

### `pixel_hash.py`

**Purpose:** Canonical pixel hash matching `internet_transmissions/SPEC.md §9.1`.

**Algorithm: `srgba8-exif-transposed-v1`**

1. Apply EXIF orientation correction (`ImageOps.exif_transpose`)
2. Convert embedded ICC profile to sRGB (via `ImageCms`)
3. Convert to 8-bit RGBA
4. Hash: `width (4 bytes BE) || height (4 bytes BE) || RGBA bytes`

**Why this matters:**

- Playwright PNG outputs (no EXIF, sRGB) → equivalent to old algorithm
- Camera HEIC/JPEG inputs (with EXIF, ICC) → correct orientation and color space
- Cross-workflow hash verification works (local_editing → internet_transmissions)

**API:**

```python
from pixel_hash import decoded_pixel_hash_v1, sha256_file

hash_str, version = decoded_pixel_hash_v1(Path("image.png"))
# Returns: ("sha256:abcd...", "srgba8-exif-transposed-v1")

file_hash = sha256_file(Path("image.png"))
# Returns: "sha256:1234..."
```

**ICC handling:** If ICC conversion fails (corrupt profile, missing lcms), falls back to direct RGBA conversion.

---

## Step 3: Mask Generator + Manual Retouch Runner

### 3a. `mask_generator.py`

**Purpose:** Generate synthetic binary masks for parent images.

**Mask shapes:**
- Ellipse (smooth edge, oval/circle)
- Rectangle (hard edge, box)
- Blob (two overlapping ellipses → irregular shape)

**Constraints (PLAN §Phase 2):**
- Area fraction: 0.01 ≤ `area_fraction` ≤ 0.30
- Edge padding: 10% margin from image edges
- Non-empty: retry up to 8 times if outside area range

**Output: `masks_manifest.jsonl`**

Per PLAN §Phase 1, each record contains:

```json
{
  "schema_version": "local_edit_mask_v1",
  "mask_id": "mask_000001",
  "parent_sample_id": "sample_000001",
  "parent_asset_hash": "sha256:...",
  "mask_source": "synthetic_blob",
  "mask_path": "outputs/masks/mask_000001.png",
  "mask_asset_hash": "sha256:...",
  "coordinate_space": "parent_image_pixels",
  "area_fraction": 0.08,
  "bbox_xywh": [120, 240, 180, 140],
  "shape_type": "ellipse",
  "random_seed": 20260625,
  "qa_status": "accepted"
}
```

**QA:** `qa/mask_validation.jsonl` checks:
- File exists
- Is PNG
- Area in range [0.01, 0.30]
- Non-empty

**Usage:**

```bash
cd local_editing_workflow
RUN_ID=$(python3 -c "import uuid; print(uuid.uuid4())")
mkdir -p runs/$RUN_ID

python3 mask_generator.py \
  --parent-manifest ../pilot_export_workflow/generated_pilot_v2_1000/manifests/samples_v2.jsonl \
  --parent-dir      ../pilot_export_workflow/generated_pilot_v2_1000 \
  --run-dir         runs/$RUN_ID \
  --count           5 \
  --seed            20260625
```

**Output:**
```
Generated 5 masks → runs/<run-id>/masks_manifest.jsonl
QA: 5/5 passed → runs/<run-id>/qa/mask_validation.jsonl
```

---

### 3b. `manual_retouch_runner.py`

**Purpose:** Apply non-AI local edits inside masks, producing `controlled_complete` training samples.

**Operations (SPEC §2.2):**

1. **`median_filter`** (operation_registry_ref: `local_median_filter_v1`)
   - Applies `PIL.ImageFilter.MedianFilter(size=9)` inside mask
   - Preserves parent pixels outside mask via `Image.composite(filtered, parent, mask)`
   - Hard negative: no AI involved

2. **`clone_patch`** (operation_registry_ref: `local_clone_patch_v1`)
   - Copies texture patch from non-overlapping region of same image
   - ±4px translation jitter for variation
   - Simulates Photoshop clone-stamp behavior
   - Falls back to median_filter if no non-overlapping region found

**Key design (SPEC §10.2):**

- Mask-outside pixels **must** be preserved exactly (enforced by `Image.composite`)
- Output filename is opaque (`NNNNNN.png`), not `sample_000001_manual_retouch_0001.png`
- `sample_id` in manifest CAN be descriptive (it's metadata), but `output_path` must not leak labels

**Output: `local_edit_samples.jsonl`**

Full `provenance_chain_v1` records per SPEC §8.2:

```json
{
  "schema_version": "provenance_chain_v1",
  "sample_id": "sample_000001_manual_retouch_0001",
  "parent_sample_id": "sample_000001",
  "root_source_ids": ["root_..."],
  "parent_asset_hashes": ["sha256:..."],
  "output_asset_hash": "sha256:...",
  "decoded_pixel_hash": "sha256:...",
  "pixel_hash_version": "srgba8-exif-transposed-v1",
  "split": "train",
  "label_status": "controlled_complete",
  "initial_digital_event": "digital_to_digital_file_export",
  "last_acquisition_event": "none",
  "chain_events": [{
    "event_type": "manual_local_retouch",
    "event_kind": "manipulation_or_processing",
    "order": 1,
    "scope": "local",
    "semantic_change_degree": "low",
    "mask_path": "outputs/masks/mask_000001.png",
    "operation_registry_ref": "local_median_filter_v1",
    "parameters": {}
  }],
  "dense_masks": {
    "ai_origin_region": null,
    "ai_edited_region": null,
    "spliced_region": null,
    "source_region_id": null,
    "uncertain_region": null
  },
  "manual_retouch_mask": "outputs/masks/mask_000001.png",
  "registry_refs": {
    "generator_editor_ids": [],
    "tool_ids": ["local_median_filter_v1"],
    "device_ids": [],
    "platform_workflow_ids": []
  },
  "output_path": "outputs/images/000001.png",
  "output_format": "png"
}
```

**Build ledger:** `build_ledger.jsonl` (SPEC §9)

Audit trail with per-attempt records:

```json
{
  "schema_version": "local_edit_build_ledger_v1",
  "run_id": "uuid",
  "attempt_id": "uuid",
  "sample_id": "sample_000001_manual_retouch_0001",
  "parent_sample_ids": ["sample_000001"],
  "parent_asset_hashes": ["sha256:..."],
  "input_paths": ["path/to/parent.png"],
  "output_path": "outputs/images/000001.png",
  "mask_paths": ["outputs/masks/mask_000001.png"],
  "recipe_id": "manual_local_retouch_smoke_v1",
  "operation_registry_refs": ["local_median_filter_v1"],
  "operation_type": "median_filter",
  "random_seed": 20260626,
  "output_asset_hash": "sha256:...",
  "decoded_pixel_hash": "sha256:...",
  "pixel_hash_version": "srgba8-exif-transposed-v1",
  "started_at_utc": "2026-06-25T00:00:00Z",
  "completed_at_utc": "2026-06-25T00:00:05Z",
  "status": "completed",
  "rejection_reason": null
}
```

**QA validation:** `qa/validation.jsonl` (SPEC §10.1)

Per-sample checks:
- Output exists and is decodable
- Has `output_asset_hash` and `decoded_pixel_hash`
- `chain_events` not empty
- `chain_events[0].mask_path` present
- `label_status == "controlled_complete"`
- Split inherited from parent
- Output path has no leak keywords (`ai`, `edit`, `manual`, etc.)

**Usage:**

```bash
cd local_editing_workflow
python3 manual_retouch_runner.py \
  --parent-manifest ../pilot_export_workflow/generated_pilot_v2_1000/manifests/samples_v2.jsonl \
  --parent-dir      ../pilot_export_workflow/generated_pilot_v2_1000 \
  --run-dir         runs/$RUN_ID \
  --count           5 \
  --seed            20260625
```

**Output:**
```
✓ Build ledger: 5 attempts → runs/<run-id>/build_ledger.jsonl
✓ Manifests: 5 samples → runs/<run-id>/manifests/local_edit_samples.jsonl
✓ QA: 5/5 passed → runs/<run-id>/qa/validation.jsonl
✓ Summary → runs/<run-id>/qa/summary.json
```

---

## Smoke Test (5 Samples)

### Full End-to-End Run

```bash
cd "/Users/xingzhengpeng/CODEZONE/AIGC Detection/Provenance chain"

# Step 1: Backfill pilot_export manifests
cd pilot_export_workflow
python3 backfill_manifests.py \
  --input  generated_pilot_v2_1000/manifests/samples.jsonl \
  --output generated_pilot_v2_1000/manifests/samples_v2.jsonl

# Step 2: Generate masks
cd ../local_editing_workflow
RUN_ID=$(python3 -c "import uuid; print(uuid.uuid4())")
echo "Run ID: $RUN_ID"
mkdir -p runs/$RUN_ID

python3 mask_generator.py \
  --parent-manifest ../pilot_export_workflow/generated_pilot_v2_1000/manifests/samples_v2.jsonl \
  --parent-dir      ../pilot_export_workflow/generated_pilot_v2_1000 \
  --run-dir         runs/$RUN_ID \
  --count           5 \
  --seed            20260625

# Step 3: Run manual_local_retouch
python3 manual_retouch_runner.py \
  --parent-manifest ../pilot_export_workflow/generated_pilot_v2_1000/manifests/samples_v2.jsonl \
  --parent-dir      ../pilot_export_workflow/generated_pilot_v2_1000 \
  --run-dir         runs/$RUN_ID \
  --count           5 \
  --seed            20260625

# Verify outputs
echo "=== Outputs ==="
ls runs/$RUN_ID/outputs/images/
ls runs/$RUN_ID/outputs/masks/
echo "=== Manifests ==="
wc -l runs/$RUN_ID/manifests/local_edit_samples.jsonl
echo "=== QA Summary ==="
cat runs/$RUN_ID/qa/summary.json
```

### Expected Results

**Backfill:**
- 1000 records with `split`, `label_status`, `dense_masks`, etc.

**Mask generation:**
- 5 PNG masks in `outputs/masks/`
- `masks_manifest.jsonl` with 5 records
- All 5 pass QA (area in range, non-empty, PNG)

**Manual retouch:**
- 5 PNG outputs in `outputs/images/` (opaque filenames: `000001.png`, `000002.png`, etc.)
- 5 manifest records in `local_edit_samples.jsonl`
- 5 ledger records in `build_ledger.jsonl`
- 5/5 QA passed (all checks green)

**File layout:**
```
runs/<run-id>/
  masks_manifest.jsonl      # 5 mask records
  build_ledger.jsonl        # 5 attempt records
  outputs/
    images/
      000001.png            # opaque names
      000002.png
      ...
    masks/
      mask_000001.png
      mask_000002.png
      ...
  manifests/
    local_edit_samples.jsonl  # 5 provenance_chain_v1 records
  qa/
    mask_validation.jsonl
    validation.jsonl
    summary.json            # counts: {attempted: 5, completed: 5, qa_passed: 5}
```

---

## Verification Checklist

After smoke test, verify:

### Backfill (Step 1)
- [ ] `samples_v2.jsonl` has 1000 records
- [ ] Every record has `label_status`, `split`, `root_source_ids`, `dense_masks`, `registry_refs`
- [ ] No `html_path` in records (training leakage removed)
- [ ] Split distribution: ~800 train, ~100 validation, ~100 controlled_test
- [ ] `jq '.label_status' samples_v2.jsonl | sort | uniq` → only `"controlled_complete"`

### Masks (Step 3a)
- [ ] `masks_manifest.jsonl` has N records (N = count)
- [ ] Every mask file exists: `ls outputs/masks/*.png`
- [ ] All masks pass QA: `jq '.passed' qa/mask_validation.jsonl | sort | uniq` → only `true`
- [ ] Area fractions in [0.01, 0.30]: `jq '.area_fraction' masks_manifest.jsonl`
- [ ] Mask dimensions match parent: compare with parent image size

### Manual Retouch (Step 3b)
- [ ] `build_ledger.jsonl` has N records
- [ ] All ledger records have `status: "completed"` (no failures)
- [ ] `local_edit_samples.jsonl` has N records
- [ ] Every manifest has `chain_events` with `event_type: "manual_local_retouch"`
- [ ] Every manifest has `dense_masks` (all null)
- [ ] Every manifest has `manual_retouch_mask` path
- [ ] Output filenames are opaque (no `manual`, `retouch`, etc.): `ls outputs/images/`
- [ ] All QA passed: `jq '.passed' qa/validation.jsonl | sort | uniq` → only `true`
- [ ] `pixel_hash_version` is `"srgba8-exif-transposed-v1"`

### Hash Verification
```bash
# Parent hash verification
jq -r '.parent_asset_hashes[0]' manifests/local_edit_samples.jsonl | head -1
# Should match parent's output_asset_hash

# Mask hash verification
jq -r '.mask_asset_hash' masks_manifest.jsonl | head -1
sha256sum outputs/masks/mask_000001.png
# Should match

# Output hash verification
jq -r '.output_asset_hash' manifests/local_edit_samples.jsonl | head -1
sha256sum outputs/images/000001.png
# Should match
```

---

## What's Next (Future Milestones)

### Milestone 3: Alpha Compositing (PLAN Phase 3.2)
- `splicing_or_compositing` operation
- Foreground assets with alpha channel
- `source_region_id` maps
- Multi-source `source_branches`

### Milestone 4: SAM-Assisted Masks (PLAN Phase 5)
- Replace synthetic masks with SAM/SAM2 proposals
- Human accept/refine/reject workflow
- Higher-quality masks for realistic editing

### Milestone 5: Local AI Edit (PLAN Phase 6)
- Integrate AI inpainting model (SDXL or similar)
- Use frozen causal masks (from Phase 4)
- `local_ai_edit` event type
- `dense_masks.ai_edited_region` required

### Milestone 6: Downstream Integration
- Feed local_edit outputs into `internet_transmissions/`
- Verify mask propagation through `resize_or_crop` and `platform_reencoding`
- Test detector training on complete chains

---

## Technical Debt & Known Limitations

### Backfill Script
- **No hash recomputation:** Old `decoded_pixel_hash` values kept as-is with version `rgba8-width-height-bytes-v0`
- **Future:** Add `--recompute-hashes` flag to recalculate with v1 algorithm if needed

### Mask Generator
- **Synthetic masks only:** Not representative of real editing masks
- **Limited shapes:** Only ellipse/rectangle/blob
- **No semantic awareness:** Doesn't align with object boundaries
- **Mitigation:** Phase 5 (SAM-assisted) addresses this

### Manual Retouch Operations
- **Weak hard negatives:** Median filter and clone-patch are approximations
- **No real tool signals:** Doesn't capture Photoshop healing brush's exact DCT characteristics
- **Mitigation:** Serves as engineering smoke test; real hard negatives require actual GIMP/Photoshop workflows

### Pixel Hash ICC Handling
- **Fallback to direct conversion:** If ICC profile conversion fails, falls back to RGB→RGBA
- **No colorimetric accuracy guarantees:** Only best-effort sRGB conversion
- **Acceptable for:** Playwright PNGs (no ICC), most camera JPEGs (standard ICC)
- **Edge case:** Wide-gamut camera photos (ProPhoto RGB) may have color shift

---

## Acceptance Criteria (SPEC §14)

✓ **`local_edit_samples.jsonl` passes manifest contract validation**
- Every row has `schema_version = provenance_chain_v1`
- Every manual_local_retouch row has `event_type: "manual_local_retouch"` and causal mask
- Every row has `output_asset_hash` and `decoded_pixel_hash`

✓ **All parent hashes verify**
- `parent_asset_hashes` match actual file hashes

✓ **Split inheritance: zero violations**
- Child split == parent split (checked in QA)

✓ **QA summary reports accepted/rejected counts**
- `qa/summary.json` includes `{attempted, completed, failed, qa_passed}`

✓ **Detector-facing paths don't leak labels**
- Output filenames use opaque IDs (e.g., `000001.png`)
- No `ai`, `edit`, `manual`, `retouch`, `fake` in `output_path`

---

## References

- `local_editing_workflow/SPEC.md` — normative specification
- `local_editing_workflow/PLAN.md` — implementation roadmap
- `internet_transmissions/SPEC.md §9.1` — pixel hash normalization
- `real_pilot/build_real_pilot_labels.py` — reference provenance_chain_v1 implementation
- `pilot_export_workflow/generate_non_ai_exports.py` — HTML→PNG rasterization

---

## Authors & Changes

**2026-06-25:** Initial implementation by Claude (Fable 5)
- Step 1: `backfill_manifests.py`
- Step 2: `pixel_hash.py`
- Step 3: `mask_generator.py`, `manual_retouch_runner.py`, operations registry
- This document

**License:** Project-internal documentation (not for external release)
