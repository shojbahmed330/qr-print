# QR Photo Print — Step 1: Sheet Engine

Owner decisions (2026-12-29): backgrounds = **white / light blue / soft grey / light green /
light pink / cream / lavender / original (no change)**. Default editing is
local and free inside the system; the ONLY paid path is the optional,
shop-approved AI edit below (locked by default).
The face is never reshaped (official-photo rejection risk); enhance is
only light brightness/contrast/color/sharpness.

## Run
```bash
cd ~/workspace/photo-print-qr
.venv/bin/python sheet_engine.py PHOTO.jpg \
  --preset passport_shop --count 10 --background white --out tests/my-sheet
# presets (mm): passport_shop 38x48 (BD shop DEFAULT, owner 2026-12-29) |
#   passport_40x50 40x50 | passport_govt 45x55 | passport_visa 35x45 |
#   job_form 25.4x30.48 (300x360px@300dpi)  (stamp sizes removed, owner 2026-12-29)
#   aliases kept: passport=35x45, passport_bd=45x55
# --custom 30x40   --background white|light_blue|soft_grey|light_green|light_pink|cream|lavender|original
# --no-enhance   --no-rotate (default: photos rotated sideways)
```
Output: `<out>.pdf` (exact A4) + `<out>.jpg` preview, JSON report.

## How it works
- Crop: OpenCV Haar face detection (`opencv-python-headless<5` — v5
  removed Haar), face centered, head ~75% of photo height, ~8%
  headroom. Fallback if no face/cv2: center crop, upper-third headroom.
- Background: local `rembg` u2net_human_seg model
  (`~/.rembg/models/u2net_human_seg/`, ~168 MB, downloaded once).
  `original` skips removal entirely.
- Layout (owner clarification 2026-12-29): page stays **portrait
  A4 (210×297 mm, long side vertical)** — never a landscape page.
  Orientation per format (owner 2026-12-29): **max 4 per row,
  least page waste** — rotated vs upright, whichever fits 4
  across. Shop 38×48 and visa 35×45 are **rotated sideways**
  (48/45 mm wide, 4 across); 40×50 and govt 45×55 do NOT fit
  4 rotated (50/55 mm cells), so they sit **upright**, 4 across.
  `--no-rotate` forces upright. Anchored top-left from the top,
  never centered, so the remaining lower photo paper stays
  clean/usable. Horizontal gap 4 mm, side margins 3 mm
  (shop: 4x48 + 3x4 + 2x3 = 210 exactly) — still comfortable
  to cut, not tight. Vertical gap 5 mm, top margin 5 mm.
- PDF: hand-written, MediaBox exactly portrait A4 210×297 mm,
  sheet image @300 DPI full-bleed.

## Preset size notes
Owner (2026-12-29): BD shop passport photo is **38×48 mm** — preset
`passport_shop`, now the CLI default. Also kept for customer choice:
40×50 (common BD standard), 45×55 (BD govt / legacy MRP form),
35×45 (visa/ICAO). Stamp sizes (20×25 / 25×25) removed entirely
(owner 2026-12-29: stamp size no longer runs).
Note: rotated, the cell is 48 mm wide; 4 columns fit portrait
A4 only with the reduced 4 mm horizontal gap + 3 mm side
margins (4x48 + 3x4 + 2x3 = 210); 10 copies = 4+4+2.
Caution: 3 mm side margin is near many printers' non-printable
edge — verify on the real shop printer (step 4), borderless
photo mode preferred.

## Verified (2026-12-29, tests/)
Sample: `~/workspace/profile-images/user-profile-reference.jpg`
(verified JPEG, 200×200 — note: it is a cartoon-style avatar, not a
real camera photo; not published anywhere).
- passport_shop 10, white bg, **ROTATED sideways** (2026-12-29,
  owner: face to the side, 4 across — gap reduced slightly):
  cell 48×38 mm, portrait page, from the top, horizontal gap
  4 mm, side margins 3 mm, vertical gap 5 mm, top margin 5 mm.
  Layout **4×3** (cols×rows, 4+4+2), clean paper below
  **168 mm**, cell 567×449 px = 48.01×38.02 mm, PDF MediaBox
  measured from file bytes **210.00×297.00 mm**. Files:
  `tests/passport-shop-10-white-rotated.{pdf,jpg}` (preview
  visually checked: 4 across, faces sideways, clean below).
