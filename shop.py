"""Private manager shop for renewable, single-channel worker access."""
import asyncio
import html
import logging
import re
from datetime import datetime, timezone
from uuid import UUID

from aiogram import F
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    InlineKeyboardMarkup, KeyboardButton, KeyboardButtonRequestChat,
    LabeledPrice, ReplyKeyboardMarkup, ReplyKeyboardRemove,
)

import access
import db
import worker_manager
from ui import IKB

log = logging.getLogger(__name__)
BUY = "🛒 Buy Reaction Bots"
MINE = "📦 My Purchased Bots"
PREFIX = "shop:"
EMOJI = ("👍", "❤️", "🔥", "🎉", "👏")
PAGE = 8


class EditOffer(StatesGroup):
    value = State()


def button(label, action):
    return IKB(text=label, callback_data=PREFIX + action)


def keyboard(*rows):
    return InlineKeyboardMarkup(inline_keyboard=list(rows))


def free_menu():
    return keyboard([button(BUY, "home")], [button(MINE, "mine:0")],
                    [button("💎 Get Premium", "premium"), button("🛠 Payment Support", "support")])


def live_workers():
    return {info["bot"].id: info["bot"] for token, info in worker_manager.running_workers.items()
            if info.get("bot") and worker_manager.is_live(token)}


async def rpc(name, **params):
    sb = await db.get_client()
    return (await sb.rpc("shop_" + name, params).execute()).data


async def offer():
    sb = await db.get_client()
    return (await sb.table("shop_offer").select("*").eq("id", 1).single().execute()).data


async def my_pass(uid, pass_id):
    sb = await db.get_client()
    rows = (await sb.table("shop_passes").select("*,worker_bots(bot_username)")
            .eq("id", pass_id).eq("buyer_id", uid).execute()).data
    return rows[0] if rows else None


def expiry(item):
    return datetime.fromisoformat(item["expires_at"].replace("Z", "+00:00")).astimezone(timezone.utc)


def bot_name(item):
    return html.escape(item["worker_bots"]["bot_username"])


async def home(message, uid):
    count = await rpc("count", p_buyer=uid, p_live=list(live_workers()))
    await message.answer(f"<b>🛒 Buy Reaction Bots</b>\n\n🟢 Available Bots — <b>{count}</b>",
                         reply_markup=keyboard([button("🛒 Buy Bot", "buy")],
                                               [button(MINE, "mine:0")]))


async def purchases(message, uid, page):
    sb = await db.get_client()
    items = (await sb.table("shop_passes").select("*,worker_bots(bot_username)")
             .eq("buyer_id", uid).order("id", desc=True).range(page*PAGE, page*PAGE+PAGE).execute()).data
    rows = []
    for item in items[:PAGE]:
        status = "Expired · Renew" if expiry(item) <= datetime.now(timezone.utc) else "Manage"
        rows.append([button(f"@{bot_name(item)} · {status}", f"view:{item['id']}")])
    rows += pager("mine", page, len(items) > PAGE)
    rows.append([button(BUY, "home")])
    text = "<b>📦 My Purchased Bots</b>" if items else "No purchases on this page."
    await message.answer(text, reply_markup=keyboard(*rows))


def pager(action, page, more):
    row = []
    if page:
        row.append(button("‹ Previous", f"{action}:{page-1}"))
    if more:
        row.append(button("Next ›", f"{action}:{page+1}"))
    return [row] if row else []


async def detail(message, item):
    pid = item["id"]
    end = expiry(item)
    expired = end <= datetime.now(timezone.utc)
    status = "Expired" if expired else ("Active" if item["enabled"] else "Paused")
    text = (f"🤖 <b>@{bot_name(item)}</b> · {status}\n"
            f"Valid until <b>{end:%d %b %Y, %H:%M UTC}</b>\n"
            f"Channel · <code>{item['chat_id'] or 'Not linked'}</code>\nReaction · {item['emoji']}")
    rows = []
    if not item["chat_id"]:
        text += ("\n\nAdd this bot as a channel admin with minimal rights, then select the channel. "
                 "You can also add it by username. Linking is permanent.")
        rows += [[IKB(text="📢 Add to Channel", url=f"https://t.me/{bot_name(item)}?startchannel&admin=manage_chat")],
                 [button("✅ Select & Verify Channel", f"link:{pid}")]]
    if expired:
        text += "\n\nReactions are paused. Renew to keep the same bot and channel."
    else:
        rows += [[button(e, f"emoji:{pid}:{i}") for i, e in enumerate(EMOJI)],
                 [button("Pause" if item["enabled"] else "Resume", f"enable:{pid}:{int(not item['enabled'])}")]]
    rows += [[button("🔄 Renew this bot", f"renew:{pid}")], [button(MINE, "mine:0")]]
    await message.answer(text, reply_markup=keyboard(*rows))


