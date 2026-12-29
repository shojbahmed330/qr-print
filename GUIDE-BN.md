# ছবি প্রিন্ট — পুরো প্রক্রিয়া (বাংলা গাইড)

## কীভাবে কাজ করে (live, demo না)

```
Customer-এর মোবাইল (নিজের mobile internet, দোকানের WiFi লাগবে না)
   │  QR scan
   ▼
Cloud server (Render) — customer page, প্রতি দোকানের আলাদা QR link
   │  দোকানের app নিজে থেকে connect করে order নেয়
   │  (port forwarding লাগে না, public IP লাগে না)
   ▼
দোকানের computer-এর Desktop App (এক double-click)
   ├─ Operator panel (নিজের window, browser না)
   ├─ ছবি তৈরি / background বদল (এই computer-এই)
   ├─ AI edit: customer চাইলে panel-এ notification, টাকা নিয়ে
   │  Approve চাপলে তবেই একবার AI চলবে (+২ টাকা)
   └─ Print agent → দোকানের printer (A4 photo paper, 100% মাপ)
```

- **Cloud server deploy করা লাগবে একবারই** (Render-এ করা হয়েছে,
  নিচে দেখুন)। প্রতিদিন দোকানে শুধু Desktop App চালু রাখলেই হবে।
- Customer-এর ছবি cloud হয়ে দোকানের computer-এ আসে, কাজ শেষে
  cloud থেকে মুছে যায় (২ ঘণ্টার মধ্যে)। AI key cloud-এ থাকে না,
  থাকে শুধু দোকানের computer-এর app settings-এ।
- **LAN mode (fallback):** cloud না থাকলে app দোকানের WiFi
  ঠিকানায় QR বানায়; তখন customer-কে দোকানের WiFi-তে থাকতে হয়।
  Cloud বসানো থাকলে QR নিজে থেকেই cloud ঠিকানার হবে।

## খরচ (সৎ হিসাব)

| পথ | খরচ | সীমা |
|---|---|---|
| Render free (এখনকারটা) | ০ টাকা | ১৫ মিনিট কেউ না এলে server ঘুমিয়ে যায়; পরের customer-এর page খুলতে ~১ মিনিট দেরি হতে পারে। পরীক্ষার জন্য ঠিক আছে, আসল দোকানের জন্য বিরক্তিকর। |
| Render paid (Starter) | মাসে প্রায় $7 (কেনার আগে Render-এর দাম দেখে নিন) | ঘুমায় না, সবসময় চালু। দোকান চালু হলে এটাই নেওয়ার পরামর্শ। |
| নিজের VPS | মাসে প্রায় $5–10 | নিজে maintain করতে হয় (update, security)। অনেক দোকান হলে লাভজনক। |

AI edit-এর খরচ আলাদা: ছবিপ্রতি প্রায় ১–২ টাকার মতো API খরচ,
customer-এর কাছ থেকে +২ টাকা নেওয়া হয়। দিনে সর্বোচ্চ ২০ বার
AI চলবে (app-এ বদলানো যায়), তারপর নিজে বন্ধ হয়ে যাবে।

## Windows-এ app বানানো (একবার, নিজের PC-তে)

এই Linux VM থেকে Windows `.exe` বানানো যায় না (PyInstaller
cross-compile করে না, Wine দিয়ে বানানো ভরসাযোগ্য না) — তাই
source package দেওয়া হয়েছে, নিজের Windows PC-তে এক click-এ
`.exe` তৈরি হবে:

1. Python 3.12 বসান (python.org, "Add to PATH" টিক দিন)।
2. **Microsoft Visual C++ Redistributable (x64) বসান** —
   https://aka.ms/vs/17/release/vc_redist.x64.exe
   (এটা না থাকলে app চালুতে onnxruntime DLL error আসবে।)
3. Package-এর zip **Extract** করুন (zip-এর ভেতর থেকে চালাবেন না)।
4. **`build_windows.bat`-এ double-click করুন।** নিজে নিজে
   দরকারি সব বসিয়ে `dist\PhotoPrintQR\PhotoPrintQR.exe` বানাবে।
