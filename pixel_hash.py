#!/usr/bin/env python3
"""Canonical pixel hash implementation matching internet_transmissions SPEC §9.1.

Normalization version: srgba8-exif-transposed-v1
- Apply EXIF orientation correction
- Convert ICC profile to sRGB when present
- Convert to 8-bit RGBA
- Hash: width (4 bytes BE) || height (4 bytes BE) || RGBA pixel bytes
"""

from __future__ import annotations

import hashlib
from pathlib import Path

try:
    import pillow_heif; pillow_heif.register_heif_opener()
except ImportError:
    pass


def decoded_pixel_hash_v1(path: Path) -> tuple[str, str]:
    """Compute canonical pixel hash.

    Returns:
        (hash_string, normalization_version)
    """
    from PIL import Image, ImageCms, ImageOps

    with Image.open(path) as img:
        # Step 1: Apply EXIF orientation
        img = ImageOps.exif_transpose(img)

        # Step 2: Convert ICC to sRGB if present
        if "icc_profile" in img.info:
            try:
                srgb_profile = ImageCms.createProfile("sRGB")
                img = ImageCms.profileToProfile(img, img.info["icc_profile"], srgb_profile, outputMode="RGBA")
            except Exception:
                # Fall back to direct RGBA conversion if ICC conversion fails
                img = img.convert("RGBA")
        else:
            img = img.convert("RGBA")

        # Step 3: Hash width || height || RGBA bytes
        width, height = img.size
        payload = width.to_bytes(4, "big") + height.to_bytes(4, "big") + img.tobytes()

    return "sha256:" + hashlib.sha256(payload).hexdigest(), "srgba8-exif-transposed-v1"


def sha256_file(path: Path) -> str:
    """Compute SHA-256 of file bytes."""
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(4 * 1024 * 1024), b""):
            digest.update(chunk)
    return "sha256:" + digest.hexdigest()