async def verify_admin(worker, uid, chat_id):
    if not worker:
        return False
    try:
        bot_member = await worker.get_chat_member(chat_id, worker.id)
        buyer = await worker.get_chat_member(chat_id, uid)
        chat = await worker.get_chat(chat_id)
        return (chat.type == "channel" and bot_member.status == "administrator"
                and buyer.status in ("creator", "administrator") and chat.available_reactions != [])
    except TelegramAPIError:
        return False


async def link_channel(message):
    shared, uid = message.chat_shared, message.from_user.id
    item = await my_pass(uid, shared.request_id)
    if not item or item["chat_id"] is not None:
        return await message.answer("This link request is no longer available. Use /purchases.")
    worker = live_workers().get(item["worker_id"])
    if not await verify_admin(worker, uid, shared.chat_id):
        return await message.answer("Check that you and the assigned bot are channel admins, enable "
                                    "reactions and try again. Use /purchases to return.")
    sb = await db.get_client()
    try:
        linked = (await sb.table("shop_passes").update({"chat_id": shared.chat_id})
                  .eq("id", item["id"]).eq("buyer_id", uid).is_("chat_id", "null").execute()).data
    except Exception as exc:
        log.warning("Shop link failed (%s)", type(exc).__name__)
        linked = []
    if not linked:
        return await message.answer("Could not link. Check that this channel has no other shop bot. /purchases")
    await message.answer("✅ Channel verified. Renewals will keep this link.", reply_markup=ReplyKeyboardRemove())
    await detail(message, await my_pass(uid, item["id"]))


async def invoice(message, uid, item=None):
    config = await offer()
    if not config["enabled"]:
        return await message.answer("The shop is paused. Please try again later or use /paysupport.")
    workers = live_workers()
    worker_id = item["worker_id"] if item else None
    if item:
        if worker_id not in workers:
            return await message.answer("Your bot is offline. Contact /paysupport before renewing.")
        if item["chat_id"] and not await verify_admin(workers[worker_id], uid, item["chat_id"]):
            return await message.answer("Check your channel and the bot’s admin rights before renewing.")
    elif not await rpc("count", p_buyer=uid, p_live=list(workers)):
        return await message.answer("No bots are available right now. Try again later.")
    stars, days = config["stars"], config["days"]
    sb = await db.get_client()
    order = (await sb.table("shop_orders").insert({
        "manager_id": message.bot.id, "buyer_id": uid, "renew_worker": worker_id,
        "stars": stars, "days": days,
    }).execute()).data[0]
    title = f"Renew @{bot_name(item)}" if item else "Channel bot access"
    description = ("Keep your bot and channel. Time starts at payment or current expiry, whichever is later."
                   if item else "One automated bot per channel. A third-party owner may control this bot. "
                   "Grant minimal rights. Time starts at payment.")
    await message.answer_invoice(
        title=title, description=f"{days} days · {description} Invoice valid for 15 min. No auto-billing. /paysupport",
        payload=PREFIX + order["reference"], currency="XTR", provider_token="",
        prices=[LabeledPrice(label=f"{days} days", amount=stars)], start_parameter="shop",
    )


def reference(payment):
    if payment.currency != "XTR" or not payment.invoice_payload.startswith(PREFIX):
        return None
    try:
        return str(UUID(payment.invoice_payload[len(PREFIX):]))
    except ValueError:
        return None


async def pre_checkout(query, bot):
    async def reserve():
        ref = reference(query)
        if not ref or await db.get_setting("maintenance_mode", "off") == "on":
            return False
        return await rpc("reserve", p_ref=ref, p_buyer=query.from_user.id, p_manager=bot.id,
                         p_stars=query.total_amount, p_query=query.id, p_live=list(live_workers()))

    try:
        ok = await asyncio.wait_for(reserve(), timeout=8)
    except Exception as exc:
        log.warning("Shop checkout rejected (%s)", type(exc).__name__)
        ok = False
    if ok is True:
        return await query.answer(ok=True)
    await query.answer(ok=False, error_message="Offer changed, unavailable or already processing. "
                       "Open /shop or /purchases for a fresh invoice.")


