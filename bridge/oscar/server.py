"""Сервер протокола OSCAR (ICQ) — то, к чему подключается Jimm на телефоне.

Реализовано ровно столько, сколько нужно старому мобильному клиенту:
авторизация (XOR и MD5), выдача контакт-листа с сервера, обмен текстовыми
сообщениями и уведомления о том, что контакты в сети.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import hmac
import logging
import os
import struct
import time
from typing import Awaitable, Callable

from ..access import AccessControl
from ..db import Contact, Storage
from ..history import HistoryLoadError, MAX_ALBUM_PHOTOS, album_members, album_parts, photo_quote_source
from .. import photos, profiles
from ..videos import link_text
from . import blocks
from . import const as C
from .proto import (ProtocolError, Reader, Snac, flap, pstr8, pstr16, roast_password, snac,
                    tlv, tlv_u16, tlv_u32)

log = logging.getLogger("oscar")

MAX_SNAC_PAYLOAD = 3800          # с запасом под скромные буферы телефона
BUDDY_BURST = 20                 # по столько уведомлений об онлайне за раз
BUDDY_BATCH_BYTES = 4096         # bounded plaintext frame for small J2ME heaps
SENDER_IDLE_POLL = 10            # как часто отправитель просыпается сам, секунды
AUTH_TIMEOUT = 60               # общий срок входа, включая неполные кадры и пинги
COOKIE_TTL = 120                 # одноразовый переход от авторизации к BOS/BART
SERVICE_IDLE_TIMEOUT = 180       # столько молчит соединение за аватарками — и хватит
SEND_TIMEOUT = 120               # столько телефон может не забирать отправленное
CLOSE_TIMEOUT = 5                # столько ждём вежливого закрытия, дальше — обрыв
UPLOAD_TIMEOUT = 300             # столько ждём остальные части снимка или голосового
SENT_MEMORY = 200                # столько отправленных помним ради галочек
AWAITING_LIMIT = 500             # потолок неподтверждённых сообщений в памяти
ATTACH_TTL = 24 * 3600           # сколько живёт токен вложения для TeleMotoMax
ATTACH_LIMIT = C.HISTORY_MAX_BYTES // 16 + MAX_ALBUM_PHOTOS  # enough for a full album history page
ACK_GRACE = 600                  # столько ждём подтверждения, потом шлём заново
STALE_SECONDS = 60               # с какого возраста сообщению ставится метка времени
# Сколько ждать после «клиент готов» запроса офлайн-сообщений, прежде чем
# отдать накопленное обычным потоком: Jimm спрашивает их сразу, а клиент,
# который не спросит вовсе, не должен ждать вечно.
OFFLINE_WAIT = 3.0

# Пары «семейство/подтип» для ответа о лимитах скорости.
RATE_PAIRS = [
    (C.OSERVICE, s) for s in (0x0002, 0x0003, 0x0006, 0x0007, 0x0008, 0x000E,
                              0x000F, 0x0017, 0x0018, 0x001E)
] + [
    (C.LOCATE, 0x0002), (C.LOCATE, 0x0003), (C.LOCATE, 0x0015),
    (C.BUDDY, 0x0002), (C.BUDDY, 0x0003), (C.BUDDY, 0x000B), (C.BUDDY, 0x000C),
    (C.ICBM, 0x0004), (C.ICBM, 0x0005), (C.ICBM, 0x0006), (C.ICBM, 0x0007),
    (C.ICBM, 0x000C), (C.ICBM, 0x0014),
    (C.PD, 0x0002), (C.PD, 0x0003),
    (C.SSI, 0x0002), (C.SSI, 0x0003), (C.SSI, 0x0004), (C.SSI, 0x0006),
    (C.SSI, 0x0007), (C.SSI, 0x0008), (C.SSI, 0x0009), (C.SSI, 0x000A),
    (C.ICQ, 0x0002), (C.ICQ, 0x0003),
    (C.SSBI, C.SSBI_ICQ_REQ), (C.SSBI, C.SSBI_ICQ_REPLY),
]


# Имена SNAC для отладочного журнала: по «04/06 ICBM_SEND» в логе понятно,
# что происходит, без справочника под рукой.
SNAC_NAMES = {
    (C.OSERVICE, C.SRV_READY): "SRV_READY", (C.OSERVICE, C.CLI_READY): "CLI_READY",
    (C.OSERVICE, C.RATE_REQ): "RATE_REQ", (C.OSERVICE, C.RATE_RESP): "RATE_RESP",
    (C.OSERVICE, C.RATE_ACK): "RATE_ACK", (C.OSERVICE, C.SELF_INFO_REQ): "SELF_INFO_REQ",
    (C.OSERVICE, C.SELF_INFO): "SELF_INFO", (C.OSERVICE, C.CLI_VERSIONS): "CLI_VERSIONS",
    (C.OSERVICE, C.SRV_VERSIONS): "SRV_VERSIONS", (C.OSERVICE, C.SET_STATUS): "SET_STATUS",
    (C.OSERVICE, C.SERVICE_REQUEST): "SERVICE_REQUEST",
    (C.OSERVICE, C.SERVICE_REDIRECT): "SERVICE_REDIRECT",
    (C.LOCATE, C.LOCATE_RIGHTS_REQ): "LOCATE_RIGHTS_REQ", (C.LOCATE, C.LOCATE_RIGHTS): "LOCATE_RIGHTS",
    (C.LOCATE, C.LOCATE_SET_INFO): "LOCATE_SET_INFO",
    (C.BUDDY, C.BUDDY_RIGHTS_REQ): "BUDDY_RIGHTS_REQ", (C.BUDDY, C.BUDDY_RIGHTS): "BUDDY_RIGHTS",
    (C.BUDDY, C.BUDDY_ARRIVED): "BUDDY_ARRIVED", (C.BUDDY, C.BUDDY_DEPARTED): "BUDDY_DEPARTED",
    (C.ICBM, C.ICBM_PARAM_REQ): "ICBM_PARAM_REQ", (C.ICBM, C.ICBM_PARAM_INFO): "ICBM_PARAM_INFO",
    (C.ICBM, C.ICBM_SEND): "ICBM_SEND", (C.ICBM, C.ICBM_INCOMING): "ICBM_INCOMING",
    (C.ICBM, C.ICBM_ACK): "ICBM_ACK", (C.ICBM, C.ICBM_CLIENT_ACK): "ICBM_CLIENT_ACK",
    (C.ICBM, C.TMM_MESSAGE_READ): "TMM_MESSAGE_READ",
    (C.ICBM, C.ICBM_CLIENT_EVENT): "ICBM_TYPING",
    (C.PD, C.PD_RIGHTS_REQ): "PD_RIGHTS_REQ", (C.PD, C.PD_RIGHTS): "PD_RIGHTS",
    (C.SSI, C.SSI_RIGHTS_REQ): "SSI_RIGHTS_REQ", (C.SSI, C.SSI_RIGHTS): "SSI_RIGHTS",
    (C.SSI, C.SSI_LIST_REQ): "SSI_LIST_REQ", (C.SSI, C.SSI_LIST_REQ_IF_CHANGED): "SSI_CHECKOUT",
    (C.SSI, C.SSI_LIST): "SSI_LIST", (C.SSI, C.SSI_ACTIVATE): "SSI_ACTIVATE",
    (C.SSI, C.SSI_ADD): "SSI_ADD", (C.SSI, C.SSI_UPDATE): "SSI_UPDATE",
    (C.SSI, C.SSI_DELETE): "SSI_DELETE", (C.SSI, C.SSI_EDIT_ACK): "SSI_EDIT_ACK",
    (C.SSI, C.SSI_EDIT_START): "SSI_EDIT_START", (C.SSI, C.SSI_EDIT_END): "SSI_EDIT_END",
    (C.SSI, C.SSI_REMOVE_ME): "SSI_REMOVE_ME",
    (C.ICQ, C.ICQ_TO_SERVER): "ICQ_META_REQ", (C.ICQ, C.ICQ_FROM_SERVER): "ICQ_META_REPLY",
    (C.AUTH, C.AUTH_MD5_KEY_REQ): "AUTH_KEY_REQ", (C.AUTH, C.AUTH_MD5_KEY_REPLY): "AUTH_KEY",
    (C.AUTH, C.AUTH_LOGIN_REQ): "AUTH_LOGIN", (C.AUTH, C.AUTH_LOGIN_REPLY): "AUTH_REPLY",
    (C.SSBI, C.SSBI_ICQ_REQ): "ICON_REQ", (C.SSBI, C.SSBI_ICQ_REPLY): "ICON_REPLY",
}


def snac_name(family: int, subtype: int) -> str:
    name = SNAC_NAMES.get((family, subtype))
    if name is None and subtype == 0x0001:
        name = "ERROR"
    return f"{family:02x}/{subtype:02x}" + (f" {name}" if name else "")


def _hms(seconds: float) -> str:
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds} с"
    if seconds < 3600:
        return f"{seconds // 60} мин"
    return f"{seconds // 3600} ч {seconds % 3600 // 60} мин"


class Session:
    """Одно TCP-соединение от клиента."""

    def __init__(self, server: "OscarServer", reader: asyncio.StreamReader,
                 writer: asyncio.StreamWriter):
        self.server = server
        self.reader = reader
        self.writer = writer
        self.seq = int.from_bytes(os.urandom(2), "big") & 0x7FFF
        # Соединение, открытое только ради аватарок: сообщений через него нет.
        self.service_only = False
        # Накопленное отдаём офлайн-сообщениями по запросу клиента: пока он
        # его не прислал (или не вышло время), обычный поток придерживаем.
        self.offline_phase = False
        self.offline_ids: list[int] = []
        self.authorized = False
        self.ready = False
        self.ready_at = 0
        self.closed = False
        self.encrypted = False
        self._plain_started = False
        raw_peer = writer.get_extra_info("peername")
        self.peer = f"{raw_peer[0]}:{raw_peer[1]}" if raw_peer else "?"
        self.signon_time = int(time.time())
        self.item_to_uin: dict[int, int] = {}
        self.auth_key = b""
        self.last_seen = time.time()
        self.last_sent = time.time()      # когда мост последний раз что-то отправил
        self.pings_seen = 0
        self.last_ping = 0.0
        self.client_name = "?"
        # Версия TeleMotoMax (старший, младший), если подключился он: такому
        # клиенту можно слать то, чего обычный Jimm не поймёт.
        self.tmm_version: tuple[int, int] | None = None
        self._quiet_delivery = False
        self.quiet_uins: set[int] = set()
        self.quiet_synced = False
        # Что за телефон (TeleMotoMax присылает после входа) и его профиль.
        self.device: profiles.Device | None = None
        self.profile_name = ""
        self.browser_video: bool | None = None  # режим клиента; 0.77 выбираем по профилю
        self.media: dict = {}           # «Медиа» из настроек телефона поверх профиля
        self.express_on: bool | None = None   # выключатель eXpress с телефона; None — не присылал
        self._phonebook = None
        self.network_on: dict[str, bool] = {}  # выключатели сетей с телефона (telegram, max, express)
        self.profile: dict = {}
        # Снимок или голосовое, которые телефон шлёт по частям.
        self.upload: bytearray | None = None
        self.upload_seconds = 0
        self.upload_kind = ""           # чем телефон записал голосовое
        # Файл с телефона: части пишутся на диск, а не копятся в памяти.
        self.file_path = ""
        self.file_name = ""
        self.file_size = 0
        self.file_got = 0
        self.file_started = 0.0
        self.close_reason = ""
        self.sent_messages = 0        # телефону
        self.got_messages = 0         # от телефона
        self._lock = asyncio.Lock()
        # Всё, что ходит в Telegram, выполняется отдельными задачами: цикл
        # чтения не должен ждать чужой сети — иначе пропадают пинги и
        # подтверждения, а сторож считает живой телефон отвалившимся.
        self._tasks: set[asyncio.Task] = set()
        self._media_jobs = 0

    def spawn(self, coro) -> asyncio.Task:
        """Запускает обработчик в фоне и не даёт его ошибке пропасть молча."""
        task = asyncio.create_task(coro)
        self._tasks.add(task)

        def done(t: asyncio.Task) -> None:
            self._tasks.discard(t)
            if not t.cancelled() and t.exception() is not None:
                log.error("сбой фоновой задачи сессии %s", self.peer,
                          exc_info=t.exception())

        task.add_done_callback(done)
        return task

    # --- отправка -------------------------------------------------------

    async def send_flap(self, channel: int, payload: bytes) -> bool:
        """False означает, что кадр до телефона не ушёл."""
        if self.closed:
            return False
        failure = ""
        async with self._lock:
            if self.closed:
                return False  # it may have closed while this sender waited for the lock
            self.seq = (self.seq + 1) & 0xFFFF
            try:
                self.writer.write(flap(channel, self.seq, payload))
                # drain ждёт, пока телефон заберёт накопленное. На оборванном
                # GPRS он не заберёт никогда, а ждать здесь — значит держать
                # замок: встали бы и ответы на пинги, и чтение (оно отвечает
                # на пинг из своей же задачи). Не забирает две минуты —
                # это обрыв, а не медленная сеть: столько буфер не тянется.
                await asyncio.wait_for(self.writer.drain(), timeout=SEND_TIMEOUT)
            except asyncio.TimeoutError:
                log.warning("телефон %s не забирает отправленное %d с — считаю связь "
                            "оборванной", self.peer, SEND_TIMEOUT)
                failure = f"не забирает отправленное {SEND_TIMEOUT} с"
            except (ConnectionError, OSError) as exc:
                log.warning("обрыв при отправке телефону: %s", exc)
                failure = f"обрыв при отправке ({type(exc).__name__})"
        if failure:
            # Закрытие выполняет всю очистку: снимает сессию с сервера,
            # возвращает неподтверждённое в очередь и отменяет её задачи.
            # Замок отправки к этому моменту уже отпущен.
            await self.close(failure)
            return False
        if self.closed:
            return False
        self.last_sent = time.time()
        return True

    async def send_snac(self, family: int, subtype: int, data: bytes = b"",
                        flags: int = 0, request_id: int = 0) -> bool:
        log.debug("-> SNAC %s, %d байт", snac_name(family, subtype), len(data))
        return await self.send_flap(2, snac(family, subtype, data, flags, request_id))

    async def send_error(self, family: int, code: int, request_id: int, message: str = "") -> None:
        data = struct.pack(">H", code)
        if message:
            data += tlv(C.TLV_TMM_ERROR_TEXT, message[:240].encode("utf-8"))
        await self.send_snac(family, 0x0001, data, request_id=request_id)

    # --- цикл чтения ----------------------------------------------------

    async def watch_auth(self) -> None:
        """До входа слот нельзя держать бесконечно, даже присылая пинги.

        Общий срок от открытия соединения: частичные заголовки, тела кадров
        и запросы ключа MD5 не дают начать отсчёт заново.
        """
        await asyncio.sleep(AUTH_TIMEOUT)
        if not self.authorized and not self.closed:
            log.warning("клиент %s не прошёл авторизацию за %s с — закрываю соединение",
                        self.peer, AUTH_TIMEOUT)
            await self.close(f"авторизация не завершена за {AUTH_TIMEOUT} с")

    async def run(self) -> None:
        auth_watch = self.spawn(self.watch_auth())
        try:
            await self.send_flap(1, struct.pack(">I", 1))   # приветствие сервера
            while not self.closed:
                header = await self.reader.readexactly(6)
                if header[0] != 0x2A:
                    log.warning("мусор вместо FLAP от %s: %s", self.peer, header.hex())
                    self.close_reason = "мусор в потоке"
                    break
                channel = header[1]
                length = struct.unpack(">H", header[4:6])[0]
                payload = await self.reader.readexactly(length) if length else b""
                from . import secure
                if channel == secure.CHANNEL:
                    await self.negotiate_secure(payload)
                    continue
                self._plain_started = True
                await self.handle_flap(channel, payload)
        except (asyncio.IncompleteReadError, ConnectionError, OSError) as exc:
            self.close_reason = self.close_reason or f"обрыв соединения ({type(exc).__name__})"
        except Exception:
            log.exception("сбой в сессии %s", self.peer)
            self.close_reason = "внутренняя ошибка"
        finally:
            auth_watch.cancel()
            await self.close()

    async def negotiate_secure(self, request: bytes) -> None:
        """The client requests TMME before sending any OSCAR credentials."""
        from . import secure
        failure = 3
        try:
            if self.encrypted or self._plain_started or self.authorized:
                raise secure.SecureError("поздний запрос шифрования")
            configured = getattr(self.server.cfg, "oscar_psk", "")
            if not configured:
                failure = 1
                raise secure.SecureError("ключ шифрования на мосту не настроен")
            psk = secure.parse_psk(configured)
            failure = 2
            response = secure.server_hello(psk, request)
            if not await self.send_flap(secure.CHANNEL, response):
                return
            header = await asyncio.wait_for(self.reader.readexactly(6), AUTH_TIMEOUT)
            if header[0] != 0x2A or header[1] != secure.CHANNEL or header[4:6] != b"\x00\x16":
                raise secure.SecureError("неверное подтверждение шифрования")
            finish = await asyncio.wait_for(self.reader.readexactly(22), AUTH_TIMEOUT)
            expected = secure.client_finish(psk, request, response)
            if not hmac.compare_digest(finish, expected):
                raise secure.SecureError("неверный ключ подтверждения шифрования")
            keys = secure.session_keys(psk, request, response)
            self.reader, self.writer = secure.wrap(self.reader, self.writer, keys, server=True)
            self.encrypted = True
            log.info("шифрование от телефона %s: TMME/1, ChaCha20 + HMAC-SHA256", self.peer)
            # The client's ordinary OSCAR receiver starts with this hello;
            # the original cleartext hello was consumed by the handshake.
            await self.send_flap(1, struct.pack(">I", 1))
        except (secure.SecureError, asyncio.TimeoutError, asyncio.IncompleteReadError) as exc:
            if failure == 2:
                peer = self.writer.get_extra_info("peername")
                self.server.access.note_failure(peer[0] if peer else "")
            log.warning("шифрование %s не включено: %s", self.peer, type(exc).__name__)
            await self.send_flap(secure.CHANNEL, secure.MAGIC + b"\xff" + bytes([failure]))
            await self.close("запрос шифрования отклонён")

    async def close(self, reason: str = "") -> None:
        if self.closed:
            return
        self.closed = True
        self.close_reason = reason or self.close_reason or "закрыто сервером"
        if self.service_only:
            log.debug("соединение за аватарками %s закрыто: %s", self.peer, self.close_reason)
        elif self.authorized:
            log.info("сессия %s закрыта: %s; длилась %s, телефону %d сообщений, "
                     "от телефона %d", self.peer, self.close_reason,
                     _hms(time.time() - self.signon_time), self.sent_messages,
                     self.got_messages)
        else:
            log.debug("соединение %s закрыто до входа: %s", self.peer, self.close_reason)
        self.server.session_gone(self)
        self._drop_file_upload()
        for task in list(self._tasks):
            if task is not asyncio.current_task():
                task.cancel()
        # Вежливое закрытие дожидается, пока уйдёт накопленное в буфере, —
        # на оборванном соединении это минуты ожидания повторов TCP, и всё
        # это время сессия держала бы слот. Не закрылось быстро — рвём.
        try:
            self.writer.close()
            await asyncio.wait_for(self.writer.wait_closed(), timeout=CLOSE_TIMEOUT)
        except Exception:
            try:
                self.writer.transport.abort()
            except Exception:
                pass

    async def handle_flap(self, channel: int, payload: bytes) -> None:
        log.debug("<- FLAP канал %d, %d байт: %s", channel, len(payload), payload[:48].hex())
        self.last_seen = time.time()
        if channel == 5:
            # Пинг — единственный признак жизни молчащего телефона, по нему
            # же сторож решает, жива ли сессия. В журнале он виден с
            # промежутком от прошлого: по нему сразу понятно, ходит ли
            # связь и с какой частотой телефон пингует.
            since = time.time() - self.last_ping if self.last_ping else 0.0
            self.last_ping = time.time()
            self.pings_seen += 1
            log.info("пинг от телефона %s: %d-й%s", self.peer, self.pings_seen,
                     f", через {since:.0f} с после прошлого" if since else "")
            # Отвечаем тем же: телефону нужен признак, что канал жив. На
            # GPRS оборванное соединение остаётся открытым, и без ответа
            # клиент считает себя в сети, пока не попробует что-то
            # отправить — а мост его уже похоронил. Обычный Jimm ответ
            # просто не замечает.
            try:
                await self.send_flap(5, b"")
            except Exception:
                pass
        if self.server.ack_works is None and self.server._probe_started:
            # Признак жизни во время проверки подтверждений — повод решить.
            self.server.wake_sender()
        if channel == 1:
            await self.handle_signon(payload)
        elif channel == 2:
            await self.handle_snac(Snac.parse(payload))
        elif channel == 4:
            await self.close("клиент попрощался (FLAP канал 4)")
        # канал 5 — keepalive, отвечать не нужно

    # --- авторизация ----------------------------------------------------

    async def handle_signon(self, payload: bytes) -> None:
        r = Reader(payload)
        if r.left >= 4:
            r.u32()          # версия протокола FLAP
        tlvs = r.tlvs()

        cookie = tlvs.get(C.TLV_AUTH_COOKIE)
        if cookie is not None:
            got = self.server.consume_cookie(cookie)
            kind, client = got if got else (None, "")
            if client:
                self.client_name = client
            if kind == "bart":
                # Отдельное соединение за аватарками: основное трогать нельзя,
                # иначе телефон останется без сообщений.
                self.service_only = True
                self.authorized = True
                self.spawn(self.watch_service())
                # Расширения решаются по основной сессии: это второе соединение
                # того же клиента, способности он объявлял там.
                main = self.server.session
                if main is not None and main.tmm_version is not None:
                    self.tmm_version = main.tmm_version
                    self.client_name = main.client_name
                log.debug("подключение за аватарками с %s", self.peer)
                await self.send_snac(C.OSERVICE, C.SRV_READY,
                                     struct.pack(">H", C.SSBI))
            elif kind:
                await self.start_bos()
            else:
                log.warning("неизвестный cookie от %s", self.peer)
                await self.send_flap(4, tlv(C.TLV_ERROR_CODE,
                                            struct.pack(">H", C.AUTH_ERR_BAD_PASSWORD)))
                await self.close()
            return

        name = tlvs.get(C.TLV_SCREENNAME)
        roasted = tlvs.get(C.TLV_ROASTED_PASS)
        if name is not None and roasted is not None:
            password = roast_password(roasted).decode("latin-1")
            client = (tlvs.get(C.TLV_CLIENT_ID_STRING) or b"?").decode("latin-1", "replace")
            self.client_name = client
            log.info("вход по XOR, клиент %r", client)
            await self.finish_auth(name.decode("latin-1"),
                                   self.check_password(password), method="XOR")

    def check_password(self, given: str) -> bool:
        """Сверяет пароль, присланный XOR-способом."""
        expected = self.server.password
        if given == expected:
            return True
        log.warning("пароль не совпал: прислано %d символов, ожидалось %d",
                    len(given), len(expected))
        if given.lower() == expected.lower():
            log.warning("пароли различаются только регистром — проверьте раскладку на телефоне")
        return False

    def md5_variants(self) -> dict[str, bytes]:
        """Схемы подсчёта хэша, встречающиеся у клиентов ICQ тех лет."""
        pw = self.server.password.encode("latin-1")
        inner = hashlib.md5(pw).digest()
        keys = [("", self.auth_key)]
        spare = self.server.last_auth_key
        if spare and spare != self.auth_key:
            keys.append((" [ключ с прошлого соединения]", spare))

        out: dict[str, bytes] = {}
        for tag, key in keys:
            out["key+md5(pw)+соль" + tag] = hashlib.md5(key + inner + C.MD5_SALT).digest()
            out["key+md5(pw)" + tag] = hashlib.md5(key + inner).digest()
            out["md5(pw)+key+соль" + tag] = hashlib.md5(inner + key + C.MD5_SALT).digest()
            out["md5(pw)+key" + tag] = hashlib.md5(inner + key).digest()
            out["key+pw+соль" + tag] = hashlib.md5(key + pw + C.MD5_SALT).digest()
            out["key+pw" + tag] = hashlib.md5(key + pw).digest()
            out["pw+key" + tag] = hashlib.md5(pw + key).digest()
        out["md5(pw)"] = inner
        out["md5(pw+соль)"] = hashlib.md5(pw + C.MD5_SALT).digest()
        return out

    def check_md5(self, given: bytes) -> bool:
        """Сверяет MD5-хэш, принимая любую из известных схем подсчёта."""
        for name, expected in self.md5_variants().items():
            if given == expected:
                log.info("MD5 сошёлся, схема: %s", name)
                return True
        log.warning("MD5-хэш не совпал ни с одной из %d схем", len(self.md5_variants()))
        log.warning("  прислан клиентом : %s", given.hex())
        log.warning("  ключ этой сессии : %s", self.auth_key.decode() or "(ключ не запрашивался!)")
        for name, expected in self.md5_variants().items():
            log.debug("  %-32s %s", name, expected.hex())
        return False

    async def finish_auth(self, screenname: str, password_ok: bool,
                          method: str = "?", reply_to: Snac | None = None) -> None:
        """Ответ на попытку входа: адрес BOS и cookie либо ошибка.

        Клиенту, вошедшему через FLAP-канал 1, ответ уходит тем же каналом 4;
        клиенту, приславшему SNAC 17/02, — как SNAC 17/03. Jimm использует
        второй способ и первого варианта не ждёт.
        """
        host = self.peer.rpartition(":")[0]
        if not password_ok or screenname.strip() != self.server.uin:
            log.warning("отказ в авторизации для %r (%s) с %s — %s", screenname, method, self.peer,
                        "неверный UIN" if screenname.strip() != self.server.uin else "неверный пароль")
            self.server.access.note_failure(host)
            body = (tlv(C.TLV_SCREENNAME, screenname.encode("latin-1", "replace"))
                    + tlv_u16(C.TLV_ERROR_CODE, C.AUTH_ERR_BAD_PASSWORD)
                    + tlv(C.TLV_ERROR_URL, b""))
        else:
            cookie = self.server.new_cookie(client=self.client_name)
            body = (tlv(C.TLV_SCREENNAME, screenname.encode("latin-1", "replace"))
                    + tlv(C.TLV_BOS_ADDRESS, self.server.bos_address(self.writer).encode())
                    + tlv(C.TLV_AUTH_COOKIE, cookie))
            log.info("авторизация пройдена: %s (%s) с %s", screenname, method, self.peer)
            self.server.access.note_success(host)
        if reply_to is not None:
            log.debug("-> SNAC 17/03: %s", body.hex())
            await self.send_snac(C.AUTH, C.AUTH_LOGIN_REPLY, body,
                                 request_id=reply_to.request_id)
        # Кадр канала 4 нужен обоим способам входа: Jimm считает авторизацию
        # завершённой и идёт на BOS только после него — из SNAC 17/03 он лишь
        # запоминает адрес и cookie, но переподключения не начинает.
        log.debug("-> FLAP канал 4: %s", body.hex())
        await self.send_flap(4, body)
        await asyncio.sleep(1.0)      # медленному GPRS-клиенту нужно время дочитать
        await self.close()

    async def handle_auth_snac(self, s: Snac) -> None:
        if s.subtype == C.AUTH_MD5_KEY_REQ:
            self.auth_key = ("%d" % int.from_bytes(os.urandom(4), "big")).encode()
            self.server.last_auth_key = self.auth_key
            log.debug("запрошен ключ для MD5-входа, выдан %s", self.auth_key.decode())
            await self.send_snac(C.AUTH, C.AUTH_MD5_KEY_REPLY,
                                 pstr16(self.auth_key), request_id=s.request_id)
        elif s.subtype == C.AUTH_LOGIN_REQ:
            tlvs = s.reader().tlvs()
            screenname = (tlvs.get(C.TLV_SCREENNAME) or b"").decode("latin-1")
            client = (tlvs.get(C.TLV_CLIENT_ID_STRING) or b"?").decode("latin-1", "replace")

            self.client_name = client
            roasted = tlvs.get(C.TLV_ROASTED_PASS)
            if roasted is not None:
                log.info("вход по XOR внутри SNAC, клиент %r", client)
                password = roast_password(roasted).decode("latin-1")
                await self.finish_auth(screenname, self.check_password(password),
                                       method="XOR", reply_to=s)
                return

            given = tlvs.get(C.TLV_MD5_HASH) or b""
            log.info("вход по MD5, клиент %r", client)
            await self.finish_auth(screenname, self.check_md5(given), method="MD5", reply_to=s)

    # --- сессия BOS -----------------------------------------------------

    async def watch_idle(self) -> None:
        """На GPRS оборванное соединение может «висеть» открытым, и сообщения
        уйдут в никуда. Jimm шлёт keepalive каждые две минуты — если они
        прекратились, считаем телефон отключившимся."""
        timeout = self.server.idle_timeout
        if timeout <= 0:
            return
        while not self.closed:
            await asyncio.sleep(30)
            silent = time.time() - self.last_seen
            # Клиент, который пингует, обязан пинговать; который не пингует —
            # хотя бы что-то присылать. Иначе оборванное без FIN соединение
            # висело бы вечно, а очередь ждала бы подтверждений от пустоты.
            if (self.pings_seen and silent > timeout) or silent > 3 * timeout:
                log.warning("от телефона нет вестей %.0f с — закрываю сессию", silent)
                await self.close(f"молчание {silent:.0f} с")
                return

    async def watch_service(self) -> None:
        """Соединение за аватарками живёт от запроса до запроса. Телефон
        закрывает его сам, но оборванное на GPRS остаётся открытым — и
        держит слот, которых всего max_connections. Молчит дольше срока —
        закрываем."""
        step = max(0.05, min(30.0, SERVICE_IDLE_TIMEOUT / 3))
        while not self.closed:
            await asyncio.sleep(step)
            # Пока мост сам отдаёт части ролика или голосового, телефон
            # молчит по делу — иначе перекодирование плюс несколько частей
            # по GPRS не укладывались в срок, и соединение рвалось на
            # полпути.
            silent = time.time() - max(self.last_seen, self.last_sent)
            if silent > SERVICE_IDLE_TIMEOUT:
                log.info("соединение за аватарками %s молчит %.0f с — закрываю",
                         self.peer, silent)
                await self.close(f"служебное молчание {silent:.0f} с")
                return

    async def start_bos(self) -> None:
        self.authorized = True
        self.server.session_arrived(self)
        self.spawn(self.watch_idle())
        families = b"".join(struct.pack(">H", f) for f in C.FAMILY_VERSIONS)
        await self.send_snac(C.OSERVICE, C.SRV_READY, families)

    async def handle_snac(self, s: Snac) -> None:
        log.debug("<- SNAC %s, %d байт", snac_name(s.family, s.subtype), len(s.data))
        if s.family == C.AUTH:
            await self.handle_auth_snac(s)
            return
        if not self.authorized:
            return

        # Эти обработчики ходят в Telegram — их ждать в цикле чтения нельзя.
        background = {
            (C.ICBM, C.ICBM_SEND), (C.ICBM, C.ICBM_CLIENT_EVENT),
            (C.SSI, C.SSI_ADD), (C.SSI, C.SSI_DELETE), (C.SSI, C.SSI_REMOVE_ME),
            (C.ICQ, 0x0002), (C.SSBI, C.SSBI_ICQ_REQ), (C.SSBI, C.SSBI_QUOTE),
        }
        handler = {
            (C.OSERVICE, C.CLI_VERSIONS): self.on_versions,
            (C.OSERVICE, C.RATE_REQ): self.on_rate_req,
            (C.OSERVICE, C.SELF_INFO_REQ): self.on_self_info,
            (C.OSERVICE, C.CLI_READY): self.on_client_ready,
            (C.OSERVICE, C.SET_STATUS): self.on_set_status,
            (C.LOCATE, C.LOCATE_RIGHTS_REQ): self.on_locate_rights,
            (C.LOCATE, C.LOCATE_SET_INFO): self.on_locate_set_info,
            (C.BUDDY, C.BUDDY_RIGHTS_REQ): self.on_buddy_rights,
            (C.ICBM, C.ICBM_PARAM_REQ): self.on_icbm_params,
            (C.ICBM, C.ICBM_SEND): self.on_icbm_send,
            (C.SSBI, C.SSBI_QUOTE): self.on_quote,
            (C.ICBM, C.ICBM_CLIENT_ACK): self.on_icbm_client_ack,
            (C.ICBM, C.ICBM_CLIENT_EVENT): self.on_icbm_typing,
            (C.OSERVICE, C.SERVICE_REQUEST): self.on_service_request,
            (C.OSERVICE, C.CLIENT_INFO): self.on_client_info,
            (C.OSERVICE, C.CLIENT_QUIET_CHATS): self.on_quiet_chats,
            (C.PD, C.PD_RIGHTS_REQ): self.on_pd_rights,
            (C.SSI, C.SSI_RIGHTS_REQ): self.on_ssi_rights,
            (C.SSI, C.SSI_LIST_REQ): self.on_ssi_list,
            (C.SSI, C.SSI_LIST_REQ_IF_CHANGED): self.on_ssi_check,
            (C.SSI, C.SSI_ADD): self.on_ssi_add,
            (C.SSI, C.SSI_UPDATE): self.on_ssi_edit,
            (C.SSI, C.SSI_DELETE): self.on_ssi_delete,
            (C.SSI, C.SSI_REMOVE_ME): self.on_ssi_remove_me,
            (C.ICQ, 0x0002): self.on_icq_meta,
            (C.SSBI, C.SSBI_ICQ_REQ): self.on_icon_request,
            (C.SSBI, C.SSBI_UPLOAD): self.on_photo_upload,
            (C.SSBI, C.SSBI_UPLOAD_VOICE): self.on_voice_upload,
            (C.SSBI, C.SSBI_UPLOAD_VIDEO): self.on_video_upload,
            (C.SSBI, C.SSBI_UPLOAD_FILE): self.on_file_upload,
        }.get((s.family, s.subtype))

        if handler is None:
            log.debug("SNAC %s без обработчика — пропускаю", snac_name(s.family, s.subtype))
            return
        if (s.family, s.subtype) in background:
            media = s.family == C.SSBI and s.subtype in (C.SSBI_ICQ_REQ, C.SSBI_QUOTE)
            if media and self._media_jobs >= 4:
                await self.send_error(C.SSBI, 0x0001, s.request_id,
                                      "Дождитесь завершения текущих загрузок и повторите запрос")
                return
            task = self.spawn(handler(s))
            if media:
                self._media_jobs += 1
                task.add_done_callback(self._media_finished)
            return
        await handler(s)

    def _media_finished(self, task: asyncio.Task) -> None:
        self._media_jobs -= 1

    async def on_versions(self, s: Snac) -> None:
        body = b"".join(struct.pack(">HH", f, v) for f, v in C.FAMILY_VERSIONS.items())
        await self.send_snac(C.OSERVICE, C.SRV_VERSIONS, body, request_id=s.request_id)

    async def on_rate_req(self, s: Snac) -> None:
        cls = struct.pack(">H", 1) + struct.pack(
            ">IIIIIIIB", 80, 2500, 2000, 1500, 800, 3000, 6000, 0)
        pairs = b"".join(struct.pack(">HH", f, st) for f, st in RATE_PAIRS)
        body = (struct.pack(">H", 1) + cls
                + struct.pack(">HH", 1, len(RATE_PAIRS)) + pairs)
        await self.send_snac(C.OSERVICE, C.RATE_RESP, body, request_id=s.request_id)

    async def on_self_info(self, s: Snac) -> None:
        await self.send_snac(C.OSERVICE, C.SELF_INFO,
                             blocks.user_info(self.server.uin, signon_time=self.signon_time),
                             request_id=s.request_id)

    async def on_set_status(self, s: Snac) -> None:
        """Владелец сменил статус в Jimm — от него зависит, что доставлять."""
        raw = s.reader().tlvs().get(C.UI_TLV_STATUS)
        if raw is None or len(raw) < 4:
            return
        # Старшее слово — служебные флаги, статус лежит в младшем.
        status = struct.unpack(">I", raw[:4])[0] & 0xFFFF
        await self.server.owner_status_changed(status)

    async def on_locate_set_info(self, s: Snac) -> None:
        """Клиент объявил свои способности. Нас интересует одна — TeleMotoMax:
        по ней сессия становится расширенной. Обычный Jimm её не шлёт."""
        caps = s.reader().tlvs().get(C.LOCATE_TLV_CAPS) or b""
        self._quiet_delivery = False
        for i in range(0, len(caps) - 15, 16):
            cap = caps[i:i + 16]
            if cap.startswith(C.CAP_TMM_PREFIX):
                self.tmm_version = (cap[4], cap[5])
                self._quiet_delivery = bool(cap[6] & C.CAP_TMM_QUIET_DELIVERY)
                if not self.quiet_delivery:
                    self.quiet_uins = set()
                    self.quiet_synced = False
                self.client_name = f"TeleMotoMax {cap[4]}.{cap[5]}"
                log.info("клиент %s: %s — расширенный протокол", self.peer, self.client_name)
                return
        log.debug("способности клиента: %d шт., TeleMotoMax среди них нет", len(caps) // 16)
        self.quiet_uins = set()
        self.quiet_synced = False

    async def on_quiet_chats(self, s: Snac) -> None:
        """Replace the client's whitelist before ready/offline delivery starts."""
        if self.service_only or not self.quiet_delivery:
            await self.send_error(C.OSERVICE, 1, s.request_id,
                                  "Тихая доставка недоступна этому клиенту")
            return
        count = struct.unpack(">H", s.data[:2])[0] if len(s.data) >= 2 else -1
        if count < 0 or count > 256 or len(s.data) != 2 + 4 * count:
            await self.send_error(C.OSERVICE, 1, s.request_id,
                                  "Неверный список тихих чатов")
            return
        selected = {struct.unpack_from(">I", s.data, offset)[0]
                    for offset in range(2, len(s.data), 4)}
        if 0 in selected:
            await self.send_error(C.OSERVICE, 1, s.request_id,
                                  "Неверный UIN в списке тихих чатов")
            return
        self.quiet_uins = selected
        self.quiet_synced = True
        if self.server.on_quiet_chats is not None:
            try:
                await self.server.on_quiet_chats()
            except Exception:
                log.warning("тихие чаты: не удалось обновить статусы", exc_info=True)
        self.server.wake_sender()

    @property
    def quiet_delivery(self) -> bool:
        """Only an explicitly capable current client may receive silent messages."""
        owner = self.server.session if self.service_only else self
        return bool(owner is not None and not owner.service_only and not owner.closed
                    and (owner.tmm_version or (0, 0)) >= (1, 28)
                    and owner._quiet_delivery)

    @property
    def outgoing_copies(self) -> bool:
        return (self.tmm_version or (0, 0)) >= (1, 33)

    @property
    def photo_albums(self) -> bool:
        owner = self.server.session if self.service_only else self
        return owner is not None and (owner.tmm_version or (0, 0)) >= (1, 32)

    def silent_for(self, uin: int, row_id: int | None) -> bool:
        """Re-evaluate the current client selection; forced replies/mentions stay audible."""
        owner = self.server.session if self.service_only else self
        return bool(self.quiet_delivery and owner.quiet_synced
                    and uin in owner.quiet_uins and row_id is not None
                    and self.server.storage.pending_can_be_silent(row_id))

    @property
    def extended(self) -> bool:
        """Подключён TeleMotoMax — можно слать расширения протокола.

        Соединение за аватарками способностей не объявляет: клиент назвал
        себя на основном. Раньше мы копировали версию в момент входа, но
        если основная сессия в ту секунду переподключалась, копировать было
        нечего, и запросы расширений молча уходили в ветку аватарок.
        Поэтому смотрим на основную сессию каждый раз.
        """
        if self.tmm_version is not None:
            return True
        main = self.server.session
        return (self.service_only and main is not None
                and main is not self and main.tmm_version is not None)

    async def on_locate_rights(self, s: Snac) -> None:
        body = tlv_u16(0x0001, 1024) + tlv_u16(0x0002, 16) + tlv_u16(0x0003, 10)
        await self.send_snac(C.LOCATE, C.LOCATE_RIGHTS, body, request_id=s.request_id)

    async def on_buddy_rights(self, s: Snac) -> None:
        body = tlv_u16(0x0001, 1000) + tlv_u16(0x0002, 1000) + tlv_u16(0x0003, 512)
        await self.send_snac(C.BUDDY, C.BUDDY_RIGHTS, body, request_id=s.request_id)

    async def on_icbm_params(self, s: Snac) -> None:
        body = struct.pack(">HIHHHI", 0, 0x0000000B, 8000, 999, 999, 0)
        await self.send_snac(C.ICBM, C.ICBM_PARAM_INFO, body, request_id=s.request_id)

    async def on_pd_rights(self, s: Snac) -> None:
        body = tlv_u16(0x0001, 200) + tlv_u16(0x0002, 200) + tlv_u16(0x0003, 200)
        await self.send_snac(C.PD, C.PD_RIGHTS, body, request_id=s.request_id)

    async def on_ssi_rights(self, s: Snac) -> None:
        limits = [0, 1000, 200, 200, 200, 1, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0]
        body = tlv(0x0004, b"".join(struct.pack(">H", n) for n in limits))
        await self.send_snac(C.SSI, C.SSI_RIGHTS, body, request_id=s.request_id)

    def build_ssi(self) -> list[bytes]:
        """Собирает контакт-лист: группы — папки Telegram, контакты — чаты."""
        contacts = self.server.roster()
        self.item_to_uin.clear()
        # Что в списке на самом деле, без порядка и номеров элементов: по
        # этому считается версия. Сам список отсортирован по свежести чатов,
        # и любое новое сообщение переставляло бы элементы — версия «менялась»
        # при каждом входе, хотя контакты те же.
        self.ssi_key = sorted((c.uin, c.group_name, c.title[:self.server.alias_max_chars],
                               bool(c.muted)) for c in contacts)

        # Клиент 0.73+ строит из имени группы дерево: мост отдаёт путь
        # «Сеть/группа/чат». Старому клиенту — плоские имена, как раньше.
        paths: dict[int, str] = {}
        if (self.tmm_version or (0, 0)) >= (0, 73) and self.server.group_paths is not None:
            paths = self.server.group_paths(contacts)
        groups: dict[str, list[tuple[int, Contact]]] = {}
        next_item_id = 1
        for contact in contacts:
            item_id = next_item_id
            next_item_id += 1
            self.item_to_uin[item_id] = contact.uin
            groups.setdefault(paths.get(contact.uin, contact.group_name), []).append((item_id, contact))

        enc = self.server.ssi_encoding
        items: list[bytes] = []
        muted_items: list[bytes] = []
        group_ids: list[int] = []
        for group_index, (group_name, members) in enumerate(groups.items(), start=1):
            group_ids.append(group_index)
            items.append(blocks.ssi_group(group_name.encode(enc, "replace"),
                                          group_index, [i for i, _ in members]))
            for item_id, contact in members:
                # Длинные названия обрезаем: на маленьком экране они всё равно
                # не помещаются, а память телефона тратят.
                title = contact.title[:self.server.alias_max_chars]
                items.append(blocks.ssi_buddy(contact.uin, group_index, item_id,
                                              title.encode(enc, "replace")))
                if contact.muted:
                    # Заглушённый в Telegram чат отдаём как элемент списка
                    # запрета: по нему клиент рисует свою пометку невидимости.
                    # Другого способа её поправить нет — правки списка на лету
                    # клиент от сервера не слушает, только этот список при входе.
                    muted_items.append(blocks.ssi_item(
                        str(contact.uin).encode("ascii"), 0, next_item_id,
                        C.SSI_TYPE_DENY))
                    next_item_id += 1
        items.extend(muted_items)
        items.insert(0, blocks.ssi_group(b"", 0, group_ids))
        return items

    async def on_ssi_check(self, s: Snac) -> None:
        """13/05: у клиента есть сохранённый список с версией — «изменился?».

        Совпало — отвечаем коротким 13/0F, и телефон берёт список из своей
        памяти: на GPRS это экономит несколько килобайт и пару секунд на
        каждом входе. По коду ConnectAction 13/0F ставит srvReplyRosterRcvd
        и вход идёт дальше — так что прежнее «клиент зависает на checking
        roster» было неверно. Выключается roster_reuse = false.
        """
        r = Reader(s.data)
        got_stamp = r.u32() if r.left >= 4 else 0
        got_count = r.u16() if r.left >= 2 else -1
        items = self.build_ssi()
        stamp, count = self.server.ssi_version(self.ssi_key, len(items))
        if (self.server.roster_reuse and got_stamp == stamp and got_count == count
                and stamp != 0):
            log.info("контакт-лист не менялся (версия %d, %d элементов) — "
                     "телефон берёт свой", stamp, count)
            await self.send_snac(C.SSI, C.SSI_LIST_UNCHANGED, b"", request_id=s.request_id)
            return
        log.debug("у телефона версия %d/%d, у моста %d/%d — отдаю список",
                  got_stamp, got_count, stamp, count)
        await self.send_ssi(items, stamp, count, s.request_id)

    async def on_ssi_list(self, s: Snac) -> None:
        items = self.build_ssi()
        stamp, count = self.server.ssi_version(self.ssi_key, len(items))
        await self.send_ssi(items, stamp, count, s.request_id)

    async def send_ssi(self, items: list[bytes], stamp: int, count: int, request_id: int) -> None:
        parts = 0
        for chunk, is_last in _chunked(items, MAX_SNAC_PAYLOAD):
            # Метку времени ставим только в последней части: по ненулевой метке
            # Jimm считает список принятым целиком и перестаёт ждать продолжение
            # (ConnectAction: if (timestamp != 0) srvReplyRosterRcvd = true).
            body = (b"\x00" + struct.pack(">H", len(chunk)) + b"".join(chunk)
                    + struct.pack(">I", stamp if is_last else 0))
            await self.send_snac(C.SSI, C.SSI_LIST, body,
                                 flags=0 if is_last else 0x0001,
                                 request_id=request_id)
            parts += 1
        contacts = self.server.roster()
        log.info("контакт-лист отдан: %d контактов, %d групп, %d заглушённых; "
                 "%d элементов в %d частях, версия %d",
                 len(contacts), len({c.group_name for c in contacts}),
                 sum(1 for c in contacts if c.muted), count, parts, stamp)

    async def on_ssi_edit(self, s: Snac) -> None:
        """Правки контакт-листа с телефона не сохраняем — список ведёт Telegram,
        но клиенту отвечаем «принято», иначе он показывает ошибку."""
        items = blocks.parse_ssi_items(s.data)
        log.debug("правка контакт-листа с телефона (%s): %s",
                  snac_name(s.family, s.subtype), _describe_ssi(items))
        count = max(1, len(items))
        await self.send_snac(C.SSI, C.SSI_EDIT_ACK,
                             b"".join(struct.pack(">H", 0) for _ in range(count)),
                             request_id=s.request_id)

    async def on_ssi_add(self, s: Snac) -> None:
        """Добавление в списки видимости.

        «В невид. список» кладёт контакт в список запрета, «В видим. список» —
        в список разрешённых. Для моста это удобный способ заглушить чат:
        обычные контакты клиент сюда не добавляет.
        """
        items = blocks.parse_ssi_items(s.data)
        log.info("телефон добавил в контакт-лист: %s", _describe_ssi(items))
        for name, _group_id, _item_id, item_type, _extra in items:
            target = name.decode("latin-1", "replace")
            if not target.isdigit():
                continue
            if item_type in (C.SSI_TYPE_DENY, C.SSI_TYPE_IGNORE):
                await self.server.on_privacy(int(target), muted=True)
            elif item_type == C.SSI_TYPE_PERMIT:
                await self.server.on_privacy(int(target), muted=False)
        await self.on_ssi_edit(s)

    async def on_ssi_delete(self, s: Snac) -> None:
        """«Удалить» в клиенте: чат убирается и в Telegram — у себя."""
        items = blocks.parse_ssi_items(s.data)
        log.info("телефон удалил из контакт-листа: %s", _describe_ssi(items))
        for name, _group_id, _item_id, item_type, _extra in items:
            target = name.decode("latin-1", "replace")
            if not target.isdigit():
                continue
            if item_type == C.SSI_TYPE_BUDDY:
                await self.server.on_remove(int(target), revoke=False)
            elif item_type in (C.SSI_TYPE_DENY, C.SSI_TYPE_IGNORE):
                # Убрали из списка запрета — значит чат снова можно слышать.
                await self.server.on_privacy(int(target), muted=False)
            elif item_type == C.SSI_TYPE_PERMIT:
                # «Отменить видим. список» — обратное действие для «В видим.
                # список», значит и звук выключаем обратно.
                await self.server.on_privacy(int(target), muted=True)
        await self.send_snac(C.SSI, C.SSI_EDIT_ACK,
                             b"".join(struct.pack(">H", 0) for _ in range(max(1, len(items)))),
                             request_id=s.request_id)

    async def on_ssi_remove_me(self, s: Snac) -> None:
        """«Удалиться из его КЛ»: чат удаляется у обеих сторон."""
        r = s.reader()
        target = r.pstr8().decode("latin-1", "replace") if r.left else ""
        log.info("телефон просит «удалиться из КЛ» у %s", self.server.name_of(target))
        if target.isdigit():
            await self.server.on_remove(int(target), revoke=True)

    async def on_icq_meta(self, s: Snac) -> None:
        """Запросы семейства 0x15. Обязательно нужен ответ на запрос офлайн-сообщений:
        без него Jimm остаётся на «Reading messages» и отваливается по таймауту."""
        payload = s.reader().tlvs().get(0x0001)
        if not payload or len(payload) < 10:
            return
        r = Reader(payload)
        r.u16le()                     # длина блока
        uin = r.u32le()
        req_type = r.u16le()
        seq = r.u16le()

        if req_type == C.ICQ_META_REQ_TYPE:
            subtype = r.u16le() if r.left >= 2 else 0
            target = r.u32le() if r.left >= 4 else 0
            if subtype == C.ICQ_REQ_USER_INFO:
                await self.send_user_info(uin, seq, target)
            elif subtype == C.ICQ_REQ_SEARCH:
                await self.send_search(uin, seq, payload[r.pos - 4:])
            else:
                log.debug("метазапрос ICQ 0x%04x не поддерживаю", subtype)
                await self.send_snac(C.ICQ, C.ICQ_ERROR,
                                     struct.pack(">H", 0x0004),
                                     request_id=s.request_id)
        elif req_type == C.ICQ_OFFLINE_REQ:
            await self.send_offline_messages(uin, seq)
        elif req_type == C.ICQ_OFFLINE_DELETE:
            self.offline_acknowledged()
        else:
            log.debug("запрос ICQ 0x%04x не поддерживаю", req_type)
            await self.send_snac(C.ICQ, C.ICQ_ERROR, struct.pack(">H", 0x0004),
                                 request_id=s.request_id)

    async def send_search(self, uin: int, seq: int, query_data: bytes) -> None:
        """Поиск: клиент ищет анкету, а мы отдаём подходящие чаты Telegram."""
        # Пустая форма поиска — это «покажи всё»: мост отдаёт список чатов,
        # включая те, что не влезли в контакт-лист телефона.
        query = blocks.parse_search_query(query_data, self.server.ssi_encoding)
        found = await self.server.search(query)
        log.info("поиск «%s»: нашлось %d чатов", query or "(весь список)", len(found))
        if not found:
            await self.send_icq_reply(uin, C.ICQ_META_RESP_TYPE, seq,
                                      struct.pack("<H", C.ICQ_SEARCH_LAST)
                                      + bytes([C.ICQ_NOT_FOUND]))
            return

        for index, item in enumerate(found):
            await self.send_icq_reply(
                uin, C.ICQ_META_RESP_TYPE, seq,
                blocks.search_result(item["uin"], item.get("title", ""),
                                     item.get("kind", ""), "",
                                     item.get("username", ""),
                                     last_one=index == len(found) - 1,
                                     encoding=self.server.ssi_encoding))

    async def send_user_info(self, uin: int, seq: int, target: int) -> None:
        """Отвечает на «Информация о контакте»: сведения о чате Telegram
        раскладываются по полям профиля ICQ."""
        info = await self.server.chat_info(target)
        enc = self.server.ssi_encoding
        if info is None:
            log.info("карточка %s: сведений нет", self.server.name_of(target))
            await self.send_icq_reply(uin, C.ICQ_META_RESP_TYPE, seq,
                                      struct.pack("<H", C.ICQ_INFO_END) + b"\x32")
            return

        log.info("телефон открыл карточку %s%s", self.server.name_of(target),
                 " (примета аватарки есть)" if self.server.icon_hash(target) else
                 " (аватарки нет — у чата нет фото или они выключены)")
        empty = blocks.asciiz("", enc)

        # Jimm показывает карточку, только собрав не меньше пяти пакетов
        # ответа (RequestInfoAction.isCompleted), поэтому шлём весь набор.
        basic = (
            blocks.asciiz(info.get("title", ""), enc)      # ник
            + blocks.asciiz(info.get("kind", ""), enc)     # имя
            + empty                                        # фамилия
            + blocks.asciiz(info.get("username", ""), enc)  # почта
            + blocks.asciiz(info.get("members", ""), enc)  # город
            + empty                                        # область
            + blocks.asciiz(info.get("phone", ""), enc)    # телефон
            + empty                                        # факс
            + empty                                        # адрес
            + empty                                        # мобильный
        )
        await self.send_info_part(uin, seq, C.ICQ_INFO_BASIC, basic)

        link = info.get("username", "").lstrip("@")
        day, month, year = info.get("bday") or (0, 0, 0)
        age = 0
        if year:
            today = dt.date.today()
            age = today.year - year - ((today.month, today.day) < (month, day))
        more = (
            struct.pack("<H", max(age, 0))        # возраст
            + bytes([0])                          # пол — в Telegram его нет
            + blocks.asciiz(f"t.me/{link}" if link else "", enc)
            + struct.pack("<H", year)             # год рождения
            + bytes([month, day])                 # месяц и день
        )
        await self.send_info_part(uin, seq, C.ICQ_INFO_MORE, more)

        work = (
            empty * 5                             # город, область, телефон, факс, адрес
            + empty                               # индекс
            + struct.pack("<H", 0)                # код страны
            + blocks.asciiz(info.get("network", ""), enc)   # организация: сеть чата
            + blocks.asciiz(info.get("kind", ""), enc)   # отдел
            + blocks.asciiz(info.get("marks", ""), enc)  # должность: пометки чата
        )
        await self.send_info_part(uin, seq, C.ICQ_INFO_WORK, work)

        await self.send_info_part(uin, seq, C.ICQ_INFO_ABOUT,
                                  blocks.asciiz(info.get("about", ""), enc))
        await self.send_info_part(uin, seq, C.ICQ_INFO_INTERESTS, bytes([0]))
        await self.send_info_part(uin, seq, C.ICQ_INFO_END, b"")

    async def send_info_part(self, uin: int, seq: int, part: int, data: bytes) -> None:
        await self.send_icq_reply(uin, C.ICQ_META_RESP_TYPE, seq,
                                  struct.pack("<H", part) + bytes([C.ICQ_INFO_OK]) + data)

    async def send_icq_reply(self, uin: int, resp_type: int, seq: int, data: bytes) -> bool:
        """Ответ семейства 0x15: всё внутри — little-endian, как принято в ICQ."""
        inner = struct.pack("<IHH", uin, resp_type, seq) + data
        body = struct.pack("<H", len(inner)) + inner
        return await self.send_snac(C.ICQ, C.ICQ_FROM_SERVER, tlv(0x0001, body))

    # Настройки «Медиа» с телефона (TeleMotoMax 0.47+): после сведений о
    # телефоне в 01/F2 идут пары u16 ключ / u16 значение — что владелец
    # выбрал в настройках; 0 — «как в профиле». Переопределяют профиль на
    # время сессии; телефон шлёт их и при входе, и при каждом сохранении.
    MEDIA_KEYS = {1: "photo_width", 2: "photo_height", 3: "photo_quality", 4: "video_width",
                  5: "video_height", 6: "video_kbps", 7: "video_seconds", 8: "video_rotate",
                  9: "voice_kbps", 10: "voice_seconds", 11: "photo_max_kb",
                  12: "video_max_kb", 13: "roster_limit", 17: "max_roster_limit",
                  18: "express_roster_limit", 21: "video_codec",
                  22: "video_max_mb", 23: "bart_parts16", 24: "audio_actions"}
    # Не «Медиа», а выключатели сетей с телефона (TeleMotoMax 0.71+ — eXpress,
    # 0.73+ — все): 1 — включена, 2 — выключена; нет пары — как в мосту.
    NETWORK_KEYS = {14: "express", 15: "max", 16: "telegram"}
    EXPRESS_KEY = 14
    # Версия клиента (major*100+minor) — TeleMotoMax 0.73+ шлёт её первой
    # парой: сведения о телефоне приходят раньше способностей, а версия
    # нужна уже при сборке контакт-листа.
    VERSION_KEY = 19
    VIDEO_MODE_KEY = 20  # 1 — браузер, 2 — плеер, 3 — выбор между ними (0.79+)
    # Необязательная пара «Медиа» 21: 1 — H.263, 2 — MPEG-4 SP (native V8 0.1.19+).
    # Ограничение контакт-листа: 0 в паре значит «как в профиле», поэтому
    # «все чаты» телефон шлёт этим числом (TeleMotoMax 0.70+).
    ROSTER_ALL = 0xFFFF

    async def on_client_info(self, s: Snac) -> None:
        """01/F2 от TeleMotoMax: платформа, экран, куча — по ним профиль; дальше
        пары «Медиа» из настроек телефона поверх профиля."""
        r = Reader(s.data)
        try:
            platform = r.pstr8().decode("utf-8", "replace")
            width, height = r.u16(), r.u16()
            memory = r.u32() if r.left >= 4 else 0
            media: dict = {}
            network_on: dict[str, bool] = {}
            while r.left >= 4:
                key, value = r.u16(), r.u16()
                if key == self.VIDEO_MODE_KEY and value in (1, 2, 3):
                    self.browser_video = value != 2
                    continue
                if key in self.NETWORK_KEYS and value in (1, 2):
                    network_on[self.NETWORK_KEYS[key]] = value == 1
                    continue
                if key == self.VERSION_KEY and value:
                    if self.tmm_version is None:
                        self.tmm_version = (value // 100, value % 100)
                    continue
                name = self.MEDIA_KEYS.get(key)
                if name and value:
                    media[name] = value
        except Exception:
            return
        if "voice_kbps" in media:
            media["voice_kbps"] = media["voice_kbps"] / 10       # 122 — это 12.2
        if "video_rotate" in media:
            media["video_rotate"] = media["video_rotate"] == 1   # 1 всегда, 2 никогда
        if "video_codec" in media:
            codec = {1: "h263", 2: "mpeg4"}.get(media.pop("video_codec"))
            if codec:
                media["video_codec"] = codec
        if "bart_parts16" in media:
            media["bart_parts16"] = media["bart_parts16"] == 1
        if "video_max_mb" in media:
            maximum_mb = media.pop("video_max_mb")
            if media.get("bart_parts16") and 1 <= maximum_mb <= 512:
                media["video_max_kb"] = maximum_mb * 1024
        for limit in ("roster_limit", "max_roster_limit", "express_roster_limit"):
            if media.get(limit) == self.ROSTER_ALL:
                media[limit] = 0                                 # без ограничения
        self.media = media
        if self.network_on != network_on:
            self._phonebook = None
        self.network_on = network_on
        self.express_on = network_on.get("express")
        if network_on:
            log.info("сети с телефона: %s", ", ".join(
                f"{name} {'вкл' if on else 'выкл'}" for name, on in network_on.items()))
        if media:
            log.info("настройки «Медиа» с телефона: %s",
                     ", ".join(f"{k}={v}" for k, v in media.items()))
        self.device = profiles.Device(platform, width, height, memory)
        chosen = profiles.choose(self.device, self.server.cfg.tmm_profiles)
        if chosen:
            self.profile_name, self.profile = chosen
            log.info("телефон: %s — профиль «%s»", self.device, self.profile_name)
        else:
            self.profile_name, self.profile = "", {}
            log.info("телефон: %s — подходящего профиля нет, общие настройки", self.device)
        if self.server.on_profile is not None and self.server.session is self:
            self.server.on_profile()        # контакт-лист под этот профиль

    async def on_client_ready(self, s: Snac) -> None:
        if self.ready:
            return
        self.ready = True
        self.ready_at = int(time.time())
        if self.service_only:
            return          # соединение за аватарками: ни списка статусов, ни очереди
        log.info("клиент готов: %s, %r", self.peer, self.client_name)
        self.spawn(self.announce_buddies())
        self.spawn(self.server.replay_read_receipts())
        self.offline_phase = True
        self.spawn(self._offline_gate())

    async def _offline_gate(self) -> None:
        """Если клиент так и не спросил офлайн-сообщения — отдаём очередь как обычно."""
        await asyncio.sleep(self.server.offline_wait)
        if self.offline_phase and not self.closed:
            log.debug("клиент не спросил офлайн-сообщения — отдаю очередь обычным потоком")
            self.offline_phase = False
            self.server.wake_sender()

    async def send_offline_messages(self, uin: int, seq: int) -> None:
        """Накопленное за время отсутствия — офлайн-сообщениями ICQ.

        Клиент показывает их с настоящим временем отправки, а не с нашей
        припиской. Фильтр по статусу тот же, что у обычного потока: что
        сейчас доставлять нельзя, придерживается или выбрасывается. Записи
        остаются помеченными отправленными, пока клиент не пришлёт 0x003E
        «удалите» — это и есть подтверждение приёма всей пачки.
        """
        rows = self.server.sift_pending()
        selected = self.quiet_uins
        count = 0
        for row_id, sender, text, ts, _url, attach, outgoing in rows:
            if self.closed:
                return
            if self.server.session is not self or self.quiet_uins is not selected:
                break  # finish the batch, then filter the remaining rows again
            if outgoing or self.silent_for(sender, row_id):
                continue  # the legacy batch cannot carry the silent ICBM flag
            if self.quote_enabled(sender) and self.server.storage.pending_message_id(row_id):
                continue  # normal ICBM delivery carries the reference after the offline batch
            if attach and self.extended:
                # Офлайн-сообщение вложение не несёт — такое пусть уйдёт
                # обычным потоком после пачки, со всеми расширениями.
                continue
            sender_name = self.sender_name_tlv(sender)
            for index, part in enumerate(_split_text(text, self.server.max_message_chars)):
                sent = await self.send_icq_reply(uin, C.ICQ_OFFLINE_MSG, seq,
                                                 blocks.offline_message(sender, ts, part)
                                                 + (sender_name if index == 0 else b""))
                if sent is False or self.closed or self.server.session is not self:
                    return  # disconnect/replacement already returned these rows to the queue
                count += 1
            self.server.storage.mark_sent(row_id)
            self.offline_ids.append(row_id)
        await self.send_icq_reply(uin, C.ICQ_OFFLINE_DONE, seq, b"\x00")
        if count:
            log.info("офлайн-пачка: %d сообщений (%d записей очереди) — ждём 0x003E",
                     count, len(rows))
        else:
            log.info("офлайн-пачка: накопленного нет")
        self.offline_phase = False
        self.server.wake_sender()

    def offline_acknowledged(self) -> None:
        """Клиент подтвердил приём офлайн-сообщений — убираем их из очереди."""
        if not self.offline_ids:
            return
        for row_id in self.offline_ids:
            self.server.storage.drop_pending(row_id)
        log.info("телефон подтвердил офлайн-пачку: %d записей убрано из очереди",
                 len(self.offline_ids))
        self.offline_ids.clear()

    async def announce_buddies(self) -> None:
        """Сообщает клиенту, кто из контактов в сети и с каким статусом.

        Для классического Jimm typing_prime добавляет «закончил набор»,
        чтобы клиент узнал о поддержке уведомлений. TeleMotoMax 1.7
        читает способности из TLV, поэтому эти лишние пакеты ему не нужны.
        """
        if (self.tmm_version or (0, 0)) >= (1, 7):
            await self._announce_buddy_batches()
            return
        sent = 0
        for contact in self.server.roster():
            if self.closed:
                return
            await self.notify_status(contact.uin, self.server.status_of(contact.uin))
            if self.server.typing_prime:
                await self.send_snac(C.ICBM, C.ICBM_CLIENT_EVENT,
                                     blocks.typing_packet(contact.uin, False))
            sent += 1
            if sent % BUDDY_BURST == 0:
                await asyncio.sleep(0.2)

    async def _announce_buddy_batches(self) -> None:
        contacts = self.server.roster()
        version = self.tmm_version or (0, 0)
        native = self.device is not None and self.device.platform == "Motorola V8 native Linux"
        compact = not native and version >= (1, 26)
        pause = 0.05 if compact and version >= (1, 35) else 0.2
        index = 0
        while index < len(contacts):
            if index:
                await asyncio.sleep(pause)
            if self.closed:
                return
            # Read these values after pacing: a live status or avatar update
            # during the pause may already have reached the phone.
            body = bytearray()
            for contact in contacts[index:index + BUDDY_BURST]:
                uin = contact.uin
                status = self.server.status_of(uin)
                record = blocks.user_info(str(uin), signon_time=self.signon_time,
                                          status=C.STATUS_WIRE_OFFLINE if status == C.STATUS_OFFLINE else status,
                                          icon_hash=self.server.icon_hash(uin), compact=compact)
                if body and len(body) + len(record) > BUDDY_BATCH_BYTES:
                    break
                body.extend(record)
                index += 1
            if not await self.send_snac(C.BUDDY, C.BUDDY_ARRIVED, bytes(body)):
                return

    async def notify_status(self, uin: int, status: int) -> None:
        icon_hash = self.server.icon_hash(uin)
        if status == C.STATUS_OFFLINE and icon_hash:
            # У «ушёл» (03/0C) нет ничего, кроме UIN, — примета аватарки в нём
            # не поместится, и контакт, не в сети с самого входа, картинки в
            # карточке никогда бы не получил. Поэтому офлайн с фото уходит как
            # 03/0B со статусом «не в сети»: Jimm показывает его офлайн, звук
            # «в сети» не играет, а примету запоминает.
            status = C.STATUS_WIRE_OFFLINE
        elif status == C.STATUS_OFFLINE:
            await self.send_snac(C.BUDDY, C.BUDDY_DEPARTED, blocks.buddy_departed(uin))
            return
        await self.send_snac(C.BUDDY, C.BUDDY_ARRIVED,
                             blocks.user_info(str(uin), status=status,
                                              signon_time=self.signon_time,
                                              icon_hash=icon_hash))

    # --- сообщения ------------------------------------------------------

    async def on_icbm_send(self, s: Snac) -> None:
        r = s.reader()
        cookie = r.read(8)            # идентификатор сообщения, по нему клиент ставит галочку
        channel = r.u16()
        target = r.pstr8().decode("latin-1", "replace")
        tlvs = r.tlvs()

        if channel == 1:
            body = tlvs.get(0x0002) or b""
            text = blocks.parse_message_fragments(body, self.server.fallback_encoding)
        elif channel == 4:
            body = tlvs.get(0x0005) or b""
            text = blocks.parse_old_icq_message(body, self.server.fallback_encoding)
        else:
            log.info("сообщение в необслуживаемом канале %d", channel)
            return

        if not text.strip():
            return
        if not target.isdigit():
            log.warning("нечисловой получатель %r", target)
            return

        self.got_messages += 1
        log.info("от телефона → %s: %d симв., канал %d, cookie %s",
                 self.server.name_of(target), len(text), channel, cookie[:4].hex())
        log.debug("от телефона → %s: %s", self.server.name_of(target), text[:300])
        if channel == 1 and tlvs.has(C.TLV_TMM_REPLY_TO) and self.server.on_reply is not None:
            # The first line is a short preview for legacy bridges. Only the
            # TLV selects reply mode, never a user-supplied text prefix alone.
            parent = tlvs.get(C.TLV_TMM_REPLY_TO)
            preview, _, body = text.partition("\n")
            if (len(parent) != 8 or not any(parent) or not body.strip()
                    or not preview.startswith("[") or not preview.endswith("]") or len(preview) > 160):
                log.warning("invalid reply envelope for %s", target)
                return
            sent_id = await self.server.on_reply(int(target), body, int.from_bytes(parent, "big"))
        else:
            sent_id = await self.server.on_outgoing(int(target), text)
        ref = self.server.message_ref(int(target), getattr(sent_id, "message_id", 0))
        if ref and self.quote_enabled(int(target)):
            await self.send_snac(C.ICBM, C.TMM_MESSAGE_REF,
                                 cookie + pstr8(target.encode("ascii")) + ref)
        if not sent_id or not tlvs.has(0x0003):
            return

        # Cookie в подтверждении обязан быть тем же, что прислал клиент:
        # по нему он и находит своё сообщение. Команду мосту подтверждаем
        # сразу: у неё нет номера в Telegram, и прочтения ждать не от кого.
        if self.read_receipts_enabled() and sent_id > 0:
            # New clients show the normal ACK as accepted by the network,
            # and a separate TMM receipt when the peer reads the message.
            self.server.remember_sent(int(target), sent_id, cookie, channel)
            await self.send_ack(cookie, channel, int(target))
            # A read update may arrive while the network send RPC is pending.
            await self.server.confirm_read(int(target), self.server._read_marks.get(int(target), 0))
        elif self.server.ack_on_read and sent_id > 0:
            # Галочку поставим, когда собеседник прочитает сообщение.
            self.server.remember_sent(int(target), sent_id, cookie, channel)
        else:
            await self.send_ack(cookie, channel, int(target))

    def quote_enabled(self, uin: int) -> bool:
        owner = self.server.session if self.service_only else self
        return (owner is not None and (owner.tmm_version or (0, 0)) >= (0, 85)
                and self.server.on_quote is not None and self.server.quote_supported(uin))

    async def on_quote(self, s: Snac) -> None:
        if self.service_only or (self.tmm_version or (0, 0)) < (0, 85) or self.server.on_quote is None:
            await self.send_error(C.SSBI, 1, s.request_id)
            return
        try:
            reader = s.reader()
            target, source = reader.pstr8().decode("ascii"), reader.pstr8().decode("ascii")
            message_id = int.from_bytes(reader.read(8), "big")
            if reader.left or not target.isdigit() or not source.isdigit() or not message_id:
                raise ValueError("invalid quote request")
        except (ProtocolError, ValueError, UnicodeError, IndexError):
            await self.send_error(C.SSBI, 1, s.request_id)
            return
        # A repeated request after a delayed response must not forward twice.
        key = (s.request_id, target, source, message_id)
        results = getattr(self, "quote_results", None)
        if results is None:
            self.quote_results = results = {}
        if key not in results:
            future = asyncio.get_running_loop().create_future()
            results[key] = future  # store before await, including simultaneous duplicate requests
            try:
                error = await self.server.on_quote(int(target), int(source), message_id)
            except asyncio.CancelledError:
                future.cancel()
                raise
            except Exception:
                log.exception("не удалось процитировать %s в %s", source, target)
                error = "Не удалось процитировать сообщение."
            future.set_result(error)
            if len(results) > 32:
                for old_key in list(results):
                    if old_key != key and results[old_key].done():
                        del results[old_key]
                        if len(results) <= 32:
                            break
        error = await asyncio.shield(results[key])
        await self.send_snac(C.SSBI, C.SSBI_QUOTE_ACK,
                             bytes([1 if error else 0]) + error.encode("utf-8")[:1000],
                             request_id=s.request_id)

    def read_receipts_enabled(self) -> bool:
        return not self.service_only and (self.tmm_version or (0, 0)) >= (1, 11)

    async def send_ack(self, cookie: bytes, channel: int, uin: int) -> bool:
        return await self.send_snac(C.ICBM, C.ICBM_ACK,
                                    cookie + struct.pack(">H", channel)
                                    + pstr8(str(uin).encode("ascii")))

    async def send_read_receipt(self, cookie: bytes, uin: int) -> bool:
        return await self.send_snac(C.ICBM, C.TMM_MESSAGE_READ,
                                    cookie + pstr8(str(uin).encode("ascii")))

    def phone_media(self, uin: int, text: str, attach: str) -> tuple[str, str]:
        if not attach.startswith("audio:"):
            return self.video_link_text(uin, text, attach), attach
        owner = self.server.session if self.service_only else self
        if owner is None or not owner.extended:
            return text, attach
        # Старый V8 знает только «Скачать файл». У нового V8 один токен
        # для фрагмента и оригинала, даже если мини-сервер ссылок выключен.
        audio_actions = self.audio_actions
        if not audio_actions and (owner.profile_name == "v8" or owner.media.get("bart_parts16")
                or (owner.device and profiles.matches(profiles.BUILTIN["v8"], owner.device))):
            return text, "file:" + attach[6:]
        url = ""
        try:
            if self.server.audio_link:
                url = self.server.audio_link(uin, attach)
        except Exception:
            log.warning("не удалось сохранить ссылку на %s", attach, exc_info=True)
        if audio_actions or (url and (owner.tmm_version or (0, 0)) >= (1, 37)):
            text = f"[аудио]({url})\n{text}"
        elif url:
            text = f"{text}\nПолная запись: {url}"
        return text, attach

    @property
    def audio_actions(self) -> bool:
        owner = self.server.session if self.service_only else self
        return owner is not None and owner.media.get("audio_actions") == 1

    def video_link_text(self, uin: int, text: str, attach: str) -> str:
        # История может идти по служебному соединению без сведений о телефоне.
        owner = self.server.session if self.service_only else self
        if owner is None or (owner.tmm_version or (0, 0)) < (0, 77) or not attach.startswith("video:"):
            return text
        browser_video = owner.browser_video if owner.browser_video is not None else owner.profile_name == "v3"
        if not browser_video:
            return text
        if self.server.video_link is None:
            return text
        try:
            url = self.server.video_link(uin, attach)
        except Exception:
            log.exception("не удалось создать ссылку на %s", attach)
            return text
        return link_text(text, url) if url else text

    def sender_name_tlv(self, uin: int) -> bytes:
        """Имя временного контакта вместе с сообщением, без запроса профиля.

        item_to_uin — список, выданный именно этому телефону при входе,
        включая случай повторного использования списка из RMS.
        """
        if (self.tmm_version or (0, 0)) < (1, 20) or uin in self.item_to_uin.values():
            return b""
        contact = self.server.storage.contact_by_uin(uin)
        if contact is None:
            return b""
        # The client accepts at most 256 UTF-8 bytes. 64 Unicode characters
        # fit even for four-byte code points; ordinary aliases keep their limit.
        name = contact.title.replace("\x00", "").replace("\r", " ").replace("\n", " ").strip()
        name = name[:max(0, min(self.server.alias_max_chars, 64))].strip()
        return tlv(C.TLV_TMM_SENDER_NAME, name.encode("utf-8")) if name else b""

    async def deliver(self, uin: int, text: str, wait_ack: bool = False,
                      row_id: int | None = None, url: str = "", attach: str = "",
                      message_id: int | str = 0, silent: bool = False, outgoing_at: int = 0) -> bool:
        """Отправляет текст телефону. True — кадры ушли в сокет.

        В режиме подтверждений сообщение уходит расширенным форматом (канал 2),
        а запись из очереди удалит уже пришедшее позже SNAC 04/0B. Ждать его
        здесь нельзя: очередь встала бы на всё время ожидания.
        """
        members = album_members(attach)
        quotes = self.quote_enabled(uin)
        if quotes and not message_id and row_id:
            message_id = self.server.storage.pending_message_id(row_id)
        if members and (not message_id or "/" not in members[0]):
            # Telegram read markers use the last message in the album.
            message_id = photo_quote_source(members[0])
        limit = MAX_ALBUM_PHOTOS if self.photo_albums else 1
        if self.extended and len(members) > limit:
            # Only the last photo group acknowledges the original queue row,
            # just as for multipart text.
            for index, part in enumerate(album_parts(members, limit)):
                start = index * limit
                last = start + limit >= len(members)
                source = photo_quote_source(members[start], continuation=True) if index else message_id
                if not await self.deliver(uin, text if index == 0 else "[фото]", wait_ack,
                                          row_id if last else None, url if index == 0 else "",
                                          part, source, silent, outgoing_at):
                    return False
            return True
        text, attach = self.phone_media(uin, text, attach)
        music_marker = attach.startswith("audio:") and text.startswith("[аудио](")
        limit = self.server.max_message_chars
        if music_marker and text.find("\n") >= limit:
            # Телефон разбирает ссылку целиком, в том числе при коротком лимите подписи.
            marker, _, caption = text.partition("\n")
            parts = [marker] + (_split_text(caption, limit) if caption else [])
        else:
            parts = _split_text(text, limit)
        # Это отправка, не доставка: доставку по каналу 2 подтверждает сам
        # телефон (строка «телефон подтвердил» ниже), по каналу 1 подтверждений
        # нет вовсе — там «ушло в сокет» и есть всё, что мы знаем.
        log.info("телефону ← %s: %d симв.%s, канал %d%s — %s",
                 self.server.name_of(uin), len(text),
                 f" в {len(parts)} частях" if len(parts) > 1 else "",
                 2 if wait_ack else 1, ", со ссылкой" if url else "",
                 "ждём подтверждения" if wait_ack else "без подтверждения")
        log.debug("телефону ← %s: %s", self.server.name_of(uin), text[:300])
        # Вложение — только расширенному клиенту: TLV после тела сообщения с
        # токеном, по которому он потом попросит снимок. Обычному Jimm
        # ничего не добавляем — он получит пометку [фото] в тексте, как и было.
        ref = self.server.message_ref(uin, message_id) if quotes else b""
        ref_tlv = tlv(C.TLV_TMM_MESSAGE_REF, ref) if ref else b""
        if outgoing_at and self.outgoing_copies:
            ref_tlv += tlv(C.TLV_TMM_OUTGOING, struct.pack(">I", outgoing_at & 0xffffffff))
        sender_name = self.sender_name_tlv(uin)
        silent_tlv = tlv(C.TLV_TMM_SILENT, b"\x01") if silent and self.quiet_delivery else b""
        extra = b""
        if attach and self.extended:
            token = blocks.attachment_tokens(attach, lambda item: self.server.register_attachment(uin, item),
                                             self.photo_albums)
            if token:
                kind = blocks.attachment_kind(attach, self.audio_actions)
                extra = tlv(C.TLV_TMM_ATTACH, bytes([kind]) + token)
                log.info("телефону ← %s: вложение %s, токен %s",
                         self.server.name_of(uin), attach, token[:4].hex())
        for index, part in enumerate(parts):
            cookie = blocks.new_cookie()
            sender = blocks.user_info(str(uin), signon_time=self.signon_time)
            # Для длинной подписи ссылка находится в первой части; токен
            # нужен там же, чтобы меню сохранило оба способа просмотра.
            video_link_part = attach.startswith("video:") and "[видео](" in part
            with_attachment = index == 0 if music_marker else (index == len(parts) - 1 or video_link_part)
            tail = extra if with_attachment else b""

            if wait_ack:
                # Ссылку отдаём только с последней частью: клиент показывает
                # её отдельной строкой, и двоить её ни к чему.
                part_url = url if index == len(parts) - 1 else ""
                body = (cookie + struct.pack(">H", 2) + sender
                        + tlv(0x0005, blocks.channel2_message(cookie, part, part_url))
                        + tail + ref_tlv + silent_tlv + (sender_name if index == 0 else b""))
            else:
                body = (cookie + struct.pack(">H", 1) + sender
                        + tlv(0x0002, blocks.message_fragments(part))
                        + tlv(0x0006, b"") + tail + ref_tlv + silent_tlv
                        + (sender_name if index == 0 else b""))

            # Запись считаем доставленной по подтверждению последней части.
            if wait_ack and row_id is not None and index == len(parts) - 1:
                if len(self.server.awaiting) > AWAITING_LIMIT:
                    self.server.awaiting.clear()   # телефон не отвечает — не копим
                self.server.awaiting[cookie] = row_id

            if not await self.send_snac(C.ICBM, C.ICBM_INCOMING, body):
                self.server.awaiting.pop(cookie, None)
                return False
            log.debug("   часть %d/%d ушла, cookie %s%s", index + 1, len(parts),
                      cookie[:4].hex(), " — ждём подтверждения" if wait_ack and row_id else "")
        self.sent_messages += 1
        return True

    async def on_icbm_typing(self, s: Snac) -> None:
        """Владелец печатает в окне чата — передаём это в Telegram."""
        r = s.reader()
        r.read(8)                     # пустой cookie
        r.u16()                       # канал
        target = r.pstr8().decode("latin-1", "replace")
        flag = r.u16() if r.left >= 2 else 0
        log.debug("телефон %s в чате %s", "печатает" if flag == 0x0002 else "перестал печатать",
                  self.server.name_of(target))
        if target.isdigit():
            await self.server.on_typing(int(target), flag == 0x0002)

    async def notify_typing(self, uin: int, active: bool) -> None:
        await self.send_snac(C.ICBM, C.ICBM_CLIENT_EVENT,
                             blocks.typing_packet(uin, active))

    async def on_service_request(self, s: Snac) -> None:
        """Клиент просит адрес дополнительного сервиса.

        Аватарки живут в семействе 0x10, и за ними клиент идёт отдельным
        соединением — присылаем адрес того же сервера и cookie на один вход.
        Остальные сервисы отвечаем отказом, иначе клиент будет ждать впустую.
        """
        family = struct.unpack(">H", s.data[:2])[0] if len(s.data) >= 2 else 0
        # Служба 0x10 нужна и без аватарок, если подключился TeleMotoMax:
        # по ней он забирает снимки из сообщений.
        if family != C.SSBI or not (self.server.avatars_enabled or self.extended):
            log.debug("запрошен сервис 0x%04x — отвечаю отказом", family)
            await self.send_error(C.OSERVICE, 0x0001, s.request_id)
            return

        cookie = self.server.new_cookie("bart")
        body = (tlv_u16(C.TLV_SERVICE_ID, C.SSBI)
                + tlv(C.TLV_BOS_ADDRESS,
                      self.server.service_address(self.writer).encode())
                + tlv(C.TLV_AUTH_COOKIE, cookie))
        log.debug("отправляю клиента за аватарками на %s",
                  self.server.service_address(self.writer))
        await self.send_snac(C.OSERVICE, C.SERVICE_REDIRECT, body,
                             request_id=s.request_id)

    async def on_file_upload(self, s: Snac) -> None:
        """Файл с телефона: части 10/08 — UIN, номер части, всего частей,
        общий размер (4 байта), кусок; хвостом первой части — имя файла и
        (TeleMotoMax 0.45+) байт вида: 0 документом, 1 фото, 2 видео.
        Части пишутся во временный файл на диске, по последней мост
        отправляет его в чат и отвечает 10/03."""
        if not self.extended:
            return
        r = Reader(s.data)
        try:
            target = r.pstr8().decode("latin-1")
            part, total = r.u16(), r.u16()
            size = r.u32()
            chunk = r.read(r.u16())
            name = r.pstr8().decode("utf-8", "replace") if r.left else ""
            kind = r.u8() if r.left else 0
        except Exception:
            log.warning("негодная часть файла от телефона")
            return
        if not target.isdigit():
            return
        if not self._valid_upload_part(s, target, part, total, file=True):
            return
        limit = int(self.profile.get("file_max_mb", self.server.cfg.tmm_file_max_mb)) * 1024 * 1024
        if part == 1:
            self._drop_file_upload()
            if size > limit:
                log.warning("файл «%s» с телефона %d КБ больше потолка %d МБ — отказываюсь",
                            name, size // 1024, limit // 1024 // 1024)
                await self.send_snac(C.SSBI, C.SSBI_UPLOAD_ACK,
                                     pstr8(target.encode()) + b"\x01", request_id=s.request_id)
                return
            self.file_name = os.path.basename(name.replace("\\", "/")) or "file.bin"
            self.file_kind = kind if kind in (1, 2) else 0
            self.file_size = size
            self.file_got = 0
            self.file_started = time.time()
            self.file_path = os.path.join(self.server.upload_dir,
                                          f"up-{os.urandom(6).hex()}-{self.file_name}")
            try:
                os.makedirs(self.server.upload_dir, exist_ok=True)
                with open(self.file_path, "wb"):
                    pass
            except OSError:
                log.exception("не могу завести файл для приёма")
                self.file_path = ""
                return
        elif self.file_path and time.time() - self.file_started > UPLOAD_TIMEOUT:
            log.warning("части файла идут дольше %d с — начинаю заново", UPLOAD_TIMEOUT)
            self._drop_file_upload()
        if not self.file_path:
            return
        with open(self.file_path, "ab") as fh:
            fh.write(chunk)
        self.file_got += len(chunk)
        if self.file_got > limit:
            log.warning("файл с телефона вырос больше потолка — отказываюсь")
            self._drop_file_upload()
            await self.send_snac(C.SSBI, C.SSBI_UPLOAD_ACK,
                                 pstr8(target.encode()) + b"\x01", request_id=s.request_id)
            return
        if part < total:
            return
        path, name = self.file_path, self.file_name
        kind = getattr(self, "file_kind", 0)
        self.file_path = ""
        log.info("файл «%s» с телефона для %s: %d КБ — отправляю %s",
                 name, self.server.name_of(int(target)), self.file_got // 1024,
                 {1: "фотографией", 2: "видео"}.get(kind, "документом"))
        ok = False
        try:
            if self.server.on_file is not None:
                ok = await self.server.on_file(int(target), path, name, kind)
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass
        await self.send_snac(C.SSBI, C.SSBI_UPLOAD_ACK,
                             pstr8(target.encode()) + (b"\x00" if ok else b"\x01"),
                             request_id=s.request_id)

    def _drop_file_upload(self) -> None:
        if self.file_path:
            try:
                os.unlink(self.file_path)
            except OSError:
                pass
        self.file_path = ""

    def _valid_upload_part(self, s: Snac, target: str, part: int, total: int, *, file: bool = False) -> bool:
        """Keep cancelled/interleaved uploads from splicing into another transfer.

        The standard SNAC reference is echoed in ACKs; reference zero remains
        valid for older TeleMotoMax clients.
        """
        if not 1 <= part <= total <= 65535:
            return False
        prefix = "_file_upload" if file else "_media_upload"
        key = (target, s.subtype, s.request_id, total)
        if part == 1:
            setattr(self, prefix + "_key", key)
            setattr(self, prefix + "_next", 2)
            return True
        if getattr(self, prefix + "_key", None) != key or getattr(self, prefix + "_next", 0) != part:
            return False
        setattr(self, prefix + "_next", part + 1)
        return True

    async def on_photo_upload(self, s: Snac) -> None:
        """Снимок с камеры телефона: части 10/02, ответ 10/03.

        Расширение TeleMotoMax; обычный Jimm этого не шлёт."""
        if not self.extended:
            return
        r = Reader(s.data)
        try:
            target = r.pstr8().decode("latin-1")
            part, total = r.u16(), r.u16()
            chunk = r.read(r.u16())
        except Exception:
            log.warning("негодная часть снимка от телефона")
            return
        if not target.isdigit():
            return
        if not self._valid_upload_part(s, target, part, total):
            return
        uin = int(target)
        if part == 1:
            self.upload = bytearray()
            self.upload_started = time.time()
        elif self.upload is not None and time.time() - self.upload_started > UPLOAD_TIMEOUT:
            # Телефон оборвался на середине: держать мегабайт недосбора
            # до конца сессии незачем.
            log.warning("части снимка идут дольше %d с — бросаю недособранное",
                        UPLOAD_TIMEOUT)
            self.upload = None
        if self.upload is None:
            return                      # первая часть потерялась — ждать нечего
        self.upload += chunk
        log.debug("снимок с камеры: часть %d/%d, всего %d байт", part, total, len(self.upload))
        if len(self.upload) > C.UPLOAD_MAX_BYTES:
            log.warning("снимок с камеры больше %d КБ — отказываюсь",
                        C.UPLOAD_MAX_BYTES // 1024)
            self.upload = None
            await self.send_snac(C.SSBI, C.SSBI_UPLOAD_ACK,
                                 pstr8(target.encode()) + b"\x01", request_id=s.request_id)
            return
        if part < total:
            return
        data, self.upload = bytes(self.upload), None
        log.info("снимок с камеры для %s: %d КБ — отправляю",
                 self.server.name_of(uin), len(data) // 1024)
        ok = await self.server.on_photo(uin, data)
        await self.send_snac(C.SSBI, C.SSBI_UPLOAD_ACK,
                             pstr8(target.encode()) + (b"\x00" if ok else b"\x01"),
                             request_id=s.request_id)

    async def on_voice_upload(self, s: Snac) -> None:
        """Голосовое, записанное на телефоне: части 10/04, ответ 10/03.

        От снимка отличается длительностью перед куском — она нужна, чтобы
        в Telegram и MAX это было именно голосовым, а не файлом."""
        await self._timed_upload(s, "голосовое", self.server.on_voice)

    async def on_video_upload(self, s: Snac) -> None:
        """«Кружок» с камеры телефона: части 10/05, та же раскладка, что у
        голосового (длительность перед куском, тип записи хвостом первой
        части), ответ 10/03."""
        await self._timed_upload(s, "кружок", self.server.on_video)

    async def _timed_upload(self, s: Snac, what: str, deliver) -> None:
        if not self.extended:
            return
        r = Reader(s.data)
        try:
            target = r.pstr8().decode("latin-1")
            part, total = r.u16(), r.u16()
            seconds = r.u16()
            chunk = r.read(r.u16())
            # Хвостом первой части клиент говорит, в чём он записал; старый
            # клиент ничего не приписывает — тогда тип остаётся пустым.
            kind = r.pstr8().decode("latin-1") if r.left else ""
        except Exception:
            log.warning("негодная часть: %s от телефона", what)
            return
        if not target.isdigit():
            return
        if not self._valid_upload_part(s, target, part, total):
            return
        if part == 1:
            self.upload = bytearray()
            self.upload_seconds = seconds
            self.upload_kind = kind
            self.upload_started = time.time()
        elif self.upload is not None and time.time() - self.upload_started > UPLOAD_TIMEOUT:
            log.warning("части (%s) идут дольше %d с — начинаю заново", what, UPLOAD_TIMEOUT)
            self.upload = None
        if self.upload is None:
            return
        self.upload += chunk
        if len(self.upload) > C.UPLOAD_MAX_BYTES:
            log.warning("%s больше %d КБ — отказываюсь", what, C.UPLOAD_MAX_BYTES // 1024)
            self.upload = None
            await self.send_snac(C.SSBI, C.SSBI_UPLOAD_ACK,
                                 pstr8(target.encode()) + b"\x01", request_id=s.request_id)
            return
        if part < total:
            return
        data, self.upload = bytes(self.upload), None
        log.info("%s с телефона для %s: %d с, %d КБ%s — отправляю", what,
                 self.server.name_of(int(target)), self.upload_seconds, len(data) // 1024,
                 f", запись {self.upload_kind}" if self.upload_kind else "")
        ok = await deliver(int(target), data, self.upload_seconds)
        await self.send_snac(C.SSBI, C.SSBI_UPLOAD_ACK,
                             pstr8(target.encode()) + (b"\x00" if ok else b"\x01"),
                             request_id=s.request_id)

    def _bart_part_size(self, length: int) -> int:
        owner = (self.server.session if self.service_only else None) or self
        if self.media.get("bart_parts16"):
            return C.VIDEO_PART_BYTES
        small_heap = (owner.profile_name == "v3"
                      or (owner.device is not None and 0 < owner.device.memory_kb < 2048))
        preferred = 12 * 1024 if small_heap else C.VIDEO_PART_BYTES
        # Part/total are bytes. Keep large replies representable, and create
        # only the current slice rather than duplicating the entire clip.
        return max(preferred, (length + 254) // 255)

    async def _send_bart_parts(self, target: int, token: bytes, data: bytes,
                               kind: int, request_id: int) -> None:
        size = self._bart_part_size(len(data))
        if size > C.VIDEO_PART_BYTES:
            await self.send_error(C.SSBI, 0x0001, request_id,
                                  "Файл слишком большой для загрузки в приложении")
            return
        total = max(1, (len(data) + size - 1) // size)
        wide_parts = total > 255 and self.media.get("bart_parts16", False)
        if total > (65535 if wide_parts else 255):
            await self.send_error(C.SSBI, 0x0001, request_id, "Файл слишком большой")
            return
        for index in range(total):
            chunk = data[index * size:(index + 1) * size]
            if not await self.send_snac(C.SSBI, C.SSBI_ICQ_REPLY,
                    blocks.icon_reply(target, token, chunk, kind, index + 1, total,
                                      wide_parts=wide_parts),
                    request_id=request_id):
                return

    async def on_icon_request(self, s: Snac) -> None:
        """SNAC 10/06 — клиент просит аватарку контакта или, по токену,
        снимок из сообщения (расширение TeleMotoMax, тип приметы 0x0080)."""
        r = Reader(s.data)
        target = ""
        try:
            target = r.pstr8().decode("latin-1")
            r.u8()                                   # число примет, у Jimm всегда одна
            bart_type = r.u16()
            flags = r.u8()                           # у Jimm 0x01; TeleMotoMax: 0x20/0x10 — ролик боком всегда/никогда
            token = r.read(r.u8())
        except Exception:
            bart_type, token, flags = C.BART_ICON, b"", 0
        if not target.isdigit():
            return
        if bart_type != C.BART_ICON:
            # Запрос виден сразу: между ним и ответом мост качает и
            # перекодирует — по журналу должно быть понятно, что телефон
            # попросил и сколько это заняло, даже если ответа так и не будет.
            log.info("телефон просит %s для %s%s%s", C.BART_NAMES.get(bart_type, f"примету 0x{bart_type:04x}"),
                     self.server.name_of(int(target)),
                     "" if flags in (0, 1) else f", флаги 0x{flags:02x}",
                     f", кусок {token[16] + 1}" if len(token) > 16 and token[16] else "")
            log.debug("запрос приметы 0x%04x от %s, сессия %s", bart_type, self.peer,
                      "расширенная" if self.extended else "обычная")
            if not self.extended:
                log.warning("примета 0x%04x: клиент не опознан как TeleMotoMax — "
                            "отвечаю как на аватарку", bart_type)
        if bart_type == C.BART_HISTORY and self.extended:
            # История чата на отдельный экран: в «хеше» — сколько сообщений
            # (2 байта), сколько телефон уже показал (2 байта) и вид ответа
            # (1 байт: 1 — с заголовком «есть ещё»). Текст уходит тем же
            # 10/07 вместо картинки.
            count = struct.unpack(">H", token[:2])[0] if len(token) >= 2 else 0
            offset = struct.unpack(">H", token[2:4])[0] if len(token) >= 4 else 0
            paged = len(token) >= 5 and token[4] == 1
            try:
                got = await self.server.history_text(int(target), count, offset)
            except HistoryLoadError as exc:
                await self.send_error(C.SSBI, 0x0001, s.request_id, str(exc))
                return
            if got is None:
                await self.send_error(C.SSBI, 0x0001, s.request_id, "История недоступна")
                return
            rows, more = got
            rows = [(*self.phone_media(int(target), row[0], row[1]), *row[2:]) for row in rows]
            data = blocks.history_records(rows, C.HISTORY_MAX_BYTES,
                                          lambda attach: self.server.register_attachment(
                                              int(target), attach),
                                          # 0.72 и 0.73 бит объявили, но проверку
                                          # записи под него не поправили — им нельзя.
                                          threads=(self.tmm_version or (0, 0)) >= (0, 74),
                                          quotes=self.quote_enabled(int(target)), albums=self.photo_albums,
                                          page_more=more if paged else None, audio_files=self.audio_actions)
            log.info("история для %s отдана: %d байт%s", self.server.name_of(target), len(data),
                     f", сдвиг {offset}" if offset else "")
            await self.send_snac(C.SSBI, C.SSBI_ICQ_REPLY,
                                 blocks.icon_reply(int(target), token, data, C.BART_HISTORY),
                                 request_id=s.request_id)
            return
        if bart_type == C.BART_PHONEBOOK and self.extended:
            if (not self.ready or self.service_only or not self.server.phonebook
                    or len(token) != 16 or token[:2] != b"P1"):
                await self.send_error(C.SSBI, 0x0001, s.request_id, "Телефонная книга недоступна")
                return
            offset = int.from_bytes(token[2:6], "big")
            count = max(1, min(token[6], 30))
            if (offset == 0 and token[7]) or self._phonebook is None:
                self._phonebook = await self.server.phonebook()
            rows, partial = self._phonebook
            data = blocks.phonebook_page(rows, partial, offset, count)
            await self._send_bart_parts(int(target), token, data, bart_type, s.request_id)
            return
        if bart_type == C.BART_CHATS and self.extended:
            # Весь список чатов: и те, что в контакт-листе, и те, что в него
            # не влезли, — иначе написать давнему собеседнику не с чего.
            rows = await self.server.chat_list()
            if token[:2] == b"P1":
                offset = int.from_bytes(token[2:4], "big")
                count = max(1, min(token[4], 30))
                page = rows[offset:offset + count]
                data = b"CP1" + bytes([offset + count < len(rows)]) + blocks.chat_records(page, C.CHATS_MAX_BYTES)
            else:
                data = blocks.chat_records(rows, C.CHATS_MAX_BYTES)
            log.info("список чатов отдан телефону: %d чатов, %d байт",
                     len(rows), len(data))
            await self._send_bart_parts(int(target), token, data, C.BART_CHATS, s.request_id)
            return
        if bart_type == C.BART_OPEN and self.extended:
            # Телефон просит вернуть чат в список: снимаем скрытие и шлём
            # последнее сообщение, чтобы в клиенте появилась переписка.
            wanted = struct.unpack(">I", token[:4])[0] if len(token) >= 4 else 0
            try:
                ok = await self.server.open_chat(wanted)
            except Exception as exc:
                log.warning("чат %s не открыт: %s", self.server.name_of(wanted), exc)
                await self.send_error(C.SSBI, 0x0001, s.request_id,
                                      self.server.history_error(exc))
                return
            log.info("телефон просит открыть чат %s: %s",
                     self.server.name_of(wanted), "открыт" if ok else "не вышло")
            await self.send_snac(C.SSBI, C.SSBI_ICQ_REPLY,
                                 blocks.icon_reply(int(target), token,
                                                   b"\x00" if ok else b"\x01", C.BART_OPEN),
                                 request_id=s.request_id)
            return
        if bart_type in (C.BART_VIDEO, C.BART_VOICE) and self.extended:
            voice = bart_type == C.BART_VOICE
            rotate = "always" if flags & 0x20 else ("never" if flags & 0x10 else "auto")
            # Кусок ролика: телефон дописывает к токену байт с номером куска
            # («Дальше»). Токен вложения — ровно 16 байт, так что лишний
            # байт ни с чем не спутать.
            segment = token[16] if len(token) > 16 else 0
            token = token[:16]
            got = await (self.server.voice(token) if voice
                         else self.server.video(token, rotate, segment))
            what = "голосовое" if voice else "ролик"
            if not got:
                log.info("%s по токену %s не найдено или не перекодировалось",
                         what, token[:4].hex())
                await self.send_error(C.SSBI, 0x0001, s.request_id)
                return
            log.info("%s для %s отдано: %d байт", what, self.server.name_of(target), len(got))
            await self._send_bart_parts(int(target), token, got, bart_type, s.request_id)
            return
        if bart_type == C.BART_FILE and self.extended:
            got = await self.server.file(token)
            if not got:
                log.info("файл по токену %s не найден или не скачался", token[:4].hex())
                await self.send_error(C.SSBI, 0x0001, s.request_id)
                return
            name, data = got
            # Имя — хвостом… нет, головой первой части: клиент открывает
            # файл до того, как начнёт писать в него первый кусок.
            data = pstr8(name.encode("utf-8")[:200]) + data
            log.info("файл %s для %s отдан: %d байт", name, self.server.name_of(target), len(data))
            await self._send_bart_parts(int(target), token, data, C.BART_FILE, s.request_id)
            return
        if bart_type == C.BART_PHOTO:
            # «Фото боком» — те же флаги, что у ролика: 0x20 всегда, 0x10 никогда.
            rotate = "always" if flags & 0x20 else ("never" if flags & 0x10 else "auto")
            got = await self.server.attachment(token, rotate)
            size_note = ""
            if got is not None and flags & C.BART_PHOTO_SMALL:
                # The provider has already applied the phone's rotation and size limits.
                # Limit decoded pixels too for a handset that could not open that JPEG.
                preview = photos.shrink(got, 96, 96, len(got))
                if preview:
                    got, width, height = preview
                    size_note = f", копия для малой памяти {width}×{height}"
                else:
                    got = None
            if got is None:
                log.info("снимок по токену %s не найден или не скачался", token[:4].hex())
                await self.send_error(C.SSBI, 0x0001, s.request_id)
                return
            log.info("снимок для %s отдан: %d байт%s", self.server.name_of(target), len(got), size_note)
            await self.send_snac(C.SSBI, C.SSBI_ICQ_REPLY,
                                 blocks.icon_reply(int(target), token, got, C.BART_PHOTO),
                                 request_id=s.request_id)
            return
        got = await self.server.avatar(int(target))
        if got is None:
            log.debug("аватарки для UIN %s нет", target)
            await self.send_error(C.SSBI, 0x0001, s.request_id)
            return
        icon_hash, image = got
        log.info("аватарка %s отдана: %d байт", self.server.name_of(target), len(image))
        await self.send_snac(C.SSBI, C.SSBI_ICQ_REPLY,
                             blocks.icon_reply(int(target), icon_hash, image),
                             request_id=s.request_id)

    async def on_icbm_client_ack(self, s: Snac) -> None:
        """Клиент подтвердил получение — теперь запись можно убрать из очереди."""
        cookie = s.data[:8]
        row_id = self.server.awaiting.pop(cookie, None)
        r = Reader(s.data)
        r.read(8)
        r.u16()
        target = r.pstr8().decode("latin-1", "replace") if r.left else ""
        log.info("телефон подтвердил получение: %s, cookie %s%s",
                 self.server.name_of(target) if target else "?", cookie[:4].hex(),
                 "" if row_id else " (повтор или без записи в очереди)")
        log.debug("   в ожидании подтверждений ещё %d", len(self.server.awaiting))
        if self.server.ack_works is None:
            log.info("телефон подтверждает получение — работаем с подтверждениями")
            self.server.ack_works = True
        if row_id is not None:
            self.server.storage.drop_pending(row_id)


_SSI_TYPE_NAMES = {C.SSI_TYPE_BUDDY: "контакт", C.SSI_TYPE_GROUP: "группа",
                   C.SSI_TYPE_PERMIT: "видимый список", C.SSI_TYPE_DENY: "невидимый список",
                   C.SSI_TYPE_IGNORE: "игнор"}


def _describe_ssi(items) -> str:
    """Элементы контакт-листа одной строкой: «контакт 100001, невидимый список 100002»."""
    parts = []
    for name, group_id, item_id, item_type, _extra in items:
        kind = _SSI_TYPE_NAMES.get(item_type, f"тип 0x{item_type:04x}")
        label = name.decode("latin-1", "replace") or f"#{item_id}"
        parts.append(f"{kind} {label}")
    return ", ".join(parts) or "пусто"


def _chunked(items: list[bytes], limit: int):
    """Режет элементы контакт-листа на порции, влезающие в один SNAC."""
    chunk: list[bytes] = []
    size = 0
    for item in items:
        if chunk and size + len(item) > limit:
            yield chunk, False
            chunk, size = [], 0
        chunk.append(item)
        size += len(item)
    yield chunk, True


def _split_text(text: str, limit: int) -> list[str]:
    if len(text) <= limit:
        return [text]
    parts, rest = [], text
    while len(rest) > limit:
        cut = rest.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = rest.rfind(" ", 0, limit)
        if cut < limit // 2:
            cut = limit
        parts.append(rest[:cut].rstrip())
        rest = rest[cut:].lstrip()
    if rest:
        parts.append(rest)
    return parts


class OscarServer:
    """Слушает порт 5190 и обслуживает единственный телефон владельца."""

    def __init__(self, cfg, storage: Storage,
                 on_outgoing: Callable[[int, str], Awaitable[bool]],
                 roster: Callable[[], list[Contact]],
                 status_of: Callable[[int], int] | None = None,
                 chat_info: Callable[[int], Awaitable[dict | None]] | None = None,
                 search: Callable[[str], Awaitable[list[dict]]] | None = None,
                 verdict_for: Callable[[int, bool], str] | None = None,
                 on_remove: Callable[[int, bool], Awaitable[None]] | None = None,
                 on_privacy: Callable[[int, bool], Awaitable[None]] | None = None,
                 avatar: Callable[[int], Awaitable[tuple[bytes, bytes] | None]] | None = None,
                 icon_hash: Callable[[int], bytes | None] | None = None,
                 fetch_attachment: Callable[[int, str, str], Awaitable[bytes | None]] | None = None,
                 fetch_history: Callable[..., Awaitable[
                     tuple[list[tuple], bool] | None]] | None = None,
                 fetch_video: Callable[[int, str, str], Awaitable[bytes | None]] | None = None,
                 on_photo: Callable[[int, bytes], Awaitable[bool]] | None = None,
                 fetch_voice: Callable[[int, str], Awaitable[bytes | None]] | None = None,
                 on_voice: Callable[[int, bytes, int], Awaitable[bool]] | None = None,
                 on_video: Callable[[int, bytes, int], Awaitable[bool]] | None = None,
                 on_profile: Callable[[], None] | None = None,
                 fetch_file: Callable[[int, str], Awaitable[tuple[str, bytes] | None]] | None = None,
                 on_file: Callable[[int, str, str, int], Awaitable[bool]] | None = None,
                 chat_list: Callable[[], Awaitable[list]] | None = None,
                 open_chat: Callable[[int], Awaitable[bool]] | None = None,
                 group_paths: Callable[[list], dict[int, str]] | None = None,
                 video_link: Callable[[int, str], str] | None = None,
                 on_quote: Callable[[int, int, int], Awaitable[str]] | None = None,
                 quote_supported: Callable[[int], bool] | None = None,
                 quote_reference: Callable[[int, int | str], int] | None = None,
                 on_quiet_chats: Callable[[], Awaitable[None]] | None = None,
                 phonebook: Callable[[], Awaitable[tuple[list, bool]]] | None = None,
                 audio_link: Callable[[int, str], str] | None = None,
                 on_reply: Callable[[int, str, int], Awaitable[int | None]] | None = None):
        self.cfg = cfg
        self.storage = storage
        self.on_outgoing = on_outgoing
        self.on_reply = on_reply
        self.on_quote = on_quote
        self.quote_supported = quote_supported or (lambda uin: on_quote is not None)
        self.quote_reference = quote_reference
        self.on_quiet_chats = on_quiet_chats
        self.roster = roster
        self.status_of = status_of or (lambda uin: C.STATUS_ONLINE)
        self.chat_info = chat_info or self._no_info
        self.search = search or self._no_search
        # Решает судьбу записи очереди по текущему статусу: send, hold или drop.
        self.verdict_for = verdict_for or (lambda uin, mention=False: "send")
        self.on_remove = on_remove or self._ignore_remove
        self.on_privacy = on_privacy or self._ignore_privacy
        # Аватарки: примета для блока сведений и сама картинка по запросу.
        self.avatars_enabled = bool(getattr(cfg, "avatars", False))
        self.offline_wait = OFFLINE_WAIT
        self.avatar = (avatar or self._no_avatar) if self.avatars_enabled else self._no_avatar
        self.icon_hash = ((icon_hash or (lambda uin: None))
                          if self.avatars_enabled else (lambda uin: None))
        # Снимки для расширенного клиента: токен → (uin, вложение), а сам
        # снимок достаёт мост, когда клиент за ним пришёл.
        self.fetch_attachment = fetch_attachment
        self.video_link = video_link
        self.audio_link = audio_link
        self.attachments: dict[bytes, tuple[int, str, float]] = {}
        # История чата для расширенного клиента — текстом, на отдельный экран.
        self.fetch_history = fetch_history
        # Сам ролик (первые секунды, перекодированный под телефон) по токену.
        self.fetch_video = fetch_video
        # Снимок с камеры телефона — отправить в чат.
        self.on_photo = on_photo or self._no_photo
        # Голосовое по токену — AMR в 3GP под плеер телефона.
        self.fetch_voice = fetch_voice
        # Записанное на телефоне голосовое — отправить в чат.
        self.on_voice = on_voice or self._no_voice
        # «Кружок» с камеры телефона — отправить в чат.
        self.on_video = on_video or self._no_voice
        # Профиль телефона выбран (или сессия сменилась) — мост перечитывает
        # контакт-лист с ограничением этого профиля.
        self.on_profile = on_profile
        # Документ из чата по токену (имя, байты) и файл с телефона (путь
        # на диске моста, имя) — в чат.
        self.fetch_file = fetch_file
        self.on_file = on_file
        self.chat_list = chat_list or self._no_chats
        self.phonebook = phonebook
        self.open_chat = open_chat or self._no_open
        self.group_paths = group_paths       # пути групп для дерева контактов (TeleMotoMax 0.73+)
        self.uin = str(cfg.oscar_uin)
        self.password = cfg.oscar_password
        self.ssi_encoding = cfg.ssi_encoding
        self.fallback_encoding = cfg.ssi_encoding
        self.max_message_chars = cfg.max_message_chars
        self.alias_max_chars = getattr(cfg, "alias_max_chars", 40)
        self.idle_timeout = getattr(cfg, "idle_timeout", 360)
        self.roster_reuse = bool(getattr(cfg, "roster_reuse", True))
        # Куда складывать файлы с телефона, пока идут части.
        self.upload_dir = getattr(cfg, "render_dir", "/tmp") or "/tmp"
        self.use_ack = getattr(cfg, "delivery_ack", True)
        self.typing_prime = getattr(cfg, "typing_prime", True)
        self.ack_timeout = getattr(cfg, "ack_timeout", 30)
        self.ack_works: bool | None = None    # None — ещё не знаем, умеет ли клиент
        self.awaiting: dict[bytes, int] = {}  # cookie -> запись очереди
        self.owner_status = C.STATUS_ONLINE
        self.on_owner_status = None          # сюда мост подставляет свои обработчики
        self.on_typing = self._ignore_typing
        self.ack_on_read = getattr(cfg, "ack_on", "read") == "read"
        self._sent: list[tuple[int, int, bytes, int]] = []   # uin, номер, cookie, канал
        self._read_marks: dict[int, int] = {}  # bounded read watermarks, including early/offline updates
        self._probe_started = 0.0
        self.access = AccessControl(
            allow_from=getattr(cfg, "allow_from", ()),
            max_failures=getattr(cfg, "login_attempts", 5),
            ban_seconds=getattr(cfg, "login_ban_seconds", 300),
            max_connections=getattr(cfg, "max_connections", 8),
        )
        self._wake = asyncio.Event()
        self.session: Session | None = None
        self._active: dict[str, float] = {}     # кто сейчас держит соединения
        self.last_auth_key = b""
        self._cookies: dict[bytes, float] = {}
        self._server: asyncio.AbstractServer | None = None
        # Ссылки на фоновые задачи держим сами: без них сборщик мусора
        # вправе унести задачу на середине, и отправитель однажды просто
        # не проснётся.
        self._own_tasks: set[asyncio.Task] = set()
        self._sessions: set[Session] = set()
        self._stopping = False

    # --- жизненный цикл -------------------------------------------------

    async def start(self) -> None:
        self._stopping = False
        self._server = await asyncio.start_server(
            self._accept, self.cfg.oscar_host, self.cfg.oscar_port)
        self._keep(self.sender_loop())
        log.info("OSCAR слушает %s:%d, UIN владельца %s",
                 self.cfg.oscar_host, self.cfg.oscar_port, self.uin)

    def _keep(self, coro) -> asyncio.Task:
        """Задача, которая переживёт сборщик мусора и пожалуется, если упадёт."""
        task = asyncio.create_task(coro)
        self._own_tasks.add(task)

        def done(t: asyncio.Task) -> None:
            self._own_tasks.discard(t)
            if not t.cancelled() and t.exception() is not None:
                log.error("сбой фоновой задачи сервера", exc_info=t.exception())

        task.add_done_callback(done)
        return task

    async def stop(self) -> None:
        """Закрывает также BART, незавершённый вход и фоновые задачи."""
        self._stopping = True
        listener, self._server = self._server, None
        if listener is not None:
            listener.close()
        tasks = [task for task in self._own_tasks if task is not asyncio.current_task()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        sessions = set(self._sessions)
        if self.session is not None:
            sessions.add(self.session)
        jobs = [task for session in sessions for task in session._tasks
                if task is not asyncio.current_task()]
        await asyncio.gather(*(session.close("остановка моста") for session in sessions))
        await asyncio.gather(*jobs, return_exceptions=True)
        # Recent asyncio versions wait for accepted transports too. Close
        # those first, otherwise a silent BART socket prevents shutdown.
        if listener is not None:
            await listener.wait_closed()

    async def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self._stopping:
            writer.close()
            return
        peer = writer.get_extra_info("peername")
        host = peer[0] if peer else ""

        if not self.access.allowed(host):
            log.warning("отказано %s: адрес не в списке разрешённых", host)
            writer.close()
            return
        if self.access.banned(host):
            log.warning("отказано %s: слишком много неудачных попыток входа", host)
            writer.close()
            return
        if not self.access.take_slot():
            # Не молча: видно и сколько соединений занято, и кем — иначе
            # телефон просто «не подключается», а в журнале пусто.
            now = time.time()
            busy = ", ".join(f"{peer} ({now - since:.0f} с)"
                             for peer, since in sorted(self._active.items(),
                                                       key=lambda item: item[1]))
            log.warning("отказано %s: занято все %d соединений; сейчас держат: %s",
                        host, self.access.max_connections, busy or "(некому)")
            writer.close()
            return

        session = Session(self, reader, writer)
        self._sessions.add(session)
        self._active[session.peer] = time.time()
        log.info("соединение с %s (занято %d из %d)", session.peer,
                 self.access.connections, self.access.max_connections)
        try:
            await session.run()
        finally:
            self._sessions.discard(session)
            self._active.pop(session.peer, None)
            self.access.free_slot()

    def register_attachment(self, uin: int, attach: str) -> bytes | None:
        """Токен для вложения: 16 случайных байт, живут ATTACH_TTL."""
        # У голосового картинки нет — ему нужен свой добытчик, а не тот,
        # что делает превью для фото и видео.
        if attach.startswith(("voice:", "audio:")):
            if self.fetch_voice is None:
                return None
        elif attach.startswith("file:"):
            if self.fetch_file is None:
                return None
        elif self.fetch_attachment is None:
            return None
        now = time.time()
        if len(self.attachments) > ATTACH_LIMIT:
            for old in [t for t, (_, _, made) in self.attachments.items()
                        if now - made > ATTACH_TTL]:
                self.attachments.pop(old, None)
            while len(self.attachments) > ATTACH_LIMIT:
                self.attachments.pop(next(iter(self.attachments)))
        token = os.urandom(16)
        self.attachments[token] = (uin, attach, now)
        return token

    def message_ref(self, uin: int, source_id: int | str) -> bytes:
        return blocks.message_ref(self.quote_reference(uin, source_id) if self.quote_reference else source_id)

    async def history_text(self, uin: int, count: int,
                           offset: int = 0) -> tuple[list[tuple], bool] | None:
        if self.fetch_history is None:
            return None
        try:
            return await self.fetch_history(uin, count, offset)
        except Exception as exc:
            log.exception("история для %s не собралась", self.name_of(uin))
            raise HistoryLoadError(self.history_error(exc)) from exc

    @staticmethod
    def history_error(exc: Exception) -> str:
        if getattr(exc, "error", None) == "too.many.requests":
            return "Слишком много запросов истории. Повторите позже."
        if isinstance(getattr(exc, "seconds", None), int) and exc.seconds > 0:
            return f"Слишком много запросов истории. Повторите через {exc.seconds} с."
        if isinstance(exc, ConnectionError) and str(exc):
            return str(exc)
        reason = getattr(exc, "localized_message", None) or getattr(exc, "title", None)
        return "Не получилось загрузить историю" + (f": {reason}" if reason else "")

    async def video(self, token: bytes, rotate: str = "auto", segment: int = 0) -> bytes | None:
        """Ролик по токену вложения — перекодированный под телефон, или None.
        rotate — «auto», «always», «never»: класть ли кадр боком; segment —
        какой кусок по счёту («Дальше» в плеере телефона)."""
        return await self._media(token, "video:",
                                 lambda uin, attach: self.fetch_video(uin, attach, rotate, segment),
                                 "ролик")

    async def voice(self, token: bytes) -> bytes | None:
        """Голосовое по токену — AMR в 3GP, который телефон умеет играть."""
        return await self._media(token, ("voice:", "audio:"), self.fetch_voice, "звук")

    async def file(self, token: bytes) -> tuple[str, bytes] | None:
        """Документ по токену: имя и содержимое, как есть."""
        return await self._media(token, ("file:", "audio:"), self.fetch_file, "файл")

    async def _media(self, token: bytes, prefix: str | tuple[str, ...], fetch, what: str) -> bytes | None:
        got = self.attachments.get(token)
        if got is None or fetch is None:
            return None
        uin, attach, made = got
        if time.time() - made > ATTACH_TTL or not attach.startswith(prefix):
            return None
        try:
            return await fetch(uin, attach)
        except Exception:
            log.exception("%s %s для %s не досталось", what, attach, self.name_of(uin))
            return None

    async def attachment(self, token: bytes, rotate: str = "auto") -> bytes | None:
        """Снимок по токену — готовый под экран телефона, или None;
        rotate — класть ли боком («auto», «always», «never»)."""
        got = self.attachments.get(token)
        if got is None or self.fetch_attachment is None:
            return None
        uin, attach, made = got
        if time.time() - made > ATTACH_TTL:
            self.attachments.pop(token, None)
            return None
        try:
            return await self.fetch_attachment(uin, attach, rotate)
        except Exception:
            log.exception("снимок %s для %s не достался", attach, self.name_of(uin))
            return None

    def new_cookie(self, kind: str = "bos", client: str = "") -> bytes:
        cookie = os.urandom(16)
        now = time.monotonic()
        self._cookies = {c: v for c, v in self._cookies.items() if now - v[0] < COOKIE_TTL}
        self._cookies[cookie] = (now, kind, client)
        return cookie

    def consume_cookie(self, cookie: bytes) -> tuple[str, str] | None:
        """Род cookie («bos» — обычный вход, «bart» — за аватарками) и имя клиента."""
        got = self._cookies.pop(cookie, None)
        return (got[1], got[2]) if got and time.monotonic() - got[0] < COOKIE_TTL else None

    def name_of(self, uin) -> str:
        """Название чата для журнала: «Мама» (100001), а не голый номер."""
        try:
            number = int(uin)
        except (TypeError, ValueError):
            return repr(uin)
        for contact in self.roster():
            if contact.uin == number:
                return f"«{contact.title}» ({number})"
        contact = self.storage.contact_by_uin(number)
        if contact is not None:
            return f"«{contact.title}» ({number})"
        return f"UIN {number}"

    def service_address(self, writer: asyncio.StreamWriter) -> str:
        """Куда идти за аватарками.

        Старые клиенты берут из ответа только имя хоста и стучатся на 5190,
        поэтому порт добавляем, лишь когда он другой: клиент, умеющий его
        прочитать, попадёт куда надо, а не умеющий — хотя бы на 5190.
        """
        address = self.bos_address(writer)
        host, _, port = address.rpartition(":")
        return host if port == "5190" else address

    def bos_address(self, writer: asyncio.StreamWriter) -> str:
        host = self.cfg.bos_host
        if not host:
            sock = writer.get_extra_info("sockname")
            host = sock[0] if sock else "127.0.0.1"
        return f"{host}:{self.cfg.bos_port or self.cfg.oscar_port}"

    def session_arrived(self, session: Session) -> None:
        if self.session is not session:
            # Also clears unacknowledged mirrors left by a bridge process that stopped abruptly.
            self.storage.discard_session_mirrors()
        if self.session is not None and self.session is not session:
            # Телефон переподключился, а старое соединение ещё живо. Всё, что
            # ушло туда без подтверждения, возвращаем в очередь сейчас — иначе
            # оно не попадёт в офлайн-пачку и будет ждать срока повтора.
            old = self.session
            self.session = None
            log.info("телефон подключился заново (%s) — прежнее соединение %s закрываю",
                     session.peer, old.peer)
            self._keep(old.close())
            self.awaiting.clear()
            returned = self.storage.reset_sent()
            if returned:
                log.info("старое соединение заменено, в очередь вернулось %d сообщений",
                         returned)
        self.session = session
        if self.on_profile is not None:
            self.on_profile()               # новый сеанс — пока без профиля, общие настройки
        # Умеет ли клиент подтверждать, выясняем заново для каждого сеанса:
        # прошлое решение могло относиться к другой сборке или к зависшему
        # телефону, а первое подтверждение приходит быстро.
        self.ack_works = None
        self._probe_started = 0.0

    def session_gone(self, session: Session) -> None:
        if self.session is session:
            self.session = None
            self.awaiting.clear()
            # Неподтверждённое отправим заново, когда телефон вернётся.
            try:
                self.storage.discard_session_mirrors()
                returned = self.storage.reset_sent()
            except Exception:
                returned = 0     # мост останавливается, база уже закрыта
            if returned:
                log.info("в очередь вернулось %d неподтверждённых сообщений", returned)

    @property
    def online(self) -> bool:
        return self.session is not None and self.session.ready and not self.session.closed

    # --- доставка -------------------------------------------------------

    async def push(self, uin: int, text: str, row_id: int | None = None,
                   url: str = "", attach: str = "", outgoing_at: int = 0) -> bool:
        """Отправляет одну запись очереди телефону."""
        if not self.online:
            return False

        session = self.session
        with_ack = self.use_ack and self.ack_works is not False
        options = {}
        if outgoing_at:
            options["outgoing_at"] = outgoing_at
        if getattr(session, "quiet_delivery", False):
            options["silent"] = session.silent_for(uin, row_id)
        sent = await session.deliver(uin, text, wait_ack=with_ack, row_id=row_id,
                                     url=url, attach=attach, **options)
        if not sent or self.session is not session or session.closed:
            return False

        if row_id is not None:
            if with_ack:
                # Ждём SNAC 04/0B: он и удалит запись.
                self.storage.mark_sent(row_id)
                if self.ack_works is None and not self._probe_started:
                    self._probe_started = time.time()
            else:
                self.storage.drop_pending(row_id)
        return True

    async def deliver(self, uin: int, text: str, forced: bool = False,
                      url: str = "", ts: int = 0, attach: str = "", mention: bool = False,
                      message_id: int | str = 0, source_message_id: int | str | None = None,
                      source_ts: int = 0, outgoing: bool = False) -> bool:
        """Принимает сообщение к доставке.

        Пишем в очередь и будим отправителя. Ждать подтверждения прямо здесь
        нельзя: это застопорило бы приём сообщений из Telegram.

        forced — ответ на команду с телефона или звонок: доставляется при
        любом статусе. mention — упоминание: обходит мьют, но зависит от
        текущего статуса и избранного.
        """
        if outgoing and not forced and not self.online:
            return False
        if not self.storage.queue(uin, text, self.cfg.offline_queue_per_chat,
                                  forced, url, ts, attach, mention, message_id, source_message_id, source_ts, outgoing):
            return False
        self.wake_sender()
        return True

    @staticmethod
    async def _no_photo(uin: int, data: bytes) -> bool:
        return False

    @staticmethod
    @staticmethod
    async def _no_chats() -> list:
        return []

    @staticmethod
    async def _no_open(uin: int) -> bool:
        return False

    @staticmethod
    async def _no_voice(uin: int, data: bytes, seconds: int) -> bool:
        return False

    @staticmethod
    async def _no_info(uin: int) -> dict | None:
        return None

    @staticmethod
    async def _ignore_typing(uin: int, active: bool) -> None:
        return None

    @staticmethod
    async def _no_search(query: str) -> list[dict]:
        return []

    @staticmethod
    async def _ignore_remove(uin: int, revoke: bool) -> None:
        return None

    @staticmethod
    async def _ignore_privacy(uin: int, muted: bool) -> None:
        return None

    @staticmethod
    async def _no_avatar(uin: int) -> tuple[bytes, bytes] | None:
        return None

    async def notify_typing(self, uin: int, active: bool) -> None:
        """Показывает на телефоне, что собеседник набирает сообщение."""
        if self.online:
            await self.session.notify_typing(uin, active)

    def remember_sent(self, uin: int, message_id: int, cookie: bytes, channel: int) -> None:
        """Запоминает отправленное, чтобы отметить галочкой после прочтения."""
        self._sent.append((uin, message_id, cookie, channel))
        del self._sent[:-SENT_MEMORY]

    async def confirm_read(self, uin: int, max_id: int) -> int:
        """Прочтение: отдельная отметка TMM или прежняя галочка Jimm."""
        if not max_id or max_id <= 0:
            return 0
        previous = self._read_marks.pop(uin, 0)
        self._read_marks[uin] = max_id = max(previous, max_id)
        if len(self._read_marks) > SENT_MEMORY:
            del self._read_marks[next(iter(self._read_marks))]
        if not self.online:
            return 0
        session = self.session
        confirmed = [row for row in self._sent if row[0] == uin and row[1] <= max_id]
        if not confirmed:
            return 0
        self._sent = [row for row in self._sent if row not in confirmed]
        count = 0
        try:
            for _, _, cookie, channel in confirmed:
                if self.session is not session or not self.online:
                    break
                if session.read_receipts_enabled():
                    sent = await session.send_read_receipt(cookie, uin)
                else:
                    sent = await session.send_ack(cookie, channel, uin)
                if sent is False:
                    break
                count += 1
        finally:
            # A disconnect or cancellation must not lose undelivered receipts.
            self._sent.extend(confirmed[count:])
            del self._sent[:-SENT_MEMORY]
        log.debug("отмечено прочитанными %d сообщений", count)
        return count

    async def replay_read_receipts(self) -> None:
        """Отдать прочтения, пришедшие во время переподключения телефона."""
        for uin in dict.fromkeys(row[0] for row in self._sent):
            if not self.online:
                return
            await self.confirm_read(uin, self._read_marks.get(uin, 0))

    def ssi_version(self, key: list, count: int) -> tuple[int, int]:
        """Версия контакт-листа: метка времени последнего изменения и число
        элементов. Метка меняется только когда меняется состав списка —
        контакты, их имена, группы, «не беспокоить», — а не порядок."""
        digest = hashlib.sha1(repr(key).encode("utf-8")).hexdigest()
        previous = int(self.storage.get_meta("ssi_stamp", "0") or 0)
        if self.storage.get_meta("ssi_hash") == digest:
            return previous, count
        # Two edits in one second (or a corrected system clock) must not
        # validate a cached roster with old names/groups and the same count.
        stamp = max(int(time.time()), previous + 1)
        self.storage.set_meta("ssi_hash", digest)
        self.storage.set_meta("ssi_stamp", str(stamp))
        log.info("контакт-лист изменился, новая версия %d", stamp)
        return stamp, count

    async def owner_status_changed(self, status: int) -> None:
        if status == self.owner_status:
            return
        self.owner_status = status
        if self.on_owner_status is not None:
            await self.on_owner_status(status)

    def wake_sender(self) -> None:
        self._wake.set()

    async def notify_status(self, uin: int, status: int) -> None:
        """Передаёт телефону, что контакт сменил статус."""
        if self.online:
            await self.session.notify_status(uin, status)

    async def sender_loop(self) -> None:
        """Разбирает очередь, пока телефон на связи."""
        while True:
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=self._next_tick())
            except asyncio.TimeoutError:
                pass
            self._wake.clear()
            try:
                self.check_acks()
                if self.online:
                    await self.drain_queue()
            except Exception:
                log.exception("сбой при разборе очереди")

    def _next_tick(self) -> float:
        """Пока ждём первого подтверждения, просыпаемся к сроку проверки."""
        if self.ack_works is None and self._probe_started:
            left = self.ack_timeout - (time.time() - self._probe_started)
            if left > 0:
                return max(0.2, min(SENDER_IDLE_POLL, left + 0.1))
            # Срок вышел, а решения нет — клиент молчит. Заглядываем почаще,
            # чтобы вовремя закрыть немой сеанс; это дёшево.
            return min(SENDER_IDLE_POLL, 1.0)
        return SENDER_IDLE_POLL

    def check_acks(self) -> None:
        """Следит за подтверждениями: возвращает в очередь потерянное и
        отключает расширенный режим, если клиент его не поддерживает.

        Молчание — не доказательство. Телефон, который завис или отвалился
        без закрытия соединения, тоже ничего не подтверждает, но это не
        значит, что он не умеет: решение «подтверждений не будет» принимается
        только когда клиент после отправки подавал признаки жизни — пинги,
        набор текста, что угодно. Совсем немой сеанс закрываем, и очередь
        вернётся к следующему входу.
        """
        session = self.session
        if session is None:
            return
        silent_for = time.time() - session.last_seen

        if self.ack_works is None and self._probe_started:
            if time.time() - self._probe_started <= self.ack_timeout:
                return
            if session.last_seen <= self._probe_started:
                # После отправки от клиента не было ничего — возможно, он
                # мёртв. Ждём; совсем затянувшееся молчание закрываем сами.
                if self.idle_timeout > 0 and silent_for > self.idle_timeout:
                    log.warning("от клиента ни подтверждений, ни вестей %.0f с — "
                                "закрываю сессию", silent_for)
                    self._keep(session.close())
                return
            log.warning("клиент жив, но не подтверждает получение — "
                        "перехожу на обычные сообщения")
            self.ack_works = False
            self.awaiting.clear()
            self.storage.reset_sent()
            self.wake_sender()
            return

        if silent_for > ACK_GRACE:
            return          # молчащему телефону слать заново бессмысленно
        stale = self.storage.reset_sent(older_than=ACK_GRACE)
        if stale:
            log.warning("%d сообщений не подтверждены за %d с — отправлю заново",
                        stale, ACK_GRACE)
            self.wake_sender()

    def sift_pending(self) -> list[tuple[int, int, str, int, str, str, bool]]:
        """Разбирает очередь по текущему статусу.

        Возвращает то, что можно слать. Статус мог смениться, пока сообщения
        лежали в очереди: что сейчас доставлять нельзя, придерживается или
        выбрасывается. Упоминания сохраняют исключение из мьюта; ответы на
        команды и звонки идут мимо фильтра.
        """
        if getattr(self.session, "quiet_delivery", False) and not self.session.quiet_synced:
            return []  # do not apply mute policy until the client's selection arrives
        keep = []
        skipped = 0
        for row_id, uin, text, ts, forced, url, attach, mention, outgoing in self.storage.peek_pending(with_direction=True):
            verdict = "send" if forced else self.verdict_for(uin, mention)
            if verdict != "send":
                message_id, source_ts = self.storage.pending_source(row_id)
                self.storage.drop_pending(row_id)
                if verdict == "hold":
                    self.storage.hold(uin, text, ts, self.cfg.offline_queue_per_chat,
                                      message_id, attach, source_ts, outgoing)
                skipped += 1
                continue
            if outgoing and not getattr(self.session, "outgoing_copies", False):
                text, outgoing = "Я: " + text, False
            keep.append((row_id, uin, text, ts, url, attach, outgoing))
        if skipped:
            log.info("по текущему статусу пропущено %d накопленных сообщений", skipped)
        return keep

    async def drain_queue(self) -> None:
        """Отправляет то, что ждёт очереди. Запись удаляется либо сразу
        (обычные сообщения), либо по подтверждению от телефона."""
        if getattr(self.session, "offline_phase", False):
            return          # накопленное уйдёт офлайн-сообщениями по запросу клиента
        rows = self.sift_pending()
        if not rows:
            return
        session = self.session
        selected = getattr(session, "quiet_uins", None)
        sent = 0
        for row_id, uin, text, ts, url, attach, outgoing in rows:
            if not self.online:
                break
            if self.session is not session or getattr(session, "quiet_uins", None) is not selected:
                self.wake_sender()
                return  # a new full list requires filtering the remaining rows again
            # Метку времени получает только то, что успело полежать в очереди.
            if not outgoing and time.time() - ts > STALE_SECONDS:
                stamp = time.strftime("%d.%m %H:%M", time.localtime(ts))
                text = f"[{stamp}] {text}"
            if not await self.push(uin, text, row_id, url, attach, **({"outgoing_at": ts} if outgoing else {})):
                break
            sent += 1
        if sent < len(rows):
            log.warning("отправлено %d из %d, остальное ждёт в очереди", sent, len(rows))
        elif sent > 1:
            log.info("отправлено %d накопленных сообщений", sent)
