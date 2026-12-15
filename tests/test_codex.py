"""Codex CLI JSONL, sessions, process cleanup and independent bot contacts."""
from __future__ import annotations

import asyncio
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from bridge.assistant import ASSISTANT_PEER, Assistant, AssistantError
from bridge.bridge import Bridge
from bridge.codex import CODEX_PEER, CodexAssistant
from bridge.config import Config
from bridge.oscar import const as C
from PIL import Image


def result(text="Ответ", session="session-one", error=False):
    return {"result": text, "session_id": session, "is_error": error}


async def run_adapter():
    calls = []
    replies = [result(), result("Два"), None, result("Заново", "session-two"),
               result("Нет входа", error=True), result("После сброса", "session-three")]

    async def fake(argv, text):
        calls.append((argv, text))
        return replies.pop(0)

    bot = CodexAssistant(model="chosen-model", effort="low", args="--profile phone", run=fake)
    assert await bot.ask("Привет") == "Ответ"
    argv, question = calls[-1]
    assert question == "Привет" and argv[-1] == "-" and "Привет" not in argv
    assert argv[argv.index("--sandbox") + 1] == "read-only"
    assert argv[argv.index("--ask-for-approval") + 1] == "never"
    assert 'web_search="live"' in argv and 'model_reasoning_effort="low"' in argv
    assert argv[argv.index("--model") + 1] == "chosen-model" and "--profile" in argv
    assert "--json" in argv and "--skip-git-repo-check" in argv
    assert "resume" not in argv and bot.session_id == "session-one"
    assert await bot.ask("Два") == "Два" and "session-one" in calls[-1][0]
    assert await bot.ask("Три") == "Заново"
    assert "resume" in calls[-2][0] and "resume" not in calls[-1][0]
    try:
        await bot.ask("Четыре")
    except AssistantError as exc:
        assert str(exc) == "Нет входа" and bot.session_id == "session-two"
    else:
        raise AssertionError("Codex failure was hidden")
    bot.reset()
    assert await bot.ask("Пять") == "После сброса" and "resume" not in calls[-1][0]
    bot.session_hours = 1
    bot.last_asked = time.time() - 7200
    replies.append(result("Срок"))
    assert await bot.ask("Шесть") == "Срок" and "resume" not in calls[-1][0]
    assert 'web_search="disabled"' in CodexAssistant(search=False).argv(None)
    with tempfile.TemporaryDirectory() as work:
        isolated = CodexAssistant(workdir=work, sandbox="podman")
        assert "/work/out" in isolated.system and work not in isolated.system
        assert 'mcp_servers.browser.command="playwright-mcp"' in isolated.argv(None)
        with patch("bridge.codex_podman.shutil.which", return_value=None), \
                patch.object(isolated, "_communicate", side_effect=AssertionError("started host CLI")):
            try:
                await isolated.ask("проверка")
            except AssistantError as error:
                assert "rootless Podman" in str(error)
            else:
                raise AssertionError("missing container backend was ignored")
    try:
        CodexAssistant(sandbox="invalid")
    except ValueError:
        pass
    else:
        raise AssertionError("invalid sandbox accepted")

    stream = [
        {"type": "thread.started", "thread_id": "thread-id"},
        {"type": "item.completed", "item": {"type": "reasoning", "text": "secret reasoning"}},
        {"type": "item.completed", "item": {"type": "agent_message", "text": "progress"}},
        {"type": "item.completed", "item": {"type": "command_execution", "aggregated_output": "secret command"}},
        {"type": "error", "message": "retrying transport"},
        {"type": "item.completed", "item": {"type": "agent_message", "text": "Final answer"}},
        {"type": "turn.completed"},
    ]
    out = "noise\n[]\n" + "\n".join(json.dumps(row) for row in stream)
    assert bot._parse(out.encode()) == result("Final answer", "thread-id")
    assert bot._parse(b'{"type":"item.completed","item":{"type":"agent_message","text":"partial"}}') is None
    failed = bot._parse(b'{"type":"turn.failed","error":{"message":"denied"}}')
    assert failed["is_error"] and failed["result"] == "denied"

    entered, release = asyncio.Event(), asyncio.Event()
    async def blocked(argv, text):
        entered.set()
        await release.wait()
        return result("Старый ответ", "old-session")
    bot = CodexAssistant(run=blocked)
    task = asyncio.create_task(bot.ask("старый вопрос"))
    await entered.wait()
    bot.reset()
    release.set()
    assert await task == "Старый ответ" and bot.session_id is None, "!reset lost to in-flight answer"
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []
    async def ordered(argv, text):
        calls.append((argv,text))
        if text == "one":
            entered.set()
            await release.wait()
        return result(text,"ordered-session")
    bot = CodexAssistant(run=ordered)
    first = asyncio.create_task(bot.ask("one"))
    await entered.wait()
    second = asyncio.create_task(bot.ask("two"))
    await asyncio.sleep(0.01)
    assert len(calls) == 1, "parallel questions must not fork the conversation"
    release.set()
    assert await asyncio.gather(first,second) == ["one","two"]
    assert "ordered-session" in calls[1][0], "second question must resume the first"
    print("  adapter: args, JSONL, resume, reset, expiry, errors and in-flight reset OK")


