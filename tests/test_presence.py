"""Initial presence batching, version fallback, bounded frames and cancellation."""
import asyncio
from pathlib import Path
import sys
from types import SimpleNamespace as NS
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from bridge.config import Config
from bridge.db import Storage
from bridge.profiles import Device
from bridge.oscar import blocks, const as C
from bridge.oscar.proto import Reader
from bridge.oscar.server import OscarServer, Session, BUDDY_BATCH_BYTES, BUDDY_BURST
from tests.test_session_cleanup import BrokenWriter


def statuses():
    return {1000001 + i: C.STATUS_OFFLINE if i % 10 == 0 else C.STATUS_AWAY if i % 3 == 0 else C.STATUS_ONLINE
            for i in range(97)}


async def java_login(storage):
    first = 1000001
    statuses = {first + i: C.STATUS_AWAY if i % 3 else C.STATUS_OFFLINE for i in range(321)}
    icons = {uin: b"x" * 16 for uin in statuses if uin % 2 == 0}
    contacts = [NS(uin=uin) for uin in statuses]
    server = OscarServer(Config(avatars=True), storage, None, lambda: contacts,
                         status_of=statuses.get, icon_hash=icons.get)
    session = Session(server, None, BrokenWriter(None))
    session.signon_time = 1700000000
    frames, pauses = [], []

    async def capture(family, command, body, **kw):
        assert (family, command) == (C.BUDDY, C.BUDDY_ARRIVED)
        assert len(body) <= BUDDY_BATCH_BYTES
        frames.append(body)
        return True

    async def pause(delay):
        pauses.append(delay)

    session.send_snac = capture
    for version, platform, compact, delay in (
        ((1, 25), "j2me", False, .2), ((1, 26), "j2me", True, .2),
        ((1, 34), "j2me", True, .2), ((1, 35), "j2me", True, .05),
        ((1, 33), "Motorola V8 native Linux", False, .2),
    ):
        session.tmm_version = version
        session.device = Device(platform)
        frames.clear()
        pauses.clear()
        with patch("bridge.oscar.server.asyncio.sleep", pause):
            await session.announce_buddies()
        assert len(frames) == 17 and pauses == [delay] * 16
        # FLAP header = 6 bytes, SNAC header = 10. Neither includes TCP or TMME.
        assert sum(len(frame) + 16 for frame in frames) == (24656 if compact else 34286)
        seen = []
        for body in frames:
            start = len(seen)
            r = Reader(body)
            while r.left:
                uin = int(r.pstr8())
                seen.append(uin)
                assert r.u16() == 0
                fields = r.tlvs(r.u16())
                status = C.STATUS_WIRE_OFFLINE if statuses[uin] == C.STATUS_OFFLINE else statuses[uin]
                assert int.from_bytes(fields.get(C.UI_TLV_STATUS), "big") == status
                assert fields.get(C.UI_TLV_SIGNON_TIME) == fields.get(C.UI_TLV_MEMBER_SINCE) == session.signon_time.to_bytes(4, "big")
                assert fields.get(C.UI_TLV_ONLINE_TIME) == bytes(4)
                assert fields.has(C.UI_TLV_CLASS) == fields.has(C.UI_TLV_EXTERNAL_IP) == (not compact)
                assert fields.get(C.UI_TLV_CAPABILITIES) == (blocks.CAP_TYPING if compact else blocks.CONTACT_CAPABILITIES)
                assert fields.get(C.UI_TLV_BART) == (b"\0\1\1\20" + icons[uin] if uin in icons else None)
            assert len(seen) - start <= BUDDY_BURST
        assert seen == list(statuses)
    print("PASS: 321 contacts with 160 icons use 34286 -> 24656 wire bytes; Java 1.35 pacing 3.2 -> 0.8 s")

    # Smaller cap forces a partly built batch to hit the byte boundary first.
    # A live status/hash change must survive both this flush and the pacing sleep.
    session.tmm_version = (1, 35)
    session.device = Device("j2me")
    target = first + 1
    async def change(delay):
        if len(frames) == 1:
            statuses[target] = C.STATUS_DND
            icons[target] = b"y" * 16
            await session.notify_status(target, statuses[target])
    contacts[:] = contacts[:2]
    frames.clear()
    with patch("bridge.oscar.server.BUDDY_BATCH_BYTES", 100), patch("bridge.oscar.server.asyncio.sleep", change):
        await session.announce_buddies()
    assert len(frames) == 3
    for frame in frames[1:]:  # First the live update, then the initial roster record.
        r = Reader(frame)
        assert int(r.pstr8()) == target
        r.u16()
        fields = r.tlvs(r.u16())
        assert int.from_bytes(fields.get(C.UI_TLV_STATUS), "big") == C.STATUS_DND
        assert fields.get(C.UI_TLV_BART)[4:] == b"y" * 16
        assert r.left == 0
    print("PASS: initial status and avatar sample current values after a paced or byte-limited flush")


