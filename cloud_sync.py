#!/usr/bin/env python3
"""Desktop-side cloud sync (owner 2026-12-29).

The shop app connects OUTBOUND to the cloud relay (polling with
the shop pairing token) — no port forwarding, no public IP.
Customer jobs from their own mobile internet are executed against
the LOCAL server (same code as LAN mode), so preview generation,
AI approval on the operator panel (key stays on this PC) and
printing all happen exactly as in LAN mode. Results/status go
back to the relay for the customer.

Mapping cloud<->local ids is kept in cloud_sync_state.json in the
app home so a restart does not lose in-flight AI requests.
"""
from __future__ import annotations

import base64
import json
import os
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlparse


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    # S9: pairing token / shop PIN must never follow a redirect
    # to another host.
    def redirect_request(self, *args, **kwargs):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def _validate_cloud_url(url: str) -> str:
    """S9 URL revalidate at load: origin-only https (http only
    for loopback dev), no userinfo/path/query."""
    parsed = urlparse((url or "").strip())
    host = (parsed.hostname or "").lower()
    loopback = host in ("localhost", "127.0.0.1", "::1")
    if not host or parsed.username or parsed.password \
            or parsed.query or parsed.fragment \
            or parsed.path not in ("", "/"):
        raise ValueError("Cloud URL ঠিক নয়। শুধু https://host বসান।")
    if parsed.scheme != "https" and not (
            loopback and parsed.scheme == "http"):
        raise ValueError("Cloud URL https হতে হবে।")
    return f"{parsed.scheme}://{parsed.netloc}"


def _validate_local_url(url: str) -> str:
    parsed = urlparse((url or "").strip())
    host = (parsed.hostname or "").lower()
    if host not in ("localhost", "127.0.0.1", "::1") \
            or parsed.scheme != "http" or parsed.username:
        raise ValueError("Local server URL loopback হতে হবে।")
    return f"http://{parsed.netloc}"


