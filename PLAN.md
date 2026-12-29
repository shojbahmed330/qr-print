# QR Photo Print — প্ল্যান (2026-12-29)

## লক্ষ্য
Cyber cafe / print shop: customer QR scan করে phone থেকে ছবি দেবে,
ছবির type ও কয়টা কপি বেছে নেবে, system auto background সরিয়ে,
মাপ ঠিক করে, A4 photo paper-এ কম জায়গায় সাজিয়ে দোকানের
printer-এ auto print পাঠাবে।

## Customer flow
1. দোকানে রাখা QR scan (শুধু ছবি print-এর QR)
2. Phone browser-এ page খুলবে, ছবি upload / camera
3. Type বাছাই: passport মাপগুলো (stamp সাইজ বাদ, মালিক 2026-12-29)
4. কয়টা: 4 / 8 / 16 / 20 / নিজের সংখ্যা
5. Preview দেখে confirm
6. Print হয়ে যাবে, দোকানদার টাকা নেবে

## ধাপ
1. **Sheet engine** — ছবি crop (মুখ মাঝখানে), background সরানো
   (সাদা/নীল), হালকা brightness/contrast ঠিক, A4-এ layout:
   পেজ **portrait A4 (210×297, লম্বালম্বি)** থাকবে, landscape
   পেজ নয়; ছবি **ঘুরিয়ে আড়াআড়ি (landscape), মুখ পাশের দিকে**
   ওপর থেকে সাজানো (মালিক 2026-12-29, default; cell 48×38mm),
   মাঝখানে নয় — নিচের বাকি photo paper পরিষ্কার
   ও ব্যবহারযোগ্য থাকবে। ডান পাশ ফাঁকা রাখা যাবে না: প্রস্থে
   যতটা আঁটে তত column (passport 5টা পাশাপাশি, 5×2=10)।
   কাটার ফাঁক: পাশাপাশি 4mm, উপর-নিচ 5mm, পাশের margin
   3mm, ওপরের margin 5mm — আরামদায়ক, গায়ে গায়ে লাগানো নয়
   (মালিক: চারটা বসাতে ফাঁক অল্প কমানো যাবে)।
   মাপ (মালিক 2026-12-29): দোকানের passport **38×48mm**
   (default); আরও থাকবে 40×50, সরকারি 45×55, ভিসা 35×45,
   stamp সাইজ সম্পূর্ণ বাদ (মালিক 2026-12-29: এখন আর চলে না)।
   ঘোরানো অবস্থায় cell 48mm চওড়া, 4 column আঁটে
   (4×48+3×4+2×3=210); 10টা = 4+4+2,
   নিচে পরিষ্কার 168mm (যাচাই করা, PDF 210×297mm)।
   সতর্কতা: পাশে 3mm margin অনেক printer-এর ছাপার সীমার
   কাছে — আসল printer-এ পরীক্ষা (ধাপ 4), borderless ভালো।
   Output exact-size PDF (300 DPI)।
   পরীক্ষা: নমুনা ছবি দিয়ে 4/8/10/16/20 sheet বানিয়ে মাপ যাচাই।
2. **Customer page** — mobile-first web page: upload, type,
   সংখ্যা, preview, confirm। FormPilot-এর QR ধাঁচ।
3. **Shop queue** — order দোকানদারের screen-এ আসবে,
   status: এসেছে → print হচ্ছে → হয়ে গেছে। টাকার হিসাব।
4. **Print agent** — দোকানের PC-তে ছোট program, queue থেকে
   PDF নিয়ে printer-এ সরাসরি পাঠাবে (browser চুপচাপ print
   পারে না)। Windows PC-তে বসিয়ে আসল printer-এ পরীক্ষা
   মালিকের সঙ্গে ধাপে ধাপে।
5. **QR ও সেটআপ** — দোকানের QR poster, printer/paper setting,
   দাম বসানো।

## ভিত্তি (আগের repository থেকে ধারণা, license যাচাই করে)
- IDSheet Studio (MIT) — size preset, sheet layout ধারণা
- PhotoMate (AGPL) — BD job form / signature মাপের তথ্য
- ePhotography (MIT) — direct print ধারণা
- Inkory — order/payment flow ধারণা
নিজের code লেখা হবে; অন্যের code নিলে license মানা হবে।

## SaaS রূপ (মালিকের সিদ্ধান্ত 2026-12-29)
- Multi-shop SaaS: প্রতিটি দোকানের আলাদা account, আলাদা QR,
  আলাদা দাম ও হিসাব।
- প্রতিটি দোকানের printer model আলাদা হতে পারে: print agent
  PC-তে বসানো printer গুলো নিজে খুঁজে দেখাবে, দোকানদার
  একবার বেছে নেবে কোনটায় ছবি print হবে। Paper size (A4
  photo paper) ও quality setting agent-এ সেভ থাকবে।
