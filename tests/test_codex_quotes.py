"""Phone quote requests, original network photos, and the input given to Codex."""

import asyncio
from io import BytesIO
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from PIL import Image
from telethon import types

from bridge.bridge import Bridge
from bridge.codex import CODEX_PEER
from bridge.config import Config
from bridge.express.client import ExpressSide, chat_peer
from bridge.max.client import MaxSide, to_peer
from bridge.oscar import blocks, const as C
from bridge.oscar.proto import Snac, pstr8
from bridge.oscar.server import Session
from tests.test_cross_quote import BIG_ID, Maximum, NOW, Telegram
from tests.test_express import BOSS, PERSONAL, raw_event
from tests.test_quote_media import Express


def picture(color, fmt):
    out = BytesIO()
    Image.new("RGB", (12, 8), color).save(out, fmt)
    return out.getvalue()


def telegram_photo(number, data, caption="", group=None):
    media = types.MessageMediaPhoto(photo=types.Photo(number, 1, b"", NOW, [], 1))
    msg = types.Message(id=number, peer_id=types.PeerChannel(1234), date=NOW,
                        message=caption, grouped_id=group, media=media)
    async def download(file, progress_callback):
        progress_callback(len(data), len(data))
        Path(file).write_bytes(data)
        return file
    msg.download_media = AsyncMock(side_effect=download)
    return msg


