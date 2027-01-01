#!/usr/bin/env python3
"""Optional AI image edit (OpenRouter OR OpenAI) for QR Photo Print.

Only used when the shop owner pastes an API key in the desktop
app Settings (stored locally, DPAPI on Windows) or sets env, AND
the customer ticks 'ভালো এডিট' and the shop approves.
Provider: AI_PROVIDER=openai|openrouter (default: whichever key
is set, OpenRouter first). OpenAI: OPENAI_API_KEY +
OPENAI_IMAGE_MODEL (default gpt-image-1), POST /v1/images/edits
multipart. Owner already has an OpenAI key (2026-12-29). Default flow stays
fully local/free. The key is read from env only — never hardcode it,
never log it, never send it to the browser.

Model: OPENROUTER_IMAGE_MODEL env (owner picks any image model).
Cheapest candidates found 2026-12-29 (verify slug + live price on
OpenRouter before use; prices change):
  - openai/gpt-image-2 (low quality)  ~$0.006/image measured
  - Recraft V4.1 Flash                ~$0.007/image
  - FLUX Klein (768px/1K)             ~$0.008-0.009/image
  - Meta Muse Image / Muse Image 2    ~$0.01/image
All roughly 1-1.5 taka per photo. The model MUST accept image input
(editing); a text-only model will not work.

Money/identity safety (DEEP-AUDIT S4/S6): a paid attempt is
reserved in ai_security BEFORE the provider call (fail closed);
the returned image is validated against the original (decode,
size/aspect, corner background colour, face position/similarity)
before it can be used or charged as AI edit. A rejected output
raises AiOutputRejected — caller falls back to the normal edit
and the customer is NOT charged the +2 taka.

API (verified 2026-12-29): POST https://openrouter.ai/api/v1/images
JSON {model, prompt, input_references:[{type:"image_url",
image_url:{url:"data:image/jpeg;base64,..."}}]}
Response: data[0].b64_json (+ usage.cost when provided).
"""
from __future__ import annotations

import base64
import json
import os
import urllib.error
import urllib.request

API_URL = "https://openrouter.ai/api/v1/images"
OPENAI_API_URL = "https://api.openai.com/v1/images/edits"
DEFAULT_MODEL = "openai/gpt-image-2"
OPENAI_DEFAULT_MODEL = "gpt-image-1"

# Operator-selectable OpenRouter IMAGE-EDIT models (desktop
# dropdown in Settings > AI এডিট).  Every entry accepts image
# input (editing), not text only.  Slugs checked 2026-12-31;
# prices move, so notes are guidance only -- the daily cap /
# budget estimate in estimate_cost_usd() is unchanged by choice.
# A custom id may be typed instead (vendor/model).
IMAGE_MODELS = [
    {"id": "openai/gpt-image-2",
     "label": "GPT Image 2 (default)",
     "note": "এখনকার default; ছবিপ্রতি প্রায় ১–১.৫ টাকা"},
    {"id": "google/gemini-3.1-flash-image",
     "label": "Gemini 3.1 Flash Image",
     "note": "Gemini ছবি model; নির্দেশ মানায় ভালো"},
    {"id": "google/gemini-3.1-flash-lite-image",
     "label": "Gemini 3.1 Flash Lite Image",
     "note": "Gemini-র সস্তা ধাপ"},
    {"id": "google/gemini-3-pro-image",
     "label": "Gemini 3 Pro Image",
     "note": "Gemini-র সবচেয়ে ভালো ধাপ; খরচ বেশি"},
    {"id": "qwen/qwen-image-2.1-turbo",
     "label": "Qwen Image 2.1 Turbo",
     "note": "Qwen ছবি model; দ্রুত, সস্তা ধাপ"},
    {"id": "recraft/recraft-v4.1",
     "label": "Recraft V4.1",
     "note": "Recraft ছবি model"},
    {"id": "black-forest-labs/flux.2-klein-4b",
     "label": "FLUX.2 Klein 4B",
     "note": "FLUX-এর সস্তা/দ্রুত ধাপ"},
]


