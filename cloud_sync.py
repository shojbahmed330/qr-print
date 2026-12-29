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


class CloudSync:
    def __init__(self, cloud_url: str, shop_id: str, token: str,
                 local_url: str, state_path: Path,
                 poll_seconds: float = 2.0):
        self.cloud = cloud_url.rstrip("/")
        self.shop_id = shop_id
        self.token = token
        self.local = local_url.rstrip("/")
        self.state_path = state_path
        self.poll_seconds = poll_seconds
        self.stop_event = threading.Event()
        self.status = "cloud বন্ধ"
        self.state = self._load_state()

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
        data = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(
            self.cloud + path, data=data, method=method,
            headers={"Authorization": f"Bearer {self.token}",
                     "X-Shop-Id": self.shop_id,
                     "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=30) as resp:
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
            with urllib.request.urlopen(req, timeout=120) as resp:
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
                sheet_jpg: bytes | None = None) -> None:
        payload = {"result": result, "error": error}
        if sheet_jpg:
            payload["sheet_jpg_b64"] = base64.b64encode(
                sheet_jpg).decode()
        self._cloud("POST", f"/api/agent/jobs/{job_id}/result", payload)


    def _cloud_file(self, job_id: str, name: str) -> bytes:
        req = urllib.request.Request(
            f"{self.cloud}/api/agent/jobs/{job_id}/file/{name}",
            headers={"Authorization": f"Bearer {self.token}",
                     "X-Shop-Id": self.shop_id})
        with urllib.request.urlopen(req, timeout=60) as resp:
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
                    "GET", f"/preview/{data['preview_id']}.jpg")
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
                    "POST", "/api/print", {"preview_id": local_preview})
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
                self._result(job_id, error=f"দোকানের computer-এ সমস্যা: {exc}")
            except Exception:
                pass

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
        """FormPilot-set prices -> local shop config (API v1)."""
        try:
            data = self._cloud("GET", "/api/agent/settings")
        except Exception:
            return
        version = data.get("settings_version", -1)
        if version == self.state.get("settings_version"):
            return
        settings = data.get("settings") or {}
        try:
            import shop_config
            cfg = shop_config.load()
            if settings.get("prices_taka"):
                cfg["prices_taka"] = {
                    int(k): v for k, v in
                    settings["prices_taka"].items()}
            for key in ("doc_bw_price_taka",
                        "doc_colour_price_taka",
                        "ai_edit_price_taka"):
                if settings.get(key) is not None:
                    cfg[key] = settings[key]
            shop_config.save(cfg)
        except Exception:
            return
        self.state["settings_version"] = version
        self._save_state()

    def poll_once(self) -> int:
        data = self._cloud("GET", "/api/agent/jobs")
        jobs = data.get("jobs", [])
        for job in jobs:
            self.handle_job(job)
        self.push_ai_statuses()
        self.push_order_statuses()
        self.pull_settings()
        self.status = f"cloud যুক্ত ({self.shop_id})"
        return len(jobs)

    def run(self) -> None:
        while not self.stop_event.is_set():
            try:
                self.poll_once()
            except Exception as exc:  # noqa: BLE001
                self.status = f"cloud সমস্যা: {exc}"
            self.stop_event.wait(self.poll_seconds)

    def start(self) -> threading.Thread:
        t = threading.Thread(target=self.run, daemon=True,
                             name="cloud-sync")
        t.start()
        return t

    def stop(self) -> None:
        self.stop_event.set()