class CodexQuotes(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "private, workspace"
        cfg = Config(tg_api_id=1, tg_api_hash="x", tg_session=str(Path(tmp.name) / "telegram"),
                     db=str(Path(tmp.name) / "bridge.db"),
                     codex_enabled=True, codex_sandbox="podman", codex_workdir=str(self.root))
        self.bridge = Bridge(cfg)
        self.addCleanup(self.bridge.storage.close)
        self.target = self.contact(CODEX_PEER, "Codex")
        self.source = self.contact(-1000000001234, "Альбомы")
        self.tg = Telegram()
        self.bridge.telegram.client.session.close()
        self.bridge.telegram.client = self.tg
        self.session = Session(self.bridge.oscar, None, NS(get_extra_info=lambda _: ("127.0.0.1", 1)))
        self.session.tmm_version = (1, 32)
        self.session.send_snac = AsyncMock()
        self.bridge.oscar.session = self.session
        self.bridge.oscar.notify_typing = AsyncMock()
        self.bridge.reply = AsyncMock()
        self.bot = self.bridge.codex
        self.bot._run = AsyncMock(side_effect=self.model)
        self.turns = []
        self.jpeg = picture("blue", "JPEG")
        self.png = picture("red", "PNG")

    def contact(self, peer, title):
        return self.bridge.storage.uin_for_peer(peer, kind="chat", title=title, group_name="Чаты")

    async def model(self, argv, prompt):
        self.assertEqual(argv[-1], "-")
        paths = [self.root / argv[i+1] for i, flag in enumerate(argv) if flag == "--image"]
        self.assertTrue(all(p.parent == self.root for p in paths))
        self.turns.append((prompt, [p.read_bytes() for p in paths], "resume" in argv))
        return dict(result="Вижу.", session_id="612a0a31-59af-4a19-a704-fa84f3472230")

    async def finish(self):
        await asyncio.gather(*self.bridge._background)
        await asyncio.sleep(0)
        self.assertEqual(list(self.root.glob(".quote-*")), [])

    async def test_phone_ack_then_reply_and_followup(self):
        self.tg.message = telegram_photo(123, self.jpeg, "Подпись")
        started, release = asyncio.Event(), asyncio.Event()

        async def held(argv, prompt):
            started.set()
            await release.wait()
            return await self.model(argv, prompt)

        self.bot._run.side_effect = held
        body = pstr8(str(self.target).encode()) + pstr8(str(self.source).encode()) + blocks.message_ref(123)
        request = Snac(C.SSBI, C.SSBI_QUOTE, 0, 20, body)
        await asyncio.wait_for(asyncio.gather(self.session.on_quote(request), self.session.on_quote(request)), 2)
        self.session.send_snac.assert_awaited_with(C.SSBI, C.SSBI_QUOTE_ACK, b"\0", request_id=20)
        await asyncio.wait_for(started.wait(), 2)
        self.bridge.reply.assert_not_awaited()
        self.tg.message.download_media.assert_awaited_once()
        release.set()
        await self.finish()
        self.assertEqual(self.turns, [("Цитировано из Telegram, чат «Альбомы»:\nПодпись", [self.jpeg], False)])
        self.assertEqual(self.bridge.reply.await_args.args[1], "Вижу.")
        self.assertEqual(await self.bridge.on_phone_message(self.target, "Какого цвета?"), -1)
        await self.finish()
        self.assertEqual(self.turns[-1], ("Какого цвета?", [], True))
        self.assertFalse(self.bridge.quote_supported(self.target))

    async def test_telegram_album_and_old_client(self):
        first = telegram_photo(10, self.jpeg, "Раз", 55)
        second = telegram_photo(14, self.png, "Два", 55)
        other = telegram_photo(12, self.jpeg, "Чужой", 77)
        async def lookup(peer, ids=None, **options):
            return {10: first, 14: second}[ids] if ids else [second, other, first]
        self.tg.get_messages = lookup
        self.assertFalse(await self.bridge.on_phone_quote(self.target, self.source, 10))
        await self.finish()
        self.assertEqual(self.turns[-1][0].split("\n")[1:], ["Раз", "Два"])
        self.assertEqual(self.turns[-1][1], [self.jpeg, self.png])
        second.noforwards = True
        self.assertIn("запрещена", await self.bridge.on_phone_quote(self.target, self.source, 10))
        self.session.tmm_version = (1, 31)
        self.assertFalse(await self.bridge.on_phone_quote(self.target, self.source, 10))
        await self.finish()
        self.assertEqual(self.turns[-1][1:], ([self.jpeg], True))
        other.download_media.assert_not_awaited()

    async def test_max_files_and_express_reference(self):
        max_client = Maximum()
        self.bridge.max = MaxSide(self.bridge.cfg, self.bridge.on_telegram_message, client=max_client)
        self.bridge.active["max"] = True
        source = self.contact(to_peer(-5678), "Работа")
        media = NS(type="FILE", name="../image,1.dat", size=len(self.png), url="https://fixture/image")
        max_client.message = NS(id=BIG_ID, chat_id=-5678, text="", attaches=[media])
        self.bridge.max._download = AsyncMock(return_value=self.png)
        self.bot.session_id = "expired"
        async def retry(argv, prompt):
            response = await self.model(argv, prompt)
            return None if "resume" in argv else response
        self.bot._run.side_effect = retry
        self.assertFalse(await self.bridge.on_phone_quote(self.target, source, BIG_ID))
        await self.finish()
        self.assertEqual([t[1:] for t in self.turns], [([self.png], True), ([self.png], False)])
        self.assertIn("MAX, чат «Работа»", self.turns[-1][0])
        media.type = "VIDEO"
        self.assertIn("другое вложение", await self.bridge.on_phone_quote(self.target, source, BIG_ID))
        self.bridge.max._download.assert_awaited_once()
        self.bot._run.side_effect = self.model
        ex = Express()
        self.bridge.express = ExpressSide(self.bridge.cfg, self.bridge.on_telegram_message, client=ex)
        self.bridge.active["express"] = True
        await self.bridge.express.dialogs()
        source = self.contact(chat_peer(PERSONAL), "Личный")
        event = raw_event(300, PERSONAL, BOSS, "Фото", kind="image",
                          payload=dict(file="/media", fileName="phone.jpg", fileSize=len(self.jpeg),
                                       fileMimeType="image/jpeg"))
        ex.rows[PERSONAL] = [event]
        ex.download = AsyncMock(return_value=self.jpeg)
        ref = self.bridge.storage.quote_reference(source, event["syncId"])
        self.assertFalse(await self.bridge.on_phone_quote(self.target, source, ref))
        await self.finish()
        self.assertEqual(self.turns[-1], ("Цитировано из eXpress, чат «Личный»:\nФото", [self.jpeg], True))
        ex.allowed = False
        self.assertTrue(await self.bridge.on_phone_quote(self.target, source, ref))
        ex.download.assert_awaited_once()

    async def test_failure_and_cancel_clean_staged_photos(self):
        first = telegram_photo(1, self.jpeg, group=1)
        bad = telegram_photo(2, b"this is not a photo", group=1)
        self.tg.get_messages = AsyncMock(side_effect=[first, [first, bad]])
        self.assertIn("Codex не смог открыть фото", await self.bridge.on_phone_quote(self.target, self.source, 1))
        self.assertFalse(self.bridge._background)
        self.assertEqual(list(self.root.glob(".quote-*")), [])
        self.tg.get_messages = AsyncMock(return_value=telegram_photo(3, self.png))
        self.assertFalse(await self.bridge.on_phone_quote(self.target, self.source, 3))
        task, = self.bridge._background
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        await self.finish()
        self.bot._run.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
