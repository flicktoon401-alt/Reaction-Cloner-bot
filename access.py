"""Premium access shared by the main bots and their workers."""
import asyncio
import html
import logging
import time
from datetime import datetime, timedelta, timezone

from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter, TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import BufferedInputFile, InlineKeyboardMarkup, InputMediaPhoto

import db
import premium
import supporters
import upi_qr
from config import DEFAULT_SUPPORT_USERNAME
from ui import IKB

log = logging.getLogger(__name__)
ADMINS = set()
issuer_name = None
DEFAULT_NOTICE = (
    "Thank you for using Reaction Bot Pro. Every reaction takes just a moment, "
    "but keeping your bots online around the clock comes with ongoing hosting costs.\n\n"
    "Your payment helps cover those costs and keeps the service running. "
    "We’re grateful for your support."
)
DEFAULT_THANKS = "💛 Thank you for supporting Reaction Bot Pro!"
_owner_cache = {}
NEW_USER_ACCESS = timedelta(days=3)
_new_users_from = None
START_HINT = "<i>Send /start to open the bot.</i>"
DEFAULT_BUTTON = "Get Access"
GENERATING = "<i>Generating QR…</i>"
# Inline keyboard labels have no parse mode. Only style the visible letters.
_ITALIC = str.maketrans(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz",
    "𝐴𝐵𝐶𝐷𝐸𝐹𝐺𝐻𝐼𝐽𝐾𝐿𝑀𝑁𝑂𝑃𝑄𝑅𝑆𝑇𝑈𝑉𝑊𝑋𝑌𝑍𝑎𝑏𝑐𝑑𝑒𝑓𝑔ℎ𝑖𝑗𝑘𝑙𝑚𝑛𝑜𝑝𝑞𝑟𝑠𝑡𝑢𝑣𝑤𝑥𝑦𝑧",
)


def button_text(config):
    return (config.get("button") or DEFAULT_BUTTON).translate(_ITALIC)


def notice(config):
    body = html.escape(config["notice"] or DEFAULT_NOTICE)
    duration = premium.term_label(config["term"])
    prices = " or ".join(f"{amount} {currency}" for amount, currency in premium.plans(config).values())
    offer = f"{duration} · {prices}" if prices else duration
    return (
        f"💎 <b><i>Premium access required</i></b>\n\n<i>{body}</i>\n\n"
        f"<b><i>{offer}</i></b>\n"
        "<i>One payment covers your Telegram account across the main bot and all worker bots. "
        "Automatic reactions are paused until the worker owner activates Premium.</i>\n\n"
        "<i>Check your status with /premium or get help with /paysupport.</i>"
    )


def active_text(order):
    if order.get("expires_at"):
        end = datetime.fromisoformat(order["expires_at"].replace("Z", "+00:00")).astimezone(timezone.utc)
        return f"💎 <i>Premium is active until <b>{end:%d %b %Y, %H:%M UTC}</b>. Send /start to continue.</i>"
    return "💎 <i>Lifetime Premium is active. Send /start to continue.</i>"


def receipt(config, order):
    thanks = html.escape(config["thanks"] or DEFAULT_THANKS)
    return f"<b><i>{thanks}</i></b>\n\n<i>Your payment is confirmed.</i>\n{active_text(order)}"


async def initialize(username):
    """Check the schema before starting workers or announcing Premium."""
    global issuer_name, _new_users_from
    issuer_name = username
    sb = await db.get_client()
    await premium.check_schema(sb)
    await sb.table("premium_notices").select("user_id").limit(1).execute()
    # Existing accounts keep their original checkout, even if they joined yesterday.
    rollout = await db.get_or_create_setting("new_user_access_from", datetime.now(timezone.utc).isoformat())
    _new_users_from = datetime.fromisoformat(rollout)