async def payment(message, bot):
    # Never grant on pre_checkout_query. A paid update may arrive during maintenance.
    paid = message.successful_payment or message.refunded_payment
    ref = reference(paid)
    if not ref:
        return
    uid = message.chat.id
    args = dict(p_buyer=uid, p_manager=bot.id, p_charge=paid.telegram_payment_charge_id)
    for attempt in range(3):
        try:
            if message.refunded_payment:
                return await rpc("refund", **args)
            result = await rpc("settle", p_ref=ref, p_stars=paid.total_amount, **args)
            break
        except Exception as exc:
            log.warning("Shop payment %s pending verification (%s)", ref, type(exc).__name__)
            await asyncio.sleep(1 + attempt)
    else:
        return await message.answer(f"Payment needs review. Do not pay again. /paysupport · <code>{ref}</code>")
    if result == "refund":
        try:
            await bot.refund_star_payment(user_id=uid, telegram_payment_charge_id=paid.telegram_payment_charge_id)
        except TelegramAPIError:
            return await message.answer(f"Refund needs review. Contact /paysupport · <code>{ref}</code>")
        return await message.answer("This invoice could not be applied. Your Stars were refunded.")
    if result in ("paid", "duplicate"):
        await message.answer("✅ Payment confirmed. Manage your bot in /purchases.",
                             reply_markup=keyboard([button(MINE, "mine:0")]))
        if result == "paid":
            try:
                sb = await db.get_client()
                order = (await sb.table("shop_orders").select("worker_id")
                         .eq("reference", ref).eq("buyer_id", uid).single().execute()).data
                item = (await sb.table("shop_passes").select("*,worker_bots(bot_username)")
                        .eq("worker_id", order["worker_id"]).eq("buyer_id", uid).single().execute()).data
                await detail(message, item)
            except Exception as exc:
                log.warning("Shop receipt detail unavailable (%s)", type(exc).__name__)
        return
    await message.answer(f"Check /purchases before retrying. /paysupport · <code>{ref}</code>")


async def dashboard(message):
    config = await offer()
    status = "Open" if config["enabled"] else "Paused"
    await message.answer(f"<b>🛒 Bot Shop · {status}</b>\n\n"
                         f"Price · {config['stars']} Stars\nValidity · {config['days']} days\n\n"
                         "New purchases and renewals use this offer. Existing expiry dates stay unchanged. "
                         "To offer a dedicated bot, use /sharebot @username from its registered account.",
                         reply_markup=keyboard([button("⭐ Edit price", "admin:stars"),
                                                button("📅 Edit validity", "admin:days")],
                                               [button("Pause shop" if config["enabled"] else "Open shop",
                                                       f"admin:open:{int(not config['enabled'])}")],
                                               [button("🤖 Review shared bots", "admin:list:0")],
                                               [IKB(text="🔙 Admin Home", callback_data="adm:home")]))


async def edit_offer(message, state):
    if message.from_user.id not in access.ADMINS:
        return
    key = (await state.get_data()).get("shop_field")
    if key not in ("stars", "days"):
        return
    limit = 10000 if key == "stars" else 3650
    value = message.text.strip()
    if not re.fullmatch(r"[0-9]{1,5}", value) or not 1 <= int(value) <= limit:
        return await message.answer(f"Send a whole number from 1 to {limit}, or use /start to cancel.")
    sb = await db.get_client()
    await sb.table("shop_offer").update({key: int(value)}).eq("id", 1).execute()
    await state.clear()
    await dashboard(message)


async def admin(message, parts, state):
    await state.clear()
    sb = await db.get_client()
    if len(parts) == 1:
        return await dashboard(message)
    action = parts[1]
    if action in ("stars", "days"):
        await state.set_state(EditOffer.value)
        await state.update_data(shop_field=action)
        prompt = "price in Telegram Stars (1–10000)" if action == "stars" else "validity in days (1–3650)"
        return await message.answer(f"Send the new {prompt}. Use /start to cancel.")
    if action == "open" and parts[2] in ("0", "1"):
        await sb.table("shop_offer").update({"enabled": parts[2] == "1"}).eq("id", 1).execute()
        return await dashboard(message)
    if action == "approve":
        await sb.table("worker_bots").update({"shop_approved": True}).eq("shop_id", int(parts[2])).not_.is_(
            "shop_consent_at", "null").execute()
        return await message.answer("Review saved.", reply_markup=keyboard([button("Shop settings", "admin")]))
    if action == "list":
        page = int(parts[2])
        items = (await sb.table("worker_bots").select("shop_id,bot_username,shop_approved")
                 .not_.is_("shop_consent_at", "null").order("shop_approved").order("shop_id")
                 .range(page*PAGE, page*PAGE+PAGE).execute()).data
        rows = []
        for item in items[:PAGE]:
            approved = item["shop_approved"]
            rows.append([button(("✅ " if approved else "Approve ") + "@" + item["bot_username"],
                                "admin" if approved else f"admin:approve:{item['shop_id']}")])
        rows += pager("admin:list", page, len(items) > PAGE)
        await message.answer("Only owner-confirmed bots appear here. Approve trusted workers only.",
                             reply_markup=keyboard(*rows, [button("Back", "admin")]))


