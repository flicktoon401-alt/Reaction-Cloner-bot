import asyncio
import json
import unittest
import unicodedata
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
from aiogram import Bot
from aiogram.exceptions import TelegramForbiddenError
from aiogram.types import Update
from aiogram.methods import AnswerCallbackQuery, EditMessageMedia, EditMessageText, SendMessage
from postgrest import AsyncPostgrestClient

import access
import db
import premium
import main
import worker_manager


class RegistrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_restart_and_concurrent_signups_preserve_original_times(self):
        rows = {}
        both_read = asyncio.Event()
        reads = 0

        async def respond(request):
            nonlocal reads
            table = request.url.path.split("/")[-1]
            if request.method == "POST":
                self.assertIn("resolution=ignore-duplicates", request.headers["prefer"])
                if table in rows:
                    return httpx.Response(201, json=[])
                rows[table] = json.loads(request.content)
            elif request.method == "PATCH":
                update = json.loads(request.content)
                self.assertNotIn("joined_at", update)
                rows[table].update(update)
            elif table == "users" and "joined_at" in request.url.params:
                self.assertEqual(request.url.params["is_banned"], "eq.false")
                self.assertEqual(request.url.params.get_list("joined_at"),
                                 ["gt.2026-01-01T00:00:00+00:00", "lte.2026-01-02T00:00:00+00:00"])
            elif table == "users" and table not in rows:
                reads += 1
                if reads == 2:
                    both_read.set()
                await asyncio.wait_for(both_read.wait(), 1)
                return httpx.Response(200, json=[])
            return httpx.Response(200, json=[rows[table]] if table in rows else [])

        client = await self.enterAsyncContext(httpx.AsyncClient(transport=httpx.MockTransport(respond)))
        sb = AsyncPostgrestClient("https://example.invalid/rest/v1", http_client=client)
        start = datetime(2026, 1, 1, tzinfo=timezone.utc)
        tomorrow = start + timedelta(days=1)
        with patch("db.get_client", return_value=sb), patch("premium.check_schema"), \
             patch.object(access, "_new_users_from", None), patch.object(access, "issuer_name", None), \
             patch("access.datetime", wraps=datetime) as clock:
            clock.now.return_value = start
            await access.initialize("Manager")
            with patch("db._now_iso", side_effect=["2026-01-01T01:00:00Z", "2026-01-01T01:00:01Z"]):
                results = await asyncio.gather(db.add_user(77), db.add_user(77))
            self.assertCountEqual(results, [True, False])
            joined = datetime.fromisoformat(rows["users"]["joined_at"])
            clock.now.return_value = tomorrow
            await access.initialize("Manager")
            self.assertEqual(access._new_users_from, start)
            self.assertFalse(await db.add_user(77))
            self.assertEqual(await access.new_user_until(77), joined + timedelta(hours=72))
            self.assertEqual(await db.get_all_user_ids(joined_after=start, joined_through=tomorrow), [77])


class BotTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(patch.object(access, "issuer_name", "CentralBot"))
        self.enterContext(patch.object(access, "ADMINS", set()))
        self.config = premium.defaults()
        self.enterContext(patch("premium.settings", return_value=self.config))
        self.enterContext(patch("premium.current", return_value=None))
        self.enterContext(patch("premium.plans", return_value={
            "Razorpay": ("49.00", "INR"), "Binance Pay": ("1.00", "USDT")}))
        self.order = dict(reference="ref", provider="Razorpay", url="https://example.com/qr",
                          user_id=77, amount=49, currency="INR", status="pending", bot_id=123)
        self.bot = Bot("123:test")
        self.worker = Bot("456:test")
        self.dp = worker_manager._build_dispatcher()
        self.calls = self.enterContext(patch.object(Bot, "__call__", new_callable=AsyncMock))
        self.calls.return_value = self.update(access.GENERATING).message.as_(self.bot)
        self.render = self.enterContext(patch("upi_qr.render", return_value=b"png"))
        self.enterContext(patch("db.is_banned", return_value=False))
        self.enterContext(patch("main._cached_is_banned", return_value=False))
        self.enterContext(patch("main._cached_setting", return_value="off"))
        self.add_user = self.enterContext(patch("db.add_user", return_value=False))
        access._owner_cache.clear()

    async def asyncTearDown(self):
        await self.bot.session.close()
        await self.worker.session.close()

    def update(self, text="/start", **fields):
        return Update.model_validate({"update_id": 1, "message": {
            "message_id": 1, "date": 1, "text": text,
            "from": {"id": 77, "is_bot": False, "first_name": "User"},
            "chat": {"id": 77, "type": "private"}, **fields}})

    def callback(self, data, chat_id=77):
        msg = self.update().message.model_dump(by_alias=True)
        msg["chat"]["id"] = chat_id
        return Update.model_validate({"update_id": 2, "callback_query": {
            "id": "cb", "from": msg["from"], "message": msg, "chat_instance": "1", "data": data}})


