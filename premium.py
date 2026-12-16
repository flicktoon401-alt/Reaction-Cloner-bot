"""Merchant API clients and persistent lifetime Premium orders."""
import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import time
from decimal import Decimal, InvalidOperation
from urllib.parse import urlparse

import aiohttp

import db

log = logging.getLogger(__name__)
TABLE = "premium_orders"
RAZOR = "https://api.razorpay.com/v1/payments/qr_codes"
BINANCE = "https://bpay.binanceapi.com/binancepay/openapi"
TTL = 30 * 60


def plans():
    options = {}
    for name, keys, setting, default, currency in [
        ("Razorpay", ("RAZORPAY_KEY_ID", "RAZORPAY_KEY_SECRET"), "PREMIUM_INR", "49", "INR"),
        ("Binance Pay", ("BINANCE_PAY_CERT_SN", "BINANCE_PAY_SECRET"), "PREMIUM_USDT", "1", "USDT"),
    ]:
        if all(os.getenv(key) for key in keys):
            try:
                value = Decimal(os.getenv(setting, default))
                if not value.is_finite() or not 0 < value < 10**10 or value != value.quantize(Decimal("0.01")):
                    raise ValueError(setting)
            except (ValueError, InvalidOperation):
                log.error("Invalid %s, disabling %s", setting, name)
                continue
            options[name] = (format(value.quantize(Decimal("0.01")), "f"), currency)
    return options


async def request(method, url, **kwargs):
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as client:
        async with client.request(method, url, allow_redirects=False, **kwargs) as response:
            response.raise_for_status()
            if response.status not in (200, 201):
                raise ValueError("Unexpected payment API response")
            return await response.json()


async def binance(path, payload):
    body = json.dumps(payload, separators=(",", ":"))
    stamp = str(int(time.time() * 1000))
    nonce = secrets.token_hex(16)
    signed = f"{stamp}\n{nonce}\n{body}\n".encode()
    signature = hmac.new(os.environ["BINANCE_PAY_SECRET"].encode(), signed, hashlib.sha512)
    result = await request("POST", BINANCE + path, data=body.encode(), headers={
        "Content-Type": "application/json",
        "BinancePay-Timestamp": stamp,
        "BinancePay-Nonce": nonce,
        "BinancePay-Certificate-SN": os.environ["BINANCE_PAY_CERT_SN"],
        "BinancePay-Signature": signature.hexdigest().upper(),
    })
    if result["status"] != "SUCCESS" or result["code"] != "000000":
        raise ValueError("Binance Pay rejected request")
    return result["data"]


def razor_headers():
    credentials = f"{os.environ['RAZORPAY_KEY_ID']}:{os.environ['RAZORPAY_KEY_SECRET']}"
    return {"Authorization": "Basic " + base64.b64encode(credentials.encode()).decode("ascii")}


async def checkout(order):
    ref = order["reference"]
    if order["provider"] == "Razorpay":
        result = await request("POST", RAZOR, headers=razor_headers(), json={
            "type": "upi_qr", "name": "Reaction Bot Pro", "usage": "single_use",
            "fixed_amount": True, "payment_amount": int(Decimal(order["amount"]) * 100),
            "description": "Reaction Bot Pro lifetime Premium",
            "notes": {"reference": ref}, "close_by": int(time.time()) + TTL,
        })
        return result["id"], result["image_url"]
    if order["provider"] != "Binance Pay":
        raise ValueError("Unknown provider")
    result = await binance("/v3/order", {
        "env": {"terminalType": "WEB"}, "merchantTradeNo": ref,
        "orderAmount": float(order["amount"]), "currency": "USDT",
        "description": "Reaction Bot Pro lifetime Premium",
        "orderExpireTime": int((time.time() + TTL) * 1000),
        "goodsDetails": [{"goodsType": "02", "goodsCategory": "Z000",
                          "referenceGoodsId": ref, "goodsName": "Lifetime Premium"}],
    })
    return result["prepayId"], result["checkoutUrl"]


async def verify_qr(order):
    url = f"{RAZOR}/{order['provider_id']}"
    paise = Decimal(str(order["amount"])) * 100
    qr = await request("GET", url, headers=razor_headers())
    if (order["currency"] != "INR" or qr["id"] != order["provider_id"]
            or qr["notes"]["reference"] != order["reference"] or qr["type"] != "upi_qr"
            or qr["usage"] != "single_use" or not qr["fixed_amount"] or qr["payment_amount"] != paise):
        raise ValueError("Razorpay QR mismatch")
    if qr["payments_count_received"] == 0 and qr["payments_amount_received"] == 0:
        reason = qr.get("close_reason") or qr.get("closed_reason")
        if qr["status"] == "closed" and reason in ("expired", "on_demand"):
            return "closed"
        return "pending"
    if qr["payments_count_received"] != 1 or qr["payments_amount_received"] != paise:
        raise ValueError("Unexpected QR payment total")
    # A closed QR alone can also mean expiry. Require an actual captured INR payment.
    payments = await request("GET", url + "/payments", headers=razor_headers())
    for payment in payments["items"]:
        if (payment["status"] == "captured" and payment["currency"] == "INR"
                and payment["amount"] == paise and payment["amount_refunded"] == 0
                and not payment.get("refund_status")):
            return "paid"
    return "pending"


async def verify(order):
    if order["provider"] == "Razorpay":
        return await verify_qr(order)
    if order["provider"] != "Binance Pay" or order["currency"] != "USDT":
        raise ValueError("Unexpected payment method")
    data = await binance("/v2/order/query", {"merchantTradeNo": order["reference"]})
    if (str(data["prepayId"]) != order["provider_id"] or data["merchantTradeNo"] != order["reference"]
            or data["currency"] != "USDT" or Decimal(str(data["orderAmount"])) != Decimal(str(order["amount"]))):
        raise ValueError("Binance order mismatch")
    if data["status"] == "PAID":
        return "paid"
    if data["status"] in ("CANCELED", "EXPIRED", "ERROR"):
        return "closed"
    return "pending"


async def current(uid):
    sb = await db.get_client()
    result = (await sb.table(TABLE).select("*").eq("user_id", uid)
              .in_("status", ["pending", "paid"]).limit(1).execute())
    return result.data[0] if result.data else None


async def create(uid, bot_id, provider, amount, currency):
    order = dict(reference=secrets.token_hex(16), user_id=uid, bot_id=bot_id,
                 provider=provider, amount=amount, currency=currency, status="pending")
    pid, url = await checkout(order)
    if not pid or urlparse(url).scheme != "https" or not urlparse(url).hostname:
        raise ValueError("Invalid checkout response")
    order.update(provider_id=str(pid), url=url)
    # Publish only after insertion. The partial unique index blocks concurrent
    # checkouts for the same user across main bots and process restarts.
    sb = await db.get_client()
    await sb.table(TABLE).insert(order).execute()
    return order


async def settle(order):
    """Only the process that changes a pending row should send a receipt."""
    status = await verify(order)
    if status == "pending":
        return status
    sb = await db.get_client()
    changed = (await sb.table(TABLE).update({"status": status})
               .eq("reference", order["reference"]).eq("status", "pending").execute()).data
    return status if changed else "unchanged"


async def pending_orders(bot_ids):
    sb = await db.get_client()
    return await db._fetch_all(lambda: sb.table(TABLE).select("*").eq("status", "pending")
                               .in_("bot_id", bot_ids).order("reference"))
