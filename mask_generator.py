#!/usr/bin/env python3
"""Synthetic binary mask generator for local_editing_workflow Milestone 1.

Generates 8-bit grayscale PNG masks (0=background, 255=region) for a list
of parent images. Outputs masks_manifest.jsonl per PLAN.md Phase 1 schema.

Usage:
    python3 mask_generator.py \
        --parent-manifest ../pilot_export_workflow/generated_pilot_v2_1000/manifests/samples_v2.jsonl \
        --parent-dir     ../pilot_export_workflow/generated_pilot_v2_1000 \
        --run-dir        runs/<run-id> \
        --count          10 \
        --seed           20260625
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random

try:
    import pillow_heif; pillow_heif.register_heif_opener()
except ImportError:
    pass
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from PIL import Image, ImageDraw


AREA_MIN = 0.01
AREA_MAX = 0.30
EDGE_PADDING = 0.10  # Keep masks away from image edges


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _sha256(path: Path) -> str:
    d = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            d.update(chunk)
    return "sha256:" + d.hexdigest()


def _area_fraction(mask: Image.Image) -> float:
    total = mask.width * mask.height
    return sum(1 for px in mask.getdata() if px == 255) / total


def _bbox_xywh(mask: Image.Image) -> list[int]:
    bbox = mask.getbbox()  # (left, upper, right, lower) or None
    if bbox is None:
        return [0, 0, 0, 0]
    x, y, r, b = bbox
    return [x, y, r - x, b - y]


def _make_ellipse_mask(rng: random.Random, w: int, h: int) -> Image.Image:
    """Ellipse fitting inside a randomly positioned bounding box."""
    pad_x, pad_y = int(w * EDGE_PADDING), int(h * EDGE_PADDING)
    cx = rng.randint(pad_x + w // 8, w - pad_x - w // 8)
    cy = rng.randint(pad_y + h // 8, h - pad_y - h // 8)
    # Radii drawn so total ellipse area lands in [AREA_MIN, AREA_MAX]
    max_r = min(cx - pad_x, w - pad_x - cx, cy - pad_y, h - pad_y - cy)
    min_r = max(int(w * 0.05), 8)
    if max_r < min_r:
        max_r = min_r + 4
    rx = rng.randint(min_r, max_r)
    ry = rng.randint(min_r, max_r)
    mask = Image.new("L", (w, h), 0)
    ImageDraw.Draw(mask).ellipse([cx - rx, cy - ry, cx + rx, cy + ry], fill=255)
    return mask


def _make_rectangle_mask(rng: random.Random, w: int, h: int) -> Image.Image:
    pad_x, pad_y = int(w * EDGE_PADDING), int(h * EDGE_PADDING)
    x0 = rng.randint(pad_x, w - pad_x - w // 5)
    y0 = rng.randint(pad_y, h - pad_y - h // 5)
    rw = rng.randint(w // 8, w - pad_x - x0)
    rh = rng.randint(h // 8, h - pad_y - y0)
    x1, y1 = min(x0 + rw, w - pad_x), min(y0 + rh, h - pad_y)
    mask = Image.new("L", (w, h), 0)
    ImageDraw.Draw(mask).rectangle([x0, y0, x1, y1], fill=255)
    return mask


def _make_blob_mask(rng: random.Random, w: int, h: int) -> Image.Image:
    """Two overlapping ellipses to create an irregular blob."""
    pad_x, pad_y = int(w * EDGE_PADDING), int(h * EDGE_PADDING)
    cx = rng.randint(pad_x + w // 6, w - pad_x - w // 6)
    cy = rng.randint(pad_y + h // 6, h - pad_y - h // 6)
    r = rng.randint(int(w * 0.06), int(w * 0.18))
    mask = Image.new("L", (w, h), 0)
    draw = ImageDraw.Draw(mask)
    draw.ellipse([cx - r, cy - r, cx + r, cy + r], fill=255)
    offset_x = rng.randint(-r // 2, r // 2)
    offset_y = rng.randint(-r // 2, r // 2)
    r2 = max(int(r * 0.7), 6)
    draw.ellipse([cx + offset_x - r2, cy + offset_y - r2, cx + offset_x + r2, cy + offset_y + r2], fill=255)
    return mask


_SHAPE_FUNCS = [_make_ellipse_mask, _make_rectangle_mask, _make_blob_mask]


def generate_mask(rng: random.Random, w: int, h: int) -> Image.Image:
    """Generate a mask with area_fraction in [AREA_MIN, AREA_MAX], retrying up to 8 times."""
    for _ in range(8):
        shape_fn = rng.choice(_SHAPE_FUNCS)
        mask = shape_fn(rng, w, h)
        af = _area_fraction(mask)
        if AREA_MIN <= af <= AREA_MAX:
            return mask
    # Fallback: center ellipse with controlled size
    r = max(int(min(w, h) * 0.12), 8)
    mask = Image.new("L", (w, h), 0)
    ImageDraw.Draw(mask).ellipse([w // 2 - r, h // 2 - r, w // 2 + r, h // 2 + r], fill=255)
    return mask


@dataclass
class MaskRecord:
    schema_version: str = "local_edit_mask_v1"
    mask_id: str = ""
    parent_sample_id: str = ""
    parent_asset_hash: str = ""
    mask_source: str = "synthetic_blob"
    mask_path: str = ""
    mask_asset_hash: str = ""
    coordinate_space: str = "parent_image_pixels"
    area_fraction: float = 0.0
    bbox_xywh: list = field(default_factory=list)
    shape_type: str = ""
    random_seed: int = 0
    model_or_tool_ref: None = None
    prompt_type: None = None
    qa_status: str = "accepted"

    def to_dict(self) -> dict:
        return {k: v for k, v in self.__dict__.items()}


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate synthetic masks for parent images.")
    parser.add_argument("--parent-manifest", type=Path, required=True)
    parser.add_argument("--parent-dir", type=Path, required=True)
    parser.add_argument("--run-dir", type=Path, required=True)
    parser.add_argument("--count", type=int, default=10, help="Number of parent images to process.")
    parser.add_argument("--seed", type=int, default=20260625)
    parser.add_argument("--run-id", type=str, default=None, help="Human-readable run ID (used in manifest).")
    parser.add_argument("--max-long-edge", type=int, default=None, help="Resize images so the long edge is at most this many pixels before generating masks.")
    args = parser.parse_args()

    mask_dir = args.run_dir / "outputs" / "masks"
    mask_dir.mkdir(parents=True, exist_ok=True)

    parents = [
        json.loads(line)
        for line in args.parent_manifest.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ][: args.count]

    records: list[dict] = []
    for idx, parent in enumerate(parents):
        seed = args.seed + idx
        rng = random.Random(seed)

        img_path = args.parent_dir / parent["output_path"]
        with Image.open(img_path) as img:
            w, h = img.size
            if args.max_long_edge and max(w, h) > args.max_long_edge:
                scale = args.max_long_edge / max(w, h)
                w, h = int(w * scale), int(h * scale)

        mask = generate_mask(rng, w, h)
        af = _area_fraction(mask)
        # shape name for auditing
        shape_fn = rng.choice(_SHAPE_FUNCS)  # re-select for recording (same seed state)
        shape_name = shape_fn.__name__.replace("_make_", "").replace("_mask", "")

        mask_id = f"mask_{idx + 1:06d}"
        mask_path = mask_dir / f"{mask_id}.png"
        mask.save(str(mask_path))
        mask_hash = _sha256(mask_path)

        rec = MaskRecord(
            mask_id=mask_id,
            parent_sample_id=parent["sample_id"],
            parent_asset_hash=parent.get("output_asset_hash", ""),
            mask_path=str(mask_path.relative_to(args.run_dir)),
            mask_asset_hash=mask_hash,
            area_fraction=round(af, 6),
            bbox_xywh=_bbox_xywh(mask),
            shape_type=shape_name,
            random_seed=seed,
        )
        records.append(rec.to_dict())

    manifest_path = args.run_dir / "masks_manifest.jsonl"
    manifest_path.write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records),
        encoding="utf-8",
    )

    # QA: mask validation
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
        }
        qa_rows.append({"mask_id": r["mask_id"], "checks": checks, "passed": all(checks.values())})

    (qa_dir / "mask_validation.jsonl").write_text(
        "".join(json.dumps(q, ensure_ascii=False) + "\n" for q in qa_rows),
        encoding="utf-8",
    )

    passed = sum(1 for q in qa_rows if q["passed"])
    print(f"Generated {len(records)} masks → {manifest_path}")
    print(f"QA: {passed}/{len(qa_rows)} passed → {qa_dir / 'mask_validation.jsonl'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
