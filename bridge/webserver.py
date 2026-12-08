"""Крошечный HTTP-сервер: отдаёт телефону перекодированные фотографии
и собранные командой !render страницы переписки.

Своих зависимостей не тянет. Маршруты: /p/<токен>.jpg — снимок, страница
!render по адресу из настроек (по умолчанию /r/<номер>), /m/<токен>.<тип> —
вложение страницы, /v/<токен> — видео по клику, /a/<токен> — оригинал аудио, /r/ — список страниц,
если он включён, /login — вход.

Пароль, если задан, проверяется тремя способами, потому что браузер старого
телефона может не уметь какой-то из них: HTTP Basic, cookie после формы входа
и ключ прямо в адресе (?key=…) — последнее удобно набирать на кнопках.
"""

from __future__ import annotations

import asyncio
import base64
import email.utils
import hmac
import html
import logging
import os
from pathlib import Path
import re
import secrets
import time
from urllib.parse import parse_qs, quote, unquote

from .access import AccessControl
from .audio import AudioStore
from .photos import PhotoStore
from .render import RenderStore
from .videos import VideoStore

log = logging.getLogger("web")

MAX_REQUEST_LINE = 2048
MAX_HEADERS = 40             # больше телефон не пришлёт, а поток — сколько угодно
MAX_BODY = 4096              # форма входа — и только она
WRITE_TIMEOUT = 120          # idle write/close, not the total duration of a GPRS download
# Браузеры таких телефонов ждут именно этот тип для XHTML Mobile Profile.
MIME_PAGE = "application/vnd.wap.xhtml+xml"
REALM = "icq-tg-bridge"
COOKIE = "bridge_auth"
SESSION_PARAM = "s"                   # токен сеанса в адресе — для браузеров без cookie
# Тот же токен в начале пути: /s/<токен>/m/abc.3gp. Старый браузер определяет
# тип файла по концу адреса, и «3gp?s=…» для него не расширение — а так адрес
# кончается тем, чем должен.
SESSION_PREFIX = "/s/"
SESSION_SECONDS = 30 * 24 * 3600     # вошёл с телефона — и на месяц свободен
# Ссылки внутри страниц, к которым дописывается токен сеанса.
_LINK_RE = re.compile(rb'(href|src)="(/[^"?#]*)"')
_NOT_FOUND_BODY = "не найдено".encode("utf-8")


class FileBody:
    """A file/range descriptor; the HTTP writer reads only one small chunk."""
    __slots__ = ("path", "start", "length")

    def __init__(self, path, start: int = 0, length: int | None = None):
        self.path, self.start = path, start
        self.length = os.path.getsize(path) if length is None else length

    def __len__(self):
        return self.length

# Раздел «Загрузки»: типы файлов, которые телефон должен опознать. JAD и JAR
# важнее всего — по ним ставятся программы; для остального хватит общего типа.
DOWNLOAD_TYPES = {
    ".jad": "text/vnd.sun.j2me.app-descriptor", ".jar": "application/java-archive",
    ".txt": "text/plain; charset=utf-8", ".html": "text/html; charset=utf-8",
    ".xhtml": MIME_PAGE, ".wml": "text/vnd.wap.wml",
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif", ".png": "image/png",
    ".bmp": "image/bmp", ".wbmp": "image/vnd.wap.wbmp",
    ".3gp": "video/3gpp", ".mp4": "video/mp4", ".amr": "audio/amr", ".mp3": "audio/mpeg",
    ".mid": "audio/midi", ".midi": "audio/midi", ".wav": "audio/x-wav",
    ".zip": "application/zip", ".sis": "application/vnd.symbian.install",
    ".pdf": "application/pdf", ".doc": "application/msword",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xls": "application/vnd.ms-excel",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".rtf": "application/rtf", ".csv": "text/csv", ".ogg": "audio/ogg", ".opus": "audio/ogg",
    ".apk": "application/vnd.android.package-archive", ".7z": "application/x-7z-compressed",
    ".thm": "application/vnd.eri.thm", ".cab": "application/vnd.ms-cab-compressed",
}