FAKE = '''#!/usr/bin/env python3
import json,os,subprocess,sys,time
from pathlib import Path
text=sys.stdin.read()
with open('calls.jsonl','a') as log:log.write(json.dumps({'argv':sys.argv,'text':text})+'\\n')
if text=='missing' and 'resume' in sys.argv:
    print('No session found',file=sys.stderr);sys.exit(1)
if text=='fail':
    print(json.dumps({'type':'turn.failed','error':{'message':'Not logged in'}}));sys.exit(1)
if text=='slow':
    child=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)'])
    Path('pids').write_text(str(os.getpid())+' '+str(child.pid))
    time.sleep(60)
print(json.dumps({'type':'thread.started','thread_id':'spawn-session'}))
print(json.dumps({'type':'item.completed','item':{'type':'agent_message','text':'Ответ: '+text}}))
print(json.dumps({'type':'turn.completed'}))
'''


def running(pid):
    try:
        return Path(f"/proc/{pid}/stat").read_text().split()[2] != "Z"
    except FileNotFoundError:
        return False


async def run_process(directory):
    command = directory / "fake-codex"
    command.write_text(FAKE)
    command.chmod(0o755)
    bot = CodexAssistant(str(command), str(directory), timeout=2)
    assert await bot.ask("Привет") == "Ответ: Привет"
    assert await bot.ask("missing") == "Ответ: missing"
    assert bot.session_id == "spawn-session"
    try:
        await bot.ask("fail")
    except AssistantError as exc:
        assert "Not logged in" in str(exc)
    else:
        raise AssertionError("failed CLI did not report error")
    calls = [json.loads(row) for row in (directory / "calls.jsonl").read_text().splitlines()]
    assert sum(row["text"] == "missing" for row in calls) == 2
    assert sum(row["text"] == "fail" for row in calls) == 1, "auth errors must not repeat a task"
    bot.timeout = 0.3
    try:
        await bot.ask("slow")
    except AssistantError as exc:
        assert "не ответил" in str(exc)
    else:
        raise AssertionError("CLI timeout missing")
    pids = [int(pid) for pid in (directory / "pids").read_text().split()]
    await asyncio.sleep(0.05)
    assert not any(running(pid) for pid in pids), "timeout left CLI or child running"
    (directory / "pids").unlink()
    bot.timeout = 10
    task = asyncio.create_task(bot.ask("slow"))
    for _ in range(100):
        if (directory / "pids").exists(): break
        await asyncio.sleep(0.01)
    assert (directory / "pids").exists()
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    pids = [int(pid) for pid in (directory / "pids").read_text().split()]
    await asyncio.sleep(0.05)
    assert not any(running(pid) for pid in pids), "cancellation left CLI or child running"
    print("  process: stdin, JSONL, missing session, auth error, timeout and process group cancellation OK")


