#!/usr/bin/env python3
"""Local AI edit runner for local_editing_workflow Milestone 5 (Phase 6).

Mask-first compositing with Nano Banana (Gemini 2.5 Flash Image) via the uiui
proxy. Sends the full parent image + a prompt to the model, then composites the
returned image back onto the parent USING THE FROZEN CAUSAL MASK, so that all
parent pixels OUTSIDE the mask are preserved byte-for-byte. This makes
`dense_masks.ai_edited_region` causally exact (SPEC.md SS3.1, SS10.2).

Pipeline per sample:
    parent + frozen mask
      -> Nano Banana(full parent + prompt) -> full regenerated image G
      -> out = composite(G, parent, mask)   # G inside mask, parent outside
      -> chain_events += local_ai_edit
      -> dense_masks.ai_edited_region = ai_origin_region = frozen mask

Usage:
    python3 ai_edit_runner.py \
        --parent-manifest ../real_pilot/registry/real_pilot_jpeg_root_candidates_review.jsonl \
        --parent-dir      ../real_pilot \
        --run-dir         runs/real_ai_edit_smoke_5_20260625 \
        --count           5 \
        --seed            20260625 \
        --max-long-edge   2048 \
        --run-id          real_ai_edit_smoke_5_20260625
"""

from __future__ import annotations

import argparse
import importlib.metadata
import io
import json
import os
import sqlite3
import sys
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from PIL import Image

try:
    import pillow_heif; pillow_heif.register_heif_opener()
except ImportError:
    pass

sys.path.insert(0, str(Path(__file__).parent))
from pixel_hash import decoded_pixel_hash_v1, sha256_file


SCHEMA_VERSION = "provenance_chain_v1"
BUILD_LEDGER_VERSION = "local_edit_build_ledger_v1"
RECIPE_ID = "local_ai_edit_nano_banana_v1"
EDITOR_REF = "local_gemini_25_flash_image_001"
MODEL_ID = "gemini-2.5-flash-image"
PROXY_BASE_URL = "https://api.uiuihao.com/"
CC_SWITCH_PROVIDER_ID = "uiui-1782403417523"

# Fixed, neutral prompt. Stored in build_ledger only; never in detector-facing manifest.
EDIT_PROMPT = "Replace the main subject in this photo with a different but realistic object that fits the scene naturally. Keep the lighting, perspective, and background consistent."

# Number of mask-off pixels to sample when verifying parent-preservation in QA.
QA_PIXEL_SAMPLE = 2000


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


def _load_token() -> str:
    """API token resolution order:
      1. GEMINI_API_KEY / GOOGLE_API_KEY env (explicit override)
      2. token file: $UIUI_TOKEN_FILE, else ~/.config/uiui/token (for remote hosts)
      3. cc-switch uiui provider db (local Mac only)

    Intentionally does NOT read ANTHROPIC_AUTH_TOKEN from the environment —
    that variable is used by Claude Code for its own session token and would
    cause a 401 if forwarded to the Gemini proxy.
    """
    for var in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
        v = os.environ.get(var)
        if v:
            return v.strip()

    token_file = os.environ.get("UIUI_TOKEN_FILE")
    candidates = [Path(token_file)] if token_file else []
    candidates.append(Path.home() / ".config" / "uiui" / "token")
    for f in candidates:
        if f.exists():
            t = f.read_text(encoding="utf-8").strip()
            if t:
                return t

    db = Path.home() / ".cc-switch" / "cc-switch.db"
    if not db.exists():
        raise RuntimeError(
            "No API token: set GEMINI_API_KEY, write ~/.config/uiui/token, "
            "or install cc-switch with the uiui provider."
        )
    row = sqlite3.connect(str(db)).execute(
        "SELECT settings_config FROM providers WHERE id=?", (CC_SWITCH_PROVIDER_ID,)
    ).fetchone()
    if not row:
        raise RuntimeError(f"cc-switch provider {CC_SWITCH_PROVIDER_ID} not found.")
    return json.loads(row[0])["env"]["ANTHROPIC_AUTH_TOKEN"]


def _make_client():
    from google import genai
    from google.genai import types
    return genai.Client(
        api_key=_load_token(),
        http_options=types.HttpOptions(base_url=PROXY_BASE_URL),
    )