async def share(message, command):
    """Enrollment is always initiated by the account that registered the token."""
    name = (command.args or "").strip().lstrip("@")
    if not re.fullmatch(r"[a-zA-Z0-9_]{5,32}", name):
        return await message.answer("Send /sharebot @username for a dedicated worker you own.")
    sb = await db.get_client()
    rows = (await sb.table("worker_bots").select("token,bot_username,shop_id")
            .eq("owner_id", message.from_user.id).ilike("bot_username", name).execute()).data
    row = next((r for r in rows if r["bot_username"].lower() == name.lower()
                and worker_manager.is_live(r["token"])), None)
    if not row:
        return await message.answer("No running worker with this username belongs to your account.")
    wid = worker_manager.running_workers[row["token"]]["bot"].id
    if row["shop_id"]:
        return await message.answer("This worker is already dedicated to the shop.",
                                    reply_markup=keyboard([button("Withdraw if unassigned", f"withdraw:{wid}")]))
    await message.answer(
        f"<b>Dedicate @{name} to paid sharing?</b>\n\n"
        "The shop admin collects payments. You receive no payout. An approved buyer can use this worker "
        "in one channel and renew after expiry. This replaces personal use. Once assigned it stays reserved "
        "for that buyer. Only confirm for a spare bot you own and are authorized to share.",
        reply_markup=keyboard([button("I agree to paid sharing", f"consent:{wid}")],
                              [button("Cancel", "home")]))


async def enrollment(message, uid, action, wid):
    worker = live_workers().get(wid)
    if not worker:
        return await message.answer("Worker unavailable.")
    if action == "withdraw":
        removed = await rpc("withdraw", p_worker=wid, p_owner=uid)
        if not removed:
            return await message.answer("Cannot withdraw an assigned, reserved or unowned worker.")
    else:
        saved = await rpc("enroll", p_owner=uid, p_worker=wid, p_admin=uid in access.ADMINS)
        if not saved:
            return await message.answer("Only the registered owner can dedicate an unused worker. "
                                        "Check for existing chats and duplicate registrations.")
    worker_manager.invalidate_worker(worker.token)
    await message.answer("Worker withdrawn." if action == "withdraw" else
                         "Paid sharing confirmed. Only approved bots can be assigned.")


async def command_menu(message, state):
    await state.clear()
    if message.text.startswith("/purchases") or message.text == MINE:
        return await purchases(message, message.from_user.id, 0)
    await home(message, message.from_user.id)


async def callback_handler(callback, state):
    uid = callback.from_user.id
    message = callback.message
    parts = callback.data[len(PREFIX):].split(":")
    action = parts[0]
    if action == "admin" and uid not in access.ADMINS:
        return await callback.answer("Admin only.", show_alert=True)
    await callback.answer()
    try:
        if action == "admin":
            return await admin(message, parts, state)
        if action in ("consent", "withdraw"):
            return await enrollment(message, uid, action, int(parts[1]))
        if action == "premium":
            return await access.prompt(message, main=True)
        if action == "support":
            return await access.support(message)
        if action == "home":
            return await home(message, uid)
        if action == "mine":
            return await purchases(message, uid, int(parts[1]))
        if action == "buy":
            return await invoice(message, uid)
        item = await my_pass(uid, int(parts[1]))
        if not item:
            return await message.answer("Purchase not found. Use /purchases.")
        if action == "renew":
            return await invoice(message, uid, item)
        if action == "link" and not item["chat_id"]:
            pick = KeyboardButtonRequestChat(request_id=item["id"], chat_is_channel=True)
            return await message.answer(
                "Select the channel where the assigned bot is already an admin. This link cannot be changed.",
                reply_markup=ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text="Select Channel", request_chat=pick)]],
                                                 resize_keyboard=True, one_time_keyboard=True))
        if action in ("emoji", "enable"):
            changes = {"emoji": EMOJI[int(parts[2])]} if action == "emoji" else {"enabled": parts[2] == "1"}
            sb = await db.get_client()
            await sb.table("shop_passes").update(changes).eq("id", item["id"]).eq("buyer_id", uid).execute()
            item.update(changes)
        await detail(message, item)
    except Exception as exc:
        log.warning("Shop action failed (%s)", type(exc).__name__)
        await message.answer("Shop unavailable. Check /purchases before retrying or contact /paysupport.")


def register(dp):
    private = F.chat.type == "private"
    public = {"premium_public": True}
    dp.pre_checkout_query.register(pre_checkout, F.invoice_payload.startswith(PREFIX))
    dp.message.register(payment, private, F.successful_payment | F.refunded_payment, flags=public)
    dp.message.register(link_channel, private, F.chat_shared, flags=public)
    dp.message.register(command_menu, private, Command("shop", "purchases"), flags=public)
    dp.message.register(command_menu, private, F.text.in_({BUY, MINE}), flags=public)
    dp.message.register(share, private, Command("sharebot"), flags=public)
    dp.message.register(edit_offer, private, EditOffer.value, F.text, ~F.text.startswith("/"))
    dp.callback_query.register(callback_handler, F.data.startswith(PREFIX))