async def run_bridge(directory):
    cfg = Config(tg_api_id=1, tg_api_hash="x", db=":memory:", photos_enabled=False,
                 tg_session=str(directory / "test.session"),
                 avatars=False, assistant_enabled=True, codex_enabled=True,
                 assistant_workdir=str(directory / "claude"), codex_workdir=str(directory / "codex"),
                 roster_limit=1)
    bridge = Bridge(cfg)
    assert Path(cfg.codex_workdir).is_dir()
    async def dialogs(): return []
    async def forbidden(*args, **kwargs): raise AssertionError("bot request reached Telegram")
    bridge.telegram.dialogs = dialogs
    bridge.telegram.send = bridge.telegram.set_typing = bridge.telegram.set_muted = forbidden
    sent, typing, questions = [], [], []
    async def deliver(uin, text, **kwargs): sent.append((uin, text, kwargs)); return True
    async def notify(uin, active): typing.append((uin, active))
    bridge.oscar.deliver, bridge.oscar.notify_typing = deliver, notify
    async def codex_run(argv, text): questions.append(("codex", text)); return result("Ответ Codex", "cx")
    async def claude_run(argv, text): questions.append(("claude", text)); return {"type":"result","result":"Ответ Claude","session_id":"cl"}
    bridge.codex = CodexAssistant(workdir=cfg.codex_workdir, run=codex_run)
    bridge.assistant = Assistant(workdir=cfg.assistant_workdir, run=claude_run)
    await bridge.refresh_roster()
    cx, cl = (bridge.storage.contact_by_peer(peer) for peer in (CODEX_PEER, ASSISTANT_PEER))
    assert cx and cl and cx.uin != cl.uin and cx.title == "Codex" and cx.kind == "bot"
    assert {cx.uin,cl.uin} <= {c.uin for c in bridge.roster()}, "roster_limit displaced a bot"
    assert bridge.status_of(cx.uin) == C.STATUS_ONLINE
    assert bridge.group_paths(bridge.roster())[cx.uin] == "Боты"
    assert await bridge.on_phone_message(cx.uin, "вопрос Codex") == -1
    assert await bridge.on_phone_message(cl.uin, "вопрос Claude") == -1
    await asyncio.gather(*list(bridge._background))
    assert questions == [("codex","вопрос Codex"),("claude","вопрос Claude")]
    assert [(uin,text) for uin,text,_ in sent] == [(cx.uin,"Ответ Codex"),(cl.uin,"Ответ Claude")], sent
    assert typing == [(cx.uin,True),(cx.uin,False),(cl.uin,True),(cl.uin,False)]
    assert bridge.codex.session_id == "cx" and bridge.assistant.session_id == "cl"
    await bridge.on_phone_message(cx.uin,"!reset")
    await asyncio.gather(*list(bridge._background))
    assert bridge.codex.session_id is None and bridge.assistant.session_id == "cl"
    await bridge.on_phone_message(cx.uin,"!help")
    await asyncio.gather(*list(bridge._background))
    assert "Codex CLI" in sent[-1][1] and "!reset" in sent[-1][1]
    assert (await bridge.chat_info(cx.uin))["network"] == "Codex CLI"
    await bridge.on_phone_typing(cx.uin,True)
    await bridge.on_phone_privacy(cx.uin,True)
    await bridge.on_phone_remove(cx.uin,False)
    assert "Codex" in sent[-1][1] and not bridge.storage.contact_by_peer(CODEX_PEER).gone
    rows, _ = await bridge.fetch_history(cx.uin, 1)
    assert rows and rows[0][4] == sent[-1][2]["message_id"] and not rows[0][2]
    await bridge.refresh_roster()
    assert not bridge.storage.contact_by_peer(CODEX_PEER).gone
    # A real image-generating turn records its stable photo descriptor.
    for bot, contact, color in ((bridge.codex, cx, "red"), (bridge.assistant, cl, "blue")):
        async def image_run(argv, text):
            path = Path(bot.outdir) / (color + ".png")
            Image.new("RGB", (5, 5), color).save(path, format="PNG")
            return result("Фото", "cx") if bot is bridge.codex else {"type":"result","result":"Фото","session_id":"cl"}
        bot._run = image_run
        await bridge.ask_assistant(contact, "нарисуй")
        desc = sent[-1][2]["attach"]
        if bot is bridge.codex:
            assert desc == "photo:" + str(sent[-1][2]["message_id"])
            one = await bridge.fetch_attachment(cx.uin, desc)
        else:
            assert desc == "photo:1"
            two = await bridge.fetch_attachment(cl.uin, desc)
    assert one and two and one != two
    bridge.codex = None
    await bridge.on_phone_message(cx.uin,"выключен")
    await asyncio.gather(*list(bridge._background))
    assert "Codex выключен" in sent[-1][1]
    await bridge.refresh_roster()
    assert bridge.storage.contact_by_peer(CODEX_PEER).gone and not bridge.storage.contact_by_peer(ASSISTANT_PEER).gone
    # Остановка моста дожидается отмены задачи и убивает дерево Codex.
    bridge.codex = CodexAssistant(str(directory / "fake-codex"), cfg.codex_workdir, timeout=10)
    await bridge.on_phone_message(cx.uin,"slow")
    pids_file = Path(cfg.codex_workdir) / "pids"
    for _ in range(100):
        if pids_file.exists(): break
        await asyncio.sleep(0.01)
    assert pids_file.exists()
    async def stop(): bridge.telegram.client.session.close()
    bridge.telegram.stop = stop
    await bridge.close()
    pids = [int(pid) for pid in pids_file.read_text().split()]
    await asyncio.sleep(0.05)
    assert not any(running(pid) for pid in pids) and not bridge._background
    assert typing[-1] == (cx.uin,False), "shutdown must clear typing"
    print("  bridge: separate contacts/sessions/images, typing, commands, roster, disabled bot and no Telegram routing OK")