def _call_nano_banana(client, parent_rgb: Image.Image, prompt: str) -> tuple[bytes | None, str | None]:
    """Send full parent + prompt. Returns (image_bytes, error). Exactly one is None."""
    from google.genai import types
    try:
        resp = client.models.generate_content(
            model=MODEL_ID,
            contents=[parent_rgb, prompt],
            config=types.GenerateContentConfig(response_modalities=["IMAGE", "TEXT"]),
        )
    except Exception as e:  # network, auth, safety block, quota
        return None, f"api_error: {type(e).__name__}: {str(e)[:200]}"

    if not resp.candidates:
        return None, "no_candidates_in_response"
    for part in resp.candidates[0].content.parts:
        inline = getattr(part, "inline_data", None)
        if inline is not None and inline.data:
            return inline.data, None
    return None, "no_image_in_response"


@dataclass
class AIEditAttempt:
    parent: dict
    mask_record: dict
    run_id: str
    attempt_id: str
    sample_idx: int
    parent_path: Path
    mask_path: Path
    output_path: Path
    run_dir: Path
    prompt: str
    max_long_edge: int | None = None
    crop_pad: float = 0.30


def _load_parent_resized(path: Path, max_long_edge: int | None) -> Image.Image:
    # NOTE: no exif_transpose here. masks_manifest is generated in RAW parent
    # pixel space (mask_generator reads img.size without transpose), so the
    # parent must be loaded the same way for the mask to align.
    with Image.open(path) as img:
        parent = img.convert("RGBA")
    if max_long_edge and max(parent.size) > max_long_edge:
        scale = max_long_edge / max(parent.size)
        parent = parent.resize((int(parent.width * scale), int(parent.height * scale)), Image.LANCZOS)
    return parent


def _crop_from_mask(parent: Image.Image, mask: Image.Image, pad_fraction: float) -> tuple[Image.Image, tuple[int, int, int, int]] | tuple[None, None]:
    """Crop parent to the mask bbox expanded by pad_fraction, clipped to bounds."""
    bbox = mask.getbbox()  # (left, upper, right, lower) or None
    if bbox is None:
        return None, None
    x, y, r, b = bbox
    pw, ph = int((r - x) * pad_fraction), int((b - y) * pad_fraction)
    W, H = parent.size
    box = (max(0, x - pw), max(0, y - ph), min(W, r + pw), min(H, b + ph))
    return parent.crop(box).convert("RGB"), box


def _paste_and_composite(parent: Image.Image, edited_bytes: bytes,
                         crop_box: tuple[int, int, int, int], mask: Image.Image) -> Image.Image:
    """Paste the edited crop back at its location, then composite with the frozen
    mask so that ONLY pixels inside the mask come from the edit; everything
    outside the mask is the original parent, byte-for-byte."""
    cx0, cy0, cx1, cy1 = crop_box
    edited = Image.open(io.BytesIO(edited_bytes)).convert("RGBA")
    edited = edited.resize((cx1 - cx0, cy1 - cy0), Image.LANCZOS)
    intermediate = parent.copy()
    intermediate.paste(edited, (cx0, cy0))
    return Image.composite(intermediate, parent, mask)