async def new_user_until(uid, *, user=None, worker_id=None):
    """Only an actual user interaction can register an account, never a worker post."""
    if uid in ADMINS or _new_users_from is None:
        return None
    profile = await db.get_user(uid)
    if not profile and user and not user.is_bot:
        # A worker, a command or a button can be the first contact before manager /start.
        created = await db.add_user(uid, username=user.username, first_name=user.first_name)
        if created and worker_id:
            # Telegram may only allow the worker they started to message them.
            await db.set_setting(f"first_worker_{uid}", str(worker_id))
        profile = await db.get_user(uid)
    if not profile or profile.get("is_banned") or not isinstance(profile.get("joined_at"), str):
        return None
    try:
        joined = datetime.fromisoformat(profile["joined_at"].replace("Z", "+00:00"))
    except ValueError:
        return None
    now = datetime.now(timezone.utc)
    if joined.tzinfo and _new_users_from <= joined <= now and now - joined < NEW_USER_ACCESS:
        return joined + NEW_USER_ACCESS
    return None


async def active(uid, *, owner=False, user=None, worker_id=None):
    if uid in ADMINS:
        return True
    order = await premium.current(uid)
    paid = bool(order and order["status"] == "paid")
    end = None if paid else await new_user_until(uid, user=user, worker_id=worker_id)
    allowed = paid or end is not None
    if owner:
        ttl = 30
        if paid and order.get("expires_at"):
            end = datetime.fromisoformat(order["expires_at"].replace("Z", "+00:00"))
        if end:
            ttl = min(ttl, (end - datetime.now(timezone.utc)).total_seconds())
        _owner_cache[uid] = (time.monotonic() + ttl, allowed)
    return allowed


async def owner_active(row):
    if not row or not row.get("owner_id"):
        return False
    uid = int(row["owner_id"])
    expires, allowed = _owner_cache.get(uid, (0, False))
    if expires <= time.monotonic():
        return await active(uid, owner=True)
    return allowed


def payment_options(config):
    rows = []
    for name, (amount, currency) in premium.plans(config).items():
        label = "UPI QR" if name == "Razorpay" else name
        rows.append([IKB(text=f"{label} · {amount} {currency}".translate(_ITALIC),
                         callback_data=f"pay:{name}:{amount}:{config['term']}")])
    return rows


def keyboard(config, direct=False):
    options = payment_options(config)
    if not options:
        return None
    if direct:
        action = options[0][0].callback_data if len(options) == 1 else "pay:methods"
        button = IKB(text=button_text(config), callback_data=action, style="success")
    else:
        button = IKB(text=button_text(config), url=f"https://t.me/{issuer_name}?start=premium", style="success")
    return InlineKeyboardMarkup(inline_keyboard=[[button]])


async def prompt(message, *, main=False):
    config = await premium.settings()
    markup = keyboard(config, direct=main and message.chat.type == "private")
    text = notice(config)
    if not markup:
        text += "\n\n<i>Payments are currently unavailable. Please try again later.</i>"
    await message.answer(text, reply_markup=markup)


async def support(message, main_dispatcher):
    if await new_user_until(message.from_user.id, user=message.from_user,
                            worker_id=None if main_dispatcher else message.bot.id):
        return await message.answer(START_HINT)
    contact = await db.get_setting("support_username", DEFAULT_SUPPORT_USERNAME)
    await message.answer(f"<i>For payment assistance, contact {html.escape(contact)}</i>")


async def status(message, main_dispatcher):
    if message.from_user.id in ADMINS:
        return await message.answer("Admin access is active. Send /admin to manage Premium.")
    if await new_user_until(message.from_user.id, user=message.from_user,
                            worker_id=None if main_dispatcher else message.bot.id):
        return await message.answer(START_HINT)
    order = await premium.current(message.from_user.id)
    if order and order["status"] == "paid":
        return await message.answer(active_text(order))
    if order and main_dispatcher and message.chat.type == "private":
        return await send_order(message, order, await premium.settings())
    await prompt(message, main=main_dispatcher)


