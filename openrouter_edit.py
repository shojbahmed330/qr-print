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
    return {
        "model": model_name(),
        "prompt": build_prompt(background_name, background_hex),
        "input_references": [{
            "type": "image_url",
            "image_url": {
                "url": f"data:{mime};base64,"
                       + base64.b64encode(image_bytes).decode(),
            },
        }],
        "output_format": "jpeg",
    }


def parse_response(payload: dict) -> tuple[bytes, float | None]:
    data = payload.get("data") or []
    if not data or not data[0].get("b64_json"):
        raise ValueError("AI edit থেকে ছবি আসেনি। আবার চেষ্টা করুন।")
    raw = base64.b64decode(data[0]["b64_json"])
    if len(raw) < 100:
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


def edit_image(image_bytes: bytes, mime: str = "image/jpeg",
               opener=None, background_name: str = "",
               background_hex: str = "") -> tuple[bytes, dict]:
    """Returns (edited_bytes, {model, cost_usd}). Raises ValueError
    with a Bangla customer-safe message on any failure. The API key
    is never included in errors or logs."""
    key = _key()
    if not key:
        raise ValueError("ভালো এডিট এখন চালু নেই।")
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
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        # Do not echo response body: it may contain account details.
        raise ValueError(
            f"ভালো এডিট হয়নি (সার্ভার {exc.code})। "
            "সাধারণ এডিটে প্রিন্ট করতে পারেন।") from None
    except Exception:
        raise ValueError(
            "ভালো এডিট হয়নি (ইন্টারনেট/সার্ভার সমস্যা)। "
            "সাধারণ এডিটে প্রিন্ট করতে পারেন।") from None
    edited, cost = parse_response(payload)
    return edited, {"model": model_name(), "provider": provider(),
                    "cost_usd": cost}
