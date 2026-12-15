"""Exercise the installed Podman image and real browser with no account or model call."""

import argparse
import asyncio
from contextlib import asynccontextmanager
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bridge.codex import CodexAssistant
from bridge.assistant import AssistantError
from bridge.codex_podman import BROWSER_ARGS, LABEL, PodmanSession


@asynccontextmanager
async def browser_client(container):
    proc = await asyncio.create_subprocess_exec(
        "podman", "exec", "-i", container, "playwright-mcp", *BROWSER_ARGS,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, limit=8 * 1024 * 1024)
    next_id = 0

    def send(message):
        proc.stdin.write((json.dumps(dict(jsonrpc="2.0", **message)) + "\n").encode())

    async def request(method, params):
        nonlocal next_id
        next_id += 1
        send({"id": next_id, "method": method, "params": params})
        await proc.stdin.drain()
        while line := await asyncio.wait_for(proc.stdout.readline(), timeout=30):
            reply = json.loads(line)
            if reply.get("id") == next_id:
                assert "error" not in reply, reply.get("error")
                return reply["result"]
        raise AssertionError("Playwright MCP closed stdout")

    async def tool(name, **arguments):
        result = await request("tools/call", {"name": name, "arguments": arguments})
        messages = "\n".join(item["text"] for item in result["content"] if item["type"] == "text")
        assert not result.get("isError"), messages
        return messages

    try:
        await request("initialize", {"protocolVersion": "2025-03-26", "capabilities": {},
                                     "clientInfo": {"name": "bridge-test", "version": "1"}})
        send({"method": "notifications/initialized"})
        tools = await request("tools/list", {})
        assert any(tool["name"] == "browser_navigate" for tool in tools["tools"]), tools
        yield tool
    finally:
        proc.stdin.close()
        try:
            await asyncio.wait_for(proc.wait(), timeout=10)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            raise AssertionError("Playwright MCP did not stop after closing stdin")


def chromium_running(cid):
    result = subprocess.run(["podman", "exec", cid, "sh", "-c",
                             'for exe in /proc/[0-9]*/exe; do '
                             '[ "$(readlink "$exe")" != /usr/lib/chromium/chromium ] || exit 0; '
                             'done; exit 1'], timeout=10)
    assert result.returncode in (0, 1), result.returncode
    return result.returncode == 0


async def check_browser_closed(cid):
    async with asyncio.timeout(8):
        while chromium_running(cid):
            await asyncio.sleep(0.1)


def check_turn_closed(session):
    leftover = subprocess.check_output(["podman", "ps", "--all", "--quiet", "--filter",
                                        f"label={LABEL}={session.key}"], text=True).strip()
    assert not leftover, "container still exists after the Codex turn"


async def check_interrupted_browser(bot, root):
    script = root / "slow-browser"
    script.write_text(
        "#!/bin/sh\nset -eu\n"
        'case "$(cat)" in cancel) turn=cancel;; timeout) turn=timeout;; *) exit 2;; esac\n'
        'exec chromium --headless --disable-dev-shm-usage --remote-debugging-port=0 '
        '--user-data-dir="/work/$turn" about:blank\n')
    script.chmod(0o700)
    bot.command = "/work/slow-browser"
    for turn in ("cancel", "timeout"):
        bot.timeout = 60 if turn == "cancel" else 12
        task = asyncio.create_task(bot.ask(turn))
        try:
            async with asyncio.timeout(25):
                while not (root / turn / "DevToolsActivePort").is_file():
                    if task.done():
                        await task
                    await asyncio.sleep(0.1)
            assert chromium_running(bot.podman.container), "test must interrupt a live browser"
            if turn == "cancel":
                task.cancel()
                result, = await asyncio.gather(task, return_exceptions=True)
                assert isinstance(result, asyncio.CancelledError), result
            else:
                result, = await asyncio.gather(task, return_exceptions=True)
                assert isinstance(result, AssistantError) and "не ответил" in str(result), result
            check_turn_closed(bot.podman)
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)