async def run_generated(directory):
    thread = "0199a213-81c0-7800-8aa1-bbab2a035a53"
    generated = directory / "home" / ".codex" / "generated_images" / thread
    generated.mkdir(parents=True)

    async def model(argv, text):
        if text in ("original", "edited"):
            Image.new("RGB", (3, 3), "red").save(generated / (text + ".png"))
        if text == "edited":
            Image.new("RGB", (2, 2), "green").save(directory / "out" / "final.png")
        return result("" if text == "original" else "Ответ", thread)

    bot = CodexAssistant(workdir=str(directory), sandbox="podman", run=model)
    assert await bot.ask("original") == "Готово."
    [(number, name)] = bot.take_images()
    assert name == "original.png" and bot.photo_bytes(number) == (generated / name).read_bytes()
    await bot.ask("text")
    assert not bot.take_images(), "a later answer repeated the previous generation"
    await bot.ask("edited")
    assert [name for _, name in bot.take_images()] == ["final.png"]
    print("  generated images: native result, later text and edited copy OK")


async def run_files(directory):
    folder = directory / "out" / "files"
    folder.mkdir(parents=True)
    (folder / "older.txt").write_text("unchanged")
    private = directory.parent / "private.bin"
    private.write_bytes(b"private")
    title = "Отчёт за декабрь.pdf"
    payload = b"\x00\xffpdf"

    async def model(argv, text):
        if text == "send":
            (folder / title).write_bytes(payload)
            (folder.parent / "unrequested.txt").write_text("temporary")
            (folder / "subfolder").mkdir()
            (folder / "subfolder" / "nested.txt").write_text("nested")
            (folder / ".tmp").write_text("temporary")
            (folder / "link").symlink_to(private)
            os.link(private, folder / "hardlink")
            os.mkfifo(folder / "pipe")
        if text == "retry":
            (folder / title).touch()
        if text == "many":
            for i in range(12):
                (folder / f"{i}.bin").write_bytes(b"x")
            (folder / ("я" * 100 + ".txt")).write_bytes(b"x")
            (folder / "line\nbreak.txt").write_bytes(b"x")
        if text == "nothing":
            return result("Ответ")
        if text == "failed":
            (folder / "incomplete.bin").write_bytes(b"x")
            return result("Ошибка", error=True)
        return result("")

    bot = CodexAssistant(workdir=str(directory), sandbox="podman", run=model)
    assert "/work/out/files" in bot.system and str(directory) not in bot.system
    assert await bot.ask("send") == "Готово."
    [source] = bot.take_files()
    assert source.name == title and source.size == len(payload)
    assert bot.file_bytes(source, maximum=len(payload)) == payload and not bot.take_images()
    assert bot.file_bytes(source, maximum=len(payload) - 1) is None
    assert not bot.take_files()
    (folder / title).write_bytes(b"x" * len(payload))
    assert bot.file_bytes(source, maximum=len(payload)) is None
    assert await bot.ask("nothing") == "Ответ" and not bot.take_files()
    await bot.ask("retry")
    [updated] = bot.take_files()
    (folder / title).unlink()
    (folder / title).symlink_to(private)
    assert bot.file_bytes(updated, maximum=1024) is None
    answer = await bot.ask("many")
    assert "Осталось: 2" in answer and "неподходящим именем: 2" in answer
    files = bot.take_files()
    assert len(files) == 10 and all(bot.file_bytes(file, maximum=1) == b"x" for file in files)
    try:
        await bot.ask("failed")
    except AssistantError:
        pass
    else:
        raise AssertionError("failed turn succeeded")
    assert not bot.take_files()
    assert await bot.ask("nothing") == "Ответ" and not bot.take_files()

    (directory / "out").rename(directory / "old")
    (directory / "out").symlink_to(directory / "old", target_is_directory=True)
    assert bot.file_bytes(files[0], maximum=1) is None
    assert "недоступен" in await bot.ask("nothing") and not bot.take_files()
    read_only = CodexAssistant(workdir=str(directory), sandbox="read-only", run=model)
    assert "/out/files" not in read_only.system
    assert await read_only.ask("nothing") == "Ответ" and not read_only.take_files()
    assert read_only.file_bytes(files[0], maximum=1) is None
    print("  files: explicit handoff, exact bytes, freshness, count and size limits, isolated paths OK")


