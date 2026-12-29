# QR Photo Print — Security Plan (AI edit + পুরো system)

তারিখ: 2026-12-29। মালিক plan অনুমোদন করেছেন
("যা যা প্ল্যান করেছো সবকিছু ইমপ্লিমেন্ট করো") এবং একটি বদল
দিয়েছেন: **প্রতিবার ছয় সংখ্যার কোড বানানো নয়** — customer
AI বাছলে (+২ টাকা) দোকানের কম্পিউটারের queue screen-এ
শব্দ/badgeসহ অনুরোধ আসবে, operator টাকা নিয়ে
Approve/Reject চাপবেন। এক অনুমোদন = ওই ছবি/background-এর
জন্য ঠিক একটা AI request, মেয়াদসহ, idempotent।
**অবস্থা: implemented + mock test পাস**
(`tests/test_ai_security.py`, `tests/test_openrouter_edit.py`;
আসল OpenRouter call এখনো হয়নি, key বসানো বাকি)।
নিচে যেখানে "কোড" বলা আছে, সেখানে এখন "দোকানের অনুমোদন"
পড়তে হবে; কোড-ভিত্তিক অংশ বাতিল।

> **সৎ অবস্থা (গুরুত্বপূর্ণ):** এই plan লেখার নির্দেশ আসার আগেই
> আগের নির্দেশে কিছু security code বসানো শুরু হয়ে গিয়েছিল
> (`ai_security.py` নতুন ফাইল, `server.py` / `shop_config.py` /
> `static/index.html` / `static/queue.html` / `print_agent.py`-তে
> PIN + one-time code + cache + cap-এর খসড়া বদল,
> `tests/test_openrouter_edit.py`-তে unlock-সহ test বদল)।
> সেগুলো **এখনো পুরো test করে যাচাই করা হয়নি** এবং মালিকের
> অনুমোদন পায়নি। Plan অনুমোদনের পর সিদ্ধান্ত হবে: ওই খসড়া
> রেখে ঠিক করা হবে, নাকি ফেলে দিয়ে plan অনুযায়ী নতুন করে হবে।
> এই plan লেখার সময় আর কোনো code বদলানো হয়নি।

---

## ১. System-এর বর্তমান রূপ (plan-এর ভিত্তি)

- Customer দোকানের QR scan করে নিজের phone-এ page খোলে
  (`server.py`, shop LAN-এ চলে), ছবি দেয়, মাপ/background/সংখ্যা
  বাছে, preview দেখে Print চাপে। Print queue-তে order যায়,
  shop PC-র print agent ছাপে।
- মূল edit ফ্রি/local: background বদল, enhance, sheet সাজানো।
- Optional "ভালো এডিট (AI)": system আগে background বসায়,
  তারপর সেই ছবি OpenRouter image model-এর কাছে যায় দাগ
  পরিষ্কার করতে। ছবিপ্রতি প্রায় ১–১.৫ টাকা খরচ (দোকানের টাকা)।
- Shop queue screen (`/queue`): order list, status বোতাম,
  আজকের হিসাব।
- Key শুধু server env-এ (`OPENROUTER_API_KEY`), browser-এ নয়।

## ২. Threat model — কে, কীভাবে ক্ষতি করতে পারে

### ২.১ QR abuse / cost drain (সবচেয়ে বড় ঝুঁকি)
QR poster দোকানের দেয়ালে সবার জন্য। যে কেউ scan করে page
খুলতে পারে। AI edit খোলা থাকলে যে কেউ বারবার AI চালিয়ে
দোকানের OpenRouter balance শেষ করে দিতে পারে — print না
কিনেই। দোকানের বাইরে থেকে (রাস্তা, পাশের দোকান) LAN-এ
থাকলেও একই ঝুঁকি।

### ২.২ Repeat AI (এক ছবিতে বারবার paid call)
- Double-tap / retry / page reload-এ একই ছবির জন্য দ্বিতীয়
  paid request যাওয়া।
- Background বদলে বদলে প্রতিবার নতুন AI call (প্রতিটাই টাকা)।
- Preview বারবার চেপে AI ফল দেখে print না করা।

