"""Persistent Codex document IDs, legacy photo albums and the offline queue."""

from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bridge.codex_history import CodexHistory, FIRST_ID
from bridge.db import Storage
from bridge.quotes import QuoteError


class CodexFileHistory(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.root / "bridge.db"
        self.storage = Storage(str(self.db))
        self.addCleanup(lambda: self.storage.close())
        self.uin = 1000001

    def test_upgrade_and_reopen(self):
        self.storage.conn.executescript("""
            CREATE TABLE codex_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT, parent INTEGER NOT NULL, ts INTEGER NOT NULL,
                mine INTEGER NOT NULL, text TEXT NOT NULL, name TEXT NOT NULL, photo BLOB);
            INSERT INTO codex_history VALUES(1,0,100,1,'Фото','old.jpg',X'01');
            INSERT INTO codex_history VALUES(2,1,100,1,'','more.jpg',X'02');
            INSERT INTO codex_history VALUES(3,0,102,0,'Ответ','',NULL);
        """)
        history = CodexHistory(self.storage, 10)
        data = b"%PDF-1.4\0\xff"
        ident, attach = history.add_file(self.uin, "Отчёт.pdf", data)
        self.assertEqual(attach, f"file:{ident}")
        self.assertGreater(ident, FIRST_ID + 3)
        self.storage.close()
        self.storage = Storage(str(self.db))
        history = CodexHistory(self.storage, 10)
        first, second, doc = history.history(3)
        self.assertEqual((first.outgoing, first.attachment, history.photo(FIRST_ID + 2)),
                         (True, f"album:{FIRST_ID + 1},{FIRST_ID + 2}", b"\x02"))
        self.assertEqual((second.msg_id, second.text, second.attachment), (FIRST_ID + 3, "Ответ", ""))
        self.assertEqual((doc.msg_id, doc.attachment, doc.outgoing), (ident, attach, False))
        self.assertIn("Отчёт.pdf", doc.text)
        self.assertEqual(history.history(1, group_photos=False)[0].attachment, attach)
        self.assertIsNone(history.photo(ident))
        for bad in (FIRST_ID, FIRST_ID + 1, FIRST_ID + 3, ident + 1, 2**64):
            self.assertIsNone(history.file(bad, len(data)))
        self.assertIsNone(history.file(ident, len(data) - 1))
        self.assertEqual(history.file(ident, len(data)), ("Отчёт.pdf", data))
        self.assertEqual(history.file(ident, 0), ("Отчёт.pdf", data))
        self.assertEqual([m.kind for m in history.quote_content(first.msg_id).media], ["photo", "photo"])

    async def test_pending_document_survives_pruning_and_can_be_quoted(self):
        history = CodexHistory(self.storage, 1)
        data = bytes(range(64))
        body = "[файл] report.txt"
        ident, attach = history.add_file(self.uin, "private/report.txt", data, text=body)
        self.storage.queue(self.uin, body, 10, forced=True, message_id=ident, attach=attach)
        history.add_file(self.uin, "next.txt", b"two")
        quote = history.quote_content(ident)
        self.assertEqual(quote.text, body)
        media, = quote.media
        self.assertEqual((media.kind, media.name, media.size), ("file", "report.txt", len(data)))
        with self.assertRaises(QuoteError):
            await quote.download(self.root, len(data) - 1)
        result, = await quote.download(self.root, len(data))
        self.assertEqual((result[2], Path(result[1]).read_bytes()), ("report.txt", data))
        self.storage.drop_pending(self.storage.peek_pending()[0][0])
        history.add(self.uin, "Последний", False)
        self.assertIsNone(history.file(ident, 100))
        self.assertIsNone(history.quote_content(ident))
        with self.assertRaises(QuoteError):
            await media.save(str(self.root / "deleted"), len(data))


if __name__ == "__main__":
    unittest.main()
