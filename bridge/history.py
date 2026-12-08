"""Команды, набираемые прямо в окне чата на телефоне.

  !last       — сообщения за сегодня, с полуночи
  !last 10    — десять последних сообщений
  !lastfoto   — ссылка на последнее фото чата
  !lastfoto 3 — три последних фото
  !render     — страница переписки за сегодня: фото, видео и голосовые
  !render 20  — то же по двадцати последним сообщениям
  !fav        — добавить чат в избранное или убрать оттуда
  !help       — короткая справка
"""

from __future__ import annotations

import datetime as dt
import mimetypes
import re
from dataclasses import dataclass
from typing import NamedTuple

from .quotes import filename

PREFIX = "!"
MAX_ALBUM_PHOTOS = 10  # photo tokens in one TeleMotoMax record
_PHOTO_IDENT = re.compile(r"([0-9]{1,20})(?:/(-?[0-9]{1,20}))?")
_AUDIO_EXTENSIONS = (".mp3", ".m4a", ".aac", ".ogg", ".oga", ".opus", ".flac",
                     ".wav", ".amr", ".wma", ".aif", ".aiff", ".mka", ".weba")


def is_audio_file(name: str, mime: str = "") -> bool:
    """Music may arrive as a document with only a filename or generic MIME."""
    mime = (mime or "").partition(";")[0].strip().lower()
    if mime.startswith("audio/"):
        return mime not in ("audio/mpegurl", "audio/x-mpegurl", "audio/x-scpls")
    if mime == "application/ogg":
        return True
    if mime not in ("", "application/octet-stream", "binary/octet-stream"):
        return False
    return (name or "").lower().endswith(_AUDIO_EXTENSIONS)


def audio_filename(name: str, mime: str = "") -> str:
    name = filename(name or "", "audio")
    if name.lower().endswith(_AUDIO_EXTENSIONS):
        return name
    mime = (mime or "").partition(";")[0].strip().lower()
    ext = {"audio/mpeg": ".mp3", "audio/mp4": ".m4a", "audio/x-m4a": ".m4a",
           "application/ogg": ".ogg", "audio/ogg": ".ogg", "audio/x-wav": ".wav"}.get(mime)
    ext = ext or mimetypes.guess_extension(mime) or ""
    return name + ext if ext in _AUDIO_EXTENSIONS else name


def album_members(attach: str) -> tuple[str, ...]:
    """Telegram/Codex list message IDs. MAX lists photos of a single message."""
    if not attach.startswith("album:"):
        return ()
    ids = attach[6:].split(",")
    if len(ids) < 2 or not all(_PHOTO_IDENT.fullmatch(i) for i in ids):
        return ()
    parent, sep, _ = ids[0].partition("/")
    if sep:
        if not all(i.startswith(parent + "/") for i in ids):
            return ()
    elif len(ids) > MAX_ALBUM_PHOTOS or any("/" in i for i in ids):
        return ()
    return tuple("photo:" + i for i in ids)


def photo_ids(ident: str) -> tuple[int, int | None] | None:
    """Message ID and optional MAX photo ID for the on-demand download."""
    match = _PHOTO_IDENT.fullmatch(ident)
    if match is None:
        return None
    parent, photo = match.groups()
    return int(parent), int(photo) if photo is not None else None


def photo_quote_source(member: str, continuation: bool = False) -> int | str:
    """A MAX continuation needs a distinct phone reference to the same message."""
    ident = member[6:]
    parent, sep, _ = ident.partition("/")
    return ident if continuation and sep else int(parent)


def album_parts(members: tuple[str, ...], limit: int) -> list[str]:
    """Split one source post into attachments this phone can display."""
    parts = []
    for start in range(0, len(members), limit):
        group = members[start:start + limit]
        parts.append(group[0] if len(group) == 1 else "album:" + ",".join(m[6:] for m in group))
    return parts


