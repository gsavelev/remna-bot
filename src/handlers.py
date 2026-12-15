from __future__ import annotations

import asyncio
import logging
import re
from calendar import monthrange
from contextlib import suppress
from datetime import UTC, datetime
from urllib.parse import urlparse

from aiogram import Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramAPIError, TelegramRetryAfter
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import SimpleEventIsolation
from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)
from aiogram.types import (
    User as TelegramUser,
)
from aiogram.utils.token import validate_token

from src.config import TelegramConfig
from src.database import Database, Subscription
from src.rw_client import (
    RemnawaveUser,
    RemnawaveUserManager,
    UsernameAlreadyExistsError,
    UserNotFoundError,
)

_MEMBER_STATUSES = {"creator", "administrator", "member", "restricted"}
_REMNA_USERNAME_MAX_LENGTH = 36
_SUBSCRIPTION_REVISION_INTERVAL_SECONDS = 24 * 60 * 60
_CREATE_BROADCAST = "создать рассылку"
_CANCEL_BROADCAST = "отменить рассылку"
_BROADCAST_PROMPT = "Отправьте текст рассылки."
_BROADCAST_SEND_INTERVAL_SECONDS = 1 / 25
_LOGGER = logging.getLogger(__name__)


class Broadcast(StatesGroup):
    waiting_for_text = State()


def _subscription_expire_at() -> datetime:
    today = datetime.now(UTC)
    # February 29 becomes February 28 because 2099 is not a leap year.
    day = min(today.day, monthrange(2099, today.month)[1])
    return datetime(2099, today.month, day, 23, 59, 59, tzinfo=UTC)