### ২.৩ Print spam
Print বোতাম বারবার চাপলে বা script দিয়ে order পাঠালে queue
ভরে যাবে, কাগজ/কালি নষ্ট হবে, আসল customer-এর order আটকাবে।
Double-tap-এ একই order দুইবার ছাপা হওয়াও এই ঝুঁকিতে পড়ে।

### ২.৪ Upload abuse
- বিশাল file / অনেক file পাঠিয়ে disk ভরা, server ধীর করা।
- ছবি নয় এমন file (renamed), decompression bomb (ছোট file,
  খুললে বিশাল pixel) দিয়ে memory শেষ করা।
- বারবার preview request পাঠিয়ে CPU (background removal ভারী
  কাজ) দখল করা — আসল customer page খুলতে পারবে না।

### ২.৫ Key theft / secret ফাঁস
- OpenRouter key browser, log, error message, poster, config
  file-এ ফাঁস হলে অন্য কেউ দোকানের টাকায় AI চালাবে।
- Shop PIN দুর্বল/অনুমেয় হলে বা queue screen খোলা থাকলে
  customer নিজেই AI unlock করে ফেলবে।

### ২.৬ অন্য customer-এর ছবি (privacy)
- Preview/order-এর ছবি URL অনুমান করে অন্যের ছবি দেখা।
- পুরোনো preview/order অনির্দিষ্টকাল পড়ে থাকা — দোকানের
  PC-তে সব customer-এর মুখের ছবি জমে যাওয়া।
- Queue screen customer-এর phone থেকে খুললে সবার order ও
  ছবি দেখা যাওয়া।

### ২.৭ ভবিষ্যৎ ঝুঁকি (SaaS হলে)
একাধিক দোকান/internet-এ গেলে: দোকানভিত্তিক account, প্রতিটি
দোকানের আলাদা key/budget, HTTPS, আসল login — এই plan LAN
ধরে করা; internet-এ তোলার আগে আলাদা security review লাগবে।
**এই server port-forward করে internet-এ খোলা যাবে না।**

## ৩. প্রস্তাবিত controls

### ৩.১ AI edit locked by default + shop unlock (one-time code)
- AI edit সবসময় বন্ধ (locked) থাকবে। Customer নিজে চালু
  করতে পারবে না।
- Customer দোকানে টাকা দিলে দোকানদার queue screen থেকে
  "AI এডিটের কোড বানান" চাপবেন → ৬ সংখ্যার একবারের কোড,
  মেয়াদ ~১০ মিনিট। দোকানদার কোডটা customer-কে বলবেন,
  customer নিজের phone-এ বসাবে।
- Queue screen ও কোড বানানো **shop PIN** দিয়ে আটকানো থাকবে
  (নাহলে customer নিজেই `/queue` খুলে কোড বানিয়ে ফেলবে)।
  PIN server env-এ (`PHOTO_PRINT_SHOP_PIN`, পছন্দনীয়) বা
  shop config-এ। **PIN বসানো না থাকলে AI কখনোই খুলবে না**
  (fail closed) — ভুলে খোলা থেকে যাওয়ার সুযোগ নেই।
- কোড server-এ শুধু hash আকারে থাকবে, plain কোড কোথাও
  save/log হবে না। মেয়াদ শেষ/ব্যবহৃত কোড আর চলবে না।
- ভুল কোড বারবার দিলে (এক phone/IP থেকে ১০ মিনিটে ৫ বার)
  সাময়িক আটকে যাবে — ৬ সংখ্যা অনুমান করে ভাঙা যাবে না।

### ৩.২ এক ছবিতে ঠিক একটা AI request (idempotency)
- কোড paid call-এর **আগে** atomically খরচ (consume) হবে:
  এক কোড = সর্বোচ্চ একটা AI request, double-tap/retry-তেও
  দ্বিতীয়টা যাবে না।
- একই finished ছবি (একই background/framing) আবার এলে
  আগের AI ফল cache থেকে আসবে — নতুন call নয়, নতুন কোডও
  নয়। সংখ্যা বদলালে (৪টা→৮টা) আবার AI লাগবে না।
- Background বদলালে সেটা নতুন ছবি → নতুন কোড লাগবে
  (দোকান থেকে আবার নিতে হবে); page-এ স্পষ্ট জানিয়ে দেবে,
  চুপচাপ paid call হবে না।