async def run():
    storage = Storage(":memory:")
    state = statuses()
    contacts = [NS(uin=uin) for uin in state]
    icon = lambda uin: bytes([uin % 251 + 1]) * 16 if uin % 2 else None
    server = OscarServer(Config(avatars=True), storage, None, lambda: contacts,
                         status_of=state.get, icon_hash=icon)
    server.typing_prime = False
    session = Session(server, None, BrokenWriter(None))
    replies = []
    async def capture(family, subtype, body=b"", **kw):
        replies.append((family, subtype, body))
        return True
    session.send_snac = capture
    pauses = []
    async def pause(delay):
        pauses.append(delay)
    with patch("bridge.oscar.server.asyncio.sleep", pause):
        for version in (None, (0, 93), (1, 6)):
            session.tmm_version = version
            replies.clear()
            await session.announce_buddies()
            assert len(replies) == 97
            for (family, command, data), (uin, status) in zip(replies, state.items()):
                r = Reader(data)
                assert int(r.pstr8()) == uin
                r.u16()
                count = r.u16()
                if status == C.STATUS_OFFLINE and not icon(uin):
                    assert command == C.BUDDY_DEPARTED and count == 0 and r.left == 0
                else:
                    assert command == C.BUDDY_ARRIVED
                    tlvs = r.tlvs(count)
                    wire = int.from_bytes(tlvs.get(C.UI_TLV_STATUS), "big")
                    assert wire == (C.STATUS_WIRE_OFFLINE if status == C.STATUS_OFFLINE else status)
        print("PASS: classic Jimm and TeleMotoMax through 1.6 retain one presence record per packet, offline and avatar semantics")
        session.tmm_version = (1, 7)
        replies.clear(); pauses.clear()
        await session.announce_buddies()
        assert len(replies) == 5 and pauses == [0.2] * 4
        got = []
        for family, command, data in replies:
            assert (family, command) == (C.BUDDY, C.BUDDY_ARRIVED)
            assert len(data) <= BUDDY_BATCH_BYTES
            r = Reader(data); count = 0
            while r.left:
                uin = int(r.pstr8()); r.u16(); fields = r.tlvs(r.u16())
                expected = state[uin]
                wire = int.from_bytes(fields.get(C.UI_TLV_STATUS), "big")
                assert wire == (C.STATUS_WIRE_OFFLINE if expected == C.STATUS_OFFLINE else expected)
                if icon(uin):
                    assert fields.get(C.UI_TLV_BART)[4:] == icon(uin)
                got.append(uin); count += 1
            assert count <= BUDDY_BURST
        assert got == list(state)
        print("PASS: 97 initial statuses use five <=4-KiB packets, exact order/status/avatar hashes, and four pacing pauses")
        server.typing_prime = True
        replies.clear()
        await session.announce_buddies()
        assert len(replies) == 5 and not any(family == C.ICBM for family, _, _ in replies)
        assert sum(command == C.BUDDY_ARRIVED and family == C.BUDDY for family, command, _ in replies) == 5
        server.typing_prime = False
        replies.clear()
        session.closed = True
        await session.announce_buddies()
        assert not replies
        session.closed = False
        async def failed(*args, **kw):
            replies.append(args); return False
        session.send_snac = failed
        await session.announce_buddies()
        assert len(replies) == 1
        print("PASS: modern client needs no typing-prime packets; closed session and failed send stop the initial burst")
    await java_login(storage)
    storage.close()


if __name__ == "__main__":
    asyncio.run(run())
