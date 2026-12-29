# QR Print — UI Design Plan (2026-12-30, owner order)

Goal: operator panel attractive and professional, like real shop
software — not AI-looking. One design system across operator
panel, setup wizard, settings, QR poster window and printed poster.

## Design system
- Colours: deep green primary #166534, darker green #14532d for
  headers/hover, warm amber accent #f59e0b used sparingly (AI
  badge, highlights), ink #20302a, muted #68766d, line #dde5dd,
  page background soft green-grey #f2f6f2, cards white.
- Typography: Hind Siliguri / Noto Sans Bengali / system-ui.
  Headings 20–26px semibold, body 15–16px, small notes 13px muted.
  Bangla numerals for counts/money in the panel.
- Shape: cards radius 14–16px, 1px line border, soft shadow
  0 4px 16px rgba(22,60,35,.08). Buttons radius 10–11px,
  44px+ touch height, clear hover/active states. No gradients
  except the header's subtle green depth; no emoji icons.
- Logo: new clean mark (QR squares + photo/print motif) in green
  on white/rounded square; used in panel header, wizard, settings,
  poster and as the .exe icon. Must read at 32px.

## Operator panel layout
- Top bar (desktop shell): logo + "ছবি প্রিন্ট — অপারেটর প্যানেল",
  customer URL in muted white, right side QR পোস্টার + Settings
  buttons (white pills). Full-screen: bar stretches, content
  column centred max-width ~880px.
- Daily totals: 3–4 stat cards row (আজকের অর্ডার, ছবি, টাকা,
  AI এডিট) — big green number, small muted label.
- AI approval box: amber left border + badge count when requests
  wait; each request a row with photo thumb, size/qty/price and
  two clear buttons: Approve (green, "টাকা নিয়ে Approve") and
  Reject (soft red). Sound + badge on new request (existing).
- Order queue cards: photo thumbnail left (A4 ratio), meta centre
  (order no, time, size, qty, price, status pill), actions right/
  below: প্রিন্ট হচ্ছে (soft blue), হয়ে গেছে (green), সমস্যা
  (soft red). Status pill colours: queued amber, printing blue,
  done green, failed red.
- Empty state: centred soft card, logo mark small, "এখনো কোনো
  অর্ডার আসেনি" + hint that QR scan orders appear here. Never a
  blank white page; load errors show Bangla message + retry.
- Full-screen behaviour: content column centred, cards stretch to
  column width, stat cards grid wraps; windowed small: single
  column, thumbnail above meta.

## Wizard + Settings
- Centred column (wizard 640px, settings 720px) on soft
  background, white sheet, logo + title at top.
- Wizard steps as soft-green cards with numbered heading; poster
  step shows the real poster preview image, message beside the
  button; cloud fields refresh the preview automatically.
- Settings: grouped labels, saved secrets shown as ••••••••,
  explicit "মুছে ফেলুন" tick to clear; printer dropdown explains
  itself when no printer is installed.
- All pages: wait for pywebviewready before bridge calls; any
  failure shows a visible Bangla error with retry — never silent
  blank (root cause of 2026-12-30 blank panel/settings).

## Poster (printed)
- Green header band with logo left + shop name, big QR centre,
  steps line, prices, URL at bottom. QR target = cloud URL when
  configured, else LAN URL.
