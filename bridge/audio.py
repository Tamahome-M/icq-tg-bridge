"""Ссылки на оригиналы аудиофайлов. Файл запрашивается только при открытии."""

import asyncio
from dataclasses import dataclass
import logging
from pathlib import Path
import re
import secrets
import sqlite3
import tempfile
import time
from urllib.parse import quote

log = logging.getLogger("web")
ROUTE = re.compile(r"/a/([A-Za-z0-9_-]{16})(?:/audio\.([a-z0-9]{1,8}))?")
MAX_LINKS = 500
MIME = {
    "mp3": "audio/mpeg", "mp2": "audio/mpeg", "m4a": "audio/mp4",
    "mp4": "audio/mp4", "aac": "audio/aac", "ogg": "audio/ogg",
    "oga": "audio/ogg", "opus": "audio/ogg", "wav": "audio/wav",
    "flac": "audio/flac", "amr": "audio/amr", "awb": "audio/amr-wb",
    "3gp": "audio/3gpp", "3g2": "audio/3gpp2", "mka": "audio/x-matroska",
    "wma": "audio/x-ms-wma", "aif": "audio/aiff", "aiff": "audio/aiff",
    "weba": "audio/webm", "webm": "audio/webm",
    "bin": "application/octet-stream",
}


@dataclass
class AudioAsset:
    url: str
    mime: str
    disposition: str
    content: Path | bytes | None


def _filename(name):
    leaf = name.replace("\\", "/").rsplit("/", 1)[-1]
    stem, dot, extension = leaf.rpartition(".")
    if not dot:
        stem, extension = leaf, ""
    ext = extension.lower() if extension.lower() in MIME else "bin"
    stem = "".join(c for c in stem if c.isprintable()).strip()[:80] or "audio"
    return f"{stem}.{ext}"


def _asset(token, name, content=None):
    stem, _, ext = name.rpartition(".")
    ascii_stem = re.sub(r"[^A-Za-z0-9_-]+", "-", stem).strip("-") or "audio"
    encoded = quote(name, safe="")
    disposition = f"""inline; filename="{ascii_stem}.{ext}"; filename*=UTF-8''{encoded}"""
    return AudioAsset(f"/a/{token}/audio.{ext}", MIME[ext], disposition, content)


class AudioStore:
    def __init__(self, directory, fetch, keep_hours=24, max_source_bytes=25 * 1024 * 1024):
        self.directory = Path(directory)
        self.fetch = fetch
        self.lifetime = max(1, keep_hours) * 3600
        self.max_source_bytes = max(0, max_source_bytes)
        self.db = None
        self._private = None
        self.cache = None
        self._cached = None
        self._gate = asyncio.Lock()
        self._loading = None
        self._stopped = False

    def _open(self, create=False):
        path = self.directory / "links.sqlite3"
        if self.db is None and (create or path.is_file()):
            self.directory.mkdir(parents=True, exist_ok=True)
            self.db = sqlite3.connect(path, isolation_level=None)
            self.db.execute("CREATE TABLE IF NOT EXISTS links (token TEXT PRIMARY KEY, "
                            "uin INTEGER, attach TEXT, expires REAL, name TEXT, UNIQUE(uin, attach))")

    def cleanup(self):
        if self._stopped:
            return
        self._open()
        if self.db is None:
            return
        self.db.execute("DELETE FROM links WHERE expires <= ?", (time.time(),))
        if self._cached and not self.db.execute("SELECT 1 FROM links WHERE token=?", (self._cached,)).fetchone():
            self._cached = None
            self.cache.unlink(missing_ok=True)

    def register(self, uin, attach):
        if self._stopped or not re.fullmatch(r"audio:[0-9]+", attach):
            return ""
        self._open(create=True)
        self.cleanup()
        row = self.db.execute("SELECT token FROM links WHERE uin=? AND attach=?", (uin, attach)).fetchone()
        if row:
            return "/a/" + row[0]
        token = secrets.token_urlsafe(12)
        self.db.execute("INSERT OR IGNORE INTO links VALUES (?,?,?,?,NULL)",
                        (token, uin, attach, time.time() + self.lifetime))
        row = self.db.execute("SELECT token FROM links WHERE uin=? AND attach=?", (uin, attach)).fetchone()
        self.db.execute("DELETE FROM links WHERE rowid IN "
                        "(SELECT rowid FROM links ORDER BY rowid DESC LIMIT -1 OFFSET ?)", (MAX_LINKS,))
        return "/a/" + row[0] if row else ""

    async def _cache_data(self, token, data):
        # Только последний трек сохраняется для повторного GET и перемотки.
        # При нулевом лимите большой исходник отдаётся без кэширования.
        if len(data) > (self.max_source_bytes or 25 * 1024 * 1024):
            return data
        try:
            # У каждого процесса свой файл, в том числе при ручном входе
            # одновременно с работающей службой моста.
            if self._private is None:
                self._private = tempfile.TemporaryDirectory(prefix="telemotomax-audio-")
                self.cache = Path(self._private.name) / "last-track.bin"
            temp = self.cache.with_suffix(".tmp")
            with temp.open("wb") as output:
                view = memoryview(data)
                for offset in range(0, len(view), 512 * 1024):
                    if self._stopped:
                        return None
                    output.write(view[offset:offset + 512 * 1024])
                    await asyncio.sleep(0)
            # Отправляемый ранее файл остаётся доступен по открытому дескриптору.
            temp.replace(self.cache)
            self._cached = token
            return self.cache
        except OSError:
            return data

    async def resolve(self, path):
        match = ROUTE.fullmatch(path)
        if not match or (match[2] and match[2] not in MIME):
            return None
        token = match[1]
        async with self._gate:
            if self._stopped:
                return None
            self.cleanup()
            if self.db is None:
                return None
            row = self.db.execute("SELECT uin,attach,name FROM links WHERE token=?", (token,)).fetchone()
            if not row:
                return None
            uin, attach, name = row
            if name:
                asset = _asset(token, name)
                if not match[2]:
                    return asset
                if asset.url != path:
                    return None
                if self._cached == token and self.cache.is_file():
                    asset.content = self.cache
                    return asset
            self._loading = asyncio.create_task(self.fetch(uin, attach))
            try:
                fetched = await asyncio.wait_for(self._loading, timeout=180)
            except Exception as exc:
                log.warning("оригинал аудио не получен (%s)", type(exc).__name__)
                return None
            finally:
                self._loading = None
            if not fetched or self._stopped:
                return None
            name, data = fetched
            if not data or (self.max_source_bytes > 0 and len(data) > self.max_source_bytes):
                return None
            name = _filename(name)
            asset = _asset(token, name)
            asset.content = await self._cache_data(token, data)
            # Срок ссылки мог выйти и во время скачивания/записи.
            updated = self.db.execute("UPDATE links SET name=? WHERE token=? AND expires>?",
                                      (name, token, time.time()))
            if not updated.rowcount or asset.content is None:
                self.cleanup()
                return None
            if match[2] and path != asset.url:
                return None
            return asset

    async def stop(self):
        if self._stopped:
            return
        self._stopped = True
        if self._loading is not None:
            self._loading.cancel()
            await asyncio.gather(self._loading, return_exceptions=True)
        async with self._gate:
            if self.db is not None:
                self.db.close()
            if self._private is not None:
                self._private.cleanup()
