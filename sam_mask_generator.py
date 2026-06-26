#!/usr/bin/env python3
"""SAM2-assisted instance mask generator for local_editing_workflow Phase 5.

Replaces synthetic-blob masks with semantically meaningful instance masks from
SAM2 automatic segmentation. For each parent image, runs SAM2 automatic mask
generation, filters proposals by area/edge/quality, and freezes ONE instance
mask as the causal mask for downstream local_ai_edit.

Output mask record uses mask_source="sam_assisted" and records the model ref,
predicted_iou and stability_score (PLAN.md Phase 5).

Usage:
    python3 sam_mask_generator.py \
        --parent-manifest ../real_pilot/registry/real_pilot_jpeg_root_candidates_review.jsonl \
        --parent-dir      ../real_pilot \
        --run-dir         runs/real_sam_edit_smoke_5_20260625 \
        --count           5 \
        --seed            20260625 \
        --max-long-edge   2048 \
        --device          cuda \
        --sam2-checkpoint ~/.cache/sam2/sam2.1_hiera_tiny.pt \
        --sam2-config     configs/sam2.1/sam2.1_hiera_t.yaml
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
from PIL import Image

try:
    import pillow_heif; pillow_heif.register_heif_opener()
except ImportError:
    pass


# Area thresholds match SPEC.md / mask_generator.py.
AREA_MIN = 0.01
AREA_MAX = 0.30
# Reject masks whose bbox hugs the frame edge (likely background/sky/floor).
EDGE_MARGIN_FRAC = 0.02
# Among qualifying candidates, sample from the top-K by quality for diversity.
TOP_K_FOR_SAMPLING = 8


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _sha256(path: Path) -> str:
    d = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            d.update(chunk)
    return "sha256:" + d.hexdigest()


@dataclass
class MaskRecord:
    schema_version: str = "local_edit_mask_v1"
    mask_id: str = ""
    parent_sample_id: str = ""
    parent_asset_hash: str = ""
    mask_source: str = "sam_assisted"
    mask_path: str = ""
    mask_asset_hash: str = ""
    coordinate_space: str = "parent_image_pixels"
    area_fraction: float = 0.0
    bbox_xywh: list = field(default_factory=list)
    shape_type: str = "instance_segment"
    random_seed: int = 0
    model_or_tool_ref: str | None = None
    prompt_type: str | None = None
    predicted_iou: float | None = None
    stability_score: float | None = None
    qa_status: str = "auto_accepted"

    def to_dict(self) -> dict:
        return {k: v for k, v in self.__dict__.items()}


def _build_generator(checkpoint: str, config: str, device: str):
    """Construct a SAM2AutomaticMaskGenerator. Imported lazily so the module can
    be inspected without torch/sam2 present."""
    import torch
    from sam2.build_sam import build_sam2
    from sam2.automatic_mask_generator import SAM2AutomaticMaskGenerator

    model = build_sam2(config, checkpoint, device=device, apply_postprocessing=False)
    gen = SAM2AutomaticMaskGenerator(
        model,
        points_per_side=32,
        pred_iou_thresh=0.75,
        stability_score_thresh=0.85,
        min_mask_region_area=256,
        output_mode="binary_mask",
    )
    return gen, torch


def _load_rgb(path: Path, max_long_edge: int | None) -> tuple[np.ndarray, tuple[int, int]]:
    """Load image as RGB ndarray in RAW pixel space (no EXIF transpose, matching
    the downstream runner). Returns (np_rgb, (W, H))."""
    with Image.open(path) as img:
        rgb = img.convert("RGB")
    if max_long_edge and max(rgb.size) > max_long_edge:
        scale = max_long_edge / max(rgb.size)
        rgb = rgb.resize((int(rgb.width * scale), int(rgb.height * scale)), Image.LANCZOS)
    return np.asarray(rgb), rgb.size


def _qualifies(seg: np.ndarray, bbox: list, w: int, h: int) -> bool:
    """Area within [AREA_MIN, AREA_MAX] and bbox not hugging the frame edge."""
    af = float(seg.sum()) / float(w * h)
    if not (AREA_MIN <= af <= AREA_MAX):
        return False
    x, y, bw, bh = bbox
    mx, my = w * EDGE_MARGIN_FRAC, h * EDGE_MARGIN_FRAC
    # Reject if the segment spans almost the entire frame in either axis.
    if bw >= w * 0.95 or bh >= h * 0.95:
        return False
    # Reject if it sits entirely in a thin edge band (likely sky/floor sliver).
    if (x + bw) < mx or x > (w - mx) or (y + bh) < my or y > (h - my):
        return False
    return True


def _select_mask(masks: list, w: int, h: int, rng: random.Random) -> dict | None:
    """Filter SAM proposals, then sample one from the top-K by quality.

    Quality = predicted_iou * stability_score. Sampling (rather than argmax)
    gives instance diversity across the batch while staying deterministic per seed.
    """
    cands = []
    for m in masks:
        seg = m["segmentation"]
        bbox = [int(v) for v in m["bbox"]]  # XYWH
        if _qualifies(seg, bbox, w, h):
            q = float(m.get("predicted_iou", 0.0)) * float(m.get("stability_score", 0.0))
            cands.append((q, m))
    if not cands:
        return None
    cands.sort(key=lambda t: t[0], reverse=True)
    top = cands[:TOP_K_FOR_SAMPLING]
    return rng.choice(top)[1]


def main() -> int:
    parser = argparse.ArgumentParser(description="SAM2-assisted instance mask generator.")
    parser.add_argument("--parent-manifest", type=Path, required=True)
    parser.add_argument("--parent-dir", type=Path, required=True)
    parser.add_argument("--run-dir", type=Path, required=True)
    parser.add_argument("--count", type=int, default=5)
    parser.add_argument("--seed", type=int, default=20260625)
    parser.add_argument("--run-id", type=str, default=None)
    parser.add_argument("--max-long-edge", type=int, default=None)
    parser.add_argument("--device", type=str, default="cuda")
    parser.add_argument("--sam2-checkpoint", type=str, required=True)
    parser.add_argument("--sam2-config", type=str, default="configs/sam2.1/sam2.1_hiera_t.yaml")
    parser.add_argument("--model-ref", type=str, default="sam2.1_hiera_tiny")
    args = parser.parse_args()

    mask_dir = args.run_dir / "outputs" / "masks"
    mask_dir.mkdir(parents=True, exist_ok=True)

    parents = [
        json.loads(line)
        for line in args.parent_manifest.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ][: args.count]

    ckpt = str(Path(args.sam2_checkpoint).expanduser())
    gen, torch = _build_generator(ckpt, args.sam2_config, args.device)

    records: list[dict] = []
    skipped: list[dict] = []
    for idx, parent in enumerate(parents):
        seed = args.seed + idx
        rng = random.Random(seed)
        img_path = args.parent_dir / parent["output_path"]
        np_rgb, (w, h) = _load_rgb(img_path, args.max_long_edge)

        with torch.inference_mode():
            proposals = gen.generate(np_rgb)
        chosen = _select_mask(proposals, w, h, rng)
        if chosen is None:
            skipped.append({"parent_sample_id": parent["sample_id"],
                            "reason": "no_qualifying_instance_mask",
                            "n_proposals": len(proposals)})
            print(f"  [{idx + 1}/{len(parents)}] {parent['sample_id']}: SKIP (no qualifying mask, {len(proposals)} proposals)")
            continue

        seg = chosen["segmentation"].astype("uint8") * 255
        mask_img = Image.fromarray(seg, mode="L")
        af = float(chosen["segmentation"].sum()) / float(w * h)
        x, y, bw, bh = [int(v) for v in chosen["bbox"]]

        mask_id = f"mask_{idx + 1:06d}"
        mask_path = mask_dir / f"{mask_id}.png"
        mask_img.save(str(mask_path))

        rec = MaskRecord(
            mask_id=mask_id,
            parent_sample_id=parent["sample_id"],
            parent_asset_hash=parent.get("output_asset_hash", ""),
            mask_path=str(mask_path.relative_to(args.run_dir)),
            mask_asset_hash=_sha256(mask_path),
            area_fraction=round(af, 6),
            bbox_xywh=[x, y, bw, bh],
            random_seed=seed,
            model_or_tool_ref=args.model_ref,
            prompt_type="automatic_grid",
            predicted_iou=round(float(chosen.get("predicted_iou", 0.0)), 6),
            stability_score=round(float(chosen.get("stability_score", 0.0)), 6),
        )
        records.append(rec.to_dict())
        print(f"  [{idx + 1}/{len(parents)}] {parent['sample_id']}: mask area={af:.3f} iou={chosen.get('predicted_iou', 0):.3f}")

    manifest_path = args.run_dir / "masks_manifest.jsonl"
    manifest_path.write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records), encoding="utf-8")

    qa_dir = args.run_dir / "qa"
    qa_dir.mkdir(parents=True, exist_ok=True)
    qa_rows = []
    for r in records:
        p = args.run_dir / r["mask_path"]
        checks = {
            "exists": p.exists(),
            "is_png": p.suffix.lower() == ".png",
            "area_in_range": AREA_MIN <= r["area_fraction"] <= AREA_MAX,
            "non_empty": r["area_fraction"] > 0,
            "has_model_ref": bool(r["model_or_tool_ref"]),
        }
        qa_rows.append({"mask_id": r["mask_id"], "checks": checks, "passed": all(checks.values())})
    (qa_dir / "mask_validation.jsonl").write_text(
        "".join(json.dumps(q, ensure_ascii=False) + "\n" for q in qa_rows), encoding="utf-8")
    if skipped:
        (qa_dir / "mask_skipped.jsonl").write_text(
            "".join(json.dumps(s, ensure_ascii=False) + "\n" for s in skipped), encoding="utf-8")

    passed = sum(1 for q in qa_rows if q["passed"])
    print(f"\nGenerated {len(records)} SAM masks ({len(skipped)} skipped) -> {manifest_path}")
    print(f"QA: {passed}/{len(qa_rows)} passed -> {qa_dir / 'mask_validation.jsonl'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


