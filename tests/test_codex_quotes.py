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

from bridge import policy
from bridge.bridge import Bridge
from bridge.codex import CODEX_PEER
from bridge.codex_history import CodexHistory, FIRST_ID
from bridge.db import Storage
from bridge.config import Config
from bridge.express.client import ExpressSide, chat_peer
from bridge.max.client import MaxSide, to_peer
from bridge.oscar import blocks, const as C
from bridge.oscar.proto import Snac, pstr8
from bridge.oscar.server import Session
from tests.test_contact_names import incoming_tlvs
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
        self.assertTrue(self.bridge.quote_supported(self.target))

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
        ex.on_message = self.bridge.express._on_new_message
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

    async def test_answer_has_live_and_history_reference_and_quotes_back_once(self):
        self.session.tmm_version = (1, 33)
        del self.bridge.reply  # use the actual answer, queue and wire path
        question = await self.bridge.on_phone_message(self.target, "Что на фото?")
        await self.finish()
        rows, more = await self.bridge.fetch_history(self.target, 10)
        self.assertEqual([(r[2], r[0].split(": ", 1)[1]) for r in rows],
                         [(True, "Что на фото?"), (False, "Вижу.")])
        self.assertFalse(more)
        self.assertEqual(rows[0][4], question.message_id)
        ref = rows[1][4]
        self.assertGreater(ref, FIRST_ID)
        self.assertTrue(self.session.quote_enabled(self.target))
        answer, = self.bridge.storage.peek_pending()
        await self.session.deliver(self.target, answer[2], row_id=answer[0], wait_ack=True)
        fields = incoming_tlvs(self.session.send_snac.await_args.args[2])
        self.assertEqual(fields.get(C.TLV_TMM_MESSAGE_REF), blocks.message_ref(ref))
        self.assertIsNone(fields.get(C.TLV_TMM_OUTGOING))

        payload = pstr8(str(self.source).encode()) + pstr8(str(self.target).encode()) + blocks.message_ref(ref)
        request = Snac(C.SSBI, C.SSBI_QUOTE, 0, 93, payload)
        await asyncio.gather(self.session.on_quote(request), self.session.on_quote(request))
        self.session.send_snac.assert_awaited_with(C.SSBI, C.SSBI_QUOTE_ACK, b"\0", request_id=93)
        body = "Цитировано из Codex, чат «Codex»:\nВижу."
        self.assertEqual([m[1] for m in self.tg.sent], [body])
        copy, = [r for r in self.bridge.storage.peek_pending(with_direction=True) if r[1] == self.source]
        self.assertEqual((copy[2], copy[-1], self.bridge.storage.pending_message_id(copy[0])),
                         (body, True, "1001"))
        for wait_ack in (False, True):
            await self.session.deliver(self.source, copy[2], wait_ack=wait_ack, row_id=copy[0], outgoing_at=copy[3])
            fields = incoming_tlvs(self.session.send_snac.await_args.args[2])
            self.assertEqual(int.from_bytes(fields.get(C.TLV_TMM_OUTGOING), "big"), copy[3])
            self.assertEqual(fields.get(C.TLV_TMM_MESSAGE_REF), blocks.message_ref(1001))
        self.assertTrue(await self.bridge.on_phone_quote(self.source, self.target, 1))
        self.assertEqual(len(self.tg.sent), 1)
        self.assertEqual(len(self.bridge.storage.peek_pending()), 2)

        max_client = Maximum()
        self.bridge.max = MaxSide(self.bridge.cfg, self.bridge.on_telegram_message, client=max_client)
        self.bridge.active["max"] = True
        self.bridge.active["telegram"] = False
        target = self.contact(to_peer(-5678), "MAX")
        self.assertFalse(await self.bridge.on_phone_quote(target, self.target, ref))
        self.assertEqual(max_client.sent[-1]["message"]["text"], body)
        ex = Express()
        self.bridge.express = ExpressSide(self.bridge.cfg, self.bridge.on_telegram_message, client=ex)
        ex.on_message = self.bridge.express._on_new_message
        self.bridge.active["express"] = True
        await self.bridge.express.dialogs()
        target = self.contact(chat_peer(PERSONAL), "eXpress")
        self.assertFalse(await self.bridge.on_phone_quote(target, self.target, ref))
        self.assertEqual(ex.sent[-1], (PERSONAL, body))

    async def test_132_can_quote_codex_without_a_live_sent_copy(self):
        del self.bridge.reply
        contact = self.bridge.storage.contact_by_uin(self.target)
        await self.bridge.reply(contact, "Ответ для пересылки")
        queued, = self.bridge.storage.peek_pending()
        await self.session.deliver(self.target, queued[2], row_id=queued[0], wait_ack=True)
        fields = incoming_tlvs(self.session.send_snac.await_args.args[2])
        ref = fields.get(C.TLV_TMM_MESSAGE_REF)
        self.assertEqual(ref, blocks.message_ref(int(self.bridge.storage.pending_message_id(queued[0]))))
        data = pstr8(str(self.source).encode()) + pstr8(str(self.target).encode()) + ref
        await self.session.on_quote(Snac(C.SSBI, C.SSBI_QUOTE, 0, 25, data))
        self.session.send_snac.assert_awaited_with(C.SSBI, C.SSBI_QUOTE_ACK, b"\0", request_id=25)
        self.assertTrue(self.tg.sent[-1][1].endswith("Ответ для пересылки"))
        self.assertFalse(any(r[1] == self.source for r in self.bridge.storage.peek_pending()))

    async def test_photo_original_and_copied_question_after_restart(self):
        self.session.tmm_version = (1, 33)
        del self.bridge.reply
        self.tg.message = telegram_photo(123, self.jpeg, "Первое фото")
        async def draw(argv, prompt):
            (Path(self.bot.outdir) / "result.png").write_bytes(self.png)
            return await self.model(argv, prompt)
        self.bot._run.side_effect = draw
        self.assertFalse(await self.bridge.on_phone_quote(self.target, self.source, 123))
        await self.finish()
        question, answer, image = self.bridge.storage.peek_pending(with_direction=True)
        self.assertEqual([r[-1] for r in (question, answer, image)], [True, False, False])
        ref = int(self.bridge.storage.pending_message_id(image[0]))
        self.assertEqual(image[6], "photo:" + str(ref))
        (Path(self.bot.outdir) / "result.png").write_bytes(self.jpeg)
        reopened = Storage(self.bridge.cfg.db)
        self.addCleanup(reopened.close)
        self.bridge.codex_history = CodexHistory(reopened, 100)
        self.assertEqual(self.bridge.codex_history.photo(ref), self.png)
        self.assertEqual(self.bridge.codex_history.photo(int(question[6][6:])), self.jpeg)
        self.assertTrue(await self.bridge.fetch_attachment(self.target, image[6]))
        sent = []
        async def upload(peer, **kw):
            sent.append((peer, Path(kw["file"]).read_bytes(), kw["caption"]))
            return NS(id=778)
        self.tg.send_file = upload
        self.assertFalse(await self.bridge.on_phone_quote(self.source, self.target, ref))
        self.assertEqual(sent[0][:2], (-1000000001234, self.png))
        forwarded = self.bridge.storage.peek_pending(with_direction=True)[-1]
        self.assertEqual((forwarded[1], forwarded[6], forwarded[-1]), (self.source, "photo:778", True))
        self.assertEqual((await self.bridge.fetch_history(self.target, 1))[0][0][4], ref)

    def test_bounded_sources_and_upgrade_of_pending_text(self):
        store = self.bridge.storage
        hist = CodexHistory(store, 1)
        store.queue(self.target, "Ответ до обновления", 10, forced=True, ts=1700000000)
        hist.adopt_pending_text(self.target)
        row = store.peek_pending()[0]
        ref = int(store.pending_message_id(row[0]))
        self.assertEqual(hist.quote_content(ref).text, "Ответ до обновления")
        self.assertEqual(hist.history(1)[0].when.timestamp(), 1700000000)
        root, _ = hist.add(self.target, "Фото", True, [("1.jpg", self.jpeg), ("2.png", self.png)])
        self.assertIsNotNone(hist.quote_content(ref))  # still pending
        self.assertEqual(len(hist.quote_content(root).media), 2)
        children = hist.history(2, group_photos=False)
        self.assertEqual([m.text for m in children], ["Фото", "[фото]"])
        self.assertEqual(hist.photo(children[1].msg_id), self.png)
        store.drop_pending(row[0])
        fresh, _ = hist.add(self.target, "Новый ответ", False)
        self.assertGreater(fresh, children[1].msg_id)
        self.assertIsNone(hist.quote_content(ref))
        self.assertIsNone(hist.photo(children[1].msg_id))

    async def test_desktop_forward_is_live_only(self):
        self.session.tmm_version = (1, 33)
        self.bridge.oscar.session = None
        peer = -1000000001234
        event = NS(is_private=True, message=types.Message(id=401, peer_id=types.PeerChannel(1234), date=NOW,
            message="Переслано с компьютера", out=True, fwd_from=types.MessageFwdHeader(date=NOW)))
        await self.bridge.telegram._on_own_message(event)
        self.assertEqual(self.bridge.storage.pending_count(), 0)
        self.assertTrue(self.bridge.storage.message_processed(self.source, 401))

        # Login, including a repeated event and an older desktop send delivered late.
        self.bridge.oscar.session_arrived(self.session)
        self.session.ready = True
        self.session.ready_at = int(NOW.timestamp())
        await self.bridge.telegram._on_own_message(event)
        self.assertFalse(await self.bridge.on_telegram_message(peer, "Я", "Запоздалое",
                         self.session.ready_at - 1, message_id=400, outgoing=True))
        self.assertEqual(self.bridge.oscar.sift_pending(), [])
        async def source_history(peer_id, **options):
            self.assertEqual(peer_id, peer)
            yield event.message
        self.tg.iter_messages = source_history
        history, _ = await self.bridge.fetch_history(self.source, 1)
        self.assertTrue(history[0][2])
        self.assertEqual(history[0][4], 401)
        self.assertIn("Переслано с компьютера", history[0][0])
        event.message.id = 402
        await self.bridge.telegram._on_own_message(event)
        self.assertTrue(await self.bridge.on_telegram_message(peer, "Я", "Это другой человек", message_id=403))
        own, other = self.bridge.oscar.sift_pending()
        self.assertIn("Переслано с компьютера", own[2])
        self.assertTrue(own[-1])
        self.assertEqual((other[2], other[-1]), ("Я: Это другой человек", False))
        self.session.tmm_version = (1, 32)
        self.assertEqual(self.bridge.oscar.sift_pending()[0][2], "Я: " + own[2])

        # A lost ACK must not resurrect a live mirror. An explicit quote and unread
        # incoming text must survive precisely the same disconnect and legacy login.
        self.bridge.storage.mark_sent(own[0])
        await self.bridge.oscar.deliver(self.source, "Цитата с телефона", forced=True, outgoing=True, message_id=404)
        self.bridge.oscar.session_gone(self.session)
        self.bridge.oscar.session_arrived(self.session)
        self.assertEqual([r[2] for r in self.bridge.oscar.sift_pending()], [other[2], "Я: Цитата с телефона"])

    async def test_mirror_during_reconnect_or_busy_is_not_replayed(self):
        peer = -1000000001234
        old = self.session
        old.ready = True
        self.bridge.oscar.session = old
        replacement = Session(self.bridge.oscar, None, NS(get_extra_info=lambda _: ("127.0.0.1", 2)))
        replacement.ready = True
        async def reconnect(_):
            self.bridge.oscar.session_gone(old)
            self.bridge.oscar.session_arrived(replacement)
        self.bridge.stop_typing = reconnect
        self.assertFalse(await self.bridge.on_telegram_message(peer, "Я", "Старый сеанс", message_id=405, outgoing=True))
        self.assertEqual(self.bridge.storage.pending_count(), 0)
        self.bridge.stop_typing = AsyncMock()
        self.bridge.mode = policy.BUSY
        self.assertFalse(await self.bridge.on_telegram_message(peer, "Я", "Придержано", message_id=406, outgoing=True))
        self.assertEqual(self.bridge.storage.held_count(), 1)
        self.bridge.oscar.session_gone(replacement)
        self.assertEqual(self.bridge.storage.held_count(), 0)
        self.assertFalse(await self.bridge.on_telegram_message(peer, "Я", "Офлайн в занятом", message_id=407, outgoing=True))
        self.assertEqual(self.bridge.storage.held_count(), 0)

    async def test_legacy_queue_verified_against_actual_telegram_direction(self):
        db = Path(self.bridge.cfg.db).with_name("upgrade.db")
        old = Storage(str(db))
        peer = -1000000001234
        uin = old.uin_for_peer(peer, kind="chat", title="Старый чат", group_name="Чаты")
        old.queue(uin, "Я: прочитано", 10, message_id=19)
        old.queue(uin, "Я: своё", 10, message_id=20)
        old.queue(uin, "Я: чужое", 10, message_id=21)
        old.hold(uin, "Я: своё", int(NOW.timestamp()), 10, message_id=20)
        for table in ("pending", "held"):
            old.conn.execute(f"ALTER TABLE {table} DROP COLUMN outgoing")
        old.close()
        self.bridge.cfg.db = str(db)
        upgraded = Bridge(self.bridge.cfg)
        self.addCleanup(upgraded.storage.close)
        upgraded.telegram.client.session.close()
        upgraded.telegram.client = self.tg
        self.tg.get_messages = AsyncMock(return_value=[
            types.Message(id=20, peer_id=types.PeerChannel(1234), date=NOW, message="своё", out=True),
            types.Message(id=21, peer_id=types.PeerChannel(1234), date=NOW, message="Я: чужое", out=False)])
        self.assertEqual(upgraded.storage.peek_pending(), [])
        self.tg.get_messages.side_effect = TimeoutError()
        await upgraded.on_inbox_read(peer, 19)
        await upgraded._resolve_old_mirrors()
        self.assertNotIn(19, upgraded._old_mirrors[peer])
        self.assertEqual(upgraded.storage.peek_pending(), [])
        self.tg.get_messages.side_effect = None
        await upgraded._resolve_old_mirrors()
        rows = upgraded.storage.peek_pending(with_direction=True)
        self.assertEqual([(r[2], r[-1]) for r in rows], [("Я: чужое", False)])
        self.assertEqual(upgraded.storage.held_count(), 0)
        self.assertEqual(self.tg.get_messages.await_count, 2)
        self.assertFalse(upgraded.storage.legacy_mirrors())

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