async def main():
    with tempfile.TemporaryDirectory(prefix="icq-codex-") as temp:
        directory = Path(temp)
        config = directory / "config.toml"
        config.write_text('[oscar]\nuin="100500"\n[telegram]\napi_id=1\napi_hash="x"\n[codex]\nenabled=true\nworkdir="cx"\nsandbox="workspace-write"\nsearch=false\nmodel="chosen-model"\n')
        cfg = Config.load(str(config))
        assert cfg.codex_workdir == str(directory / "cx") and cfg.codex_enabled
        assert cfg.codex_sandbox == "workspace-write" and not cfg.codex_search and cfg.codex_model == "chosen-model"
        assert not cfg.assistant_enabled and not Config().codex_enabled
        await run_adapter()
        await run_generated(directory / "imagegen")
        await run_files(directory / "documents")
        await run_process(directory)
        await run_bridge(directory)
    if len(sys.argv)>1:
        cli = CodexAssistant(sys.argv[1])
        for session in (None,"0199a213-81c0-7800-8aa1-bbab2a035a53"):
            check = subprocess.run(cli.argv(session)+["--help"],capture_output=True,text=True)
            assert check.returncode == 0, check.stderr
        print("  real CLI: new/resume flags accepted (no model request)")
    print("CODEX BOT VERIFIED")


if __name__ == "__main__":
    asyncio.run(main())