5. `dist\PhotoPrintQR` folder-টা দোকানের computer-এ copy করুন,
   `.exe`-এর Desktop shortcut বানান।
6. একই folder-এ **SumatraPDF.exe** রাখুন (free,
   sumatrapdfreader.org) — ঠিক মাপে print-এর জন্য লাগবে।
7. `.exe` double-click → প্রথমবার setup wizard আসবে:
   দোকানের নাম → PIN → AI key paste (OpenAI key থাকলে সেটাই;
   key শুধু এই computer-এই save হবে, কোথাও পাঠানো হবে না) →
   printer বাছাই → cloud তথ্য (নিচের ধাপ) → QR পোস্টার print।

`.exe` বানাতে সমস্যা হলে `start_windows.bat` double-click করলেও
app চলবে (source থেকে সরাসরি)।

## Cloud-এর সঙ্গে app জোড়া দেওয়া (pairing)

Render-এ cloud server চালু আছে। দোকানের জন্য একটা shop ID আর
pairing token তৈরি করা হয়েছে (আলাদা করে জানানো হবে)। App-এর
Settings (বা প্রথম setup wizard)-এ বসান:

- Cloud URL: Render-এর ঠিকানা (যেমন `https://....onrender.com`)
- Cloud shop ID: দেওয়া ID
- Cloud pairing token: দেওয়া token (password-এর মতো, কাউকে দেবেন না)

Save করে app আবার চালু করুন। QR পোস্টার নতুন করে print করুন —
এবার QR-এ cloud ঠিকানা থাকবে, customer নিজের internet-এই scan
করতে পারবে।

## প্রতিদিনের ব্যবহার (operator)

1. Computer চালু করে app খুলুন (autostart চালু থাকলে নিজেই খুলবে)।
2. Printer-এ A4 photo paper দিয়ে রাখুন।
3. Customer QR scan করে ছবি দেবে, মাপ/background/সংখ্যা বাছবে,
   Print চাপলে নিজে নিজে print হয়ে বের হবে। টাকা নিয়ে ছবি দিন।
4. AI edit চাইলে panel-এ শব্দসহ notification আসবে। +২ টাকা নিয়ে
   **Approve** চাপুন, না হলে **Reject**। এক অনুমোদনে মাত্র একবারই
   AI চলবে।
5. Close চাপলে app tray-তে যাবে, বন্ধ হবে না। পুরো বন্ধ করতে
   tray icon থেকে "বন্ধ করুন"।

দাম: ৪টা ২০, ৮টা ৪০, ১২টা ৫৫, ১৬টা ৭০, ২০টা ৮৫, ২৪টা ১০০ টাকা।
AI edit নিলে +২ টাকা।

## Live test checklist (নিজের PC + ফোনে)

- [ ] `build_windows.bat` দিয়ে `.exe` তৈরি হলো, double-click-এ খুলল
- [ ] Wizard-এ নাম/PIN/key/printer/cloud বসানো হলো
- [ ] QR পোস্টার print হলো, দোকানে লাগানো হলো
- [ ] নিজের ফোনে **WiFi বন্ধ করে mobile internet-এ** QR scan করে
      customer page খুলল (free server ঘুমিয়ে থাকলে প্রথমবার
      ~১ মিনিট লাগতে পারে)
- [ ] ফ্রি edit-এ ৪টা ছবি print দিলে printer থেকে বের হলো
- [ ] ছবির মাপ মেপে দেখুন: দোকানের মাপ ৩৮×৪৮ মিমি ঠিক আছে কিনা,
      ধার কেটে যাচ্ছে কিনা (printer-এ borderless/photo mode লাগতে পারে)
- [ ] AI edit বাছলে panel-এ notification + শব্দ এলো
- [ ] Approve চাপলে ছবি পরিষ্কার হয়ে এলো, মুখ বদলায়নি,
      background-এর রঙ একই আছে, মোট দামে +২ টাকা যোগ হয়েছে
- [ ] Reject চাপলে AI চলল না, সাধারণ edit-এ print হলো
- [ ] App close করে tray থেকে আবার খোলা গেল
- [ ] Computer restart দিলে app নিজে চালু হলো (autostart)

## সমস্যা হলে