- passport_shop 10 upright (`--no-rotate`, earlier same day):
  4×3, clean below 138 mm, `tests/passport-shop-10-white.{pdf,jpg}`.
- passport (35×45) 4/8/10/16/20, white bg (regenerated 2026-12-29,
  portrait page, top wide rows, 5 mm cutting gaps both ways):
  layouts 4×1, 5×2, 5×2, 5×4, 5×4 (cols×rows);
  clean paper below the block: 247 / 197 / 197 / 97 / 97 mm.
- passport 8, light_blue and original: produced earlier (4×2).
- Every PDF MediaBox measured from file bytes: **210.00×297.00 mm**
  (portrait A4).
- Photo cell 413×531 px = **34.97×44.96 mm** (35×45 nominal; the
  0.03–0.04 mm difference is 300-DPI pixel rounding).
- Crop method used: opencv-haar. Background: rembg local model.

## Not verified / limitations
- Background removal quality on a real camera photo (test image is a
  cartoon avatar; rembg kept some chair shapes behind the subject).
- Real printer output / exact physical size on paper (step 4, needs
  the shop PC + printer, print at 100% scale).
- 200×200 sample upscaled to 413×531 — real customer photos will be
  larger; no quality claim from this test.
- rembg model download via its own urllib timed out once; fetched
  with curl to the same path. On a shop/server install, pre-download
  the model the same way.