class CloudSync:
    def __init__(self, cloud_url: str, shop_id: str, token: str,
                 local_url: str, state_path: Path,
                 poll_seconds: float = 2.0):
        self.cloud = _validate_cloud_url(cloud_url)
        self.shop_id = shop_id
        self.token = token
        self.local = _validate_local_url(local_url)
        self.ai_available = False
        self.state_path = state_path
        self.poll_seconds = poll_seconds
        self.stop_event = threading.Event()
        self.status = "cloud বন্ধ"
        self.thread: threading.Thread | None = None
        self.last_poll_at = ""
        self.last_error_bn = ""
        self.settings_warning_bn = ""
        self.jobs_done = 0
        self.state = self._load_state()

    def status_dict(self) -> dict:
        return {"status": self.status, "shop_id": self.shop_id,
                "cloud_url": self.cloud,
                "last_poll_at": self.last_poll_at,
                "last_error_bn": self.last_error_bn,
                "settings_warning_bn": self.settings_warning_bn,
                "jobs_done": self.jobs_done,
                "settings_version":
                    self.state.get("settings_version", -1)}

    # ------------------------------------------------------------ state
    def _load_state(self) -> dict:
        if self.state_path.is_file():
            try:
                return json.loads(
                    self.state_path.read_text(encoding="utf-8"))
            except Exception:
                pass
        return {"previews": {}, "ai": {}, "ai_status": {},
                "orders": {}, "settings_version": -1}

    def _save_state(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        # keep only recent mappings
        for key in ("previews", "ai", "ai_status", "orders"):
            items = list(self.state.get(key, {}).items())[-200:]
            self.state[key] = dict(items)
        self.state_path.write_text(
            json.dumps(self.state, ensure_ascii=False), encoding="utf-8")

    # -------------------------------------------------------------- http
    def _cloud(self, method: str, path: str, payload=None) -> dict:
        # Revalidate every call; token never leaves this origin.
        base = _validate_cloud_url(self.cloud)
        data = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(
            base + path, data=data, method=method,
            headers={"Authorization": f"Bearer {self.token}",
                     "X-Shop-Id": self.shop_id,
                     "X-Ai-Available":
                         "1" if self.ai_available else "0",
                     "Content-Type": "application/json"})
        with _OPENER.open(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _local(self, method: str, path: str, payload=None):
        data = json.dumps(payload).encode() if payload is not None else None
        headers = {"Content-Type": "application/json"}
        pin = os.environ.get("PHOTO_PRINT_SHOP_PIN", "").strip()
        if pin:
            headers["X-Shop-Pin"] = pin
        req = urllib.request.Request(
            self.local + path, data=data, method=method,
            headers=headers)
        try:
            with _OPENER.open(req, timeout=120) as resp:
                body = resp.read()
                ctype = resp.headers.get("Content-Type", "")
                return resp.status, (json.loads(body.decode())
                                     if "json" in ctype else body)
        except urllib.error.HTTPError as exc:
            body = exc.read()
            try:
                return exc.code, json.loads(body.decode())
            except Exception:
                return exc.code, {"error": "সমস্যা হয়েছে"}

    # -------------------------------------------------------------- jobs
    def _result(self, job_id: str, result=None, error=None,
                sheet_jpg: bytes | None = None,
                claim_token: str | None = None) -> None:
        payload = {"result": result, "error": error,
                   "claim_token": claim_token}
        if sheet_jpg:
            payload["sheet_jpg_b64"] = base64.b64encode(
                sheet_jpg).decode()
        self._cloud("POST", f"/api/agent/jobs/{job_id}/result", payload)


    def _cloud_file(self, job_id: str, name: str) -> bytes:
        req = urllib.request.Request(
            f"{self.cloud}/api/agent/jobs/{job_id}/file/{name}",
            headers={"Authorization": f"Bearer {self.token}",
                     "X-Shop-Id": self.shop_id})
        with _OPENER.open(req, timeout=60) as resp:
            return resp.read()

    def _recreate_cloud_doc(self, cloud_doc_id: str, info: dict):
        """Preview was made in the cloud (shop PC offline then);
        download originals and recreate locally for printing."""
        parts = {}
        for name in info.get("files", []):
            blob = self._cloud_file(cloud_doc_id, name)
            parts[name] = {"filename": name, "file":
                "data:application/octet-stream;base64," +
                base64.b64encode(blob).decode()}
        if info.get("kind") == "idcard":
            front = next((v for k, v in parts.items()
                          if k.startswith("front")), None)
            back = next((v for k, v in parts.items()
                         if k.startswith("back")), None)
            return self._local("POST", "/api/idcard/preview",
                               {"front": front, "back": back})
        only = next(iter(parts.values()), None)
        if only:
            only = {**only, "filename":
                    info.get("filename") or only["filename"]}
        return self._local("POST", "/api/doc/preview", only or {})

    def handle_job(self, job: dict) -> None:
        kind, job_id, payload = job["kind"], job["job_id"], job["payload"]
        claim_token = job.get("claim_token")
        stop_hb = threading.Event()

        def heartbeat():
            # C9: keep the lease during long Word/AI work so
            # the job is never reclaimed and printed twice.
            while not stop_hb.wait(30):
                try:
                    self._cloud(
                        "POST",
                        f"/api/agent/jobs/{job_id}/heartbeat",
                        {"claim_token": claim_token})
                except Exception:
                    return
        if claim_token:
            threading.Thread(target=heartbeat, daemon=True,
                             name="cloud-heartbeat").start()
        try:
            self._handle_job_inner(job, claim_token)
        finally:
            stop_hb.set()

    def _handle_job_inner(self, job: dict, claim_token) -> None:
        kind, job_id, payload = job["kind"], job["job_id"], job["payload"]
        _orig_result = self._result

        def _result(*a, **kw):
            kw.setdefault("claim_token", claim_token)
            return _orig_result(*a, **kw)
        self._result = _result
        try:
            if kind == "options":
                code, data = self._local("GET", "/api/options")
                self._result(job_id, result=data if code == 200 else None,
                             error=None if code == 200
                             else data.get("error"))
            elif kind == "preview":
                payload = dict(payload)
                cloud_ai = payload.get("ai_request_id")
                if cloud_ai:
                    payload["ai_request_id"] = self.state["ai"].get(cloud_ai)
                code, data = self._local("POST", "/api/preview", payload)
                if code != 200:
                    self._result(job_id, error=data.get("error"))
                    return
                self.state["previews"][job_id] = data["preview_id"]
                self._save_state()
                _, sheet = self._local(
                    "GET", data.get("preview_url")
                    or f"/preview/{data['preview_id']}.jpg")
                data = {**data, "preview_id": job_id,
                        "preview_url":
                            f"/s/{self.shop_id}/preview/{job_id}.jpg"}
                self._result(job_id, result=data,
                             sheet_jpg=sheet if isinstance(sheet, bytes)
                             else None)
            elif kind == "ai-request":
                code, data = self._local("POST", "/api/ai-request", payload)
                if code not in (200, 201):
                    self._result(job_id, error=data.get("error"))
                    return
                self.state["ai"][job_id] = data["request_id"]
                self.state["ai_status"][job_id] = data["status"]
                self._save_state()
                self._result(job_id, result={
                    "request_id": job_id, "status": data["status"]})
            elif kind == "print":
                local_preview = self.state["previews"].get(
                    payload.get("preview_id"))
                if not local_preview and payload.get("cloud_preview"):
                    # Preview was made in the cloud (shop PC was
                    # offline then); rebuild it locally now so
                    # print quality/AI rules stay on the shop PC.
                    code, data = self._local(
                        "POST", "/api/preview",
                        payload["cloud_preview"])
                    if code == 200:
                        local_preview = data["preview_id"]
                        self.state["previews"][
                            payload["preview_id"]] = local_preview
                        self._save_state()
                if not local_preview:
                    self._result(job_id, error="প্রিভিউ পাওয়া যায়নি। "
                                               "আবার ছবি তৈরি করুন।")
                    return
                code, data = self._local(
                    "POST", "/api/print",
                    {"preview_id": local_preview,
                     "idempotency_key":
                         payload.get("idempotency_key")})
                if code == 200 and data.get("order_id"):
                    self.state.setdefault("orders", {})[job_id] = {
                        "local_order_id": data["order_id"],
                        "status": "queued"}
                    self._save_state()
                self._result(job_id,
                             result=data if code == 200 else None,
                             error=None if code == 200
                             else data.get("error"))
            elif kind in ("doc/preview", "doc/print", "idcard/preview"):
                payload = dict(payload)
                if kind == "doc/print":
                    cloud_doc_id = payload.get("doc_id")
                    local_id = self.state["previews"].get(cloud_doc_id)
                    if not local_id and payload.get("cloud_doc"):
                        code, data = self._recreate_cloud_doc(
                            cloud_doc_id, payload["cloud_doc"])
                        if code != 200:
                            self._result(job_id,
                                         error=data.get("error"))
                            return
                        local_id = data["doc_id"]
                        self.state["previews"][cloud_doc_id] = local_id
                        self._save_state()
                    payload["doc_id"] = local_id or cloud_doc_id
                    payload.pop("cloud_doc", None)
                code, data = self._local("POST", f"/api/{kind}", payload)
                sheet = None
                if code == 200 and kind in ("doc/preview", "idcard/preview"):
                    self.state["previews"][job_id] = data["doc_id"]
                    self._save_state()
                    if data.get("preview_url"):
                        _, sheet = self._local(
                            "GET", data["preview_url"])
                        data = {**data, "preview_url":
                                f"/s/{self.shop_id}/preview/{job_id}.jpg"}
                    data = {**data, "doc_id": job_id}
                if code == 200 and kind == "doc/print" \
                        and data.get("order_id"):
                    self.state.setdefault("orders", {})[job_id] = {
                        "local_order_id": data["order_id"],
                        "status": "queued"}
                    self._save_state()
                self._result(job_id,
                             result=data if code == 200 else None,
                             error=None if code == 200
                             else data.get("error"),
                             sheet_jpg=sheet if isinstance(sheet, bytes)
                             else None)
            else:
                self._result(job_id, error="unknown job")
        except Exception as exc:  # noqa: BLE001 - report, keep polling
            try:
                self._result(
                    job_id,
                    error=f"দোকানের কম্পিউটারে সমস্যা: {exc}")
            except Exception:
                pass
        finally:
            self._result = _orig_result

    def push_ai_statuses(self) -> None:
        for cloud_id, local_id in list(self.state["ai"].items()):
            if self.state["ai_status"].get(cloud_id) in (
                    "done", "rejected", "expired", "failed"):
                continue
            code, data = self._local("GET", f"/api/ai-request/{local_id}")
            if code != 200:
                continue
            if data["status"] != self.state["ai_status"].get(cloud_id):
                self.state["ai_status"][cloud_id] = data["status"]
                self._save_state()
                self._cloud("POST", "/api/agent/ai-status",
                            {"job_id": cloud_id,
                             "status": data["status"],
                             "error": data.get("error")})

    def push_order_statuses(self) -> None:
        """Real print status -> cloud ledger + FormPilot webhook."""
        orders = self.state.get("orders", {})
        pending = {cid: o for cid, o in orders.items()
                   if o.get("status") not in
                   ("done", "failed", "cancelled")}
        if not pending:
            return
        code, data = self._local("GET", "/api/queue")
        if code != 200:
            return
        local = {o["order_id"]: o.get("status")
                 for o in data.get("orders", [])}
        for cloud_id, info in pending.items():
            status = local.get(info.get("local_order_id"))
            if status and status != info.get("status"):
                self._cloud("POST", "/api/agent/order-status", {
                    "job_id": cloud_id, "status": status,
                    "local_order_id": info.get("local_order_id")})
                info["status"] = status
                self._save_state()

    def pull_settings(self) -> None:
        """FormPilot-set prices -> local shop config (API v1).

        Stopgap until the cloud has a durable database: if the
        cloud restarted and its settings_version went BACKWARDS
        (shop re-created with default prices), do NOT overwrite
        the shop's real local prices with those defaults. Keep
        the local version and warn; sync resumes when the cloud
        version passes the local one again."""
        try:
            data = self._cloud("GET", "/api/agent/settings")
        except Exception:
            return
        try:
            version = int(data.get("settings_version", -1))
        except (TypeError, ValueError):
            return
        known = self.state.get("settings_version", -1)
        try:
            known = int(known)
        except (TypeError, ValueError):
            known = -1
        if version == known:
            return
        if version < known:
            self.settings_warning_bn = (
                "Cloud restart হয়ে দাম default হয়ে গেছে মনে হচ্ছে, "
                "তাই দোকানের আসল দাম বদলানো হয়নি। FormPilot থেকে "
                "দাম আবার save করলে sync আবার চলবে।")
            self.status = "cloud যুক্ত (দাম sync বন্ধ: cloud restart?)"
            return
        settings = data.get("settings") or {}
        try:
            import shop_config
            cfg = shop_config.load()
            if settings.get("prices_taka"):
                prices = {}
                for k, v in settings["prices_taka"].items():
                    try:
                        q, p = int(k), float(v)
                    except (TypeError, ValueError):
                        continue
                    if q > 0 and p >= 0:   # never a negative price
                        prices[q] = int(p) if p == int(p) else p
                if prices:
                    # merge, so quantities the cloud did not send
                    # keep the shop's local price (not hidden)
                    cfg["prices_taka"] = {
                        **cfg.get("prices_taka", {}), **prices}
            for key in ("doc_bw_price_taka",
                        "doc_colour_price_taka",
                        "ai_edit_price_taka"):
                if settings.get(key) is not None:
                    try:
                        v = float(settings[key])
                    except (TypeError, ValueError):
                        continue
                    if v >= 0:
                        cfg[key] = v
            shop_config.save(cfg)
        except Exception:
            return
        self.settings_warning_bn = ""
        self.state["settings_version"] = version
        self._save_state()

    def poll_once(self) -> int:
        try:
            code, opts = self._local("GET", "/api/options")
            self.ai_available = bool(
                code == 200 and isinstance(opts, dict)
                and opts.get("ai_unlock_ready"))
        except Exception:
            self.ai_available = False
        data = self._cloud("GET", "/api/agent/jobs")
        jobs = data.get("jobs", [])
        for job in jobs:
            self.handle_job(job)
            self.jobs_done += 1
        self.push_ai_statuses()
        self.push_order_statuses()
        self.pull_settings()
        self.last_poll_at = time.strftime("%Y-%m-%d %H:%M:%S")
        self.last_error_bn = ""
        if not self.settings_warning_bn:
            self.status = f"cloud যুক্ত ({self.shop_id})"
        return len(jobs)

    def run(self) -> None:
        while not self.stop_event.is_set():
            try:
                self.poll_once()
            except Exception as exc:  # noqa: BLE001
                self.last_error_bn = f"cloud সমস্যা: {exc}"
                self.status = self.last_error_bn
            self.stop_event.wait(self.poll_seconds)

    def start(self) -> threading.Thread:
        self.stop_event.clear()
        self.thread = threading.Thread(target=self.run, daemon=True,
                                       name="cloud-sync")
        self.thread.start()
        return self.thread

    def stop(self, join_timeout: float = 5.0) -> None:
        """Stop polling and wait briefly for the thread, so a
        settings-save restart never leaves two syncs running."""
        self.stop_event.set()
        thread = self.thread
        if thread is not None and thread.is_alive() \
                and thread is not threading.current_thread():
            thread.join(timeout=join_timeout)
        self.status = "cloud বন্ধ"
