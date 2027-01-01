#!/usr/bin/env python3
"""QR Photo Print — Step 1: sheet engine (own code, no external API).

Given a portrait photo, a preset, a copy count and a background choice,
produce an exact-size A4 (210x297 mm, 300 DPI) PDF + JPG preview with the
photos anchored at the TOP of the PORTRAIT page (owner clarification
2026-12-29: page stays portrait 210x297, long side vertical — never a
landscape page, never centered; photos ROTATED sideways/landscape,
face to the side — shop 38x48 cell becomes 48 wide x 38 tall —
arranged from the top, remaining lower photo paper clean).

Backgrounds (owner 2026-12-29): white / light blue / soft grey /
light green / light pink / cream / lavender / original (no change).
All editing is local and free: face crop (OpenCV Haar if available),
background removal (rembg, local model), light auto-enhance.
No paid API, no keys, no uploads.
"""
from __future__ import annotations

import argparse
import io
import json
import math
import os
import sys
from dataclasses import dataclass, asdict

from PIL import Image, ImageDraw, ImageEnhance, ImageOps

DPI = 300
MM_PER_INCH = 25.4
A4_MM = (210.0, 297.0)

# Presets in mm (width x height).
# Owner (2026-12-29): BD shop passport photo is 38x48 — that is the
# shop default. Other sizes kept for customer choice: 40x50 (common
# BD standard), 45x55 (BD govt / legacy MRP form), 35x45 (visa/ICAO).
# Stamp sizes removed entirely (owner 2026-12-29).
# job-form: 300x360 px at 300 DPI == 25.4x30.48 mm.
DEFAULT_PRESET = "passport_shop"
PRESETS = {
    "passport_shop": (38.0, 48.0),  # BD shop default (owner)
    "passport_40x50": (40.0, 50.0),  # common BD standard
    "passport_govt": (45.0, 55.0),   # BD govt / legacy MRP form
    "passport_visa": (35.0, 45.0),   # visa / ICAO
    "job_form": (25.4, 30.48),     # 300x360 px @300dpi
    # Backward-compatible aliases (old names, same sizes as before).
    "passport": (35.0, 45.0),
    "passport_bd": (45.0, 55.0),
}

BACKGROUNDS = {
    "white": (255, 255, 255),
    "light_blue": (173, 216, 240),
    # More soft ID-photo colours (owner 2026-12-29: "আরো কিছু
    # সুন্দর কালার যুক্ত করো"). All pale so the face stays the
    # darkest, clearest part of the photo.
    "soft_grey": (220, 224, 227),
    "light_green": (198, 232, 205),
    "light_pink": (248, 214, 222),
    "cream": (250, 240, 214),
    "lavender": (221, 214, 243),
    "original": None,
}


def mm_to_px(mm: float, dpi: int = DPI) -> int:
    return round(mm / MM_PER_INCH * dpi)


def mm_to_pt(mm: float) -> float:
    return mm / MM_PER_INCH * 72.0


# ---------------------------------------------------------------- crop
def detect_face(img: Image.Image):
    """Return (x, y, w, h) of the largest face, or None.

    Uses OpenCV Haar cascade when cv2 is installed; otherwise None and
    the caller falls back to a center crop with headroom heuristic.
    """
    try:
        import cv2
        import numpy as np
        # Detect on a downscaled copy (owner-approved speed fix
        # 2026-12-29): Haar on the full phone photo was ~0.9s
        # locally, several seconds on Render free. ~480px wide
        # finds the same face; box is scaled back up.
        scale = min(1.0, 480.0 / max(img.size))
        small = img.convert("RGB")
        if scale < 1.0:
            small = small.resize(
                (max(1, round(img.width * scale)),
                 max(1, round(img.height * scale))), Image.BILINEAR)
        arr = np.array(small)
        gray = cv2.cvtColor(arr, cv2.COLOR_RGB2GRAY)
        cascade_path = os.path.join(
            cv2.data.haarcascades,
            "haarcascade_frontalface_default.xml")
        cascade = _haar_cascade(cascade_path)
        faces = cascade.detectMultiScale(
            gray, scaleFactor=1.1, minNeighbors=5,
            minSize=(max(20, round(40 * scale)),
                     max(20, round(40 * scale))))
    except Exception:
        return None  # e.g. OpenCV 5 dropped CascadeClassifier
    if len(faces) == 0:
        return None
    x, y, w, h = max(faces, key=lambda f: f[2] * f[3])
    inv = 1.0 / scale
    return (round(x * inv), round(y * inv),
            round(w * inv), round(h * inv))


_haar = None


def _haar_cascade(path):
    """CascadeClassifier loads XML every call; cache it."""
    global _haar
    if _haar is None:
        import cv2
        _haar = cv2.CascadeClassifier(path)
    return _haar


def crop_to_aspect(img: Image.Image, target_w_mm: float,
                   target_h_mm: float, zoom: float = 1.0,
                   offset_y: float = 0.0) -> tuple[Image.Image, str]:
    """Exact target aspect, ORIGINAL framing at zoom=1.0.

    Owner 2026-12-30: changing the background must not change
    the photo's size/framing — only the customer's zoom slider
    zooms in/out. So zoom=1.0 is exactly the cover-fit framing
    the page shows for the untouched photo (largest target-aspect
    window, centred — same as CSS object-fit:cover), NOT a
    tighter face crop. Background change then only recolours
    the background; the person stays the same size/position.

    zoom: 0.7 (photo smaller, padded) .. 1.8 (photo bigger),
    1.0 = original framing. offset_y: -50 (face up) .. +50
    (face down); shifts the window the opposite way. Zooming
    out / shifting past the edge pads with the photo's own
    border colour, which background removal then replaces.
    """
    zoom = min(max(float(zoom), 0.7), 1.8)
    offset_y = min(max(float(offset_y), -50.0), 50.0)
    aspect = target_w_mm / target_h_mm
    W, H = img.size
    # Largest target-aspect window that fits (cover-fit).
    if W / H > aspect:
        base_h, base_w = float(H), H * aspect
    else:
        base_w, base_h = float(W), W / aspect
    crop_w = base_w / zoom
    crop_h = crop_w / aspect
    left = (W - crop_w) / 2
    top = (H - crop_h) / 2
    # Customer vertical shift: face down (+offset) = window up.
    top -= (offset_y / 100.0) * crop_h * 0.6
    box = (round(left), round(top),
           round(left + crop_w), round(top + crop_h))
    if 0 <= box[0] and 0 <= box[1] and box[2] <= W and box[3] <= H:
        return img.crop(box), "original-framing"
    # Window extends past the photo (zoom out / big shift):
    # pad with the average border colour so no hard edge shows.
    import numpy as np
    arr = np.asarray(img.convert("RGB"), dtype=float)
    border = np.concatenate([arr[0], arr[-1], arr[:, 0], arr[:, -1]])
    pad = tuple(int(v) for v in border.mean(axis=0))
    canvas = Image.new("RGB", (box[2] - box[0], box[3] - box[1]), pad)
    canvas.paste(img.convert("RGB"), (-box[0], -box[1]))
    return canvas, "original-framing"


