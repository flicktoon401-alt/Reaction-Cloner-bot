"""Manager and worker dispatch tests without real Telegram requests."""
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from aiogram import Bot
from aiogram.methods import SendInvoice, RefundStarPayment
from aiogram.types import Update
from postgrest import AsyncPostgrestClient

import access
import main
import shop
import worker_manager


REF = "be01ea26-60e9-476c-9924-c8778ea7d4d5"
PAYMENT = dict(currency="XTR", total_amount=71, invoice_payload="shop:" + REF,
               telegram_payment_charge_id="charge", provider_payment_charge_id="")


class ShopTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.bot = Bot("123:test")
        self.worker = Bot("456:test")
        self.addAsyncCleanup(self.bot.session.close)
        self.addAsyncCleanup(self.worker.session.close)
        self.enterContext(patch.object(access, "ADMINS", {99}))
        self.active = self.enterContext(patch("access.active", side_effect=lambda uid: uid == 99))
        self.enterContext(patch("db.is_banned", return_value=False))
        self.enterContext(patch("db.get_setting", return_value="off"))
        self.enterContext(patch("main._cached_is_banned", return_value=False))
        self.enterContext(patch("main._cached_setting", return_value="off"))
        self.enterContext(patch("db.add_user", return_value=False))
        self.enterContext(patch("shop.live_workers", return_value={456: self.worker}))
        self.calls = self.enterContext(patch.object(Bot, "__call__", new_callable=AsyncMock))
        self.offer = dict(id=1, stars=71, days=23, enabled=True)
        self.item = dict(id=8, worker_id=456, buyer_id=77, enabled=True, emoji="🔥", chat_id=-123,
                         worker_bots={"bot_username": "WorkerBot"}, expires_at="2020-02-02T12:00:00Z")
        self.requests = []
        self.responses = dict(shop_count=1501, shop_reserve=True, shop_settle="paid",
                              shop_orders=[{"reference": REF}], shop_reaction="🔥")

        def mock(req):
            table = req.url.path.split("/")[-1]
            data = json.loads(req.content) if req.content else {}
            self.requests.append((table, req.url.params, data))
            if table == "shop_offer":
                self.offer.update(data)
                return httpx.Response(200, json=self.offer if req.method=="GET" else [self.offer])
            if table == "shop_orders" and req.method == "GET":
                return httpx.Response(200, json={"worker_id": 456})
            if table == "shop_passes":
                if req.url.params["buyer_id"] != "eq.77":
                    return httpx.Response(200, json=[])
                self.item.update(data)
                if "worker_id" in req.url.params:
                    return httpx.Response(200, json=self.item)
                return httpx.Response(200, json=[self.item])
            return httpx.Response(200, json=self.responses[table])

        client = await self.enterAsyncContext(httpx.AsyncClient(transport=httpx.MockTransport(mock)))
        self.enterContext(patch("db.get_client", return_value=AsyncPostgrestClient(
            "https://example.invalid/rest/v1", http_client=client)))

    async def send(self, text=None, uid=77, **fields):
        user = dict(id=uid, is_bot=False, first_name="Buyer")
        msg = {"message_id": 1, "date": 1, "from": user, "chat": {"id": uid, "type": "private"}}
        if text and text.startswith("shop:"):
            event = {"callback_query": {"id": "cb", "from": user, "data": text,
                                        "message": msg, "chat_instance": "1"}}
        elif "pre_checkout_query" in fields:
            event = {"pre_checkout_query": {"id": "query", "from": user, **fields["pre_checkout_query"]}}
        else:
            event = {"message": {**msg, "text": text, **fields}}
        self.calls.reset_mock()
        await main.dp.feed_update(self.bot, Update.model_validate({"update_id": 1, **event}))
        return self.calls.await_args.args[0] if self.calls.await_count else None

    async def test_free_start_and_available_only(self):
        msg = await self.send("/start")
        self.assertEqual(msg.reply_markup.inline_keyboard[0][0].callback_data, "shop:home")
        msg = await self.send("shop:home")
        self.assertIn("Available Bots", msg.text)
        self.assertIn("1501", msg.text)
        self.assertNotIn("WorkerBot", msg.text)
        self.assertNotIn("Total", msg.text)
        self.assertEqual(self.requests[-1][2], dict(p_buyer=77, p_live=[456]))
        self.assertEqual((await self.send("/shop")).text, msg.text)

    async def test_admin_guards_and_edits(self):
        self.assertTrue((await self.send("shop:admin")).show_alert)
        self.assertEqual(self.requests, [])
        for key, value in [("days", "60"), ("stars", "125")]:
            await self.send("shop:admin:" + key, 99)
            self.assertIn("whole number", (await self.send("0", 99)).text)
            panel = await self.send(value, 99)
            self.assertEqual(self.offer[key], int(value))
            self.assertIn(value, panel.text)
        await self.send("shop:admin:open:0", 99)
        self.assertIn("paused", (await self.send("shop:buy")).text)

    async def test_buy_and_renew_after_expiry(self):
        inv = await self.send("shop:buy")
        self.assertIsInstance(inv, SendInvoice)
        self.assertEqual(inv.currency, "XTR")
        self.assertEqual(inv.prices[0].amount, 71)
        self.assertIsNone(self.requests[-1][2]["renew_worker"])
        msg = await self.send("/purchases")
        self.assertIn("Renew", msg.reply_markup.inline_keyboard[0][0].text)
        msg = await self.send("shop:view:8")
        self.assertIn("Expired", msg.text)
        self.assertNotIn("Add to Channel", str(msg.reply_markup))
        with patch("shop.verify_admin", return_value=True) as verify:
            renewal = await self.send("shop:renew:8")
        verify.assert_awaited_once_with(self.worker, 77, -123)
        self.assertIsInstance(renewal, SendInvoice)
        self.assertEqual(self.requests[-1][2]["renew_worker"], 456)
        self.assertEqual(self.requests[-1][2]["days"], 23)
        self.assertIn("not found", (await self.send("shop:renew:8", 78)).text)
        with patch("shop.verify_admin", return_value=False):
            self.assertIn("admin rights", (await self.send("shop:renew:8")).text)

    async def test_checkout_then_success_not_premium(self):
        self.assertFalse((await self.send(pre_checkout_query={**PAYMENT, "currency": "USD"})).ok)
        self.assertTrue((await self.send(pre_checkout_query=PAYMENT)).ok)
        self.assertEqual(self.requests[-1][0], "shop_reserve")
        self.assertEqual(self.requests[-1][2]["p_manager"], 123)
        with patch("main._cached_setting", return_value="on"):
            msg = await self.send(successful_payment=PAYMENT)
        self.assertIn("Payment confirmed", self.calls.await_args_list[0].args[0].text)
        self.assertIn("@WorkerBot", msg.text)
        self.assertEqual(self.requests[-3][0], "shop_settle")
        self.assertEqual(self.requests[-3][2], dict(p_ref=REF, p_buyer=77, p_manager=123,
                                                    p_charge="charge", p_stars=71))
        self.active.assert_not_awaited()
        self.responses["shop_settle"] = "refund"
        await self.send(successful_payment=PAYMENT)
        self.assertIsInstance(self.calls.await_args_list[0].args[0], RefundStarPayment)
        self.responses["shop_refund"] = True
        await self.send(refunded_payment=PAYMENT)
        self.assertEqual(self.requests[-1][0], "shop_refund")

    async def test_chat_verified_and_cannot_rebind(self):
        self.item["chat_id"] = None
        share = {"request_id": 8, "chat_id": -111}
        with patch("shop.verify_admin", return_value=False):
            self.assertIn("admins", (await self.send(chat_shared=share)).text)
        self.assertIsNone(self.item["chat_id"])
        with patch("shop.verify_admin", return_value=True):
            await self.send(chat_shared=share)
            self.assertEqual(self.item["chat_id"], -111)
            await self.send(chat_shared={**share,"chat_id":-222})
            self.assertEqual(self.item["chat_id"], -111)

    async def test_worker_checks_each_post_instead_of_owner_premium(self):
        dp = worker_manager._build_dispatcher()
        post = dict(message_id=1, date=1, chat={"type":"channel", "id":-123})
        with patch("worker_manager._get_row_safe", return_value={"shop_id":456, "owner_id":99}), \
             patch("worker_manager._react_to_post") as react, patch("access.owner_active") as owner:
            for key, emoji in [("channel_post", "🔥"), ("edited_channel_post", None)]:
                self.responses["shop_reaction"] = emoji
                await dp.feed_update(self.worker, Update.model_validate({"update_id":1, key:post}))
            react.assert_awaited_once_with(self.worker, -123, 1, ["🔥"])
            owner.assert_not_awaited()
            self.assertEqual(self.requests[-1][2], {"p_worker":456, "p_chat":-123})

    async def test_only_registered_owner_can_enroll(self):
        self.responses["shop_enroll"] = False
        self.assertIn("registered owner", (await self.send("shop:consent:456")).text)
        table, _, payload = self.requests[-1]
        self.assertEqual(table, "shop_enroll")
        self.assertEqual(payload, dict(p_owner=77, p_worker=456, p_admin=False))

    async def test_admin_check_requires_both_members(self):
        worker = AsyncMock(id=456)
        worker.get_chat.return_value = SimpleNamespace(type="channel", available_reactions=None)
        for role, ok in [("creator", True), ("administrator", True), ("member", False)]:
            worker.get_chat_member.side_effect = [SimpleNamespace(status="administrator"), SimpleNamespace(status=role)]
            self.assertEqual(await shop.verify_admin(worker, 77, -100), ok)