- AI call fail হলে (internet/provider সমস্যা) কোড খরচ হয়েই
  থাকবে, কারণ request পাঠানো হয়েছে; দোকানদার customer-কে
  নতুন কোড ফ্রি দেবেন — এই নিয়মটা দোকানের জন্য লিখে রাখা।
- Customer page প্রতিটি AI চেষ্টায় একটা request id পাঠাবে,
  audit-এ থাকবে; server-এ AI call একটার পর একটা (serialized)
  চলবে যাতে সমান্তরাল double-spend না হয়।

### ৩.৩ Daily cap / budget (auto-off)
- Shop config-এ `ai_daily_cap` (দিনে সর্বোচ্চ কয়বার AI,
  প্রস্তাবিত default ২০) আর `ai_daily_budget_usd` (দিনে
  সর্বোচ্চ খরচ, প্রস্তাবিত default $0.50)। যেকোনো একটা
  পৌঁছালে AI সেদিনের জন্য নিজে থেকে বন্ধ।
- Cap পূর্ণ থাকলে customer-এর কোড খরচ হবে না (আগে cap
  যাচাই, তারপর কোড consume)।
- Cap ০ বসালে AI পুরোপুরি বন্ধ (দোকান চাইলে)।
- Queue screen-এ আজকের AI ব্যবহার (কয়বার/কত খরচ) দেখাবে।

### ৩.৪ Rate limits
- এক IP/phone থেকে preview request সীমিত (প্রস্তাব: ১০
  মিনিটে ৬০ বার — স্বাভাবিক customer-এর জন্য যথেষ্টের বেশি)।
- ভুল AI কোড: ১০ মিনিটে ৫ বার। ভুল shop PIN: সীমা পেরোলে
  সাময়িক আটক।
- ফ্রি flow (সাধারণ edit + print) এসব সীমায় আটকাবে না
  স্বাভাবিক ব্যবহারে।

### ৩.৫ Upload সুরক্ষা
- File size সীমা (বর্তমান ১৫ MB) থাকবে।
- আসলেই JPEG/PNG/WebP ছবি কিনা যাচাই; pixel সংখ্যার সীমা
  (decompression bomb আটকাতে); খুব ছোট/ভাঙা ছবি বাদ।

### ৩.৬ Expiry / privacy
- Preview (customer-এর ছবি) ~২ ঘণ্টা পর নিজে থেকে মুছে যাবে;
  মেয়াদ শেষ preview দিয়ে print হবে না।
- AI cache ~২৪ ঘণ্টা পর মুছে যাবে।
- Preview/order id অনুমান-অযোগ্য random থাকবে; অন্যের ছবির
  URL আন্দাজে পাওয়া যাবে না।
- Queue-র order/ছবি/PDF shop PIN ছাড়া পাওয়া যাবে না
  (print agent-ও PIN পাঠাবে)।

### ৩.৭ Print spam সুরক্ষা
- এক preview থেকে একটাই order: double-tap Print-এ দ্বিতীয়
  order/ছাপা হবে না, আগের order-টাই ফিরে আসবে।
- (ভবিষ্যৎ বিবেচনা: print-এর আগেও দোকানের অনুমোদন লাগবে
  কিনা — এখন print queue-তে যায়, দোকানদার দেখে ছাপেন;
  কাগজ নষ্টের ঝুঁকি agent auto-print চালু থাকলে বেশি।
  মালিকের সিদ্ধান্ত দরকার, §৬ দেখুন।)

### ৩.৮ Audit log
- `data/ai_audit.jsonl`-এ প্রতিটি ঘটনা: কোড তৈরি, AI call
  (model + খরচ), cache hit, আটকানো চেষ্টা (কোড ছাড়া/cap/
  rate limit), fail, ভুল PIN। কোড/PIN/key কখনো log-এ নয়।
- দিনের cap হিসাব এই log থেকেই হবে — server restart হলেও
  হিসাব হারাবে না।

### ৩.৯ Key সুরক্ষা
- Key শুধু server env-এ; code, browser, poster, log, error
  message — কোথাও যাবে না। Customer page শুধু জানবে AI
  আছে কিনা, key/model-এর খরচের তথ্য নয়।