def _process_attempt(attempt: AIEditAttempt, client) -> dict:
    """Execute one AI edit attempt with crop-edit-paste. Returns a build_ledger record."""
    started = _utc_now()

    parent_hash_actual = sha256_file(attempt.parent_path)
    parent_hash_expected = attempt.parent["output_asset_hash"]
    if parent_hash_actual != parent_hash_expected:
        return _fail(attempt, started, f"parent_hash_mismatch: {parent_hash_actual} != {parent_hash_expected}")

    parent = _load_parent_resized(attempt.parent_path, attempt.max_long_edge)
    with Image.open(attempt.mask_path) as mask_img:
        mask = mask_img.convert("L")
    if mask.size != parent.size:
        return _fail(attempt, started, f"mask_dimensions_mismatch: {mask.size} != {parent.size}")

    crop, crop_box = _crop_from_mask(parent, mask, attempt.crop_pad)
    if crop is None:
        return _fail(attempt, started, "empty_mask_no_bbox")

    edited_bytes, err = _call_nano_banana(client, crop, attempt.prompt)
    if edited_bytes is None:
        return _fail(attempt, started, err, status="failed")

    try:
        output = _paste_and_composite(parent, edited_bytes, crop_box, mask)
    except Exception as e:
        return _fail(attempt, started, f"composite_error: {type(e).__name__}: {str(e)[:160]}")

    attempt.output_path.parent.mkdir(parents=True, exist_ok=True)
    output.save(str(attempt.output_path), "PNG")

    output_hash = sha256_file(attempt.output_path)
    pixel_hash, pixel_version = decoded_pixel_hash_v1(attempt.output_path)

    return {
        "schema_version": BUILD_LEDGER_VERSION,
        "run_id": attempt.run_id,
        "attempt_id": attempt.attempt_id,
        "sample_id": f"{attempt.parent['sample_id']}_local_ai_edit_{attempt.sample_idx:04d}",
        "parent_sample_ids": [attempt.parent["sample_id"]],
        "parent_asset_hashes": [parent_hash_expected],
        "input_paths": [str(attempt.parent_path)],
        "output_path": str(attempt.output_path.relative_to(attempt.run_dir)),
        "mask_paths": [str(attempt.mask_path.relative_to(attempt.run_dir))],
        "recipe_id": RECIPE_ID,
        "operation_registry_refs": [EDITOR_REF],
        "operation_type": "local_ai_edit",
        "model_id": MODEL_ID,
        "prompt": attempt.prompt,
        "parameters": {
            "response_modalities": ["IMAGE", "TEXT"],
            "composite_policy": "preserve_parent_outside_mask",
            "edit_strategy": "crop_edit_paste",
            "crop_pad_fraction": attempt.crop_pad,
            "crop_box_xyxy": list(crop_box),
        },
        "output_asset_hash": output_hash,
        "decoded_pixel_hash": pixel_hash,
        "pixel_hash_version": pixel_version,
        "started_at_utc": started,
        "completed_at_utc": _utc_now(),
        "status": "completed",
        "rejection_reason": None,
    }


def _fail(attempt: AIEditAttempt, started: str, reason: str, status: str = "failed") -> dict:
    return {
        "schema_version": BUILD_LEDGER_VERSION,
        "run_id": attempt.run_id,
        "attempt_id": attempt.attempt_id,
        "sample_id": f"attempt_{attempt.sample_idx:06d}",
        "status": status,
        "rejection_reason": reason,
        "started_at_utc": started,
        "completed_at_utc": _utc_now(),
    }


def _make_manifest_record(ledger: dict, attempt: AIEditAttempt) -> dict | None:
    """Convert a completed build_ledger record to a provenance_chain_v1 manifest.

    The new local_ai_edit event is appended after all parent chain events. The
    parent's prior events are not copied here; the full chain is reconstructed by
    following parent_sample_id (consistent with manual_retouch_runner).
    """
    if ledger["status"] != "completed":
        return None

    parent = attempt.parent
    parent_order = max((e["order"] for e in parent.get("chain_events", [])), default=0)
    mask_rel = ledger["mask_paths"][0]

    chain_event = {
        "event_type": "local_ai_edit",
        "event_kind": "manipulation_or_processing",
        "order": parent_order + 1,
        "scope": "local",
        "semantic_change_degree": "medium",
        "mask_path": mask_rel,
        "operation_registry_ref": EDITOR_REF,
        "parameters": {
            "model_family": "gemini_2_5_flash_image",
            "preserve_parent_outside_mask": True,
        },
    }

    registry_refs = _empty_registry_refs()
    registry_refs["generator_editor_ids"].append(EDITOR_REF)

    dense = _null_dense_masks()
    # Inpainting semantics: the AI-edited region is the frozen mask, and since
    # the pixels inside come from the model, ai_origin_region is the same region.
    dense["ai_edited_region"] = mask_rel
    dense["ai_origin_region"] = mask_rel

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
        "dense_masks": dense,
        "registry_refs": registry_refs,
        "rights_record_ids": parent.get("rights_record_ids", []),
        "c2pa_manifest_ref": None,
        "secondary_context": parent.get("secondary_context", {}),
        "output_path": ledger["output_path"],
        "output_format": "png",
    }