async def send_order(message, order, config, progress=None):
    razor = order["provider"] == "Razorpay"
    rows = [[IKB(text="Check payment".translate(_ITALIC), callback_data="pay:check")]]
    if not razor:
        rows.insert(0, [IKB(text=button_text(config), url=order["url"], style="success")])
    markup = InlineKeyboardMarkup(inline_keyboard=rows)
    instruction = "Scan this QR with your UPI app." if razor else "Open Binance Pay to complete your payment."
    duration = premium.term_label(order.get("access_term", "lifetime"))
    text = (f"<b><i>Premium · {duration} · {order['amount']} {order['currency']}</i></b>\n\n<i>{instruction}\n"
            "This order is valid for 30 minutes from creation. We verify payments automatically. "
            "If you’ve already paid, please wait for confirmation and avoid paying twice.</i>")
    if not razor:
        return await message.answer(text, reply_markup=markup)

    if progress is None:
        progress = await message.answer(GENERATING)
    try:
        image = await upi_qr.render(order)
        media = InputMediaPhoto(media=BufferedInputFile(image, filename="upi.png"),
                                caption=text, parse_mode="HTML")
        await progress.edit_media(media=media, reply_markup=markup)
    except Exception as exc:
        log.warning("UPI QR display failed for %s (%s)", order["reference"], type(exc).__name__)
        await progress.edit_text(
            "<i>We couldn’t display your QR. Use /premium to retry the same order or /paysupport for help. "
            "If you’ve already paid, check your payment below.</i>", reply_markup=markup)


async def _send_receipt(bot, order):
    config = await premium.settings()
    await bot.send_message(order["user_id"], receipt(config, order))


async def reconcile(order, bot):
    status = await premium.settle(order)
    if status == "paid":
        _owner_cache.pop(order["user_id"], None)
        # Only the successful pending → paid transition sends notifications.
        # A blocked chat must not prevent delivery to the other recipients.
        results = await asyncio.gather(_send_receipt(bot, order), supporters.notify(bot, order, ADMINS),
                                       return_exceptions=True)
        for recipient, result in zip(("buyer", "admins"), results):
            if isinstance(result, Exception):
                log.warning("Premium notification failed for %s (%s)", recipient, type(result).__name__)
    return status


async def payment_callback(callback, bot):
    uid = callback.from_user.id
    message = callback.message
    if message.chat.type != "private" or message.chat.id != uid:
        return await callback.answer("Send /start in a private chat.", show_alert=True)
    if await db.is_banned(uid):
        return await callback.answer("Access suspended.", show_alert=True)
    if await new_user_until(uid, user=callback.from_user):
        return await callback.answer()
    checking = callback.data == "pay:check"
    choosing = callback.data == "pay:methods"
    if not checking:
        config = await premium.settings()
    if not checking and not choosing:
        provider, _, quote = callback.data[4:].partition(":")
        shown, _, term = quote.partition(":")
        plan = premium.plans(config).get(provider)
        # Buttons sent before terms were added always advertised lifetime access.
        if not plan or shown != plan[0] or (term or "lifetime") != config["term"]:
            return await callback.answer("Open /premium to see current payment options.", show_alert=True)
    await callback.answer()
    progress = None
    try:
        order = await premium.current(uid)
        if uid in ADMINS:
            return await message.answer("Admin access is active.")
        if order and order["status"] == "paid":
            return await message.answer(active_text(order))
        if checking:
            if not order:
                return await message.answer("<i>No pending order. Open /premium to get started.</i>")
            result = await reconcile(order, bot)
            if result == "pending":
                return await message.answer("<i>Payment is pending. We’ll continue checking automatically.</i>")
            if result == "closed":
                return await message.answer("<i>This order has expired. Open /premium for a new order.</i>")
            if result == "unchanged":
                return await message.answer("<i>Your order has been updated. Check /premium for your status.</i>")
            return
        if choosing:
            if order:
                return await send_order(message, order, config)
            options = payment_options(config)
            if not options:
                return await message.answer("<i>Payments are currently unavailable. Try /premium later.</i>")
            duration = premium.term_label(config["term"])
            return await message.answer(
                f"<i>Choose a payment method for <b>{duration}</b> access.</i>",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=options))
        if not order:
            if provider == "Razorpay":
                progress = await message.answer(GENERATING)
            # /premium can be used without /start. Save the payer’s Telegram profile too.
            try:
                await db.add_user(uid, username=callback.from_user.username, first_name=callback.from_user.first_name)
            except Exception as exc:
                log.warning("Payer profile update failed (%s)", type(exc).__name__)
            order = await premium.create(uid, bot.id, provider, *plan, config["term"])
        elif (order["provider"] != provider or order.get("access_term", "lifetime") != config["term"]
              or premium.price(str(order["amount"])) != plan[0]):
            return await message.answer(
                "<i>Your pending order keeps its original price and duration. Open /premium to view it "
                "or wait for it to expire before choosing a new one.</i>")
        await send_order(message, order, config, progress)
    except Exception as exc:
        log.warning("Premium checkout unavailable (%s)", type(exc).__name__)
        send = progress.edit_text if progress is not None else message.answer
        await send("<i>We couldn’t confirm your order. If you’ve paid, please do not pay again. "
                   "Check /premium or contact /paysupport.</i>")


