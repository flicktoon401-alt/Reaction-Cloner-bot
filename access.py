"""Premium access shared by the main bots and their workers."""
import asyncio
import html
import logging
import time

from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter, TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import InlineKeyboardMarkup

import db
import premium
from config import DEFAULT_SUPPORT_USERNAME
from ui import IKB

log = logging.getLogger(__name__)
ADMINS = set()
issuer_name = None
NOTICE = (
    "💎 <b>Premium access required</b>\n\n"
    "Thank you for using Reaction Bot Pro. Every reaction takes just a moment, "
    "but keeping your bots online around the clock comes with ongoing hosting costs.\n\n"
    "Your one-time payment helps cover those costs and keeps the service running. "
    "We’re grateful for your support.\n\n"
    "<b>Lifetime access</b> covers your Telegram account across the main bot and all worker bots. "
    "Automatic reactions are paused until the worker owner activates Premium.\n\n"
    "For payment assistance, use /paysupport."
)
THANKS = ("💛 <b>Thank you for supporting Reaction Bot Pro!</b>\n\n"
          "Your payment is confirmed. Premium is active across all bots for this account. "
          "Send /start to continue.")
ACTIVE = "💎 Premium is active. Send /start to continue."
_owner_cache = {}


async def initialize(username):
    """Check the schema before starting workers or announcing Premium."""
    global issuer_name
    issuer_name = username
    sb = await db.get_client()
    for table in (premium.TABLE, "premium_notices"):
        await sb.table(table).select("user_id").limit(1).execute()


async def active(uid):
    if uid in ADMINS:
        return True
    sb = await db.get_client()
    result = (await sb.table(premium.TABLE).select("reference").eq("user_id", uid)
              .eq("status", "paid").limit(1).execute())
    return bool(result.data)


async def owner_active(row):
    if not row or not row.get("owner_id"):
        return False
    uid = int(row["owner_id"])
    now = time.monotonic()
    expires, allowed = _owner_cache.get(uid, (0, False))
    if expires <= now:
        allowed = await active(uid)
        _owner_cache[uid] = (now + 30, allowed)
    return allowed