def _verify_parent_preserved(parent_path: Path, max_long_edge: int | None,
                             output_path: Path, mask_path: Path, rng_seed: int) -> bool:
    """Hard guarantee check: every sampled mask-off pixel must equal the parent."""
    import random
    parent = _load_parent_resized(parent_path, max_long_edge)
    with Image.open(output_path) as o:
        out = o.convert("RGBA")
    with Image.open(mask_path) as m:
        mask = m.convert("L")
    if out.size != parent.size or mask.size != parent.size:
        return False
    p, ot, mk = parent.load(), out.load(), mask.load()
    w, h = parent.size
    rng = random.Random(rng_seed)
    checked = 0
    for _ in range(QA_PIXEL_SAMPLE * 4):
        if checked >= QA_PIXEL_SAMPLE:
            break
        x, y = rng.randrange(w), rng.randrange(h)
        if mk[x, y] == 0:  # outside mask -> must be untouched
            checked += 1
            if ot[x, y] != p[x, y]:
                return False
    return True


def _validate_output(manifest: dict, run_dir: Path, parent_dir: Path,
                     parent_by_id: dict, max_long_edge: int | None) -> dict:
    checks = {"has_sample_id": bool(manifest.get("sample_id"))}

    output_path = run_dir / manifest["output_path"]
    checks["output_exists"] = output_path.exists()
    if checks["output_exists"]:
        try:
            with Image.open(output_path) as img:
                checks["output_decodable"] = True
        except Exception:
            checks["output_decodable"] = False

    checks["has_output_hash"] = bool(manifest.get("output_asset_hash"))
    checks["has_pixel_hash"] = bool(manifest.get("decoded_pixel_hash"))
    ce = manifest.get("chain_events", [{}])[0]
    checks["event_is_local_ai_edit"] = ce.get("event_type") == "local_ai_edit"
    checks["chain_event_has_mask"] = bool(ce.get("mask_path"))
    checks["has_ai_edited_region"] = bool(manifest.get("dense_masks", {}).get("ai_edited_region"))
    checks["label_status_controlled"] = manifest.get("label_status") == "controlled_complete"
    checks["split_inherited"] = bool(manifest.get("split"))

    output_basename = Path(manifest["output_path"]).name.lower()
    leak_keywords = ["ai", "edit", "splice", "manual", "retouch", "fake", "synthetic", "gemini", "nano"]
    checks["path_no_leakage"] = not any(kw in output_basename for kw in leak_keywords)

    # Core mask-first guarantee: parent pixels outside the mask are preserved.
    parent = parent_by_id.get(manifest["parent_sample_id"])
    mask_rel = ce.get("mask_path")
    if checks.get("output_decodable") and parent and mask_rel:
        try:
            checks["parent_preserved_outside_mask"] = _verify_parent_preserved(
                parent_dir / parent["output_path"], max_long_edge,
                output_path, run_dir / mask_rel, rng_seed=hash(manifest["sample_id"]) & 0xFFFFFFFF,
            )
        except Exception:
            checks["parent_preserved_outside_mask"] = False
    else:
        checks["parent_preserved_outside_mask"] = False

    return {"sample_id": manifest["sample_id"], "checks": checks, "passed": all(checks.values())}


