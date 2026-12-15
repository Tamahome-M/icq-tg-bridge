"""Сторона MAX (max.ru): вход в аккаунт, чаты одной группой, приём и
отправка сообщений.

Официального API для пользовательского аккаунта у MAX нет — работаем через
библиотеку PyMax (maxapi-python), которая говорит с сервером тем же
протоколом, что и приложение. Протокол может смениться без предупреждения,
поэтому всё, что берём из библиотеки, обёрнуто и переживает отсутствие
поля или метода: в худшем случае чат останется без подробностей, но мост
не упадёт.

Чаты MAX живут в мосту под своими номерами со сдвигом MAX_BASE: так они
не сталкиваются с номерами Telegram в одной базе, а по номеру сразу видно,
в какую сеть его отправлять.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import os
import time
import zlib
from types import SimpleNamespace
from typing import Awaitable, Callable

from ..phonebook import international_number
from ..updates import change_id, reply_text
from ..history import HistoryItem, MissedMessage, SentMessage, audio_filename, is_audio_file
from ..mentions import mentions_all
from ..quotes import QuoteContent, QuoteMedia, QuoteError, filename, check_size, save_bytes
from ..tg.client import Dialog, RECENTLY_SECONDS
from .diagnostics import connect_with_diagnostics

log = logging.getLogger("max")

# Сдвиг номеров чатов MAX в общей базе. У Telegram номера не длиннее
# четырнадцати знаков (каналы — -100 и десять-одиннадцать цифр). У MAX
# личные чаты нумеруются положительными числами, группы и каналы —
# отрицательными (порядка -2^46), поэтому сеть узнаётся по окну вокруг
# сдвига: всё в пределах MAX_BASE ± MAX_SPAN — из MAX.
MAX_BASE = 4_000_000_000_000_000
MAX_SPAN = 1_000_000_000_000_000

# Сколько страниц списка чатов запрашивать у сервера, не больше.
CHATS_PAGES = 20
# Чат с самим собой: у него номер 0 (me ^ me). В MAX он зовётся «Избранное»,
# но в контакт-листе телефона понятнее короткое «Я».
SAVED_TITLE = "Я"
# Кадры, в ответе на которые сервер присылает присутствие контактов, и
# кадры с описаниями чатов — в них же лежит признак «не беспокоить»,
# которого в модели PyMax нет.
OP_LOGIN2 = 8
OP_LOGIN = 19
OP_SYNC = 21
OP_CONFIG = 22
OP_CHAT_INFO = 48
OP_CHATS_LIST = 53
OP_NOTIF_CONFIG = 134
OP_NOTIF_CHAT = 135
CHAT_FRAMES = (OP_LOGIN2, OP_LOGIN, OP_SYNC, OP_CONFIG, OP_CHAT_INFO, OP_CHATS_LIST,
               OP_NOTIF_CONFIG, OP_NOTIF_CHAT)
# «Не беспокоить» — не свойство чата, а настройка профиля: в ответе на
# вход она лежит в config.chats[<id>].dontDisturbUntil (-1 — навсегда,
# иначе срок в миллисекундах), меняется опкодом CONFIG с тем же путём,
# а с других устройств приходит кадром NOTIF_CONFIG.
MUTE_KEY = "dontDisturbUntil"
MUTE_FOREVER = -1
START_TIMEOUT = 60

TAGS = {
    "PHOTO": "[фото]",
    "VIDEO": "[видео]",
    "AUDIO": "[голосовое]",
    "STICKER": "[стикер]",
    "CALL": "[звонок]",
    "POLL": "[опрос]",
    "CONTACT": "[контакт]",
    "CONTROL": "",
    "SHARE": "",
    "INLINE_KEYBOARD": "",
}
MEDIA_KINDS = {"PHOTO": "photo", "VIDEO": "video", "AUDIO": "voice", "FILE": "file"}


def to_peer(chat_id: int) -> int:
    chat_id = int(chat_id)
    if abs(chat_id) >= MAX_SPAN:
        raise ValueError(f"номер чата MAX {chat_id} не помещается в окно сети")
    return MAX_BASE + chat_id


def from_peer(peer_id: int) -> int:
    return int(peer_id) - MAX_BASE


def is_max_peer(peer_id: int) -> bool:
    return abs(int(peer_id) - MAX_BASE) < MAX_SPAN


def _seconds(value: int | None) -> int:
    """Время MAX приходит в миллисекундах; на всякий случай понимаем и секунды."""
    value = int(value or 0)
    return value // 1000 if value > 10_000_000_000 else value


def _attr(obj, name: str, default=None):
    value = obj.get(name, default) if isinstance(obj, dict) else getattr(obj, name, default)
    return default if value is None else value


def _enum_value(value) -> str:
    return str(getattr(value, "value", value) or "")


def _attachment_type(attach) -> str:
    return _enum_value(_attr(attach, "type", _attr(attach, "_type", ""))).upper()


def _file_mime(attach) -> str:
    return _attr(attach, "mime_type", "") or _attr(attach, "mimeType", "") or _attr(attach, "mime", "")


def _media_kind(attach) -> str:
    kind = MEDIA_KINDS.get(_attachment_type(attach), "")
    if kind == "file" and is_audio_file(_attr(attach, "name", ""), _file_mime(attach)):
        return "audio"
    return kind


def attachment_tag(attach) -> str:
    """Короткая пометка вложения, понятная старому клиенту."""
    kind = _attachment_type(attach)
    if kind == "FILE":
        name = _attr(attach, "name", "")
        label = "аудио" if _media_kind(attach) == "audio" else "файл"
        return f"[{label} {name}]" if name else f"[{label}]"
    if kind == "CONTACT":
        name = _attr(attach, "name", "") or " ".join(
            x for x in (_attr(attach, "first_name", ""), _attr(attach, "last_name", "")) if x)
        return f"[контакт {name}]" if name else "[контакт]"
    if kind in TAGS:
        return TAGS[kind]
    return "[вложение]"


def forward_content(msg):
    link = _attr(msg, "link")
    if not _attr(msg, "attaches") and _enum_value(_attr(link, "type", "")).upper() == "FORWARD":
        return _attr(link, "message") or msg
    return msg


def _photo_id(attach):
    return _attr(attach, "photo_id", _attr(attach, "photoId"))


def _photo_url(attach) -> str:
    return _attr(attach, "base_url", _attr(attach, "baseUrl", ""))


def _caption(msg, content) -> str:
    return (_attr(msg, "text") or _attr(content, "text") or "").strip()


def _media_attachments(content) -> list:
    return [(kind, attach) for attach in _attr(content, "attaches", [])
            if (kind := _media_kind(attach))]


def with_reply(msg, text: str) -> str:
    link = _attr(msg, "link")
    if not text or _enum_value(_attr(link, "type", "")).upper() != "REPLY":
        return text
    source = _attr(link, "message")
    number = _attr(source, "id", _attr(link, "messageId"))
    preview = describe_message(source) if source else ""
    return reply_text(text, preview, number=number)


def message_content(msg) -> tuple[str, str, str]:
    """Текст, тип и сохраняемый адрес вложения. У всех фото MAX один ID сообщения."""
    content = forward_content(msg)
    text = _caption(msg, content)
    media = _media_attachments(content)
    kind = media[0][0] if media else ""
    message_id = _attr(msg, "id", 0)
    address = f"{kind}:{message_id}" if kind and message_id else ""
    raw_tags = (attachment_tag(attach) for attach in _attr(content, "attaches", []))
    tags = list(dict.fromkeys(tag for tag in raw_tags if tag))
    if message_id and len(media) > 1 and all(k == "photo" for k, _ in media):
        ids = [_photo_id(photo) for _, photo in media]
        # Без ID нельзя безопасно открыть снимок после изменения порядка вложений.
        # В таком сообщении остаётся прежняя ссылка на первое фото.
        if all(type(i) is int for i in ids):
            kind = "album"
            address = "album:" + ",".join(f"{message_id}/{i}" for i in ids)
            tags[tags.index("[фото]")] = f"[фото: {len(ids)}]"
    if text:
        tags.append(text)
    return " ".join(tags), kind, address


def describe_message(msg) -> str:
    return message_content(msg)[0]


def media_kind(msg) -> str:
    return message_content(msg)[1]


def presence_name(presence) -> str:
    """«online» / «away» / «offline» по времени последней активности.

    Присутствие приходит и объектом (из события), и словарём (из сырого
    кадра входа) — читаем оба вида."""
    if isinstance(presence, dict):
        seen, status = presence.get("seen"), presence.get("status")
    else:
        seen, status = _attr(presence, "seen", 0), _attr(presence, "status", None)
    seen = _seconds(seen)
    if not seen:
        return "online" if status else "offline"
    ago = time.time() - seen
    if ago < 60:
        return "online"
    if ago < RECENTLY_SECONDS:
        return "away"
    return "offline"


def _patch_pymax_models() -> None:
    """Совместимость с форматами реакций и стикеров, которые присылает MAX."""
    try:
        from pymax.types.events import ReactionUpdateEvent
        # В 2.4.1 указан str, хотя MAX присылает ID сообщения числом.
        field = ReactionUpdateEvent.model_fields.get("message_id")
        if field is not None and field.annotation is str:
            field.annotation = int | str
            ReactionUpdateEvent.model_rebuild(force=True)
    except Exception:
        log.debug("модель реакций PyMax не поправилась", exc_info=True)

    from pymax.types.domain import StickerAttachment

    field = StickerAttachment.model_fields.get("time")
    if field is None or not field.is_required() or field.annotation is not int:
        return
    from pymax.types.domain import Chat, LoginResponse, Message
    from pymax.types.events import MessageDeleteEvent

    # В PyMax 2.4.1 и 2.5.0 метка самого стикера обязательна, хотя MAX
    # иногда её опускает. У сообщения есть своя отдельная метка времени.
    old_default = field.default
    field.annotation = int | None
    field.default = None
    try:
        # Pydantic кэширует схемы вложенных моделей при импорте.
        for model in (StickerAttachment, Message, Chat, LoginResponse, MessageDeleteEvent):
            model.model_rebuild(force=True)
    except Exception:
        # При повторном подключении снова попытаться пересобрать все схемы.
        field.annotation = int
        field.default = old_default
        raise


class NoConsoleCode:
    """Под службой SMS-код спросить не у кого: вход делается заранее."""

    async def get_code(self, phone: str) -> str:
        raise RuntimeError("аккаунт MAX не авторизован — выполните: python3 run.py login max")

    async def get_password(self, hint: str | None = None) -> str:
        raise RuntimeError("аккаунт MAX просит пароль — выполните: python3 run.py login max")


class MaxSide:
    def __init__(self, cfg, on_message: Callable[[int, str, str, int, int], Awaitable[bool]],
                 on_status: Callable[[int, str], Awaitable[None]] | None = None,
                 on_typing: Callable[[int, bool], Awaitable[None]] | None = None,
                 on_read: Callable[[int, int], Awaitable[None]] | None = None,
                 client=None, *, on_inbox_read: Callable[..., Awaitable[None]] | None = None,
                 phone_online: Callable[[], bool] | None = None):
        self.cfg = cfg
        self.on_message = on_message
        self.on_status = on_status
        self.on_typing = on_typing
        self.on_read = on_read
        self.on_inbox_read = on_inbox_read
        self.phone_online = phone_online
        self.client = client              # подмена для проверок
        self.me_id: int = 0
        self._task: asyncio.Task | None = None
        self._started = asyncio.Event()
        self._chats: dict[int, object] = {}
        self._users: dict[int, object] = {}
        self._dialog_phones = {}
        self._own_ids: dict[tuple[int, int], float] = {}
        self._presence: dict[int, object] = {}     # user_id -> присутствие
        self._raw_chats: dict[int, dict] = {}      # chat_id -> чат как прислал сервер
        self._chat_config: dict[int, dict] = {}    # chat_id -> настройки профиля по чату
        self._http = None

    # --- запуск ---------------------------------------------------------

    def _make_client(self, interactive: bool):
        if not self.cfg.max_phone:
            raise RuntimeError("Для MAX укажите phone в секции [max]")
        try:
            from pymax import Client
        except ImportError as exc:
            raise RuntimeError("Для MAX нужна библиотека maxapi-python: "
                               ".venv/bin/python -m pip install -r requirements.txt") from exc
        from pymax.config import ExtraConfig
        kwargs = {}
        if not interactive:
            kwargs["sms_code_provider"] = NoConsoleCode()
            kwargs["password_provider"] = NoConsoleCode()
        work_dir = os.path.dirname(os.path.abspath(self.cfg.max_session)) or "."
        # Телеметрию в MAX не шлём: мосту она ни к чему, а лишний след — тем
        # более. Журнал библиотеки — своим уровнем, как у Telethon.
        # chats_sync=-1 — полная синхронизация при каждом входе: иначе сервер
        # отдаёт лишь чаты, изменившиеся с прошлого раза, и список пуст.
        # config_hash по умолчанию — чтобы сервер прислал настройки профиля
        # целиком (в них «не беспокоить» по чатам): с сохранённым хешем он
        # их опускает как неизменившиеся, и при старте мьюты не видны.
        from pymax.types.domain.sync import DEFAULT_CONFIG_HASH, SyncOverrides
        extra = ExtraConfig(telemetry=False, log_level=self.cfg.log_max_level,
                            sync=SyncOverrides(chats_sync=-1, config_hash=DEFAULT_CONFIG_HASH))
        _patch_pymax_models()
        return Client(phone=self.cfg.max_phone, work_dir=work_dir,
                      session_name=os.path.basename(self.cfg.max_session),
                      extra_config=extra, **kwargs)

    def _bind_handlers(self) -> None:
        client = self.client

        @client.on_start()
        async def _started(*_):
            self._on_started()

        @client.on_message()
        async def _message(message, *_):
            await self._on_new_message(message)

        if hasattr(client, "on_message_edit"):
            @client.on_message_edit()
            async def _edit(message, *_):
                await self._on_new_message(message, edited=True)

        if hasattr(client, "on_message_delete"):
            @client.on_message_delete()
            async def _deleted(event, *_):
                await self._on_delete(event)

        @client.on_typing()
        async def _typing(event, *_):
            await self._on_typing(event)

        @client.on_presence()
        async def _presence(event, *_):
            await self._on_presence(event)

        @client.on_message_read()
        async def _read(event, *_):
            await self._on_read(event)

        @client.on_raw()
        async def _raw(frame, *_):
            self._on_raw(frame)

        @client.on_disconnect()
        async def _gone(*args):
            log.warning("соединение с MAX потеряно%s", " — переподключаюсь" if
                        len(args) > 1 and args[1] else "")

    def _on_raw(self, frame) -> None:
        """Сырые кадры: присутствие контактов и описания чатов целиком.

        Модель PyMax отбрасывает и то и другое (присутствие — вовсе, у чата —
        признак «не беспокоить»), поэтому читаем кадр как прислал сервер."""
        if getattr(frame, "opcode", None) not in CHAT_FRAMES:
            return
        payload = getattr(frame, "payload", None)
        if not isinstance(payload, dict):
            return
        self._remember_raw_chats(payload)
        self._remember_chat_config(payload)
        got = payload.get("presence")
        if not got:
            return
        pairs = got.items() if isinstance(got, dict) else (
            (p.get("userId") or p.get("contactId"), p) for p in got if isinstance(p, dict))
        count = 0
        for user_id, info in pairs:
            try:
                self._presence[int(user_id)] = info
                count += 1
            except (TypeError, ValueError):
                continue
        sample = next(iter(self._presence.values()), None)
        log.debug("MAX: присутствие получено для %d контактов, например %r", count, sample)

    def _remember_raw_chats(self, payload: dict) -> None:
        chats = payload.get("chats")
        if not isinstance(chats, list):
            chats = [payload.get("chat")] if isinstance(payload.get("chat"), dict) else []
        fresh = 0
        for chat in chats:
            if not isinstance(chat, dict) or chat.get("id") is None:
                continue
            try:
                self._raw_chats[int(chat["id"])] = chat
            except (TypeError, ValueError):
                continue
            fresh += 1
        if fresh and log.isEnabledFor(logging.DEBUG):
            sample = next((c for c in chats if isinstance(c, dict)), {})
            log.debug("MAX: описаний чатов в кадре: %d; поля: %s; settings=%r options=%r",
                      fresh, sorted(sample.keys()), sample.get("settings"),
                      sample.get("options"))

    def _remember_chat_config(self, payload: dict) -> None:
        """Настройки профиля по чатам: config.chats при входе, settings.chats
        в ответе на своё изменение и в уведомлении с другого устройства."""
        chats = None
        for outer in ("config", "settings"):
            inner = payload.get(outer)
            if isinstance(inner, dict) and isinstance(inner.get("chats"), dict):
                chats = inner["chats"]
                break
        if chats is None and isinstance(payload.get("chats"), dict):
            chats = payload["chats"]
        if not chats:
            return
        fresh = 0
        for chat_id, settings in chats.items():
            if not isinstance(settings, dict):
                continue
            try:
                self._chat_config.setdefault(int(chat_id), {}).update(settings)
            except (TypeError, ValueError):
                continue
            fresh += 1
        if fresh:
            log.debug("MAX: настроек по чатам в кадре: %d, например %r",
                      fresh, next(iter(chats.values()), None))

    def is_muted(self, chat_id: int) -> bool:
        """«Не беспокоить» у чата: -1 — навсегда, иначе срок в миллисекундах."""
        until = self._chat_config.get(int(chat_id), {}).get(MUTE_KEY)
        if not isinstance(until, (int, float)) or until == 0:
            return False
        return until < 0 or until > int(time.time() * 1000)

    def _on_started(self) -> None:
        me = _attr(self.client, "me", None)
        contact = _attr(me, "contact", None)
        self.me_id = int(_attr(contact, "id", 0) or 0)
        log.info("вошли в MAX как %s (id=%s)", self._user_name(contact) or "?", self.me_id)
        self._started.set()

    async def start(self) -> None:
        if self.client is None:
            self.client = self._make_client(interactive=False)
        self._started.clear()
        self._bind_handlers()
        self._task = asyncio.create_task(connect_with_diagnostics(self.client.start), name="max-client")
        waiter = asyncio.create_task(self._started.wait())
        try:
            done, _ = await asyncio.wait({waiter, self._task}, timeout=START_TIMEOUT,
                                         return_when=asyncio.FIRST_COMPLETED)
            if self._task in done:
                exc = self._task.exception()
                raise RuntimeError(f"MAX не запустился: {exc}") if exc else \
                    RuntimeError("MAX не запустился: клиент завершился сразу")
            if waiter not in done:
                raise RuntimeError(f"MAX не ответил за {START_TIMEOUT} с")
        except (asyncio.CancelledError, Exception):
            await self.stop()
            raise
        finally:
            waiter.cancel()
            await asyncio.gather(waiter, return_exceptions=True)

    async def wait_disconnected(self) -> None:
        if self._task is not None:
            await self._task

    async def login(self) -> None:
        """Интерактивный вход: телефон из настроек, код из SMS, при необходимости пароль."""
        self.client = self._make_client(interactive=True)
        self._bind_handlers()
        await connect_with_diagnostics(self.client.connect)
        await asyncio.wait_for(self._started.wait(), START_TIMEOUT)
        log.info("авторизация в MAX завершена")
        await self.client.close()

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        client, self.client = self.client, None
        if client is not None:
            try:
                await client.close()
            except Exception:
                log.debug("MAX: клиент закрылся с ошибкой", exc_info=True)
        self._started.clear()
        http, self._http = self._http, None
        if http is not None:
            await http.close()

    # --- контакт-лист ---------------------------------------------------

    async def dialogs(self) -> list[Dialog]:
        chats = await self._all_chats()
        if self.cfg.max_contacts:
            chats += self._contact_chats()
        out: list[Dialog] = []
        phones = {}
        for position, chat in enumerate(chats):
            try:
                peer = to_peer(chat.id)
            except ValueError as exc:
                log.warning("MAX: пропускаю чат %r: %s", _attr(chat, "title", chat.id), exc)
                continue
            kind = self._kind(chat)
            title = await self._chat_title(chat, kind)
            photo = _attr(chat, "base_icon_url", "") or ""
            status = "online"               # у групп и каналов статуса нет
            if kind == "user":
                user = await self._peer_user(chat)
                photo = str(_attr(user, "photo_id", 0) or _attr(user, "base_url", "") or "")
                uid = int(_attr(user, "id", 0) or 0)
                if uid and uid != self.me_id and _attr(user, "phone", None):
                    phones[uid] = (title, _attr(user, "phone", None))
                status = self._status_of(uid)
            out.append(Dialog(
                peer, kind, title[:self.cfg.alias_max_chars],
                self.cfg.max_group, position,
                status=status, unread=int(_attr(chat, "new_messages", 0) or 0),
                pinned=False, muted=self.is_muted(chat.id),
                photo_id=zlib.crc32(photo.encode()) if photo else 0,
                read_inbox=int((_attr(chat, "participants", {}) or {}).get(self.me_id, 0) or 0)))
        self._dialog_phones = phones
        log.debug("MAX: получено %d чатов", len(out))
        return out

    def phonebook(self):
        people = self._dialog_phones.copy()
        for contact in _attr(self.client, "contacts", None) or []:
            uid = int(_attr(contact, "id", 0) or 0)
            if uid and uid != self.me_id:
                people[uid] = (self._user_name(contact), _attr(contact, "phone", None))
        return [(name, international_number(phone)) for name, phone in people.values()]

    def _status_of(self, user_id: int) -> str:
        """Статус человека по последнему известному присутствию; без данных —
        «не в сети», как и у стороны Telegram."""
        info = self._presence.get(user_id)
        return presence_name(info) if info is not None else "offline"

    async def _all_chats(self) -> list:
        """Все чаты: то, что пришло при входе, плюс список с сервера
        страницами — маркер каждой следующей страницы старше самой старой
        полученной."""
        found: dict[int, object] = {}
        for chat in _attr(self.client, "chats", None) or []:
            if _attr(chat, "id", None) is not None:
                found[int(chat.id)] = chat
        marker = None
        for _ in range(CHATS_PAGES):
            try:
                page = list(await self.client.fetch_chats(marker) or [])
            except Exception as exc:
                log.warning("MAX: список чатов не получен: %s", exc)
                break
            page = [c for c in page if _attr(c, "id", None) is not None]
            if not page:
                break
            for chat in page:
                found[int(chat.id)] = chat
            # Страница целиком из уже известных — дальше только старьё, которое
            # мы тоже хотим; останавливаемся, лишь когда маркер перестал сдвигаться.
            oldest = min(int(_attr(c, "last_event_time", 0) or 0) for c in page)
            if oldest <= 0 or (marker is not None and oldest >= marker):
                break
            marker = oldest - 1
        chats = sorted(found.values(), key=lambda c: -int(_attr(c, "last_event_time", 0) or 0))
        self._chats = {int(c.id): c for c in chats}
        return chats

    def _contact_chats(self) -> list:
        """Люди из адресной книги, с которыми переписки ещё нет.

        Номер личного чата в MAX считается без сервера — это XOR номеров
        собеседников, — так что такому контакту можно писать сразу: первое
        сообщение и заведёт переписку. Чат описываем сами и кладём в кэш,
        чтобы карточка и история работали как у настоящего."""
        if not self.me_id:
            return []
        out = []
        for user in _attr(self.client, "contacts", None) or []:
            uid = int(_attr(user, "id", 0) or 0)
            if not uid or uid == self.me_id:
                continue
            chat_id = uid ^ self.me_id
            if chat_id in self._chats:
                continue                    # переписка уже есть — она в списке
            self._users[uid] = user
            chat = SimpleNamespace(id=chat_id, type="DIALOG",
                                   participants={self.me_id: 1, uid: 1}, title=None,
                                   last_event_time=0, new_messages=0, base_icon_url="",
                                   description="", participants_count=2, link=None)
            self._chats[chat_id] = chat
            out.append(chat)
        if out:
            log.info("MAX: контактов без переписки — %d, тоже в список", len(out))
        return out

    def _kind(self, chat) -> str:
        kind = _enum_value(_attr(chat, "type", "")).upper()
        return {"DIALOG": "user", "CHAT": "chat", "CHANNEL": "channel"}.get(kind, "chat")

    async def _chat(self, chat_id: int):
        chat = self._chats.get(chat_id)
        if chat is None:
            try:
                chat = await self.client.get_chat(chat_id)
            except Exception as exc:
                log.debug("MAX: get_chat(%s) не удался: %s", chat_id, exc)
                chat = None
            if chat is not None:
                self._chats[chat_id] = chat
        return chat

    async def _peer_user(self, chat):
        """Собеседник личного чата: тот из участников, кто не мы."""
        others = [int(uid) for uid in (_attr(chat, "participants", {}) or {})
                  if int(uid) != self.me_id]
        if not others and self.me_id and _attr(chat, "id", None) is not None:
            # Участников может не быть в кратком объекте: номер личного чата —
            # это XOR номеров собеседников.
            others = [int(chat.id) ^ self.me_id]
        return await self._user(others[0]) if others else None

    async def _user(self, user_id: int):
        if user_id in self._users:
            return self._users[user_id]
        user = None
        try:
            user = self.client.get_cached_user(user_id)
        except Exception:
            user = None
        if user is None:
            try:
                user = await self.client.get_user(user_id)
            except Exception:
                user = None
        if user is not None:
            self._users[user_id] = user
        return user

    @staticmethod
    def _user_name(user) -> str:
        """Самое полное из имён контакта: у MAX их несколько (из профиля,
        из адресной книги), и первое бывает без фамилии — тогда две Татьяны
        в списке неотличимы."""
        if user is None:
            return ""
        best = ""
        for name in _attr(user, "names", []) or []:
            candidates = [
                (_attr(name, "name", "") or "").strip(),
                " ".join(x.strip() for x in (_attr(name, "first_name", "") or "",
                                             _attr(name, "last_name", "") or "") if x.strip()),
            ]
            for full in candidates:
                if len(full) > len(best):
                    best = full
        return best

    async def _chat_title(self, chat, kind: str) -> str:
        if kind == "user":
            if int(_attr(chat, "id", 0) or 0) == 0:
                return SAVED_TITLE        # чат с самим собой
            user = await self._peer_user(chat)
            name = self._user_name(user)
            if name:
                return name
        return (_attr(chat, "title", "") or "").strip() or f"MAX {chat.id}"

    async def title_for(self, peer_id: int) -> tuple[str, str]:
        chat = await self._chat(from_peer(peer_id))
        if chat is None:
            return f"MAX {from_peer(peer_id)}", "chat"
        kind = self._kind(chat)
        return await self._chat_title(chat, kind), kind

    # --- события --------------------------------------------------------

    async def _on_delete(self, event) -> None:
        chat_id = _attr(event, "chat_id")
        if chat_id is None:
            return
        for mid in dict.fromkeys(_attr(event, "message_ids", [])):
            if mid:
                await self.on_message(to_peer(int(chat_id)), "", f"[Удалено] Сообщение #{mid}",
                                      int(time.time()), 0, message_id=change_id(mid, deleted=True))

    async def _on_new_message(self, message, *, edited: bool = False) -> None:
        try:
            raw_chat_id = _attr(message, "chat_id")
            if raw_chat_id is None:
                return
            chat_id = int(raw_chat_id)  # zero is the valid Saved Messages chat
            sender_id = int(_attr(message, "sender", 0) or 0)
            ts = _seconds(_attr(message, "time", 0))
            mine = bool(self.me_id and sender_id == self.me_id)
            if mine:
                if self._own_ids.pop((chat_id, int(_attr(message, "id", 0) or 0)), None):
                    return                      # отправлено самим мостом
                if not self.cfg.mirror_outgoing:
                    return
            text, kind, attach = message_content(message)
            log.debug("событие MAX: сообщение %s в чате %s, %s",
                      _attr(message, "id", "?"), chat_id, kind or "текст")
            if not text:
                return
            chat = await self._chat(chat_id)
            private = chat is not None and self._kind(chat) == "user"
            sender = ""
            if mine:
                sender = "Я"
            elif self.cfg.show_sender_in_groups and not private:
                sender = self._user_name(await self._user(sender_id)) or ""
            text = with_reply(message, text)
            mid = _attr(message, "id", 0)
            if edited:
                if mid:
                    revision = _attr(message, "edited_at", _attr(message, "modified", 0))
                    await self.on_message(to_peer(chat_id), sender, "[Изменено] " + text,
                                          int(time.time()), 0, mention=not mine and self.mentions_me(message),
                                          message_id=change_id(mid, text=text, revision=revision))
                return
            shown = await self.on_message(to_peer(chat_id), sender, text, ts, 0, attach=attach,
                                          message_id=mid, source_ts=int(_attr(message, "time", 0) or 0),
                                          mention=not mine and self.mentions_me(message), outgoing=mine)
            if (self.cfg.mark_read and shown and not mine
                    and (self.phone_online is None or self.phone_online())):
                try:
                    await self.client.read_message(int(message.id), chat_id)
                except Exception:
                    log.debug("MAX: не удалось отметить прочитанным", exc_info=True)
        except Exception:
            log.exception("ошибка обработки входящего сообщения MAX")

    async def _on_typing(self, event) -> None:
        if self.on_typing is None:
            return
        chat_id = int(_attr(event, "chat_id", 0) or 0)
        user_id = int(_attr(event, "user_id", 0) or 0)
        if chat_id and user_id != self.me_id:
            await self.on_typing(to_peer(chat_id), True)

    async def _on_presence(self, event) -> None:
        if self.on_status is None or not self.me_id:
            return
        user_id = int(_attr(event, "user_id", 0) or 0)
        if not user_id or user_id == self.me_id:
            return
        # Присутствие приходит по человеку, а контакт у нас — личный чат с ним.
        presence = _attr(event, "presence", None)
        if presence is not None:
            self._presence[user_id] = presence
        chat_id = user_id ^ self.me_id
        await self.on_status(to_peer(chat_id), presence_name(presence))

    async def _on_read(self, event) -> None:
        raw_chat_id = _attr(event, "chat_id")
        user_id = int(_attr(event, "user_id", 0) or 0)
        if raw_chat_id is None or not user_id or _attr(event, "set_as_unread", False):
            return
        chat_id = int(raw_chat_id)
        mark = int(_attr(event, "mark", 0) or 0)
        if self.me_id and user_id == self.me_id:
            if self.on_inbox_read is not None:
                await self.on_inbox_read(to_peer(chat_id), mark)
            return
        # Отметка прочтения в MAX — время, а не номер сообщения; отправка
        # возвращает время сообщения тем же счётом, так что сравнение сходится.
        if self.on_read is not None:
            await self.on_read(to_peer(chat_id), mark)

    # --- сообщения ------------------------------------------------------

    def mentions_me(self, message) -> bool:
        if self.me_id and str(_attr(message, "sender", "")) == str(self.me_id):
            return False
        blocked = []
        for element in _attr(message, "elements", []) or []:
            kind = _enum_value(_attr(element, "type", "")).upper()
            # entityId сохраняется в дополнительных полях модели PyMax.
            if kind == "USER_MENTION":
                entity_id = _attr(element, "entity_id", _attr(element, "entityId", None))
                if self.me_id and str(entity_id) == str(self.me_id):
                    return True
            if kind in ("USER_MENTION", "LINK", "CODE", "MONOSPACED", "QUOTE"):
                offset = _attr(element, "from_", _attr(element, "from", None))
                length = _attr(element, "length", None)
                if isinstance(offset, int) and isinstance(length, int):
                    blocked.append((offset, length))
        return mentions_all(_attr(message, "text", ""), blocked)

    async def _quote_source(self, peer_id: int, message_id: int):
        chat_id = from_peer(peer_id)
        message = await self.client.get_message(chat_id, message_id)
        if str(_attr(message, "id", "")) != str(message_id):
            return None
        if _attr(message, "chat_id", chat_id) != chat_id:
            return None
        return message

    async def quote_text(self, peer_id: int, message_id: int, topic_id: int = 0) -> str | None:
        message = await self._quote_source(peer_id, message_id)
        if message is None:
            return None
        text = describe_message(message)
        link = _attr(message, "link", None)
        if not text and _enum_value(_attr(link, "type", "")).upper() == "FORWARD":
            text = describe_message(_attr(link, "message", None))
        return text or None

    async def quote_content(self, peer_id: int, message_id: int, topic_id: int = 0) -> QuoteContent | None:
        message = await self._quote_source(peer_id, message_id)
        if message is None:
            return None
        content = forward_content(message)
        media = []
        chat_id = from_peer(peer_id)
        for kind, attach in _media_attachments(content):
            size = int(_attr(attach, "size", 0) or 0)
            name = _attr(attach, "name", "")
            if kind == "audio":
                name = audio_filename(name, _file_mime(attach))
            else:
                name = filename(name, {"photo": "photo.jpg", "video": "video.mp4", "voice": "voice.ogg",
                                       "file": "file.bin"}[kind])
            async def save(path, maximum, a=attach, k=kind, size=size):
                check_size(size, maximum)
                async def fetch():
                    if k == "video":
                        info = await self.client.get_video_by_id(chat_id, int(message.id),
                            int(_attr(a, "video_id", 0) or 0))
                        url = _attr(info, "url", "") or ""
                    elif k in ("file", "audio"):
                        return await self._download_file(chat_id, message_id, a, maximum)
                    else:
                        url = _attr(a, "base_url" if k == "photo" else "url", "") or ""
                    return await self._download(url, maximum)
                await save_bytes(fetch, path, maximum)
            media.append(QuoteMedia(kind, name, size, save))
        text = (_attr(content, "text", "") or "") if media else describe_message(content)
        return QuoteContent(text, media)

    async def send_quote_media(self, peer_id: int, path: str, kind: str, name: str,
                               caption: str, topic_id: int = 0) -> int | None:
        from pymax import Photo, Video, Voice, File
        attach = {"photo": Photo, "video": Video, "voice": Voice}.get(kind, File)(path=path, name=name)
        return await self.send(peer_id, caption, topic_id, plain=True, attachments=[attach])

    def _remember_own(self, chat_id: int, message_id: int) -> None:
        if not message_id:
            return
        key = (chat_id, message_id)
        self._own_ids.pop(key, None)
        self._own_ids[key] = time.time()
        if len(self._own_ids) > 500:
            # dict insertion order is the send order, including refreshed IDs.
            self._own_ids.pop(next(iter(self._own_ids)))

    async def send(self, peer_id: int, text: str, topic_id: int = 0, *, plain: bool = False,
                   attachments=None, reply_to: int = 0) -> int | None:
        """Отправляет сообщение; возвращает его время в счёте MAX — по нему
        же потом приходит отметка прочтения."""
        chat_id = from_peer(peer_id)
        if reply_to:
            source = await self._quote_source(peer_id, reply_to)
            if source is None or _enum_value(_attr(source, "status", "")).upper() == "REMOVED":
                return None
            message = await self.client.send_message(chat_id, text, reply_to=reply_to)
        elif plain:
            # В PyMax send_message всегда разбирает Markdown (даже экранированный).
            # Для цитаты передаём исходный текст и пустую разметку напрямую.
            from pymax.api.messages.payloads import SendMessagePayload, SendMessagePayloadMessage
            from pymax.api.response import require_payload_model
            from pymax.protocol import Opcode
            from pymax.types.domain import Message
            app = self.client._app
            attaches = await app.api.messages._upload_attachments(attachments) if attachments else []
            payload = SendMessagePayload(chat_id=chat_id, notify=True,
                message=SendMessagePayloadMessage(text=text, cid=app.api.messages._next_cid(),
                                                  elements=[], attaches=attaches))
            message = require_payload_model(await app.invoke(Opcode.MSG_SEND, payload.to_payload()), Message)
        else:
            message = await self.client.send_message(chat_id, text, **({"attachments": attachments} if attachments else {}))
        message_id = int(_attr(message, "id", 0) or 0)
        self._remember_own(chat_id, message_id)
        receipt = int(_attr(message, "time", 0) or 0) or message_id
        return SentMessage(receipt, message_id) if receipt else None

    async def quote(self, peer_id: int, source_peer: int, message_id: int, topic_id: int = 0) -> int | None:
        message = await self.client.forward_message(chat_id=from_peer(peer_id), message_id=message_id,
                                                    source_chat_id=from_peer(source_peer))
        message_id = int(_attr(message, "id", 0) or 0)
        self._remember_own(from_peer(peer_id), message_id)
        if not message_id:
            return None
        text, kind, attach = message_content(message)
        return SentMessage(message_id, message_id, text, kind, attach=attach)

    async def set_typing(self, peer_id: int, active: bool) -> None:
        return None                        # PyMax этого не умеет

    async def set_muted(self, peer_id: int, muted: bool) -> bool:
        """Заглушает чат в MAX или возвращает ему голос — той же настройкой
        профиля, которой это делает приложение."""
        chat_id = from_peer(peer_id)
        until = MUTE_FOREVER if muted else 0
        payload = {"settings": {"chats": {str(chat_id): {MUTE_KEY: until}}}}
        try:
            await self.client._app.invoke(OP_CONFIG, payload)
        except Exception:
            log.exception("MAX: не удалось изменить уведомления чата %s", chat_id)
            return False
        self._chat_config.setdefault(chat_id, {})[MUTE_KEY] = until
        log.debug("MAX: уведомления чата %s %s", chat_id, "выключены" if muted else "включены")
        return True

    async def delete_chat(self, peer_id: int, revoke: bool = False) -> bool:
        chat_id = from_peer(peer_id)
        chat = await self._chat(chat_id)
        try:
            kind = self._kind(chat) if chat is not None else "chat"
            if kind == "channel":
                await self.client.leave_channel(chat_id)
            elif kind == "chat":
                await self.client.leave_group(chat_id)
            else:
                await self.client.delete_chat(chat_id, for_me=not revoke)
            self._chats.pop(chat_id, None)
            return True
        except Exception:
            log.exception("MAX: не удалось удалить чат %s", chat_id)
            return False

    async def search_chats(self, query: str, limit: int) -> list[dict]:
        """Ищет по названиям своих чатов: общего каталога у MAX через
        библиотеку нет."""
        needle = query.strip().lower()
        found: list[dict] = []
        if not needle:
            return found
        for chat in await self._all_chats():
            kind = self._kind(chat)
            title = await self._chat_title(chat, kind)
            if needle in title.lower():
                found.append({"peer_id": to_peer(chat.id), "kind": kind,
                              "title": title, "username": ""})
                if len(found) >= limit:
                    break
        return found

    async def chat_info(self, peer_id: int, topic_id: int = 0) -> dict | None:
        chat = await self._chat(from_peer(peer_id))
        if chat is None:
            log.info("MAX: чат %s не нашёлся ни в кэше, ни на сервере", from_peer(peer_id))
            return None
        kind = self._kind(chat)
        info = {
            "title": await self._chat_title(chat, kind),
            "kind": {"user": "Личный чат", "chat": "Группа",
                     "channel": "Канал"}.get(kind, "Чат"),
            "username": "", "phone": "", "members": "",
            "about": (_attr(chat, "description", "") or "").strip(),
        }
        if kind == "user":
            user = await self._peer_user(chat)
            phone = _attr(user, "phone", None)
            info["phone"] = international_number(phone)
            info["about"] = (_attr(user, "description", "") or "").strip()
        else:
            count = int(_attr(chat, "participants_count", 0) or 0)
            info["members"] = f"участников: {count}" if count else ""
            link = _attr(chat, "link", "") or ""
            if link:
                info["username"] = link
        return info

    async def _fetch(self, chat_id: int, limit: int, *, interactive: bool) -> list:
        try:
            # Открытая пользователем история — interactive. Иначе MAX
            # расходует квоту фоновых запросов и отвергает следующую пачку.
            messages = await self.client.fetch_history(chat_id, backward=limit, interactive=interactive)
        except Exception as exc:
            log.warning("MAX: история чата %s не получена: %s", chat_id, exc)
            # Ошибка должна дойти до вызывающего кода: пустой список
            # означал бы, что чат действительно пуст, и телефон показывал
            # «Сообщений нет» вместо ошибки загрузки.
            raise
        messages = [m for m in messages or [] if _attr(m, "id", None) is not None]
        messages.sort(key=lambda m: -_seconds(_attr(m, "time", 0)))   # новые первыми
        return messages

    async def _who(self, msg, private: bool, chat_name: str) -> tuple[str, bool]:
        sender_id = int(_attr(msg, "sender", 0) or 0)
        mine = bool(self.me_id and sender_id == self.me_id)
        if mine:
            return "Я", True
        if private:
            return chat_name, False
        return self._user_name(await self._user(sender_id)) or "?", False

    async def history(self, peer_id: int, count: int | None,
                      since: dt.datetime | None, cap: int,
                      topic_id: int = 0) -> list[HistoryItem]:
        chat_id = from_peer(peer_id)
        chat = await self._chat(chat_id)
        kind = self._kind(chat) if chat is not None else "chat"
        chat_name = await self._chat_title(chat, kind) if chat is not None else str(chat_id)
        items: list[HistoryItem] = []
        for msg in await self._fetch(chat_id, min(count or cap, cap), interactive=True):
            when = dt.datetime.fromtimestamp(_seconds(_attr(msg, "time", 0)), dt.timezone.utc)
            if since is not None and when < since:
                break
            text, media, attach = message_content(msg)
            if not text:
                continue
            who, mine = await self._who(msg, kind == "user", chat_name)
            items.append(HistoryItem(when, who, with_reply(msg, text), int(_attr(msg, "id", 0) or 0),
                                     media, outgoing=mine, attach=attach))
        items.reverse()
        return items

    async def missed(self, peer_id: int, since_ts: int, cap: int,
                     topic_id: int = 0) -> list[MissedMessage]:
        chat_id = from_peer(peer_id)
        chat = await self._chat(chat_id)
        private = chat is not None and self._kind(chat) == "user"
        out: list[MissedMessage] = []
        for msg in await self._fetch(chat_id, cap, interactive=False):
            ts = _seconds(_attr(msg, "time", 0))
            if ts < since_ts:
                break
            if self.me_id and int(_attr(msg, "sender", 0) or 0) == self.me_id:
                continue
            text, _, attach = message_content(msg)
            if not text:
                continue
            sender = "" if private else (self._user_name(
                await self._user(int(_attr(msg, "sender", 0) or 0))) or "?")
            message_id = _attr(msg, "id", 0)
            out.append(MissedMessage(ts, sender, with_reply(msg, text), message_id, attach, self.mentions_me(msg),
                                     source_ts=int(_attr(msg, "time", 0) or 0)))
        out.reverse()
        return out

    async def render_items(self, peer_id: int, count: int | None,
                           since: dt.datetime | None, cap: int, topic_id: int = 0,
                           max_media_bytes: int = 0) -> list[dict]:
        chat_id = from_peer(peer_id)
        chat = await self._chat(chat_id)
        kind = self._kind(chat) if chat is not None else "chat"
        chat_name = await self._chat_title(chat, kind) if chat is not None else str(chat_id)
        out: list[dict] = []
        messages = await self._fetch(chat_id, min(count or cap, cap), interactive=True)
        for msg in reversed(messages):
            when = dt.datetime.fromtimestamp(_seconds(_attr(msg, "time", 0)), dt.timezone.utc)
            if since is not None and when < since:
                continue
            who, mine = await self._who(msg, kind == "user", chat_name)
            content = forward_content(msg)
            attachments = _media_attachments(content)
            text = _caption(msg, content)
            if not text and not attachments:
                text = describe_message(msg)
            if not text and not attachments:
                continue
            for media, attach in attachments or [("", None)]:
                fetch = thumb = None
                if media == "photo":
                    fetch = lambda a=attach: self._download(_photo_url(a), max_media_bytes)
                elif media == "video":
                    thumb = lambda a=attach: self._download(_attr(a, "thumbnail", ""), max_media_bytes)
                    fetch = lambda m=msg, a=attach: self._download_video(chat_id, m, a, max_media_bytes)
                elif media == "voice":
                    fetch = lambda a=attach: self._download(_attr(a, "url", ""), max_media_bytes)
                elif media == "audio":
                    fetch = lambda m=msg, a=attach: self._download_file(chat_id, int(_attr(m, "id")), a, max_media_bytes)
                out.append({
                    "when": when.astimezone().strftime("%H:%M"), "who": who, "text": text,
                    "mine": mine, "kind": media, "raw": None, "fetch": fetch, "thumb": thumb,
                    "seconds": int(_attr(attach, "duration", 0) or 0), "name": "",
                })
                text = ""
        log.info("страница MAX: собрано %d строк, из них с вложениями %d",
                 len(out), sum(1 for r in out if r["kind"]))
        return out

    async def last_photos(self, peer_id: int, count: int,
                          topic_id: int = 0) -> list[tuple[bytes, str]]:
        chat_id = from_peer(peer_id)
        out: list[tuple[bytes, str]] = []
        for msg in await self._fetch(chat_id, 200, interactive=True):
            if len(out) >= count:
                break
            content = forward_content(msg)
            caption = _caption(msg, content)
            for kind, photo in _media_attachments(content):
                if kind != "photo":
                    continue
                raw = await self._download(_photo_url(photo))
                if raw:
                    out.append((raw, caption))
                    caption = ""
                    if len(out) == count:
                        return out
        return out

    async def photo_bytes(self, peer_id: int, message_id: int, photo_id: int | None = None) -> bytes | None:
        """Снимок по ID вложения; старые ссылки указывают на первое фото или кадр видео."""
        chat_id = from_peer(peer_id)
        try:
            msg = await self.client.get_message(chat_id, message_id)
        except Exception as exc:
            log.warning("MAX: сообщение %s в чате %s не нашлось: %s", message_id, chat_id, exc)
            return None
        if photo_id is not None:
            for kind, photo in _media_attachments(forward_content(msg)):
                if kind == "photo" and _photo_id(photo) == photo_id:
                    return await self._download(_photo_url(photo))
            return None
        attach = self._first_media(msg)
        kind = _attachment_type(attach)
        if kind == "PHOTO":
            return await self._download(_photo_url(attach))
        if kind == "VIDEO":
            return await self._download(_attr(attach, "thumbnail", "") or "")
        return None

    async def voice_bytes(self, peer_id: int, message_id: int, max_bytes: int) -> bytes | None:
        """Исходная запись или музыкальный файл для плеера телефона."""
        chat_id = from_peer(peer_id)
        try:
            msg = await self.client.get_message(chat_id, message_id)
            for kind, attach in _media_attachments(forward_content(msg)):
                if kind == "audio":
                    return await self._download_file(chat_id, message_id, attach, max_bytes)
                if kind == "voice":
                    if max_bytes and int(_attr(attach, "size", 0)) > max_bytes:
                        return None
                    return await self._download(_attr(attach, "url", ""), max_bytes)
        except Exception as exc:
            log.warning("MAX: не удалось скачать звук из сообщения %s в чате %s: %s", message_id, chat_id, exc)
        return None

    async def send_voice(self, peer_id: int, data: bytes, seconds: int = 0,
                         voice: bool = True, topic_id: int = 0) -> int | None:
        """Записанное на телефоне голосовое — в чат MAX."""
        from pymax import File, Voice
        chat_id = from_peer(peer_id)
        if voice:
            attach = Voice(data, name="voice.ogg")
        else:
            attach = File(data, name="voice.amr")
        message = await self.client.send_message(chat_id, None, attachments=[attach])
        message_id = int(_attr(message, "id", 0) or 0)
        self._remember_own(chat_id, message_id)
        return int(_attr(message, "time", 0) or 0) or message_id or None

    async def send_video(self, peer_id: int, data: bytes, seconds: int = 0,
                         note: bool = True, topic_id: int = 0, name: str = "") -> int | None:
        """«Кружок» с камеры телефона — в чат MAX; note=False — обычным видео."""
        from pymax import Video, VideoNote
        chat_id = from_peer(peer_id)
        if note:
            attach = VideoNote(data, name="note.mp4", duration=max(1, seconds) * 1000)
        else:
            attach = Video(data, name=name or "video.3gp")
        message = await self.client.send_message(chat_id, None, attachments=[attach])
        message_id = int(_attr(message, "id", 0) or 0)
        self._remember_own(chat_id, message_id)
        return int(_attr(message, "time", 0) or 0) or message_id or None

    async def send_photo(self, peer_id: int, data: bytes, caption: str = "",
                         topic_id: int = 0) -> int | None:
        """Снимок с камеры телефона — в чат MAX."""
        from pymax import Photo
        chat_id = from_peer(peer_id)
        message = await self.client.send_message(
            chat_id, caption or None, attachments=[Photo(data, name="camera.jpg")])
        message_id = int(_attr(message, "id", 0) or 0)
        self._remember_own(chat_id, message_id)
        return int(_attr(message, "time", 0) or 0) or message_id or None

    async def file_bytes(self, peer_id: int, message_id: int,
                         max_bytes: int, *, audio_only: bool = False) -> tuple[str, bytes] | None:
        """Документ из сообщения MAX: имя и содержимое по ссылке сервера."""
        chat_id = from_peer(peer_id)
        try:
            msg = await self.client.get_message(chat_id, message_id)
            for attach in _attr(forward_content(msg), "attaches", []):
                kind = _media_kind(attach)
                if kind not in ("file", "audio") or (audio_only and kind != "audio"):
                    continue
                data = await self._download_file(chat_id, message_id, attach, max_bytes)
                if data:
                    name = _attr(attach, "name", "")
                    if kind == "audio":
                        name = audio_filename(name, _file_mime(attach))
                    return name or "file.bin", data
                break
        except Exception as exc:
            log.warning("MAX: не удалось скачать файл из сообщения %s в чате %s: %s", message_id, chat_id, exc)
        return None

    async def _download_file(self, chat_id: int, message_id: int, attach, max_bytes: int) -> bytes | None:
        if max_bytes and int(_attr(attach, "size", 0)) > max_bytes:
            return None
        url = _attr(attach, "url", "")
        if not url:
            file_id = _attr(attach, "file_id", _attr(attach, "fileId", 0))
            if not file_id:
                return None
            info = await self.client.get_file_by_id(chat_id, message_id, int(file_id))
            url = _attr(info, "url", "")
        return await self._download(url, max_bytes)

    async def send_document(self, peer_id: int, path: str, name: str,
                            topic_id: int = 0) -> int | None:
        """Файл с телефона — в чат MAX."""
        from pymax import File
        chat_id = from_peer(peer_id)
        message = await self.client.send_message(chat_id, None, attachments=[File(path=path, name=name)])
        message_id = int(_attr(message, "id", 0) or 0)
        self._remember_own(chat_id, message_id)
        return int(_attr(message, "time", 0) or 0) or message_id or None

    async def video_bytes(self, peer_id: int, message_id: int, max_bytes: int) -> bytes | None:
        """Сам ролик из сообщения MAX — по ссылке, которую даёт сервер."""
        chat_id = from_peer(peer_id)
        try:
            msg = await self.client.get_message(chat_id, message_id)
        except Exception as exc:
            log.warning("MAX: сообщение %s в чате %s не нашлось: %s", message_id, chat_id, exc)
            return None
        attach = self._first_media(msg) if msg is not None else None
        if attach is None or _enum_value(_attr(attach, "type", "")).upper() != "VIDEO":
            return None
        data = await self._download_video(chat_id, msg, attach)
        if data and max_bytes and len(data) > max_bytes:
            log.info("MAX: ролик %d КБ больше потолка — пропускаю", len(data) // 1024)
            return None
        return data

    async def avatar(self, peer_id: int) -> bytes | None:
        chat = await self._chat(from_peer(peer_id))
        if chat is None:
            return None
        url = _attr(chat, "base_icon_url", "") or ""
        if self._kind(chat) == "user":
            user = await self._peer_user(chat)
            url = _attr(user, "base_url", "") or url
        return await self._download(url) if url else None

    @staticmethod
    def _first_media(msg):
        for attach in _attr(forward_content(msg), "attaches", []) or []:
            if _attachment_type(attach) in ("PHOTO", "VIDEO", "AUDIO"):
                return attach
        return None

    async def _download_video(self, chat_id: int, msg, attach, max_bytes: int = 0) -> bytes | None:
        try:
            request = await self.client.get_video_by_id(
                chat_id, int(msg.id), int(_attr(attach, "video_id", 0) or 0))
        except Exception:
            log.debug("MAX: ссылка на видео не получена", exc_info=True)
            return None
        return await self._download(_attr(request, "url", "") or "", max_bytes)

    async def _download(self, url: str, max_bytes: int = 0) -> bytes | None:
        """Скачивает вложение по ссылке из MAX."""
        if not url:
            return None
        try:
            import aiohttp
            if self._http is None:
                self._http = aiohttp.ClientSession()
            async with self._http.get(url, timeout=aiohttp.ClientTimeout(total=120)) as resp:
                if resp.status != 200:
                    log.info("MAX: вложение не отдано (%s)", resp.status)
                    return None
                if not max_bytes:
                    return await resp.read()
                check_size(resp.content_length or 0, max_bytes)
                data = bytearray()
                async for chunk in resp.content.iter_chunked(65536):
                    check_size(len(data) + len(chunk), max_bytes)
                    data.extend(chunk)
                return bytes(data)
        except QuoteError:
            raise
        except Exception as exc:
            log.warning("MAX: не удалось скачать вложение: %s", exc)
            return None