def keyboard(direct=False):
    plans = premium.plans()
    if not plans:
        return None
    if not direct:
        return InlineKeyboardMarkup(inline_keyboard=[[
            IKB(text="💳 Activate Premium", url=f"https://t.me/{issuer_name}?start=premium")
        ]])
    rows = []
    for name, (amount, currency) in plans.items():
        label = "Razorpay UPI QR" if name == "Razorpay" else name
        rows.append([IKB(text=f"{label} · {amount} {currency}", callback_data=f"pay:{name}:{amount}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def prompt(message, *, main=False):
    markup = keyboard(direct=main and message.chat.type == "private")
    text = NOTICE if markup else NOTICE + "\n\nPayments are currently unavailable. Please try again later."
    await message.answer(text, reply_markup=markup)


async def support(message):
    contact = await db.get_setting("support_username", DEFAULT_SUPPORT_USERNAME)
    await message.answer("For payment assistance, contact " + html.escape(contact))


async def status(message, main_dispatcher):
    if await active(message.from_user.id):
        return await message.answer(ACTIVE)
    await prompt(message, main=main_dispatcher)


async def send_order(message, order):
    razor = order["provider"] == "Razorpay"
    button = "Open Razorpay UPI QR" if razor else "Pay with Binance Pay"
    markup = InlineKeyboardMarkup(inline_keyboard=[
        [IKB(text=button, url=order["url"])],
        [IKB(text="Check payment", callback_data="pay:check")],
    ])
    instruction = "Scan this QR with your UPI app." if razor else "Open Binance Pay to complete your payment."
    text = (f"<b>Lifetime Premium · {order['amount']} {order['currency']}</b>\n\n{instruction}\n"
            "This order is valid for 30 minutes from creation. We verify payments automatically. "
            "If you’ve already paid, please wait for confirmation and avoid paying twice.")
    if razor:
        try:
            return await message.answer_photo(order["url"], caption=text, reply_markup=markup)
        except TelegramBadRequest:
            # Telegram may reject an image redirect. Keep the QR accessible by URL.
            text = text.replace(instruction, "Open the QR below and scan it with your UPI app.")
    await message.answer(text, reply_markup=markup)


async def reconcile(order, bot):
    result = await premium.settle(order)
    if result == "paid":
        _owner_cache.pop(order["user_id"], None)
        await bot.send_message(order["user_id"], THANKS)
    return result


async def payment_callback(callback, bot):
    uid = callback.from_user.id
    message = callback.message
    if message.chat.type != "private" or message.chat.id != uid:
        return await callback.answer("Open /premium in a private chat.", show_alert=True)
    if await db.is_banned(uid):
        return await callback.answer("Access suspended.", show_alert=True)
    checking = callback.data == "pay:check"
    if not checking:
        provider, _, shown = callback.data[4:].partition(":")
        plan = premium.plans().get(provider)
        if not plan or shown != plan[0]:
            return await callback.answer("Open /premium to see current payment options.", show_alert=True)
    await callback.answer()
    try:
        order = await premium.current(uid)
        if uid in ADMINS or (order and order["status"] == "paid"):
            return await message.answer(ACTIVE)
        if checking:
            if not order:
                return await message.answer("No pending order. Open /premium to get started.")
            result = await reconcile(order, bot)
            if result == "pending":
                return await message.answer("Payment is pending. We’ll continue checking automatically.")
            if result == "closed":
                return await message.answer("This order has expired. Open /premium for a new order.")
            if result == "unchanged":
                return await message.answer("Your order has been updated. Check /premium for your status.")
            return
        if not order:
            order = await premium.create(uid, bot.id, provider, *plan)
        elif order["provider"] != provider:
            return await message.answer(
                "You already have a pending order. Please wait for it to expire before switching methods.")
        await send_order(message, order)
    except Exception as exc:
        log.warning("Premium checkout unavailable (%s)", type(exc).__name__)
        await message.answer("We couldn’t confirm your order. If you’ve paid, please do not pay again. "
                             "Check /premium or contact /paysupport.")


async def message_gate(handler, message, data):
    # Public commands register the user, show payment help, or check access themselves.
    if data["handler"].flags.get("premium_public"):
        return await handler(message, data)
    if not message.from_user:
        return
    if not await active(message.from_user.id):
        return await prompt(message, main=True)
    return await handler(message, data)


async def callback_gate(handler, callback, data):
    if not callback.message:
        return await callback.answer("Open /premium in a private chat.", show_alert=True)
    main = data.get("main_dispatcher", False)
    if main and (callback.data or "").startswith("pay:"):
        return await payment_callback(callback, data["bot"])
    if not await active(callback.from_user.id):
        await callback.answer()
        return await prompt(callback.message, main=main)
    return await handler(callback, data)


def register(dp, *, main=False):
    dp["main_dispatcher"] = main
    dp.message.register(support, Command("paysupport"), flags={"premium_public": True})
    dp.message.register(status, Command("premium"), flags={"premium_public": True})
    if main:
        dp.message.middleware(message_gate)
    dp.callback_query.outer_middleware(callback_gate)


async def monitor(*clients):
    """Resume pending orders on restart. Reconcile in small batches to bound API traffic."""
    bots = {bot.id: bot for bot in clients}

    async def check(order):
        try:
            await reconcile(order, bots[order["bot_id"]])
        except Exception as exc:
            log.warning("Payment verification failed for %s (%s)", order["reference"], type(exc).__name__)

    while True:
        try:
            rows = await premium.pending_orders(list(bots))
            for start in range(0, len(rows), 5):
                await asyncio.gather(*(check(order) for order in rows[start:start + 5]))
        except Exception as exc:
            log.warning("Payment queue unavailable (%s)", type(exc).__name__)
        await asyncio.sleep(30)


async def notify_existing(*bots):
    """One notice per reachable unpaid account across restarts and main bots."""
    markup = keyboard(direct=True)
    if not markup:
        log.warning("No payment providers configured. Skipping Premium notices.")
        return
    try:
        sb = await db.get_client()
        for uid in await db.get_all_user_ids():
            if uid in ADMINS:
                continue
            try:
                sent = await sb.table("premium_notices").select("user_id").eq("user_id", uid).execute()
                if sent.data or await active(uid):
                    continue
                for bot in bots:
                    try:
                        await asyncio.sleep(0.08)
                        await bot.send_message(uid, NOTICE, reply_markup=markup)
                    except TelegramRetryAfter as exc:
                        await asyncio.sleep(exc.retry_after + 1)
                        await bot.send_message(uid, NOTICE, reply_markup=markup)
                    except (TelegramForbiddenError, TelegramBadRequest):
                        continue
                    await sb.table("premium_notices").upsert({"user_id": uid}).execute()
                    break
            except Exception:
                log.exception("Premium notice failed for %s", uid)
    except Exception:
        log.exception("Premium notices unavailable")
