"""Оригинал аудио через мини-сервер: доступ, формат, повторный GET и срок ссылки."""
import asyncio
from pathlib import Path
import re
import sys
import tempfile
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bridge.audio import AudioStore
from bridge.photos import PhotoStore
from bridge.webserver import PhotoServer
from tests.test_videos import request


async def run():
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        calls = []
        songs = {"audio:21": ("../Мелодия\r\n.mp3", b"ID3" + b"a" * 80000),
                 "audio:22": ("second.opus", b"OggS" + b"b" * 120000)}

        async def fetch(uin, attach):
            calls.append((uin, attach))
            await asyncio.sleep(0)
            return songs.get(attach)

        store = AudioStore(root / "tracks", fetch, keep_hours=1)
        store.cleanup()
        assert not (root / "tracks").exists()
        one = store.register(14, "audio:21")
        two = store.register(14, "audio:22")
        assert one != two and store.register(14, "audio:21") == one
        assert not store.register(14, "file:21") and not calls
        server = PhotoServer(PhotoStore(str(root / "photos")), "127.0.0.1", 0,
                             password="test", audio=store)
        await server.start()
        port = server._server.sockets[0].getsockname()[1]
        prefix = "/s/" + server.session_token()
        other = AudioStore(root / "tracks", fetch)
        try:
            assert (await request(port, one))[0] == 401
            assert (await request(port, prefix + "/a/AAAAAAAAAAAAAAAA"))[0] == 404
            assert (await request(port, prefix + one + "/../file.mp3"))[0] == 404
            assert (await request(port, prefix + one, "POST"))[0] == 404 and not calls
            code, header, body = await request(port, prefix + one, "HEAD")
            assert code == 302 and not body and len(calls) == 1
            direct = re.search(r"\r\nLocation: ([^\r]+)", header)[1]
            assert direct == prefix + one + "/audio.mp3"
            assert (await request(port, direct[len(prefix):]))[0] == 401
            code, header, body = await request(port, direct, "HEAD")
            assert code == 200 and not body and "Content-Length: 80003" in header
            assert "Content-Type: audio/mpeg" in header and 'filename="audio.mp3"' in header
            assert "filename*=UTF-8''%D0" in header
            assert (await request(port, direct.replace(".mp3", ".ogg")))[0] == 404

            assert other.register(14, "audio:21") == one
            await other.resolve(two)
            await other.stop()
            code, header, body = await request(port, direct, headers="Range: bytes=0-3\r\n")
            assert code == 206 and body == b"ID3a" and "Content-Range: bytes 0-3/80003" in header
            assert calls.count((14, "audio:21")) == 1
            # Readers that overlap a cache replacement must see their own track.
            both = await asyncio.gather(request(port, direct),
                                        request(port, prefix + two + "/audio.opus"))
            assert both[0][2] == songs["audio:21"][1] and both[1][2] == songs["audio:22"][1]
            assert "Content-Type: audio/ogg" in both[1][1]
            assert (await request(port, prefix + one + "/audio.mp3"))[2] == songs["audio:21"][1]
        finally:
            await other.stop()
            await server.stop()

        # Ссылки из чата действуют после перезапуска, затем истекают.
        restored = AudioStore(root / "tracks", fetch, keep_hours=1, max_source_bytes=100)
        try:
            assert restored.register(14, "audio:21") == one
            assert await restored.resolve(one + "/audio.mp3") is None  # исходник превышает лимит
            with patch("bridge.audio.time.time", return_value=10**12):
                assert await restored.resolve(one) is None
        finally:
            await restored.stop()
    print("PASS: полный оригинал аудио, HTTP auth/HEAD/range, MIME и имя, изоляция и TTL")


if __name__ == "__main__":
    asyncio.run(run())