- একই agent সব model-এ চলবে (Windows print system দিয়ে),
  model অনুযায়ী আলাদা code নয়।

## AI edit (মালিক 2026-12-29)
- API বাদ (মালিকের শেষ সিদ্ধান্ত): সব edit system-এর ভেতরেই,
  local/free। কোনো paid API নয়।
- Passport/সরকারি ছবিতে মুখ বদল নয়, শুধু আলো/রঙ ঠিক।

## খোলা প্রশ্ন
- Background: সাদা, হালকা নীল, হালকা ধূসর, হালকা সবুজ,
  হালকা গোলাপি, ক্রিম, হালকা বেগুনি, আসলটা (মালিক
  2026-12-29 আরও সুন্দর কালার চেয়েছেন), customer বাছবে।
- দাম (মালিক 2026-12-29): default ৪টা ২০, ৮টা ৪০, ১২টা ৫৫,
  ১৬টা ৭০, ২০টা ৮৫, ২৪টা ১০০ টাকা (বেশি কপিতে ছবিপ্রতি
  সামান্য কম)। দোকান config-এ সংখ্যা অনুযায়ী বদলাতে পারবে,
  ০ দিলে ওই সংখ্যার দাম লুকাবে। Customer page, poster ও
  দিনের টাকার হিসাবে দাম দেখায়।
- FormPilot-এর ভেতরে যাবে, নাকি আলাদা product?

## সংখ্যার নিয়ম (মালিক 2026-12-29)
- Customer শুধু ৪-এর গুণিতক বাছতে পারবে: ৪, ৮, ১২, ১৬, ২০, ২৪...
  বেজোড়/অন্য সংখ্যা নয়।
- এক পেজে সর্বোচ্চ যতটা আঁটে, ততটাই সর্বোচ্চ। Shop 38x48 ঘোরানো:
  ৪ column × ৬ row = ২৪টা এক A4 পেজে।

## ধাপ ২ সম্পন্ন (2026-12-29)
Customer Bangla page + print queue signal তৈরি (server.py,
static/)। Print চাপলে queue/<order_id>/order.json + sheet.pdf
তৈরি হয়, দোকানের PC-র agent (ধাপ ৪) poll করে print করবে।
সংখ্যা শুধু ৪-এর গুণিতক, preset অনুযায়ী পেজে যতটা আঁটে
ততটাই সর্বোচ্চ (shop ২৪, 40x50 সর্বোচ্চ ২০, govt সর্বোচ্চ ১৬, visa ২৪)।
Layout নিয়ম (মালিক 2026-12-29): সারিতে সর্বোচ্চ ৪টা, পেজের অপচয় সবচেয়ে কম;
যে format-এ ঘোরালে ৪টা আঁটে সেটা ঘোরানো (shop 38x48, visa 35x45),
যেখানে ঘোরালে ৪টা আঁটে না সেখানে সোজা (40x50, govt 45x55 — সোজায় ৪টা আঁটে)।
Slider: পেজ scroll করতে গিয়ে zoom/offset slider-এ লাগলে মান বদলাবে না
(touch-action pan-y + scroll-gesture guard); আড়াআড়ি টানলে slider চলবে।
Blurry/দাগওয়ালা ছবির enhance শক্তিশালী করা হয়েছে (local):
denoise, হালকা দাগ smoothing, contrast, রঙ ঠিক, sharpen।
বড় দাগ enhance-এ যাবে না; background-এর দাগ background
সরালেই যাবে।

## API সিদ্ধান্ত (মালিক 2026-12-29, হালনাগাদ)
- মূল edit system-এর ভেতরে ফ্রি থাকবে।
- Optional API: OpenRouter, মালিক নিজে যেকোনো একটা model বাছবেন।
  শুধু ঘোলাটে/দাগ ছবিতে, customer preview ok করলে print।
  Image model লাগবে, text model নয়। Key server-এ, chat-এ নয়।
- Background বদলানোর সময় মানুষের ছবির অংশ (চুল/কান/কাঁধ) কেটে
  যাওয়া চলবে না — মালিকের নির্দেশ 2026-12-29। Edge যাচাই বাধ্যতামূলক।
- পুরোনো background-এর রঙ ঘাড়/কান/চুলের ধারে থাকা চলবে না,
  যেকোনো ছবিতেই — মালিক 2026-12-29 (globally accurate, এক
  ছবির জন্য tune নয়)। সমাধান sheet_engine.refine_mask:
  semi-transparent edge pixel থেকে nearest old-background রঙ
  unmix করে বাদ + alpha ramp tighten/~1px erosion/feather
  (আগের dilation halo বাড়াত, বাদ)। পরীক্ষা tests/test_bg_halo.py:
  ১০ রকম subject/background রঙ + scenic দুই-রঙা background,
  halo error mean ~0.5, p95 ≤2.2।