async def main():
    with tempfile.TemporaryDirectory(prefix="tmm-codex-podman-") as temp:
        parent = Path(temp)
        root = parent / "codex"
        root.mkdir()
        private = parent / "bridge-private"
        private.write_text("host fixture")
        bot = CodexAssistant(workdir=str(root), sandbox="podman")
        before = bot._image_files()
        fixture = root / "site"
        fixture.mkdir()
        (fixture / "index.html").write_text(
            '<title>Bridge test</title><button onclick="document.title=\'Clicked\';'
            "document.cookie='clicked=yes; max-age=3600'\">Test</button>")
        fixture_session = PodmanSession(str(root))
        try:
            cid = await fixture_session.prepare(["sleep", "300"])
            subprocess.run(["podman", "start", cid], check=True, stdout=subprocess.DEVNULL)
            def inside(*args):
                return subprocess.check_output(["podman", "exec", cid, *args], text=True, timeout=30)
            inside("test", "!", "-e", str(private))
            inside("test", "!", "-S", "/run/podman/podman.sock")
            inside("python3", "-c",
                   "import ssl; assert ssl.create_default_context().cert_store_stats()['x509_ca'] > 0, "
                   "'system TLS trust store is empty'")
            login = root / "login-fixture"
            login.write_text('#!/bin/sh\n[ "$1" = login ] && [ "$2" = --device-auth ] && touch /work/login-ok\n')
            login.chmod(0o700)
            assert await asyncio.to_thread(PodmanSession(str(root)).login, "/work/login-fixture") == 0
            assert (root / "login-ok").is_file()
            inside("codex", "--version")
            assert re.search(r"^image_generation\s+\S+\s+true$", inside("codex", "features", "list"), re.M)
            cli = bot.argv(None)
            inside(*cli[:-1], "--help")
            servers = json.loads(inside(*cli[:cli.index("exec")], "mcp", "list", "--json"))
            assert any(s["name"] == "browser" and s["enabled"]
                       and s["transport"]["command"] == "playwright-mcp" for s in servers), servers
            subprocess.run(["podman", "exec", "-d", cid, "python3", "-m", "http.server", "18082",
                            "--bind", "127.0.0.1", "--directory", "/work/site"], check=True)
            assert not chromium_running(cid), "text-only container started Chromium"
            async with browser_client(cid) as tool:
                assert not chromium_running(cid), "MCP discovery started Chromium"
                page = await tool("browser_navigate", url="http://127.0.0.1:18082/")
                assert "Bridge test" in page, page
                assert chromium_running(cid), "first browser tool did not start Chromium"
                await tool("browser_snapshot", filename="/work/page.yml")
                snapshot = inside("cat", "/work/page.yml")
                button = re.search(r'button "Test".*?\[ref=([^\]]+)', snapshot)
                assert button, snapshot
                await tool("browser_click", element="Test", target=button[1])
            await check_browser_closed(cid)
            async with browser_client(cid) as tool:
                assert not chromium_running(cid), "new MCP client started Chromium before a tool call"
                tabs = await tool("browser_tabs", action="list")
                assert "Clicked" not in tabs, tabs
                await tool("browser_navigate", url="http://127.0.0.1:18082/")
                answer = await tool("browser_evaluate", function="() => document.cookie")
                assert "clicked=yes" in answer, answer
                await tool("browser_take_screenshot", type="png", filename="/work/out/screen.png")
            await check_browser_closed(cid)
            bot._collect_images(before)
            [(screen, name)] = bot.take_images()
            assert name == "screen.png" and bot.photo_bytes(screen).startswith(b"\x89PNG\r\n\x1a\n")
            await fixture_session.close()

            # Check the exact image payload from the installed CLI in a new and a resumed conversation.
            shutil.copyfile(Path(__file__).with_name("codex_image_endpoint.py"), root / "codex_image_endpoint.py")
            endpoint = root / "codex-fixture"
            endpoint.write_text(
                "#!/usr/bin/python3\n"
                "from codex_image_endpoint import Colors, Image, HTTPServer\n"
                "import subprocess, threading, sys\n"
                "for color in ('red', 'blue'):\n"
                "    Image.new('RGB', (32, 32), color).save('/work/' + color + '.png')\n"
                "with HTTPServer(('127.0.0.1', 18083), Colors) as server:\n"
                "    threading.Thread(target=server.serve_forever, daemon=True).start()\n"
                "    sys.exit(subprocess.call(['codex', *sys.argv[1:]]))\n")
            endpoint.chmod(0o700)
            bot.command = "/work/codex-fixture"
            bot.model = "gpt-5.5"
            bot.args = ["-c", 'model_provider="fixture"', "-c", 'model_providers.fixture.name="fixture"',
                        "-c", 'model_providers.fixture.base_url="http://127.0.0.1:18083/v1"',
                        "-c", 'model_providers.fixture.wire_api="responses"']
            # An unavailable profile must only affect actual browser requests.
            lock = root / "browser" / "SingletonLock"
            lock.symlink_to("different-host-999999")
            answer = await bot.ask("Colors?", quote_images=["red.png", "blue.png"])
            assert answer == "#ff0000 #0000ff", answer
            thread = bot.session_id
            assert thread and await bot.ask("Again?", quote_images=["blue.png"]) == "#0000ff"
            assert bot.session_id == thread
            assert await bot.ask("Simple question?") == "no images"
            assert lock.readlink() == Path("different-host-999999"), "a text turn modified the browser lock"
            bot.reset()

            # Exercise the bridge's complete question → attachment path without a paid model call.
            model = root / "draw-fixture"
            model.write_text(
                "#!/usr/bin/python3\n"
                "import sys\n"
                "from PIL import Image\n"
                "assert sys.stdin.read() == 'draw'\n"
                "Image.new('RGB', (8, 8), 'red').save('/work/out/drawing.png')\n"
                "from pathlib import Path\n"
                "Path('/work/out/files/report.txt').write_bytes(b'report\\r\\n')\n"
                """print('{"type":"item.completed","item":{"type":"agent_message","text":"Drawn"}}')\n"""
                """print('{"type":"turn.completed"}')\n""")
            model.chmod(0o700)
            bot.command = "/work/draw-fixture"
            assert await bot.ask("draw") == "Drawn"
            [(number, name)] = bot.take_images()
            assert name == "drawing.png" and bot.photo_bytes(number).startswith(b"\x89PNG\r\n\x1a\n")
            document, = bot.take_files()
            assert document.name == "report.txt" and bot.file_bytes(document, maximum=1024) == b"report\r\n"
            check_turn_closed(bot.podman)
            await check_interrupted_browser(bot, root)
        finally:
            await fixture_session.close()
            await bot.podman.close()
        print("PODMAN VERIFIED: private mount, TLS roots, CLI, lazy Chromium, browser shutdown, saved cookie, "
              "screenshot, text and file responses with unavailable browser, quoted images in new and resumed turns")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="start the local rootless image and Chromium")
    if parser.parse_args().live:
        asyncio.run(main())
    else:
        print("SKIP: use --live after building localhost/telemotomax-codex:1")
