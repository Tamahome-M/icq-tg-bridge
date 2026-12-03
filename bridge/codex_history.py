"""The Codex contact has no upstream messenger IDs. Keep its quote sources with the bridge."""

import datetime as dt
from pathlib import Path
import time

from .history import HistoryItem
from .quotes import QuoteContent, QuoteError, QuoteMedia, check_size

# Old Codex photo tokens contained a per-process counter starting at one.
FIRST_ID = 1 << 32


class CodexHistory:
    def __init__(self, storage, keep):
        self.storage = storage
        self.db = storage.conn
        self.keep = max(1, keep)
        self.db.execute("""CREATE TABLE IF NOT EXISTS codex_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT, parent INTEGER NOT NULL, ts INTEGER NOT NULL,
            mine INTEGER NOT NULL, text TEXT NOT NULL, name TEXT NOT NULL, photo BLOB)""")
        self.db.execute("CREATE INDEX IF NOT EXISTS codex_history_parent ON codex_history(parent, id)")

    def adopt_pending_text(self, uin):
        # Delivered legacy answers had no ID. Text still in the queue can be recovered.
        rows = self.db.execute("SELECT id,text,ts FROM pending WHERE uin=? AND message_id='' AND attach='' "
                               "AND forced=1 ORDER BY id", (uin,)).fetchall()
        with self.storage._message_transaction():
            for row in rows:
                ref, _ = self.add(uin, row["text"], False, stamp=row["ts"])
                self.db.execute("UPDATE pending SET message_id=? WHERE id=?", (str(ref), row["id"]))

    def add(self, uin, text, mine, pictures=(), *, stamp=None):
        if stamp is None:
            stamp = int(time.time())
        with self.storage._message_transaction():
            def insert(parent, body, name, data):
                return self.db.execute("INSERT INTO codex_history(parent,ts,mine,text,name,photo) "
                                       "VALUES(?,?,?,?,?,?)", (parent, stamp, mine, body, name, data)).lastrowid
            photos = iter(pictures)
            name, data = next(photos, ("", None))
            root = insert(0, text, name, data)
            ids = [FIRST_ID + root] if data is not None else []
            for name, data in photos:
                ids.append(FIRST_ID + insert(root, "", name, data))
            old = self.db.execute(
                "SELECT id FROM codex_history WHERE parent=0 AND id NOT IN "
                "(SELECT id FROM codex_history WHERE parent=0 ORDER BY id DESC LIMIT ?) "
                "AND NOT EXISTS (SELECT 1 FROM pending WHERE uin=? AND message_id=CAST(?+codex_history.id AS TEXT))",
                (self.keep, uin, FIRST_ID)).fetchall()
            for row in old:
                self.db.execute("DELETE FROM codex_history WHERE id=? OR parent=?", (row["id"], row["id"]))
        return FIRST_ID + root, self._attachment(ids)

    @staticmethod
    def _attachment(ids):
        if len(ids) > 1:
            return "album:" + ",".join(map(str, ids))
        return "photo:" + str(ids[0]) if ids else ""

    def _pictures(self, row_id):
        return self.db.execute("SELECT id,name,length(photo) AS size FROM codex_history "
                               "WHERE (id=? OR parent=?) AND photo IS NOT NULL ORDER BY id",
                               (row_id, row_id)).fetchall()

    def history(self, count, group_photos=True):
        # Older phones count each photo as a separate row when paging.
        where = "WHERE parent=0" if group_photos else ""
        rows = self.db.execute(f"SELECT id,ts,mine,text,photo IS NOT NULL AS picture FROM codex_history {where} "
                               "ORDER BY id DESC LIMIT ?", (count,)).fetchall()
        items = []
        for row in reversed(rows):
            ident = FIRST_ID + row["id"]
            attach = ""
            if row["picture"]:
                if group_photos:
                    attach = self._attachment([FIRST_ID + p["id"] for p in self._pictures(row["id"])])
                else:
                    attach = f"photo:{ident}"
            when = dt.datetime.fromtimestamp(row["ts"], dt.timezone.utc)
            items.append(HistoryItem(when, "Я" if row["mine"] else "Codex", row["text"] or "[фото]",
                                     ident, attach=attach, outgoing=bool(row["mine"])))
        return items

    def photo(self, ident):
        if not FIRST_ID < ident <= 2**63 - 1:
            return None
        row = self.db.execute("SELECT photo FROM codex_history WHERE id=?", (ident - FIRST_ID,)).fetchone()
        return row["photo"] if row else None

    def quote_content(self, ident):
        if not FIRST_ID < ident <= 2**63 - 1:
            return None
        row_id = ident - FIRST_ID
        row = self.db.execute("SELECT text FROM codex_history WHERE id=?", (row_id,)).fetchone()
        if row is None:
            return None
        media = []
        for p in self._pictures(row_id):
            async def save(path, maximum, photo_id=p["id"], size=p["size"]):
                check_size(size, maximum)
                data = self.photo(FIRST_ID + photo_id)
                if data is None:
                    raise QuoteError("Фотография Codex больше не хранится на мосту.")
                Path(path).write_bytes(data)
            media.append(QuoteMedia("photo", p["name"], p["size"], save))
        return QuoteContent(row["text"], media)