# ------------------------------------------------------- background
_rembg_session = None
_selfie_interp = None
_bg_method = "rembg u2net_human_seg"
SELFIE_MODEL_URL = (
    "https://storage.googleapis.com/mediapipe-models/"
    "image_segmenter/selfie_segmenter/float16/latest/"
    "selfie_segmenter.tflite")


def _selfie_remove(img: Image.Image) -> Image.Image:
    """MediaPipe selfie segmenter (244KB model, ~120MB RAM) —
    cloud fallback where rembg/u2net_human_seg (~770MB RSS)
    does not fit Render free 512MB. Model downloads once and
    is cached; quality verified close to rembg on shop photos."""
    global _selfie_interp
    import threading
    import urllib.request
    import numpy as np
    from ai_edge_litert.interpreter import Interpreter
    if _selfie_interp is None:
        path = os.environ.get("SELFIE_MODEL_PATH") or os.path.join(
            os.path.expanduser("~"), ".cache", "qr-print",
            "selfie_segmenter.tflite")
        if not os.path.isfile(path):
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = path + ".tmp"
            urllib.request.urlretrieve(SELFIE_MODEL_URL, tmp)
            os.replace(tmp, path)
        interp = Interpreter(model_path=path, num_threads=2)
        interp.allocate_tensors()
        _selfie_interp = (interp, threading.Lock())
    interp, lock = _selfie_interp
    inp = interp.get_input_details()[0]
    out = interp.get_output_details()[0]
    h, w = int(inp["shape"][1]), int(inp["shape"][2])
    arr = np.array(img.convert("RGB").resize((w, h)),
                   dtype=np.float32) / 255.0
    with lock:  # LiteRT interpreter is not thread-safe
        interp.set_tensor(inp["index"], arr[None])
        interp.invoke()
        mask = interp.get_tensor(out["index"])[0]
    if mask.ndim == 3:
        mask = mask[:, :, 0]
    alpha = Image.fromarray(
        (np.clip(mask, 0, 1) * 255).astype("uint8")).resize(img.size)
    cut = img.convert("RGBA")
    cut.putalpha(alpha)
    return cut


def remove_background(img: Image.Image) -> Image.Image:
    """rembg (u2net_human_seg) where available (shop PC);
    selfie-segmenter fallback on the cloud. Raises if neither."""
    global _rembg_session, _bg_method
    try:
        from rembg import new_session, remove
    except Exception:
        _bg_method = "mediapipe selfie_segmenter"
        return _selfie_remove(img)
    if _rembg_session is None:
        _rembg_session = new_session("u2net_human_seg")
    _bg_method = "rembg u2net_human_seg"
    return remove(img.convert("RGB"), session=_rembg_session)



def _remove_fragments(alpha_u8):
    """Drop leftover foreground fragments that are not the subject.

    Owner 2026-12-29 screenshot: a small striped remnant patch sat
    in the photo's bottom-right corner beside the coat, on the new
    light-green background. Such leftovers (source-photo borders,
    watermarks, background objects rembg kept) are globally
    recognisable without per-photo tuning: they are NOT part of
    the main subject component. Remove, for any photo:
    - disconnected solid components that touch a frame edge/corner
      and are small next to the subject, plus tiny stray specks
      anywhere;
    - faint (semi-transparent only) edge-touching patches;
    - small edge-touching pieces joined to the subject only by a
      thin bridge (found by eroding to cores: a piece whose core
      is separate, small and at the frame edge is a fragment; a
      shoulder/arm core is far larger and is kept).
    The main subject itself — coat reaching the bottom/side edges
    included — is the largest component and is never touched.
    Returns (cleaned_alpha_u8, main_solid_mask, removed_mask)."""
    import cv2
    import numpy as np
    h, w = alpha_u8.shape
    img_area = h * w

    def components(mask):
        n, labels, stats, _ = cv2.connectedComponentsWithStats(
            mask.astype("uint8"), 8)
        return n, labels, stats

    def touches_edge(labels, i, margin=0):
        m = labels == i
        if margin:
            m = cv2.dilate(m.astype("uint8"), np.ones(
                (2 * margin + 1, 2 * margin + 1), "uint8")) > 0
        return bool(m[0].any() or m[-1].any()
                    or m[:, 0].any() or m[:, -1].any())

    removed = np.zeros((h, w), bool)

    # Faint patches + solid components, at two thresholds.
    # Tiny specks (<=0.05% of frame, e.g. a white border fleck
    # in a corner, owner zoom 2026-12-30) go at any threshold.
    for thresh, edge_frac, speck_frac in ((16, 0.01, 0.0005),
                                          (128, 0.03, 0.002)):
        n, labels, stats = components(alpha_u8 > thresh)
        if n <= 2:
            continue
        areas = stats[1:, cv2.CC_STAT_AREA]
        main = 1 + int(np.argmax(areas))
        for i in range(1, n):
            if i == main:
                continue
            area = stats[i, cv2.CC_STAT_AREA]
            # Edge fragments: small next to the subject (solid pass
            # also caps by subject share so a real second limb at
            # the edge survives); specks: tiny anywhere.
            if (touches_edge(labels, i)
                    and area <= edge_frac * img_area
                    and area <= 0.08 * stats[main, cv2.CC_STAT_AREA]) \
                    or area <= speck_frac * img_area:
                removed |= labels == i

    # Thin-bridge pieces: erode solid mask to cores.
    solid = alpha_u8 > 128
    r = int(np.clip(round(min(h, w) * 0.005), 2, 5))
    core = cv2.erode(solid.astype("uint8"), cv2.getStructuringElement(
        cv2.MORPH_ELLIPSE, (2 * r + 1, 2 * r + 1))) > 0
    if core.any():
        n, labels, stats = components(core)
        if n > 2:
            areas = stats[1:, cv2.CC_STAT_AREA]
            main_core = 1 + int(np.argmax(areas))
            bad = [i for i in range(1, n) if i != main_core
                   and stats[i, cv2.CC_STAT_AREA]
                   <= 0.02 * stats[main_core, cv2.CC_STAT_AREA]
                   and touches_edge(labels, i, margin=r + 1)]
            if bad:
                # Assign every solid pixel to its nearest core;
                # pixels belonging to a bad core are fragment.
                _, nearest = cv2.distanceTransformWithLabels(
                    (~core).astype("uint8"), cv2.DIST_L2, 5,
                    labelType=cv2.DIST_LABEL_PIXEL)
                coords = np.argwhere(core)
                owner = labels[coords[:, 0], coords[:, 1]]
                assigned = owner[np.clip(nearest - 1, 0,
                                         len(coords) - 1)]
                removed |= solid & np.isin(assigned, bad)

    if removed.any():
        # Also clear the fragment's soft rim, without eating the
        # subject's solid pixels.
        n, labels, stats = components(solid & ~removed)
        main_solid = np.zeros((h, w), bool)
        if n > 1:
            main = 1 + int(np.argmax(stats[1:, cv2.CC_STAT_AREA]))
            main_solid = labels == main
        zone = cv2.dilate(removed.astype("uint8"),
                          np.ones((5, 5), "uint8")) > 0
        alpha_u8 = alpha_u8.copy()
        alpha_u8[zone & ~main_solid] = 0
        alpha_u8[removed] = 0
    else:
        n, labels, stats = components(solid)
        main_solid = np.zeros((h, w), bool)
        if n > 1:
            main = 1 + int(np.argmax(stats[1:, cv2.CC_STAT_AREA]))
            main_solid = labels == main
    return alpha_u8, main_solid, removed