def main() -> int:
    parser = argparse.ArgumentParser(description="Local AI edit runner (Nano Banana, mask-first composite).")
    parser.add_argument("--parent-manifest", type=Path, required=True)
    parser.add_argument("--parent-dir", type=Path, required=True)
    parser.add_argument("--run-dir", type=Path, required=True)
    parser.add_argument("--count", type=int, default=5)
    parser.add_argument("--seed", type=int, default=20260625)
    parser.add_argument("--run-id", type=str, default=None)
    parser.add_argument("--max-long-edge", type=int, default=None)
    parser.add_argument("--prompt", type=str, default=EDIT_PROMPT)
    parser.add_argument("--crop-pad", type=float, default=0.30,
                        help="Fraction of bbox size to pad around the instance before sending to the editor.")
    args = parser.parse_args()

    run_id = args.run_id or str(uuid.uuid4())
    (args.run_dir / "outputs" / "images").mkdir(parents=True, exist_ok=True)

    parents = [
        json.loads(line)
        for line in args.parent_manifest.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ][: args.count]
    parent_by_id = {p["sample_id"]: p for p in parents}

    masks_manifest = args.run_dir / "masks_manifest.jsonl"
    if not masks_manifest.exists():
        print(f"ERROR: {masks_manifest} not found. Run mask_generator.py first.")
        return 1
    masks = [json.loads(l) for l in masks_manifest.read_text(encoding="utf-8").splitlines() if l.strip()]
    mask_by_parent_id = {m["parent_sample_id"]: m for m in masks}

    client = _make_client()

    build_ledger, manifests = [], []
    for idx, parent in enumerate(parents):
        parent_id = parent["sample_id"]
        if parent_id not in mask_by_parent_id:
            print(f"WARN: No mask for {parent_id}, skipping.")
            continue
        mask_rec = mask_by_parent_id[parent_id]
        attempt = AIEditAttempt(
            parent=parent,
            mask_record=mask_rec,
            run_id=run_id,
            attempt_id=str(uuid.uuid4()),
            sample_idx=idx + 1,
            parent_path=args.parent_dir / parent["output_path"],
            mask_path=args.run_dir / mask_rec["mask_path"],
            output_path=args.run_dir / "outputs" / "images" / f"{idx + 1:06d}.png",
            run_dir=args.run_dir,
            prompt=args.prompt,
            max_long_edge=args.max_long_edge,
            crop_pad=args.crop_pad,
        )
        ledger_rec = _process_attempt(attempt, client)
        build_ledger.append(ledger_rec)
        status = ledger_rec["status"]
        print(f"  [{idx + 1}/{len(parents)}] {parent_id}: {status}"
              + (f" ({ledger_rec.get('rejection_reason')})" if status != "completed" else ""))
        if status == "completed":
            manifests.append(_make_manifest_record(ledger_rec, attempt))

    (args.run_dir / "build_ledger.jsonl").write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in build_ledger), encoding="utf-8")

    manifest_path = args.run_dir / "manifests" / "local_edit_samples.jsonl"
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(
        "".join(json.dumps(m, ensure_ascii=False) + "\n" for m in manifests), encoding="utf-8")

    qa_dir = args.run_dir / "qa"
    qa_dir.mkdir(parents=True, exist_ok=True)
    qa_rows = [_validate_output(m, args.run_dir, args.parent_dir, parent_by_id, args.max_long_edge) for m in manifests]
    (qa_dir / "validation.jsonl").write_text(
        "".join(json.dumps(q, ensure_ascii=False) + "\n" for q in qa_rows), encoding="utf-8")

    passed = sum(1 for q in qa_rows if q["passed"])
    completed = sum(1 for r in build_ledger if r["status"] == "completed")
    failed = sum(1 for r in build_ledger if r["status"] != "completed")

    try:
        genai_version = importlib.metadata.version("google-genai")
    except Exception:
        genai_version = "unknown"

    summary = {
        "run_id": run_id,
        "completed_at_utc": _utc_now(),
        "recipe_id": RECIPE_ID,
        "editor_ref": EDITOR_REF,
        "model_id": MODEL_ID,
        "proxy_base_url": PROXY_BASE_URL,
        "google_genai_version": genai_version,
        "pillow_version": importlib.metadata.version("pillow"),
        "prompt": args.prompt,
        "counts": {
            "attempted": len(build_ledger),
            "completed": completed,
            "failed": failed,
            "manifests_written": len(manifests),
            "qa_passed": passed,
        },
    }
    (qa_dir / "summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    print(f"\n[done] Build ledger: {len(build_ledger)} attempts -> {args.run_dir / 'build_ledger.jsonl'}")
    print(f"[done] Manifests: {len(manifests)} samples -> {manifest_path}")
    print(f"[done] QA: {passed}/{len(qa_rows)} passed -> {qa_dir / 'validation.jsonl'}")
    print(f"[done] Summary -> {qa_dir / 'summary.json'}")
    return 0 if (failed == 0 and passed == len(qa_rows)) else 1


if __name__ == "__main__":
    raise SystemExit(main())



