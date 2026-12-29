#!/usr/bin/env python3
"""Steps 4+5 mock test: NO real printer involved.

- shop config round-trip, owner default prices, shop override/hide
- server options expose shop name/prices; order carries price
- print agent --once --mock polls queue, downloads PDF, reports
  printing->done (mock log written, nothing physically printed)
- QR poster PNG/PDF generated (A4 @300dpi), prices on poster
Run: .venv/bin/python tests/test_steps45.py
"""
import json
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
import qr_poster  # noqa: E402
import shop_config  # noqa: E402

PORT = 8877
URL = f"http://127.0.0.1:{PORT}"


def get(path):
    with urllib.request.urlopen(URL + path, timeout=10) as r:
        return json.loads(r.read())


def main():
    # --- config: owner default prices (bulk discount), shop override
    cfg = shop_config.load(BASE / "nonexistent.json")
    defaults = {4: 20, 8: 40, 12: 55, 16: 70, 20: 85, 24: 100}
    assert cfg["prices_taka"] == defaults, cfg["prices_taka"]
    for q, taka in defaults.items():
        assert shop_config.price_for(q, cfg) == taka
    # per-photo price falls as quantity rises (bulk discount)
    per = [defaults[q] / q for q in sorted(defaults)]
    assert per == sorted(per, reverse=True), per
    cfg.update({"shop_name": "পরীক্ষা ফটো স্টুডিও",
                "url": "http://192.168.1.10:8765/",
                "prices_taka": {12: 50, 24: 0}})   # override + hide
    shop_config.save(cfg)
    try:
        assert shop_config.price_for(8) == 40      # default kept
        assert shop_config.price_for(12) == 50     # shop override
        assert shop_config.price_for(24) is None   # hidden with 0
        cfg["prices_taka"] = dict(defaults)        # poster: all defaults

        # --- poster
        out = qr_poster.make_poster(cfg["shop_name"], cfg["url"],
                                    str(BASE / "tests" / "qr-poster"),
                                    prices=cfg["prices_taka"])
        from PIL import Image
        with Image.open(out["png"]) as im:
            assert im.size == (2480, 3508), im.size
        assert Path(out["pdf"]).stat().st_size > 10_000
        print("poster OK:", out)

        # --- queue order (reuse an existing verified sheet PDF)
        order_id = "ord-test-steps45"
        dest = BASE / "queue" / order_id
        dest.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(BASE / "tests" / "passport-shop-10-white-rotated.pdf",
                        dest / "sheet.pdf")
        shutil.copyfile(BASE / "tests" / "passport-shop-10-white-rotated.jpg",
                        dest / "sheet.jpg")
        (dest / "order.json").write_text(json.dumps({
            "order_id": order_id, "status": "queued",
            "preset": "passport_shop", "preset_label": "পাসপোর্ট (৩৮×৪৮)",
            "background": "white", "count": 8,
            "price_taka": shop_config.price_for(8),
            "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }, ensure_ascii=False), encoding="utf-8")

        server = subprocess.Popen(
            [sys.executable, str(BASE / "server.py"), "--port", str(PORT),
             "--host", "127.0.0.1"], stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True)
        try:
            for _ in range(50):
                try:
                    opts = get("/api/options")
                    break
                except Exception:
                    time.sleep(0.2)
            assert opts["shop_name"] == cfg["shop_name"], opts
            assert opts["prices_taka"] == {"4": 20, "8": 40, "12": 50,
                                       "16": 70, "20": 85}, opts

            # --- agent mock run
            run = subprocess.run(
                [sys.executable, str(BASE / "print_agent.py"),
                 "--once", "--mock", "--server", URL,
                 "--printer", "Mock Printer"],
                capture_output=True, text=True, timeout=60)
            print(run.stdout, run.stderr)
            assert run.returncode == 0
            assert "done via mock" in run.stdout

            orders = get("/api/queue")
            mine = [o for o in orders["orders"]
                    if o["order_id"] == order_id][0]
            assert mine["status"] == "done", mine
            assert mine["price_taka"] == 40
            assert orders["summary"]["money_done_today_taka"] >= 40
            log = (BASE / "agent_downloads" / "mock_print.log").read_text()
            assert order_id in log and "scale=100%" in log
            print("agent mock OK; summary:", orders["summary"])
        finally:
            server.terminate()
            shutil.rmtree(dest, ignore_errors=True)
    finally:
        (BASE / "shop_config.json").unlink(missing_ok=True)
    print("ALL STEP 4+5 MOCK TESTS PASS (no real printer used)")


if __name__ == "__main__":
    main()