- **Page খুলতে দেরি:** Render free server ঘুম থেকে উঠছে (~১ মিনিট)।
  দোকান চালু হলে paid নিলে এটা থাকবে না।
- **"দোকানের computer সাড়া দিচ্ছে না":** app চালু আছে কিনা,
  computer-এ internet আছে কিনা, Settings-এ cloud তথ্য ঠিক আছে কিনা দেখুন।
- **Print হচ্ছে না:** printer চালু + paper আছে কিনা, Settings-এ
  ঠিক printer বাছা আছে কিনা, SumatraPDF.exe app-এর folder-এ আছে কিনা।
- **AI চলছে না:** Settings-এ key বসানো আছে কিনা, PIN বসানো আছে
  কিনা, দিনের ২০ বারের সীমা শেষ কিনা, OpenAI account-এ balance
  আছে কিনা দেখুন।

## ডকুমেন্ট প্রিন্ট (PDF / Word / JPG / PNG) ও আইডি কার্ড

Customer প্রথম পর্দায় আগে ধরন বাছবে: **ছবি প্রিন্ট** (পাসপোর্ট),
**JPG প্রিন্ট**, **Word প্রিন্ট**, **ডকুমেন্ট (PDF) প্রিন্ট** বা
**আইডি কার্ড প্রিন্ট** — তারপর সেই ধরনের ফাইল upload করবে। ডকুমেন্টে PDF/DOC/DOCX/JPG/PNG ফাইল দিলে
পৃষ্ঠা গুনে দাম দেখাবে (JPG/PNG ছবি পুরো A4 পেজে, কাটা ছাড়া,
সাদা marginসহ বসে, preview দেখা যায়); কপি,
সাদা-কালো/রঙিন আর পৃষ্ঠার range (যেমন 1-3,5) বাছা যাবে।
দাম পরে ঠিক করা যাবে — আপাতত default সাদা-কালো পৃষ্ঠাপ্রতি
৫ টাকা, রঙিন ২০ টাকা; app-এর Settings থেকে যেকোনো সময় বদলানো যায়।

**Microsoft Word বাধ্যতামূলক:** Word ফাইল (DOC/DOCX) দোকানের
computer-এ Microsoft Word দিয়েই সরাসরি print হয়, যাতে format
একদম হুবহু থাকে; customer-এর বাছা পৃষ্ঠার range (যেমন ১০
পৃষ্ঠার ফাইলে শুধু ৫-৭) আর কপির সংখ্যাও Word-এই যায়। এই
software ব্যবহার করতে হলে দোকানের computer-এ Microsoft Word
বসানো থাকতেই হবে। Word না থাকলে LibreOffice দিয়ে fallback
হবে, তখন format একটু সরে যেতে পারে — সেটা ঠিক পথ নয়।
সতর্কতা: Word-এর font ওই computer-এ না থাকলে লেখা সরে যেতে
পারে — বিশেষ করে পুরোনো Bijoy/SutonnyMJ ফাইলে। Unicode বাংলা
font থাকলে ঠিক থাকে। Macro-ওয়ালা Word ফাইল নেওয়া হয় না
(নিরাপত্তা)। ফাইল সর্বোচ্চ ২০ MB, কাজ শেষে মুছে যায়।

**আইডি কার্ড:** সামনের ছবি বাধ্যতামূলক, পেছনের ছবি ঐচ্ছিক।
দুই পাশ এক A4 পেজের মাঝখানে (ওপরে-নিচে ও ডানে-বামে কেন্দ্রে)
একটার ওপরে আরেকটা বসে, প্রতিটা ১০০×৬৩mm (আসল NID
৮৫.৬×৫৪mm-এর চেয়ে একটু বড়, কখনো ছোট নয়)। দাম ডকুমেন্টের
পৃষ্ঠাপ্রতি দামেই (১ পৃষ্ঠা), কপি ও সাদা-কালো/রঙিন বাছা যায়,
preview দেখে print চাপতে হয়।

Operator-এর dashboard একটাই: ছবি + ডকুমেন্ট order, AI অনুমোদন,
queue, আজকের মোট হিসাব (ছবি/ডকুমেন্ট/AI আলাদা করে), Settings —
সব এক app-এ।