- Security header: `nosniff`, frame-deny, API/preview-তে
  `no-store` cache।

## ৪. Flow — customer ও দোকান

### Customer
1. QR scan → ছবি, মাপ, background, সংখ্যা বাছাই (ফ্রি)।
2. "ভালো এডিট (AI)" বাছলে কোড বসানোর ঘর আসবে, লেখা থাকবে:
   দোকানে টাকা দিয়ে একবারের কোড নিন, এক কোডে একবারই হবে।
3. কোড বসিয়ে "ছবি তৈরি করে দেখান" → system background
   বসিয়ে AI-তে পাঠাবে → preview দেখে Print।
4. কোড না থাকলে/ভুল হলে/মেয়াদ শেষ হলে স্পষ্ট Bangla বার্তা;
   সাধারণ (ফ্রি) edit-এ print তখনো চলবে।
5. Background বদলালে আবার AI চাইলে নতুন কোড লাগবে বলে
   জানিয়ে দেবে।

### দোকানদার
1. একবার setup: server env-এ OpenRouter key + shop PIN;
   print agent-এও একই PIN। PIN না বসালে AI বন্ধই থাকবে।
2. Customer AI চাইলে টাকা নিয়ে queue screen-এ (PIN দিয়ে
   খুলে) কোড বানিয়ে customer-কে বলবেন।
3. Queue screen-এ আজকের AI ব্যবহার/সীমা দেখতে পাবেন।
4. AI fail হলে নতুন কোড ফ্রি দেবেন (customer-এর দোষ নয়)।

## ৫. Config options (প্রস্তাবিত)

| Option | কোথায় | Default | অর্থ |
|---|---|---|---|
| `OPENROUTER_API_KEY` | server env | — | না থাকলে AI নেই |
| `OPENROUTER_IMAGE_MODEL` | server env | মালিক বাছবেন | image model |
| `PHOTO_PRINT_SHOP_PIN` | server env (পছন্দ) / config `shop_pin` | — | না থাকলে AI lock খুলবে না |
| `ai_daily_cap` | shop_config.json | ২০ | দিনে সর্বোচ্চ AI call; ০ = বন্ধ |
| `ai_daily_budget_usd` | shop_config.json | 0.50 | দিনে সর্বোচ্চ AI খরচ; ০ = বন্ধ |
| কোডের মেয়াদ | code ধ্রুবক | ১০ মিনিট | বদলাতে চাইলে config-এ তোলা যায় |
| Preview মেয়াদ | code ধ্রুবক | ২ ঘণ্টা | customer ছবি মুছে যাওয়া |
| AI cache মেয়াদ | code ধ্রুবক | ২৪ ঘণ্টা | একই ছবিতে পুনঃব্যবহার |

## ৬. Trade-offs ও মালিকের সিদ্ধান্ত দরকার

1. **কোড বলা-শোনার ঝামেলা:** প্রতিটি AI customer-এর জন্য
   দোকানদারকে কোড বানিয়ে বলতে হবে। নিরাপত্তার মূল্য এটাই।
   বিকল্প (দোকানের স্থায়ী গোপন কোড) সহজ কিন্তু একবার ফাঁস
   হলে সবাই ব্যবহার করবে — সুপারিশ নয়।
2. **PIN queue-তেও লাগবে:** print agent-এ PIN বসাতে হবে,
   নাহলে agent order পাবে না। Setup-এ এক ধাপ বাড়বে।
   PIN না বসালে queue আগের মতো LAN-এ খোলা থাকবে (কিন্তু
   AI বন্ধ) — privacy-র জন্য PIN বসানোই সুপারিশ।
3. **AI-এর দাম customer কত দেবে?** খরচ ~১–১.৫ টাকা;
   customer-এর কাছে কত নেওয়া হবে (যেমন ১০/২০ টাকা) তা
   মালিক ঠিক করবেন; page/poster-এ দাম দেখানো হবে কিনা।
4. **Daily cap-এর সংখ্যা:** ২০ বার/$0.50 ঠিক আছে কিনা,
   দোকানের ভিড় অনুযায়ী।
5. **Print-ও কি lock হবে?** এখন যে কেউ print order পাঠাতে
   পারে (কাগজের ঝুঁকি)। AI-এর মতো print-এও কোড/অনুমোদন
   লাগবে কিনা — লাগলে customer flow এক ধাপ বাড়বে।