def _parse_range(value: str, size: int) -> tuple[int, int] | None:
    """«bytes=7300-» или «bytes=0-999» — начало и конец включительно; иначе None."""
    if not value.lower().startswith("bytes=") or size <= 0:
        return None
    spec = value[6:].split(",", 1)[0].strip()
    start_s, sep, end_s = spec.partition("-")
    if not sep:
        return None
    try:
        if start_s == "":                     # последние N байт
            length = int(end_s)
            if length <= 0:
                return None
            return max(0, size - length), size - 1
        start = int(start_s)
        end = int(end_s) if end_s else size - 1
    except ValueError:
        return None
    if start < 0 or start >= size or end < start:
        return None
    return start, min(end, size - 1)


class PhotoServer:
    def __init__(self, store: PhotoStore, host: str, port: int,
                 access: AccessControl | None = None,
                 render: RenderStore | None = None, password: str = "",
                 downloads_dir: str = "", downloads_protected: bool = False,
                 client_dir: str = "", videos: VideoStore | None = None,
                 audio: AudioStore | None = None):
        self.store = store
        self.render = render
        self.videos = videos
        self.audio = audio
        self.host = host
        self.port = port
        self.access = access or AccessControl()
        self.password = password
        # Каталог с файлами для телефона: jad/jar, картинки, что угодно.
        # По умолчанию без пароля: JAR по ссылке из JAD качает не браузер,
        # а установщик телефона, и пароля он спросить не умеет.
        self.downloads_dir = downloads_dir
        self.downloads_protected = downloads_protected
        # Сборки TeleMotoMax из Releases (локальный telemotomax/dist): раздел
        # «Загрузки» показывает их всегда, даже если [downloads] dir пуст —
        # клиент ставится на телефон именно отсюда, по ссылке на JAD.
        # Каталог может появиться уже после запуска (первое скачивание из
        # Releases). Не забываем его путь: список и файлы проверяются при
        # каждом запросе, поэтому перезапуск для их появления не нужен.
        self.client_dir = client_dir
        self._sessions: dict[str, float] = {}       # cookie -> срок
        self._server: asyncio.AbstractServer | None = None
        self._writers: set[asyncio.StreamWriter] = set()
        self._stopping = False

    async def start(self) -> None:
        self._stopping = False
        self._server = await asyncio.start_server(self._handle, self.host, self.port)
        log.info("раздача фотографий и страниц на %s:%d%s", self.host, self.port,
                 " (с паролем)" if self.password else "")

    async def stop(self) -> None:
        self._stopping = True
        listener, self._server = self._server, None
        if listener is not None:
            listener.close()
        # A stalled browser must not hold shutdown waiting for its download.
        for writer in list(self._writers):
            writer.transport.abort()
        if listener is not None:
            await listener.wait_closed()
        if self.videos is not None:
            await self.videos.stop()
        if self.audio is not None:
            await self.audio.stop()

    # --- разбор запроса ---------------------------------------------------

    async def _handle(self, reader: asyncio.StreamReader,
                      writer: asyncio.StreamWriter) -> None:
        if self._stopping:
            writer.close()
            return
        peer = writer.get_extra_info("peername")
        host = peer[0] if peer else ""
        if not self.access.allowed(host) or self.access.banned(host) \
                or not self.access.take_slot():
            log.warning("отказано %s в доступе к веб-серверу", host)
            writer.close()
            return
        self._writers.add(writer)
        try:
            line = await asyncio.wait_for(reader.readline(), timeout=10)
            if not line or len(line) > MAX_REQUEST_LINE:
                return
            parts = line.decode("latin-1", "replace").split()
            if len(parts) < 2 or parts[0] not in ("GET", "HEAD", "POST"):
                await self._reply(writer, 404, "text/plain; charset=utf-8", _NOT_FOUND_BODY)
                return
            method = parts[0]

            headers: dict[str, str] = {}
            for _ in range(MAX_HEADERS):
                header = await asyncio.wait_for(reader.readline(), timeout=10)
                if header in (b"\r\n", b"\n", b"") or len(header) > MAX_REQUEST_LINE:
                    break
                name, _, value = header.decode("latin-1", "replace").partition(":")
                headers[name.strip().lower()] = value.strip()

            body = b""
            if method == "POST":
                length = min(int(headers.get("content-length", "0") or 0), MAX_BODY)
                if length:
                    body = await asyncio.wait_for(reader.readexactly(length), timeout=10)

            path, _, query = parts[1].partition("?")
            params = parse_qs(query, keep_blank_values=True)
            log.debug("HTTP %s %s от %s; agent=%r range=%r", method, parts[1][:120], host,
                      headers.get("user-agent", "")[:80], headers.get("range", ""))
            await self._route(writer, host, method, path, params, headers, body)
        except (asyncio.TimeoutError, ConnectionError, OSError, asyncio.IncompleteReadError) as exc:
            log.warning("соединение с %s оборвано: %s", host, type(exc).__name__)
        except Exception:
            log.exception("ошибка обработки запроса")
        finally:
            try:
                await self._close_writer(writer)
            finally:
                self._writers.discard(writer)
                self.access.free_slot()

    async def _route(self, writer, host: str, method: str, path: str, params: dict,
                     headers: dict, body: bytes) -> None:
        head_only = method == "HEAD"

        if path == "/login":
            await self._login(writer, host, method, params, body)
            return

        # Токен в начале пути снимаем и считаем его тем же, что ?s=.
        if path.startswith(SESSION_PREFIX):
            token, _, rest = path[len(SESSION_PREFIX):].partition("/")
            params = dict(params, **{SESSION_PARAM: [token]})
            path = "/" + rest

        set_cookie = ""
        url_token = ""
        # Главная и загрузки — без пароля: на главной только ссылки, а JAR по
        # ссылке из JAD качает установщик телефона, пароля он спросить не умеет.
        open_area = ((path.startswith("/d/") and self.download_dirs and not self.downloads_protected)
                     or path.rstrip("/") in ("", "/index"))
        if self.password and not open_area:
            ok, set_cookie, url_token = self._authorized(host, params, headers)
            if not ok:
                await self._challenge(writer, path, head_only)
                return

        audio_asset = None
        if self.audio is not None and path.startswith("/a/"):
            if method in ("GET", "HEAD"):
                audio_asset = await self.audio.resolve(path)
            if audio_asset and path != audio_asset.url:
                location = (f"{SESSION_PREFIX}{url_token}" if url_token else "") + audio_asset.url
                extra = ["Location: " + location, "Cache-Control: no-store"]
                if set_cookie:
                    extra.append(set_cookie)
                await self._reply(writer, 302, "text/plain", b"", head_only, extra=extra)
                return
            found = (audio_asset.content, audio_asset.mime, "аудиофайл") if audio_asset else None
        elif self.videos is not None and path.startswith("/v/"):
            found = self.videos.resolve(path, start=not head_only, as_path=True)
        else:
            found = self._find(path, as_path=True)
        if found is None:
            log.info("запрос мимо: %s от %s", path[:64], (writer.get_extra_info("peername") or ("?",))[0])
            await self._reply(writer, 404, "text/plain; charset=utf-8", _NOT_FOUND_BODY)
            return
        content, mime, what = found
        if isinstance(content, Path):
            content = FileBody(content)
        if url_token and what in ("страница", "список", "загрузки"):
            # Браузер без cookie: токен сеанса едет дальше в каждой ссылке —
            # и в картинках, и во вложениях, — иначе следующий шаг снова
            # спросит пароль. В начале пути, чтобы расширение осталось на месте.
            prefix = f"{SESSION_PREFIX}{url_token}".encode()
            content = _LINK_RE.sub(
                lambda m: m.group(1) + b'="' + prefix + m.group(2) + b'"', content)
        # Страницы не кэшируем: они живут недолго и должны честно исчезать.
        cache = ("private, no-store" if audio_asset else
                 "no-cache" if what in ("страница", "список", "загрузки") else "max-age=86400")
        extra = [f"Cache-Control: {cache}", "Accept-Ranges: bytes"]
        if set_cookie:
            extra.append(set_cookie)

        # Качалка телефона может просить кусок: после обрыва — с места обрыва.
        status, part, note = 200, content, ""
        span = _parse_range(headers.get("range", ""), len(content))
        if span is not None:
            start, end = span
            status = 206
            part = (FileBody(content.path, start, end - start + 1)
                    if isinstance(content, FileBody) else memoryview(content)[start:end + 1])
            extra.append(f"Content-Range: bytes {start}-{end}/{len(content)}")
            note = f", байты {start}-{end} из {len(content)}"
        elif headers.get("range"):
            log.debug("диапазон %r не разобран — отдаю целиком", headers.get("range"))

        if audio_asset:
            extra.append("Content-Disposition: " + audio_asset.disposition)
        elif what in ("вложение", "файл"):
            # Имя с расширением — ещё одна подсказка телефону, что это за файл.
            name = unquote(path.rsplit("/", 1)[-1]).replace('"', "").replace("\r", "").replace("\n", "")
            extra.append(f'Content-Disposition: inline; filename="{name}"')
        sent = await self._reply(writer, status, mime, part, head_only, extra=extra)
        if sent:
            log.info("отдано %s: %s %s (%d байт%s)", host, what, path[:48], len(part), note)
        else:
            log.warning("%s %s: клиент %s оборвал приём, %d байт не дошли",
                        what, path[:48], host, writer.transport.get_write_buffer_size())

    # --- пароль -----------------------------------------------------------

    def _check(self, given: str) -> bool:
        return hmac.compare_digest(given.encode("utf-8"), self.password.encode("utf-8"))

    def _session(self) -> str:
        now = time.time()
        self._sessions = {t: exp for t, exp in self._sessions.items() if exp > now}
        token = secrets.token_urlsafe(18)
        self._sessions[token] = now + SESSION_SECONDS
        return token

    def session_token(self) -> str:
        """Токен сеанса для ссылки, которую мост шлёт телефону: открыв её,
        не нужно вводить пароль. Пусто, если пароля нет — тогда и токен ни к чему."""
        return self._session() if self.password else ""

    def _cookie_header(self, token: str) -> str:
        # Старые браузеры знают только Expires, новые — Max-Age: шлём оба.
        expires = email.utils.formatdate(time.time() + SESSION_SECONDS, usegmt=True)
        return (f"Set-Cookie: {COOKIE}={token}; Path=/; Max-Age={SESSION_SECONDS}; "
                f"Expires={expires}")

    def _session_alive(self, token: str) -> bool:
        return bool(token) and self._sessions.get(token, 0) > time.time()

    def _authorized(self, host: str, params: dict, headers: dict) -> tuple[bool, str, str]:
        """Пускать ли.

        Второе — заголовок Set-Cookie, если вход только что случился; третье —
        токен сеанса, который надо пронести в ссылках страницы (для браузера,
        который вошёл по адресу и cookie не хранит).
        """
        auth = headers.get("authorization", "")
        if auth.lower().startswith("basic "):
            try:
                raw = base64.b64decode(auth[6:].strip()).decode("utf-8", "replace")
            except Exception:
                raw = ""
            _, _, password = raw.partition(":")
            if self._check(password):
                self.access.note_success(host)
                return True, "", ""
            self.access.note_failure(host)
            log.warning("неверный пароль (Basic) с %s", host)
            return False, "", ""

        cookies = {}
        for piece in headers.get("cookie", "").split(";"):
            name, _, value = piece.strip().partition("=")
            cookies[name] = value
        if self._session_alive(cookies.get(COOKIE, "")):
            return True, "", ""

        # Токен сеанса в адресе: его получают ссылки страницы после входа по
        # ключу, так что пароль сам по себе в адресах дальше не гуляет.
        url_token = (params.get(SESSION_PARAM) or [""])[0]
        if self._session_alive(url_token):
            return True, "", url_token

        key = (params.get("key") or [""])[0]
        if key:
            if self._check(key):
                self.access.note_success(host)
                token = self._session()
                log.info("вход по ключу в адресе с %s", host)
                return True, self._cookie_header(token), token
            self.access.note_failure(host)
            log.warning("неверный ключ в адресе с %s", host)
        return False, "", ""

    async def _challenge(self, writer, path: str, head_only: bool) -> None:
        """401 с Basic и формой входа в теле: кто умеет Basic, увидит окно,
        остальным достанется форма."""
        body = self._login_form(path, "").encode("utf-8", "xmlcharrefreplace")
        await self._reply(writer, 401, f"{MIME_PAGE}; charset=utf-8", body, head_only,
                          extra=[f'WWW-Authenticate: Basic realm="{REALM}"',
                                 "Cache-Control: no-cache"])

    async def _login(self, writer, host: str, method: str, params: dict, body: bytes) -> None:
        if not self.password:
            await self._reply(writer, 404, "text/plain; charset=utf-8", _NOT_FOUND_BODY)
            return
        if method == "POST":
            form = parse_qs(body.decode("utf-8", "replace"), keep_blank_values=True)
        else:
            form = params
        password = (form.get("p") or [""])[0]
        nxt = unquote((form.get("next") or ["/r/"])[0]) or "/r/"
        if not nxt.startswith("/") or nxt.startswith("//"):
            nxt = "/r/"
        if method == "POST" and self._check(password):
            self.access.note_success(host)
            log.info("вход через форму с %s", host)
            await self._reply(writer, 302, "text/plain; charset=utf-8", b"",
                              extra=[f"Location: {nxt}", self._cookie_header(self._session()),
                                     "Cache-Control: no-cache"])
            return
        error = ""
        if method == "POST":
            self.access.note_failure(host)
            log.warning("неверный пароль в форме с %s", host)
            error = "Пароль не подошёл"
        page = self._login_form(nxt, error).encode("utf-8", "xmlcharrefreplace")
        await self._reply(writer, 200, f"{MIME_PAGE}; charset=utf-8", page,
                          extra=["Cache-Control: no-cache"])

    def _login_form(self, nxt: str, error: str) -> str:
        return (
            '<?xml version="1.0" encoding="utf-8"?>\n'
            '<!DOCTYPE html PUBLIC "-//WAPFORUM//DTD XHTML Mobile 1.0//EN" '
            '"http://www.wapforum.org/DTD/xhtml-mobile10.dtd">\n'
            '<html xmlns="http://www.w3.org/1999/xhtml"><head>'
            '<meta http-equiv="Content-Type" content="text/html; charset=utf-8"/>'
            "<title>Вход</title></head><body>"
            "<p><b>icq-tg-bridge</b></p>"
            + (f'<p style="color:#c00">{html.escape(error)}</p>' if error else "")
            + '<form method="post" action="/login"><p>Пароль:<br/>'
            '<input type="password" name="p" size="12"/>'
            f'<input type="hidden" name="next" value="{html.escape(quote(nxt, safe="/"))}"/>'
            '<br/><input type="submit" value="Войти"/></p></form>'
            "<p>Или добавьте к адресу ?key=пароль.</p>"
            "</body></html>\n"
        )

    # --- содержимое -------------------------------------------------------

    def _find(self, path: str, as_path: bool = False) -> tuple[bytes | Path, str, str] | None:
        """Ищет, что отдать по этому пути: снимок, список, страницу или вложение."""
        if path.startswith("/p/") and path.endswith(".jpg"):
            file_path = self.store.path_for(path[len("/p/"):-len(".jpg")])
            if file_path is None:
                return None
            if as_path:
                return Path(file_path), "image/jpeg", "картинка"
            with open(file_path, "rb") as fh:
                return fh.read(), "image/jpeg", "картинка"

        if path.rstrip("/") in ("", "/index"):
            return self._home(), f"{MIME_PAGE}; charset=utf-8", "главная"

        if path.startswith("/d/") and self.download_dirs:
            return self._download(path[len("/d/"):], as_path=as_path)

        if self.render is None:
            return None
        page_mime = f"{MIME_PAGE}; charset={self.render.encoding}"

        if self.render.is_index(path):
            return self.render.index_html(), page_mime, "список"

        if path.startswith("/m/"):
            token = path[len("/m/"):].split(".", 1)[0]
            asset = self.render.asset_for(token)
            if asset is None:
                return None
            if as_path:
                return Path(asset.path), asset.mime, "вложение"
            with open(asset.path, "rb") as fh:
                return fh.read(), asset.mime, "вложение"

        body = self.render.page_by_path(path)
        if body is not None:
            return body, page_mime, "страница"
        return None

    # --- главная ----------------------------------------------------------

    def _home(self) -> bytes:
        """Что здесь есть: ссылки на разделы, чтобы не набирать адреса руками."""
        rows = []
        if self.download_dirs:
            note = ""
            if self.client_dir:
                jads = [n for n in self._download_names(self.client_dir) if n.endswith(".jad")]
                if jads:
                    note = " — " + ", ".join(
                        f'<a href="/d/{quote(n)}">{html.escape(n[:-4])}</a>' for n in jads)
            rows.append(f'<p><a href="/d/">Загрузки</a>{note}</p>')
        if self.render is not None and self.render.index_enabled:
            rows.append('<p><a href="/r/">Страницы переписки</a> <small>(по паролю)</small></p>')
        if not rows:
            rows.append("<p>Разделов нет.</p>")
        return (
            '<?xml version="1.0" encoding="utf-8"?>\n'
            '<!DOCTYPE html PUBLIC "-//WAPFORUM//DTD XHTML Mobile 1.0//EN" '
            '"http://www.wapforum.org/DTD/xhtml-mobile10.dtd">\n'
            '<html xmlns="http://www.w3.org/1999/xhtml"><head>'
            '<meta http-equiv="Content-Type" content="text/html; charset=utf-8"/>'
            "<title>Мост</title></head><body><p><b>Мост</b></p>"
            + "".join(rows) + "</body></html>\n"
        ).encode("utf-8", "xmlcharrefreplace")

    # --- загрузки ---------------------------------------------------------

    @property
    def download_dirs(self) -> list[str]:
        return [d for d in (self.client_dir, self.downloads_dir) if d]

    def _download_names(self, folder: str) -> list[str]:
        try:
            names = os.listdir(folder)
        except OSError:
            return []
        return sorted(n for n in names if not n.startswith(".")
                      and os.path.isfile(os.path.join(folder, n)))

    def _download(self, name: str, as_path: bool = False) -> tuple[bytes | Path, str, str] | None:
        """Файл из каталога загрузок или их список — только по имени файла,
        без подкаталогов и обходных путей."""
        name = unquote(name)
        if name in ("", "index"):
            return self._downloads_index(), f"{MIME_PAGE}; charset=utf-8", "загрузки"
        if "/" in name or "\\" in name or name.startswith(".") or name in (".", ".."):
            return None
        path = ""
        for folder in self.download_dirs:
            candidate = os.path.join(folder, name)
            if os.path.isfile(candidate):
                path = candidate
                break
        if not path:
            return None
        mime = DOWNLOAD_TYPES.get(os.path.splitext(name)[1].lower(),
                                  "application/octet-stream")
        if as_path:
            return Path(path), mime, "файл"
        with open(path, "rb") as fh:
            return fh.read(), mime, "файл"

    def _downloads_index(self) -> bytes:
        rows = []
        for folder, title in ((self.client_dir, "Клиент TeleMotoMax"),
                              (self.downloads_dir, "Файлы")):
            if not folder:
                continue
            names = self._download_names(folder)
            if not names:
                continue
            if self.client_dir and self.downloads_dir:
                rows.append(f"<p><b>{title}</b></p>")
            for name in names:
                size = os.path.getsize(os.path.join(folder, name))
                shown = f"{size // 1024 or 1} КБ" if size < 1024 * 1024 else f"{size / 1048576:.1f} МБ"
                note = ""
                if name.endswith(".jad"):
                    note = " — V8, с камерой" if "V8" in name else (" — V3" if name.startswith("TeleMotoMax") else "")
                rows.append(f'<p><a href="/d/{quote(name)}">{html.escape(name)}</a> '
                            f'<small>({shown}){html.escape(note)}</small></p>')
        if not rows:
            rows.append("<p>Пусто.</p>")
        return (
            '<?xml version="1.0" encoding="utf-8"?>\n'
            '<!DOCTYPE html PUBLIC "-//WAPFORUM//DTD XHTML Mobile 1.0//EN" '
            '"http://www.wapforum.org/DTD/xhtml-mobile10.dtd">\n'
            '<html xmlns="http://www.w3.org/1999/xhtml"><head>'
            '<meta http-equiv="Content-Type" content="text/html; charset=utf-8"/>'
            "<title>Загрузки</title></head><body><p><b>Загрузки</b></p>"
            + "".join(rows) + "</body></html>\n"
        ).encode("utf-8", "xmlcharrefreplace")

    @staticmethod
    async def _wait_writer(writer, operation) -> None:
        # A single drain can take minutes on GPRS while its high-water buffer
        # is still shrinking. Time out only when a whole interval makes no progress.
        pending = asyncio.ensure_future(operation)
        size = getattr(getattr(writer, "transport", None), "get_write_buffer_size", lambda: 0)
        try:
            previous = size()
            while True:
                done, _ = await asyncio.wait((pending,), timeout=WRITE_TIMEOUT)
                if done:
                    await pending
                    return
                remaining = size()
                if remaining >= previous:
                    raise asyncio.TimeoutError
                previous = remaining
        finally:
            if not pending.done():
                pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)

    async def _drain_writer(self, writer) -> None:
        await self._wait_writer(writer, writer.drain())

    async def _close_writer(self, writer) -> bool:
        try:
            writer.close()
            # Cancelling StreamWriter.wait_closed directly would cancel the
            # protocol's shared close waiter, including the handler's final close.
            await self._wait_writer(writer, asyncio.shield(writer.wait_closed()))
            return True
        except (ConnectionError, OSError):
            writer.transport.abort()
            return False
        except asyncio.CancelledError:
            writer.transport.abort()
            raise

    async def _reply(self, writer, status: int, mime: str, body: bytes | FileBody,
                     head_only: bool = False, extra: list[str] | None = None) -> bool:
        """Пишет ответ и дожидается, пока он уйдёт. False — клиент оборвал приём.

        drain() возвращается, как только буфер опустился ниже порога, а не
        когда телефон всё дочитал; для честного «отдано» ждём закрытия.
        """
        reasons = {200: "OK", 206: "Partial Content", 302: "Found",
                   401: "Unauthorized", 404: "Not Found"}
        lines = [f"HTTP/1.1 {status} {reasons.get(status, 'OK')}",
                 f"Content-Type: {mime}", f"Content-Length: {len(body)}"]
        lines.extend(extra or [])
        lines.append("Connection: close")
        header = ("\r\n".join(lines) + "\r\n\r\n").encode("utf-8")
        try:
            writer.write(header)
            if not head_only and isinstance(body, FileBody):
                with open(body.path, "rb") as source:
                    source.seek(body.start)
                    remaining = len(body)
                    while remaining:
                        chunk = source.read(min(remaining, 16 * 1024))
                        if not chunk:
                            raise OSError("file truncated during HTTP response")
                        writer.write(chunk)
                        remaining -= len(chunk)
                        await self._drain_writer(writer)
            elif not head_only:
                view = memoryview(body)
                for offset in range(0, len(view), 16 * 1024):
                    writer.write(view[offset:offset + 16 * 1024])
                    await self._drain_writer(writer)
            await self._drain_writer(writer)
            return await self._close_writer(writer)
        except (ConnectionError, OSError):
            writer.transport.abort()
            return False
