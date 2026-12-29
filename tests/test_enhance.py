#!/usr/bin/env python3
"""Degraded-photo enhance test: blur + noise + stains + dull colour,
then auto_enhance(). Saves before/after side-by-side, prints metrics.
Honest check only — sample is a cartoon avatar, not a real photo."""
import sys
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageDraw

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from sheet_engine import auto_enhance  # noqa: E402

SRC = Path.home() / "workspace/profile-images/user-profile-reference.jpg"
OUT = Path(__file__).resolve().parent


def degrade(img: Image.Image) -> Image.Image:
    arr = cv2.cvtColor(np.array(img.resize((600, 600))), cv2.COLOR_RGB2BGR)
    arr = cv2.GaussianBlur(arr, (9, 9), 0)                    # blur
    noise = np.random.default_rng(7).normal(0, 14, arr.shape)  # grain
    arr = np.clip(arr.astype(float) + noise, 0, 255).astype("uint8")
    arr = cv2.convertScaleAbs(arr, alpha=0.72, beta=28)        # dull/washed
    arr[:, :, 2] = cv2.convertScaleAbs(arr[:, :, 2], alpha=1.12)  # yellow cast
    for (x, y, r) in [(120, 140, 42), (470, 420, 55), (430, 110, 30)]:
        cv2.circle(arr, (x, y), r, (70, 95, 130), -1)          # stains
    arr = cv2.GaussianBlur(arr, (25, 25), 0)
    return Image.fromarray(cv2.cvtColor(arr, cv2.COLOR_BGR2RGB))


def metrics(img: Image.Image) -> dict:
    gray = cv2.cvtColor(np.array(img), cv2.COLOR_RGB2GRAY)
    return {
        "sharpness_laplacian_var": round(float(cv2.Laplacian(gray, cv2.CV_64F).var()), 1),
        "contrast_std": round(float(gray.std()), 1),
        "mean_brightness": round(float(gray.mean()), 1),
    }


def main():
    original = Image.open(SRC).convert("RGB")
    bad = degrade(original)
    fixed = auto_enhance(bad)
    bad.save(OUT / "enhance-degraded.jpg", quality=92)
    fixed.save(OUT / "enhance-fixed.jpg", quality=92)
    combo = Image.new("RGB", (1200, 640), "white")
    combo.paste(bad, (0, 40)); combo.paste(fixed, (600, 40))
    d = ImageDraw.Draw(combo)
    d.text((10, 10), "BEFORE (blur+noise+stains+dull)", fill="black")
    d.text((610, 10), "AFTER auto_enhance (local, no API)", fill="black")
    combo.save(OUT / "enhance-before-after.jpg", quality=92)
    print("degraded:", metrics(bad))
    print("enhanced:", metrics(fixed))
    print("saved:", OUT / "enhance-before-after.jpg")


if __name__ == "__main__":
    main()
