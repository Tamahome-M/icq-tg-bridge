"""Сторона Telegram: вход в аккаунт, построение контакт-листа из папок,
приём и отправка сообщений."""

from __future__ import annotations

import asyncio
import datetime as dt
from functools import cached_property
import hashlib
import io
import time
import logging
from pathlib import Path
from dataclasses import dataclass
from typing import Awaitable, Callable

from telethon import TelegramClient, events, functions, types, utils

from ..history import HistoryItem, MAX_ALBUM_PHOTOS, MissedMessage, SentMessage, audio_filename, is_audio_file
from ..phonebook import international_number
from ..updates import change_id, reply_text
from ..mentions import mentions_all, utf16_text
from ..quotes import QuoteContent, QuoteMedia, QuoteError, check_size, filename

log = logging.getLogger("telegram")

KIND_TITLES = {
    "user": "Личные",
    "bot": "Боты",
    "chat": "Группы",
    "channel": "Каналы",
}


# Насколько давно человек был в сети, чтобы всё ещё считать его «отошёл»
RECENTLY_SECONDS = 15 * 60
# «Заглушить навсегда» в Telegram — это отключение до очень далёкой даты
MUTE_FOREVER = 2 ** 31 - 1
# Тема «General» есть в каждом форуме и всегда под номером 1. Её сообщения
# приходят без заголовка темы — как в обычной супергруппе, — и отправляются
# так же: без ответа на корень темы.
GENERAL_TOPIC = 1
LINKED_TTL = 6 * 3600          # как часто переспрашивать у канала его группу обсуждений


@dataclass
class Dialog:
    peer_id: int
    kind: str
    title: str
    group_name: str
    position: int
    status: str = "online"
    unread: int = 0
    pinned: bool = False
    topic_id: int = 0          # тема форума; 0 — обычный чат
    muted: bool = False        # чат заглушён в Telegram
    photo_id: int = 0          # какая сейчас аватарка; 0 — фото нет
    read_inbox: int = 0        # own read position: TG message ID, other networks native ms


@dataclass(frozen=True)
class RecentMessage:
    topic: int
    sender: str
    preview: str
    timestamp: int
    digest: bytes


