"""Склейка двух сторон: контакт-лист, маршрутизация сообщений в обе стороны."""

from __future__ import annotations

import asyncio
from contextlib import ExitStack, nullcontext
from dataclasses import replace
import logging
import os
import sqlite3
import tempfile
import time
from pathlib import Path

from telethon import errors

from . import avatars as avatar_lib
from .assistant import ASSISTANT_PEER, Assistant, AssistantError
from .codex import CODEX_PEER, CodexAssistant
from .codex_history import CodexHistory
from . import emoji, history, policy
from .access import AccessControl
from .audio import AudioStore
from . import photos
from .photos import PhotoStore
from .phonebook import directory
from . import profiles
from .updates import is_change
from .quotes import QuoteError, text_parts, utf16_size
from .render import Item, RenderStore, Transcoder
from .videos import VideoSpec, VideoStore
from .webserver import PhotoServer
from .config import Config
from .db import Contact, MAX_ALIAS_FLOOR, Storage, limit_contacts
from .oscar import const as C
from .oscar.server import OscarServer
from .tg.client import GENERAL_TOPIC, KIND_TITLES, TelegramSide
from .max.client import MaxSide, is_max_peer
from .express.client import ExpressSide, is_express_peer, message_number

log = logging.getLogger("bridge")
BOT_PEERS = (ASSISTANT_PEER, CODEX_PEER)

# Ошибки, после которых сессия Telegram больше не оживёт — нужен новый вход.
DEAD_SESSION = (
    errors.rpcerrorlist.AuthKeyUnregisteredError,
    errors.rpcerrorlist.SessionRevokedError,
    errors.rpcerrorlist.SessionExpiredError,
    errors.rpcerrorlist.AuthKeyDuplicatedError,
    errors.rpcerrorlist.UserDeactivatedError,
)

ROSTER_REFRESH_SECONDS = 600
NET_MARKS = {"Telegram": "[T] ", "MAX": "[M] ", "eXpress": "[E] "}
NET_TITLES = {"telegram": "Telegram", "max": "MAX", "express": "eXpress"}
NET_CODES = {"Telegram": 0, "MAX": 1, "eXpress": 2}     # сеть в списке чатов TeleMotoMax
MAX_ROSTER_SLOTS = 100_000       # чаты MAX стоят в списке раньше любого чата Telegram
SEARCH_LIMIT = 10                # столько результатов отдаём телефону
NETWORK_START_TIMEOUT = 180      # общий предел одной попытки запуска стороны
NETWORK_ROSTER_TIMEOUT = 120     # зависший список одной сети не держит остальные
NETWORK_STOP_TIMEOUT = 35        # закрыть также частично запущенный браузер/сокет
SEARCH_ALL_LIMIT = 50            # а столько — на поиск без запроса, «покажи всё»
CATCH_UP_AT_ONCE = 6             # столько чатов разом догружаем при старте
# Telegram повторяет «печатает» каждые несколько секунд, а Jimm сам индикатор
# не гасит — снимаем его по молчанию.
TYPING_TIMEOUT = 8

# Как статусы Telegram выглядят в контакт-листе Jimm
STATUS_CODES = {
    "online": C.STATUS_ONLINE,
    "away": C.STATUS_AWAY,
    "offline": C.STATUS_OFFLINE,
}