def image_model_info(model_id):
    """Catalog entry for ``model_id`` or None (custom model)."""
    for entry in IMAGE_MODELS:
        if entry["id"] == model_id:
            return dict(entry)
    return None


def image_model_label(model_id) -> str:
    info = image_model_info(model_id)
    return info["label"] if info else f"নিজের model ({model_id})"
TIMEOUT = 120

# Order (owner 2026-12-29): the system applies the SELECTED
# background first; this AI step then cleans leftover spots/halo/
# patches the local cut missed. Face identity must not change:
# official photos get rejected if the person looks different.
def build_prompt(background_name: str = "",
                 background_hex: str = "") -> str:
    if background_hex:
        bg = (f"The background of this photo has already been set to "
              f"a solid {background_name} colour ({background_hex}). "
              f"Keep the background EXACTLY that solid colour, flat "
              f"and uniform everywhere. Remove any leftover spots, "
              f"halo, patches, fringes or remnants of the old "
              f"background around the hair, ears, neck, shoulders "
              f"and in the corners, blending them into that exact "
              f"background colour. ")
    else:
        bg = ("Keep the background exactly as it is. Remove any "
              "leftover spots, halo or patches. ")
    return (
        "Restore this ID/passport photo. " + bg +
        "Keep the exact same person: same face, same facial "
        "features, same expression, same hair, same clothes, same "
        "pose and framing. Make the photo look clean and beautiful, "
        "but do NOT reshape, slim, or change the face in any way. "
        "Also fix: blur/sharpness, stains and spots on the person, "
        "dull or yellowed colors, lighting and contrast. "
        "Photorealistic, natural skin."
    )


PROMPT = build_prompt()


def provider() -> str:
    """'openai' or 'openrouter'. Explicit AI_PROVIDER wins; else
    whichever key is present (OpenRouter first, historic default)."""
    chosen = os.environ.get("AI_PROVIDER", "").strip().lower()
    if chosen in ("openai", "openrouter"):
        return chosen
    if os.environ.get("OPENROUTER_API_KEY", "").strip():
        return "openrouter"
    if os.environ.get("OPENAI_API_KEY", "").strip():
        return "openai"
    return "openrouter"


def _key() -> str:
    env = ("OPENAI_API_KEY" if provider() == "openai"
           else "OPENROUTER_API_KEY")
    return os.environ.get(env, "").strip()


def configured() -> bool:
    return bool(_key())


def model_name() -> str:
    if provider() == "openai":
        return (os.environ.get("OPENAI_IMAGE_MODEL", "").strip()
                or OPENAI_DEFAULT_MODEL)
    return (os.environ.get("OPENROUTER_IMAGE_MODEL", "").strip()
            or DEFAULT_MODEL)


def build_request(image_bytes: bytes, mime: str = "image/jpeg",
                  background_name: str = "",
                  background_hex: str = "") -> dict:
    request = {
        "model": model_name(),
        "prompt": build_prompt(background_name, background_hex),
        "input_references": [{
            "type": "image_url",
            "image_url": {
                "url": f"data:{mime};base64,"
                       + base64.b64encode(image_bytes).decode(),
            },
        }],
    }
    # output_format is rejected (not ignored) by models that do
    # not advertise it (e.g. Gemini image models), so send it
    # only for the families known to accept it.  The default
    # model keeps the exact previous request shape.
    if model_name().lower().startswith(
            ("openai/", "black-forest-labs/flux")):
        request["output_format"] = "jpeg"
    return request


# Per-call cost ESTIMATES (USD) used only when the provider does
# not report a cost — OpenAI image edits never do, so without an
# estimate the daily budget cap ($0.50) could never trigger and
# only the call-count cap protected the shop's money. Estimates
# are deliberately a little high (output image + input image
# tokens at the quality we request) so the cap stops early, not
# late. Override with AI_ESTIMATED_COST_USD if prices change.
_OPENAI_ESTIMATE_USD = {          # model -> quality -> USD/call
    "gpt-image-1": {"low": 0.02, "medium": 0.06, "high": 0.20,
                     "auto": 0.06},
    "gpt-image-1-mini": {"low": 0.01, "medium": 0.02, "high": 0.06,
                          "auto": 0.02},
    "gpt-image-2": {"low": 0.02, "medium": 0.06, "high": 0.20,
                    "auto": 0.06},
}
_OPENROUTER_ESTIMATE_USD = 0.02   # known models are ~$0.006-0.01
_OPENROUTER_KNOWN_PREFIXES = (
    "openai/gpt-image", "recraft/", "black-forest-labs/flux",
    "meta-llama/", "google/gemini", "qwen/",
)
_OPENROUTER_UNKNOWN_ESTIMATE_USD = 0.05  # unknown model: assume dear


