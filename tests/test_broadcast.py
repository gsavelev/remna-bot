import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter
from aiogram.methods import SendMessage
from aiogram.types import Update

from src.config import TelegramConfig
from src.database import Database
from src.handlers import Broadcast, RemnaTelegramBot
from src.rw_client import RemnawaveUser, UserNotFoundError


class BroadcastTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = Database(str(Path(directory.name) / "bot.db"))
        self.addAsyncCleanup(self.db.close)
        await self.db.initialize()

        self.manager = SimpleNamespace(get_user=AsyncMock(), get_user_by_username=AsyncMock())
        self.app = RemnaTelegramBot(
            bot_config=TelegramConfig(bot_token="123456:test", chat_id=-100, admin_ids=(1,)),
            database=self.db,
            rw_manager=self.manager,
        )
        self.addAsyncCleanup(self.app.close)
        self.app._dispatcher.include_router(self.app._router)
        self.app._bot.get_chat_member = AsyncMock(return_value=SimpleNamespace(status="left"))
        self.request = AsyncMock()
        self.app._bot.session.make_request = self.request
        self.update_id = 0

    async def message(self, text=None, *, user_id=1, private=True):
        self.update_id += 1
        update = Update.model_validate({
            "update_id": self.update_id,
            "message": {
                "message_id": self.update_id,
                "date": 0,
                "chat": {"id": user_id if private else -10, "type": "private" if private else "group"},
                "from": {"id": user_id, "is_bot": False, "first_name": "Test"},
                "text": text,
            },
        })
        await self.app._dispatcher.feed_update(self.app._bot, update)

    def outbound(self):
        return [call.args[1] for call in self.request.await_args_list if isinstance(call.args[1], SendMessage)]

    def assert_keyboard(self, message, label):
        self.assertEqual(message.reply_markup.keyboard[0][0].text, label)

    async def state(self):
        return await self.app._dispatcher.fsm.get_context(bot=self.app._bot, chat_id=1, user_id=1).get_state()

    async def add_user(self, tg_id, *, subscribed=True):
        await self.db.upsert_user(tg_id=tg_id, tg_username=None, tg_name="Test", is_chat_member=True, is_admin=False)
        if subscribed:
            await self.db.upsert_subscription(
                user_tg_id=tg_id, remnawave_id=tg_id, username=f"user_{tg_id}", path=f"/sub/{tg_id}",
            )

    async def test_only_admin_in_private_chat_can_start_and_cancel(self):
        await self.message("/start", user_id=2)
        self.assertEqual([msg.text for msg in self.outbound()], ["denied"])
        self.request.reset_mock()
        await self.message("создать рассылку", user_id=2)
        await self.message("создать рассылку", private=False)
        self.request.assert_not_awaited()

        await self.message("/start")
        self.assert_keyboard(self.outbound()[0], "создать рассылку")
        await self.message("создать рассылку")
        self.assert_keyboard(self.outbound()[-1], "отменить рассылку")
        self.assertEqual(await self.state(), Broadcast.waiting_for_text.state)

        await self.message()
        await self.message("отменить рассылку", user_id=2)
        self.assertEqual(await self.state(), Broadcast.waiting_for_text.state)
        await self.message("отменить рассылку")
        self.assertEqual(self.outbound()[-1].text, "Рассылка отменена.")
        self.assert_keyboard(self.outbound()[-1], "создать рассылку")
        self.assertIsNone(await self.state())

        count = len(self.outbound())
        await self.message("Текст после отмены")
        self.assertEqual(len(self.outbound()), count)
        self.manager.get_user.assert_not_awaited()

    async def test_sends_once_to_existing_subscriptions_and_reports_successes(self):
        for tg_id in (2, 3, 4):
            await self.add_user(tg_id)
        await self.add_user(5, subscribed=False)

        # Subscription existence is sufficient, even when its panel status is disabled.
        def get_user(tg_id):
            if tg_id == 3:
                raise UserNotFoundError()
            return RemnawaveUser.model_validate({
                "id": tg_id, "telegramId": tg_id, "username": f"user_{tg_id}",
                "subscriptionUrl": f"https://example.org/sub/{tg_id}", "status": "DISABLED",
            })

        seen = set()

        async def send(bot, method, timeout=None):
            if method.chat_id == 2 and 2 not in seen:
                seen.add(2)
                raise TelegramRetryAfter(method=method, message="Retry", retry_after=0)
            if method.chat_id == 4:
                raise TelegramForbiddenError(method=method, message="Bot blocked")

        self.manager.get_user.side_effect = get_user
        self.request.side_effect = send
        await self.message("создать рассылку")
        with self.assertLogs("src.handlers", level="ERROR"):
            await asyncio.gather(self.message("Новости"), self.message("Следующее сообщение"))

        self.assertCountEqual([call.args[0] for call in self.manager.get_user.await_args_list], [2, 3, 4])
        self.assertCountEqual(
            [(msg.chat_id, msg.text) for msg in self.outbound() if msg.chat_id != 1],
            [(2, "Новости"), (2, "Новости"), (4, "Новости")],
        )
        report = self.outbound()[-1]
        self.assertIn("Отправлено пользователям: 1.", report.text)
        self.assertIn("Ошибок проверки или отправки: 1.", report.text)
        self.assert_keyboard(report, "создать рассылку")
        self.assertIsNone(await self.state())

    async def test_database_failure_restores_create_button(self):
        await self.message("создать рассылку")
        with (
            patch.object(self.db, "list_users_with_subscriptions", side_effect=RuntimeError("offline")),
            self.assertLogs("src.handlers", level="ERROR"),
        ):
            await self.message("Новости")
        self.assertIn("Не удалось загрузить список подписчиков", self.outbound()[-1].text)
        self.assert_keyboard(self.outbound()[-1], "создать рассылку")
        self.assertIsNone(await self.state())


if __name__ == "__main__":
    unittest.main()