def _printed_rect(rgb):
    """Inner rectangle of a printed photo with a light border,
    or None. A photo-of-a-printed-photo has a near-uniform
    light, low-saturation border strip on its sides; inside it
    the studio background / coat / hair are saturated or dark,
    so the border-like pixel fraction per column/row drops
    sharply at the printed edge. Returns (x0, y0, x1, y1)
    inclusive-exclusive, only when at least three sides show a
    clear strip 3px..12% wide — normal photos return None and
    are untouched."""
    import numpy as np
    sat = rgb.max(axis=2) - rgb.min(axis=2)
    bright = rgb.mean(axis=2)
    border = (bright > 150) & (sat < 45)
    h, w = border.shape

    def inset(frac, limit):
        # Strip: outer columns mostly border-like, then a sharp
        # sustained drop at the printed edge.
        if frac[0] < 0.8:
            return None
        for i in range(3, limit):
            if frac[i] < 0.5 and frac[i:i + 5].mean() < 0.35:
                return i
        return None

    col = border.mean(axis=0)
    row = border.mean(axis=1)
    left = inset(col, int(w * 0.12))
    right_i = inset(col[::-1], int(w * 0.12))
    top = inset(row, int(h * 0.12))
    bottom_i = inset(row[::-1], int(h * 0.12))
    sides = [s is not None
             for s in (left, right_i, top, bottom_i)]
    if sum(sides) < 3:
        return None
    x0 = left or 0
    y0 = top or 0
    x1 = w - right_i if right_i else w
    y1 = h - bottom_i if bottom_i else h
    if x1 - x0 < w * 0.6 or y1 - y0 < h * 0.6:
        return None
    return x0, y0, x1, y1


