"""Async listener for the monitoring Telegram channels through Telethon (MTProto)."""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Coroutine
from datetime import UTC, datetime

from telethon import TelegramClient, errors, events, utils
from telethon.sessions import StringSession

from src.engine.models import RawPost

logger = logging.getLogger(__name__)


class TelegramChannelListener:
    """Connect to Telegram through MTProto and relay the channel events in real time."""

    def __init__(
        self,
        api_id: int,
        api_hash: str,
        session_str: str,
        channels: list[str],
        on_post: Callable[[RawPost], Coroutine],
        on_connection_lost: Callable[[], Coroutine] | None = None,
        on_connection_restored: Callable[[], Coroutine] | None = None,
        is_outage: Callable[[], bool] | None = None,
        set_outage: Callable[[bool], None] | None = None,
        heartbeat_interval: float = 15.0,
        poll_interval: float = 10.0,
    ):
        self.api_id = api_id
        self.api_hash = api_hash
        self.session_str = session_str
        self.channels = channels
        self.on_post = on_post
        self.on_connection_lost = on_connection_lost
        self.on_connection_restored = on_connection_restored
        self.is_outage = is_outage
        self.set_outage = set_outage
        self.heartbeat_interval = heartbeat_interval
        self.poll_interval = poll_interval

        self.client: TelegramClient | None = None
        self._is_running = False
        self._handlers_registered = False
        self._last_event_utc: datetime | None = None
        self._sources: dict[int, tuple[str, object]] = {}  # marked peer ID -> (configured name, entity)
        self._seen: dict[int, dict[int, str]] = {}  # marked peer ID -> {message ID: last text}
        self._started_at = datetime.now(UTC)
        self._poll_task: asyncio.Task | None = None
        self._source_last_post_utc: dict[str, datetime | None] = dict.fromkeys(channels)
        self._heartbeat_task: asyncio.Task | None = None
        self._outage_active = bool(is_outage()) if is_outage else False

    def is_connected(self) -> bool:
        return bool(self.client and self.client.is_connected())

    def last_event_time(self) -> datetime | None:
        return self._last_event_utc

    def sources_status(self) -> dict[str, str | None]:
        """Publication time of the newest post read from each configured channel (None: nothing was read)."""
        return {name: ts.isoformat() if ts else None for name, ts in self._source_last_post_utc.items()}

    async def _resolve_channels(self) -> None:
        """Find each channel once. The peer ID stays the same when a channel changes its username."""
        for name in self.channels:
            try:
                entity = await self.client.get_entity(name)
                self._sources[utils.get_peer_id(entity)] = (name, entity)
            except Exception as exc:  # noqa: BLE001 - one bad channel must not stop the others
                logger.error("Канал @%s недоступний, пости з нього не надходитимуть: %s", name, exc)

    def _register_handlers(self) -> None:
        if not self.client or self._handlers_registered:
            return

        chats = list(self._sources)

        # Handler for new messages
        @self.client.on(events.NewMessage(chats=chats))
        async def handle_new_message(event):
            await self._process_telethon_event(event, is_edit=False)

        # Handler for edited messages (requirement F4)
        @self.client.on(events.MessageEdited(chats=chats))
        async def handle_edited_message(event):
            await self._process_telethon_event(event, is_edit=True)

        self._handlers_registered = True

    async def _connect_and_subscribe(self) -> bool:
        if not self.client:
            return False
        try:
            if not self.client.is_connected():
                await self.client.connect()
            if not await self.client.is_user_authorized():
                logger.error(
                    "Клієнт Telethon не авторизований! Для роботи без вводу коду збережіть "
                    "StringSession у змінну середовища TELETHON_STRING_SESSION."
                )
                return False
            if not self._handlers_registered:
                await self._resolve_channels()
                if not self._sources:
                    logger.error("Жоден із каналів моніторингу не доступний.")
                    return False
                self._register_handlers()
            return True
        except errors.AuthKeyDuplicatedError:
            logger.critical(
                "❌ Помилка Telethon AuthKeyDuplicatedError: сесія була використана з двох різних IP-адрес одночасно "
                "і анульована Telegram. Потрібно згенерувати нову сесію: python -m src.telegram.generate_session "
                "і оновити TELETHON_STRING_SESSION в .env."
            )
            return False
        except Exception as exc:  # noqa: BLE001
            logger.error(f"Помилка підключення до Telegram MTProto: {exc}")
            return False

    async def start(self) -> None:
        """Initialize and start the Telethon client."""
        if not self.api_id or not self.api_hash:
            logger.warning("TELETHON_API_ID або TELETHON_API_HASH не налаштовані. Слухач не запущено.")
            return

        session = StringSession(self.session_str) if self.session_str else StringSession("")
        self.client = TelegramClient(session, self.api_id, self.api_hash)
        self._is_running = True

        connected = await self._connect_and_subscribe()
        if connected:
            logger.info(f"Telethon підключено. Підписка на канали: {[name for name, _ in self._sources.values()]}")
            if self._outage_active:
                logger.info("З'єднання з Telegram відновлено після попереднього збою/перезапуску.")
                self._outage_active = False
                if self.set_outage:
                    self.set_outage(False)
                if self.on_connection_restored:
                    await self.on_connection_restored()
        else:
            logger.warning("Не вдалося підключитися до Telegram при старті. Слухач переходить у фоновий режим підключення.")
            if not self._outage_active:
                self._outage_active = True
                if self.set_outage:
                    self.set_outage(True)
                if self.on_connection_lost:
                    await self.on_connection_lost()

        # Start the background connection liveness monitor (heartbeat)
        self._heartbeat_task = asyncio.create_task(self._heartbeat_loop())
        self._poll_task = asyncio.create_task(self._poll_loop())

    async def _process_telethon_event(self, event, is_edit: bool) -> None:
        try:
            chat = await event.get_chat()
            channel_name = getattr(chat, "username", None) or str(chat.id)
            await self._handle_message(event.chat_id, channel_name, event.message, is_edit)
        except Exception:
            logger.exception("Помилка при обробці події Telegram")

    async def _handle_message(self, peer_id: int, channel_name: str, message, is_edit: bool) -> None:
        """Relay a message once: the push events and the polling can both deliver it."""
        text = message.raw_text or ""
        seen = self._seen.setdefault(peer_id, {})
        if seen.get(message.id) == text:
            return
        is_edit = is_edit or message.id in seen
        seen[message.id] = text
        while len(seen) > 200:
            del seen[min(seen)]

        posted_at = message.date.astimezone(UTC)
        self._note_post_time(peer_id, posted_at)
        self._last_event_utc = datetime.now(UTC)
        await self.on_post(RawPost(
            channel=channel_name,
            message_id=message.id,
            text=text,
            posted_at_utc=posted_at,
            is_edit=is_edit,
            reply_to_message_id=getattr(message, "reply_to_msg_id", None),
        ))

    def _note_post_time(self, peer_id: int, posted_at: datetime) -> None:
        if peer_id in self._sources:
            name = self._sources[peer_id][0]
            self._source_last_post_utc[name] = max(self._source_last_post_utc[name] or posted_at, posted_at)

    async def _poll_once(self) -> None:
        """Read the newest posts of each channel. Unlike push events, this needs no subscription."""
        for peer_id, (name, entity) in list(self._sources.items()):
            try:
                messages = await self.client.get_messages(entity, limit=20)
                seen = self._seen.setdefault(peer_id, {})
                for message in reversed(messages):
                    if message.id not in seen and message.date < self._started_at:
                        # Posts from before the start are only a baseline, so a restart repeats no alerts
                        seen[message.id] = message.raw_text or ""
                        self._note_post_time(peer_id, message.date.astimezone(UTC))
                        continue
                    await self._handle_message(peer_id, getattr(entity, "username", None) or name, message, False)
            except errors.FloodWaitError as exc:
                logger.warning("Telegram обмежив опитування каналів на %d с", exc.seconds)
                await asyncio.sleep(exc.seconds)
            except Exception as exc:  # noqa: BLE001 - one bad channel must not stop the others
                logger.warning("Не вдалося прочитати канал @%s: %s", name, exc)

    async def _poll_loop(self) -> None:
        while self._is_running:
            if self.is_connected():
                await self._poll_once()
            await asyncio.sleep(self.poll_interval)

    async def _heartbeat_loop(self) -> None:
        """Check the socket liveness periodically and reconnect if dropped."""
        while self._is_running:
            try:
                await asyncio.sleep(self.heartbeat_interval)
                # A live socket without handlers is still an outage: no posts can arrive
                connected = self.is_connected() and self._handlers_registered

                if not connected:
                    if not self._outage_active:
                        self._outage_active = True
                        logger.warning("Втрачено з'єднання з Telegram MTProto!")
                        if self.set_outage:
                            self.set_outage(True)
                        if self.on_connection_lost:
                            await self.on_connection_lost()

                    # Attempt reconnection
                    logger.info("Спроба відновити з'єднання з Telegram MTProto...")
                    reconnected = await self._connect_and_subscribe()
                    if reconnected:
                        self._outage_active = False
                        logger.info("З'єднання з Telegram MTProto успішно відновлено.")
                        if self.set_outage:
                            self.set_outage(False)
                        if self.on_connection_restored:
                            await self.on_connection_restored()

                else:
                    # connected is True
                    if self._outage_active:
                        self._outage_active = False
                        logger.info("З'єднання з Telegram MTProto відновлено.")
                        if self.set_outage:
                            self.set_outage(False)
                        if self.on_connection_restored:
                            await self.on_connection_restored()
            except asyncio.CancelledError:
                break
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"Помилка в циклі heartbeat: {exc}")

    async def stop(self) -> None:
        self._is_running = False
        if self._heartbeat_task:
            self._heartbeat_task.cancel()
        if self._poll_task:
            self._poll_task.cancel()
        if self.client:
            await self.client.disconnect()
        logger.info("Слухач Telegram зупинено.")