6. **Cache privacy:** একই ছবি আবার এলে cache থেকে ফল আসবে
   কোড ছাড়াই (টাকা খরচ হয় না বলে)। একই ছবি অন্য কেউ
   দিলে সে আগের AI ফল পেয়ে যাবে — ছবিটা তার কাছেই ছিল
   বলে ঝুঁকি কম, তবু মালিক জানুন।
7. **LAN-এর বাইরে নয়:** এই ব্যবস্থা দোকানের LAN-এর জন্য।
   Internet/SaaS-এ গেলে account/login/HTTPSসহ নতুন plan।

## ৭. Implementation steps (অনুমোদনের পর)

1. `ai_security.py`: PIN যাচাই, one-time code (hash, expiry,
   atomic consume), daily cap/budget, audit log, AI cache,
   rate limiter।
2. `shop_config.py`: `shop_pin`, `ai_daily_cap`,
   `ai_daily_budget_usd` + CLI; PIN কখনো print/echo নয়।
3. `server.py`:
   - `/api/shop/ai-code` (শুধু PIN দিয়ে) কোড তৈরি।
   - Preview-তে AI: cap → কোড consume → একটাই call →
     cache; cache hit-এ call/কোড নয়; সব audit।
   - Queue/order/PDF/status endpoint-এ PIN (PIN বসানো থাকলে)।
   - Upload যাচাই (type/pixel), preview rate limit, expiry
     cleanup, print double-tap idempotency, security header।
   - Options-এ শুধু AI আছে/খোলা যাবে কিনা; PIN/key নয়।
4. Customer page: AI কোডের ঘর + স্পষ্ট নির্দেশনা; request id।
5. Queue screen: PIN জিজ্ঞাসা, কোড বানানোর বোতাম + বড় করে
   কোড দেখানো, আজকের AI ব্যবহার।
6. Print agent: PIN header পাঠানো; setup-এ PIN জিজ্ঞাসা।
7. PLAN.md/README.md হালনাগাদ: setup ক্রম, নিয়ম, সীমা।
8. আগের খসড়া code (§শুরুর সৎ অবস্থা) plan-এর সঙ্গে মিলিয়ে
   হয় ঠিক করা, নয় ফেলে নতুন করে — মালিকের সিদ্ধান্ত অনুযায়ী।

## ৮. Tests (mock, আসল key/network ছাড়া)

1. কোড ছাড়া AI চাইলে: আটকাবে, **AI call শূন্য**।
2. ভুল/মেয়াদ-শেষ/ব্যবহৃত কোড: আটকাবে, AI call শূন্য।
3. এক কোডে ঠিক একটা AI call; একই কোড আবার দিলে আটকাবে।
4. একই ছবি আবার (double-tap/retry/সংখ্যা বদল): cache hit,
   দ্বিতীয় AI call নয়, নতুন কোডও লাগে না।
5. Background বদলে AI: নতুন কোড ছাড়া আটকাবে।
6. Daily cap পূর্ণ: আটকাবে এবং কোড খরচ হবে না; budget
   পূর্ণ হলেও একই; cap ০ হলে AI বন্ধ।
7. PIN ছাড়া/ভুল PIN-এ কোড তৈরি ও queue data আটকাবে;
   PIN বসানো না থাকলে AI কখনো খুলবে না।
8. ভুল কোড/PIN rate limit; preview rate limit।
9. Upload: ছবি-নয় file, বিশাল pixel, বড় file আটকাবে।
10. Preview মেয়াদ শেষে print আটকাবে; double-tap print-এ
    একটাই order।
11. Audit log-এ call/খরচ/আটকানো ঘটনা আছে; কোড/PIN/key নেই।
12. ফ্রি flow আগের মতোই: সব পুরোনো test (background, layout,
    slider, দাম, queue, agent mock) আবার পাস।
13. আসল পরীক্ষা (মালিকের key + PIN বসিয়ে): একটা ছবিতে
    কোড দিয়ে AI, খরচ মিলিয়ে দেখা, মুখ বদলায় কিনা —
    এটা ছাড়া "কাজ করে" বলা যাবে না।