async def message_gate(handler, message, data):
    # Public commands register the user, show payment help, or check access themselves.
    if data["handler"].flags.get("premium_public"):
        return await handler(message, data)
    if not message.from_user:
        return
    if not await active(message.from_user.id, user=message.from_user):
        return await prompt(message, main=True)
    return await handler(message, data)


async def callback_gate(handler, callback, data):
    if not callback.message:
        return await callback.answer("Send /start in a private chat.", show_alert=True)
    main = data.get("main_dispatcher", False)
    if main and (callback.data or "").startswith("pay:"):
        return await payment_callback(callback, data["bot"])
    if not await active(callback.from_user.id, user=callback.from_user,
                        worker_id=None if main else data["bot"].id):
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


async def notice_loop(*bots, worker_lookup=None):
    """Catch up on startup, then only scan registrations crossing the 72-hour mark."""
    after = None
    while True:
        through = datetime.now(timezone.utc) - NEW_USER_ACCESS
        try:
            due = None
            if after is not None:
                due = (await db.get_all_user_ids(joined_after=after, joined_through=through)
                       if through > after else [])
            if due is None or due:
                if not await notify_existing(*bots, user_ids=due, worker_lookup=worker_lookup):
                    # Keep the same time range while the admin has paused checkout.
                    await asyncio.sleep(300)
                    continue
            # Accounts already present at rollout were handled by the startup scan.
            after = max(through, _new_users_from) if _new_users_from else through
        except Exception:
            log.exception("Premium notices unavailable")
        await asyncio.sleep(60)


async def _try_notice(bot, uid, text, markup):
    await asyncio.sleep(0.08)
    try:
        try:
            await bot.send_message(uid, text, reply_markup=markup)
        except TelegramRetryAfter as exc:
            await asyncio.sleep(exc.retry_after + 1)
            await bot.send_message(uid, text, reply_markup=markup)
    except (TelegramForbiddenError, TelegramBadRequest):
        return False
    return True


async def notify_existing(*bots, user_ids=None, worker_lookup=None):
    """Send once per reachable account. Return False when checkout is paused."""
    config = await premium.settings()
    text = notice(config)
    markup = keyboard(config, direct=True)
    if not markup:
        log.warning("No payment providers configured. Skipping Premium notices.")
        return False
    sb = await db.get_client()
    if user_ids is None:
        user_ids = await db.get_all_user_ids()
    for uid in user_ids:
        if uid in ADMINS:
            continue
        try:
            sent = await sb.table("premium_notices").select("user_id").eq("user_id", uid).execute()
            if sent.data or await active(uid):
                continue
            for bot in bots:
                if await _try_notice(bot, uid, text, markup):
                    break
            else:
                worker_id = await db.get_setting(f"first_worker_{uid}") if worker_lookup else None
                worker = worker_lookup(int(worker_id)) if worker_id else None
                if not worker or not await _try_notice(worker, uid, text, keyboard(config)):
                    continue
            await sb.table("premium_notices").upsert({"user_id": uid}).execute()
        except Exception:
            log.exception("Premium notice failed for %s", uid)
    return True