def refine_mask(cut: Image.Image) -> Image.Image:
    """Minimal mask cleanup ONLY — the person is never edited.

    Owner 2026-12-30, rejecting the previous coat-extension
    approach (mirrored/extrapolated coat fill, colour-matched
    patching, decontamination darkening collar/armpit):
    "তোমার তো এত কিছু এডিট করার দরকার নাই। মেইন বিষয় আমার
    যে ছবিটা সেই ছবিটাকেই তুমি ব্যাকগ্রাউন্ড এর কালারটা
    চেঞ্জ করবে। তাহলেই তো হয়।"

    So: segment the person, composite the UNTOUCHED original
    pixels over the new solid background colour. Where the
    printed photo's white border was, the new background colour
    simply shows. The subject is NEVER extended, mirrored,
    extrapolated or recoloured, and no decontamination touches
    subject colour (it blackened collar/armpit areas).

    The only cleanup, none of which alters the person visibly:
    1) Tighten the alpha ramp, erode ~2px at working size,
       feather — drops the old-background-contaminated rim.
       Owner zoom 2026-12-30: blue fringe remained above both
       ears and a pale dotted fringe along the bottom with the
       gentler ramp; this stronger ramp plus (2) removes it
       without visibly cutting hair/ears/shoulders.
    2) Old-background-colour fringe suppression, alpha only:
       estimate the old background colour cluster(s) from
       transparent pixels (studio colour + printed white
       border), then fade alpha of semi-transparent pixels
       whose colour is close to a cluster, and of boundary-
       band pixels close to a saturated cluster (the ear-tip
       blue). Subject RGB is never recoloured — no
       decontamination, so collar/armpit cannot blacken.
    3) Bottom fade cleanup: in the bottom 10% the segmenter
       alpha fades over the printed border (pale dotted edge,
       washed shirt bottom). Semi alpha there is dropped so
       the coat/shirt edge ends cleanly on the new colour.
    4) Remove leftover fragments that are not the subject
       (e.g. a striped remnant patch in a corner beside the
       coat, owner 2026-12-29) — background debris, not person.
    5) Fill alpha of small holes fully enclosed by the subject
       (segmenter specks inside hair/body) so new-background
       dots do not show inside the person. The pixels shown
       are the original photo pixels, unchanged; the silhouette
       is not extended by a single pixel.
    RGB is returned byte-identical to the input everywhere.
    """
    try:
        import cv2
        import numpy as np
    except Exception:
        return cut
    arr = np.array(cut.convert("RGBA"))
    rgb = arr[:, :, :3].astype("float32")
    alpha = arr[:, :, 3].astype("float32") / 255.0
    h, w = alpha.shape
    if not (alpha <= 0.05).any() or not (alpha >= 0.95).any():
        return cut

    # 1) Tighten ramp + erosion + feather. The ramp is STEEP
    # (owner round 5, 2026-12-30): the segmenter alpha gradient
    # is ~15px wide where the coat meets the printed photo's
    # edge, and the gentler 0.25-0.85 ramp left that whole band
    # semi-transparent — dark coat at 30-60% over a light new
    # background reads as a grey/white border remnant along
    # both coat sides, visible at normal size. A steep ramp
    # centred near the segmenter's own 0.5 boundary keeps the
    # silhouette where the segmenter put it while shrinking
    # the semi-transparent band to ~2px.
    alpha = np.clip((alpha - 0.40) / 0.20, 0.0, 1.0)
    radius = 1
    kernel = cv2.getStructuringElement(
        cv2.MORPH_ELLIPSE, (2 * radius + 1, 2 * radius + 1))
    alpha = cv2.erode(alpha, kernel)
    alpha = cv2.GaussianBlur(alpha, (0, 0), 0.5)

    # 2) Old-background fringe suppression (alpha only).
    low = rgb[alpha <= 0.02]
    if len(low) >= 200:
        bins = (low // 32).astype(int)
        keys = bins[:, 0] * 64 + bins[:, 1] * 8 + bins[:, 2]
        uniq, counts = np.unique(keys, return_counts=True)
        clusters = []
        for key, count in sorted(zip(uniq, counts),
                                 key=lambda kv: -kv[1])[:3]:
            if count < 0.05 * len(low):
                break
            clusters.append(np.median(low[keys == key], axis=0))
        semi = (alpha > 0.02) & (alpha < 0.98)
        solid = (alpha > 0.5).astype("uint8")
        band = (cv2.dilate(solid, np.ones((11, 11), "uint8"))
                - cv2.erode(solid, np.ones((11, 11), "uint8"))) > 0
        for bg in clusters:
            dist = np.sqrt(((rgb - bg) ** 2).sum(axis=2))
            close = np.clip(1.0 - dist / 120.0, 0.0, 1.0)
            alpha = np.where(semi, alpha * (1.0 - close), alpha)
            # Boundary band: only saturated old-bg colours, so a
            # white shirt edge is never eaten by a white border
            # cluster; blue fringe at the ear tip is removed.
            # At the frame's side edges any cluster counts: the
            # printed white border strip beside the coat (and a
            # corner fleck) sits there, a shirt never does.
            edge_zone = np.zeros((h, w), bool)
            edge_zone[:, :max(2, int(w * 0.06))] = True
            edge_zone[:, -max(2, int(w * 0.06)):] = True
            if bg.max() - bg.min() > 40:
                alpha = np.where(band & (dist < 55),
                                 alpha * (dist / 55.0), alpha)
            alpha = np.where(edge_zone & (dist < 55),
                             alpha * (dist / 55.0), alpha)

    # 3) Bottom fade cleanup, then a light feather.
    bot = int(h * 0.90)
    alpha[bot:] = np.where(alpha[bot:] < 0.55, 0.0, alpha[bot:])
    alpha = cv2.GaussianBlur(alpha, (0, 0), 0.5)
    alpha_u8 = np.round(np.clip(alpha, 0.0, 1.0) * 255).astype("uint8")

    # 2) Remove corner/edge leftover fragments (not the subject).
    alpha_u8, _main_solid, _removed = _remove_fragments(alpha_u8)

    # 3) Fill alpha of small enclosed holes only. Large pockets
    #    (e.g. between arm and body) stay background.
    bg = (alpha_u8 <= 128).astype("uint8")
    n, labels, stats, _ = cv2.connectedComponentsWithStats(bg, 8)
    border = set(np.unique(np.concatenate(
        [labels[0], labels[-1], labels[:, 0], labels[:, -1]])))
    small = max(16, int(h * w * 0.002))
    for i in range(1, n):
        if i not in border and stats[i, cv2.CC_STAT_AREA] <= small:
            alpha_u8[labels == i] = 255

    # 3b) Bottom-corner debris: semi-transparent border shadow
    # beside the coat in the bottom corners survives as grey
    # patches. Solid subject there is near-opaque; require
    # high alpha in the corner zones only.
    corner = np.zeros((h, w), bool)
    corner[int(h * 0.78):, :max(2, int(w * 0.10))] = True
    corner[int(h * 0.78):, -max(2, int(w * 0.10)):] = True
    alpha_u8 = np.where(
        corner,
        np.round(np.clip((alpha_u8 / 255.0 - 0.80) / 0.20,
                         0.0, 1.0) * 255).astype("uint8"),
        alpha_u8)

    # 4) Printed-photo border clip (owner round 5): alpha
    # outside the printed inner rectangle is border/shadow
    # debris, never person — the coat in the original photo
    # ends AT the printed edge. Clipping there (after every
    # blur) gives a sharp coat edge against the new colour
    # instead of a grey semi-transparent strip, and removes
    # corner specks. Nothing is extended: pixels inside the
    # rectangle keep their original RGB and the segmenter's
    # silhouette; only border-zone alpha is dropped.
    rect = _printed_rect(rgb)
    if rect is not None:
        x0, y0, x1, y1 = rect
        alpha_u8[:y0, :] = 0
        alpha_u8[y1:, :] = 0
        alpha_u8[:, :x0] = 0
        alpha_u8[:, x1:] = 0

    arr[:, :, 3] = alpha_u8  # RGB untouched, byte-identical
    return Image.fromarray(arr, "RGBA")


def apply_background(img: Image.Image, bg: str) -> tuple[Image.Image, str]:
    color = BACKGROUNDS[bg]
    if color is None:
        return img.convert("RGB"), "original (no change)"
    cut = refine_mask(remove_background(img))
    return compose_background(cut, bg), f"{_bg_method} -> {bg}"


def compose_background(cut: Image.Image, bg: str) -> Image.Image:
    """Finished photo from a cached RGBA cutout: paste on the
    exact selected colour. This is all a background tap does
    now — no re-crop/enhance/segmentation (speed fix)."""
    color = BACKGROUNDS[bg]
    if color is None:
        return cut.convert("RGB")
    base = Image.new("RGB", cut.size, color)
    base.paste(cut, mask=cut.split()[3])
    return base


# Working-size cap + cutout cache (owner-approved speed fix
# 2026-12-29). Enhance/segmentation/refine run on at most
# ~900px; the print cell is only 449x567px, so the sheet is
# still rendered full-size (2480x3508) from the cached cutout.
WORKING_MAX_PX = 900
_CUTOUT_TTL = 2 * 3600
_cutout_cache: dict = {}
import threading as _threading
_cutout_lock = _threading.Lock()


def _cap_working(img: Image.Image) -> Image.Image:
    if max(img.size) <= WORKING_MAX_PX:
        return img
    scale = WORKING_MAX_PX / max(img.size)
    return img.resize((max(1, round(img.width * scale)),
                       max(1, round(img.height * scale))),
                      Image.LANCZOS)


def auto_enhance(img: Image.Image) -> Image.Image:
    """Very light local enhance (owner 2026-12-29: only the
    background colour should change, face colour must stay
    natural). Skin-tone preserving: NO white balance, NO CLAHE,
    NO saturation/brightness/whitening — those shifted face
    colour visibly (gray-world WB alone moved G/B ~+14).
    Only gentle denoise + mild spot smoothing + slight unsharp,
    blended back toward the original so tone stays put."""
    img = img.convert("RGB")
    original = img
    try:
        import cv2
        import numpy as np
        arr = cv2.cvtColor(np.array(img), cv2.COLOR_RGB2BGR)
        # 1) Mild spot smoothing, edge-preserving, low blend.
        # fastNlMeansDenoisingColored removed (owner-approved
        # speed fix 2026-12-29): it was ~93% of enhance time
        # and, blended 0.4 toward the original, barely visible;
        # bilateral smoothing keeps the face smooth.
        smooth = cv2.bilateralFilter(arr, 7, 30, 30)
        arr = cv2.addWeighted(arr, 0.8, smooth, 0.2, 0)
        # 2) Slight unsharp for blur (no colour change).
        blur = cv2.GaussianBlur(arr, (0, 0), 2.0)
        arr = cv2.addWeighted(arr, 1.15, blur, -0.15, 0)
        img = Image.fromarray(cv2.cvtColor(arr, cv2.COLOR_BGR2RGB))
    except Exception:
        pass
    img = ImageEnhance.Sharpness(img).enhance(1.05)
    # Blend toward original: guarantees skin tone stays natural.
    return Image.blend(original, img, 0.4)


# ---------------------------------------------------------------- layout
@dataclass
class Layout:
    page_w_mm: float
    page_h_mm: float
    photo_w_mm: float
    photo_h_mm: float
    cols: int
    rows: int
    gap_x_mm: float
    gap_y_mm: float
    margin_x_mm: float
    margin_y_mm: float
    rotated_photo: bool
    landscape_page: bool

    @property
    def capacity(self) -> int:
        return self.cols * self.rows

    @property
    def gap_mm(self) -> float:
        return self.gap_x_mm

    @property
    def margin_mm(self) -> float:
        return self.margin_x_mm

    @property
    def used_w_mm(self) -> float:
        return (self.cols * self.photo_w_mm
                + (self.cols - 1) * self.gap_x_mm)

    @property
    def used_h_mm(self) -> float:
        return (self.rows * self.photo_h_mm
                + (self.rows - 1) * self.gap_y_mm)

    @property
    def used_area_mm2(self) -> float:
        return self.used_w_mm * self.used_h_mm


def plan_layout(photo_w_mm: float, photo_h_mm: float, count: int,
                gap_x_mm: float = 4.0, gap_y_mm: float = 5.0,
                margin_x_mm: float = 3.0, margin_y_mm: float = 5.0,
                rotate: bool = True,
                safe_margin_mm: float | None = None) -> Layout:
    """Portrait A4 only (210x297, owner 2026-12-29 — never landscape
    page). Arranged from the TOP, shortest block height first
    (most clean paper below), then fewest empty cells in the last
    row, then most columns.

    Orientation (owner 2026-12-29, clarified): max 4 per row;
    per format choose rotated vs upright whichever fits 4 across
    with least waste — never overflow/break the page. With
    rotate=True BOTH orientations are tried, candidates with
    4 across (or all copies, if fewer) win first, then shortest
    block height. Rotated-only made 40x50 / 45x55 only 3 across
    (4 rotated 50/55 mm cells do not fit a 210 mm row) with an
    orphan photo in the last row (4 = 3+1, 16 = 3x5+1) and a
    wide blank strip on the right; upright they fit 4 across in
    complete rows of 4 (quantities are multiples of 4) using
    less paper height. Shop 38x48 and visa 35x45 still win
    rotated (48/45 mm wide, 4 across; shop 4x48 + 3x4 gap +
    2x3 margin = 210 exactly). rotate=False forces upright.
    Horizontal gap 4 mm, side margins 3 mm, vertical gap 5 mm,
    top margin 5 mm — still comfortable to cut, not tight.

    safe_margin_mm (P2, opt-in, default None = unchanged): the
    printer's unprintable edge. When set, every side of the
    photo block stays at least that far from the page edge, so
    a printer that cannot print to 3 mm does not get its driver
    to shrink the whole sheet (photo size would change). The
    layout may then use fewer columns; photo mm size itself
    never changes."""
    if safe_margin_mm is not None:
        safe = float(safe_margin_mm)
        if not 0 <= safe <= 20:
            raise ValueError("safe margin 0-20mm হতে হবে")
        margin_x_mm = max(margin_x_mm, safe)
        margin_y_mm = max(margin_y_mm, safe)
    page_w, page_h = A4_MM
    avail_w = page_w - 2 * margin_x_mm
    avail_h = page_h - 2 * margin_y_mm
    best = None
    for rotated in ((True, False) if rotate else (False,)):
        pw, ph = (photo_h_mm, photo_w_mm) if rotated else (photo_w_mm,
                                                            photo_h_mm)
        max_cols = int((avail_w + gap_x_mm) // (pw + gap_x_mm))
        max_rows = int((avail_h + gap_y_mm) // (ph + gap_y_mm))
        for cols in range(1, min(max_cols, count, 4) + 1):  # max 4/row
            rows = math.ceil(count / cols)
            if rows > max_rows:
                continue
            cand = Layout(page_w, page_h, pw, ph, cols, rows,
                          gap_x_mm, gap_y_mm, margin_x_mm, margin_y_mm,
                          rotated, False)
            empty = cols * rows - count
            # 4-across candidates win first (owner rule), then
            # least height/waste; rotated wins ties so one preset
            # does not flip orientation between quantities.
            key = (0 if cols == min(4, count) else 1,
                   cand.used_h_mm, empty, 0 if rotated else 1,
                   -cols, cand.used_area_mm2)
            if best is None or key < best[0]:
                best = (key, cand)
    if best is None:
        raise ValueError(
            f"{count} copies of {photo_w_mm}x{photo_h_mm}mm do not fit "
            f"on one portrait A4 page with {margin_x_mm}mm margins")
    return best[1]


def render_sheet(photo: Image.Image, layout: Layout, count: int,
                 cut_guides: bool = True) -> Image.Image:
    """Render the A4 sheet at 300 DPI. Photo cells are exact mm size."""
    page = Image.new("RGB",
                     (mm_to_px(layout.page_w_mm),
                      mm_to_px(layout.page_h_mm)),
                     (255, 255, 255))
    cell_w = mm_to_px(layout.photo_w_mm)
    cell_h = mm_to_px(layout.photo_h_mm)
    if layout.rotated_photo:
        # Photo arrives upright (exact preset size, e.g. 38x48);
        # resize to the upright cell (cell_h x cell_w), then rotate
        # sideways so the face points to the side and the placed
        # cell is exactly cell_w x cell_h (48x38) — no distortion.
        cell = photo.resize((cell_h, cell_w), Image.LANCZOS)
        cell = cell.rotate(-90, expand=True)
    else:
        cell = photo.resize((cell_w, cell_h), Image.LANCZOS)
    gap_x = mm_to_px(layout.gap_x_mm)
    gap_y = mm_to_px(layout.gap_y_mm)
    # Anchor top-left within the margin (owner 2026-12-29): photos sit
    # at the top of the page, never centered, so the remaining lower
    # part of the photo paper stays clean/usable.
    start_x = mm_to_px(layout.margin_x_mm)
    start_y = mm_to_px(layout.margin_y_mm)
    draw = ImageDraw.Draw(page)
    placed = []
    for i in range(count):
        r, c = divmod(i, layout.cols)
        x = start_x + c * (cell_w + gap_x)
        y = start_y + r * (cell_h + gap_y)
        page.paste(cell, (x, y))
        placed.append((x, y, cell_w, cell_h))
        if cut_guides:
            draw.rectangle([x - 1, y - 1, x + cell_w, y + cell_h],
                           outline=(180, 180, 180), width=1)
    page.info["placed_cells_px"] = placed
    return page


def save_pdf_exact(sheet: Image.Image, layout: Layout, path: str,
                   jpeg: bytes | None = None):
    """Write a PDF whose page is exactly A4 (points), image full-bleed.
    jpeg: pre-encoded sheet JPEG to embed (speed fix: the sheet
    was JPEG-encoded twice per preview, once for .jpg, once
    for the PDF)."""
    # Minimal hand-written PDF: one page, one JPEG XObject.
    if jpeg is None:
        buf = io.BytesIO()
        sheet.save(buf, "JPEG", quality=95, dpi=(DPI, DPI))
        jpeg = buf.getvalue()
    pw_pt, ph_pt = mm_to_pt(layout.page_w_mm), mm_to_pt(layout.page_h_mm)
    objects = []
    objects.append(b"<< /Type /Catalog /Pages 2 0 R >>")
    objects.append(b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>")
    objects.append(
        f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {pw_pt:.2f} "
        f"{ph_pt:.2f}] /Resources << /XObject << /Im0 4 0 R >> >> "
        f"/Contents 5 0 R >>".encode())
    objects.append(
        f"<< /Type /XObject /Subtype /Image /Width {sheet.width} "
        f"/Height {sheet.height} /ColorSpace /DeviceRGB "
        f"/BitsPerComponent 8 /Filter /DCTDecode /Length {len(jpeg)} >>"
        .encode() + b"\nstream\n" + jpeg + b"\nendstream")
    content = (f"q {pw_pt:.2f} 0 0 {ph_pt:.2f} 0 0 cm /Im0 Do Q"
               .encode())
    objects.append(b"<< /Length " + str(len(content)).encode()
                   + b" >>\nstream\n" + content + b"\nendstream")
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, obj in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + obj + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n".encode()
    out += b"0000000000 65535 f \n"
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += (f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
            f"startxref\n{xref}\n%%EOF\n").encode()
    with open(path, "wb") as f:
        f.write(out)


# ---------------------------------------------------------------- main
def _cutout_for(input_path: str, photo_w: float, photo_h: float,
                enhance: bool, zoom: float, offset_y: float):
    """RGBA cutout for one photo+framing, cached 2h.

    Background colour is NOT part of the key: tapping another
    colour reuses this cutout and only re-composites (the big
    speed win). Zoom/offset/preset/photo change = new key =
    cache miss, exactly as it must be. Keyed by file CONTENT
    hash, so re-uploads of the same photo also hit."""
    import hashlib
    import time
    with open(input_path, "rb") as fh:
        digest = hashlib.sha256(fh.read()).hexdigest()
    key = (digest, photo_w, photo_h, bool(enhance),
           round(min(max(float(zoom), 0.7), 1.8), 4),
           round(min(max(float(offset_y), -50.0), 50.0), 4))
    now = time.time()
    with _cutout_lock:
        hit = _cutout_cache.get(key)
        if hit and now - hit[4] < _CUTOUT_TTL:
            return hit[0], hit[1], hit[2], hit[3], True
        for old in [k for k, v in _cutout_cache.items()
                    if now - v[4] >= _CUTOUT_TTL]:
            del _cutout_cache[old]
    img = ImageOps.exif_transpose(Image.open(input_path)).convert("RGB")
    cropped, crop_method = crop_to_aspect(img, photo_w, photo_h,
                                          zoom=zoom, offset_y=offset_y)
    cropped = _cap_working(cropped)
    if enhance:
        # Enhance BEFORE background replacement, so nothing
        # tints the pure selected background colour; face
        # colour stays natural (see auto_enhance).
        cropped = auto_enhance(cropped)
    cut = refine_mask(remove_background(cropped))
    with _cutout_lock:
        if len(_cutout_cache) >= 24:  # bound RAM on Render free
            oldest = min(_cutout_cache,
                         key=lambda k: _cutout_cache[k][4])
            del _cutout_cache[oldest]
        _cutout_cache[key] = (cut, cropped, crop_method,
                              _bg_method, now)
    return cut, cropped, crop_method, _bg_method, False


def prepare_single_photo(input_path: str, preset: str, bg: str,
                         custom_mm=None, enhance: bool = True,
                         zoom: float = 1.0,
                         offset_y: float = 0.0) -> tuple[Image.Image, dict]:
    """One finished photo cell: crop/framing (zoom/offset), local
    enhance, then the SELECTED background applied. Exact preset
    pixels at 300 DPI. This is the image that goes to the optional
    AI edit (owner 2026-12-29: system changes the background FIRST,
    then AI cleans leftover spots/halo the local cut missed)."""
    photo_w, photo_h = custom_mm if custom_mm else PRESETS[preset]
    cut, cropped, crop_method, bg_method, cached = _cutout_for(
        input_path, photo_w, photo_h, enhance, zoom, offset_y)
    # 'original' = the untouched (enhanced) photo, never the
    # cutout with alpha dropped.
    with_bg = (cropped.convert("RGB") if bg == "original"
               else compose_background(cut, bg))
    if bg != "original":
        bg_method = f"{bg_method} -> {bg}"
    else:
        bg_method = "original (no change)"
    cell = with_bg.resize((mm_to_px(photo_w), mm_to_px(photo_h)),
                          Image.LANCZOS)
    meta = {
        "preset": preset if not custom_mm else "custom",
        "photo_mm": [photo_w, photo_h],
        "background": bg,
        "background_method": bg_method,
        "crop_method": crop_method,
        "zoom": min(max(float(zoom), 0.7), 1.8),
        "offset_y": min(max(float(offset_y), -50.0), 50.0),
        "enhance": enhance,
        "cutout_cached": cached,
    }
    return cell, meta


def cell_from_finished_image(image_bytes: bytes, photo_w: float,
                             photo_h: float) -> Image.Image:
    """Exact-size cell from an already-finished single photo (the
    AI-edited return). Centre-crop to the preset aspect only if the
    AI changed dimensions; NO background removal, NO enhance —
    the background in it is already the selected colour."""
    img = ImageOps.exif_transpose(
        Image.open(io.BytesIO(image_bytes))).convert("RGB")
    aspect = photo_w / photo_h
    w, h = img.size
    if abs(w / h - aspect) > 0.01:
        if w / h > aspect:
            nw = round(h * aspect)
            img = img.crop(((w - nw) // 2, 0, (w - nw) // 2 + nw, h))
        else:
            nh = round(w / aspect)
            img = img.crop((0, (h - nh) // 2, w, (h - nh) // 2 + nh))
    return img.resize((mm_to_px(photo_w), mm_to_px(photo_h)),
                      Image.LANCZOS)


def layout_sheet_from_cell(cell: Image.Image, photo_w: float,
                           photo_h: float, count: int,
                           out_prefix: str,
                           gap_x_mm: float = 4.0, gap_y_mm: float = 5.0,
                           margin_x_mm: float = 3.0,
                           margin_y_mm: float = 5.0,
                           rotate: bool = True,
                           safe_margin_mm: float | None = None) -> dict:
    """Lay a finished single photo out on the A4 sheet + PDF/JPG.
    No crop, no enhance, no background work happens here."""
    layout = plan_layout(photo_w, photo_h, count, gap_x_mm, gap_y_mm,
                         margin_x_mm, margin_y_mm, rotate=rotate,
                         safe_margin_mm=safe_margin_mm)
    sheet = render_sheet(cell, layout, count)
    pdf_path = out_prefix + ".pdf"
    jpg_path = out_prefix + ".jpg"
    buf = io.BytesIO()
    sheet.save(buf, "JPEG", quality=92, dpi=(DPI, DPI))
    with open(jpg_path, "wb") as fh:
        fh.write(buf.getvalue())
    save_pdf_exact(sheet, layout, pdf_path, jpeg=buf.getvalue())
    return {
        "count": count,
        "layout": asdict(layout),
        "capacity": layout.capacity,
        "anchor": "top-left",
        "gap_x_mm": layout.gap_x_mm,
        "gap_y_mm": layout.gap_y_mm,
        "margin_x_mm": layout.margin_x_mm,
        "margin_y_mm": layout.margin_y_mm,
        "safe_margin_mm": safe_margin_mm,
        "block_top_mm": layout.margin_y_mm,
        "clean_below_mm": round(layout.page_h_mm - layout.margin_y_mm
                                - layout.used_h_mm, 1),
        "used_area_mm2": round(layout.used_area_mm2, 1),
        "cell_px": [mm_to_px(layout.photo_w_mm),
                    mm_to_px(layout.photo_h_mm)],
        "page_px": [sheet.width, sheet.height],
        "page_pt": [round(mm_to_pt(layout.page_w_mm), 2),
                    round(mm_to_pt(layout.page_h_mm), 2)],
        "pdf": pdf_path,
        "jpg": jpg_path,
    }


def make_sheet(input_path: str, preset: str, count: int, bg: str,
               out_prefix: str, custom_mm=None, enhance: bool = True,
               gap_x_mm: float = 4.0, gap_y_mm: float = 5.0,
               margin_x_mm: float = 3.0, margin_y_mm: float = 5.0,
               rotate: bool = True, zoom: float = 1.0,
               offset_y: float = 0.0,
               safe_margin_mm: float | None = None) -> dict:
    cell, meta = prepare_single_photo(
        input_path, preset, bg, custom_mm=custom_mm,
        enhance=enhance, zoom=zoom, offset_y=offset_y)
    photo_w, photo_h = meta["photo_mm"]
    # Single finished photo (upright, selected background) so the
    # customer page can show it inside the crop frame itself.
    single_path = out_prefix + "_single.jpg"
    cell.save(single_path, "JPEG", quality=92, dpi=(DPI, DPI))
    result = layout_sheet_from_cell(
        cell, photo_w, photo_h, count, out_prefix,
        gap_x_mm=gap_x_mm, gap_y_mm=gap_y_mm,
        margin_x_mm=margin_x_mm, margin_y_mm=margin_y_mm,
        rotate=rotate, safe_margin_mm=safe_margin_mm)
    return {**meta, **result, "single_jpg": single_path}

# ------------------------------------------------- ID card / JPG edges
# UPDATE-PLAN SHOULD "ID card/JPG কিনারা". Geometry + warning data
# only -- doc_print.py owns the actual ID/JPG A4 rendering and calls
# these (wiring note in the handoff report). Nothing here touches
# background removal, prices or sizes: ID card stays 100mm wide.

ID_CARD_WIDTH_MM = 100.0     # owner 2026-12-29, unchanged
A4_PRINT_MARGIN_PX = 150     # doc_print A4_MARGIN (~12.7mm)


def normalize_bangla_digits(text: str) -> str:
    """'১-৩,৫' -> '1-3,5' (also en/em dash -> '-'), so a page range
    typed with Bangla numerals parses. doc_print.parse_page_range
    should run its input through this; the customer page already
    normalizes before sending."""
    return (str(text or "")
            .translate(str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789"))
            .replace("–", "-").replace("—", "-"))


def idcard_placements(sizes, page_px=(2480, 3508),
                      margin_px=A4_PRINT_MARGIN_PX, gap_px=180,
                      card_width_mm=ID_CARD_WIDTH_MM):
    """Where each ID-card side goes on the A4 page.

    sizes: [(w_px, h_px), ...] front (+ optional back).
    Returns [{box:(x,y,w,h), rotate:bool, width_mm, height_mm}].

    Portrait uploads (card photographed upright, h>w) used to be
    height-capped, ending up well under 100mm wide. They are now
    planned rotated 90 degrees (photocopy style, text sideways)
    so the printed card is the full 100mm wide like a landscape
    upload. Only if the pair still cannot fit the page height are
    both scaled down together, and width_mm then reports the true
    smaller width instead of pretending."""
    page_w, page_h = page_px
    card_w = mm_to_px(card_width_mm)
    planned = []
    for w, h in sizes:
        rotate = h > w
        ew, eh = (h, w) if rotate else (w, h)   # effective size
        planned.append({"rotate": rotate,
                        "h": round(card_w * eh / ew)})
    avail_h = page_h - 2 * margin_px
    total = sum(p["h"] for p in planned) + gap_px * (len(planned) - 1)
    scale = min(1.0, avail_h / total) if total > avail_h else 1.0
    widths = [round(card_w * scale)] * len(planned)
    heights = [round(p["h"] * scale) for p in planned]
    total = sum(heights) + gap_px * (len(planned) - 1)
    y = (page_h - total) // 2            # pair centred vertically
    out = []
    for p, w_px, h_px in zip(planned, widths, heights):
        out.append({
            "box": ((page_w - w_px) // 2, y, w_px, h_px),
            "rotate": p["rotate"],
            "width_mm": round(w_px / DPI * MM_PER_INCH, 1),
            "height_mm": round(h_px / DPI * MM_PER_INCH, 1),
        })
        y += h_px + gap_px
    return out


def draw_cut_guides(canvas, boxes, colour=(150, 150, 150),
                    offset_px=6, dash_px=18, width_px=2):
    """Dashed cut guide just OUTSIDE each placed card/photo box, so
    a white card on white paper can be cut straight. Drawn outside
    the box: the card image itself is never overdrawn."""
    draw = ImageDraw.Draw(canvas)
    for x, y, w, h in boxes:
        x0, y0 = x - offset_px, y - offset_px
        x1, y1 = x + w + offset_px, y + h + offset_px
        for sx, sy, ex, ey in ((x0, y0, x1, y0), (x0, y1, x1, y1),
                               (x0, y0, x0, y1), (x1, y0, x1, y1)):
            length = max(abs(ex - sx), abs(ey - sy))
            steps = max(1, length // dash_px)
            for i in range(steps + 1):
                if i % 2:
                    continue
                t0, t1 = i / (steps + 1), (i + 1) / (steps + 1)
                draw.line([sx + (ex - sx) * t0, sy + (ey - sy) * t0,
                           sx + (ex - sx) * t1, sy + (ey - sy) * t1],
                          fill=colour, width=width_px)
    return canvas


def image_print_warning(img_w_px, img_h_px, print_w_mm, print_h_mm):
    """Effective DPI of an image printed at print_w x print_h mm.
    level: 'ok' >=150dpi, 'low' 100-149 (a bit soft), 'very_low'
    <100 (visibly blurry). message_bn is customer-facing, empty
    when ok. Warning only -- printing is never blocked."""
    if not img_w_px or not img_h_px:
        return {"dpi": 0, "level": "very_low",
                "message_bn": "ছবিটা পড়া যাচ্ছে না।"}
    dpi = min(img_w_px / (print_w_mm / MM_PER_INCH),
              img_h_px / (print_h_mm / MM_PER_INCH))
    dpi = round(dpi)
    if dpi >= 150:
        level, msg = "ok", ""
    elif dpi >= 100:
        level = "low"
        msg = ("ছবিটা একটু ছোট — বড় করে ছাপলে সামান্য ঝাপসা "
               "হতে পারে। বড় ছবি থাকলে সেটা দিন।")
    else:
        level = "very_low"
        msg = ("ছবিটা অনেক ছোট — এই মাপে ছাপলে ঝাপসা হবে। "
               "বড়/পরিষ্কার ছবি থাকলে সেটা দিন, "
               "নাহলে এভাবেই ছাপা যাবে।")
    return {"dpi": dpi, "level": level, "message_bn": msg}


def jpg_a4_print_warning(img_w_px, img_h_px,
                         page_px=(2480, 3508),
                         margin_px=A4_PRINT_MARGIN_PX):
    """Warning data for a JPG/PNG printed fit-to-A4 (doc_print
    image_to_a4_pdf geometry: aspect kept inside the margins)."""
    if not img_w_px or not img_h_px:
        return image_print_warning(0, 0, 1, 1)
    box_w = page_px[0] - 2 * margin_px
    box_h = page_px[1] - 2 * margin_px
    scale = min(box_w / img_w_px, box_h / img_h_px)
    print_w_mm = img_w_px * scale / DPI * MM_PER_INCH
    print_h_mm = img_h_px * scale / DPI * MM_PER_INCH
    return image_print_warning(img_w_px, img_h_px,
                               print_w_mm, print_h_mm)


def idcard_print_warning(img_w_px, img_h_px):
    """Warning data for one ID-card side printed 100mm wide
    (portrait sides rotate, so effective size swaps)."""
    if not img_w_px or not img_h_px:
        return image_print_warning(0, 0, 1, 1)
    ew, eh = ((img_h_px, img_w_px) if img_h_px > img_w_px
              else (img_w_px, img_h_px))
    h_mm = ID_CARD_WIDTH_MM * eh / ew
    return image_print_warning(ew, eh, ID_CARD_WIDTH_MM, h_mm)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("input")
    ap.add_argument("--preset", default=DEFAULT_PRESET,
                    choices=sorted(PRESETS))
    ap.add_argument("--custom", help="custom size WxH in mm, e.g. 30x40")
    ap.add_argument("--count", type=int, default=8)
    ap.add_argument("--background", default="white",
                    choices=sorted(BACKGROUNDS))
    ap.add_argument("--out", required=True, help="output prefix")
    ap.add_argument("--no-enhance", action="store_true")
    ap.add_argument("--zoom", type=float, default=1.0,
                    help="0.7 wider .. 1.8 tighter (default 1.0)")
    ap.add_argument("--offset-y", type=float, default=0.0,
                    help="-50 face up .. +50 face down")
    ap.add_argument("--no-rotate", action="store_true",
                    help="keep faces upright (default: rotated sideways)")
    args = ap.parse_args(argv)
    custom = None
    if args.custom:
        w, h = args.custom.lower().split("x")
        custom = (float(w), float(h))
    result = make_sheet(args.input, args.preset, args.count,
                        args.background, args.out, custom_mm=custom,
                        enhance=not args.no_enhance,
                        rotate=not args.no_rotate, zoom=args.zoom,
                        offset_y=args.offset_y)
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