def estimate_cost_usd() -> float:
    """Estimated USD for one call with the current provider/model/
    quality. Always > 0 so the budget cap can trigger."""
    override = os.environ.get("AI_ESTIMATED_COST_USD", "").strip()
    if override:
        try:
            v = float(override)
            if v > 0:
                return v
        except ValueError:
            pass
    if provider() == "openai":
        quality = os.environ.get(
            "OPENAI_IMAGE_QUALITY", "low").strip().lower() or "low"
        table = _OPENAI_ESTIMATE_USD.get(model_name())
        if table:
            return table.get(quality, table["auto"])
        return 0.06               # unknown OpenAI image model
    if model_name().lower().startswith(_OPENROUTER_KNOWN_PREFIXES):
        return _OPENROUTER_ESTIMATE_USD
    return _OPENROUTER_UNKNOWN_ESTIMATE_USD


def parse_response(payload: dict) -> tuple[bytes, float | None]:
    data = payload.get("data") or []
    if not data or not data[0].get("b64_json"):
        raise ValueError("AI edit থেকে ছবি আসেনি। আবার চেষ্টা করুন।")
    try:
        raw = base64.b64decode(data[0]["b64_json"], validate=True)
    except Exception:
        raise ValueError("AI edit-এর ছবি ঠিক আসেনি।") from None
    if len(raw) < 100 or len(raw) > 20 * 1024 * 1024:
        raise ValueError("AI edit-এর ছবি ঠিক আসেনি।")
    cost = (payload.get("usage") or {}).get("cost")
    return raw, (float(cost) if cost is not None else None)


