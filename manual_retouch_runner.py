#!/usr/bin/env python3
"""Manual local retouch runner for local_editing_workflow Milestone 2.

Reads parent manifests, masks_manifest.jsonl, applies non-AI local edits
inside masks, writes local_edit_samples.jsonl + build_ledger.jsonl + QA.

Operations:
  - median_filter: PIL.ImageFilter.MedianFilter(size=9) inside mask
  - clone_patch: copy texture from non-overlapping source region

Usage:
    python3 manual_retouch_runner.py \
        --parent-manifest ../pilot_export_workflow/generated_pilot_v2_1000/manifests/samples_v2.jsonl \
        --parent-dir     ../pilot_export_workflow/generated_pilot_v2_1000 \
        --run-dir        runs/<run-id> \
        --count          5 \
        --seed           20260625
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import random
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from PIL import Image, ImageFilter

# Import from sibling pixel_hash.py
import sys

sys.path.insert(0, str(Path(__file__).parent))
from pixel_hash import decoded_pixel_hash_v1, sha256_file


SCHEMA_VERSION = "provenance_chain_v1"
BUILD_LEDGER_VERSION = "local_edit_build_ledger_v1"
RECIPE_ID = "manual_local_retouch_smoke_v1"


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _null_dense_masks() -> dict:
    return {
        "ai_origin_region": None,
        "ai_edited_region": None,
        "spliced_region": None,
        "source_region_id": None,
        "uncertain_region": None,
    }


def _empty_registry_refs() -> dict:
    return {
        "generator_editor_ids": [],
        "tool_ids": [],
        "device_ids": [],
        "platform_workflow_ids": [],
    }


@dataclass
class RetouchAttempt:
    parent: dict
    mask_record: dict
    operation_type: str
    run_id: str
    attempt_id: str
    sample_idx: int
    random_seed: int
    parent_path: Path
    mask_path: Path
    output_path: Path
    run_dir: Path
    max_long_edge: int | None = None


def _apply_median_filter(parent: Image.Image, mask: Image.Image) -> Image.Image:
    """Apply median filter inside mask, preserve outside."""
    filtered = parent.filter(ImageFilter.MedianFilter(size=9))
    return Image.composite(filtered, parent, mask)


def _apply_clone_patch(parent: Image.Image, mask: Image.Image, rng: random.Random) -> Image.Image:
    """Copy texture patch from non-overlapping region, with ±4px jitter."""
    bbox = mask.getbbox()
    if bbox is None:
        return parent  # empty mask fallback
    x, y, r, b = bbox
    w, h = r - x, b - y
    img_w, img_h = parent.size

    # Try to find non-overlapping source region
    attempts = 0
    while attempts < 5:
        src_x = rng.randint(10, img_w - w - 10) if img_w > w + 20 else 0
        src_y = rng.randint(10, img_h - h - 10) if img_h > h + 20 else 0
        # Check if overlaps with mask bbox
        if src_x + w <= x or src_x >= r or src_y + h <= y or src_y >= b:
            break
        attempts += 1
    else:
        # Fallback to median filter if no non-overlapping region found
        return _apply_median_filter(parent, mask)

    # Apply ±4px translation jitter
    jitter_x = rng.randint(-4, 4)
    jitter_y = rng.randint(-4, 4)
    src_x = max(0, min(src_x + jitter_x, img_w - w))
    src_y = max(0, min(src_y + jitter_y, img_h - h))

    patch = parent.crop((src_x, src_y, src_x + w, src_y + h))
    edited = parent.copy()
    edited.paste(patch, (x, y))
    return Image.composite(edited, parent, mask)


def _choose_operation(rng: random.Random) -> str:
    return rng.choice(["median_filter", "clone_patch"])


def _process_attempt(attempt: RetouchAttempt) -> dict:
    """Execute one retouch attempt. Returns build_ledger record."""
    started = _utc_now()
    rng = random.Random(attempt.random_seed)

    # Verify parent hash
    parent_hash_actual = sha256_file(attempt.parent_path)
    parent_hash_expected = attempt.parent["output_asset_hash"]
    if parent_hash_actual != parent_hash_expected:
        return {
            "schema_version": BUILD_LEDGER_VERSION,
            "run_id": attempt.run_id,
            "attempt_id": attempt.attempt_id,
            "sample_id": f"attempt_{attempt.sample_idx:06d}",
            "status": "failed",
            "rejection_reason": f"parent_hash_mismatch: {parent_hash_actual} != {parent_hash_expected}",
            "started_at_utc": started,
            "completed_at_utc": _utc_now(),
        }

    # Load parent and mask
    with Image.open(attempt.parent_path) as parent_img:
        parent = parent_img.convert("RGBA")
    if attempt.max_long_edge and max(parent.size) > attempt.max_long_edge:
        scale = attempt.max_long_edge / max(parent.size)
        parent = parent.resize((int(parent.width * scale), int(parent.height * scale)), Image.LANCZOS)
    with Image.open(attempt.mask_path) as mask_img:
        mask = mask_img.convert("L")

    # Check mask dimensions
    if mask.size != parent.size:
        return {
            "schema_version": BUILD_LEDGER_VERSION,
            "run_id": attempt.run_id,
            "attempt_id": attempt.attempt_id,
            "sample_id": f"attempt_{attempt.sample_idx:06d}",
            "status": "failed",
            "rejection_reason": f"mask_dimensions_mismatch: {mask.size} != {parent.size}",
            "started_at_utc": started,
            "completed_at_utc": _utc_now(),
        }

    # Apply operation
    if attempt.operation_type == "median_filter":
        output = _apply_median_filter(parent, mask)
        op_ref = "local_median_filter_v1"
    else:  # clone_patch
        output = _apply_clone_patch(parent, mask, rng)
        op_ref = "local_clone_patch_v1"

    # Save output
    attempt.output_path.parent.mkdir(parents=True, exist_ok=True)
    output.save(str(attempt.output_path), "PNG")

    # Compute hashes
    output_hash = sha256_file(attempt.output_path)
    pixel_hash, pixel_version = decoded_pixel_hash_v1(attempt.output_path)

    completed = _utc_now()
    return {
        "schema_version": BUILD_LEDGER_VERSION,
        "run_id": attempt.run_id,
        "attempt_id": attempt.attempt_id,
        "sample_id": f"{attempt.parent['sample_id']}_manual_retouch_{attempt.sample_idx:04d}",
        "parent_sample_ids": [attempt.parent["sample_id"]],
        "parent_asset_hashes": [parent_hash_expected],
        "input_paths": [str(attempt.parent_path)],
        "output_path": str(attempt.output_path.relative_to(attempt.run_dir)),
        "mask_paths": [str(attempt.mask_path.relative_to(attempt.run_dir))],
        "recipe_id": RECIPE_ID,
        "operation_registry_refs": [op_ref],
        "operation_type": attempt.operation_type,
        "random_seed": attempt.random_seed,
        "parameters": {},
        "output_asset_hash": output_hash,
        "decoded_pixel_hash": pixel_hash,
        "pixel_hash_version": pixel_version,
        "started_at_utc": started,
        "completed_at_utc": completed,
        "status": "completed",
        "rejection_reason": None,
    }


def _make_manifest_record(ledger: dict, attempt: RetouchAttempt) -> dict:
    """Convert build_ledger record to provenance_chain_v1 manifest."""
    if ledger["status"] != "completed":
        return None

    parent = attempt.parent
    # Compute chain event order
    parent_order = max((e["order"] for e in parent.get("chain_events", [])), default=0)

    chain_event = {
        "event_type": "manual_local_retouch",
        "event_kind": "manipulation_or_processing",
        "order": parent_order + 1,
        "scope": "local",
        "semantic_change_degree": "low",
        "mask_path": ledger["mask_paths"][0],
        "operation_registry_ref": ledger["operation_registry_refs"][0],
        "parameters": {
            "operation_type": ledger["operation_type"],
            "tool_family": "pillow_image_filter" if "median" in ledger["operation_type"] else "texture_patch",
            "random_seed": ledger["random_seed"],
        },
    }

    registry_refs = _empty_registry_refs()
    registry_refs["tool_ids"].append(ledger["operation_registry_refs"][0])

    return {
        "schema_version": SCHEMA_VERSION,
        "sample_id": ledger["sample_id"],
        "parent_sample_id": parent["sample_id"],
        "root_source_ids": parent.get("root_source_ids", []),
        "source_branches": None,
        "parent_asset_hashes": ledger["parent_asset_hashes"],
        "output_asset_hash": ledger["output_asset_hash"],
        "decoded_pixel_hash": ledger["decoded_pixel_hash"],
        "pixel_hash_version": ledger["pixel_hash_version"],
        "split": parent.get("split", "train"),
        "recipe_id": RECIPE_ID,
        "label_status": "controlled_complete",
        "initial_digital_event": parent.get("initial_digital_event", "digital_to_digital_file_export"),
        "last_acquisition_event": parent.get("last_acquisition_event", "none"),
        "chain_events": [chain_event],
        "dense_masks": _null_dense_masks(),
        "manual_retouch_mask": ledger["mask_paths"][0],
        "registry_refs": registry_refs,
        "rights_record_ids": parent.get("rights_record_ids", []),
        "c2pa_manifest_ref": None,
        "secondary_context": parent.get("secondary_context", {}),
        "output_path": ledger["output_path"],
        "output_format": "png",
    }


def _validate_output(manifest: dict, run_dir: Path) -> dict:
    """Run QA checks on one output manifest."""
    checks = {"has_sample_id": bool(manifest.get("sample_id"))}

    output_path = run_dir / manifest["output_path"]
    checks["output_exists"] = output_path.exists()
    if checks["output_exists"]:
        try:
            with Image.open(output_path) as img:
                checks["output_decodable"] = True
                checks["output_dimensions"] = img.size
        except Exception:
            checks["output_decodable"] = False

    checks["has_output_hash"] = bool(manifest.get("output_asset_hash"))
    checks["has_pixel_hash"] = bool(manifest.get("decoded_pixel_hash"))
    checks["has_chain_events"] = len(manifest.get("chain_events", [])) > 0
    checks["chain_event_has_mask"] = bool(manifest.get("chain_events", [{}])[0].get("mask_path"))
    checks["label_status_controlled"] = manifest.get("label_status") == "controlled_complete"
    checks["split_inherited"] = bool(manifest.get("split"))

    # Check for detector-facing path leakage
    output_basename = Path(manifest["output_path"]).name.lower()
    leak_keywords = ["ai", "edit", "splice", "manual", "retouch", "fake", "synthetic"]
    checks["path_no_leakage"] = not any(kw in output_basename for kw in leak_keywords)

    return {"sample_id": manifest["sample_id"], "checks": checks, "passed": all(checks.values())}


def main() -> int:
    parser = argparse.ArgumentParser(description="Manual local retouch runner (smoke test).")
    parser.add_argument("--parent-manifest", type=Path, required=True)
    parser.add_argument("--parent-dir", type=Path, required=True)
    parser.add_argument("--run-dir", type=Path, required=True)
    parser.add_argument("--count", type=int, default=5, help="Number of samples to process.")
    parser.add_argument("--seed", type=int, default=20260625)
    parser.add_argument("--run-id", type=str, default=None, help="Human-readable run ID (logged in ledger/summary).")
    parser.add_argument("--max-long-edge", type=int, default=None, help="Resize parent images to this max long-edge before applying retouch.")
    args = parser.parse_args()

    run_id = args.run_id or str(uuid.uuid4())
    (args.run_dir / "outputs" / "images").mkdir(parents=True, exist_ok=True)

    # Load parents and masks
    parents = [
        json.loads(line)
        for line in args.parent_manifest.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ][: args.count]

    masks_manifest = args.run_dir / "masks_manifest.jsonl"
    if not masks_manifest.exists():
        print(f"ERROR: {masks_manifest} not found. Run mask_generator.py first.")
        return 1

    masks = [json.loads(line) for line in masks_manifest.read_text(encoding="utf-8").splitlines() if line.strip()]
    mask_by_parent_id = {m["parent_sample_id"]: m for m in masks}

    build_ledger = []
    manifests = []
    for idx, parent in enumerate(parents):
        parent_id = parent["sample_id"]
        if parent_id not in mask_by_parent_id:
            print(f"WARN: No mask for {parent_id}, skipping.")
            continue

        mask_rec = mask_by_parent_id[parent_id]
        rng_op = random.Random(args.seed + idx)
        op_type = _choose_operation(rng_op)

        attempt = RetouchAttempt(
            parent=parent,
            mask_record=mask_rec,
            operation_type=op_type,
            run_id=run_id,
            attempt_id=str(uuid.uuid4()),
            sample_idx=idx + 1,
            random_seed=args.seed + idx + 1000,
            parent_path=args.parent_dir / parent["output_path"],
            mask_path=args.run_dir / mask_rec["mask_path"],
            output_path=args.run_dir / "outputs" / "images" / f"{idx + 1:06d}.png",
            run_dir=args.run_dir,
            max_long_edge=args.max_long_edge,
        )

        ledger_rec = _process_attempt(attempt)
        build_ledger.append(ledger_rec)

        if ledger_rec["status"] == "completed":
            manifest_rec = _make_manifest_record(ledger_rec, attempt)
            manifests.append(manifest_rec)

    # Write outputs
    (args.run_dir / "build_ledger.jsonl").write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in build_ledger),
        encoding="utf-8",
    )

    manifest_path = args.run_dir / "manifests" / "local_edit_samples.jsonl"
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(
        "".join(json.dumps(m, ensure_ascii=False) + "\n" for m in manifests),
        encoding="utf-8",
    )

    # QA validation
    qa_dir = args.run_dir / "qa"
    qa_dir.mkdir(parents=True, exist_ok=True)
    qa_rows = [_validate_output(m, args.run_dir) for m in manifests]
    (qa_dir / "validation.jsonl").write_text(
        "".join(json.dumps(q, ensure_ascii=False) + "\n" for q in qa_rows),
        encoding="utf-8",
    )

    passed = sum(1 for q in qa_rows if q["passed"])
    completed = sum(1 for r in build_ledger if r["status"] == "completed")
    failed = sum(1 for r in build_ledger if r["status"] == "failed")

    summary = {
        "run_id": run_id,
        "completed_at_utc": _utc_now(),
        "recipe_id": RECIPE_ID,
        "pillow_version": importlib.metadata.version("pillow"),
        "counts": {
            "attempted": len(build_ledger),
            "completed": completed,
            "failed": failed,
            "manifests_written": len(manifests),
            "qa_passed": passed,
        },
        "operations": {r["operation_registry_refs"][0]: r.get("operation_type") for r in build_ledger if r["status"] == "completed"},
    }
    (qa_dir / "summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    print(f"✓ Build ledger: {len(build_ledger)} attempts → {args.run_dir / 'build_ledger.jsonl'}")
    print(f"✓ Manifests: {len(manifests)} samples → {manifest_path}")
    print(f"✓ QA: {passed}/{len(qa_rows)} passed → {qa_dir / 'validation.jsonl'}")
    print(f"✓ Summary → {qa_dir / 'summary.json'}")

    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