class NewUserTests(BotTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.joined = datetime(2026, 1, 1, 12, tzinfo=timezone.utc)
        self.end = self.joined + timedelta(hours=72)
        self.enterContext(patch.object(access, "_new_users_from", self.joined - timedelta(hours=1)))
        self.clock = self.enterContext(patch("access.datetime", wraps=datetime))
        self.clock.now.return_value = self.joined
        self.profile = {"joined_at": "2026-01-01T17:30:00+05:30"}
        self.user = self.enterContext(patch("db.get_user", return_value=self.profile))
        self.enterContext(patch("db.get_setting", return_value=""))
        self.save_setting = self.enterContext(patch("db.set_setting"))
        self.enterContext(patch("main._main_pending_channels", return_value=[]))
        self.enterContext(patch("main._QUALIFY_ON_START", False))

    async def test_start_and_menu_until_exact_cutoff(self):
        for now in (self.joined, self.end - timedelta(microseconds=1)):
            self.clock.now.return_value = now
            for text in ("/start", "/start premium", "/about"):
                await main.dp.feed_update(self.bot, self.update(text))
                reply = self.calls.await_args.args[0]
                self.assertIn(main.BTN_ADD_BOT, [b.text for row in reply.reply_markup.keyboard for b in row])
                self.assertNotRegex(reply.text.lower(), r"premium|trial|3 days|72 hours")
        self.clock.now.return_value = self.end
        for text in ("/start", "/about", "/premium"):
            await main.dp.feed_update(self.bot, self.update(text))
            reply = self.calls.await_args.args[0]
            self.assertEqual(reply.text, access.notice(self.config))
            self.assertEqual(reply.reply_markup.inline_keyboard[0][0].callback_data, "pay:methods")

    async def test_no_payment_commands_or_checkout_during_access(self):
        for dp, bot in ((main.dp, self.bot), (self.dp, self.worker)):
            for command in ("/premium", "/paysupport"):
                await dp.feed_update(bot, self.update(command))
                reply = self.calls.await_args.args[0]
                self.assertEqual(reply.text, access.START_HINT)
                self.assertIsNone(reply.reply_markup)
        with patch("premium.create") as create:
            for data in ("pay:methods", "pay:check", "pay:Razorpay:49.00:lifetime"):
                self.calls.reset_mock()
                await main.dp.feed_update(self.bot, self.callback(data))
                self.calls.assert_awaited_once()
                self.assertIsInstance(self.calls.await_args.args[0], AnswerCallbackQuery)
                self.assertIsNone(self.calls.await_args.args[0].text)
            create.assert_not_awaited()
        self.clock.now.return_value = self.end
        await main.dp.feed_update(self.bot, self.callback("pay:methods"))
        self.assertIn("Choose a payment method", self.calls.await_args.args[0].text)

    async def test_first_command_cannot_skip_registration_or_create_an_order(self):
        self.user.side_effect = [None, self.profile, self.profile]
        self.add_user.return_value = True
        with patch("premium.create") as create:
            await main.dp.feed_update(self.bot, self.update("/premium"))
            self.assertEqual(self.calls.await_args.args[0].text, access.START_HINT)
            await main.dp.feed_update(self.bot, self.callback("pay:Razorpay:49.00:lifetime"))
            self.add_user.assert_awaited_once_with(77, username=None, first_name="User")
            create.assert_not_awaited()

    async def test_worker_first_contact_and_force_join(self):
        self.user.side_effect = [None, self.profile, self.profile]
        self.add_user.return_value = True
        with patch("worker_manager._get_row_safe", return_value=None), patch("worker_manager._react_to_post"), \
             patch("worker_manager._pending_channels", side_effect=[["@channel"], []]), \
             patch("worker_manager._username_of"), patch("worker_manager._send_welcome") as welcome:
            await self.dp.feed_update(self.worker, self.update())
            self.add_user.assert_awaited_once_with(77, username=None, first_name="User")
            self.save_setting.assert_awaited_once_with("first_worker_77", "456")
            self.assertIn("One Last Step", self.calls.await_args.args[0].text)
            await self.dp.feed_update(self.worker, self.callback("check_join"))
            welcome.assert_awaited_once()

    async def test_worker_only_user_gets_checkout_link_after_expiry(self):
        self.clock.now.return_value = self.end
        sb = MagicMock()
        table = sb.table.return_value
        table.select().eq().execute = AsyncMock(return_value=SimpleNamespace(data=[]))
        table.upsert.return_value.execute = AsyncMock()
        manager = AsyncMock()
        manager.send_message.side_effect = TelegramForbiddenError(
            method=SendMessage(chat_id=77, text="test"), message="Bot can't initiate conversation")
        with patch("db.get_client", return_value=sb), patch("db.get_setting", return_value="456"), \
             patch.object(worker_manager, "running_workers", {"test": {"bot": self.worker}}):
            await access.notify_existing(manager, user_ids=[77], worker_lookup=worker_manager.bot_by_id)
        self.calls.assert_awaited_once()
        message = self.calls.await_args.args[0]
        self.assertEqual(message.chat_id, 77)
        self.assertEqual(message.reply_markup.inline_keyboard[0][0].url, "https://t.me/CentralBot?start=premium")
        table.upsert.assert_called_once_with({"user_id": 77})

    async def test_reaction_cache_stops_at_expiry_then_respects_payment(self):
        owner = {"owner_id": 77}
        self.clock.now.return_value = self.end - timedelta(seconds=1)
        with patch("access.time") as timer:
            timer.monotonic.return_value = 100
            self.assertTrue(await access.owner_active(owner))
            self.assertEqual(access._owner_cache[77][0], 101)
            timer.monotonic.return_value = 101
            self.clock.now.return_value = self.end
            self.assertFalse(await access.owner_active(owner))
        with patch("premium.current", return_value={"status": "paid"}):
            self.assertTrue(await access.active(77))

    async def test_only_new_valid_profiles_get_access(self):
        for profile in (None, {}, {"joined_at": "invalid"}, {"joined_at": "2026-01-01T10:00:00Z"},
                        {"joined_at": "2026-01-01T13:00:00Z"}, dict(self.profile, is_banned=True)):
            self.user.return_value = profile
            self.assertFalse(await access.active(77, owner=True))
        self.add_user.assert_not_awaited()

    async def test_automatic_notice_after_expiry_without_restart(self):
        sb = MagicMock()
        table = sb.table.return_value
        table.select().eq().execute = AsyncMock(return_value=SimpleNamespace(data=[]))
        table.upsert.return_value.execute = AsyncMock()
        bot = AsyncMock()
        self.clock.now.return_value = self.end - timedelta(seconds=30)

        async def advance(seconds):
            if seconds == 60:
                if self.clock.now.return_value >= self.end:
                    raise asyncio.CancelledError
                bot.send_message.assert_not_awaited()
                self.clock.now.return_value += timedelta(seconds=seconds)

        with patch("db.get_client", return_value=sb), patch("db.get_all_user_ids", return_value=[77]) as users, \
             patch("access.asyncio.sleep", side_effect=advance), self.assertRaises(asyncio.CancelledError):
            await access.notice_loop(bot)
        users.assert_awaited_with(joined_after=self.joined - timedelta(seconds=30),
                                  joined_through=self.joined + timedelta(seconds=30))
        bot.send_message.assert_awaited_once_with(77, access.notice(self.config),
                                                 reply_markup=access.keyboard(self.config, direct=True))
        table.upsert.assert_called_once_with({"user_id": 77})

    async def test_paused_checkout_does_not_lose_due_notices(self):
        self.clock.now.return_value = self.end - timedelta(seconds=10)

        async def advance(seconds):
            self.clock.now.return_value += timedelta(seconds=seconds)

        with patch("access.notify_existing", side_effect=[True, False, asyncio.CancelledError]) as notify, \
             patch("db.get_all_user_ids", return_value=[77]) as users, \
             patch("access.asyncio.sleep", side_effect=advance), self.assertRaises(asyncio.CancelledError):
            await access.notice_loop(self.bot)
        self.assertEqual(users.await_count, 2)
        for query in users.await_args_list:
            self.assertEqual(query.kwargs["joined_after"], self.joined - timedelta(seconds=10))
        self.assertEqual(notify.await_args.kwargs["user_ids"], [77])


class PremiumTests(BotTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.active = self.enterContext(patch("access.active", return_value=False))

    async def test_main_and_worker(self):
        for text in ["/start", "/premium", "/about", "📋 My Bots"]:
            self.calls.reset_mock()
            await main.dp.feed_update(self.bot, self.update(text))
            self.calls.assert_awaited_once()
            msg = self.calls.await_args.args[0]
            self.assertIsInstance(msg, SendMessage)
            self.assertEqual(msg.text, access.notice(self.config))
            self.assertIn("<i>", msg.text)
            self.assertIn("/premium", msg.text)
            self.assertIn("/paysupport", msg.text)
            self.assertIn("49.00 INR or 1.00 USDT", msg.text)
            [[button]] = msg.reply_markup.inline_keyboard
            self.assertEqual(button.text, "𝐺𝑒𝑡 𝐴𝑐𝑐𝑒𝑠𝑠")
            self.assertEqual(button.callback_data, "pay:methods")
        for text in ["/start", "/premium"]:
            await self.dp.feed_update(self.worker, self.update(text))
            link = self.calls.await_args.args[0]
            self.assertIsInstance(link, SendMessage)
            self.assertEqual(link.text, access.notice(self.config))
            self.assertEqual(link.reply_markup.inline_keyboard[0][0].text, "𝐺𝑒𝑡 𝐴𝑐𝑐𝑒𝑠𝑠")
            self.assertEqual(link.reply_markup.inline_keyboard[0][0].url, "https://t.me/CentralBot?start=premium")

    async def test_qr_checkout(self):
        with patch("premium.current", return_value=None), patch("premium.create", return_value=self.order) as create:
            await main.dp.feed_update(self.bot, self.callback("pay:Razorpay:49.00"))
        create.assert_awaited_once_with(77, 123, "Razorpay", "49.00", "INR", "lifetime")
        output = self.calls.await_args.args[0]
        self.assertEqual(self.calls.await_args_list[-2].args[0].text, "<i>Generating QR…</i>")
        self.assertIsInstance(output, EditMessageMedia)
        self.assertEqual(output.media.media.data, b"png")
        self.assertIn("49 INR", output.media.caption)
        self.assertIn("<i>", output.media.caption)
        self.render.assert_awaited_once_with(self.order)
        self.assertEqual(output.reply_markup.inline_keyboard[-1][0].callback_data, "pay:check")

    async def test_direct_upi_and_method_picker(self):
        with patch("premium.plans", return_value={"Razorpay": ("49.00", "INR")}):
            await main.dp.feed_update(self.bot, self.update("/premium"))
            [[button]] = self.calls.await_args.args[0].reply_markup.inline_keyboard
            self.assertEqual(button.text, "𝐺𝑒𝑡 𝐴𝑐𝑐𝑒𝑠𝑠")
            self.assertEqual(button.callback_data, "pay:Razorpay:49.00:lifetime")
        with patch("premium.create") as create:
            await main.dp.feed_update(self.bot, self.callback("pay:methods"))
            rows = self.calls.await_args.args[0].reply_markup.inline_keyboard
            self.assertEqual([unicodedata.normalize("NFKC", row[0].text) for row in rows],
                             ["UPI QR · 49.00 INR", "Binance Pay · 1.00 USDT"])
            create.assert_not_awaited()

    async def test_failed_qr_replaces_progress_and_retry_reuses_order(self):
        self.render.side_effect = ValueError("bad image")
        with patch("premium.current", return_value=self.order), patch("premium.create") as create, \
             self.assertLogs("access", level="WARNING"):
            await main.dp.feed_update(self.bot, self.update("/premium"))
            output = self.calls.await_args.args[0]
            self.assertIsInstance(output, EditMessageText)
            self.assertIn("/premium", output.text)
            self.assertIn("/paysupport", output.text)
            create.assert_not_awaited()

    async def test_failed_order_creation_clears_progress(self):
        with patch("premium.create", side_effect=TimeoutError), self.assertLogs("access", level="WARNING"):
            await main.dp.feed_update(self.bot, self.callback("pay:Razorpay:49.00:lifetime"))
            self.assertEqual(self.calls.await_args_list[-2].args[0].text, access.GENERATING)
            self.assertIsInstance(self.calls.await_args.args[0], EditMessageText)
            self.render.assert_not_awaited()

    async def test_binance_checkout(self):
        order = dict(self.order, provider="Binance Pay", currency="USDT", amount=1, url="https://pay.binance.com/test")
        with patch("premium.current", return_value=None), patch("premium.create", return_value=order) as create:
            await main.dp.feed_update(self.bot, self.callback("pay:Binance Pay:1.00"))
        create.assert_awaited_once_with(77, 123, "Binance Pay", "1.00", "USDT", "lifetime")
        msg = self.calls.await_args.args[0]
        self.assertEqual(msg.reply_markup.inline_keyboard[0][0].url, order["url"])
        self.assertEqual(msg.reply_markup.inline_keyboard[0][0].text, "𝐺𝑒𝑡 𝐴𝑐𝑐𝑒𝑠𝑠")
        self.render.assert_not_awaited()

    async def test_no_new_checkout_for_pending_paid_or_invalid_request(self):
        with patch("premium.current", return_value=self.order) as current, patch("premium.create") as create:
            await main.dp.feed_update(self.bot, self.callback("pay:Razorpay:1"))
            await main.dp.feed_update(self.bot, self.callback("pay:Razorpay:49.00", 90))
            await self.dp.feed_update(self.worker, self.callback("pay:Razorpay:49.00"))
            current.assert_not_awaited()
            await main.dp.feed_update(self.bot, self.callback("pay:Razorpay:49.00"))
            self.assertIsInstance(self.calls.await_args.args[0], EditMessageMedia)
            await main.dp.feed_update(self.bot, self.callback("pay:Binance Pay:1.00"))
            self.assertIn("pending", self.calls.await_args.args[0].text)
            current.return_value = dict(self.order, status="paid")
            await main.dp.feed_update(self.bot, self.callback("pay:Razorpay:49.00"))
            self.assertEqual(self.calls.await_args.args[0].text, access.active_text(current.return_value))
            create.assert_not_awaited()

    async def test_payment_check_is_bound_to_sender(self):
        with patch("premium.current", return_value=self.order) as current, patch("premium.settle", return_value="pending"):
            await main.dp.feed_update(self.bot, self.callback("pay:check"))
            current.assert_awaited_once_with(77)
            self.assertIn("pending", self.calls.await_args.args[0].text)

    async def test_duplicate_verification_sends_one_receipt(self):
        sb = MagicMock()
        query = sb.table.return_value.update.return_value.eq.return_value.eq.return_value
        query.execute = AsyncMock(side_effect=[SimpleNamespace(data=[{}]), SimpleNamespace(data=[])])
        bot = AsyncMock()
        access._owner_cache[77] = (9999999, False)
        with patch("db.get_client", return_value=sb), patch("premium.verify", return_value="paid"):
            for _ in range(2):
                await access.reconcile(self.order, bot)
        self.assertNotIn(77, access._owner_cache)
        bot.send_message.assert_awaited_once_with(77, access.receipt(self.config, self.order))

    async def test_resume_pending_orders(self):
        bot = AsyncMock()
        bot.id = 123
        with patch("premium.pending_orders", return_value=[self.order]) as pending, \
             patch("premium.settle", return_value="paid") as settle, \
             patch("access.asyncio.sleep", side_effect=asyncio.CancelledError):
            with self.assertRaises(asyncio.CancelledError):
                await access.monitor(bot)
        pending.assert_awaited_once_with([123])
        settle.assert_awaited_once_with(self.order)
        bot.send_message.assert_awaited_once_with(77, access.receipt(self.config, self.order))

    async def test_disabled_providers_do_not_send_notices_or_grant_access(self):
        bot = AsyncMock()
        with patch("premium.plans", return_value={}), self.assertLogs("access", level="WARNING"):
            await access.notify_existing(bot)
            bot.send_message.assert_not_awaited()
            await main.dp.feed_update(self.bot, self.update())
            msg = self.calls.await_args.args[0]
            self.assertIsNone(msg.reply_markup)
            self.assertIn("unavailable", msg.text)

    async def test_unpaid_callbacks_cannot_bypass_gate(self):
        for dp, bot, data in [(main.dp, self.bot, "mainfj:check"), (self.dp, self.worker, "check_join")]:
            await dp.feed_update(bot, self.callback(data))
            self.assertEqual(self.calls.await_args.args[0].text, access.notice(self.config))

    async def test_paid_main_and_worker(self):
        self.active.return_value = True
        with patch("main._main_pending_channels", return_value=[]), patch("main._send_main_welcome") as welcome, \
             patch("main._QUALIFY_ON_START", False):
            await main.dp.feed_update(self.bot, self.update())
            welcome.assert_awaited_once()
        with patch("worker_manager._get_row_safe", return_value=None), patch("worker_manager._react_to_post"), \
             patch("worker_manager._pending_channels", return_value=[]), patch("worker_manager._username_of"), \
             patch("worker_manager._send_welcome") as welcome:
            await self.dp.feed_update(self.worker, self.update())
            welcome.assert_awaited_once()

    async def test_reactions(self):
        post = self.update().message.model_dump()
        post["chat"] = {"type":"channel", "id":-123}
        update = Update.model_validate({"update_id":2,"channel_post":post})
        with patch("worker_manager._get_row_safe",return_value={"owner_id":88}), \
             patch("worker_manager._chat_reaction_config",return_value=(True,["👍"],False)), \
             patch("worker_manager._react_to_post") as react:
            await self.dp.feed_update(self.worker,update)
            react.assert_not_awaited()
            self.active.assert_awaited_with(88, owner=True)
            self.active.return_value = True
            access._owner_cache.clear()
            await self.dp.feed_update(self.worker,update)
            react.assert_awaited_once()

    async def test_notices(self):
        sb = MagicMock()
        table = sb.table.return_value
        table.select().eq().execute = AsyncMock(side_effect=[SimpleNamespace(data=[]),SimpleNamespace(data=[{}])])
        table.upsert.return_value.execute = AsyncMock()
        bot = AsyncMock()
        with patch("db.get_client", return_value=sb), patch("db.get_all_user_ids",return_value=[77,78]):
            await access.notify_existing(bot)
        bot.send_message.assert_awaited_once()
        self.assertEqual(bot.send_message.await_args.args[0],77)