## ধাপ ৩ সম্পন্ন (2026-12-29)
Shop queue screen: order list (sheet thumbnail, status, মাপ,
ছবির সংখ্যা, background, সময়), প্রিন্ট হচ্ছে/হয়ে গেছে/সমস্যা
বোতাম, আজকের মোট (অর্ডার, মোট ছবি, হয়ে গেছে, বাকি)।
দাম ঠিক না হওয়ায় টাকার হিসাব এখনো নয়।
Background edge পরীক্ষা আসল মানুষের ছবিতে: চুল/কান/কাঁধ
কাটেনি, background চুলে/শরীরে ঢোকেনি। দুটি fix: enhance
background বদলের আগে (সাদা background-এ নীল আভা যাচ্ছিল),
crop একটু ঢিলা (মাথা ৬৫%)। Preview tests/bg-edge-sheet.jpg।

## Optional OpenRouter edit সম্পন্ন (2026-12-29, mock-tested)
- openrouter_edit.py: env OPENROUTER_API_KEY + OPENROUTER_IMAGE_MODEL
  (মালিক যেকোনো image model বাছবেন)। Key শুধু server env-এ,
  code/chat/browser-এ নয়, log-এও নয়।
- Customer page-এ 'ভালো এডিট' toggle শুধু key বসানো থাকলে
  দেখায়; না থাকলে লুকানো, মূল ফ্রি flow অপরিবর্তিত।
- Prompt: মুখ/পরিচয় একদম একই, শুধু ঘোলাটে/দাগ/রঙ/আলো ঠিক।
  Customer preview দেখে ok করলে তবেই print।
- সস্তা candidate (2026-12-29 খোঁজ, live দাম/slug যাচাই বাকি):
  gpt-image low ~$0.006, Recraft Flash ~$0.007,
  FLUX Klein ~$0.008-0.009, Muse Image ~$0.01 — ছবি প্রতি
  প্রায় ১-১.৫ টাকা।
- Mock test পাস (tests/test_openrouter_edit.py): request shape,
  response parsing, cost, error-এ key ফাঁস হয় না, toggle env
  অনুযায়ী। আসল পরীক্ষা বাকি: মালিকের key server env-এ বসিয়ে
  একটা ঘোলাটে ছবিতে চালিয়ে মুখ বদলায় কিনা দেখতে হবে।

## ধাপ ৪+৫ সম্পন্ন (2026-12-29, mock-tested, আসল printer বাকি)
- ধাপ ৪ print_agent.py (Windows-friendly, stdlib only): --setup-এ
  installed printer তালিকা (win32print/PowerShell Get-Printer),
  দোকানদার একবার বাছবে, print_agent.json-এ সেভ। Queue poll করে
  PDF download, 100% scale A4 print: SumatraPDF noscale (সেরা পথ,
  ফ্রি), তারপর gsprint, তারপর Windows shell printto (scale যাচাই
  লাগবে)। কোনো পথ না থাকলে failed report + পরিষ্কার fallback
  নির্দেশ, মিথ্যা done নয়। Status printing->done/failed।
- ধাপ ৫: shop_config.py/json (দোকানের নাম, QR URL, সংখ্যা অনুযায়ী
  দাম টাকা, paper/printer/quality) + qr_poster.py (নাম+URL ->
  A4 poster PNG/PDF, বড় QR, ছয়টি default দাম poster-এ)।
  Customer page-এ সংখ্যার পাশে দাম, order-এ price_taka, queue
  screen-এ দিনের টাকার মোট।
- Mock test পাস (tests/test_steps45.py): config, poster
  2480x3508, options-এ নাম/দাম, agent --mock poll->download->
  printing->done, টাকার হিসাব ৪০ (৪টা=২০, ৮টা=৪০)। আসল printer-এ ছাপা, মাপ,
  3mm margin, borderless — মালিকের printer-এ ধাপে ধাপে যাচাই বাকি।
  SumatraPDF দোকানের PC-তে বসাতে হবে।
- Customer page slider (2026-12-29): ছবি ছোট বড় করুন (zoom
  70–180%) ও মুখ ওপর নিচে সরান (offset -50..+50)। Live crop
  preview-তে সঙ্গে সঙ্গে দেখা যায়, sheet crop-এও প্রয়োগ হয়।
  Slider বদলালে পুরোনো sheet preview বাতিল, আবার তৈরি করতে হয়।