class HistoryLoadError(Exception):
    """Причина отказа загрузки истории, которую можно показать телефону."""


HELP = ("Команды: !last — история за сегодня; !last N — N последних сообщений; "
        "!lastfoto [N] — фото ссылкой; !render [N] — страница с фото, видео и "
        "голосовыми; !fav — избранное вкл/выкл; !help — эта справка.")


@dataclass
class Command:
    name: str
    count: int | None = None      # для !last: сколько сообщений просили
    error: str | None = None      # текст ошибки, если разобрать не вышло


@dataclass
class HistoryItem:
    when: dt.datetime
    who: str
    text: str
    msg_id: int = 0        # номер сообщения в сети — по нему достаётся вложение
    kind: str = ""         # photo, video, voice, audio — или пусто
    thread: int = 0        # topic_id обсуждения, начатого под этим сообщением; 0 — нет
    source_id: str = ""    # исходное сообщение для цитирования
    attach: str = ""       # у фотоальбома содержит ID всех снимков
    outgoing: bool = False

    @property
    def attachment(self) -> str:
        if self.attach:
            return self.attach
        return f"{self.kind}:{self.msg_id}" if self.msg_id and self.kind in ("photo", "video", "voice", "audio", "file") else ""


class SentMessage(int):
    """Read/receipt marker compatible with int, plus the source network's ID."""
    def __new__(cls, receipt: int, message_id: int | str, text: str = "", kind: str = "", attach: str = ""):
        result = super().__new__(cls, receipt)
        result.message_id = message_id
        result.text = text
        result.kind = kind
        result.attach = attach
        return result


class MissedMessage(NamedTuple):
    ts: int
    sender: str
    text: str
    message_id: int | str
    attach: str = ""
    mention: bool = False
    always: bool = False
    source_ts: int = 0       # exact native milliseconds (MAX/eXpress read position)


def parse(text: str) -> Command | None:
    """Разбирает команду. None — это обычное сообщение, его надо отправить в чат."""
    stripped = text.strip()
    if not stripped.startswith(PREFIX):
        return None
    parts = stripped.split()
    name = parts[0].lower()

    if name == "!help":
        return Command("help")
    if name == "!fav":
        if len(parts) > 1:
            return Command("fav", error="Команда без аргументов: просто !fav")
        return Command("fav")
    if name in ("!lastfoto", "!photo"):
        kind = "photo"
    elif name == "!last":
        kind = "last"
    elif name == "!render":
        kind = "render"
    else:
        return None               # неизвестное — считаем обычным текстом

    sample = {"last": "!last 10", "photo": "!lastfoto 3",
              "render": "!render 20"}[kind]
    if len(parts) == 1:
        return Command(kind)
    if len(parts) > 2:
        return Command(kind, error=f"Лишние слова. Нужно: {name} или {sample}")
    try:
        count = int(parts[1])
    except ValueError:
        return Command(kind, error=f"«{parts[1]}» — не число. Нужно: {sample}")
    if count < 1:
        return Command(kind, error="Число должно быть больше нуля")
    return Command(kind, count=count)


def since_midnight(now: dt.datetime | None = None) -> dt.datetime:
    """Начало текущих суток по местному времени."""
    now = now or dt.datetime.now().astimezone()
    return now.replace(hour=0, minute=0, second=0, microsecond=0)


def format_items(items: list[HistoryItem], max_chars: int) -> list[str]:
    """Складывает историю в блоки, влезающие в одно сообщение."""
    lines = [f"[{i.when.astimezone():%H:%M}] {i.who}: {i.text}" for i in items]
    blocks: list[str] = []
    current: list[str] = []
    size = 0
    for line in lines:
        if current and size + len(line) + 1 > max_chars:
            blocks.append("\n".join(current))
            current, size = [], 0
        current.append(line)
        size += len(line) + 1
    if current:
        blocks.append("\n".join(current))
    return blocks
