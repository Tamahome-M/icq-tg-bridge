"""Музыка и голосовые через основной OSCAR-сокет и отдельный BART-сокет."""

import asyncio
from datetime import datetime, timezone
from pathlib import Path
import re
import struct
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bridge.bridge import Bridge
from bridge.config import Config
from bridge.history import HistoryItem
from bridge.oscar import const as C
from bridge.oscar.proto import Reader
from bridge.render import Transcoder
from tests.fake_jimm import FakeJimm


class AudioPlaybackTest(unittest.IsolatedAsyncioTestCase):
    async def start_bridge(self, photos_enabled):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg = Config(tg_api_id=1, tg_api_hash="x", tg_session=str(Path(tmp.name) / "tg.session"), db=":memory:",
                     oscar_host="127.0.0.1", oscar_port=0, oscar_uin="100500",
                     oscar_password="test", avatars=True, typing_prime=False,
                     photos_enabled=photos_enabled, photos_dir=tmp.name, photos_public_url="http://phone.test",
                     render_enabled=False, render_dir=tmp.name, render_ffmpeg=sys.executable,
                     render_audio_seconds=180)
        self.bridge = Bridge(cfg)
        self.addCleanup(self.bridge.telegram.client.session.close)
        self.addAsyncCleanup(self.bridge.close)
        self.uin = self.bridge.storage.uin_for_peer(555, kind="user", title="Друг", group_name="Личные")
        self.side = self.bridge.telegram
        self.side.voice_bytes = AsyncMock(return_value=b"source")
        self.side.file_bytes = AsyncMock(return_value=("song.mp3", b"original"))
        date = datetime.now(timezone.utc)
        self.music = HistoryItem(date, "Друг", "[аудио song.mp3]", 44, "audio")
        self.voice = HistoryItem(date, "Друг", "[голосовое]", 45, "voice")
        self.side.history = AsyncMock(return_value=[self.music, self.voice])
        await self.bridge.oscar.start()
        cfg.oscar_port = self.bridge.oscar._server.sockets[0].getsockname()[1]
        self.phone = FakeJimm(cfg.oscar_host, cfg.oscar_port, cfg.oscar_uin, cfg.oscar_password)
        self.addAsyncCleanup(self.phone.close)

    async def incoming(self, item):
        self.assertTrue(await self.bridge.on_telegram_message(
            555, "Друг", item.text, attach=item.attachment, message_id=item.msg_id))

    async def history(self):
        # В флаге 0x20 за токеном лежит ссылка для цитирования (8 байт).
        request = struct.pack(">HHB", 2, 0, 1) + bytes(11)
        reply = await self.phone._request_bart(self.uin, C.BART_HISTORY, request, 5)
        r = Reader(reply["image"])
        self.assertEqual(r.read(2), b"\xff\x00")
        rows = []
        while r.left:
            text, flags = r.pstr16().decode(), r.u8()
            self.assertTrue(flags & 1)
            rows.append((text, flags & 7, r.read(16)))
            if flags & 0x20:
                r.read(8)
        return rows

    async def receive(self, device, version, preview_seconds, *, photos_enabled=True, **media):
        await self.start_bridge(photos_enabled)
        await self.incoming(self.voice)  # отложенное голосовое при входе
        self.phone.device = device
        self.phone.tmm_version = version
        self.phone.media = {"voice_seconds": preview_seconds, **media}
        await self.phone.connect()
        await self.phone.bos(await self.phone.login_md5_jimm())
        await self.incoming(self.music)
        async with asyncio.timeout(5):
            while len(self.phone.attachments) < 2:
                await self.phone.drain_for(0.05)
        rows = await self.history()
        self.side.voice_bytes.assert_not_awaited()
        self.side.file_bytes.assert_not_awaited()
        self.assertEqual(len(rows), 2)
        self.assertEqual([uin for uin, _, _ in self.phone.attachments], [self.uin, self.uin])
        (_, _, voice_kind), (_, music_token, music_kind) = self.phone.attachments
        self.assertEqual(voice_kind, C.ATTACH_VOICE)
        voice_text, music_text = [text for _, text in self.phone.received]
        self.assertIn("[голосовое]", voice_text)
        self.assertNotIn("http", voice_text)
        self.assertIn("[голосовое]", rows[1][0])
        self.assertNotIn("http", rows[1][0])
        self.assertEqual(rows[1][1], 5)
        self.assertIn("song.mp3", music_text)
        self.assertIn("song.mp3", rows[0][0])
        return music_kind, music_text, music_token, rows

    async def check_v3(self, version, requested, expected):
        kind, live_text, live_token, history = await self.receive(
            ("j2me", 176, 182, 781), version, requested)
        self.assertEqual(kind, C.ATTACH_VOICE)
        self.assertEqual(history[0][1], 5)
        url = r"http://phone\.test/a/[A-Za-z0-9_-]{16}"
        mark = rf"\[аудио\]\({url}\)" if version >= (1, 37) else "Полная запись: " + url
        live = re.search(mark, live_text)
        self.assertIsNotNone(live, live_text)
        self.assertIn(live.group(), history[0][0])
        if version < (1, 37):
            self.assertNotIn("[аудио](", live_text)

        async def encode(transcoder, raw, kind):
            self.assertEqual((raw, kind), (b"source", "voice"))
            args = transcoder.voice_args("input", "output")
            self.assertIn("libopencore_amrnb", args)
            self.assertEqual(args[args.index("-f") + 1], "3gp")
            return args[args.index("-t") + 1].encode()

        with patch.object(Transcoder, "convert", encode):
            self.assertEqual(await self.phone.request_voice(self.uin, live_token), str(expected).encode())
            self.assertEqual(await self.phone.request_voice(self.uin, history[1][2]), b"180")
        self.assertEqual([call.args[:2] for call in self.side.voice_bytes.await_args_list],
                         [(555, 44), (555, 45)])
        self.side.file_bytes.assert_not_awaited()

    async def test_v3_music_preview_and_voice(self):
        await self.check_v3((1, 37), 15, 15)

    async def test_older_v3_url_and_heap_limit(self):
        await self.check_v3((1, 36), 300, 60)

    async def test_v8_music_document(self):
        kind, live_text, _, history = await self.receive(("j2me", 240, 320, 2048), (1, 37), 30)
        self.assertEqual(kind, C.ATTACH_FILE)
        self.assertEqual(history[0][1], 7)
        self.assertNotIn("http", live_text)
        self.assertNotIn("http", history[0][0])
        self.assertNotIn("[аудио](", live_text)
        self.assertNotIn("[аудио](", history[0][0])
        self.assertEqual(await self.phone.request_file(self.uin, history[0][2]), ("song.mp3", b"original"))
        self.assertEqual(self.side.file_bytes.await_args.args[:2], (555, 44))
        self.assertEqual(await self.phone._request_bart(self.uin, C.BART_VOICE, history[0][2], 5,
                                                       expect_error=True), {"error": 1})
        self.side.voice_bytes.assert_not_awaited()

    async def check_v8_actions(self, device, version, *, photos_enabled=True, **media):
        kind, text, live_token, history = await self.receive(
            device, version, 15, photos_enabled=photos_enabled, audio_actions=1, **media)
        self.assertEqual(kind, C.ATTACH_FILE)
        self.assertEqual(history[0][1], 7)
        expected_url = r"http://phone\.test/a/[A-Za-z0-9_-]{16}" if photos_enabled else ""
        marker = re.search(rf"\[аудио\]\({expected_url}\)\n", text)
        self.assertIsNotNone(marker, text)
        self.assertIn(marker.group(), history[0][0])
        self.assertNotIn("[аудио](", history[1][0])

        async def encode(transcoder, raw, kind):
            self.assertEqual((raw, kind), (b"source", "voice"))
            args = transcoder.voice_args("input", "output")
            self.assertEqual(args[args.index("-t") + 1], "15")
            return b"preview"

        with patch.object(Transcoder, "convert", encode):
            for token in (live_token, history[0][2]):
                self.assertEqual(await self.phone.request_voice(self.uin, token), b"preview")
                self.assertEqual(await self.phone.request_file(self.uin, token), ("song.mp3", b"original"))
        source_limit = self.bridge.cfg.render_source_max_mb * 1024 * 1024
        self.assertEqual([call.args for call in self.side.voice_bytes.await_args_list],
                         [(555, 44, source_limit)] * 2)
        calls = self.side.file_bytes.await_args_list
        self.assertEqual([call.args for call in calls], [(555, 44, 5 * 1024 * 1024)] * 2)
        self.assertTrue(all(call.kwargs.get("audio_only") for call in calls))

    async def test_java_v8_music_actions(self):
        await self.check_v8_actions(("j2me", 240, 320, 10240), (1, 38))

    async def test_native_v8_music_actions(self):
        # Нативный клиент сообщает версию протокола, отличную от версии Java.
        await self.check_v8_actions(("Motorola V8 native Linux", 240, 320, 32768),
                                    (1, 33), bart_parts16=True)

    async def test_v8_music_actions_without_web_server(self):
        await self.check_v8_actions(("j2me", 240, 320, 10240), (1, 38), photos_enabled=False)

    async def test_v8_multipart_music_keeps_token_with_complete_link(self):
        await self.receive(("j2me", 240, 320, 10240), (1, 38), 15, audio_actions=1)
        self.bridge.oscar.max_message_chars = 20
        caption = "Абвгд12345" * 7
        await self.incoming(HistoryItem(self.music.when, "Друг", caption, 46, "audio"))
        marker = "[аудио](" + self.bridge.audio_link(self.uin, "audio:46") + ")"
        self.assertGreater(len(marker), self.bridge.oscar.max_message_chars)
        before = len(self.phone.attachments)
        self.phone._absorb(await self.phone.expect(C.ICBM, C.ICBM_INCOMING))
        await self.phone.flush_acks()
        self.assertEqual(self.phone.received[-1], (self.uin, marker))
        self.assertEqual(len(self.phone.attachments), before + 1)
        uin, token, kind = self.phone.attachments[-1]
        self.assertEqual((uin, kind), (self.uin, C.ATTACH_FILE))

        first_caption = len(self.phone.received)
        await self.phone.drain_for(0.1)
        parts = [text for _, text in self.phone.received[first_caption:]]
        self.assertGreater(len(parts), 1)
        self.assertEqual("".join(parts), "Друг: " + caption)
        self.assertTrue(all(len(part) <= 20 for part in parts))
        self.assertEqual(len(self.phone.attachments), before + 1)
        self.assertEqual(await self.phone.request_file(uin, token), ("song.mp3", b"original"))
        self.assertEqual(self.side.file_bytes.await_args.args[:2], (555, 46))

    async def test_v8_large_track_has_preview_but_file_respects_limit(self):
        _, _, token, _ = await self.receive(("j2me", 240, 320, 10240), (1, 38), 15, audio_actions=1)
        # Трек проходит потолок исходников ffmpeg, но не потолок файла для V8.
        file = SimpleNamespace(name="song.mp3", size=5 * 1024 * 1024 + 1, mime_type="audio/mpeg")
        track = SimpleNamespace(audio=True, file=file, download_media=AsyncMock(return_value=b"mp3"))
        self.side.client.get_messages = AsyncMock(return_value=[track])
        del self.side.voice_bytes, self.side.file_bytes  # настоящие проверки размера в TelegramSide
        self.assertEqual(await self.phone._request_bart(self.uin, C.BART_FILE, token, 5, expect_error=True),
                         {"error": 1})
        track.download_media.assert_not_awaited()
        with patch.object(Transcoder, "convert", new_callable=AsyncMock, return_value=b"preview") as encode:
            self.assertEqual(await self.phone.request_voice(self.uin, token), b"preview")
            encode.assert_awaited_once_with(b"mp3", "voice")
        track.download_media.assert_awaited_once()

    async def test_regular_files_and_voice_keep_their_own_actions(self):
        _, _, _, history = await self.receive(("j2me", 240, 320, 10240), (1, 38), 15, audio_actions=1)
        await self.incoming(HistoryItem(self.music.when, "Друг", "[файл notes.txt]", 46, "file"))
        async with asyncio.timeout(5):
            while len(self.phone.attachments) < 3:
                await self.phone.drain_for(0.05)
        _, doc_token, doc_kind = self.phone.attachments[-1]
        self.assertEqual(doc_kind, C.ATTACH_FILE)
        self.assertNotIn("[аудио](", self.phone.received[-1][1])
        for request, token in ((C.BART_VOICE, doc_token), (C.BART_FILE, history[1][2])):
            self.assertEqual(await self.phone._request_bart(self.uin, request, token, 5,
                                                           expect_error=True), {"error": 1})
        self.side.voice_bytes.assert_not_awaited()
        self.side.file_bytes.assert_not_awaited()
        self.side.file_bytes.return_value = ("notes.txt", b"document")
        self.assertEqual(await self.phone.request_file(self.uin, doc_token), ("notes.txt", b"document"))
        self.assertFalse(self.side.file_bytes.await_args.kwargs.get("audio_only", False))


if __name__ == "__main__":
    unittest.main()
