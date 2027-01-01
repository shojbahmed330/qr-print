# QR Print API v1 — FormPilot integration

Base: `https://qr-print-cloud.onrender.com`
Auth: per-shop API key, server-to-server only (never in a browser
or customer phone): `Authorization: Bearer qrp_live_...`
Admin calls use `X-Admin-Token: <CLOUD_ADMIN_TOKEN>`.
Keys/secrets are shown **once**; only hashes are stored.
AI edit cannot be triggered through this API — approval stays on
the shop desktop panel.

## Create a shop (admin)

```bash
curl -X POST https://qr-print-cloud.onrender.com/api/v1/shops \
  -H "X-Admin-Token: $CLOUD_ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"shop_name":"Rahim Photo Studio"}'
# -> {shop_id, customer_url, pairing_token, api_key}  (tokens once)
# pairing_token goes into the shop desktop app Settings;
# api_key stays on the FormPilot server.
```

## Rotate a shop API key (admin; old key dies immediately)

```bash
curl -X POST https://qr-print-cloud.onrender.com/api/v1/shops/<shop_id>/api-key \
  -H "X-Admin-Token: $CLOUD_ADMIN_TOKEN"
```

## Shop info / settings

```bash
curl https://qr-print-cloud.onrender.com/api/v1/shops/<shop_id> \
  -H "Authorization: Bearer $QRPRINT_API_KEY"

curl -X PUT https://qr-print-cloud.onrender.com/api/v1/shops/<shop_id>/settings \
  -H "Authorization: Bearer $QRPRINT_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"prices_taka":{"8":45},"doc_bw_price_taka":6,
       "doc_colour_price_taka":25,"ai_edit_price_taka":2,
       "webhook_url":"https://formpilot.example/hooks/qrprint"}'
# -> {settings, settings_version, webhook_secret (once, if webhook set)}
# WARNING: send webhook_url ONLY when it changes. Re-sending the
# same URL keeps the existing secret (webhook_secret_unchanged:
# true, no new secret returned); sending a different URL rotates
# the secret and the old one stops working immediately.
```

Prices take effect on the customer page immediately and sync to
the shop desktop app on its next poll. Photo quantities allowed:
4, 8, 12, 16, 20, 24.

## Orders and daily summary

```bash
curl "https://qr-print-cloud.onrender.com/api/v1/shops/<shop_id>/orders?date=2026-12-29&limit=100&offset=0" \
  -H "Authorization: Bearer $QRPRINT_API_KEY"
# -> {orders, total, limit, offset, truncated} — page with
# offset until truncated is false; nothing is silently cut.

curl "https://qr-print-cloud.onrender.com/api/v1/shops/<shop_id>/summary" \
  -H "Authorization: Bearer $QRPRINT_API_KEY"
# -> {date, orders, by_status, income_taka, income_queued_taka,
#     photos, doc_pages, ai_edits, ai_income_taka}
# Dates are Asia/Dhaka. Income counts done orders.
```

Order status flow: `pending -> queued` (accepted by shop PC)
`-> printing -> done | failed | cancelled`.

## One-time print link for a customer

```bash
curl -X POST https://qr-print-cloud.onrender.com/api/v1/shops/<shop_id>/print-link \
  -H "Authorization: Bearer $QRPRINT_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"ttl_minutes":30}'
# -> {print_url, expires_at}  one print order, then dead
```

## Webhook (print done / cancelled / failed)

POST to the shop `webhook_url`, headers
`X-QRPrint-Event: print.done`,
`X-QRPrint-Event-Id: evt_...`,
`X-QRPrint-Timestamp: <unix seconds>` and
`X-QRPrint-Signature: sha256=<HMAC-SHA256(key, raw body)>`
where **key = SHA256(webhook_secret) as a hex string** — NOT
the raw secret. (Only the hash is stored server-side.)
Verify before trusting:

```python
import hashlib, hmac
key = hashlib.sha256(secret.encode()).hexdigest()
expected = "sha256=" + hmac.new(key.encode(), raw_body,
                                hashlib.sha256).hexdigest()
assert hmac.compare_digest(
    expected, request.headers["X-QRPrint-Signature"])
```

Test vector (verify your receiver against this first):

- webhook_secret: `whsec_test_vector_secret`
- raw body: `{"event":"print.done","event_id":"evt_test","shop_id":"shop-test","order":{"order_id":"ord-test","status":"done","price_taka":47},"timestamp":1767225600,"sent_at":"2026-01-01T06:00:00+06:00"}`
- X-QRPrint-Signature: `sha256=cf271e555bf034d8c65f2a791eeb1341b120286753a9569c6b13e4cdd7845766`

Body: `{event, event_id, shop_id, order:{order_id, kind,
status, count, pages, copies, ai_used, price_taka, created_at,
updated_at}, timestamp, sent_at}`. `event_id` and
`timestamp` are inside the signed body. Delivery is through a
durable outbox (survives relay restart), retries with backoff
up to 8 attempts, never follows redirects. Treat `event_id`
as the idempotency key and reject timestamps far from your
clock (replay guard). Exactly one event per order terminal
transition (done/failed/cancelled).

## Limits (honest)

- Render free disk is ephemeral: shops created via API, keys,
  settings and the order ledger live in SQLite on the instance
  and are lost on restart/redeploy. The env-configured main shop
  survives. Before real multi-shop launch, move this store to a
  durable database (or keep accounting in FormPilot via webhooks).
- Rate limit: 300 API calls / 10 min / IP.
- Set `PUBLIC_BASE_URL=https://qr-print-cloud.onrender.com`
  on the relay so customer/print links never trust the
  client-sent Host header.
- Customer print calls accept an `idempotency_key` (one per
  print intent; reuse it on retry, use a fresh key for a
  deliberate second print). Every print response carries
  `order_id`, true `status`, `price_taka` and `message`;
  poll `GET /s/<shop_id>/api/order/<order_id>` for the real
  printing status (queued -> printing -> done/failed).
