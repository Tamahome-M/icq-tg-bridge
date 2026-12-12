"""Codex writes an ordinary document and a V8 downloads it over OSCAR/BART."""

import asyncio
from pathlib import Path
import struct
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bridge.bridge import Bridge
from bridge.codex import CODEX_PEER
from bridge.config import Config
from bridge.oscar import const as C
from bridge.oscar.proto import Reader
from tests.fake_jimm import FakeJimm


class CodexFileDelivery(unittest.IsolatedAsyncioTestCase):
    filename = "Отчёт за день.bin"
    data = bytes(range(256)) * 300  # More than one BART packet.

    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.workspace = root / "codex"
        self.cfg = Config(tg_api_id=1, tg_api_hash="x", tg_session=str(root / "tg.session"),
                          db=str(root / "bridge.db"), oscar_host="127.0.0.1", oscar_port=0,
                          oscar_uin="100500", oscar_password="test", avatars=False,
                          typing_prime=False, photos_enabled=False, render_enabled=False,
                          codex_enabled=True, codex_command=sys.executable,
                          codex_workdir=str(self.workspace), codex_sandbox="workspace-write")
        self.started, self.release = asyncio.Event(), asyncio.Event()
        await self.start_bridge()

    async def start_bridge(self):
        self.cfg.oscar_port = 0
        self.bridge = Bridge(self.cfg)
        self.addCleanup(self.bridge.telegram.client.session.close)
        self.addAsyncCleanup(self.bridge.close)
        self.uin = self.bridge.storage.uin_for_peer(CODEX_PEER, kind="bot", title="Codex", group_name="Боты")
        self.bridge.codex._run = AsyncMock(side_effect=self.generate)
        await self.bridge.oscar.start()
        self.cfg.oscar_port = self.bridge.oscar._server.sockets[0].getsockname()[1]

    async def generate(self, _argv, text):
        self.assertEqual(text, "Пришли файл")
        self.started.set()
        await self.release.wait()
        (self.workspace / "out" / "files" / self.filename).write_bytes(self.data)
        return {"result": "Файл готов."}

    async def login(self, *, native):
        phone = FakeJimm(self.cfg.oscar_host, self.cfg.oscar_port, self.cfg.oscar_uin, self.cfg.oscar_password)
        self.addAsyncCleanup(phone.close)
        phone.tmm_version = (1, 33) if native else (1, 38)
        phone.device = ("Motorola V8 native Linux", 240, 320, 32768) if native else ("j2me", 240, 320, 10240)
        phone.media = {"bart_parts16": 1} if native else {}
        await phone.connect()
        await phone.bos(await phone.login_md5_jimm())
        return phone

    async def receive_file(self, phone):
        async with asyncio.timeout(5):
            while not phone.attachments:
                await phone.drain_for(0.05)
        (uin, token, kind), = phone.attachments
        self.assertEqual((uin, kind), (self.uin, C.ATTACH_FILE))
        self.assertTrue(any(self.filename in text for sender, text in phone.received if sender == uin))
        self.assertEqual(await phone.request_file(uin, token), (self.filename, self.data))
        self.assertIn((2, 2), phone.parts_seen)

    async def check_history(self, phone):
        request = struct.pack(">HHB", 10, 0, 1) + bytes(11)
        reply = await phone._request_bart(self.uin, C.BART_HISTORY, request, 5)
        reader = Reader(reply["image"])
        self.assertEqual(reader.read(2), b"\xff\x00")
        files = []
        while reader.left:
            text, flags = reader.pstr16().decode(), reader.u8()
            if flags & 1:
                self.assertEqual(flags & 7, 7)  # Document in a history record.
                self.assertIn(self.filename, text)
                files.append(reader.read(16))
            if flags & 0x20:
                reader.read(8)  # Original Codex message ID for quoting.
        self.assertEqual(len(files), 1)
        self.assertEqual(await phone.request_file(self.uin, files[0]), (self.filename, self.data))

    async def test_native_receives_generated_document_and_downloads_from_history(self):
        phone = await self.login(native=True)
        self.release.set()
        await phone.say(self.uin, "Пришли файл")
        await self.receive_file(phone)
        await self.check_history(phone)

    async def test_two_turns_reusing_filename_deliver_their_own_bytes(self):
        phone = await self.login(native=True)
        first, second = "Первая версия", "Вторая версия"
        first_reply, second_turn = asyncio.Event(), asyncio.Event()
        ask, reply = self.bridge.ask_assistant, self.bridge.reply

        async def generate(_argv, text):
            (self.workspace / "out/files" / self.filename).write_bytes(text.encode())
            return {"result": "Готово: " + text}

        async def hold_first_reply(contact, text):
            if text == "Готово: " + first:
                first_reply.set()
                await self.release.wait()
            await reply(contact, text)

        async def observe_turn(contact, text, **kwargs):
            if text == second:
                second_turn.set()
            await ask(contact, text, **kwargs)

        self.bridge.codex._run = AsyncMock(side_effect=generate)
        self.bridge.ask_assistant = observe_turn
        self.bridge.reply = hold_first_reply
        self.bridge.oscar.notify_typing = AsyncMock()
        await phone.say(self.uin, first)
        await asyncio.wait_for(first_reply.wait(), 5)
        await phone.say(self.uin, second)
        await asyncio.wait_for(second_turn.wait(), 5)
        self.release.set()
        await asyncio.wait_for(asyncio.gather(*self.bridge._background), 5)
        await phone.drain_for(0.2)
        downloads = []
        for uin, token, kind in phone.attachments:
            self.assertEqual((uin, kind), (self.uin, C.ATTACH_FILE))
            downloads.append(await phone.request_file(uin, token))
        self.assertEqual(downloads, [(self.filename, first.encode()), (self.filename, second.encode())])

    async def test_v8_reports_oversize_and_empty_files_before_loading(self):
        async def model(_argv, _text):
            out = self.workspace / "out/files"
            (out / "empty.txt").touch()
            with (out / "large.bin").open("wb") as large:
                large.truncate(5 * 1024 * 1024 + 1)
            return {"result": "Готово."}

        self.bridge.codex._run = AsyncMock(side_effect=model)
        self.bridge.codex.file_bytes = Mock(wraps=self.bridge.codex.file_bytes)
        phone = await self.login(native=True)
        await phone.say(self.uin, "Пришли файлы")
        async with asyncio.timeout(5):
            while len(phone.received) < 3:
                await phone.drain_for(0.05)
        texts = [text for uin, text in phone.received if uin == self.uin]
        self.assertTrue(any("empty.txt" in t and "пуст" in t for t in texts))
        self.assertTrue(any("large.bin" in t and "5 МБ" in t for t in texts))
        self.assertEqual(phone.attachments, [])
        self.bridge.codex.file_bytes.assert_not_called()

    async def test_java_receives_pending_document_after_bridge_restart(self):
        phone = await self.login(native=False)
        await phone.say(self.uin, "Пришли файл")
        await asyncio.wait_for(self.started.wait(), 5)
        await phone.close()
        async with asyncio.timeout(5):
            while self.bridge.oscar.session is not None:
                await asyncio.sleep(0.01)
        self.release.set()
        await asyncio.wait_for(asyncio.gather(*self.bridge._background), 5)
        self.assertTrue(any(row[6].startswith("file:") for row in self.bridge.storage.peek_pending()))
        await self.bridge.close()
        (self.workspace / "out" / "files" / self.filename).unlink(missing_ok=True)
        await self.start_bridge()
        phone = await self.login(native=False)
        await self.receive_file(phone)
        await self.check_history(phone)
        self.bridge.codex._run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
