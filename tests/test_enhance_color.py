#!/usr/bin/env python3
"""Colorful real-photo enhance test: degrade (blur/noise/dull/yellow/stains),
run auto_enhance, save before/after. Source saturation verified programmatically."""
import sys
from pathlib import Path
import cv2, numpy as np
from PIL import Image, ImageDraw
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from sheet_engine import auto_enhance

SRC = Path.home() / "workspace/user/files/44106_1_2af5.jpg"  # colorful real photo, sat~104.7
OUT = Path(__file__).resolve().parent

def metrics(img):
    a = np.array(img); gray = cv2.cvtColor(a, cv2.COLOR_RGB2GRAY)
    hsv = np.array(img.convert("HSV")).astype(float)
    return {"saturation_mean": round(float(hsv[:,:,1].mean()),1),
            "sharpness_laplacian_var": round(float(cv2.Laplacian(gray, cv2.CV_64F).var()),1),
            "contrast_std": round(float(gray.std()),1),
            "mean_brightness": round(float(gray.mean()),1),
            "rgb_means": [round(float(a[:,:,i].mean()),1) for i in range(3)]}

def degrade(img):
    arr = cv2.cvtColor(np.array(img), cv2.COLOR_RGB2BGR)
    arr = cv2.GaussianBlur(arr, (9,9), 0)
    noise = np.random.default_rng(7).normal(0, 14, arr.shape)
    arr = np.clip(arr.astype(float)+noise, 0, 255).astype("uint8")
    arr = cv2.convertScaleAbs(arr, alpha=0.72, beta=28)          # dull
    arr[:,:,2] = cv2.convertScaleAbs(arr[:,:,2], alpha=1.12)     # yellow cast (R in BGR)
    h,w = arr.shape[:2]
    for (x,y,r) in [(w//5,h//5,60),(4*w//5,3*h//4,80),(3*w//4,h//6,45)]:
        cv2.circle(arr,(x,y),r,(70,95,130),-1)                   # stains
    arr = cv2.GaussianBlur(arr,(25,25),0)
    return Image.fromarray(cv2.cvtColor(arr, cv2.COLOR_BGR2RGB))

orig = Image.open(SRC).convert("RGB")
orig_small = orig.copy(); orig_small.thumbnail((600,800))
bad = degrade(orig_small); fixed = auto_enhance(bad)
print("original:", metrics(orig_small))
print("degraded:", metrics(bad))
print("enhanced:", metrics(fixed))
w,h = bad.size
combo = Image.new("RGB",(w*2,h+40),"white")
combo.paste(bad,(0,40)); combo.paste(fixed,(w,40))
d=ImageDraw.Draw(combo)
d.text((10,10),"BEFORE colorful degraded",fill="black")
d.text((w+10,10),"AFTER auto_enhance (local, no API)",fill="black")
combo.save(OUT/"enhance-color-before-after.jpg",quality=92)
bad.save(OUT/"enhance-color-degraded.jpg",quality=92)
fixed.save(OUT/"enhance-color-fixed.jpg",quality=92)
print("saved", OUT/"enhance-color-before-after.jpg", combo.size)