## Step 2: Customer page + print queue (2026-12-29)
Bangla mobile page, stdlib-only server (no Flask, no API, no cost).
```bash
cd ~/workspace/photo-print-qr
.venv/bin/python server.py --port 8765
# Customer (QR target): http://<shop-PC-IP>:8765/
# Shop queue screen:    http://<shop-PC-IP>:8765/queue
```
Flow: upload/camera photo -> size preset (shop 38x48 default,
40x50, govt 45x55, visa 35x45; stamp removed 2026-12-29) -> background
(white/light blue/soft grey/light green/light pink/cream/lavender/original) -> quantity ONLY multiples of 4
(4/8/12/16/20/24, capped by what fits one page per preset:
shop/visa 24, 40x50 max 20, govt 45x55 max 16 ->
preview sheet -> Print button.
Print button = signal only: creates `queue/<order_id>/`
(order.json status=queued + sheet.pdf/jpg + source.jpg).
Shop-PC print agent (step 4) polls `GET /api/queue`, downloads
`GET /api/queue/<id>/pdf`, reports `POST /api/queue/<id>/status`
{printing|done|failed}. Actual printing is step 4, not faked here.
Files: server.py, static/index.html, static/queue.html.

Verified locally 2026-12-29 (sample photo, not published):
options endpoint, index/queue 200, count=10 rejected (400, Bangla
error), preview 8 shop/white OK (463,884-byte JPG), Print created
queue order with PDF (567,703 bytes, MediaBox 595.28x841.89pt =
210x297mm), queue list + agent status ack OK. Test order cleaned
after; sheet copy in tests/customer-flow-sheet-8.jpg.
Not verified: real phone browser/camera, shop LAN reachability,
real printer (step 4). Default prices shown (see step 5),
no shop accounts/QR yet (step 5 / SaaS layer).

## Enhance for blurry/stained photos (2026-12-29)
auto_enhance() strengthened, all local: denoise
(fastNlMeans), mild edge-preserving bilateral spot smoothing
(35% blend), CLAHE contrast (lightness only), gentle gray-world
white balance, unsharp mask. Face never reshaped, no API.
Degraded test (tests/test_enhance.py: blur+noise+stains+dull+
yellow cast on sample): sharpness (Laplacian var) 1.6 -> 18.6,
contrast std 52.9 -> 60.2; before/after in
tests/enhance-before-after.jpg (visually checked).
Honest limits: blur detail cannot be truly restored, only
sharpened; large stains are NOT removed by enhance — in the real
flow background removal deletes background stains, face stains
only get mild smoothing. Real camera photo test still pending.

## Optional OpenRouter image edit (2026-12-29)
Default flow stays local/free. Owner may enable a paid cleanup for
blurry/stained photos:
```bash
OPENROUTER_API_KEY=<owner key, server env only> \
OPENROUTER_IMAGE_MODEL=<any OpenRouter IMAGE model> \
.venv/bin/python server.py --port 8765
```
Customer page then shows a 'ভালো এডিট' checkbox; without the key
it is hidden and nothing changes. Prompt preserves face identity
(same face/features/expression/hair/clothes), fixes only blur,
stains, color, lighting. Customer approves preview before print.
Order meta records model + cost_usd when the API returns it.
Cheapest candidates (2026-12-29 search; verify slug/live price):
gpt-image low ~$0.006/img measured, Recraft V4.1 Flash ~$0.007,
FLUX Klein ~$0.008-0.009, Meta Muse Image ~$0.01.
API: POST https://openrouter.ai/api/v1/images with
input_references image_url data URI; response data[0].b64_json.
Mock-tested only (tests/test_openrouter_edit.py, no key/network):
request shape, parsing, cost, error handling without key leakage,
toggle visibility by env. REAL test pending: owner puts key in
server env, run one blurry photo, check face does not change and
actual billed cost.

## Step 4: Shop-PC print agent (2026-12-29, mock-tested)
```bash
python print_agent.py --setup   # once: list printers, pick one, save
python print_agent.py           # poll queue, print, report status
python print_agent.py --once --mock   # test without a printer
```
Windows-friendly, stdlib only. Prints sheet PDF at 100% scale, A4:
SumatraPDF `-print-settings noscale,paper=A4` preferred (free;
install on shop PC, exe next to agent or sumatra_path in
print_agent.json), then gsprint, then Windows shell printto
(scale = app default, verify on paper). No route -> order reported
failed + fallback instructions, never fake done.
Mock-verified locally: poll -> download PDF -> printing -> done,
mock log with scale=100%. NOT verified: real printer output,
physical size, 3mm side margin, borderless photo mode — check on
the shop printer with the owner step by step.

## Step 5: QR poster + shop config (2026-12-29)
```bash
.venv/bin/python shop_config.py --name "দোকানের নাম" \
  --url http://192.168.1.10:8765/ --price 4=20 --price 8=40
.venv/bin/python qr_poster.py --out tests/qr-poster   # PNG + PDF
```
shop_config.json (local): shop name, QR URL, prices per quantity
(taka), paper/printer/quality. Default prices (owner 2026-12-29,
bulk discount): 4=20, 8=40, 12=55, 16=70, 20=85, 24=100 taka.
A shop overrides any quantity in shop_config.json / --price
QTY=TAKA; 0 hides that quantity's price. Prices show on the
customer page, poster, each queue order and the daily money
total. Poster is A4 @300dpi (2480x3508), big QR, Bangla
text (Noto Sans Bengali / Windows Nirmala). Sample:
tests/qr-poster.png (test name, default prices).
Multi-shop accounts/SaaS layer still pending (owner decision).

AI edit order (owner 2026-12-29): system applies the selected
background + framing FIRST, then that single finished photo goes
to the AI, which removes leftover spots/halo/patches and beautifies
(prompt pins the exact selected background colour name+hex; face,
expression, hair, dress, pose preserved). After AI returns there
is NO second background removal, only sheet layout. Changing the
background afterwards needs a new AI call — never silently reused,
never auto-charged; the customer presses preview again. Mock test
asserts the AI receives the background-changed exact-size photo and
background removal runs exactly once. Real OpenRouter call pending.

## AI approval security (owner 2026-12-29, implemented)
No code generation each time. Customer selects AI edit
(**+2 taka**, `ai_edit_price_taka` in shop config) -> request
appears on the shop queue screen with sound/badge -> operator
takes the money and taps Approve/Reject. One approval = exactly
one AI request for that photo/background (10-min expiry,
idempotent; double-tap/retry/quantity change reuses cache,
background change needs a fresh approval). Preview never calls
AI itself. Setup: `OPENROUTER_API_KEY` + `PHOTO_PRINT_SHOP_PIN`
in server env (no PIN = AI can never unlock); print agent uses
the same PIN. Daily cap 20 calls / $0.50 budget (config),
rate limits, upload validation, preview expiry (2h), audit log
`data/ai_audit.jsonl` (never PIN/key). Price breakdown
(photo + AI +2 = total) shows on customer page, poster, order
and queue daily totals. Mock tests: `tests/test_ai_security.py`
+ `tests/test_openrouter_edit.py` PASS. Real OpenRouter call,
shop-PC sound, real printer/phone still to verify with owner.
See SECURITY-PLAN.md.

## Desktop app + cloud mode (owner 2026-12-29, live not demo)
Operator side is a DESKTOP APP, no browser: `desktop_app.py`
(PyWebView window + pystray tray; chosen over Electron because the
whole engine is Python — one codebase, no Node runtime to ship).
One double-click starts server + operator panel (own window) +
print agent. Close -> tray. Settings: shop name, PIN, AI provider
(OpenAI key paste — owner has one — or OpenRouter), printer,
port, autostart. Secrets: DPAPI-encrypted on Windows, never shown
back/logged/in chat. First-run wizard: name -> PIN -> API key ->
printer -> cloud (optional) -> QR poster print.

Customer does NOT need shop WiFi: `cloud_relay.py` (stdlib-only,
deploy-ready: render.yaml/Dockerfile) serves the per-shop page
`https://<host>/s/<shop_id>/`; desktop `cloud_sync.py` polls
outbound with the pairing token (no port forwarding), executes
preview/AI-approval/print on the local server, reports status.
AI key stays on the shop PC. LAN mode remains fallback (cloud
fields empty -> QR points at PC LAN address). Env-configured shop
(CLOUD_SHOP_ID + CLOUD_SHOP_TOKEN_HASH) survives Render free
ephemeral disk. Full Bangla process/costs/checklist: GUIDE-BN.md.

Windows .exe cannot be built on this Linux VM (PyInstaller does
not cross-compile; Wine build unreliable) — source package +
one-click `build_windows.bat` (venv, deps, model, PyInstaller,
Desktop shortcut) builds `dist\PhotoPrintQR\PhotoPrintQR.exe` on
his Windows PC; `start_windows.bat` runs from source as fallback.
Verified here: headless desktop (server/panel/agent/poster/
secrets/wizard logic), cloud integration (register, customer
page, preview, print->local queue, AI request->panel, auth,
isolation), OpenAI provider mock. NOT verified: real Windows
window/tray/.exe, real printer, real phone, real AI call.

## Document printing + unified dashboard (owner 2026-12-29)
Customer first screen: ছবি প্রিন্ট / ডকুমেন্ট প্রিন্ট. Documents:
PDF/DOC/DOCX upload (20MB, magic-byte check, macro DOCX rejected),
page count, copies, B/W-colour, page range, price from shop config
(defaults B/W ৳5, colour ৳20 per page — owner will set later,
editable in desktop Settings). Word -> PDF via LibreOffice
headless isolated profile (font/layout limits: Bijoy/SutonnyMJ
needs that font on shop PC). B/W via Ghostscript when present,
else flagged for printer driver. Same queue/printer/agent
(copies loop), same cloud relay kinds (doc/preview, doc/print).
Operator dashboard is ONE panel: photo + document orders, AI
approvals, queue, totals (photo/doc/AI split), Settings in app
shell. Test: tests/test_doc_print.py (sample PDF range/copies,
DOCX convert, macro reject, mock printer) PASS.