class RemnaTelegramBot:
    def __init__(
        self,
        *,
        bot_config: TelegramConfig,
        database: Database,
        rw_manager: RemnawaveUserManager,
    ) -> None:
        self._config = bot_config
        self._db = database
        self._rw_manager = rw_manager
        validate_token(bot_config.bot_token)
        self._bot = Bot(token=bot_config.bot_token)
        self._dispatcher = Dispatcher(events_isolation=SimpleEventIsolation())
        self._router = Router()
        self._register_routes()

    async def run(self) -> None:
        await self._db.initialize()
        self._dispatcher.include_router(self._router)
        await self._bot.delete_webhook(drop_pending_updates=False)
        revision_task = asyncio.create_task(self._run_subscription_revision_loop())
        try:
            await self._dispatcher.start_polling(
                self._bot,
                polling_timeout=self._config.poll_timeout_seconds,
            )
        finally:
            revision_task.cancel()
            with suppress(asyncio.CancelledError):
                await revision_task

    async def close(self) -> None:
        await self._bot.session.close()

    def _register_routes(self) -> None:
        self._router.message.filter(F.chat.type == "private")
        self._router.message.register(self._handle_start, Command("start"))
        admin = F.from_user.id.in_(self._config.admin_ids)
        self._router.message.register(self._start_broadcast, admin, F.text == _CREATE_BROADCAST)
        self._router.message.register(self._cancel_broadcast, admin, F.text == _CANCEL_BROADCAST)
        self._router.message.register(self._handle_broadcast, admin, Broadcast.waiting_for_text)

    async def _handle_start(self, message: Message, state: FSMContext) -> None:
        user = self._require_user(message)
        if self._is_admin(user.id):
            waiting = await state.get_state() == Broadcast.waiting_for_text.state
            await message.answer(
                _BROADCAST_PROMPT if waiting else "Меню администратора",
                reply_markup=self._broadcast_keyboard(waiting=waiting),
            )
        if not await self._ensure_access(message, user):
            return
        subscription_url = await self._ensure_subscription(user)
        keyboard_rows = [
            [InlineKeyboardButton(text="скачать приложение", url=str(self._config.download_url))],
        ]
        keyboard = InlineKeyboardMarkup(
            inline_keyboard=keyboard_rows,
        )
        await message.answer(
            "1\\. скачай и установи приложение\n"
            "2\\. скопируй и вставь в него ссылку\n\n"
            f"`{self._escape_markdown_code(subscription_url)}`\n\n"
            "3\\. включи vpn \\(обычно – круглой кнопкой\\)",
            reply_markup=keyboard,
            disable_web_page_preview=True,
            parse_mode="MarkdownV2",
        )

    @staticmethod
    def _broadcast_keyboard(*, waiting: bool) -> ReplyKeyboardMarkup:
        button = _CANCEL_BROADCAST if waiting else _CREATE_BROADCAST
        return ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text=button)]], resize_keyboard=True)

    async def _start_broadcast(self, message: Message, state: FSMContext) -> None:
        await message.answer(_BROADCAST_PROMPT, reply_markup=self._broadcast_keyboard(waiting=True))
        await state.set_state(Broadcast.waiting_for_text)

    async def _cancel_broadcast(self, message: Message, state: FSMContext) -> None:
        waiting = await state.get_state() == Broadcast.waiting_for_text.state
        await state.clear()
        await message.answer(
            "Рассылка отменена." if waiting else "Нет рассылки для отмены.",
            reply_markup=self._broadcast_keyboard(waiting=False),
        )

    async def _handle_broadcast(self, message: Message, state: FSMContext) -> None:
        if not message.text or not message.text.strip():
            await message.answer(_BROADCAST_PROMPT)
            return

        try:
            result = await self._broadcast(message)
        finally:
            await state.clear()
        await message.answer(result, reply_markup=self._broadcast_keyboard(waiting=False))

    async def _broadcast(self, message: Message) -> str:
        try:
            users = await self._db.list_users_with_subscriptions()
        except Exception:
            _LOGGER.exception("Failed to load broadcast recipients")
            return "Не удалось загрузить список подписчиков. Рассылка не отправлена."

        sent = failed = 0
        for user in users:
            if user.subscription is None:
                continue
            try:
                await self._lookup_subscription(user.subscription)
            except UserNotFoundError:
                continue
            except Exception:
                failed += 1
                _LOGGER.exception("Failed to check subscription for broadcast: tg_id=%s", user.tg_id)
                continue

            try:
                await self._send_broadcast_message(user.tg_id, message)
            except TelegramAPIError:
                failed += 1
                _LOGGER.exception("Failed to send broadcast: tg_id=%s", user.tg_id)
            else:
                sent += 1
            await asyncio.sleep(_BROADCAST_SEND_INTERVAL_SECONDS)

        result = f"Рассылка завершена. Отправлено пользователям: {sent}."
        if failed:
            result += f" Ошибок проверки или отправки: {failed}."
        return result

    async def _send_broadcast_message(self, tg_id: int, message: Message) -> None:
        try:
            await self._bot.send_message(tg_id, message.text, entities=message.entities)
        except TelegramRetryAfter as exc:
            await asyncio.sleep(exc.retry_after)
            await self._bot.send_message(tg_id, message.text, entities=message.entities)

    async def _sync_user(self, user: TelegramUser) -> None:
        await self._db.upsert_user(
            tg_id=user.id,
            tg_username=user.username,
            tg_name=user.full_name,
            is_chat_member=await self._is_chat_member(user.id),
            is_admin=self._is_admin(user.id),
        )

    async def _ensure_access(self, message: Message, user: TelegramUser) -> bool:
        if not await self._ensure_user_access(user):
            await message.answer("denied")
            return False
        return True

    async def _ensure_user_access(self, user: TelegramUser) -> bool:
        is_chat_member = await self._is_chat_member(user.id)
        await self._db.upsert_user(
            tg_id=user.id,
            tg_username=user.username,
            tg_name=user.full_name,
            is_chat_member=is_chat_member,
            is_admin=self._is_admin(user.id),
        )
        return is_chat_member

    async def _ensure_subscription(self, user: TelegramUser) -> str:
        return await self._ensure_subscription_for_user(
            tg_id=user.id,
            tg_username=user.username,
            tg_name=user.full_name,
        )

    async def _ensure_subscription_for_user(
        self,
        *,
        tg_id: int,
        tg_username: str | None,
        tg_name: str,
    ) -> str:
        existing = await self._db.get_subscription_by_tg_id(tg_id)
        if existing is not None:
            try:
                remote_user = await self._resolve_subscription(existing)
            except UserNotFoundError:
                # A known numeric ID was deleted remotely; recreate under its saved name.
                # Unresolved legacy records fail in _resolve_subscription instead.
                pass
            else:
                return remote_user.subscription_url

        username = existing.username if existing is not None else self._build_subscription_username(
            tg_id=tg_id,
            tg_username=tg_username,
            tg_name=tg_name,
        )
        try:
            remna_user = await self._rw_manager.add_user(
                username=username,
                expire_at=_subscription_expire_at(),
                traffic_limit_bytes=self._traffic_limit_bytes(),
                telegram_id=tg_id,
                description=f"Telegram user {tg_name}",
                active_internal_squads=self._rw_manager.default_internal_squads(),
            )
        except UsernameAlreadyExistsError:
            remna_user = await self._rw_manager.get_user_by_username(username)

        self._verify_subscription_owner(remna_user, tg_id)
        await self._save_subscription(tg_id, remna_user)
        return remna_user.subscription_url

    @staticmethod
    def _verify_subscription_owner(
        remote_user: RemnawaveUser, tg_id: int, existing: Subscription | None = None,
    ) -> None:
        if remote_user.telegram_id == tg_id:
            return
        # Legacy accounts can lack telegramId. Their saved subscription path must match.
        if (
            remote_user.telegram_id is None
            and existing is not None
            and existing.path
            and existing.path != "/"
            and urlparse(remote_user.subscription_url).path == existing.path
        ):
            return
        raise ValueError(f"Remnawave user ownership mismatch for Telegram user {tg_id}")

    async def _save_subscription(self, tg_id: int, remote_user: RemnawaveUser) -> None:
        await self._db.upsert_subscription(
            user_tg_id=tg_id,
            remnawave_id=remote_user.id,
            username=remote_user.username,
            path=self._extract_path(remote_user.subscription_url),
        )

    async def _resolve_subscription(self, subscription: Subscription) -> RemnawaveUser:
        try:
            remote_user = await self._lookup_subscription(subscription)
        except UserNotFoundError as exc:
            if subscription.remnawave_id is not None:
                raise
            raise ValueError(
                f"Cannot migrate subscription for Telegram user {subscription.user_tg_id}: "
                "saved Remnawave username is missing or renamed; reconcile it manually"
            ) from exc
        await self._save_subscription(subscription.user_tg_id, remote_user)
        return remote_user

    async def _lookup_subscription(self, subscription: Subscription) -> RemnawaveUser:
        if subscription.remnawave_id is None:
            remote_user = await self._rw_manager.get_user_by_username(subscription.username)
        else:
            remote_user = await self._rw_manager.get_user(subscription.remnawave_id)
        self._verify_subscription_owner(remote_user, subscription.user_tg_id, subscription)
        return remote_user

    async def _is_chat_member(self, tg_user_id: int) -> bool:
        try:
            member = await self._bot.get_chat_member(self._config.chat_id, tg_user_id)
        except Exception:
            _LOGGER.exception("Failed to check chat membership: tg_id=%s", tg_user_id)
            return False
        return member.status in _MEMBER_STATUSES

    async def _run_subscription_revision_loop(self) -> None:
        while True:
            try:
                await self._revise_subscriptions()
            except Exception:
                _LOGGER.exception("Subscription revision failed")
            await asyncio.sleep(_SUBSCRIPTION_REVISION_INTERVAL_SECONDS)

    async def _revise_subscriptions(self) -> None:
        users = await self._db.list_users_with_subscriptions()
        chat_name = await self._get_required_chat_name_for_revision()
        for user in users:
            if user.subscription is None:
                continue

            is_chat_member = await self._check_chat_membership_for_revision(user.tg_id)
            if is_chat_member is not False:
                continue

            try:
                remote_user = await self._resolve_subscription(user.subscription)
                await self._rw_manager.remove_user(remote_user.id)
            except UserNotFoundError:
                # Already absent on the panel: local cleanup is safe and idempotent.
                pass
            except Exception:
                _LOGGER.exception(
                    "Failed to delete Remnawave user during subscription revision: tg_id=%s id=%s",
                    user.tg_id,
                    user.subscription.remnawave_id,
                )
                continue

            await self._db.delete_subscription_by_tg_id(user.tg_id)
            await self._db.set_user_chat_member(user.tg_id, False)
            await self._notify_subscription_deleted(user.tg_id, chat_name)
            _LOGGER.info(
                "Deleted subscription for Telegram user outside required chat: tg_id=%s id=%s",
                user.tg_id,
                user.subscription.remnawave_id,
            )

    async def _check_chat_membership_for_revision(self, tg_user_id: int) -> bool | None:
        try:
            member = await self._bot.get_chat_member(self._config.chat_id, tg_user_id)
        except Exception:
            _LOGGER.exception(
                "Failed to check chat membership during subscription revision: tg_id=%s",
                tg_user_id,
            )
            return None
        return member.status in _MEMBER_STATUSES

    async def _get_required_chat_name_for_revision(self) -> str:
        try:
            chat = await self._bot.get_chat(self._config.chat_id)
        except Exception:
            _LOGGER.exception(
                "Failed to get required chat name during subscription revision: chat_id=%s",
                self._config.chat_id,
            )
            return str(self._config.chat_id)

        title = getattr(chat, "title", None)
        if isinstance(title, str) and title:
            return title

        username = getattr(chat, "username", None)
        if isinstance(username, str) and username:
            return f"@{username}"

        return str(self._config.chat_id)

    async def _notify_subscription_deleted(self, tg_user_id: int, chat_name: str) -> None:
        try:
            await self._bot.send_message(
                tg_user_id,
                "подписка удалена, так как вы более не состоите "
                f"в `{self._escape_markdown_code(chat_name)}`",
                parse_mode="MarkdownV2",
            )
        except Exception:
            _LOGGER.exception(
                "Failed to notify user about deleted subscription: tg_id=%s",
                tg_user_id,
            )

    def _is_admin(self, tg_user_id: int) -> bool:
        return tg_user_id in self._config.admin_ids

    @staticmethod
    def _build_subscription_username(
        *,
        tg_id: int,
        tg_username: str | None,
        tg_name: str,
    ) -> str:
        if tg_username:
            base = tg_username.lower()
        else:
            normalized = re.sub(r"[^a-z0-9]+", "_", tg_name.lower())
            base = normalized.strip("_") or "telegram_user"
        base = re.sub(r"[^a-z0-9_]", "_", base)
        username = f"{base}_{tg_id}"
        if len(username) > _REMNA_USERNAME_MAX_LENGTH:
            return f"telegram_user_{tg_id}"
        return username

    @staticmethod
    def _extract_path(subscription_url: str) -> str:
        if not subscription_url:
            return ""
        parsed = urlparse(subscription_url)
        return parsed.path or "/"

    def _traffic_limit_bytes(self) -> int | None:
        if self._config.traffic_limit_gb is None:
            return None
        return self._config.traffic_limit_gb * 1024 * 1024 * 1024

    @staticmethod
    def _escape_markdown_code(value: str) -> str:
        return value.replace("\\", "\\\\").replace("`", "\\`")

    @staticmethod
    def _require_user(message: Message) -> TelegramUser:
        if message.from_user is None:
            raise ValueError("Message has no sender")
        return message.from_user
