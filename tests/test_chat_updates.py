"""Replies and chat revisions with real storage and offline provider fixtures."""
import datetime as dt
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from telethon import types, utils
from bridge.bridge import Bridge
from bridge.config import Config
from bridge.express.client import chat_peer
from bridge.express.web import ExpressClient
from bridge.max.client import MaxSide, to_peer
from bridge.oscar import const as C
from bridge.oscar.proto import Snac, tlv
from bridge.oscar.server import Session
from bridge.updates import change_id
from tests.test_receipts import request


class ChatUpdates(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        root = Path(work.name)
        self.bridge = Bridge(Config(tg_api_id=1, tg_api_hash="test", db=str(root/"db"),
                                    tg_session=str(root/"tg"), mark_read=False))
        self.db = self.bridge.storage
        self.tg = self.bridge.telegram
        self.addCleanup(self.db.close)
        self.addCleanup(self.tg.client.session.close)
        self.tg.client = AsyncMock()
        self.peer = types.PeerUser(111)
        self.uin = self.chat(111)
        self.stamp = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=1)

    def chat(self, peer, topic=0):
        return self.db.uin_for_peer(peer, kind="user", title="Тест", group_name="Test", topic_id=topic)

    def event(self, mid, body, parent=None):
        msg = types.Message(id=mid, peer_id=self.peer, date=self.stamp, message=body, out=False,
                            reply_to=types.MessageReplyHeader(reply_to_msg_id=parent) if parent else None)
        return NS(message=msg, is_private=True, chat=NS(forum=False))

    async def test_revisions_are_new_rows_without_replacing_or_advancing_history(self):
        await self.tg._on_new_message(self.event(61, "до"))
        await self.tg._on_new_message(self.event(62, "ответ", 61))
        original_cursor = self.db.contact_by_uin(self.uin).last_ts
        self.db.drop_read_inbox(111, 61, by_id=True)
        for text in ["после", "после", "ещё раз"]:
            event = self.event(61, text)
            event.message.edit_date = self.stamp + dt.timedelta(minutes=30)
            await self.tg._on_edit(event)
        self.tg._recent_messages.clear()  # A deletion can arrive after restart, without a chat ID.
        for _ in range(2):
            await self.tg._on_delete(NS(chat_id=None, deleted_ids=[61, 61, 9999]))
        rows = self.db.peek_pending(with_direction=True)
        self.assertEqual([r[2] for r in rows], [
            "[В ответ на: до]\nответ", "[Изменено] после", "[Изменено] ещё раз",
            "[Удалено] Сообщение #61"])
        self.assertTrue(all(r[1] == self.uin and not r[4] and not r[-1] for r in rows))
        refs = [self.bridge.quote_reference(self.uin, self.db.pending_message_id(r[0])) for r in rows]
        self.assertEqual(refs, [62, 61, 61, 0])
        self.assertEqual(self.db.contact_by_uin(self.uin).last_ts, original_cursor)

    async def test_long_edit_compares_the_entire_message(self):
        prefix = "длинный текст " * 30
        await self.tg._on_new_message(self.event(42, prefix + "1"))
        await self.tg._on_edit(self.event(42, prefix + "1"))
        await self.tg._on_edit(self.event(42, prefix + "2"))
        self.assertEqual([r[2] for r in self.db.peek_pending()],
                         [prefix + "1", "[Изменено] " + prefix + "2"])

    async def test_anonymous_delete_is_not_guessed(self):
        self.chat(222)
        for peer in (111, 222):
            await self.bridge.on_telegram_message(peer, "", "текст", message_id=7)
        await self.tg._on_delete(NS(chat_id=None, deleted_ids=[7]))
        self.assertEqual(len(self.db.peek_pending()), 2)

    async def test_native_reply_envelope_and_invalid_references(self):
        server = self.bridge.oscar
        session = Session(server, None, NS(get_extra_info=lambda _: ("127.0.0.1", 1)))
        session.ready = True
        session.tmm_version = (1, 33)
        server.session = session
        session.send_snac = AsyncMock(return_value=True)
        self.tg.client.get_messages.return_value = self.event(71, "оригинал").message
        self.tg.client.send_message.return_value = NS(id=72)
        _, packet = request(self.uin, text="[В ответ на: оригинал]\n!help")
        async def send(ref):
            await session.on_icbm_send(Snac(C.ICBM, C.ICBM_SEND, 0, 1,
                                            packet.data + tlv(C.TLV_TMM_REPLY_TO, ref)))
        for ref in (b"", bytes(8), b"x"):
            await send(ref)
        self.tg.client.send_message.assert_not_awaited()
        await send((71).to_bytes(8, "big"))
        self.tg.client.send_message.assert_awaited_once_with(111, "!help", reply_to=71)
        self.assertTrue(any(c.args[1] == C.TMM_MESSAGE_REF for c in session.send_snac.await_args_list))
        self.tg.client.get_messages.return_value.peer_id = types.PeerUser(222)
        self.bridge.reply = AsyncMock()
        await send((71).to_bytes(8, "big"))
        self.assertEqual(self.tg.client.send_message.await_count, 1)
        self.bridge.reply.assert_awaited_once()
        server.session = None

    async def test_telegram_forum_title_is_not_a_reply(self):
        self.peer = types.PeerChannel(112)
        peer = utils.get_peer_id(self.peer)
        self.chat(peer, 10)
        msg = self.event(11, "текст", 10).message
        msg.reply_to.forum_topic = True
        self.assertEqual(await self.tg._with_reply(peer, msg, "текст"), "текст")
        self.tg.client.get_messages.return_value = msg
        self.tg.client.send_message.return_value = NS(id=15)
        self.assertIsNone(await self.tg.send(peer, "ответ", 20, reply_to=11))
        await self.tg.send(peer, "ответ", 10, reply_to=11)
        self.tg.client.send_message.assert_awaited_once_with(peer, "ответ", reply_to=11)

    async def test_max_replies_changes_and_large_ids(self):
        side = MaxSide(self.bridge.cfg, self.bridge.on_telegram_message, client=AsyncMock())
        self.bridge.max = side
        self.bridge.active["max"] = True
        uid = self.chat(to_peer(73))
        side._chat = AsyncMock(return_value=None)
        side._user = AsyncMock(return_value=None)
        big = 2**63 + 100
        msg = NS(id=big, sender=104, chat_id=73, text="слова", time=1700000000000,
                 link=NS(type="REPLY", message=NS(text="цитата", id=44)))
        await side._on_new_message(msg)
        msg.text = "исправлено"
        await side._on_new_message(msg, edited=True)
        await side._on_delete(NS(chat_id=73, message_ids=[big, big]))
        rows = self.db.peek_pending()
        self.assertEqual(len(rows), 3)
        self.assertIn("[В ответ на: цитата]\nслова", rows[0][2])
        self.assertIn("[Изменено]", rows[1][2])
        self.assertIn("[Удалено]", rows[2][2])
        side.client.get_message.return_value = msg
        side.client.send_message.return_value = NS(id=big+1, time=1700000030000)
        await self.bridge.on_phone_message(uid, "да", big)
        side.client.send_message.assert_awaited_once_with(73, "да", reply_to=big)

    async def test_express_reply_requires_the_selected_source_and_menu(self):
        web = ExpressClient("unused")
        for name in ("_open", "_close", "_clear_input", "_writable", "_type", "_sent"):
            setattr(web, name, AsyncMock())
        web._loaded = AsyncMock(return_value=[])
        web._stop_typing = Mock()
        node = AsyncMock()
        web._source_node = AsyncMock(return_value=node)
        web._page = Mock()
        web._page.keyboard = AsyncMock()
        menu = web._page.locator.return_value.filter.return_value
        menu.count = AsyncMock(return_value=0)
        menu.first = AsyncMock()
        menu.first.is_visible.return_value = True
        source = NS(chat_id="one", id="1", deleted=False)
        self.assertIsNone(await web.send("two", "да", reply_to=source))
        web._source_node.assert_not_awaited()
        self.assertIsNone(await web.send("one", "да", reply_to=source))
        web._type.assert_not_awaited()
        web._page.keyboard.press.assert_awaited_once_with("Escape")
        menu.count.return_value = 1
        await web.send("one", "да", reply_to=source)
        web._source_node.assert_awaited_with(source)
        node.click.assert_awaited_with(button="right")
        web._page.get_by_text.assert_called_with("Ответить", exact=True)
        menu.first.click.assert_awaited_once()
        web._type.assert_awaited_once_with("да")
        web._page.keyboard.press.assert_awaited_with("Enter")

    async def test_express_ref_is_scoped_to_chat(self):
        source = "00000000-0000-0000-0000-000000000021"
        peer = chat_peer("00000000-0000-0000-0000-000000000022")
        uid = self.chat(peer)
        self.bridge.express = AsyncMock()
        self.bridge.active["express"] = True
        ref = self.bridge.quote_reference(uid, change_id(source, text="правка"))
        self.assertTrue(ref)
        await self.bridge.on_phone_message(uid, "текст", ref)
        self.bridge.express.send.assert_awaited_once_with(peer, "текст", 0, reply_to=source)


if __name__ == "__main__":
    unittest.main()