class Bridge:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.storage = Storage(cfg.db)
        self.telegram = TelegramSide(cfg, self.on_telegram_message, self.on_telegram_status,
                                     self.on_telegram_typing, self.on_telegram_read,
                                     on_inbox_read=self.on_inbox_read,
                                     resolve_deleted=self.deleted_chat,
                                     phone_online=lambda: self.oscar.online)
        # Вторая сеть: чаты MAX живут в той же базе под своими номерами и
        # ходят через те же обработчики — по номеру видно, чьё сообщение.
        self.max: MaxSide | None = None
        if cfg.max_enabled:
            self.max = MaxSide(cfg, self.on_telegram_message, self.on_telegram_status,
                               self.on_telegram_typing, self.on_telegram_read,
                               on_inbox_read=self.on_inbox_read,
                               phone_online=lambda: self.oscar.online)
        # Третья сеть: eXpress, тем же способом — свои номера, общие обработчики.
        self.express: ExpressSide | None = None
        if cfg.express_enabled:
            self.express = ExpressSide(cfg, self.on_telegram_message, self.on_telegram_status,
                                       self.on_telegram_typing, self.on_telegram_read,
                                       on_inbox_read=self.on_inbox_read,
                                       phone_online=lambda: self.oscar.online)
        self.oscar = OscarServer(cfg, self.storage, self.on_phone_message,
                                 self.roster, self.status_of, self.chat_info,
                                 self.search_chats, self.verdict_for,
                                 self.on_phone_remove, self.on_phone_privacy,
                                 self.avatar, self.icon_hash, self.fetch_attachment,
                                 self.fetch_history, self.fetch_video, self.send_camera_photo,
                                 self.fetch_voice, self.send_voice_message,
                                 self.send_video_note, self.on_phone_profile,
                                 self.fetch_file, self.send_document,
                                 self.chat_list, self.open_chat, self.group_paths,
                                 video_link=self.video_link, audio_link=self.audio_link, on_quote=self.on_phone_quote,
                                 on_reply=self.on_phone_message,
                                 quote_supported=self.quote_supported,
                                 quote_reference=self.quote_reference,
                                 on_quiet_chats=self.on_phone_quiet_chats, phonebook=self.phonebook)
        # Любую сеть можно выключить с телефона (настройки сетей в
        # TeleMotoMax): выбор запоминается в базе и действует и после
        # перезапуска, пока телефон не пришлёт другой.
        self.active = {
            "telegram": self.storage.get_meta("network_on:telegram", "1") == "1",
            "max": self.max is not None and self.storage.get_meta("network_on:max", "1") == "1",
            "express": self.express is not None
            and self.storage.get_meta("network_on:express",
                                      self.storage.get_meta("express_on", "1")) == "1",
        }
        self._old_mirrors = self.storage.legacy_mirrors()
        for peer in list(self._old_mirrors):
            if self._network_key(peer) != "telegram" or peer in BOT_PEERS:
                self.storage.resolve_legacy_mirrors(peer, self._old_mirrors.pop(peer), set())
        self._switches = {name: asyncio.Lock() for name in self.active}
        self._roster_lock = asyncio.Lock()
        self._network_tasks: dict[str, asyncio.Task] = {}
        self._network_ready: set[str] = set()
        self._running = False
        self._closed = asyncio.Event()
        self._close_lock = asyncio.Lock()
        self._roster: list[Contact] = []
        self._statuses: dict[int, int] = {}   # реальные статусы из Telegram
        self._shown: dict[int, int] = {}      # что сейчас показано на телефоне
        self._by_uin: dict[int, Contact] = {}
        self._unread: dict[tuple[int, int], int] = {}   # (peer_id, topic_id)
        self._typing: dict[int, asyncio.Task] = {}
        self._typing_sent: dict[int, float] = {}   # когда телефону ушло «печатает»
        self._refresh_task: asyncio.Task | None = None
        self._background: set[asyncio.Task] = set()
        self.mode = policy.UNMUTED
        self._stopping = False
        self.oscar.on_owner_status = self.on_owner_status
        self.oscar.on_typing = self.on_phone_typing
        self.avatars = (avatar_lib.AvatarStore(cfg.avatar_size, cfg.avatar_max_kb * 1024)
                        if cfg.avatars else None)
        self.photos: PhotoStore | None = None
        self.photo_server: PhotoServer | None = None
        self.render: RenderStore | None = None
        self.videos: VideoStore | None = None
        self.audio: AudioStore | None = None
        self.assistant: Assistant | None = None
        self.codex: CodexAssistant | None = None
        self.codex_history = None
        if cfg.codex_enabled:
            self._codex_turn = asyncio.Lock()
            self.codex_history = CodexHistory(self.storage, cfg.history_limit)
            known = self.storage.contact_by_peer(CODEX_PEER)
            if known:
                self.codex_history.adopt_pending_text(known.uin)
            os.makedirs(cfg.codex_workdir, mode=0o700, exist_ok=True)
            self.codex = CodexAssistant(
                cfg.codex_command, cfg.codex_workdir, cfg.codex_model,
                cfg.codex_effort, cfg.codex_system, cfg.codex_sandbox,
                cfg.codex_search, cfg.codex_args, cfg.codex_timeout, cfg.codex_session_hours)
            if not self.codex.available:
                log.warning("контакт %s включён, но %s недоступен",
                            cfg.codex_title, "rootless Podman" if self.codex.podman else cfg.codex_command)
        if cfg.assistant_enabled:
            # Сеансы claude лежат в ~/.claude по рабочему каталогу — держим
            # ему свой, чтобы разговор продолжался и не цеплял чужих CLAUDE.md.
            os.makedirs(cfg.assistant_workdir, exist_ok=True)
            self.assistant = Assistant(
                cfg.assistant_command, cfg.assistant_workdir, cfg.assistant_model,
                cfg.assistant_effort, cfg.assistant_system, cfg.assistant_tools,
                cfg.assistant_args, cfg.assistant_timeout, cfg.assistant_session_hours)
            if not self.assistant.available:
                log.warning("контакт «%s» включён, но программа %r не найдена — "
                            "поставьте Claude Code и войдите под пользователем моста",
                            cfg.assistant_title, cfg.assistant_command)
        if cfg.render_enabled and cfg.photos_enabled:
            self.render = RenderStore(
                cfg.render_dir,
                Transcoder(cfg.render_ffmpeg, cfg.render_video_seconds,
                           cfg.render_audio_seconds, cfg.render_timeout,
                           cfg.render_dir, cfg.render_video_codec,
                           cfg.render_video_kbps, cfg.render_video_fps),
                cfg.render_ttl_minutes, cfg.photo_width, cfg.photo_height,
                cfg.photo_max_kb * 1024, cfg.render_encoding, cfg.render_path,
                lambda: self.storage.next_seq("render"), cfg.render_index,
                cfg.render_page_max_kb * 1024)
        if cfg.photos_enabled:
            self.audio = AudioStore(os.path.join(cfg.photos_dir, "audio"), self.fetch_browser_audio,
                                    cfg.photo_keep_hours, cfg.render_source_max_mb * 1024 * 1024)
            self.videos = VideoStore(os.path.join(cfg.photos_dir, "videos"),
                                     self.fetch_browser_video, cfg.photo_keep_hours,
                                     cfg.render_source_max_mb * 1024 * 1024)
            self.photos = PhotoStore(cfg.photos_dir, cfg.photo_width, cfg.photo_height,
                                     cfg.photo_max_kb * 1024, cfg.photo_keep_hours)
            self.photo_server = PhotoServer(self.photos, cfg.photos_host, cfg.photos_port,
                                            AccessControl(
                                                allow_from=cfg.allow_from,
                                                max_connections=cfg.max_connections),
                                            render=self.render,
                                            password=cfg.photos_password,
                                            downloads_dir=cfg.downloads_dir,
                                            downloads_protected=cfg.downloads_protected,
                                            client_dir=os.path.join(
                                                os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                                "telemotomax", "dist"), videos=self.videos, audio=self.audio)

    # --- контакт-лист ---------------------------------------------------

    def roster(self) -> list[Contact]:
        return self._roster

    def group_paths(self, contacts: list[Contact]) -> dict[int, str]:
        """Группа каждого контакта как путь для дерева на телефоне:
        «Сеть/группа», а чат с обсуждениями (темами) становится группой сам —
        «Сеть/группа/чат» — и лежит в ней вместе с ними. Одинаковые соседние
        звенья схлопываются: у MAX и eXpress группа и так названа сетью."""
        parents = {c.peer_id: c for c in contacts if not c.topic_id}
        with_topics = {c.peer_id for c in contacts if c.topic_id}
        cut = self.cfg.alias_max_chars

        def path(*parts: str) -> str:
            out: list[str] = []
            for part in parts:
                part = part.strip()[:cut].replace("/", "∕")
                if part and (not out or out[-1].lower() != part.lower()):
                    out.append(part)
            return "/".join(out)

        result: dict[int, str] = {}
        for c in contacts:
            net = self.network_of(c.peer_id)
            if c.peer_id in BOT_PEERS:
                result[c.uin] = path(c.group_name)
            elif c.topic_id:
                parent = parents.get(c.peer_id)
                result[c.uin] = (path(net, parent.group_name, parent.title) if parent
                                 else path(net, c.group_name))
            elif c.peer_id in with_topics:
                result[c.uin] = path(net, c.group_name, c.title)
            else:
                result[c.uin] = path(net, c.group_name)
        return result

    @property
    def express_active(self) -> bool:
        return self.active["express"]

    def on_phone_profile(self) -> None:
        """Телефон прислал сведения о себе и настройки: контакт-лист под его
        профиль, а выключатели сетей — в работу."""
        self._reload_roster()
        session = self.oscar.session
        if self.videos is not None and getattr(session, "device", None) is not None:
            self.videos.update_spec(self.browser_video_spec())
        wanted = getattr(session, "network_on", None) if session is not None else None
        for name, on in (wanted or {}).items():
            if not self._stopping and on != self.active.get(name):
                task = asyncio.create_task(self.set_network_active(name, on))
                self._background.add(task)
                task.add_done_callback(self._background.discard)

    async def set_network_active(self, name: str, on: bool) -> None:
        """Включить или выключить сеть на ходу: выключенная перестаёт
        принимать и отдавать, её чаты уходят из контакт-листа до включения.
        eXpress закрывает браузер, MAX и Telegram — соединение."""
        side = self._sides().get(name)
        if side is None:
            return
        async with self._switches[name]:
            if self._stopping:
                return
            if on == self.active[name]:
                return
            self.active[name] = on
            self.storage.set_meta(f"network_on:{name}", "1" if on else "0")
            if self._running:
                if on:
                    self._start_network(name)
                else:
                    task = self._network_tasks.pop(name, None)
                    if task is not None:
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
            else:
                # Сторона может использоваться отдельно от основного run().
                try:
                    if on:
                        await side.start()
                    else:
                        await side.stop()
                except Exception:
                    log.exception("%s не %s", NET_TITLES[name], "включился" if on else "выключился")
            log.info("%s %s с телефона", NET_TITLES[name], "включён" if on else "выключен")
            try:
                await self.refresh_roster(name)
            except Exception:
                log.exception("контакт-лист после переключения %s не обновился", NET_TITLES[name])

    def _sides(self) -> dict:
        return {name: side for name, side in
                (("telegram", self.telegram), ("max", self.max), ("express", self.express))
                if side is not None}

    @staticmethod
    def _network_key(peer_id: int) -> str:
        if is_max_peer(peer_id):
            return "max"
        if is_express_peer(peer_id):
            return "express"
        return "telegram"

    def side_for(self, peer_id: int):
        """Сеть, которой принадлежит чат: по номеру видно, чей он."""
        if self.max is not None and is_max_peer(peer_id):
            return self.max
        if self.express is not None and is_express_peer(peer_id):
            return self.express
        return self.telegram

    def bot_for(self, peer_id: int) -> Assistant | None:
        if peer_id == CODEX_PEER:
            return self.codex
        return self.assistant if peer_id == ASSISTANT_PEER else None

    def network_of(self, peer_id: int) -> str:
        return NET_TITLES[self._network_key(peer_id)]

    def network_error(self, peer_id: int) -> str:
        name = self._network_key(peer_id)
        if not self.active[name]:
            return f"{NET_TITLES[name]} выключен. Включите сеть в настройках."
        if self._running and name not in self._network_ready:
            return (f"Нет подключения к {NET_TITLES[name]}. "
                    f"Повтор подключения — раз в {self.cfg.network_retry_minutes:g} мин.")
        return ""

    def _net_mark(self, peer_id: int) -> str:
        """Пометка сети перед названием: [T] — Telegram, [M] — MAX, [E] — eXpress."""
        return NET_MARKS[self.network_of(peer_id)]

    async def topic_title(self, peer_id: int, topic_id: int) -> str:
        """Название темы форума — если сторона сети умеет его узнать."""
        ask = getattr(self.side_for(peer_id), "topic_title", None)
        if ask is None:
            return ""
        try:
            return (await ask(peer_id, topic_id)) or ""
        except Exception:
            log.debug("название темы %s не получено", topic_id, exc_info=True)
            return ""

    def group_for(self, peer_id: int, kind: str) -> str:
        """Группа для чата, впервые пришедшего сообщением или найденного поиском."""
        if self.max is not None and is_max_peer(peer_id):
            return self.cfg.max_group
        if self.express is not None and is_express_peer(peer_id):
            return self.cfg.express_group
        return KIND_TITLES.get(kind, "Чаты")

    def _reload_roster(self) -> None:
        """Перечитывает контакт-лист из базы — всегда с roster_limit.

        Без ограничения телефон при следующем входе получил бы все чаты
        разом, а индекс по UIN разошёлся бы со списком.
        """
        since = 0
        if self.cfg.background_groups and self.cfg.background_hours > 0:
            since = int(time.time()) - self.cfg.background_hours * 3600
        everyone = [c for c in self.storage.contacts()
                    if c.peer_id in BOT_PEERS or self.active[self._network_key(c.peer_id)]]
        bots = [c for c in everyone if c.peer_id in BOT_PEERS]
        # У каждой сети своё ограничение: чатов в MAX и eXpress обычно мало,
        # и общий потолок с Telegram их бы просто вытеснил.
        from_max = [c for c in everyone if self.max is not None and is_max_peer(c.peer_id)]
        from_express = [c for c in everyone
                        if self.express is not None and is_express_peer(c.peer_id)]
        rest = [c for c in everyone if c not in from_max and c not in from_express and c not in bots]
        roster = (bots + limit_contacts(rest, self.tmm("roster_limit"), self.cfg.background_groups, since)
                  + limit_contacts(from_max, self.tmm("max_roster_limit"),
                                   self.cfg.background_groups, since)
                  + limit_contacts(from_express, self.tmm("express_roster_limit"),
                                   self.cfg.background_groups, since))
        self._roster = sorted(roster, key=lambda c: (c.position, c.uin))
        self._by_uin = {c.uin: c for c in self._roster}

    def status_of(self, uin: int) -> int:
        """Статус контакта для контакт-листа.

        Кроме присутствия он показывает, дойдут ли сообщения при текущем
        статусе владельца: «не беспокоить» — от этого чата не придёт ничего,
        «недоступен» — сообщения копятся и приедут после смены статуса.
        """
        contact = self._by_uin.get(uin)
        if self._running and contact is None:
            # Уже открытый/найденный чат может быть за пределами roster_limit.
            contact = self.storage.contact_by_uin(uin)
        if (self._running and contact is not None and contact.peer_id not in BOT_PEERS
                and self._network_key(contact.peer_id) not in self._network_ready):
            return policy.STATUS_INVISIBLE
        real = self._statuses.get(uin, C.STATUS_ONLINE)
        if real == C.STATUS_OFFLINE:
            return real          # собеседника нет — это важнее любой подмены

        if contact is not None and not self._allows_contact(contact):
            return C.STATUS_NA if policy.holds(self.mode) else C.STATUS_DND
        return real

    async def refresh_shown_statuses(self) -> None:
        """Рассылает изменившиеся статусы: после смены режима меняется сразу
        много контактов, поэтому шлём только то, что действительно поменялось,
        и небольшими порциями — канал у телефона узкий."""
        sent = 0
        for contact in self._roster:
            shown = self.status_of(contact.uin)
            if self._shown.get(contact.uin) == shown:
                continue
            self._shown[contact.uin] = shown
            await self.oscar.notify_status(contact.uin, shown)
            sent += 1
            if sent % 20 == 0:
                await asyncio.sleep(0.2)
        if sent:
            log.info("обновлено статусов контактов: %d", sent)

    def _mark(self, contact: Contact) -> str:
        """Название с пометкой сети: [T] — Telegram, [M] — MAX, [E] — eXpress."""
        return self._net_mark(contact.peer_id) + contact.title

    def _quiet_days(self, contact: Contact) -> int:
        """Сколько дней в чате тихо; -1 — сообщений не было вовсе."""
        if not contact.last_ts:
            return -1
        return max(0, int((time.time() - contact.last_ts) // 86400))

    async def phonebook(self):
        async def contacts(name, side):
            if not self._running or name in self._network_ready:
                try:
                    return await asyncio.wait_for(side.phonebook(), 8), False
                except Exception as exc:
                    log.warning("Телефонная книга %s недоступна: %s", NET_TITLES[name], exc)
            return side.dialog_phones(), True

        parts = await asyncio.gather(*(contacts(name, side) for name, side in (
            ("telegram", self.telegram), ("express", self.express)) if side and self.active[name]))
        rows = [row for entries, _ in parts for row in entries]
        partial = any(incomplete for _, incomplete in parts)
        if self.max is not None and self.active["max"]:
            rows.extend(self.max.phonebook())
            partial |= self._running and "max" not in self._network_ready
        return directory(rows), partial

    async def chat_list(self) -> list[tuple[int, str, int, int, bool]]:
        """Все чаты для отдельного экрана TeleMotoMax — и те, что в
        контакт-листе, и те, что в него не влезли или были убраны.

        Ради этого экрана список и заводился: чат, в который давно не
        писали, с телефона иначе не открыть."""
        in_list = {c.uin for c in self._roster}
        rows = []
        for contact in self.storage.contacts_all():
            if contact.peer_id in BOT_PEERS:
                continue
            rows.append((contact.uin, contact.title,
                         NET_CODES[self.network_of(contact.peer_id)],
                         self._quiet_days(contact), contact.uin in in_list))
        rows.sort(key=lambda row: row[1].lower())
        log.info("список чатов для телефона: %d, из них в контакт-листе %d",
                 len(rows), sum(1 for row in rows if row[4]))
        return rows

    async def open_chat(self, uin: int) -> bool:
        """Вернуть чат на телефон: снять скрытие и показать последнее
        сообщение — тогда переписка появится в клиенте и в неё можно писать."""
        contact = self.storage.contact_by_uin(uin)
        if contact is None:
            return False
        if contact.hidden:
            self.storage.set_hidden(uin, False)
        # Мало снять скрытие: чат, в который давно не писали, стоит в конце
        # списка и в roster_limit не влезет — поднимаем его наверх.
        self.storage.raise_contact(uin)
        self._reload_roster()
        await self.refresh_shown_statuses()
        items, _ = await self._history_page(contact, 1, 0)
        if items:
            item = items[0]
            mine = item.outgoing and getattr(self.oscar.session, "outgoing_copies", False)
            text = item.text if mine else self._history_line(item)
            if self.cfg.emoji_to_text:
                text = emoji.to_text(text)
            await self.oscar.deliver(uin, text, forced=True, attach=item.attachment,
                                     ts=int(item.when.timestamp()), outgoing=mine,
                                     source_message_id=item.source_id or item.msg_id)
        else:
            await self.reply(contact, "— чат открыт, сообщений пока не было —")
        log.info("чат «%s» открыт с телефона", contact.title)
        return True

    async def search_chats(self, query: str) -> list[dict]:
        """Поиск из Jimm: сначала по уже известным чатам, потом по Telegram.

        Пустой запрос (или «*») — это «покажи всё»: обычный Jimm листает
        выдачу по одной карточке, но иначе до забытого чата с него не
        добраться. У TeleMotoMax для этого есть отдельный экран списком."""
        needle = query.strip().lower()
        if needle in ("", "*", "все", "all"):
            rows = await self.chat_list()
            marks = {code: NET_MARKS[name] for name, code in NET_CODES.items()}
            found = [{"uin": uin, "title": marks[net] + title,
                      "kind": ("молчит %d дн." % days) if days > 0 else
                              ("сегодня" if days == 0 else "без сообщений"),
                      "username": ""}
                     for uin, title, net, days, _ in rows]
            log.info("поиск без запроса: отдаю %d чатов из %d",
                     min(len(found), SEARCH_ALL_LIMIT), len(found))
            return found[:SEARCH_ALL_LIMIT]
        found = [
            {"uin": c.uin, "title": self._mark(c),
             "kind": KIND_TITLES.get(c.kind, "Чат"), "username": ""}
            for c in self.storage.contacts() if needle in c.title.lower()
        ][:SEARCH_LIMIT]
        if found:
            return found

        # Поиск возвращает и убранные ранее: нашли — значит снова нужны.
        for contact in self.storage.contacts_all():
            if contact.hidden and needle in contact.title.lower():
                self.storage.set_hidden(contact.uin, False)
                found.append({"uin": contact.uin, "title": self._mark(contact),
                              "kind": KIND_TITLES.get(contact.kind, "Чат"),
                              "username": ""})
        if found:
            self._reload_roster()
            return found[:SEARCH_LIMIT]

        items = await self.telegram.search_chats(query, SEARCH_LIMIT)
        if self.max is not None:
            items += await self.max.search_chats(query, SEARCH_LIMIT)
        if self.express is not None:
            items += await self.express.search_chats(query, SEARCH_LIMIT)
        for item in items[:SEARCH_LIMIT]:
            known = self.storage.contact_by_peer(item["peer_id"])
            if known is not None:
                # Чат уже есть — его группу, позицию и мьют трогать нельзя.
                uin = known.uin
            else:
                uin = self.storage.uin_for_peer(
                    item["peer_id"], kind=item["kind"], title=item["title"],
                    group_name=self.group_for(item["peer_id"], item["kind"]), position=9999)
            mark = self._net_mark(item["peer_id"])
            found.append({"uin": uin, "title": mark + item["title"],
                          "kind": KIND_TITLES.get(item["kind"], "Чат"),
                          "username": item["username"]})
        if found:
            # Новые чаты появятся в контакт-листе после перезахода в Jimm.
            self._reload_roster()
        return found

    def _quiet_contact(self, contact: Contact) -> bool:
        """The phone owns this list; it exists only for the current session."""
        session = self.oscar.session
        return bool(session is not None and not getattr(session, "closed", False)
                    and getattr(session, "quiet_delivery", False)
                    and getattr(session, "quiet_synced", False)
                    and contact.uin in session.quiet_uins)

    def _allows_contact(self, contact: Contact, mention: bool = False,
                        *, defer_offline: bool = False) -> bool:
        session = self.oscar.session
        unknown_list = defer_offline and (
            session is None or getattr(session, "closed", False)
            or not getattr(session, "ready", False)
            or (getattr(session, "quiet_delivery", False)
                and not getattr(session, "quiet_synced", False)))
        muted = bool(contact.muted) and not (unknown_list or self._quiet_contact(contact))
        return policy.allows(self.mode, contact.kind, bool(contact.favourite), muted, mention)

    async def on_phone_quiet_chats(self) -> None:
        """Apply a replacement list without changing network mute settings."""
        for uin in list(self._typing):
            contact = self.storage.contact_by_uin(uin)
            if contact is not None and self._quiet_contact(contact):
                await self.stop_typing(uin)
        await self.refresh_shown_statuses()

    def verdict_for(self, uin: int, mention: bool = False) -> str:
        """Что делать с накопленным сообщением при текущем статусе.

        Статус мог смениться, пока сообщения лежали в очереди: доставлять
        групповые в «не беспокоить» нельзя, иначе телефон получит при входе
        ровно то, от чего его просили избавить.
        """
        contact = self.storage.contact_by_uin(uin)
        if contact is None:
            return "send"
        if self._allows_contact(contact, mention and self.cfg.mentions_through):
            return "send"
        return "hold" if policy.holds(self.mode) else "drop"

    async def on_owner_status(self, status: int) -> None:
        """Владелец сменил статус в Jimm."""
        previous = self.mode
        self.mode = policy.mode_for(status)
        log.info("статус «%s» — %s", policy.status_name(status),
                 policy.MODE_NAMES[self.mode])
        if previous != self.mode:
            await self.refresh_shown_statuses()
        if policy.holds(previous) and not policy.holds(self.mode):
            await self.release_held()

    async def release_held(self) -> None:
        """Отдаёт то, что придержали на время «занят».

        Доставляем всё, что моложе busy_hold_minutes, не пропуская через новый
        фильтр: эти сообщения и так отложены из-за «занят», а человек вернулся.
        При переходе в тихий режим («не беспокоить», «недоступен») пакет
        не отдаём. Мьют проверяется с учётом списка тихой доставки клиента;
        если телефон ещё не подключён, окончательная проверка будет при входе.
        """
        rows = self.storage.take_held(with_source=True, with_direction=True)
        if not rows:
            return
        if not policy.releases(self.mode):
            log.info("после «занят» выбран режим тишины (%s) — %d придержанных не отдаю",
                     policy.MODE_NAMES[self.mode], len(rows))
            return

        cutoff = time.time() - self.cfg.busy_hold_minutes * 60
        delivered = 0
        for uin, text, ts, message_id, attach, source_ts, outgoing in rows:
            if ts < cutoff:
                continue
            contact = self.storage.contact_by_uin(uin)
            if contact is not None and not self._allows_contact(contact, defer_offline=True):
                continue
            if await self.oscar.deliver(uin, text, ts=ts, source_message_id=message_id,
                                        attach=attach, source_ts=source_ts, outgoing=outgoing):
                delivered += 1
        log.info("после «занят» доставлено %d из %d придержанных (свежее %d минут)",
                 delivered, len(rows), self.cfg.busy_hold_minutes)

    async def chat_info(self, uin: int) -> dict | None:
        """Сведения для карточки контакта: их запрашивает Jimm по «Информация»."""
        contact = self.storage.contact_by_uin(uin)
        if contact is None:
            return None
        if contact.peer_id in BOT_PEERS:
            product = "Codex CLI" if contact.peer_id == CODEX_PEER else "Claude Code"
            return {"title": contact.title, "kind": "Бот", "username": "", "phone": "",
                    "members": "", "marks": "", "network": product,
                    "about": (f"{product} с этой машины. Пишите как обычно; "
                              "!reset — начать разговор заново.")}
        try:
            info = await self.side_for(contact.peer_id).chat_info(contact.peer_id,
                                                                  contact.topic_id)
        except Exception:
            log.exception("карточка «%s»: сторона %s не ответила", contact.title,
                          self.network_of(contact.peer_id))
            info = None
        if info is None:
            # Подробностей нет — покажем хотя бы то, что знаем сами.
            log.info("карточка «%s»: подробностей от %s нет, отдаю своё",
                     contact.title, self.network_of(contact.peer_id))
            info = {"title": contact.title,
                    "kind": KIND_TITLES.get(contact.kind, "Чат"),
                    "username": "", "phone": "", "members": "", "about": ""}
        if info and self.cfg.emoji_to_text:
            info = {k: emoji.to_text(v) if isinstance(v, str) else v
                    for k, v in info.items()}
        if info is not None:
            if contact.topic_id and info.get("title") != contact.title:
                # Сторона рассказала про весь чат — а карточка про тему в нём.
                info["about"] = "\n".join(filter(None, [f"Чат: {info.get('title', '')}",
                                                        info.get("about", "")]))
                info["title"], info["kind"] = contact.title, "Тема"
            # Пометки чата — то, чего в Telegram-профиле нет, но что решает
            # судьбу его сообщений: избранное и выключенные уведомления.
            marks = []
            if contact.favourite:
                marks.append("Избранный")
            if contact.muted:
                marks.append("Заглушенный")
            info["marks"] = ", ".join(marks)
            # Поле «организация» в карточке — сеть, откуда чат.
            info.setdefault("network", self.network_of(contact.peer_id))
        return info

    def tmm(self, key: str):
        """Настройка [telemotomax] с учётом профиля телефона, который сейчас
        подключён: photo_width, video_seconds, voice_kbps и т. п."""
        oscar = getattr(self, "oscar", None)
        session = oscar.session if oscar is not None else None
        if session is not None:
            # Что владелец выбрал в настройках телефона («Медиа») — важнее
            # профиля: он видит результат на своём экране, а профиль — общая
            # прикидка по модели.
            media = getattr(session, "media", None)
            if media and key in media:
                return media[key]
            if session.profile and key in session.profile:
                return session.profile[key]
        return getattr(self.cfg, profiles.KEYS.get(key, "tmm_" + key))

    async def fetch_attachment(self, uin: int, attach: str, rotate: str = "auto") -> bytes | None:
        """Снимок из сообщения для TeleMotoMax — ужатый под экран телефона;
        rotate — класть ли боком (флаги запроса, как у ролика).

        Достаётся только когда клиент за ним пришёл: пометка [фото] в тексте
        ничего не стоит, а сам снимок — трафик на GPRS."""
        contact = self.storage.contact_by_uin(uin)
        kind, _, ident = attach.partition(":")
        ids = history.photo_ids(ident)
        if contact is None or kind not in ("photo", "video") or ids is None:
            return None
        message_id, photo_id = ids
        if photo_id is not None:
            if kind != "photo" or not is_max_peer(contact.peer_id) or self.max is None:
                return None
            raw = await self.max.photo_bytes(contact.peer_id, message_id, photo_id)
        elif contact.peer_id == CODEX_PEER and self.codex_history is not None:
            raw = self.codex_history.photo(message_id)
        elif contact.peer_id in BOT_PEERS:
            bot = self.bot_for(contact.peer_id)
            raw = bot.photo_bytes(message_id) if bot else None
        else:
            raw = await self.side_for(contact.peer_id).photo_bytes(contact.peer_id, message_id)
        if not raw:
            return None
        got = photos.shrink(raw, self.tmm("photo_width"), self.tmm("photo_height"),
                            self.tmm("photo_max_kb") * 1024, self.tmm("photo_quality"), rotate)
        if got is None:
            return None
        data, width, height = got
        log.info("%s для «%s» ужат до %d×%d, %d байт", "кадр видео" if kind == "video" else "снимок",
                 contact.title, width, height, len(data))
        return data

    def _video_kbps(self, seconds: int) -> int:
        """Битрейт ролика с оглядкой на предел размера: клип целиком лежит
        в куче телефона, и на V3 32 КБ уже кончались OutOfMemoryError."""
        kbps = self.tmm("video_kbps")
        limit_kb = self.tmm("video_max_kb")
        if limit_kb and seconds > 0:
            # Бюджет в байтах: AMR-NB 12.2 кбит/с и 8 КБ на контейнер.
            fit = int(max(0, limit_kb - 8) * 1024 * 8 / seconds / 1000 - 12.2)
            if fit < kbps:
                kbps = max(8, fit)
        return kbps

    def _transcoder(self, seconds: int, *, audio_seconds: int | None = None) -> "Transcoder":
        """Перекодировщик с теми же кодеками, что у страницы !render."""
        return Transcoder(self.cfg.render_ffmpeg, seconds,
                          self.cfg.render_audio_seconds if audio_seconds is None else audio_seconds,
                          self.cfg.render_timeout,
                          self.cfg.render_dir, self.tmm("video_codec"),
                          self._video_kbps(seconds), self.cfg.render_video_fps,
                          self.tmm("voice_kbps"),
                          (self.tmm("video_width"), self.tmm("video_height")),
                          self.tmm("video_rotate"))

    async def fetch_voice(self, uin: int, attach: str) -> bytes | None:
        """Голосовое или короткий фрагмент аудиофайла для встроенного плеера."""
        contact = self.storage.contact_by_uin(uin)
        kind, _, ident = attach.partition(":")
        if contact is None or kind not in ("voice", "audio") or not ident.isdigit():
            return None
        seconds = self.tmm("voice_seconds")
        # V3 принимает в куче до 128 КиБ. Минута AMR-NB помещается даже при 12.2 кбит/с.
        limit = min(60, seconds) if kind == "audio" else None
        if limit is not None and limit <= 0:
            return None
        transcoder = self._transcoder(seconds, audio_seconds=limit)
        label = "фрагмент аудио" if kind == "audio" else "голосовое"
        if not transcoder.available:
            log.warning("%s для «%s»: ffmpeg %r не найден", label, contact.title, self.cfg.render_ffmpeg)
            return None
        raw = await self.side_for(contact.peer_id).voice_bytes(
            contact.peer_id, int(ident), self.cfg.render_source_max_mb * 1024 * 1024)
        if not raw:
            return None
        os.makedirs(self.cfg.render_dir, exist_ok=True)
        data = await transcoder.convert(raw, "voice")
        if data:
            log.info("%s для «%s»: %d КБ", label, contact.title, len(data) // 1024)
        return data

    async def send_voice_message(self, uin: int, data: bytes, seconds: int) -> bool:
        """Записанное на телефоне голосовое — в чат. True, если ушло.

        Телефон пишет в своём формате (обычно AMR); в Telegram и MAX
        голосовое — это OGG, поэтому перекодируем. Не вышло — отправляем
        записанное как обычный звуковой файл, чтобы не потерять его."""
        contact = self.storage.contact_by_uin(uin)
        if contact is None or contact.peer_id in BOT_PEERS:
            return False
        transcoder = self._transcoder(self.tmm("voice_seconds"))
        ogg = await transcoder.to_ogg(data) if transcoder.available else None
        if ogg is None:
            log.warning("голосовое не перекодировалось в OGG — отправляю файлом; "
                        "в чате это будет вложение, а не голосовое")
        try:
            message_id = await self.side_for(contact.peer_id).send_voice(
                contact.peer_id, ogg or data, seconds, voice=ogg is not None,
                topic_id=contact.topic_id)
        except Exception as exc:
            log.exception("голосовое в чат «%s» не ушло", contact.title)
            await self.reply(contact, f"Голосовое не отправлено: {type(exc).__name__}")
            return False
        log.info("голосовое с телефона → «%s»: %d с, %d КБ, номер %s",
                 contact.title, seconds, len(ogg or data) // 1024, message_id)
        # Своё голосовое телефон в переписке не показывает — скажем сами,
        # иначе после отправки в окне чата пусто и непонятно, ушло ли.
        await self.reply(contact, f"[голосовое {seconds // 60}:{seconds % 60:02d}] отправлено"
                                  + ("" if ogg else " (файлом)"))
        return True

    async def send_video_note(self, uin: int, data: bytes, seconds: int) -> bool:
        """«Кружок», снятый камерой телефона, — в чат. True, если ушёл.

        Телефон пишет 3GP (H.263 + AMR); кружок в Telegram и MAX — квадратный
        MP4 с H.264, поэтому перекодируем. Нет H.264 в ffmpeg или не вышло —
        отправляем как обычное видео, чтобы запись не пропала."""
        contact = self.storage.contact_by_uin(uin)
        if contact is None or contact.peer_id in BOT_PEERS:
            return False
        transcoder = self._transcoder(max(seconds, 1) + 1)
        mp4 = await transcoder.to_note(data) if transcoder.available else None
        if mp4 is None:
            log.warning("кружок не перекодировался в MP4/H.264 — отправляю обычным видео")
        try:
            message_id = await self.side_for(contact.peer_id).send_video(
                contact.peer_id, mp4 or data, seconds, note=mp4 is not None,
                topic_id=contact.topic_id)
        except Exception as exc:
            log.exception("кружок в чат «%s» не ушёл", contact.title)
            await self.reply(contact, f"Кружок не отправлен: {type(exc).__name__}")
            return False
        log.info("кружок с телефона → «%s»: %d с, %d КБ, номер %s",
                 contact.title, seconds, len(mp4 or data) // 1024, message_id)
        await self.reply(contact, f"[кружок {seconds // 60}:{seconds % 60:02d}] отправлен"
                                  + ("" if mp4 else " (обычным видео)"))
        return True

    async def fetch_file(self, uin: int, attach: str) -> tuple[str, bytes] | None:
        """Документ из сообщения — имя и содержимое, как есть, не больше
        file_max_mb профиля телефона."""
        contact = self.storage.contact_by_uin(uin)
        kind, _, ident = attach.partition(":")
        if contact is None or kind not in ("file", "audio") or not ident.isdigit():
            return None
        limit = int(self.tmm("file_max_mb")) * 1024 * 1024
        if contact.peer_id == CODEX_PEER:
            if kind != "file" or self.codex_history is None:
                return None
            got = self.codex_history.file(int(ident), limit)
        elif contact.peer_id == ASSISTANT_PEER:
            return None
        else:
            got = await self.side_for(contact.peer_id).file_bytes(
                contact.peer_id, int(ident), limit, audio_only=kind == "audio")
        if not got:
            return None
        name, data = got
        log.info("файл «%s» из «%s»: %d КБ", name, contact.title, len(data) // 1024)
        return name, data

    async def send_document(self, uin: int, path: str, name: str, kind: int = 0) -> bool:
        """Файл с телефона (лежит на диске моста) — в чат: документом, а с
        видом 1 — фотографией, 2 — видео. Так в чат попадают снимок
        1200×1600 и ролик, снятые штатной камерой телефона: из Java на V8
        больше 480×640 не снять, а файл с карты — любого размера."""
        contact = self.storage.contact_by_uin(uin)
        if contact is None or contact.peer_id in BOT_PEERS:
            return False
        what = "файл"
        try:
            size = os.path.getsize(path)
            side = self.side_for(contact.peer_id)
            if kind == 1:
                with open(path, "rb") as fh:
                    data = fh.read()
                if data[:3] == b"\xff\xd8\xff" or data[:8] == b"\x89PNG\r\n\x1a\n":
                    what = "фото"
                    message_id = await side.send_photo(contact.peer_id, data, topic_id=contact.topic_id)
                else:
                    log.warning("«%s» просили отправить фотографией, но это не JPEG/PNG — документом", name)
                    kind = 0
            elif kind == 2:
                with open(path, "rb") as fh:
                    data = fh.read()
                transcoder = self._transcoder(self.tmm("video_seconds"))
                mp4 = await transcoder.to_mp4(data) if transcoder.available else None
                if mp4 is None:
                    log.warning("видео «%s» не перекодировалось в MP4/H.264 — отправляю как есть", name)
                what = "видео"
                message_id = await side.send_video(
                    contact.peer_id, mp4 or data, 0, note=False, topic_id=contact.topic_id,
                    name=(os.path.splitext(name)[0] + ".mp4") if mp4 else name)
                size = len(mp4 or data)
            if kind == 0:
                message_id = await side.send_document(
                    contact.peer_id, path, name, topic_id=contact.topic_id)
        except Exception as exc:
            log.exception("%s «%s» в чат «%s» не ушёл", what, name, contact.title)
            await self.reply(contact, f"{what.capitalize()} не отправлен{'о' if what != 'файл' else ''}: {type(exc).__name__}")
            return False
        log.info("%s «%s» с телефона → «%s»: %d КБ, номер %s",
                 what, name, contact.title, size // 1024, message_id)
        await self.reply(contact, f"[{what} {name}, {max(1, size // 1024)} КБ] отправлен"
                                  + ("о" if what != "файл" else ""))
        return True

    @staticmethod
    def jpeg_size(data: bytes) -> str:
        """«640x480» по заголовку JPEG (SOF), без раскодирования; «?» если
        заголовок не нашёлся. Нужен в журнале: телефон может отдать не тот
        размер, что просили в настройках, — по нему и разбираться."""
        i = 2
        try:
            while i + 9 < len(data):
                if data[i] != 0xFF:
                    i += 1
                    continue
                m = data[i + 1]
                if m == 0xFF:
                    i += 1
                    continue
                if m in (0xD8, 0x01) or 0xD0 <= m <= 0xD7:
                    i += 2
                    continue
                if 0xC0 <= m <= 0xCF and m not in (0xC4, 0xC8, 0xCC):
                    h = (data[i + 5] << 8) | data[i + 6]
                    w = (data[i + 7] << 8) | data[i + 8]
                    return f"{w}x{h}"
                i += 2 + ((data[i + 2] << 8) | data[i + 3])
        except IndexError:
            pass
        return "?"

    async def send_camera_photo(self, uin: int, data: bytes) -> bool:
        """Снимок с камеры телефона — в чат. True, если ушёл."""
        contact = self.storage.contact_by_uin(uin)
        if contact is None or contact.peer_id in BOT_PEERS:
            return False
        try:
            message_id = await self.side_for(contact.peer_id).send_photo(
                contact.peer_id, data, topic_id=contact.topic_id)
        except Exception as exc:
            log.exception("снимок в чат «%s» не ушёл", contact.title)
            await self.reply(contact, f"Снимок не отправлен: {type(exc).__name__}")
            return False
        log.info("снимок с камеры → «%s»: %s, %d КБ, номер %s",
                 contact.title, self.jpeg_size(data), len(data) // 1024, message_id)
        await self.reply(contact, "[фото] отправлено")
        return True

    async def fetch_video(self, uin: int, attach: str, rotate: str = "auto",
                          segment: int = 0) -> bytes | None:
        """Кусок ролика для TeleMotoMax — 3GP под плеер телефона.

        Ролик качается и перекодируется только по запросу клиента; тем же
        ffmpeg и с тем же кодеком, что страница !render, но короче. segment —
        какой кусок по счёту: телефон смотрит длинный ролик по video_seconds
        и просит следующий кнопкой «Дальше»."""
        contact = self.storage.contact_by_uin(uin)
        kind, _, ident = attach.partition(":")
        if contact is None or kind != "video" or not ident.isdigit():
            return None
        if self.tmm("video_seconds") <= 0:
            return None
        transcoder = self._transcoder(self.tmm("video_seconds"))
        if self.oscar.session and self.oscar.session.media.get("bart_parts16"):
            transcoder.timeout = max(transcoder.timeout, min(3600, self.tmm("video_seconds")) * 2)
        if not transcoder.available:
            log.warning("ролик для «%s»: ffmpeg %r не найден", contact.title, self.cfg.render_ffmpeg)
            return None
        raw = await self.side_for(contact.peer_id).video_bytes(
            contact.peer_id, int(ident), self.cfg.render_source_max_mb * 1024 * 1024)
        if not raw:
            return None
        os.makedirs(self.cfg.render_dir, exist_ok=True)
        # Боком или нет: «always»/«never» — как сказал телефон; «auto» —
        # только если профиль это разрешает и исходник широкий (портретный
        # ролик или кружок на вертикальном экране и так смотрятся как надо).
        if rotate == "always":
            transcoder.video_rotate = True
        elif rotate == "never":
            transcoder.video_rotate = False
        elif transcoder.video_rotate:
            size = await transcoder.probe_size(raw)
            transcoder.video_rotate = bool(size and size[0] > size[1])
            log.info("ролик для «%s»: исходник %s — %s", contact.title,
                     f"{size[0]}×{size[1]}" if size else "размер неизвестен",
                     "широкий, кладу боком" if transcoder.video_rotate else "боком не кладу")
        seconds = self.tmm("video_seconds")
        start = max(0, int(segment)) * seconds
        data = await transcoder.convert(raw, "video", start=start)
        if data:
            log.info("ролик для «%s» готов: %s, %d КБ", contact.title,
                     f"секунды {start}–{start + seconds}" if start else f"первые {seconds} с",
                     len(data) // 1024)
        elif start:
            log.info("ролик для «%s»: с секунды %d ничего не вышло — видимо, конец",
                     contact.title, start)
        return data

    def video_link(self, uin: int, attach: str) -> str:
        if self.videos is None:
            return ""
        contact = self.storage.contact_by_uin(uin)
        if contact is None:
            return ""
        path = self.videos.register(uin, attach, contact.title, self.browser_video_spec())
        return self.web_url(path) if path else ""

    def audio_link(self, uin: int, attach: str) -> str:
        path = self.audio.register(uin, attach) if self.audio else ""
        return self.web_url(path) if path else ""

    async def fetch_browser_audio(self, uin: int, attach: str) -> tuple[str, bytes] | None:
        contact = self.storage.contact_by_uin(uin)
        kind, _, ident = attach.partition(":")
        if contact is None or kind != "audio" or not ident.isdigit():
            return None
        return await self.side_for(contact.peer_id).file_bytes(
            contact.peer_id, int(ident), self.cfg.render_source_max_mb * 1024 * 1024, audio_only=True)

    def browser_video_spec(self) -> VideoSpec:
        return VideoSpec(self.cfg.render_ffmpeg, self.cfg.render_video_seconds,
                         self.cfg.render_timeout, self.tmm("video_codec"),
                         self.tmm("video_kbps"), self.cfg.render_video_fps,
                         self.tmm("video_width"), self.tmm("video_height"),
                         self.tmm("video_rotate"))

    async def fetch_browser_video(self, uin: int, attach: str) -> bytes | None:
        contact = self.storage.contact_by_uin(uin)
        kind, _, ident = attach.partition(":")
        if contact is None or kind != "video" or not ident.isdigit():
            return None
        return await self.side_for(contact.peer_id).video_bytes(
            contact.peer_id, int(ident), self.cfg.render_source_max_mb * 1024 * 1024)

    async def fetch_history(self, uin: int, count: int,
                            offset: int = 0) -> tuple[list[tuple[str, str, bool, int, int]], bool] | None:
        """История чата для TeleMotoMax — то же, что !last, но не в переписку,
        а на отдельный экран. Каждое сообщение — строка и вложение
        («photo:<номер>» или пусто), чтобы фото из истории тоже открывались.

        offset — сколько сообщений телефон уже показал: следующая пачка
        берётся старее них. Вместе со списком возвращаем, осталось ли ещё
        что листать. Курсор именно счётчиком, а не номером сообщения: у
        Telegram это номер, у MAX — время, и общего у них нет.
        """
        contact = self.storage.contact_by_uin(uin)
        if contact is None or contact.peer_id == ASSISTANT_PEER or (contact.peer_id == CODEX_PEER and not self.codex_history):
            return None
        items, more = await self._history_page(contact, count, offset)
        out: list[tuple[str, str, bool, int, int]] = []
        for i in items:
            line = self._history_line(i)
            if self.cfg.emoji_to_text:
                line = emoji.to_text(line)
            thread_uin = await self._thread_uin(contact, i.thread) if i.thread else 0
            out.append((line, i.attachment, i.outgoing,
                        thread_uin, self.quote_reference(uin, i.source_id or i.msg_id)
                        if self.quote_supported(uin) else 0))
        log.info("история «%s» для TeleMotoMax: %d сообщений%s, с фото %d%s",
                 contact.title, len(items),
                 f" (пропущено свежих {offset})" if offset else "",
                 sum(1 for row in out if row[1]), ", есть ещё" if more else "")
        return out, more

    @staticmethod
    def _history_line(item: history.HistoryItem) -> str:
        return f"[{item.when.astimezone():%d.%m %H:%M}] {item.who}: {item.text}"

    async def _history_page(self, contact: Contact, count: int, offset: int):
        if contact.peer_id == ASSISTANT_PEER:
            return [], False
        unavailable = "" if contact.peer_id == CODEX_PEER else self.network_error(contact.peer_id)
        if unavailable:
            raise ConnectionError(unavailable)
        count = min(count or 20, self.cfg.history_limit)
        cap = max(self.cfg.history_limit, self.tmm("history_max"))
        # На одно сообщение больше, чем нужно: по нему и видно, осталось ли
        # что листать дальше.
        want = min(offset + count + 1, cap)
        grouped = getattr(self.oscar.session, "photo_albums", True)
        if contact.peer_id == CODEX_PEER:
            items = self.codex_history.history(want, grouped) if self.codex_history else []
        else:
            side = self.side_for(contact.peer_id)
            options = {}
            if side is self.telegram and not grouped:
                options["group_photos"] = False  # this phone counts individual photos in its offset
            items = await side.history(contact.peer_id, want, None, cap, contact.topic_id, **options)
            if side is self.max:
                # A MAX message can fill several phone rows. Apply the phone's
                # offset to those rows while keeping their shared upstream ID.
                limit = history.MAX_ALBUM_PHOTOS if grouped else 1
                rows = []
                for item in items:
                    members = history.album_members(item.attach)
                    if len(members) > limit:
                        for i, part in enumerate(history.album_parts(members, limit)):
                            source = history.photo_quote_source(members[i * limit], continuation=i > 0)
                            rows.append(replace(item, attach=part, source_id=str(source),
                                                text=item.text if i == 0 else "[фото]"))
                    else:
                        rows.append(item)
                items = rows[-want:]
        # items идут от старых к новым: нужное окно — то, что старее уже
        # показанных, и не длиннее пачки.
        end = max(0, len(items) - offset)
        start = max(0, end - count)
        more = start > 0
        return items[start:end], more

    async def _thread_uin(self, contact: Contact, topic_id: int) -> int:
        """UIN обсуждения под сообщением чата — телефон откроет его историю.
        Обсуждению, которого на телефоне ещё нет, заводится контакт."""
        known = self.storage.contact_by_peer(contact.peer_id, topic_id)
        if known is not None:
            return known.uin
        title = await self.topic_title(contact.peer_id, topic_id) or f"Обсуждение {topic_id}"
        uin = self.storage.uin_for_peer(contact.peer_id, kind="chat",
                                        title=title[:self.cfg.alias_max_chars],
                                        group_name=contact.title[:self.cfg.alias_max_chars],
                                        position=9999, topic_id=topic_id,
                                        muted=int(contact.muted))
        self._reload_roster()
        return uin

    def icon_hash(self, uin: int) -> bytes | None:
        """Примета аватарки для блока сведений о контакте."""
        return self.avatars.hash_of(uin) if self.avatars else None

    async def avatar(self, uin: int) -> tuple[bytes, bytes] | None:
        """Аватарка по запросу телефона: берём из кэша или тянем из Telegram."""
        if self.avatars is None:
            return None
        ready = self.avatars.cached(uin)
        if ready is not None:
            return ready
        contact = self.storage.contact_by_uin(uin)
        if contact is None or self.avatars.hash_of(uin) is None:
            return None
        raw = await self.side_for(contact.peer_id).avatar(contact.peer_id)
        if raw is None:
            return None
        got = self.avatars.store(uin, raw)
        if got is not None:
            log.info("аватарка чата %r готова: %d байт", contact.title, len(got[1]))
        return got

    async def refresh_roster(self, network: str | None = None) -> None:
        """Каждая сеть обновляет свой список; отказ не удаляет её чаты."""
        sides = self._sides()
        names = [network] if network is not None else list(self.active)

        async def fetch(name):
            owner = self._network_tasks.get(name)
            if not self.active[name] or name not in sides:
                return name, owner, []
            if self._running and name not in self._network_ready:
                return name, owner, None
            try:
                rows = await asyncio.wait_for(sides[name].dialogs(), NETWORK_ROSTER_TIMEOUT)
            except Exception:
                log.warning("список чатов %s не получен — оставляю прежний", NET_TITLES[name],
                            exc_info=True)
                rows = None
            return name, owner, rows

        async def update(name):
            name, owner, rows = await fetch(name)
            async with self._roster_lock:
                if self._stopping:
                    return
                if not self.active[name]:
                    rows = []
                elif self._running and (name not in self._network_ready
                                        or owner is not self._network_tasks.get(name)):
                    rows = None
                await self._apply_roster({name: rows})

        # Данные каждой сети применяются, как только она ответила: даже
        # зависший Telegram не задерживает новые чаты и статусы MAX/eXpress.
        await asyncio.gather(*(update(name) for name in names))

    async def _apply_roster(self, snapshots: dict) -> None:
        dialogs = []
        for name, rows in snapshots.items():
            if rows is None:
                continue
            dialogs.extend(rows)
        for d in dialogs:
            favourite = int(d.pinned or d.title.strip().lower() in self.cfg.favourites)
            uin = self.storage.uin_for_peer(d.peer_id, kind=d.kind, title=d.title,
                                            group_name=d.group_name,
                                            position=d.position - NET_CODES[self.network_of(d.peer_id)] * MAX_ROSTER_SLOTS,
                                            favourite=favourite, topic_id=d.topic_id,
                                            muted=int(d.muted))
            self._unread[(d.peer_id, d.topic_id)] = d.unread
            if getattr(d, "read_inbox", 0):
                await self.on_inbox_read(d.peer_id, d.read_inbox, d.topic_id)
            if self.avatars is not None:
                self.avatars.remember(uin, d.photo_id)
            self._statuses[uin] = STATUS_CODES.get(d.status, C.STATUS_ONLINE)
        present = [d.peer_id for d in dialogs]
        # Не запрошенные и недоступные сети сохраняют уже известные чаты.
        present += [c.peer_id for c in self.storage.contacts_all()
                    if c.peer_id not in BOT_PEERS
                    and snapshots.get(self._network_key(c.peer_id)) is None]
        if self.assistant is not None:
            # Контакт Claude — не из Telegram, но в списке наравне со всеми:
            # избранный, чтобы roster_limit его не вытеснил.
            uin = self.storage.uin_for_peer(ASSISTANT_PEER, kind="bot",
                                            title=self.cfg.assistant_title,
                                            group_name=self.cfg.assistant_group,
                                            position=-1, favourite=1)
            self._statuses[uin] = C.STATUS_ONLINE
            present.append(ASSISTANT_PEER)
        if self.codex is not None:
            uin = self.storage.uin_for_peer(CODEX_PEER, kind="bot",
                                           title=self.cfg.codex_title, group_name=self.cfg.codex_group,
                                           position=-2, favourite=1)
            self._statuses[uin] = C.STATUS_ONLINE
            present.append(CODEX_PEER)
        # Чаты, которых больше нет в Telegram, убираем из контакт-листа.
        gone = self.storage.mark_missing(present)
        # Форум разложен на темы — отдельный контакт «всего форума» лишний.
        # Такой заводился, пока сообщения из «General» считались обычными.
        # У eXpress иначе: обсуждения живут рядом с чатом, и сам чат — тоже
        # собеседник, его не трогаем.
        forums = {d.peer_id for d in dialogs if d.topic_id and not is_express_peer(d.peer_id)}
        gone += self.storage.mark_forum_shells(forums)
        for contact in gone:
            log.info("чат %r исчез из %s — убираю из списка", contact.title,
                     self.network_of(contact.peer_id))
            self._statuses[contact.uin] = C.STATUS_OFFLINE
            self._shown[contact.uin] = C.STATUS_OFFLINE
            await self.oscar.notify_status(contact.uin, C.STATUS_OFFLINE)

        self._reload_roster()
        if self.avatars is not None:
            with_photo = sum(1 for c in self._roster if self.avatars.hash_of(c.uin))
            log.debug("аватарки: примета есть у %d из %d чатов в списке",
                     with_photo, len(self._roster))
        total = len(self.storage.contacts())
        if (self.cfg.roster_limit or self.cfg.max_roster_limit) and total > len(self._roster):
            log.debug("в контакт-лист телефона идут %d чатов из %d (roster_limit); "
                     "остальные приходят как сообщения и находятся поиском",
                     len(self._roster), total)
            if self.cfg.background_groups:
                shown = {c.uin for c in self._roster}
                left = sum(1 for c in self.storage.contacts()
                           if c.uin not in shown
                           and c.group_name.strip().lower() in self.cfg.background_groups)
                log.debug("из фоновых групп отложено %d чатов — появятся, когда напишут",
                         left)
        online = sum(1 for c in self._roster
                     if (c.peer_id in BOT_PEERS or not self._running
                         or self._network_key(c.peer_id) in self._network_ready)
                     and self.status_of(c.uin) != C.STATUS_OFFLINE)
        log.debug("контакт-лист: %d чатов, из них в сети %d", len(self._roster), online)
        # Статусы шлём после сборки списка: и настоящие обновления из Telegram,
        # и подмену для тех, от кого сообщения сейчас не доходят. Снятый на
        # десктопе мьют иначе доехал бы до телефона только со сменой статуса.
        await self.refresh_shown_statuses()

    async def _refresh_loop(self) -> None:
        while True:
            await asyncio.sleep(ROSTER_REFRESH_SECONDS)
            try:
                await self.refresh_roster()
                if self.photos is not None:
                    self.photos.cleanup()
                if self.render is not None:
                    self.render.cleanup()
                if self.videos is not None:
                    self.videos.cleanup()
                if self.audio is not None:
                    self.audio.cleanup()
            except Exception:
                log.exception("не удалось обновить контакт-лист")

    # --- маршрутизация --------------------------------------------------

    def deleted_chat(self, peer: int | None, message_id: int) -> tuple[int, int] | None:
        # Non-channel Telegram deletions carry only an account-wide ID.
        # Channel IDs, MAX IDs and topic-local references may coincide.
        matches = [(p, t) for p, t in self.storage.message_chats(message_id)
                   if self._network_key(p) == "telegram" and p not in BOT_PEERS
                   and (p == peer if peer is not None else p > -10**12)]
        if len(matches) == 1:
            return matches[0]
        if peer is not None and not matches:
            uins = self.storage.uins_for_peer(peer)
            if len(uins) == 1 and self.storage.contact_by_peer(peer, 0):
                return peer, 0
        return None

    async def on_telegram_message(self, peer_id: int, sender: str, text: str,
                                  ts: int = 0, topic_id: int = 0, attach: str = "",
                                  mention: bool = False, always: bool = False,
                                  message_id: int | str = 0, source_ts: int = 0, outgoing: bool = False) -> bool:
        """Возвращает True, если сообщение ушло телефону (или встало в очередь).

        По этому Telegram-сторона решает, помечать ли его прочитанным:
        отброшенное по статусу телефон не видел, значит и читать его нечем.
        """
        if not text:
            return False
        mirror_to = self.oscar.session if outgoing and self.oscar.online else None
        contact = self.storage.contact_by_peer(peer_id, topic_id)
        if not topic_id and (contact is None or contact.gone):
            # Сообщение без темы из чата, который у нас разложен на темы, —
            # это тема «General»: её сообщения приходят без заголовка темы.
            general = self.storage.contact_by_peer(peer_id, GENERAL_TOPIC)
            if general is not None:
                contact, topic_id = general, GENERAL_TOPIC
        if contact is not None and contact.hidden:
            log.debug("чат %r убран с телефона — сообщение не доставляю", contact.title)
            if ts:
                self.storage.note_delivered(peer_id, ts, topic_id, message_id)
            return False
        if contact is None:
            title, kind = await self.side_for(peer_id).title_for(peer_id)
            if topic_id:
                # Новая тема форума: сам форум становится группой контактов,
                # название темы спрашиваем у Telegram (MAX тем не знает).
                group = title[:self.cfg.alias_max_chars]
                title = await self.topic_title(peer_id, topic_id) or f"Тема {topic_id}"
                kind = "chat"
            else:
                group = self.group_for(peer_id, kind)
            uin = self.storage.uin_for_peer(
                peer_id, kind=kind, title=title, group_name=group,
                position=9999, topic_id=topic_id)
            self._reload_roster()
            log.info("новый чат %r получил UIN %d (появится в списке после перевхода)", title, uin)
        else:
            uin = contact.uin
        # Статус в Jimm решает, что доставлять, а что оставить в Telegram.
        contact = self.storage.contact_by_uin(uin)
        if sender and not outgoing:
            text = f"{sender}: {text}"
        if self.cfg.emoji_to_text:
            text = emoji.to_text(text)
        name = f"«{contact.title}» ({uin})" if contact else f"UIN {uin}"

        # Сообщение пришло — значит набор закончен.
        await self.stop_typing(uin)
        if self.storage.message_processed(uin, message_id):
            log.debug("повтор сообщения %s в %s — уже обработано", message_id, name)
            return False

        if outgoing:
            # The owner has already seen this on another device. A late provider event or
            # a session change during name/typing lookup must not replay it on the next login.
            if (mirror_to is None or self.oscar.session is not mirror_to or not self.oscar.online
                    or (ts and ts < getattr(mirror_to, "ready_at", 0))):
                self.storage.note_delivered(peer_id, ts, topic_id, message_id)
                return False
            always = False  # Only an incoming call or a phone request needs durable forced delivery.

        # Статус в Jimm решает, что доставлять, а что придержать или пропустить.
        net = self.network_of(peer_id)
        mention = mention and self.cfg.mentions_through
        # Звонок приходит всегда: ни мьют, ни статус его не останавливают.
        # Until a phone connects, its private quiet list is unknown. Keep
        # potential matches in the bounded queue; sift_pending applies the
        # actual client's list before anything is sent. Do not mark these
        # undecided messages read in the source messenger.
        allowed = contact is None or always or self._allows_contact(contact, mention)
        deferred_mute = not allowed and self._allows_contact(contact, mention, defer_offline=True)
        if not allowed and not deferred_mute:
            why = (f"заглушён в {net}" if contact.muted
                   else f"режим «{policy.MODE_NAMES[self.mode]}»")
            # Отсеянных бывает много (заглушённые каналы шумят), поэтому
            # уровень этих строк выбирается настройкой.
            level = logging.INFO if self.cfg.log_filtered else logging.DEBUG
            if policy.holds(self.mode):
                self.storage.hold(uin, text, ts or int(time.time()),
                                  self.cfg.offline_queue_per_chat, message_id, attach, source_ts, outgoing)
                log.log(level, "из %s: %s — придержано до смены статуса (%s)", net, name, why)
            else:
                log.log(level, "из %s: %s — не доставляю (%s)", net, name, why)
            log.debug("из %s: %s: %s", net, name, text[:300])
            if ts:
                self.storage.note_delivered(peer_id, ts, topic_id, message_id)
            return False
        accepted = await self.oscar.deliver(uin, text, forced=always, ts=ts, attach=attach,
                                           mention=mention, message_id=message_id, source_ts=source_ts, outgoing=outgoing)
        if accepted:
            log.log(logging.DEBUG if deferred_mute else logging.INFO,
                    "из %s: %s → в очередь телефону, %d симв.%s%s", net, name, len(text),
                    ", звонок" if always else ", упоминание" if mention else "",
                    "" if self.oscar.online else " (телефон не в сети)")
            log.debug("из %s: %s: %s", net, name, text[:300])
        # Отмечаем даже то, что легло в очередь: оно уже сохранено в базе,
        # и при следующем запуске догружать его повторно не нужно.
        if accepted and ts and not is_change(message_id):
            self.storage.note_delivered(peer_id, ts, topic_id)
        return accepted and not deferred_mute

    async def on_telegram_status(self, peer_id: int, status: str) -> None:
        contact = self.storage.contact_by_peer(peer_id)
        if contact is None:
            return
        code = STATUS_CODES.get(status, C.STATUS_ONLINE)
        if self._statuses.get(contact.uin) == code:
            return
        self._statuses[contact.uin] = code
        log.debug("статус Telegram: «%s» теперь %s", contact.title, status)

        # На телефон уходит не сам статус, а то, что должно быть видно:
        # у отфильтрованных чатов он подменён на «не беспокоить».
        shown = self.status_of(contact.uin)
        if self._shown.get(contact.uin) != shown:
            self._shown[contact.uin] = shown
            await self.oscar.notify_status(contact.uin, shown)

    async def on_telegram_typing(self, peer_id: int, active: bool) -> None:
        """Собеседник набирает сообщение — покажем это на телефоне."""
        contact = self.storage.contact_by_peer(peer_id)
        if contact is None:
            return
        if not active:
            await self.stop_typing(contact.uin, "собеседник закончил")
            return
        if self._quiet_contact(contact) or not self._allows_contact(contact):
            log.debug("Telegram: в чате «%s» печатают, но чат отсеян — не показываю",
                      contact.title)
            return

        old = self._typing.pop(contact.uin, None)
        now = time.time()
        # Telegram повторяет «печатает» каждые несколько секунд. Телефону
        # каждый такой повтор — отдельное уведомление со звуком, поэтому
        # шлём начало, а продления только продлевают показ; повторять их
        # телефону можно, но не чаще, чем раз в typing_repeat секунд
        # (0 — не повторять вовсе).
        repeat = self.cfg.typing_repeat
        send = True
        if old is None:
            log.debug("«%s» печатает — показываю на телефоне", contact.title)
        else:
            old.cancel()
            since = now - self._typing_sent.get(contact.uin, 0.0)
            send = repeat > 0 and since >= repeat
            log.debug("«%s» всё ещё печатает%s", contact.title,
                      "" if send else " (телефону не повторяю)")
        if send:
            self._typing_sent[contact.uin] = now
            await self.oscar.notify_typing(contact.uin, True)
        self._typing[contact.uin] = asyncio.create_task(self._typing_expiry(contact.uin))

    async def _typing_expiry(self, uin: int) -> None:
        """Снимает «печатает», если из Telegram давно ничего не приходило."""
        try:
            await asyncio.sleep(TYPING_TIMEOUT)
        except asyncio.CancelledError:
            return
        self._typing.pop(uin, None)
        self._typing_sent.pop(uin, None)
        contact = self._by_uin.get(uin) or self.storage.contact_by_uin(uin)
        log.debug("«%s» перестал печатать — гашу по молчанию (%d с)",
                 contact.title if contact else uin, TYPING_TIMEOUT)
        await self.oscar.notify_typing(uin, False)

    async def stop_typing(self, uin: int, why: str = "пришло сообщение") -> None:
        """Гасит индикатор сразу — клиент сам этого не делает."""
        task = self._typing.pop(uin, None)
        self._typing_sent.pop(uin, None)
        if task is None:
            return
        task.cancel()
        contact = self._by_uin.get(uin) or self.storage.contact_by_uin(uin)
        log.debug("«%s» перестал печатать — %s", contact.title if contact else uin, why)
        await self.oscar.notify_typing(uin, False)

    async def on_telegram_read(self, peer_id: int, max_id: int) -> None:
        """Telegram/MAX/eXpress: подтвердить основной чат и его темы."""
        for uin in self.storage.uins_for_peer(peer_id):
            log.debug("%s: в чате %s прочитано до %d", self.network_of(peer_id),
                      self.oscar.name_of(uin), max_id)
            await self.oscar.confirm_read(uin, max_id)

    async def on_inbox_read(self, peer_id: int, mark: int,
                            topic_id: int | None = None) -> None:
        """Our incoming messages were read elsewhere while the phone was offline."""
        if self.oscar.online:
            return
        pending, held = self.storage.drop_read_inbox(
            peer_id, mark, by_id=self._network_key(peer_id) == "telegram", topic_id=topic_id)
        if pending or held:
            log.info("%s: прочитано на другом устройстве — убрано из очереди %d, "
                     "из придержанных %d (чат %s%s)", self.network_of(peer_id),
                     pending, held, peer_id, f", тема {topic_id}" if topic_id else "")

    async def on_phone_privacy(self, uin: int, muted: bool) -> None:
        """Списки видимости в клиенте управляют уведомлениями Telegram.

        «В невид. список» заглушает чат, «В видим. список» возвращает ему
        голос — то же самое, что выключить уведомления в самом Telegram.
        Во всех статусах, кроме «свободен для беседы», это сразу решает,
        дойдут ли от чата сообщения.
        """
        contact = self.storage.contact_by_uin(uin)
        if contact is None:
            log.warning("список видимости для неизвестного UIN %d", uin)
            return
        if contact.peer_id in BOT_PEERS or bool(contact.muted) == muted:
            return

        if not await self.side_for(contact.peer_id).set_muted(contact.peer_id, muted):
            await self.reply(contact, f"Не получилось изменить уведомления в {self.network_of(contact.peer_id)}")
            return

        self.storage.set_muted(contact.uin, muted)
        self._reload_roster()
        log.info("чат %r %s в %s", contact.title,
                 "заглушён" if muted else "снова со звуком", self.network_of(contact.peer_id))

        shown = self.status_of(contact.uin)
        if self._shown.get(contact.uin) != shown:
            self._shown[contact.uin] = shown
            await self.oscar.notify_status(contact.uin, shown)

    async def on_phone_remove(self, uin: int, revoke: bool) -> None:
        """Удаление контакта с телефона.

        «Удалить» убирает чат у себя, «Удалиться из его КЛ» — ещё и у
        собеседника. Обе операции необратимы, поэтому каждая закрывается
        своей настройкой, а сделанное записывается в журнал.
        """
        contact = self.storage.contact_by_uin(uin)
        if contact is None:
            log.warning("просьба удалить неизвестный UIN %d", uin)
            return
        if contact.peer_id in BOT_PEERS:
            await self.reply(contact, f"Контакт {contact.title} выключается в настройках моста, "
                                      "а не удалением контакта.")
            return

        if contact.topic_id:
            # Удалить тему в Telegram нельзя — такой операции там нет.
            # Зато можно убрать её с телефона: из контакт-листа она уйдёт,
            # а сообщения из неё перестанут доходить.
            await self.reply(contact,
                             "Удаление тем форума в Telegram не поддерживается. "
                             "Убрал тему из контакт-листа, сообщения из неё "
                             "приходить не будут.")
            self.storage.set_hidden(contact.uin)
            self._reload_roster()
            await self.oscar.notify_status(contact.uin, C.STATUS_OFFLINE)
            log.info("тема %r убрана с телефона (в Telegram осталась)", contact.title)
            return

        allowed = self.cfg.allow_delete_revoke if revoke else self.cfg.allow_delete
        if not allowed:
            setting = "allow_delete_revoke" if revoke else "allow_delete"
            log.warning("удаление чата %r запрещено настройкой %s",
                        contact.title, setting)
            await self.reply(contact, f"Удаление запрещено настройкой {setting}")
            return

        log.warning("удаляю чат %r%s", contact.title,
                    " у обеих сторон" if revoke else "")
        if not await self.side_for(contact.peer_id).delete_chat(contact.peer_id, revoke):
            await self.reply(contact, f"Не получилось удалить чат в {self.network_of(contact.peer_id)}")
            return

        # Из контакт-листа чат уходит при следующем входе; запись остаётся,
        # чтобы за ним сохранился прежний UIN, если он вернётся.
        self.storage.mark_gone(contact.uin)
        self._reload_roster()
        await self.oscar.notify_status(contact.uin, C.STATUS_OFFLINE)
        log.info("чат %r удалён%s", contact.title,
                 " у обеих сторон" if revoke else "")

    async def on_phone_typing(self, uin: int, active: bool) -> None:
        """Владелец печатает в Jimm — передаём в Telegram."""
        contact = self.storage.contact_by_uin(uin)
        if contact is not None and contact.peer_id not in BOT_PEERS:
            log.debug("телефон %s в чате «%s»", "печатает" if active else "перестал печатать",
                     contact.title)
            await self.side_for(contact.peer_id).set_typing(contact.peer_id, active)

    def quote_supported(self, uin: int) -> bool:
        """Whether this contact has upstream message IDs the phone can quote."""
        contact = self.storage.contact_by_uin(uin)
        return bool(contact and contact.peer_id != ASSISTANT_PEER
                    and (contact.peer_id != CODEX_PEER or self.codex_history is not None))

    def quote_reference(self, uin: int, source: int | str) -> int:
        if is_change(source):
            if source.startswith("delete:"):
                return 0
            source = source.split(":")[1]
        ref = self.storage.quote_reference(uin, source)
        if ref < MAX_ALIAS_FLOOR and not (isinstance(source, str) and "/" in source):
            return ref
        contact = self.storage.contact_by_uin(uin)
        if contact and is_max_peer(contact.peer_id):
            ids = history.photo_ids(str(source))
            if ids and 0 < ids[0] < 2**64:
                parent, photo = ids
                key = str(parent) if photo is None else f"{parent}/{photo}"
                return self.storage.mapped_quote_reference(uin, key, upper=True)
        return ref

    async def on_phone_quote(self, target_uin: int, source_uin: int, message_id: int) -> str:
        target = self.storage.contact_by_uin(target_uin)
        source = self.storage.contact_by_uin(source_uin)
        if not target or not source or ASSISTANT_PEER in (source.peer_id, target.peer_id):
            return "Цитирование недоступно в этом чате."
        to_codex = target.peer_id == CODEX_PEER
        from_codex = source.peer_id == CODEX_PEER
        if (to_codex or from_codex) and self.codex is None:
            return "Контакт Codex выключен в настройках моста."
        source_network = "codex" if from_codex else self._network_key(source.peer_id)
        target_network = "codex" if to_codex else self._network_key(target.peer_id)
        source_side = getattr(self, source_network)
        target_side = getattr(self, target_network)
        if source_side is None or target_side is None:
            return "Сеть выключена. Включите её в настройках."
        unavailable = "" if from_codex else self.network_error(source.peer_id)
        if not unavailable and not to_codex:
            unavailable = self.network_error(target.peer_id)
        if unavailable:
            return unavailable
        show_copy = getattr(self.oscar.session, "outgoing_copies", False)
        network_name = "Codex" if from_codex else NET_TITLES[source_network]
        header = f"Цитировано из {network_name}, чат «{source.title}»:\n"

        async def record_sent(sent, text, kind=""):
            if not show_copy or not sent:
                return
            ident = getattr(sent, "message_id", sent)
            number = message_number(ident) if target_network == "express" else ident
            attach = getattr(sent, "attach", "")
            if not attach and kind in ("photo", "video", "voice", "audio", "file"):
                attach = f"{kind}:{number}"
            try:
                await self.oscar.deliver(target.uin, text, forced=True, message_id=ident, attach=attach, outgoing=True)
            except sqlite3.Error:
                # The upstream has accepted the message; a retry would send it twice.
                log.exception("цитата отправлена в «%s», копию не удалось записать в очередь", target.title)

        try:
            if source_network == "max":
                message_id = self.storage.max_quote_source(source_uin, message_id)
            elif source_network == "express":
                message_id = self.storage.quote_source(source_uin, message_id)
            if not message_id:
                return "Ссылка на сообщение устарела. Обновите историю исходного чата."
            if source_network == target_network and not to_codex:
                if source_network == "express":
                    sent = await source_side.quote(target.peer_id, source.peer_id, message_id,
                                                   target.topic_id, source.topic_id)
                else:
                    sent = await source_side.quote(target.peer_id, source.peer_id, message_id, target.topic_id)
                await record_sent(sent, header + (getattr(sent, "text", "") or "[пересланное сообщение]"),
                                  getattr(sent, "kind", ""))
            else:
                options = {}
                if to_codex and source_network == "telegram":
                    options["group_photos"] = getattr(self.oscar.session, "photo_albums", False)
                content = (self.codex_history.quote_content(message_id) if from_codex else
                           await source_side.quote_content(source.peer_id, message_id, source.topic_id, **options))
                if content is None or not (content.text or content.media):
                    return "Исходное сообщение недоступно: оно удалено или пересылка запрещена."
                if to_codex and any(m.kind not in ("photo", "file") for m in content.media):
                    return "В Codex можно цитировать текст и фотографии. В сообщении есть другое вложение."
                sent = None
                with tempfile.TemporaryDirectory(prefix="bridge-quote-") as folder:
                    files = await content.download(folder, self.cfg.render_source_max_mb * 1024 * 1024)
                    if to_codex:
                        with ExitStack() as inputs:
                            images = await self.codex.stage_quote_images([path for _, path, _ in files], inputs)
                            limit = history.MAX_ALBUM_PHOTOS
                            for start in range(0, max(len(files), 1), limit):
                                group = files[start:start + limit]
                                body = header + (content.text if start == 0 else "")
                                if group:
                                    label = "[фото]" if len(group) == 1 else f"[фото: {len(group)}]"
                                    body = body.rstrip() + "\n" + label
                                pictures = ((name, Path(path).read_bytes()) for _, path, name in group)
                                mid, attach = self.codex_history.add(target.uin, body, True, pictures)
                                if show_copy:
                                    await self.oscar.deliver(target.uin, body, forced=True, attach=attach,
                                                             message_id=mid, outgoing=True)
                            task = self._start_assistant(target, header + content.text, quote_images=images)
                            # A queued turn can be cancelled even before its coroutine starts.
                            owned = inputs.pop_all()
                            task.add_done_callback(lambda _: owned.close())
                        log.info("цитата из «%s» в Codex принята, фото: %d", source.title, len(images))
                        return ""
                    in_caption = bool(files) and utf16_size(header + content.text) <= 1024
                    caption = header + content.text if in_caption else header
                    for index, (media, path, name) in enumerate(files):
                        sent = await target_side.send_quote_media(
                            target.peer_id, path, media.kind, name,
                            caption if index == 0 else header, target.topic_id)
                        if not sent:
                            raise QuoteError("Не удалось отправить вложение цитаты.")
                        await record_sent(sent, (caption if index == 0 else header).rstrip() +
                                          "\n[" + name + "]", media.kind)
                    if content.text and not in_caption:
                        for part in text_parts(content.text, header):
                            sent = await target_side.send(target.peer_id, part, target.topic_id, plain=True)
                            if not sent:
                                raise QuoteError("Не удалось отправить текст цитаты.")
                            await record_sent(sent, part)
            if not sent:
                return "Сообщение не удалось процитировать. Возможно, оно удалено или пересылка запрещена."
            log.info("цитирование %s из %s в %s: %s → %s", message_id, source.title, target.title,
                     source_network, target_network)
            return ""
        except errors.FloodWaitError as exc:
            return f"Цитирование: Telegram просит подождать {exc.seconds} с."
        except QuoteError as exc:
            return str(exc)
        except Exception:
            log.exception("не удалось процитировать %s из %s в %s", message_id, source.title, target.title)
            return "Сообщение не удалось процитировать. Возможно, оно удалено или пересылка запрещена."

    async def on_phone_message(self, uin: int, text: str, reply_to: int = 0) -> int | None:
        """Возвращает номер отправленного сообщения в Telegram либо None."""
        contact = self.storage.contact_by_uin(uin)
        if contact is None:
            log.warning("сообщение на неизвестный UIN %d", uin)
            return None

        if reply_to and contact.peer_id in BOT_PEERS:
            await self.reply(contact, "Эта служба не поддерживает ответы на сообщения.")
            return None
        if contact.peer_id in BOT_PEERS:
            # Галочку телефону — сразу, ответ придёт отдельным сообщением,
            # когда бот закончит думать.
            receipt = -1
            if contact.peer_id == CODEX_PEER and self.codex_history:
                mid, _ = self.codex_history.add(contact.uin, text, True)
                receipt = history.SentMessage(-1, mid)
            self._start_assistant(contact, text)
            return receipt

        command = None if reply_to else history.parse(text)
        if command is not None:
            await self.run_command(contact, command)
            return -1          # команда обработана, номера сообщения нет
        unavailable = self.network_error(contact.peer_id)
        if unavailable:
            await self.reply(contact, unavailable)
            return None
        if self.cfg.text_to_emoji:
            text = emoji.to_emoji(text)
        try:
            side = self.side_for(contact.peer_id)
            if reply_to:
                source = reply_to
                if is_max_peer(contact.peer_id):
                    source = self.storage.max_quote_source(uin, reply_to)
                elif is_express_peer(contact.peer_id):
                    source = self.storage.quote_source(uin, reply_to)
                message_id = (await side.send(contact.peer_id, text, contact.topic_id, reply_to=source)
                              if source else None)
                if not message_id:
                    await self.reply(contact, "Ответ не отправлен. Исходное сообщение недоступно.")
                    return None
            else:
                message_id = await side.send(contact.peer_id, text, contact.topic_id)
            log.info("-> %s: %d симв.", contact.title, len(text))
            log.debug("-> %s: %s", contact.title, text[:200])
            return message_id
        except errors.FloodWaitError as exc:
            log.warning("Telegram просит подождать %d с (чат %r)", exc.seconds, contact.title)
            await self.reply(contact, f"Не отправлено: Telegram просит подождать {exc.seconds} с")
            return None
        except Exception as exc:
            log.exception("не удалось отправить в чат %r", contact.title)
            await self.reply(contact, f"Не отправлено в {self.network_of(contact.peer_id)}: {type(exc).__name__}")
            return None

    def _start_assistant(self, contact: Contact, text: str, *, quote_images: list[str] | None = None) -> asyncio.Task:
        task = asyncio.create_task(self.ask_assistant(contact, text, quote_images=quote_images))
        self._background.add(task)
        task.add_done_callback(self._background.discard)
        return task

    async def ask_assistant(self, contact: Contact, text: str, *, quote_images: list[str] | None = None) -> None:
        """Вопрос одному из ботов: пока он думает, на телефоне «печатает»."""
        bot = self.bot_for(contact.peer_id)
        if bot is None:
            name = "Codex" if contact.peer_id == CODEX_PEER else "Claude"
            await self.reply(contact, f"Контакт {name} выключен в настройках моста")
            return
        stripped = text.strip()
        if stripped.lower() in ("!reset", "!сброс"):
            bot.reset()
            await self.reply(contact, "Разговор забыт, начнём заново.")
            return
        if stripped.lower() == "!help":
            product = "Codex CLI" if contact.peer_id == CODEX_PEER else "Claude Code"
            help_text = f"Это {product}: просто пишите вопрос. !reset — начать разговор заново."
            if contact.peer_id == CODEX_PEER and self.codex.sandbox != "read-only":
                help_text += " На V8 можно попросить файл и выбрать у ответа «Скачать файл»."
            await self.reply(contact, help_text)
            return
        if not stripped:
            return
        file_mb = 0
        if contact.peer_id == CODEX_PEER:
            # Берём профиль до ожидания своей очереди: телефон может отключиться.
            file_mb = int(self.tmm("file_max_mb"))
            if file_mb <= 0:
                file_mb = self.cfg.render_source_max_mb or Config.render_source_max_mb
        # Следующий запрос Codex может писать файл с тем же именем. Удерживаем
        # очередь до сохранения всех вложений этого ответа в истории моста.
        async with self._codex_turn if contact.peer_id == CODEX_PEER else nullcontext():
            await self._answer_assistant(contact, stripped, bot, quote_images, file_mb)

    async def _answer_assistant(self, contact: Contact, text: str, bot: Assistant,
                                quote_images: list[str] | None, file_mb: int) -> None:
        name = "Codex" if contact.peer_id == CODEX_PEER else "Claude"
        log.info("вопрос %s от телефона: %d симв.", name, len(text))
        log.debug("вопрос %s: %s", name, text[:300])
        await self.oscar.notify_typing(contact.uin, True)
        try:
            if quote_images is None:
                answer = await bot.ask(text)
            else:
                answer = await bot.ask(text, quote_images=quote_images)
            reply_images = bot.take_images()
            reply_files = bot.take_files() if contact.peer_id == CODEX_PEER else ()
        except AssistantError as exc:
            log.warning("%s не ответил: %s", name, exc)
            await self.reply(contact, f"{name} не ответил: {exc}")
            return
        except Exception as exc:
            log.warning("%s не ответил: %s: %s", name, type(exc).__name__, str(exc)[:200])
            await self.reply(contact, f"{name} не ответил: {type(exc).__name__}")
            return
        else:
            log.info("ответ %s: %d симв.", name, len(answer))
            log.debug("ответ %s: %s", name, answer[:300])
            if contact.peer_id == CODEX_PEER:
                await self.reply(contact, answer)
            else:
                await self.reply(contact, emoji.to_text(answer) if self.cfg.emoji_to_text else answer)
            # Картинки, которые бот сохранил, — следом, фотографиями: телефон
            # попросит каждую по токену, и мост ужмёт её под экран.
            for number, filename in reply_images:
                log.info("%s прислал картинку %s (№%d)", name, filename, number)
                body = f"[фото] {os.path.splitext(filename)[0]}"
                if contact.peer_id == CODEX_PEER:
                    data = bot.photo_bytes(number, maximum=self.cfg.render_source_max_mb * 1024 * 1024)
                    if data:
                        mid, attach = self.codex_history.add(contact.uin, body, False, [(filename, data)])
                        await self.oscar.deliver(contact.uin, body, forced=True, attach=attach, message_id=mid)
                    else:
                        await self.reply(contact, body + " — файл недоступен или превышает лимит вложений.")
                else:
                    await self.oscar.deliver(contact.uin, body, forced=True, attach=f"photo:{number}")
            for source in reply_files:
                body = f"[файл] {source.name}"
                if source.size == 0:
                    await self.reply(contact, f"{body} — файл пуст.")
                    continue
                if source.size > file_mb * 1024 * 1024:
                    await self.reply(contact, f"{body} — превышает лимит {file_mb} МБ.")
                    continue
                data = bot.file_bytes(source, maximum=file_mb * 1024 * 1024)
                if data is None:
                    await self.reply(contact, f"{body} — не удалось прочитать готовый файл.")
                    continue
                mid, attach = self.codex_history.add_file(contact.uin, source.name, data, text=body)
                await self.oscar.deliver(contact.uin, body, forced=True, attach=attach, message_id=mid)
        finally:
            await self.oscar.notify_typing(contact.uin, False)

    async def catch_up(self, network: str | None = None) -> None:
        """Догружает в очередь то, что пришло, пока мост не работал.

        Берём только чаты с непрочитанным. Граничную секунду читаем целиком:
        одинаковое время не означает один и тот же ID. Повторы событий и
        догрузки отсеиваются по сохранённым ID в той же транзакции, что очередь.
        """
        if not self.cfg.catch_up:
            return
        self._reload_roster()          # отметки «доставлено» берём свежими
        wanted = [c for c in self._roster
                  if c.last_ts > 0 and self._unread.get((c.peer_id, c.topic_id), 0) > 0
                  and c.peer_id not in BOT_PEERS
                  and self.active[self._network_key(c.peer_id)]
                  and (network is None or self._network_key(c.peer_id) == network)
                  and (not self._running or self._network_key(c.peer_id) in self._network_ready)]
        if not wanted:
            return
        # Чаты опрашиваются разом, по нескольку за раз: по одному это
        # секунда-другая на чат, и на десятке непрочитанных мост «поднимался»
        # почти минуту. Больше CATCH_UP_AT_ONCE сразу не просим — у Telegram
        # свои пределы на частоту запросов.
        started = time.monotonic()
        gate = asyncio.Semaphore(CATCH_UP_AT_ONCE)

        async def fetch(contact):
            async with gate:
                try:
                    return contact, await self.side_for(contact.peer_id).missed(
                        contact.peer_id, contact.last_ts,
                        self.cfg.offline_queue_per_chat, contact.topic_id)
                except Exception:
                    log.exception("не удалось догрузить чат %r", contact.title)
                    return contact, []

        total = 0
        for contact, missed in await asyncio.gather(*(fetch(c) for c in wanted)):
            for message in missed:
                ts, sender, text = message.ts, message.sender, message.text
                if sender:
                    text = f"{sender}: {text}"
                if self.cfg.emoji_to_text:
                    text = emoji.to_text(text)
                if not self.storage.queue(
                        contact.uin, text, self.cfg.offline_queue_per_chat,
                        forced=message.always, ts=ts, attach=message.attach,
                        mention=message.mention and self.cfg.mentions_through,
                        message_id=message.message_id, source_ts=message.source_ts):
                    continue
                self.storage.note_delivered(contact.peer_id, ts, contact.topic_id)
                total += 1
        log.info("догружено %d пропущенных сообщений из %d чатов за %.1f с",
                 total, len(wanted), time.monotonic() - started)

    async def run_command(self, contact: Contact, command: history.Command) -> None:
        """Выполняет команду, набранную в окне чата на телефоне."""
        log.info("команда !%s%s от телефона в чате «%s»", command.name,
                 f" {command.count}" if command.count else "", contact.title)
        if command.name == "help":
            await self.reply(contact, history.HELP)
            return
        if command.error:
            await self.reply(contact, command.error)
            return

        if command.name == "fav":
            await self.toggle_favourite(contact)
            return

        if command.name == "photo":
            await self.send_photos(contact, command.count or 1)
            return

        if command.name == "render":
            await self.send_render(contact, command.count)
            return

        since = None if command.count else history.since_midnight()
        cap = self.cfg.history_limit
        try:
            items = await self.side_for(contact.peer_id).history(contact.peer_id, command.count, since, cap,
                                                contact.topic_id)
        except Exception:
            log.exception("не удалось получить историю чата %r", contact.title)
            await self.reply(contact, "Не получилось загрузить историю")
            return

        if not items:
            await self.reply(contact, "За сегодня сообщений нет" if since
                             else "Сообщений нет")
            return

        if self.cfg.emoji_to_text:
            items = [history.HistoryItem(i.when, i.who, emoji.to_text(i.text))
                     for i in items]

        blocks = history.format_items(items, self.cfg.max_message_chars)
        log.info("история %r: %d сообщений в %d частях", contact.title,
                 len(items), len(blocks))
        for block in blocks:
            await self.oscar.deliver(contact.uin, block, forced=True)
        if len(items) >= cap:
            await self.reply(contact, f"Показаны последние {cap} — это предел (history_limit)")

    async def toggle_favourite(self, contact: Contact) -> None:
        """Команда !fav: помечает чат избранным или снимает отметку."""
        value = self.storage.toggle_favourite(contact.uin)
        if value is None:
            await self.reply(contact, "Этот чат мне неизвестен")
            return
        self._reload_roster()

        if contact.kind in ("user", "bot"):
            note = " (на личные чаты это не влияет — они приходят всегда)"
        else:
            note = (" — сообщения будут приходить и в статусе «в сети»" if value
                    else " — в статусе «в сети» сообщения приходить не будут")
        await self.reply(contact,
                         f"{contact.title}: {'в избранном' if value else 'не в избранном'}{note}")
        log.info("чат %r %s избранным", contact.title, "стал" if value else "перестал быть")

    async def send_photos(self, contact: Contact, count: int) -> None:
        """Отдаёт последние фотографии чата ссылками на свой мини-сервер."""
        if self.photos is None or self.photo_server is None:
            await self.reply(contact, "Передача фото выключена в настройках моста")
            return

        count = min(count, self.cfg.photos_per_request)
        try:
            photos = await self.side_for(contact.peer_id).last_photos(contact.peer_id, count, contact.topic_id)
        except Exception:
            log.exception("не удалось получить фотографии чата %r", contact.title)
            await self.reply(contact, "Не получилось загрузить фотографии")
            return
        if not photos:
            await self.reply(contact, "Фотографий в этом чате нет")
            return

        sent = 0
        for raw, caption in photos:
            photo = self.photos.convert(raw, caption)
            if photo is None:
                continue
            link = self.photo_url(photo.token)
            line = f"{link} ({photo.size // 1024 or 1} КБ)"
            if caption:
                text = emoji.to_text(caption) if self.cfg.emoji_to_text else caption
                line = f"{text}\n{line}"
            await self.oscar.deliver(contact.uin, line, forced=True, url=link)
            sent += 1
        if not sent:
            await self.reply(contact, "Не получилось подготовить фото")

    async def send_render(self, contact: Contact, count: int | None) -> None:
        """Команда !render: собирает переписку в страницу для браузера телефона.

        Как и !last, без числа берёт сегодняшние сообщения, с числом — столько
        последних. Ссылка одна на всю страницу и живёт ограниченное время.
        """
        if self.render is None or self.photo_server is None:
            await self.reply(contact, "Сборка страницы выключена в настройках моста")
            return

        cap = self.cfg.render_messages
        if count and count > cap:
            await self.reply(contact, f"Больше {cap} сообщений за раз не соберу (render.messages)")
            count = cap
        since = None if count else history.since_midnight()
        try:
            rows = await self.side_for(contact.peer_id).render_items(
                contact.peer_id, count, since, cap, contact.topic_id,
                self.cfg.render_source_max_mb * 1024 * 1024)
        except Exception:
            log.exception("не удалось собрать сообщения чата %r", contact.title)
            await self.reply(contact, "Не получилось загрузить сообщения")
            return

        if not rows:
            await self.reply(contact, "За сегодня сообщений нет" if since
                             else "Сообщений нет")
            return

        items = [Item(when=r["when"], who=r["who"],
                      text=emoji.to_text(r["text"]) if self.cfg.emoji_to_text else r["text"],
                      mine=r["mine"], kind=r["kind"], raw=r.get("raw"),
                      fetch=r.get("fetch"), thumb=r.get("thumb"),
                      seconds=r["seconds"], name=r["name"])
                 for r in rows]
        attachments = sum(1 for i in items if i.kind)
        await self.reply(contact, f"Собираю {len(items)} сообщений"
                         + (f", вложений {attachments} — это займёт время…"
                            if attachments else "…"))

        last_note = time.time()

        async def progress(done: int, total: int) -> None:
            # На GPRS минуты тишины пугают — но и трещать на каждое вложение
            # незачем: отчёт не чаще раза в двадцать секунд.
            nonlocal last_note
            if done < total and time.time() - last_note > 20:
                last_note = time.time()
                await self.reply(contact, f"Готово {done} из {total} вложений…")

        page = await self.render.build(contact.title, items, progress)
        if page is None:
            await self.reply(contact, "Не получилось собрать страницу")
            return

        minutes = self.cfg.render_ttl_minutes
        note = f", ссылка живёт {minutes} мин" if minutes > 0 else ""
        link = self.web_url(page.path)
        # Ссылка идёт и текстом, и отдельным полем: по полю клиент печатает
        # её своей строкой, по тексту — добавляет в меню «Открыть ссылку».
        await self.reply(contact,
                         f"{link}\n{len(items)} сообщений, "
                         f"{len(page.assets)} вложений{note}", url=link)

    def web_url(self, path: str) -> str:
        """Полный адрес на мини-сервере: public_url, если задан, иначе хост и порт.

        При включённом пароле в ссылку добавляется токен сеанса: открывший её
        телефон пароля не вводит, а дальше страница проносит токен сама. Сам
        пароль в ссылку не попадает — он ушёл бы открытым текстом по OSCAR и
        остался бы в истории клиента.
        """
        if self.cfg.photos_public_url:
            base = self.cfg.photos_public_url
        else:
            host = self.cfg.photos_public_host or self.cfg.bos_host or "127.0.0.1"
            port = "" if self.cfg.photos_port == 80 else f":{self.cfg.photos_port}"
            base = f"http://{host}{port}"
        token = ""
        if self.cfg.photos_link_session and self.cfg.photos_password:
            token = getattr(self.photo_server, "session_token", lambda: "")()
        # Токен — в начале пути, чтобы адрес кончался расширением файла: старый
        # браузер определяет тип файла по концу адреса.
        return base + (f"/s/{token}" if token else "") + path

    def photo_url(self, token: str) -> str:
        return self.web_url(f"/p/{token}.jpg")

    async def reply(self, contact: Contact, text: str, url: str = "") -> None:
        """Служебный ответ моста — приходит от того же контакта.

        Такие сообщения — ответ на команду с телефона, поэтому доставляются
        при любом статусе, даже в «не беспокоить».

        С непустым url ответ уходит URL-сообщением: клиент печатает ссылку
        отдельной строкой и даёт открыть её браузером телефона.
        """
        log.debug("ответ телефону в чат «%s»: %s", contact.title, text[:300])
        if contact.peer_id == CODEX_PEER and self.codex_history:
            mid, _ = self.codex_history.add(contact.uin, text, False)
            await self.oscar.deliver(contact.uin, emoji.to_text(text) if self.cfg.emoji_to_text else text,
                                     forced=True, url=url, message_id=mid)
            return
        await self.oscar.deliver(contact.uin, text, forced=True, url=url)

    # --- запуск ---------------------------------------------------------

    async def run(self) -> None:
        self._running = True
        # Пока сети подключаются, отдаём сохранённые чаты с отметкой сбоя.
        # Порт OSCAR и HTTP не ждут ни Telegram, ни загрузки страницы eXpress.
        await self.refresh_roster()
        await self.oscar.start()
        if self.photo_server is not None:
            await self.photo_server.start()
        # Уборка при старте: снимки старше срока и страницы, осиротевшие после
        # прошлого запуска. Что убрали — пишут сами модули.
        if self.photos is not None:
            self.photos.cleanup()
        if self.render is not None:
            self.render.cleanup()
        self._refresh_task = asyncio.create_task(self._refresh_loop())
        for name in self._sides():
            if self.active[name]:
                self._start_network(name)
            else:
                log.info("%s выключен с телефона — не запускаю до включения", NET_TITLES[name])
        log.info("мост готов, ждём подключения Jimm")
        await self._closed.wait()

    def _start_network(self, name: str) -> None:
        task = self._network_tasks.get(name)
        if self._stopping or (task is not None and not task.done()):
            return
        self._network_tasks[name] = asyncio.create_task(self._keep_network(name),
                                                       name=f"bridge-{name}")

    async def _stop_network(self, name: str, side) -> None:
        try:
            await asyncio.wait_for(side.stop(), NETWORK_STOP_TIMEOUT)
        except Exception:
            log.warning("%s: не удалось полностью закрыть сторону", NET_TITLES[name], exc_info=True)

    async def _keep_network(self, name: str) -> None:
        """У каждой сети свой запуск, остановка и срок повторной попытки."""
        side = self._sides()[name]
        minutes = self.cfg.network_retry_minutes
        while not self._stopping and self.active[name]:
            catch_up = None
            try:
                await asyncio.wait_for(side.start(), NETWORK_START_TIMEOUT)
                self._network_ready.add(name)
                log.info("%s подключён — обновляю его чаты и догружаю пропущенное", NET_TITLES[name])
                await self.refresh_roster(name)
                catch_up = asyncio.create_task(self._catch_up_network(name), name=f"catch-up-{name}")
                await side.wait_disconnected()
                if not self._stopping and self.active[name]:
                    raise ConnectionError("соединение завершилось")
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling() or self._stopping or not self.active[name]:
                    raise
                # Отменился внутренний клиент, а не цикл/остановка моста.
                log.warning("%s: задача клиента завершилась — повтор подключения через %g мин",
                            NET_TITLES[name], minutes)
            except DEAD_SESSION as exc:
                log.error("Telegram аннулировал сессию (%s); войдите заново: ./run.py login. "
                          "Остальные сети продолжают работать; повтор через %g мин",
                          type(exc).__name__, minutes)
            except Exception as exc:
                detail = (str(exc).splitlines() or [type(exc).__name__])[0][:400]
                log.warning("%s недоступен: %s — повтор подключения через %g мин",
                            NET_TITLES[name], detail, minutes)
            finally:
                self._network_ready.discard(name)
                if not self._stopping:
                    try:
                        await self.refresh_shown_statuses()
                    except Exception:
                        log.exception("не удалось показать отключение %s", NET_TITLES[name])
                if catch_up is not None:
                    catch_up.cancel()
                    await asyncio.gather(catch_up, return_exceptions=True)
                # Не оставляем браузер с заблокированным профилем или старый
                # клиент/задачи MAX после неудачной попытки запуска.
                await self._stop_network(name, side)
            if not self._stopping and self.active[name]:
                await asyncio.sleep(minutes * 60)

    async def _resolve_old_mirrors(self) -> None:
        resolved = False
        for peer, ids in self._old_mirrors.items():
            for start in range(0, len(ids), 100):
                batch = ids[start:start + 100]
                try:
                    own = await asyncio.wait_for(self.telegram.outgoing_ids(peer, batch), timeout=8)
                except Exception as exc:
                    # Keep ambiguous legacy rows until Telegram can identify the sender.
                    log.debug("не удалось уточнить направление старой очереди Telegram: %s", type(exc).__name__)
                    break
                self.storage.resolve_legacy_mirrors(peer, batch, own)
                resolved = True
                self.oscar.wake_sender()
        # Offline read events and queue limits may also have removed candidates.
        self._old_mirrors = self.storage.legacy_mirrors()
        if resolved and policy.releases(self.mode):
            await self.release_held()

    async def _catch_up_network(self, name: str) -> None:
        try:
            if name == "telegram" and self._old_mirrors:
                await self._resolve_old_mirrors()
            await self.catch_up(name)
            while name == "telegram" and self._old_mirrors:
                await asyncio.sleep(ROSTER_REFRESH_SECONDS)
                await self._resolve_old_mirrors()
        except Exception:
            log.exception("%s: не удалось догрузить пропущенное", NET_TITLES[name])

    async def close(self) -> None:
        async with self._close_lock:
            if self._closed.is_set():
                return
            self._stopping = True
            # Все задачи, в том числе старт, ожидание повтора и догрузка,
            # заканчиваются до закрытия сетей и базы.
            tasks = set(self._network_tasks.values()) | self._background | set(self._typing.values())
            if self._refresh_task is not None:
                tasks.add(self._refresh_task)
            tasks.discard(asyncio.current_task())
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if self.codex and self.codex.podman:
                await self.codex.podman.close()
            self._network_tasks.clear()
            self._network_ready.clear()
            self._typing.clear()
            if self.photo_server is not None:
                await self.photo_server.stop()
            await self.oscar.stop()
            await asyncio.gather(*(self._stop_network(name, side)
                                   for name, side in self._sides().items()))
            self.storage.close()
            self._closed.set()
