"""A partial FLAP/TMME write poisons only that connection, never the next packet."""
import asyncio
import os
from pathlib import Path
import tempfile

from test_network import Phone, compile_driver, Config, Storage, OscarServer, C


async def scenario(binary, folder, encrypted, upload, automatic=False):
    cfg = Config()
    cfg.oscar_host = cfg.bos_host = '127.0.0.1'
    cfg.oscar_port = 0
    cfg.oscar_uin, cfg.oscar_password, cfg.oscar_psk = '12345', 'test', '1234'
    store = Storage(':memory:')
    who = store.uin_for_peer(400, kind='user', title='IO test', group_name='Telegram')
    sent = []

    async def outgoing(*args):
        sent.append(args)
        return 1

    async def receive_file(*args):
        sent.append(args)
        return True

    async def info(_):
        return {'title': 'IO test', 'network': 'Telegram'}

    server = OscarServer(cfg, store, outgoing, store.contacts, lambda uin: C.STATUS_ONLINE,
                         on_file=receive_file, chat_info=info)
    await server.start()
    port = server._server.sockets[0].getsockname()[1]
    cfg.oscar_port = cfg.bos_port = port
    env = dict(os.environ, TMM_TEST_DISABLE_KEEPALIVE='1')
    if automatic:
        env['TMM_TEST_RECONNECT'] = '1'
    process = await asyncio.create_subprocess_exec(
        str(binary), str(port), str(int(encrypted)), '1', str(folder),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env)
    phone = Phone(process)

    async def line(value):
        process.stdin.write((value + '\n').encode())
        await process.stdin.drain()

    try:
        await phone.wait(lambda e: e.get('type') == 0 and e.get('state') == 2)
        # Online is posted before the server's offline-end response is consumed;
        # consuming it sends an automatic meta ACK. A real request/response is
        # a FIFO barrier for that startup traffic. Keepalive is disabled only in
        # this test, so no timer can steal the next-write fault after the barrier.
        await phone.command(13, 77, who)
        assert (await phone.response(77, 8))['fields']['name'] == 'IO test'
        await line('arm-send-failure')
        await phone.wait(lambda e: 'fault_count' in e)
        if upload:
            source = folder / 'upload.bin'
            source.write_bytes(b'payload' * 100)
            await phone.command(20, 80, who, path=source)
        else:
            await phone.command(0, 80, who, text='Must not be delivered')
        # The first command stalls in send(). These two are accepted by the UI
        # but cannot reach the worker before the old connection fails.
        await phone.command(0, 82, who, text='Still waiting in the old queue')
        await phone.command(13, 83, who)
        await line('release-send-failure')
        await phone.wait(lambda e: 'fault_count' in e)
        failed = await phone.wait(lambda e: e.get('type') == 12 and e.get('id') == 80)
        assert failed['uin'] == who and 'неизвестен' in failed['text'], failed
        for ident in (82, 83):
            aborted = await phone.wait(lambda e: e.get('type') == 12 and e.get('id') == ident)
            assert aborted['uin'] == who and 'до отправки' in aborted['text'], aborted
        await phone.wait(lambda e: e.get('type') == 0 and e.get('state') == (3 if automatic else 0))
        await line('send-fault-count')
        state = await phone.wait(lambda e: 'fault_count' in e)
        assert state['fault_prefix_bytes'] == 3, state
        assert state['fault_failures'] == 1, state
        assert state['fault_count'] == 0, 'client appended another packet after a partial write'
        assert not sent, sent
        await line('clear-send-failure')
        await phone.wait(lambda e: 'fault_count' in e)
        if not automatic:
            await line('start')
        await phone.wait(lambda e: e.get('type') == 0 and e.get('state') == 2
                         and e.get('generation') == (1 if automatic else 2))
        await phone.command(2, 81, mode=C.STATUS_AWAY)
        assert (await phone.response(81, 13))['flag']
        await phone.command(13, 84, who)
        assert (await phone.response(84, 8))['fields']['name'] == 'IO test'
        assert not sent, 'a command from the previous connection reached the new session'
        assert not any(e.get('id') in (80, 82, 83) and e.get('type') in (3, 8, 12, 13)
                       for e in phone.events), phone.events
    finally:
        if process.returncode is None:
            await line('quit')
            try:
                await asyncio.wait_for(process.wait(), 3)
            except asyncio.TimeoutError:
                process.kill()
                await process.wait()
                raise
        await server.stop()
        store.close()


async def main():
    with tempfile.TemporaryDirectory(prefix='tmm-native-write-failure-') as directory:
        folder = Path(directory)
        binary = folder / 'network-test'
        compile_driver(binary)
        for encrypted in (False, True):
            for upload in (False, True):
                await scenario(binary, folder, encrypted, upload)
            await scenario(binary, folder, encrypted, False, automatic=True)
    print('PASS partial write: plain/TMME distinguish interrupted and queued requests, '
          'manual and automatic reconnect work without replay')


if __name__ == '__main__':
    asyncio.run(main())