## AI edit ক্রম বদল (মালিক 2026-12-29)
- আগে system বাছাই করা background + crop/zoom/offset বসাবে,
  তারপর সেই background-বসানো একটা ছবি AI-এর কাছে যাবে; AI
  local cut-এর বাকি দাগ/halo/patch পরিষ্কার করে ছবি সুন্দর করবে।
- AI ফিরলে দ্বিতীয়বার background removal নয়, শুধু sheet layout।
- Prompt-এ বাছাই করা রঙের নাম+hex: background ঠিক ওই রঙই
  থাকবে; মুখ/ভাব/চুল/dress/pose একদম একই।
- Background বদলালে নতুন AI call লাগবে; আগের AI result অন্য
  background-এ চুপচাপ reuse নয়, auto paid call-ও নয় — customer
  আবার "ছবি তৈরি করে দেখান" চাপবে। Meta-তে order/background/hex।
- Mock test: AI হালকা নীল corner-সহ exact cell ছবি পেয়েছে,
  background removal মাত্র একবার (AI-এর আগে)। আসল call বাকি।

## AI security + অনুমোদন (মালিক 2026-12-29, implemented)
- SECURITY-PLAN.md পুরোটা implemented, একটি বদলসহ: প্রতিবার
  কোড বানানো নয়। Customer AI বাছলে (+২ টাকা) দোকানের queue
  screen-এ শব্দ/badgeসহ অনুরোধ আসে; operator টাকা নিয়ে
  Approve/Reject চাপেন। এক অনুমোদন = ওই ছবি/background-এর
  জন্য ঠিক একটা AI request (১০ মিনিট মেয়াদ, idempotent,
  double-tap/retry/সংখ্যা বদলে cache, background বদলালে নতুন
  অনুমোদন)। Preview নিজে কখনো AI call করে না।
- Shop PIN (`PHOTO_PRINT_SHOP_PIN` env পছন্দনীয়) না বসালে AI
  কখনো খুলবে না (fail closed); queue/order/PDF/status PIN
  ছাড়া নয় (PIN বসানো থাকলে), print agent PIN পাঠায়।
- Daily cap ২০ বার + budget $0.50 (config), পূর্ণ হলে AI বন্ধ;
  rate limit (preview ৬০/১০মি, AI অনুরোধ ১০/১০মি, ভুল PIN),
  upload যাচাই (type/15MB/40MP), preview ২ ঘণ্টায় মুছে যায়,
  AI cache ২৪ ঘণ্টা, double-tap print-এ একটাই order, audit log
  `data/ai_audit.jsonl` (PIN/key কখনো নয়), security header।
- AI দাম +২ টাকা: customer page, poster, order
  (photo/ai/total আলাদা) ও queue দিনের হিসাবে (মোট + AI থেকে
  কত) দেখায়।
- Mock test পাস: `tests/test_ai_security.py` (অনুমোদন ছাড়া/
  reject/expired/cap/PIN-এ AI call শূন্য, এক অনুমোদনে ঠিক
  এক call, cache-এ দ্বিতীয় call নয়, upload/rate/expiry,
  audit-এ secret নেই, +২ টাকার হিসাব) +
  `tests/test_openrouter_edit.py` + পুরোনো testগুলো।
- বাকি: আসল key + PIN বসিয়ে আসল ছবিতে AI পরীক্ষা (মুখ
  বদলায় কিনা, আসল খরচ), দোকানের কম্পিউটারে queue screen
  খোলা রেখে শব্দ শোনা যায় কিনা (browser audio অনুমতি লাগতে
  পারে, badge/title তখনো দেখাবে), আসল printer/phone পরীক্ষা।

## Desktop app + cloud (মালিক ২০২৬-১২-২৯)
- Operator = desktop app, browser না: এক double-click-এ server +
  panel (নিজের window) + print agent, tray, autostart, settings
  (PIN/OpenAI বা OpenRouter key paste/printer), first-run wizard
  (নাম/PIN/key/printer/cloud/QR poster print)।
- Customer-এর দোকানের WiFi লাগবে না: cloud relay (Render free
  আপাতত, দোকান চালু হলে premium) থেকে প্রতি দোকানের QR link,
  customer নিজের mobile internet-এ scan করবে; desktop app
  outbound pairing token দিয়ে connect করে AI approval + print
  order নেবে, local print, status ফেরত। Port forwarding নেই।
  LAN mode fallback থাকবে।
- Windows .exe এই VM থেকে বানানো যায় না; source package +
  build_windows.bat দিয়ে তাঁর Windows PC-তে এক click-এ হবে।
- বিস্তারিত বাংলা guide: GUIDE-BN.md (খরচ, sleep limit, checklist)।
