"""One MAX message owns several photos, including when it was forwarded."""
import io
import struct
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from PIL import Image
from pymax.types.domain import Message
from bridge.bridge import Bridge
from bridge.config import Config
from bridge.max.client import MaxSide, to_peer
from bridge.oscar import blocks, const as C
from bridge.oscar.proto import Reader, Snac, pstr8
from bridge.oscar.server import Session
from tests.test_contact_names import incoming_tlvs
from tests.test_max import FakeMax, DIALOG_ID, GROUP_ID, ME, MOM, NOW_MS
from tests.test_max_history import history_data


def message(mid, **fields):
    return dict(id=mid, chatId=DIALOG_ID, sender=MOM, type="USER", time=NOW_MS, **fields)


class MaxPhotoAlbums(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.bridge = Bridge(Config(tg_api_id=1, tg_api_hash="x", tg_session="", db=":memory:"))
        self.addCleanup(self.bridge.storage.close)
        self.addCleanup(self.bridge.telegram.client.session.close)
        self.client = FakeMax()
        self.side = MaxSide(self.bridge.cfg, self.bridge.on_telegram_message, client=self.client)
        self.side.me_id = ME
        self.bridge.max = self.side
        self.bridge.active["max"] = True
        self.peer = to_peer(DIALOG_ID)
        self.uin = self.bridge.storage.uin_for_peer(self.peer, kind="user", title="Мама", group_name="MAX")
        self.session = Session(self.bridge.oscar, None, NS(get_extra_info=lambda name: None))
        self.session.tmm_version = (1, 32)
        self.session.send_snac = AsyncMock(return_value=True)

        self.images = {}
        self.photos = [self.photo(77, 16), self.photo(55, 24), self.photo(99, 32)]
        self.side._download = AsyncMock(side_effect=lambda url, max_bytes=0: self.images[url])
        self.album = Message.model_validate(message(123, text="Три фото", attaches=self.photos))
        self.previous = Message.model_validate(message(122, text="Предыдущее"))
        self.previous.time -= 5000
        self.client.history[DIALOG_ID] = [self.previous, self.album]
        self.client.get_message = AsyncMock(side_effect=lambda chat, mid: next(
            (msg for msg in self.client.history[chat] if msg.id == mid), None))

    def photo(self, photo_id, size):
        url = f"https://files.test/{photo_id}.jpg"
        data = io.BytesIO()
        Image.new("RGB", (size, size)).save(data, "JPEG")
        self.images[url] = data.getvalue()
        return dict(_type="PHOTO", photoId=photo_id, baseUrl=url,
                    photoToken=f"token-{photo_id}", width=size, height=size)

    def assertPhotoSize(self, data, size):
        self.assertIsNotNone(data)
        with Image.open(io.BytesIO(data)) as image:
            self.assertEqual((image.format, image.size), ("JPEG", (size, size)))

    async def history_page(self, offset=0):
        """Read one wire record, as a phone requesting a one-row history page."""
        token = struct.pack(">HHB", 1, offset, 1) + bytes(11)
        body = pstr8(str(self.uin).encode()) + b"\x01" + struct.pack(">HBB", C.BART_HISTORY, 1, 16) + token
        await self.session.on_icon_request(Snac(C.SSBI, C.SSBI_ICQ_REQ, 0, 77, body))
        call = self.session.send_snac.await_args
        reader = Reader(history_data((*call.args, call.kwargs)))
        self.assertEqual(reader.u8(), 0xff)
        more = bool(reader.u8())
        text = reader.read(reader.u16()).decode()
        flags = reader.u8()
        self.assertIn(flags, (0x20, 0x21, 0x61))  # quoted text, photo or album
        count = reader.u8() if flags & 0x40 else (flags & 1)
        tokens = [reader.read(16) for _ in range(count)]
        source = int.from_bytes(reader.read(8), "big")
        self.assertFalse(reader.left)
        return more, text, tokens, source

    async def test_forwarded_album_live_and_catchup(self):
        # MAX returns the original attaches inside link.message; only the outer
        # message is accessible by ID in the receiving chat.
        forwarded = Message.model_validate(message(456, link=dict(type="FORWARD", chatId=87,
            message=message(123, text="Три фото", attaches=self.photos))))
        self.client.history[DIALOG_ID] = [forwarded]
        await self.side._on_new_message(forwarded)
        row, = self.bridge.storage.peek_pending()
        self.assertEqual(self.bridge.storage.pending_message_id(row[0]), "456")
        self.assertIn("Три фото", row[2])
        missed, = await self.side.missed(self.peer, NOW_MS // 1000, 20)
        self.assertEqual((missed.message_id, missed.attach), (456, row[6]))
        self.bridge.oscar.session = self.session
        self.session.ready = True
        await self.bridge.oscar.push(self.uin, row[2], row_id=row[0], attach=row[6])
        frame, = self.session.send_snac.await_args_list
        tlvs = incoming_tlvs(frame.args[2])
        self.assertEqual(tlvs.get(C.TLV_TMM_MESSAGE_REF), blocks.message_ref(456))
        tokens = tlvs.get(C.TLV_TMM_ATTACH)
        self.assertEqual((tokens[0], len(tokens)), (C.ATTACH_PHOTO, 1 + 3 * 16))
        self.side._download.assert_not_awaited()
        forwarded.link.message.attaches.reverse()  # selected photoId survives a different GET order
        for index in (2, 0, 1):
            token = tokens[1 + 16 * index:17 + 16 * index]
            self.assertPhotoSize(await self.bridge.oscar.attachment(token), self.photos[index]["width"])
            self.client.get_message.assert_awaited_with(DIALOG_ID, 456)
        self.assertEqual(self.side._download.await_count, 3)

    async def test_grouped_history_and_old_queue_descriptor(self):
        self.bridge.oscar.session = self.session
        more, text, tokens, source = await self.history_page()
        self.assertEqual((more, len(tokens), source), (True, 3, 123))
        self.assertIn("Три фото", text)
        self.side._download.assert_not_awaited()
        for token, photo in zip(tokens, self.photos):
            self.assertPhotoSize(await self.bridge.oscar.attachment(token), photo["width"])
        self.assertPhotoSize(await self.bridge.fetch_attachment(self.uin, "photo:123"), 16)
        self.album.attaches.pop(1)
        self.side._download.reset_mock()
        self.assertIsNone(await self.bridge.oscar.attachment(tokens[1]))
        self.side._download.assert_not_awaited()

    async def test_legacy_history_paginates_each_member(self):
        self.session.tmm_version = (1, 31)
        self.bridge.oscar.session = self.session
        sources = []
        for offset, photo in enumerate(reversed(self.photos)):
            more, _, tokens, source = await self.history_page(offset)
            self.assertEqual((more, len(tokens)), (True, 1))
            sources.append(source)
            self.assertPhotoSize(await self.bridge.oscar.attachment(tokens[0]), photo["width"])
        self.assertEqual((len(set(sources)), sources[-1]), (3, 123))
        more, _, tokens, source = await self.history_page(3)
        self.assertEqual((more, source, tokens), (False, 122, []))

    async def test_render_and_lastfoto(self):
        rows = await self.side.render_items(self.peer, 1, None, 20)
        self.assertEqual([(r["kind"], r["text"]) for r in rows],
                         [("photo", "Три фото"), ("photo", ""), ("photo", "")])
        self.side._download.assert_not_awaited()
        for row, photo in zip(rows, self.photos):
            self.assertPhotoSize(await row["fetch"](), photo["width"])
        self.side._download.reset_mock()
        pictures = await self.side.last_photos(self.peer, 2)
        self.assertEqual([caption for _, caption in pictures], ["Три фото", ""])
        for (data, _), photo in zip(pictures, self.photos[:2]):
            self.assertPhotoSize(data, photo["width"])
        self.assertEqual(self.side._download.await_count, 2)

    async def test_quote_copies_album_to_target_chat(self):
        self.bridge.oscar.session = self.session
        self.session.tmm_version = (1, 33)
        self.session.ready = True
        target = self.bridge.storage.uin_for_peer(to_peer(GROUP_ID), kind="chat", title="Работа", group_name="MAX")
        forwarded = Message.model_validate({**message(456), "chatId": GROUP_ID, "link": dict(
            type="FORWARD", chatId=DIALOG_ID, message=message(123, text="Три фото", attaches=self.photos))})
        self.client.forward_message = AsyncMock(return_value=forwarded)
        self.client.history[GROUP_ID] = [forwarded]
        self.assertEqual(await self.bridge.on_phone_quote(target, self.uin, 123), "")
        self.client.forward_message.assert_awaited_once_with(chat_id=GROUP_ID, message_id=123, source_chat_id=DIALOG_ID)
        row, = self.bridge.storage.peek_pending(with_direction=True)
        self.assertEqual((row[1], row[-1], self.bridge.storage.pending_message_id(row[0])), (target, True, "456"))
        self.assertIn("Три фото", row[2])
        await self.bridge.oscar.push(target, row[2], row_id=row[0], attach=row[6], outgoing_at=row[3])
        tlvs = incoming_tlvs(self.session.send_snac.await_args.args[2])
        tokens = tlvs.get(C.TLV_TMM_ATTACH)
        self.assertEqual((tokens[0], len(tokens)), (C.ATTACH_PHOTO, 49))
        self.assertEqual(tlvs.get(C.TLV_TMM_MESSAGE_REF), blocks.message_ref(456))
        self.assertPhotoSize(await self.bridge.oscar.attachment(tokens[17:33]), 24)
        self.client.get_message.assert_awaited_with(GROUP_ID, 456)

        # Forwarding a regular file keeps its original attachment action.
        file = dict(_type="FILE", fileId=55, name="readme.txt", size=5, token="file-token")
        self.client.forward_message.return_value = Message.model_validate(message(457, attaches=[file]))
        sent = await self.side.quote(to_peer(GROUP_ID), self.peer, 321)
        self.assertEqual((sent.message_id, sent.kind, sent.attach), (457, "file", "file:457"))

    async def test_twelve_photos(self):
        await self.check_large_album(12)

    async def test_eleven_photos_with_single_member_tail(self):
        await self.check_large_album(11)

    async def check_large_album(self, count):
        photos = [self.photo(1300 - index, 16 + index) for index in range(count)]
        self.client.history[DIALOG_ID] = [Message.model_validate(message(789, text="Пост", attaches=photos))]
        await self.side._on_new_message(self.client.history[DIALOG_ID][0])
        row, = self.bridge.storage.peek_pending()
        self.bridge.oscar.session = self.session
        self.session.ready = True
        await self.bridge.oscar.push(self.uin, row[2], row_id=row[0], attach=row[6])
        frames = self.session.send_snac.await_args_list
        self.assertEqual(len(frames), 2)
        sources = []
        for frame, group in zip(frames, (photos[:10], photos[10:])):
            tlvs = incoming_tlvs(frame.args[2])
            tokens = tlvs.get(C.TLV_TMM_ATTACH)
            self.assertEqual((tokens[0], len(tokens)), (C.ATTACH_PHOTO, 1 + len(group) * 16))
            sources.append(int.from_bytes(tlvs.get(C.TLV_TMM_MESSAGE_REF), "big"))
            for index, photo in enumerate(group):
                token = tokens[1 + index * 16:17 + index * 16]
                self.assertPhotoSize(await self.bridge.oscar.attachment(token), photo["width"])
        self.assertEqual(self.bridge.oscar.awaiting, {frames[-1].args[2][:8]: row[0]})
        self.assertEqual((len(set(sources)), sources[0]), (2, 789))

        for offset, group in enumerate((photos[10:], photos[:10])):
            more, _, tokens, source = await self.history_page(offset)
            self.assertEqual((more, source, len(tokens)), (offset == 0, sources[1 - offset], len(group)))
            for token, photo in zip(tokens, group):
                self.assertPhotoSize(await self.bridge.oscar.attachment(token), photo["width"])
        self.session.tmm_version = (1, 31)
        self.session.send_snac.reset_mock()
        await self.session.deliver(self.uin, row[2], attach=row[6])
        legacy_sources = [int.from_bytes(incoming_tlvs(call.args[2]).get(C.TLV_TMM_MESSAGE_REF), "big")
                          for call in self.session.send_snac.await_args_list]
        self.assertEqual((len(legacy_sources), len(set(legacy_sources)), legacy_sources[0]), (count, count, 789))
        for offset, photo in enumerate(reversed(photos)):
            more, _, tokens, source = await self.history_page(offset)
            self.assertEqual((more, source, len(tokens)), (offset < count - 1, legacy_sources[-offset-1], 1))
            self.assertPhotoSize(await self.bridge.oscar.attachment(tokens[0]), photo["width"])

        self.client.forward_message = AsyncMock(return_value=Message.model_validate(message(990, text="Пост")))
        for ref in set(sources + legacy_sources):
            self.assertEqual(await self.bridge.on_phone_quote(self.uin, self.uin, ref), "")
            self.client.forward_message.assert_awaited_with(chat_id=DIALOG_ID, message_id=789, source_chat_id=DIALOG_ID)
        self.bridge.storage.conn.execute("DELETE FROM quote_sources WHERE uin=?", (self.uin,))
        self.client.forward_message.reset_mock()
        error = await self.bridge.on_phone_quote(self.uin, self.uin, sources[1])
        self.assertIn("устарела", error)
        self.client.forward_message.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