class TelegramSide:
    def __init__(self, cfg, on_message: Callable[[int, str, str, int, int], Awaitable[None]],
                 on_status: Callable[[int, str], Awaitable[None]] | None = None,
                 on_typing: Callable[[int, bool], Awaitable[None]] | None = None,
                 on_read: Callable[[int, int], Awaitable[None]] | None = None,
                 on_inbox_read: Callable[..., Awaitable[None]] | None = None,
                 phone_online: Callable[[], bool] | None = None,
                 resolve_deleted: Callable[[int | None, int], tuple[int, int] | None] | None = None):
        self.cfg = cfg
        self.on_message = on_message
        self.on_status = on_status
        self.on_typing = on_typing
        self.on_read = on_read
        self.on_inbox_read = on_inbox_read
        self.phone_online = phone_online
        self.resolve_deleted = resolve_deleted
        self.client = TelegramClient(
            cfg.tg_session, cfg.tg_api_id, cfg.tg_api_hash,
            device_model=cfg.tg_device_model,
            system_version=cfg.tg_system_version,
            app_version=cfg.tg_app_version,
            lang_code=cfg.tg_lang_code,
            system_lang_code=cfg.tg_lang_code,
        )
        self.me: types.User | None = None
        self._dialog_phones: dict[int, tuple[str, str]] = {}
        self._handlers_bound = False
        self._albums = {}  # (peer, topic, group, outgoing) -> (events by ID, delivery task)
        self._recent_albums = {}  # member IDs only; late updates do not re-deliver the post
        # Что отправлено самим мостом: такие исходящие телефону не возвращаем.
        self._own_ids: dict[tuple[int, int], float] = {}
        self._sending: dict[int, int] = {}
        # Группа обсуждений канала: peer канала -> (peer группы, когда узнали).
        self._linked: dict[int, tuple[int, float]] = {}

    async def start(self) -> None:
        await self.client.connect()
        if not await self.client.is_user_authorized():
            raise RuntimeError(
                "Аккаунт Telegram не авторизован. Выполните: python3 run.py login")
        self.me = await self.client.get_me()
        log.info("вошли как %s (id=%s)", utils.get_display_name(self.me), self.me.id)
        if self._handlers_bound:
            return
        self.client.add_event_handler(self._on_new_message, events.NewMessage(incoming=True))
        self.client.add_event_handler(self._on_edit, events.MessageEdited())
        self.client.add_event_handler(self._on_delete, events.MessageDeleted())
        if self.cfg.mirror_outgoing:
            # Написанное с других устройств — тоже часть разговора на телефоне.
            self.client.add_event_handler(self._on_own_message,
                                          events.NewMessage(outgoing=True))
        if self.on_status is not None or self.on_typing is not None:
            self.client.add_event_handler(self._on_user_update, events.UserUpdate)
        if self.on_read is not None:
            self.client.add_event_handler(self._on_read, events.MessageRead(inbox=False))
        if self.on_inbox_read is not None:
            self.client.add_event_handler(self._on_inbox_read, events.MessageRead(inbox=True))
            self.client.add_event_handler(self._on_topic_read, events.Raw(types=types.UpdateReadChannelDiscussionInbox))
        self._handlers_bound = True

    async def wait_disconnected(self) -> None:
        await self.client.run_until_disconnected()

    async def login(self) -> None:
        """Интерактивный вход: телефон, код из Telegram, при необходимости пароль."""
        await self.client.start()
        me = await self.client.get_me()
        log.info("авторизация завершена: %s", utils.get_display_name(me))

    async def stop(self) -> None:
        await self.client.disconnect()
        if self._albums:
            await asyncio.gather(*(task for _, task in self._albums.values()))

    # --- контакт-лист ---------------------------------------------------

    async def dialogs(self) -> list[Dialog]:
        folders = await self._folders() if self.cfg.grouping == "folders" else []
        if folders:
            log.debug("папки Telegram (%d): %s", len(folders),
                     ", ".join(title for title, _ in folders))
        out: list[Dialog] = []
        position = 0
        channels: list[tuple[int, bool, str, object]] = []   # каналы: peer, мьют, группа, entity
        by_peer: dict[int, list[Dialog]] = {}
        own_folder: set[int] = set()
        phones = {}
        # Группа, ставшая супергруппой, остаётся в диалогах пустой оболочкой
        # с migrated_to — тот же чат живёт дальше под новым peer_id, и без
        # ignore_migrated он был бы в списке дважды.
        async for dialog in self.client.iter_dialogs(ignore_migrated=True):
            entity = dialog.entity
            if isinstance(entity, types.UserFull):
                continue
            if getattr(entity, "migrated_to", None) is not None:
                continue
            kind = self._kind(entity)
            peer_id = utils.get_peer_id(entity)
            title = dialog.name or str(peer_id)
            if kind == "user" and not getattr(entity, "is_self", False) and getattr(entity, "phone", None):
                phones[peer_id] = (title, entity.phone)
            pinned = bool(getattr(dialog, "pinned", False))
            muted = is_muted(dialog)
            archived = bool(getattr(dialog, "archived", False))
            unread = dialog.unread_count or 0
            folder = self._folder_for(folders, entity, kind, muted, unread, archived)
            if folder:
                own_folder.add(peer_id)
            group = (folder
                     or (self.cfg.archive_group if archived and self.cfg.archive_group
                         else KIND_TITLES.get(kind, "Чаты")))
            if kind == "channel":
                channels.append((peer_id, muted, group, entity))
            status = status_of(entity, kind)
            photo_id = photo_id_of(entity)

            # Форум — это несколько чатов в одном: каждая тема становится
            # отдельным собеседником, а сам форум — группой контакт-листа.
            topics = await self._topics(entity) if getattr(entity, "forum", False) else []
            if topics:
                for topic in topics:
                    out.append(Dialog(peer_id, "chat", topic.title or f"Тема {topic.id}",
                                      title[:self.cfg.alias_max_chars], position,
                                      status, topic.unread_count or 0, pinned,
                                      topic.id, muted, photo_id,
                                      read_inbox=getattr(topic, "read_inbox_max_id", 0)))
                    position += 1
                continue

            out.append(Dialog(peer_id, kind, title, group, position,
                              status, dialog.unread_count or 0, pinned,
                              muted=muted, photo_id=photo_id,
                              read_inbox=getattr(getattr(dialog, "dialog", None), "read_inbox_max_id", 0)))
            by_peer.setdefault(peer_id, []).append(out[-1])
            position += 1
        await self._inherit_from_channels(channels, by_peer, own_folder)
        spread: dict[str, int] = {}
        for dialog in out:
            spread[dialog.group_name] = spread.get(dialog.group_name, 0) + 1
        log.debug("получено %d чатов, групп %d: %s", len(out), len(spread),
                 ", ".join(f"{name} — {count}" for name, count in
                           sorted(spread.items(), key=lambda kv: -kv[1])))
        self._dialog_phones = phones
        return out

    def dialog_phones(self):
        return [(name, international_number(phone)) for name, phone in self._dialog_phones.values()]

    async def phonebook(self):
        # One bulk call also includes saved contacts who have no conversation.
        result = await self.client(functions.contacts.GetContactsRequest(hash=0))
        people = self._dialog_phones.copy()
        for user in result.users:
            if (not isinstance(user, types.User) or user.is_self or user.bot
                    or user.deleted or not user.phone):
                people.pop(user.id, None)
                self._dialog_phones.pop(user.id, None)
            else:
                row = (utils.get_display_name(user), user.phone)
                people[user.id] = row
                if user.id in self._dialog_phones:
                    self._dialog_phones[user.id] = row
        return [(name, international_number(phone)) for name, phone in people.values()]

    async def _topics(self, entity) -> list:
        """Темы форума. Пустой список — если это не форум или тем не видно."""
        try:
            result = await self.client(functions.messages.GetForumTopicsRequest(
                peer=entity, offset_date=0, offset_id=0, offset_topic=0,
                limit=self.cfg.topics_limit))
        except Exception as exc:
            log.warning("не удалось получить темы форума %s: %s",
                        utils.get_display_name(entity), type(exc).__name__)
            return []
        return [t for t in result.topics if isinstance(t, types.ForumTopic)]

    async def _linked_of(self, peer_id: int, entity) -> int | None:
        """Группа обсуждений канала (комментарии под постами). Спрашивается
        у Telegram раз в LINKED_TTL — запрос тяжёлый, а связь меняется редко."""
        known = self._linked.get(peer_id)
        if known is not None and time.time() - known[1] < LINKED_TTL:
            return known[0] or None
        linked = 0
        try:
            full = await self.client(functions.channels.GetFullChannelRequest(entity))
            linked_id = getattr(full.full_chat, "linked_chat_id", None)
            if linked_id:
                linked = utils.get_peer_id(types.PeerChannel(linked_id))
        except Exception as exc:
            log.debug("обсуждения канала %s не узнать: %s", peer_id, type(exc).__name__)
        self._linked[peer_id] = (linked, time.time())
        return linked or None

    async def _inherit_from_channels(self, channels, by_peer, own_folder) -> None:
        """Группа обсуждений канала наследует его мьют, а без своей папки —
        и его группу контактов: иначе заглушённый канал молчит, а комментарии
        к его постам приходят отдельным чатом из ниоткуда."""
        for peer_id, muted, group, entity in channels:
            linked = await self._linked_of(peer_id, entity)
            for dialog in by_peer.get(linked, []) if linked else []:
                if muted and not dialog.muted:
                    dialog.muted = True
                    log.debug("обсуждения «%s» заглушены вместе с каналом", dialog.title)
                if linked not in own_folder:
                    dialog.group_name = group

    def _kind(self, entity) -> str:
        if isinstance(entity, types.User):
            return "bot" if entity.bot else "user"
        if isinstance(entity, types.Chat):
            return "chat"
        if isinstance(entity, types.Channel):
            return "chat" if entity.megagroup else "channel"
        return "chat"

    async def _folders(self) -> list[tuple[str, object]]:
        """Папки Telegram в порядке их следования у пользователя."""
        try:
            result = await self.client(functions.messages.GetDialogFiltersRequest())
        except Exception as exc:
            log.warning("не удалось получить папки (%s), группирую по типу чата", exc)
            return []
        raw = getattr(result, "filters", result)
        out = []
        for f in raw:
            title = getattr(f, "title", None)
            if title is None:                      # DialogFilterDefault — «Все чаты»
                continue
            out.append((_plain_title(title), f))
        if not out:
            log.info("папок в Telegram нет, группирую по типу чата")
        return out

    def _folder_for(self, folders, entity, kind: str, muted: bool = False,
                    unread: int = 0, archived: bool = False) -> str | None:
        """Папка чата — как её вычислил бы сам Telegram.

        Явно добавленный чат остаётся в папке при любых флагах; чат, попавший
        туда по типу, папка может исключить как заглушённый, прочитанный или
        архивный — эти галочки в настройках папки тоже учитываем.
        """
        if not folders:
            return None
        peer_id = utils.get_peer_id(entity)
        for title, f in folders:
            if _peer_in(f, "exclude_peers", peer_id):
                continue
            if _peer_in(f, "pinned_peers", peer_id) or _peer_in(f, "include_peers", peer_id):
                return title
            if not self._matches_flags(f, entity, kind):
                continue
            if getattr(f, "exclude_muted", False) and muted:
                continue
            if getattr(f, "exclude_read", False) and unread <= 0:
                continue
            if getattr(f, "exclude_archived", False) and archived:
                continue
            return title
        if archived and self.cfg.archive_group:
            return self.cfg.archive_group
        return self.cfg.other_group

    def _matches_flags(self, f, entity, kind: str) -> bool:
        if getattr(f, "bots", False) and kind == "bot":
            return True
        if getattr(f, "groups", False) and kind == "chat":
            return True
        if getattr(f, "broadcasts", False) and kind == "channel":
            return True
        if kind == "user":
            is_contact = bool(getattr(entity, "contact", False))
            if getattr(f, "contacts", False) and is_contact:
                return True
            if getattr(f, "non_contacts", False) and not is_contact:
                return True
        return False

    # --- сообщения ------------------------------------------------------

    async def _on_user_update(self, event) -> None:
        """Собеседник появился в сети, ушёл или начал набирать сообщение."""
        try:
            user_peer = utils.get_peer_id(types.PeerUser(event.user_id))
            # Набор текста относится к чату, где печатают: в группе это сама
            # группа, а не личный чат с этим человеком.
            chat_peer = getattr(event, "chat_id", None) or user_peer
            if self.on_typing is not None:
                if getattr(event, "typing", False):
                    await self.on_typing(chat_peer, True)
                elif getattr(event, "cancel", False):
                    await self.on_typing(chat_peer, False)
            status = getattr(event, "status", None)
            if status is not None and self.on_status is not None:
                await self.on_status(user_peer, status_name(status))
        except Exception:
            log.exception("ошибка обработки события о пользователе")

    async def _on_read(self, event) -> None:
        """Собеседник прочитал наши сообщения — по этому телефон ставит галочку."""
        try:
            await self.on_read(utils.get_peer_id(event.chat_id), event.max_id)
        except Exception:
            log.exception("ошибка обработки отметки о прочтении")

    async def _on_inbox_read(self, event) -> None:
        if event.contents or self.on_inbox_read is None:
            # A played voice note is a single content receipt, not a read prefix.
            return
        try:
            await self.on_inbox_read(utils.get_peer_id(event.chat_id), event.max_id)
        except Exception:
            log.exception("ошибка обработки собственного прочтения Telegram")

    async def _on_topic_read(self, update) -> None:
        try:
            await self.on_inbox_read(utils.get_peer_id(types.PeerChannel(update.channel_id)),
                                     update.read_max_id, update.top_msg_id)
        except Exception:
            log.exception("ошибка обработки прочтения темы Telegram")

    async def set_typing(self, peer_id: int, active: bool) -> None:
        """Показывает собеседнику, что владелец набирает сообщение."""
        action = (types.SendMessageTypingAction() if active
                  else types.SendMessageCancelAction())
        try:
            await self.client(functions.messages.SetTypingRequest(peer_id, action))
        except Exception:
            log.debug("не удалось передать «печатает» в чат %s", peer_id)

    async def outgoing_ids(self, peer: int, ids: list[int]) -> set[int]:
        messages = await self.client.get_messages(peer, ids=ids)
        return {msg.id for msg in messages if isinstance(msg, types.Message) and msg.out
                and utils.get_peer_id(msg.peer_id) == peer}

    async def _on_own_message(self, event) -> None:
        """Своё сообщение с другого устройства: показываем как «Я: …».

        Отправленное самим мостом сюда тоже прилетает — его узнаём по номеру
        (или по тому, что отправка в этот чат прямо сейчас идёт) и молчим.
        """
        await self._receive_event(event, outgoing=True)

    def _forget_own(self, peer_id: int, message_id: int) -> bool:
        """True, если сообщение отправил мост; запись при этом убирается."""
        now = time.time()
        for key, stamp in list(self._own_ids.items()):
            if now - stamp > 300:
                del self._own_ids[key]
        return self._own_ids.pop((peer_id, message_id), None) is not None

    async def _topic_in(self, event) -> int:
        """Тема, в которую пришло сообщение события.

        Сообщения темы «General» заголовка темы не несут, и по одному
        сообщению их не отличить от обычной супергруппы — поэтому в форуме
        такое сообщение относим к теме 1, а не заводим форуму второй контакт.
        """
        topic_id = topic_of(event.message)
        if topic_id:
            return topic_id
        chat = getattr(event, "chat", None)
        if chat is None and callable(getattr(event, "get_chat", None)):
            try:
                chat = await event.get_chat()
            except Exception:
                chat = None
        return GENERAL_TOPIC if getattr(chat, "forum", False) else 0

    async def topic_title(self, peer_id: int, topic_id: int) -> str:
        """Название темы форума по её номеру; пустая строка, если не узнать."""
        try:
            result = await self.client(functions.messages.GetForumTopicsByIDRequest(
                peer=peer_id, topics=[topic_id]))
        except Exception as exc:
            log.debug("название темы %s в чате %s не получено: %s",
                      topic_id, peer_id, type(exc).__name__)
            return ""
        for topic in getattr(result, "topics", ()):
            if isinstance(topic, types.ForumTopic) and topic.id == topic_id:
                return topic.title or ""
        return ""

    @cached_property
    def _recent_messages(self) -> dict[tuple[int, int], RecentMessage]:
        # Only a small preview and routing information. No Telegram objects
        # (which can retain photos and entire entity caches) or extra disk log.
        return {}

    def _remember(self, peer, mid, topic, sender, text, stamp):
        if not mid:
            return
        recent = self._recent_messages
        recent[peer, mid] = RecentMessage(topic, sender, text[:160], stamp,
                                          hashlib.sha256(text.encode()).digest())
        if len(recent) > 2048:
            del recent[next(iter(recent))]

    async def _with_reply(self, peer, message, text, *, live=False):
        header = getattr(message, "reply_to", None)
        parent = getattr(header, "reply_to_msg_id", None)
        if not parent or (getattr(header, "forum_topic", False) and parent == topic_of(message)):
            return text  # Posting to the forum topic itself is not a reply.
        other = getattr(header, "reply_to_peer_id", None)
        if other and utils.get_peer_id(other) != peer:
            return reply_text(text, getattr(header, "quote_text", "") or "", number=parent)
        known = self._recent_messages.get((peer, parent))
        preview = getattr(header, "quote_text", None) or (known.preview if known else "")
        name = known.sender if known else ""
        if not preview and live and callable(getattr(message, "get_reply_message", None)):
            try:
                source = await message.get_reply_message()
                if (isinstance(source, types.Message) and source.id == parent and source.peer_id
                        and utils.get_peer_id(source.peer_id) == peer):
                    preview = describe_message(source)
                    name = "Я" if source.out else utils.get_display_name(source.sender) or ""
            except Exception:
                log.debug("текст исходного сообщения недоступен", exc_info=True)
        return reply_text(text, preview, name=name, number=parent)

    async def _on_edit(self, event) -> None:
        msg = event.message
        if msg.out and not self.cfg.mirror_outgoing:
            return
        peer = utils.get_peer_id(msg.peer_id)
        topic = await self._topic_in(event)
        text = describe_message(msg)
        previous = self._recent_messages.get((peer, msg.id))
        if not text or (previous and previous.digest == hashlib.sha256(text.encode()).digest()):
            return
        sender = previous.sender if previous else ""
        if msg.out:
            sender = "Я"
        elif not sender and self.cfg.show_sender_in_groups and not event.is_private:
            sender = await self._sender_name(msg, {})
        self._remember(peer, msg.id, topic, sender, text, int(msg.date.timestamp()))
        revision = getattr(msg, "edit_date", None)
        stamp = int(revision.timestamp()) if revision else int(time.time())
        body = await self._with_reply(peer, msg, text, live=True)
        await self.on_message(peer, sender, "[Изменено] " + body, stamp, topic,
                              message_id=change_id(msg.id, text=text, revision=revision),
                              mention=not msg.out and self.mentions_me(msg))

    async def _on_delete(self, event) -> None:
        for mid in dict.fromkeys(event.deleted_ids):
            peer = event.chat_id
            matches = [(p, entry.topic) for (p, key), entry in self._recent_messages.items()
                       if key == mid and (p == peer if peer is not None else p > -10**12)]
            where = matches[0] if len(matches) == 1 else None
            if not matches and self.resolve_deleted:
                where = self.resolve_deleted(peer, mid)
            if not where:
                continue
            chat, topic = where
            known = self._recent_messages.pop((chat, mid), None)
            label = ("Сообщение от " + time.strftime("%H:%M", time.localtime(known.timestamp))
                     if known and known.timestamp else f"Сообщение #{mid}")
            await self.on_message(chat, known.sender if known else "", "[Удалено] " + label,
                                  int(time.time()), topic, message_id=change_id(mid, deleted=True))

    async def _on_new_message(self, event) -> None:
        await self._receive_event(event, outgoing=False)

    async def _receive_event(self, event, outgoing: bool) -> None:
        try:
            msg = event.message
            peer = utils.get_peer_id(msg.peer_id)
            if outgoing and (self._sending.get(peer) or self._forget_own(peer, msg.id)):
                return
            group = getattr(msg, "grouped_id", None)
            topic = topic_of(msg)
            key = (peer, topic, group, outgoing)
            if group is not None:
                if msg.id in self._recent_albums.get(key, ()):
                    return
                while pending := self._albums.get(key):
                    pending[0][msg.id] = event
                    await asyncio.shield(pending[1])
                    if msg.id in self._recent_albums.get(key, ()):
                        return
            # Do not let a following text arrive on the phone ahead of its album.
            earlier = [task for (p, t, _, _), (members, task) in self._albums.items()
                       if (p, t) == (peer, topic) and min(members) < getattr(msg, "id", 0)]
            if group is None:
                if earlier:
                    await asyncio.gather(*(asyncio.shield(task) for task in earlier))
                await self._deliver_post(event, [msg], outgoing)
            else:
                events_by_id = {msg.id: event}
                task = asyncio.create_task(self._deliver_group(key, events_by_id, earlier))
                self._albums[key] = (events_by_id, task)
                await asyncio.shield(task)
        except Exception:
            log.exception("ошибка обработки события Telegram")

    async def _album_neighbours(self, peer, anchor):
        nearby = await self.client.get_messages(peer, limit=2 * MAX_ALBUM_PHOTOS,
                                                offset_id=anchor.id, add_offset=-MAX_ALBUM_PHOTOS)
        topic = topic_of(anchor)
        return {m.id: m for m in nearby if getattr(m, "grouped_id", None) == anchor.grouped_id
                and topic_of(m) == topic and utils.get_peer_id(m.peer_id) == peer}

    async def _deliver_group(self, key, events_by_id, earlier) -> None:
        peer, topic, group, outgoing = key
        anchor = next(iter(events_by_id.values()))
        try:
            # Telegram has committed the album before its individual updates
            # arrive. Look at neighbouring messages, not consecutive numeric
            # IDs, so one late/missing update cannot split a complete album.
            messages = {}
            try:
                messages = await asyncio.wait_for(self._album_neighbours(peer, anchor.message), timeout=3)
            except Exception:
                log.debug("не удалось уточнить состав фотоальбома %s", group, exc_info=True)
            if len(messages) < 2:
                # Offline history or a partially visible group: collect updates
                # already in transit, including a lone surviving member.
                await asyncio.sleep(0.5)
            if earlier:
                await asyncio.gather(*earlier)
            messages.update((i, e.message) for i, e in events_by_id.items())
            seen = self._recent_albums.get(key, ())
            new = [messages[i] for i in sorted(messages) if i not in seen]
            for post in photo_posts(new):
                await self._deliver_post(events_by_id.get(post[0].id, anchor), post, outgoing)
            self._recent_albums[key] = frozenset(messages) | frozenset(seen)
            if len(self._recent_albums) > 128:
                del self._recent_albums[next(iter(self._recent_albums))]
        finally:
            self._albums.pop(key, None)

    async def _deliver_post(self, event, post, outgoing: bool) -> None:
        first, last = post[0], post[-1]
        text, attach = post_content(post)
        if not text:
            return
        sender = "Я" if outgoing else ""
        if not outgoing and self.cfg.show_sender_in_groups and not event.is_private:
            try:
                sender = utils.get_display_name(await event.get_sender()) or ""
            except Exception:
                pass
        peer, topic = utils.get_peer_id(first.peer_id), await self._topic_in(event)
        for member in post:
            self._remember(peer, getattr(member, "id", 0), topic, sender, text, int(member.date.timestamp()))
        text = await self._with_reply(peer, first, text, live=True)
        shown = await self.on_message(peer, sender, text,
                                      int(last.date.timestamp()), topic,
                                      attach=attach, message_id=getattr(last, "id", 0),
                                      mention=not outgoing and any(self.mentions_me(m) for m in post), outgoing=outgoing)
        if (not outgoing and self.cfg.mark_read and shown
                and (self.phone_online is None or self.phone_online())):
            await last.mark_read()

    async def _recent_posts(self, peer, limit, topic, since, group_photos=True):
        """Newest logical posts first, with each post's members oldest first."""
        buffer, mixed = [], set()
        cursor, exhausted = 0, False

        async def read_page(size):
            nonlocal cursor, exhausted
            options = {"offset_id": cursor} if cursor else {}
            page = [m async for m in self.client.iter_messages(
                peer, limit=size, reply_to=topic or None, **options)]
            exhausted = len(page) < size
            if page:
                cursor = page[-1].id
                buffer.extend(page)

        for remaining in range(limit, 0, -1):
            if not buffer and not exhausted:
                await read_page(remaining)
            if not buffer:
                return
            msg = buffer.pop(0)
            if since is not None and msg.date < since:
                return
            group = getattr(msg, "grouped_id", None) if group_photos else None
            if group is None or msg.id in mixed:
                mixed.discard(msg.id)
                yield [msg]
                continue
            # A preload of one ordinary message uses one small request. For
            # groups, look past the page edge and any interleaved separate post.
            window = 2 * MAX_ALBUM_PHOTOS - 1
            if len(buffer) < window and not exhausted:
                await read_page(max(window, remaining))
            siblings = [m for m in buffer[:window]
                        if getattr(m, "grouped_id", None) == group and topic_of(m) == topic_of(msg)]
            members = [msg, *siblings]
            if is_photo_album(members):
                ids = {m.id for m in siblings}
                buffer[:] = [m for m in buffer if m.id not in ids]
                yield members[::-1]
            else:
                mixed.update(m.id for m in siblings)
                yield [msg]

    async def history(self, peer_id: int, count: int | None,
                      since: dt.datetime | None, cap: int,
                      topic_id: int = 0, *, group_photos: bool = True) -> list[HistoryItem]:
        """Последние сообщения чата: либо count штук, либо всё начиная с since.

        Для темы форума берём сообщения только этой темы, иначе в ответ
        приедет вперемешку весь форум.
        """
        try:
            chat = await self.client.get_entity(peer_id)
        except Exception:
            chat = None
        private = isinstance(chat, types.User)
        chat_name = utils.get_display_name(chat) if chat else str(peer_id)
        names: dict[int, str] = {}

        items: list[HistoryItem] = []
        posts = [post async for post in self._recent_posts(
            peer_id, min(count or cap, cap), topic_id, since, group_photos)]
        # Prime previews oldest first without one RPC per history row.
        for post in reversed(posts):
            msg = post[0]
            text, attach = post_content(post)
            if not text:
                continue
            if msg.out:
                who = "Я"
            elif private:
                who = chat_name
            else:
                who = await self._sender_name(msg, names)
            for member in post:
                self._remember(peer_id, member.id, topic_id, who, text, int(member.date.timestamp()))
            text = await self._with_reply(peer_id, msg, text)
            items.append(HistoryItem(msg.date, who, text, msg.id, media_kind(msg),
                                     attach=attach if len(post) > 1 else "", outgoing=bool(msg.out)))
        return items

    async def render_items(self, peer_id: int, count: int | None,
                           since: "dt.datetime | None", cap: int, topic_id: int = 0,
                           max_media_bytes: int = 0) -> list[dict]:
        """Сообщения вместе с вложениями — для страницы, которую собирает !render.

        Отличие от history в том, что вложения приезжают данными: фотографию
        берём миниатюрой, видео и голосовые — файлом, если он не слишком велик.
        """
        try:
            chat = await self.client.get_entity(peer_id)
        except Exception:
            chat = None
        private = isinstance(chat, types.User)
        chat_name = utils.get_display_name(chat) if chat else str(peer_id)
        names: dict[int, str] = {}

        out: list[dict] = []
        async for msg in self.client.iter_messages(peer_id, limit=min(count or cap, cap),
                                                   reply_to=topic_id or None):
            if since is not None and msg.date < since:
                break
            if msg.out:
                who = "Я"
            elif private:
                who = chat_name
            else:
                who = await self._sender_name(msg, names)

            kind = media_kind(msg)
            fetch = None
            thumb = None
            if kind == "photo":
                fetch = (lambda m=msg: self._download_small(m))
            elif kind:
                if kind == "video":
                    # Миниатюра ролика — как в ленте Telegram; без неё страница
                    # обойдётся, так что провал загрузки не страшен.
                    thumb = (lambda m=msg: self._download_thumb(m))
                size = getattr(getattr(msg, "file", None), "size", 0) or 0
                if max_media_bytes and size > max_media_bytes:
                    log.info("вложение %d КБ больше потолка — оставляю пометкой",
                             size // 1024)
                    kind = ""
                else:
                    # Само вложение скачается, когда страница до него дойдёт:
                    # держать в памяти всё разом незачем.
                    fetch = (lambda m=msg: m.download_media(file=bytes))

            text = (msg.message or "").strip()
            if not text and not kind:
                text = describe_message(msg)
            if not text and not kind:
                continue

            out.append({
                "when": msg.date.astimezone().strftime("%H:%M"),
                "who": who,
                "text": text,
                "mine": bool(msg.out),
                "kind": kind,
                "raw": None,
                "fetch": fetch,
                "thumb": thumb,
                "seconds": int(getattr(getattr(msg, "file", None), "duration", 0) or 0),
                "name": getattr(getattr(msg, "file", None), "name", "") or "",
            })
        out.reverse()
        log.info("страница: собрано %d сообщений, из них с вложениями %d",
                 len(out), sum(1 for r in out if r["kind"]))
        return out

    async def last_photos(self, peer_id: int, count: int,
                          topic_id: int = 0) -> list[tuple[bytes, str]]:
        """Последние фотографии чата: сами данные и подпись.

        Берём миниатюру, а не оригинал: на телефоне всё равно 176 точек
        по ширине, а качать мегабайты незачем.
        """
        out: list[tuple[bytes, str]] = []
        try:
            iterator = self.client.iter_messages(
                peer_id, limit=200, filter=types.InputMessagesFilterPhotos(),
                reply_to=topic_id or None)
            async for msg in iterator:
                if len(out) >= count:
                    break
                raw = await self._download_small(msg)
                if raw:
                    out.append((raw, (msg.message or "").strip()))
        except Exception:
            log.exception("не удалось получить фотографии чата %s", peer_id)
        return out

    async def _download_thumb(self, msg) -> bytes | None:
        """Только миниатюра вложения — оригинал видео сюда тянуть незачем."""
        try:
            return await msg.download_media(file=bytes, thumb=-1)
        except Exception:
            return None

    async def _download_small(self, msg) -> bytes | None:
        for thumb in (-1, None):          # сперва миниатюра, потом оригинал
            try:
                data = await msg.download_media(file=bytes, thumb=thumb)
                if data:
                    return data
            except Exception:
                continue
        return None

    async def photo_bytes(self, peer_id: int, message_id: int) -> bytes | None:
        """Снимок из сообщения (или кадр-превью видео) — как есть, ужимает
        уже мост."""
        try:
            msgs = await self.client.get_messages(peer_id, ids=[message_id])
        except Exception:
            log.warning("сообщение %s в чате %s не нашлось", message_id, peer_id)
            return None
        msg = msgs[0] if msgs else None
        if msg is None:
            return None
        kind = media_kind(msg)
        if kind == "photo":
            return await self._download_small(msg)
        if kind == "video":
            return await self._download_thumb(msg)
        return None

    async def voice_bytes(self, peer_id: int, message_id: int, max_bytes: int) -> bytes | None:
        """Исходная запись или музыка для перекодирования под телефон."""
        item = await self._document_bytes(peer_id, message_id, max_bytes, ("voice", "audio"))
        return item[1] if item else None

    async def send_voice(self, peer_id: int, data: bytes, seconds: int = 0,
                         voice: bool = True, topic_id: int = 0) -> int | None:
        """Записанное на телефоне голосовое — в чат Telegram."""
        stream = io.BytesIO(data)
        stream.name = "voice.ogg" if voice else "voice.amr"
        self._sending[peer_id] = self._sending.get(peer_id, 0) + 1
        try:
            message = await self.client.send_file(
                peer_id, file=stream, voice_note=voice, reply_to=reply_target(topic_id))
        finally:
            self._sending[peer_id] -= 1
        message_id = getattr(message, "id", None)
        if message_id:
            self._own_ids[(peer_id, message_id)] = time.time()
        return message_id

    async def send_video(self, peer_id: int, data: bytes, seconds: int = 0,
                         note: bool = True, topic_id: int = 0, name: str = "") -> int | None:
        """«Кружок» с камеры телефона — в чат Telegram; note=False — обычным
        видео (name — имя файла: по нему Telegram судит о типе)."""
        from telethon.tl.types import DocumentAttributeVideo
        stream = io.BytesIO(data)
        stream.name = "note.mp4" if note else (name or "video.3gp")
        attrs = ([DocumentAttributeVideo(duration=max(1, seconds), w=384, h=384,
                                         round_message=True, supports_streaming=True)]
                 if note else None)
        self._sending[peer_id] = self._sending.get(peer_id, 0) + 1
        try:
            message = await self.client.send_file(
                peer_id, file=stream, video_note=note, attributes=attrs,
                reply_to=reply_target(topic_id))
        finally:
            self._sending[peer_id] -= 1
        message_id = getattr(message, "id", None)
        if message_id:
            self._own_ids[(peer_id, message_id)] = time.time()
        return message_id

    async def send_photo(self, peer_id: int, data: bytes, caption: str = "",
                         topic_id: int = 0) -> int | None:
        """Снимок с камеры телефона — в чат Telegram."""
        stream = io.BytesIO(data)
        stream.name = "camera.jpg"
        self._sending[peer_id] = self._sending.get(peer_id, 0) + 1
        try:
            message = await self.client.send_file(
                peer_id, file=stream, caption=caption or None,
                reply_to=reply_target(topic_id))
        finally:
            self._sending[peer_id] -= 1
        message_id = getattr(message, "id", None)
        if message_id:
            self._own_ids[(peer_id, message_id)] = time.time()
        return message_id

    async def file_bytes(self, peer_id: int, message_id: int,
                         max_bytes: int, *, audio_only: bool = False) -> tuple[str, bytes] | None:
        """Документ из сообщения: имя файла и содержимое, как есть."""
        kinds = ("audio",) if audio_only else ("file", "audio")
        return await self._document_bytes(peer_id, message_id, max_bytes, kinds)

    async def _document_bytes(self, peer_id: int, message_id: int, max_bytes: int,
                              kinds: tuple[str, ...]) -> tuple[str, bytes] | None:
        try:
            msgs = await self.client.get_messages(peer_id, ids=[message_id])
        except Exception:
            log.warning("сообщение %s в чате %s не нашлось", message_id, peer_id)
            return None
        msg = msgs[0] if msgs else None
        kind = media_kind(msg)
        if kind not in kinds:
            return None
        file = getattr(msg, "file", None)
        size = getattr(file, "size", 0) or 0
        if max_bytes and size > max_bytes:
            log.info("файл %d КБ больше потолка %d КБ — не качаю", size // 1024, max_bytes // 1024)
            return None

        def limit_download(done, total):
            if max(done, total or 0) > max_bytes:
                raise ValueError("размер вложения превысил предел загрузки")

        try:
            data = await msg.download_media(file=bytes, progress_callback=limit_download if max_bytes else None)
        except Exception:
            log.warning("файл из сообщения %s не скачался", message_id, exc_info=True)
            return None
        if not data or (max_bytes and len(data) > max_bytes):
            return None
        name = getattr(file, "name", None)
        if kind == "audio":
            name = audio_filename(name or "", getattr(file, "mime_type", "") or "")
        elif not name:
            name = f"file{getattr(file, 'ext', '') or ''}"
        return name, data

    async def send_document(self, peer_id: int, path: str, name: str,
                            topic_id: int = 0) -> int | None:
        """Файл с телефона — в чат Telegram документом, под своим именем."""
        from telethon.tl.types import DocumentAttributeFilename
        self._sending[peer_id] = self._sending.get(peer_id, 0) + 1
        try:
            message = await self.client.send_file(
                peer_id, file=path, force_document=True,
                attributes=[DocumentAttributeFilename(file_name=name)],
                reply_to=reply_target(topic_id))
        finally:
            self._sending[peer_id] -= 1
        message_id = getattr(message, "id", None)
        if message_id:
            self._own_ids[(peer_id, message_id)] = time.time()
        return message_id

    async def video_bytes(self, peer_id: int, message_id: int, max_bytes: int) -> bytes | None:
        """Сам ролик из сообщения — как есть; перекодирует мост."""
        try:
            msgs = await self.client.get_messages(peer_id, ids=[message_id])
        except Exception:
            log.warning("сообщение %s в чате %s не нашлось", message_id, peer_id)
            return None
        msg = msgs[0] if msgs else None
        if msg is None or media_kind(msg) != "video":
            return None
        size = getattr(getattr(msg, "file", None), "size", 0) or 0
        if max_bytes and size > max_bytes:
            log.info("ролик %d КБ больше потолка %d КБ — не качаю", size // 1024, max_bytes // 1024)
            return None
        try:
            return await msg.download_media(file=bytes)
        except Exception:
            log.warning("ролик из сообщения %s не скачался", message_id, exc_info=True)
            return None

    async def avatar(self, peer_id: int) -> bytes | None:
        """Маленькая аватарка чата — та, что Telegram отдаёт для списков."""
        try:
            entity = await self.client.get_input_entity(peer_id)
            return await self.client.download_profile_photo(entity, file=bytes,
                                                            download_big=False)
        except Exception:
            log.warning("аватарка чата %s недоступна", peer_id)
            return None

    async def set_muted(self, peer_id: int, muted: bool) -> bool:
        """Заглушает чат в Telegram или возвращает ему голос.

        «Навсегда» в Telegram выражается очень далёкой датой, поэтому берём
        её же; снятие — нулевой датой.
        """
        until = MUTE_FOREVER if muted else 0
        try:
            entity = await self.client.get_input_entity(peer_id)
            await self.client(functions.account.UpdateNotifySettingsRequest(
                peer=types.InputNotifyPeer(entity),
                settings=types.InputPeerNotifySettings(mute_until=until)))
            log.debug("Telegram: уведомления чата %s %s", peer_id,
                      "выключены" if muted else "включены")
            return True
        except Exception:
            log.exception("не удалось изменить уведомления чата %s", peer_id)
            return False

    async def delete_chat(self, peer_id: int, revoke: bool = False) -> bool:
        """Удаляет чат: для групп и каналов это выход из них, для личной
        переписки — удаление истории; revoke убирает её и у собеседника."""
        try:
            entity = await self.client.get_entity(peer_id)
            await self.client.delete_dialog(entity, revoke=revoke)
            return True
        except Exception:
            log.exception("не удалось удалить чат %s", peer_id)
            return False

    async def search_chats(self, query: str, limit: int) -> list[dict]:
        """Ищет чаты в Telegram — и среди своих, и в общем каталоге."""
        found: list[dict] = []
        try:
            result = await self.client(functions.contacts.SearchRequest(
                q=query, limit=limit))
        except Exception:
            log.warning("поиск «%s» в Telegram не удался", query)
            return found

        seen: set[int] = set()
        for entity in list(result.users) + list(result.chats):
            peer_id = utils.get_peer_id(entity)
            if peer_id in seen:
                continue
            seen.add(peer_id)
            kind = self._kind(entity)
            found.append({
                "peer_id": peer_id,
                "kind": kind,
                "title": utils.get_display_name(entity) or str(peer_id),
                "username": f"@{entity.username}" if getattr(entity, "username", None) else "",
            })
            if len(found) >= limit:
                break
        return found

    async def chat_info(self, peer_id: int, topic_id: int = 0) -> dict | None:
        """Сведения о чате для карточки контакта в Jimm."""
        try:
            entity = await self.client.get_entity(peer_id)
        except Exception:
            log.warning("не нашёл чат %s для карточки контакта", peer_id)
            return None

        kind = self._kind(entity)
        info = {
            "title": utils.get_display_name(entity) or str(peer_id),
            "kind": {"user": "Личный чат", "bot": "Бот",
                     "chat": "Группа", "channel": "Канал"}.get(kind, "Чат"),
            "username": f"@{entity.username}" if getattr(entity, "username", None) else "",
            "phone": international_number(getattr(entity, "phone", None)),
            "members": "",
            "about": "",
        }

        try:
            if isinstance(entity, types.User):
                full = await self.client(functions.users.GetFullUserRequest(entity))
                info["about"] = getattr(full.full_user, "about", "") or ""
                birthday = getattr(full.full_user, "birthday", None)
                if birthday is not None:
                    year = getattr(birthday, "year", None) or 0
                    info["bday"] = (birthday.day, birthday.month, year)
                    if not year:
                        # Без года клиент дату не покажет — добавим строкой.
                        note = f"День рождения: {birthday.day:02d}.{birthday.month:02d}"
                        info["about"] = f"{info['about']}\n{note}" if info["about"] else note
            elif isinstance(entity, types.Channel):
                full = await self.client(functions.channels.GetFullChannelRequest(entity))
                info["about"] = full.full_chat.about or ""
                count = getattr(full.full_chat, "participants_count", None)
                info["members"] = f"участников: {count}" if count else ""
            elif isinstance(entity, types.Chat):
                full = await self.client(functions.messages.GetFullChatRequest(entity.id))
                info["about"] = full.full_chat.about or ""
                participants = getattr(full.full_chat, "participants", None)
                members = getattr(participants, "participants", None)
                if members is not None:
                    info["members"] = f"участников: {len(members)}"
        except Exception:
            log.warning("подробности о чате %s недоступны", peer_id)

        return info

    async def missed(self, peer_id: int, since_ts: int, cap: int,
                     topic_id: int = 0) -> list[MissedMessage]:
        """Входящие начиная с since_ts; уже обработанные ID отсеет мост."""
        try:
            chat = await self.client.get_entity(peer_id)
        except Exception:
            chat = None
        private = isinstance(chat, types.User)
        names: dict[int, str] = {}

        out: list[MissedMessage] = []
        since = dt.datetime.fromtimestamp(since_ts, dt.timezone.utc)
        posts = [post async for post in self._recent_posts(peer_id, cap, topic_id, since)]
        for post in reversed(posts):
            msg = post[-1]
            if msg.out:
                continue
            text, attach = post_content(post)
            if not text:
                continue
            sender = "" if private else await self._sender_name(post[0], names)
            self._remember(peer_id, msg.id, topic_id, sender, text, int(msg.date.timestamp()))
            text = await self._with_reply(peer_id, post[0], text)
            out.append(MissedMessage(int(msg.date.timestamp()), sender, text, msg.id,
                                     attach, any(self.mentions_me(m) for m in post)))
        return out

    async def _sender_name(self, msg, cache: dict[int, str]) -> str:
        sender_id = msg.sender_id or 0
        if sender_id not in cache:
            try:
                cache[sender_id] = utils.get_display_name(await msg.get_sender()) or "?"
            except Exception:
                cache[sender_id] = "?"
        return cache[sender_id]

    def mentions_me(self, message) -> bool:
        if getattr(message, "out", False):
            return False
        # Telegram сам отмечает адресованное нам сообщение. ID/@username
        # остаются полезны в истории, где отметка упоминания уже прочитана.
        if getattr(message, "mentioned", False):
            return True
        me = getattr(self, "me", None)
        me_id = getattr(me, "id", 0)
        usernames = {name.lower() for name in [getattr(me, "username", None)] if name}
        usernames.update(u.username.lower() for u in getattr(me, "usernames", ()) or ()
                         if getattr(u, "active", False) and getattr(u, "username", None))
        text = getattr(message, "message", "") or ""
        blocked = []
        for entity in getattr(message, "entities", ()) or ():
            if isinstance(entity, types.MessageEntityMentionName):
                if me_id and entity.user_id == me_id:
                    return True
                blocked.append((entity.offset, entity.length))
            elif isinstance(entity, types.MessageEntityMention):
                name = utf16_text(text, entity.offset, entity.length).lower()
                if name.startswith("@") and name[1:] in usernames:
                    return True
            elif type(entity).__name__ in (
                    "MessageEntityCode", "MessageEntityPre", "MessageEntityUrl",
                    "MessageEntityTextUrl", "MessageEntityEmail", "MessageEntityBlockquote"):
                blocked.append((entity.offset, entity.length))
        return mentions_all(text, blocked)

    async def _quote_source(self, peer_id: int, message_id: int, topic_id: int = 0):
        message = await self.client.get_messages(peer_id, ids=message_id)
        if not isinstance(message, types.Message) or message.id != message_id:
            return None
        if not message.peer_id or utils.get_peer_id(message.peer_id) != peer_id or message.noforwards:
            return None
        chat = await self.client.get_entity(peer_id)
        if getattr(chat, "noforwards", False):
            return None
        if topic_id and (topic_of(message) or GENERAL_TOPIC) != topic_id:
            return None
        return message

    async def quote_text(self, peer_id: int, message_id: int, topic_id: int = 0) -> str | None:
        message = await self._quote_source(peer_id, message_id, topic_id)
        return describe_message(message) if message else None

    async def quote_content(self, peer_id: int, message_id: int, topic_id: int = 0,
                            *, group_photos: bool = False) -> QuoteContent | None:
        message = await self._quote_source(peer_id, message_id, topic_id)
        if message is None:
            return None
        if group_photos and message.grouped_id is not None and isinstance(message.media, types.MessageMediaPhoto):
            members = await self._album_neighbours(peer_id, message)
            members[message.id] = message
            post = [members[i] for i in sorted(members)]
            # Both live delivery and server history use the first photo as the album's reference.
            if message.id == post[0].id and is_photo_album(post):
                if any(m.noforwards for m in post):
                    return None
                parts = [self._quote_item(m) for m in post]
                return QuoteContent("\n".join(p.text for p in parts if p.text),
                                    [media for part in parts for media in part.media])
        return self._quote_item(message)

    @staticmethod
    def _quote_item(message) -> QuoteContent:
        kind = media_kind(message)
        if not kind and getattr(message, "document", None):
            kind = "file"  # Keep stickers as their original file, too.
        if not kind:
            return QuoteContent(describe_message(message))
        file = getattr(message, "file", None)
        ext = getattr(file, "ext", "") or ""
        name = filename(getattr(file, "name", "") or "",
                        {"photo": "photo.jpg", "video": "video.mp4", "voice": "voice.ogg",
                         "audio": "audio" + (ext or ".mp3")}.get(kind, "file" + (ext or ".bin")))
        size = getattr(file, "size", 0) or 0

        async def save(path: str, maximum: int) -> None:
            check_size(size, maximum)
            def progress(done, total):
                check_size(max(done, total), maximum)
            result = await message.download_media(file=path, progress_callback=progress)
            if not result or not Path(path).is_file() or not Path(path).stat().st_size:
                raise QuoteError("Не удалось скачать вложение цитаты. Ничего не отправлено.")
            check_size(Path(path).stat().st_size, maximum)
        return QuoteContent(message.message or "", [QuoteMedia(kind, name, size, save)])

    async def send_quote_media(self, peer_id: int, path: str, kind: str, name: str,
                               caption: str, topic_id: int = 0) -> int | None:
        self._sending[peer_id] = self._sending.get(peer_id, 0) + 1
        try:
            message = await self.client.send_file(peer_id, file=path, caption=caption, parse_mode=None,
                reply_to=reply_target(topic_id), voice_note=kind == "voice",
                force_document=kind in ("file", "audio"))
        finally:
            self._sending[peer_id] -= 1
        message_id = getattr(message, "id", None)
        if message_id:
            self._own_ids[(peer_id, message_id)] = time.time()
        return message_id

    async def send(self, peer_id: int, text: str, topic_id: int = 0, *, plain: bool = False,
                   reply_to: int = 0) -> int | None:
        """Отправляет сообщение и возвращает его номер в Telegram.

        Для форума ответ уходит в нужную тему: у Telegram тема — это ответ
        на её корневое сообщение. В «General» пишут как в обычную группу.
        """
        if reply_to:
            # Telegram non-channel IDs are account-wide. Do not reply to a
            # target from another dialog or from a different forum topic.
            source = await self.client.get_messages(peer_id, ids=reply_to)
            if (not isinstance(source, types.Message) or source.id != reply_to or not source.peer_id
                    or utils.get_peer_id(source.peer_id) != peer_id
                    or (topic_id and (topic_of(source) or GENERAL_TOPIC) != topic_id)):
                return None
        self._sending[peer_id] = self._sending.get(peer_id, 0) + 1
        try:
            message = await self.client.send_message(peer_id, text,
                                                     reply_to=reply_to or reply_target(topic_id),
                                                     **({"parse_mode": None} if plain else {}))
        finally:
            self._sending[peer_id] -= 1
        message_id = getattr(message, "id", None)
        if message_id:
            self._own_ids[(peer_id, message_id)] = time.time()
        self._remember(peer_id, message_id, topic_id, "Я", text, int(time.time()))
        return SentMessage(message_id, message_id) if message_id else None

    async def quote(self, peer_id: int, source_peer: int, message_id: int, topic_id: int = 0) -> int | None:
        # Native forwarding retains author, entities and attachments; top_msg_id
        # routes a forward to a forum topic (the high-level helper has no topic argument).
        peer = await self.client.get_input_entity(peer_id)
        source = await self.client.get_input_entity(source_peer)
        request = functions.messages.ForwardMessagesRequest(
            from_peer=source, id=[message_id], to_peer=peer, top_msg_id=reply_target(topic_id))
        self._sending[peer_id] = self._sending.get(peer_id, 0) + 1
        try:
            result = await self.client(request)
        finally:
            self._sending[peer_id] -= 1
        messages = self.client._get_response_message(request, result, peer)
        message = messages[0] if isinstance(messages, list) and messages else messages
        mid = getattr(message, "id", None)
        if not mid:
            return None
        self._own_ids[(peer_id, mid)] = time.time()
        return SentMessage(mid, mid, describe_message(message), media_kind(message))

    async def title_for(self, peer_id: int) -> tuple[str, str]:
        """Название и тип чата — нужны, когда сообщение пришло из нового чата."""
        try:
            entity = await self.client.get_entity(peer_id)
        except Exception:
            return str(peer_id), "chat"
        return utils.get_display_name(entity) or str(peer_id), self._kind(entity)


def is_muted(dialog) -> bool:
    """Заглушён ли чат в самом Telegram.

    Уведомления там выключаются двумя способами: беззвучным режимом и
    отключением до определённого момента (у «навсегда» дата очень далёкая).
    """
    settings = getattr(getattr(dialog, "dialog", None), "notify_settings", None)
    if settings is None:
        return False
    if getattr(settings, "silent", False):
        return True
    until = getattr(settings, "mute_until", None)
    if until is None:
        return False
    try:
        return until > dt.datetime.now(dt.timezone.utc)
    except TypeError:              # на всякий случай, если пришло число
        return bool(until)


def topic_of(message) -> int:
    """Номер темы форума, из которой пришло сообщение. 0 — обычный чат."""
    reply = getattr(message, "reply_to", None)
    if reply is None or not getattr(reply, "forum_topic", False):
        return 0
    # Ответ внутри темы указывает на неё в reply_to_top_id, а первое
    # сообщение темы — прямо в reply_to_msg_id.
    return getattr(reply, "reply_to_top_id", None) or getattr(reply, "reply_to_msg_id", 0) or 0


def reply_target(topic_id: int) -> int | None:
    """Куда отвечать при отправке в тему: корень темы, а для «General»
    и обычного чата — никуда (в General Telegram велит писать как в обычную
    супергруппу; ответ на «сообщение 1» вышел бы цитатой)."""
    if not topic_id or topic_id == GENERAL_TOPIC:
        return None
    return topic_id


def status_of(entity, kind: str) -> str:
    """Статус чата для контакт-листа: у групп, каналов и ботов его нет."""
    if kind != "user":
        return "online"
    return status_name(getattr(entity, "status", None))


def is_photo_album(messages) -> bool:
    return 2 <= len(messages) <= MAX_ALBUM_PHOTOS and all(
        isinstance(m.media, types.MessageMediaPhoto) for m in messages)


def photo_posts(messages):
    """Keep a photos-only album together. Other media retain their own actions."""
    if is_photo_album(messages):
        return [messages]
    return [[m] for m in messages]


def post_content(post) -> tuple[str, str]:
    if len(post) == 1:
        return describe_message(post[0]), attachment_of(post[0])
    captions = "\n".join(m.message.strip() for m in post if (m.message or "").strip())
    text = f"[фото: {len(post)}]" + (" " + captions if captions else "")
    return text, "album:" + ",".join(str(m.id) for m in post)


def attachment_of(msg) -> str:
    """Вид и номер вложения, доступного по запросу телефона."""
    kind = media_kind(msg)
    if kind in ("photo", "video", "voice", "audio", "file"):
        return f"{kind}:{msg.id}"
    return ""


def media_kind(msg) -> str:
    """Что во вложении: фото, видео, голосовое, звук — или ничего."""
    if getattr(msg, "photo", None):
        return "photo"
    if getattr(msg, "voice", None):
        return "voice"
    if getattr(msg, "video_note", None) or getattr(msg, "video", None):
        return "video"
    if getattr(msg, "audio", None):
        return "audio"
    if getattr(msg, "gif", None):
        return "video"
    # Документ: любое вложение-файл, кроме стикеров, — его можно скачать
    # на телефон как есть.
    document = getattr(msg, "document", None)
    if document is not None and not getattr(msg, "sticker", None):
        if is_audio_file(getattr(getattr(msg, "file", None), "name", "") or "",
                         getattr(document, "mime_type", "") or ""):
            return "audio"
        return "file"
    return ""


def photo_id_of(entity) -> int:
    """Идентификатор аватарки чата; 0 — фотографии нет или она не видна."""
    photo = getattr(entity, "photo", None)
    return int(getattr(photo, "photo_id", 0) or 0)


def status_name(status) -> str:
    """Переводит статус Telegram в одно из «online» / «away» / «offline»."""
    if isinstance(status, types.UserStatusOnline):
        return "online"
    if isinstance(status, types.UserStatusRecently):
        return "away"
    if isinstance(status, types.UserStatusOffline):
        last = getattr(status, "was_online", None)
        if last is not None:
            seen = (dt.datetime.now(dt.timezone.utc) - last).total_seconds()
            if seen < RECENTLY_SECONDS:
                return "away"
        return "offline"
    return "offline"


def _plain_title(title) -> str:
    return getattr(title, "text", title) if not isinstance(title, str) else title


def _peer_in(f, attr: str, peer_id: int) -> bool:
    for peer in getattr(f, attr, None) or []:
        try:
            if utils.get_peer_id(peer) == peer_id:
                return True
        except Exception:
            continue
    return False


def describe_message(msg) -> str:
    """Текст сообщения; для вложений — короткая пометка, понятная старому клиенту."""
    if msg.action is not None:
        return f"[{type(msg.action).__name__.replace('MessageAction', '')}]"

    caption = (msg.message or "").strip()
    tag = _media_tag(msg)
    if tag and caption:
        return f"{tag} {caption}"
    return tag or caption


def _media_tag(msg) -> str:
    media = msg.media
    if media is None:
        return ""
    if isinstance(media, types.MessageMediaPhoto):
        return "[фото]"
    if isinstance(media, types.MessageMediaGeo):
        return "[геопозиция]"
    if isinstance(media, types.MessageMediaGeoLive):
        return "[трансляция геопозиции]"
    if isinstance(media, types.MessageMediaContact):
        return f"[контакт {media.first_name} {media.phone_number}]"
    if isinstance(media, types.MessageMediaPoll):
        return f"[опрос] {media.poll.question.text if hasattr(media.poll.question, 'text') else media.poll.question}"
    if isinstance(media, types.MessageMediaWebPage):
        return ""
    if isinstance(media, types.MessageMediaDice):
        return f"[{media.emoticon} {media.value}]"
    if isinstance(media, types.MessageMediaDocument):
        return _document_tag(media.document)
    return "[вложение]"


def _document_tag(document) -> str:
    if not isinstance(document, types.Document):
        return "[файл]"
    name = ""
    track = ""
    duration = 0
    is_voice = is_round = is_sticker = is_gif = is_video = is_audio = False
    sticker_emoji = ""
    for attr in document.attributes:
        if isinstance(attr, types.DocumentAttributeFilename):
            name = attr.file_name
        elif isinstance(attr, types.DocumentAttributeAudio):
            duration = attr.duration
            is_voice = attr.voice
            is_audio = not attr.voice
            if not attr.voice and (attr.performer or attr.title):
                track = f"{attr.performer or ''} — {attr.title or ''}".strip(" —")
        elif isinstance(attr, types.DocumentAttributeVideo):
            duration = attr.duration
            is_round = getattr(attr, "round_message", False)
            is_video = True
        elif isinstance(attr, types.DocumentAttributeSticker):
            is_sticker = True
            sticker_emoji = attr.alt or ""
        elif isinstance(attr, types.DocumentAttributeAnimated):
            is_gif = True

    if is_sticker:
        return f"[стикер {sticker_emoji}]".replace(" ]", "]")
    if is_voice:
        return f"[голосовое {_hms(duration)}]"
    if is_round:
        return f"[видеосообщение {_hms(duration)}]"
    if is_gif:
        return "[gif]"
    if is_audio:
        return f"[аудио {track or name} {_hms(duration)}]".replace("  ", " ")
    if is_video:
        return f"[видео {_hms(duration)}]"
    if is_audio_file(name, document.mime_type or ""):
        return f"[аудио {name}]" if name else "[аудио]"
    return f"[файл {name or 'без имени'}, {_size(document.size)}]"


def _hms(seconds: int) -> str:
    seconds = int(seconds or 0)
    if seconds >= 3600:
        return f"{seconds // 3600}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}"
    return f"{seconds // 60}:{seconds % 60:02d}"


def _size(size: int) -> str:
    size = int(size or 0)
    for unit in ("Б", "КБ", "МБ", "ГБ"):
        if size < 1024 or unit == "ГБ":
            return f"{size:.0f} {unit}" if unit == "Б" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} ГБ"
