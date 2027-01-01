
## 2026-12-30 owner Windows test (exe built successfully)
- Wizard full-screen: content stuck to left, not centred — fix layout before next package.
- Poster step: preview box does not show poster; success message appears at top of page (easy to miss); poster QR uses local URL, must use cloud URL (https://qr-print-cloud.onrender.com/s/<shop_id>/) when cloud configured. Owner said mark it, solve later at next exe build.
- Printer dropdown empty because no printer installed on his PC yet — expected; retest after printer added in Windows.
- Background: owner rejected coat-extension/mirror fill (extra arm parts, black patches collar/armpit). Rule: only background colour changes, person untouched. after3 outputs shown, awaiting his verdict; bottom edge pale fringe + small white fragment bottom-left noted.
- Desktop package must be rebuilt with all approved fixes before giving again; VC++ Redistributable x64 required on Windows (onnxruntime DLL error without it).
- Operator panel after wizard: green header only, body blank white, customer address missing — info()/panel iframe not loading on Windows. Investigate pywebview api.info() failure / panel_url; add visible error + retry instead of blank.
- Settings window: shop name, cloud URL, shop ID, prices all blank after wizard entry (PIN/key/token blank is by design). Same root suspicion as blank panel: pywebview JS->Python api calls (get_settings/info) failing in frozen exe, so saved values not loaded back. Printer dropdown empty may also be this, not only missing printer. Must reproduce/diagnose: add error surfacing in JS (.catch -> visible msg), log api exceptions to file in app home.
- FIXED locally 2026-12-30 (not pushed/deployed, Windows retest pending): root cause was pywebview.api called at page load before pywebviewready. All pages now wait + visible Bangla error/retry; wizard/settings centred; poster preview image + cloud QR + message beside button; settings load back, secrets shown as •••••••• (mask never overwrites, explicit "মুছে ফেলুন" tick clears); no-printer note vs printer_error distinguished. UI-PLAN.md written; FormPilot AI branding + new logo assets/logo.png/.ico in panel/wizard/settings/poster/exe icon. Package rebuilt dist-package/PhotoPrintQR-Windows-Source.zip (329258 bytes, 56 files), GUIDE-BN.md VC++ Redistributable step added.

## 2026-12-31 UPDATE-PLAN implement
- MUST 1-4,6-8,10-12 + cloud audit fixes code-এ করা, test pass (নিচে report)। বাকি প্রমাণ: আসল Windows exe/printer/Word, Render persistent disk (paid, মালিকের সিদ্ধান্ত), webhook signature scheme FormPilot receiver-এ update, Render dashboard থেকে OPENAI_API_KEY মোছা+rotate।

## Deep audit implementation (2026-12-31)
- DEEP-AUDIT-PLAN sprints 1-4 implemented locally (desktop/cloud/print-AI), tests updated for S5/C9.
- Not pushed/deployed: webhook HMAC must match FormPilot first; owner ok needed.
- Remaining: real Windows exe/installer/printer/Word/phone/AI-key tests; Render persistent disk decision; online update-check (no server); low-privilege Word worker; webhook DNS IP-pin; English toggle dynamic messages.
- Voice dictation/handwriting OCR: NOT implemented, owner will plan first.