def build_openai_multipart(image_bytes: bytes, mime: str,
                           background_name: str,
                           background_hex: str) -> tuple[bytes, str]:
    """multipart/form-data for OpenAI /v1/images/edits (stdlib)."""
    import secrets as _secrets
    boundary = "----PhotoPrintQR" + _secrets.token_hex(12)
    ext = "png" if "png" in mime else "jpg"
    parts = []
    def field(name, value):
        parts.append(
            f"--{boundary}\r\nContent-Disposition: form-data; "
            f'name="{name}"\r\n\r\n{value}\r\n'.encode())
    field("model", model_name())
    field("prompt", build_prompt(background_name, background_hex))
    field("quality", os.environ.get("OPENAI_IMAGE_QUALITY", "low"))
    field("output_format", "jpeg")
    parts.append(
        f"--{boundary}\r\nContent-Disposition: form-data; "
        f'name="image"; filename="photo.{ext}"\r\n'
        f"Content-Type: {mime}\r\n\r\n".encode()
        + image_bytes + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


class AiOutputRejected(ValueError):
    """AI returned an image that fails identity/background
    validation (S6). Caller must fall back to the normal edit
    and must NOT charge the AI +2 taka."""


def _decode_image(data: bytes):
    import io
    from PIL import Image, ImageOps
    with Image.open(io.BytesIO(data)) as im:
        im.verify()
    img = ImageOps.exif_transpose(
        Image.open(io.BytesIO(data))).convert("RGB")
    img.load()
    return img


def _corner_colours(img) -> list[tuple[int, int, int]]:
    """Median colour of each corner patch (background area)."""
    w, h = img.size
    pw, ph = max(4, w // 12), max(4, h // 12)
    corners = []
    for box in ((0, 0, pw, ph), (w - pw, 0, w, ph),
                (0, h - ph, pw, h), (w - pw, h - ph, w, h)):
        patch = img.crop(box).resize((1, 1))
        corners.append(patch.getpixel((0, 0)))
    return corners


def _colour_distance(a, b) -> float:
    return sum(abs(int(x) - int(y)) for x, y in zip(a, b)) / 3.0


def _hex_rgb(text: str):
    text = (text or "").strip().lstrip("#")
    if len(text) != 6:
        return None
    try:
        return tuple(int(text[i:i + 2], 16) for i in (0, 2, 4))
    except ValueError:
        return None


def validate_ai_output(original_bytes: bytes, edited_bytes: bytes,
                       background_hex: str = "") -> dict:
    """S6 validation of an AI-edited photo against the finished
    original (background already applied). Returns
    {ok, reasons[], checks{...}}. Face/hair/dress/framing must
    stay the same person in the same place; background corners
    must stay the selected solid colour (or, for 'original',
    match the original corners)."""
    reasons: list[str] = []
    checks: dict = {}
    try:
        original = _decode_image(original_bytes)
    except Exception:
        return {"ok": False, "reasons": ["original-undecodable"],
                "checks": checks}
    try:
        edited = _decode_image(edited_bytes)
    except Exception:
        return {"ok": False, "reasons": ["edited-undecodable"],
                "checks": checks}
    checks["original_size"] = list(original.size)
    checks["edited_size"] = list(edited.size)
    if edited.width < 200 or edited.height < 200:
        reasons.append("edited-too-small")
    if edited.width * edited.height > 40_000_000:
        reasons.append("edited-too-large")
    orig_aspect = original.width / original.height
    edit_aspect = edited.width / edited.height
    checks["aspect_diff"] = round(
        abs(edit_aspect - orig_aspect) / orig_aspect, 4)
    if checks["aspect_diff"] > 0.02:
        # Aspect change = framing change / silent crop later.
        reasons.append("aspect-changed")
    # Corner background colour.
    expected = _hex_rgb(background_hex)
    edited_corners = _corner_colours(edited)
    if expected is not None:
        distances = [_colour_distance(c, expected)
                     for c in edited_corners]
    else:
        distances = [_colour_distance(a, b) for a, b in zip(
            edited_corners, _corner_colours(original))]
    checks["corner_distance_max"] = round(max(distances), 1)
    if max(distances) > 38:
        reasons.append("background-colour-changed")
    # Face position + similarity (when a face is detectable).
    try:
        import sheet_engine
        orig_face = sheet_engine.detect_face(original)
        edit_face = sheet_engine.detect_face(edited)
    except Exception:
        orig_face = edit_face = None
    checks["face_found_original"] = orig_face is not None
    checks["face_found_edited"] = edit_face is not None
    if orig_face is not None and edit_face is None:
        reasons.append("face-lost")
    elif orig_face is not None and edit_face is not None:
        ox, oy, ow, oh = orig_face
        ex, ey, ew, eh = edit_face
        # Compare in relative coordinates (AI may return a
        # different pixel size at the same aspect).
        ocx, ocy = (ox + ow / 2) / original.width, \
            (oy + oh / 2) / original.height
        ecx, ecy = (ex + ew / 2) / edited.width, \
            (ey + eh / 2) / edited.height
        checks["face_centre_shift"] = [
            round(abs(ecx - ocx), 3), round(abs(ecy - ocy), 3)]
        if abs(ecx - ocx) > 0.12 or abs(ecy - ocy) > 0.12:
            reasons.append("face-moved")
        size_ratio = (ew / edited.width) / (ow / original.width)
        checks["face_size_ratio"] = round(size_ratio, 3)
        if not 0.72 <= size_ratio <= 1.38:
            reasons.append("face-size-changed")
        # Pixel similarity inside the face box: cleanup/enhance
        # is fine, a different person is not.
        from PIL import Image
        o_crop = original.crop(
            (ox, oy, ox + ow, oy + oh)).convert("L") \
            .resize((64, 64))
        e_crop = edited.crop(
            (ex, ey, ex + ew, ey + eh)).convert("L") \
            .resize((64, 64))
        o_px, e_px = list(o_crop.getdata()), list(e_crop.getdata())
        mad = sum(abs(a - b) for a, b in zip(o_px, e_px)) / len(o_px)
        checks["face_pixel_diff"] = round(mad, 1)
        if mad > 38:
            reasons.append("face-changed")
    return {"ok": not reasons, "reasons": reasons, "checks": checks}


def edit_image(image_bytes: bytes, mime: str = "image/jpeg",
               opener=None, background_name: str = "",
               background_hex: str = "",
               reserve: bool | None = None,
               cfg: dict | None = None,
               audit_path=None) -> tuple[bytes, dict]:
    """Returns (edited_bytes, {model, cost_usd, ...}). Raises
    ValueError with a Bangla customer-safe message on any
    failure; AiOutputRejected when the result fails validation
    (fall back to normal edit, no AI charge). The API key is
    never included in errors or logs.

    Budget reservation (S4): by default a real provider call
    (no injected opener) reserves against the daily cap/budget
    in ai_security BEFORE spending, fail closed. Tests injecting
    a fake opener spend nothing and skip reservation unless
    reserve=True."""
    key = _key()
    if not key:
        raise ValueError("AI এডিট এখন চালু নেই।")
    reservation = None
    if reserve is None:
        reserve = opener is None
    if reserve:
        import ai_security
        reservation = ai_security.reserve_ai_call(
            cfg=cfg, path=audit_path,
            estimated_cost_usd=estimate_cost_usd(),
            model=model_name(), provider=provider())
    if provider() == "openai":
        body, content_type = build_openai_multipart(
            image_bytes, mime, background_name, background_hex)
        url = OPENAI_API_URL
    else:
        body = json.dumps(build_request(
            image_bytes, mime, background_name, background_hex)).encode()
        content_type = "application/json"
        url = API_URL
    req = urllib.request.Request(
        url, data=body, method="POST",
        headers={"Authorization": f"Bearer {key}",
                 "Content-Type": content_type})
    open_fn = opener or urllib.request.urlopen
    try:
        with open_fn(req, timeout=TIMEOUT) as resp:
            raw_body = resp.read()
            if len(raw_body) > 32 * 1024 * 1024:
                raise ValueError("AI সার্ভারের উত্তর অনেক বড়।")
            payload = json.loads(raw_body.decode("utf-8"))
    except urllib.error.HTTPError as exc:
        # Do not echo response body: it may contain account details.
        # The reservation stays counted: attempt may have charged.
        raise ValueError(
            f"AI এডিট হয়নি (সার্ভার {exc.code})। "
            "সাধারণ এডিটে প্রিন্ট করতে পারেন।") from None
    except Exception:
        raise ValueError(
            "AI এডিট হয়নি (ইন্টারনেট/সার্ভার সমস্যা)। "
            "সাধারণ এডিটে প্রিন্ট করতে পারেন।") from None
    edited, cost = parse_response(payload)
    # S6: validate against the original when the original is a
    # real decodable photo (production always is). Rejected
    # output is never returned/cached/charged as AI edit.
    validation = None
    try:
        _decode_image(image_bytes)
        original_decodable = True
    except Exception:
        original_decodable = False
    if original_decodable:
        validation = validate_ai_output(
            image_bytes, edited, background_hex)
        if not validation["ok"]:
            raise AiOutputRejected(
                "AI এডিটের ছবি যাচাইয়ে মেলেনি (মুখ/পেছনের রঙ "
                "বদলে গেছে মনে হচ্ছে), তাই AI এডিট বাতিল করা "
                "হয়েছে — AI-র টাকা লাগবে না। সাধারণ এডিটে "
                "প্রিন্ট করুন।")
    info = {"model": model_name(), "provider": provider(),
            "cost_usd": cost}
    if cost is None:
        # OpenAI reports no cost: record an estimate so the daily
        # budget cap actually triggers (see estimate_cost_usd).
        info["cost_usd"] = estimate_cost_usd()
        info["cost_estimated"] = True
    if reservation is not None:
        info["reservation_id"] = reservation["reservation_id"]
    if validation is not None:
        info["validation"] = validation
    return edited, info
