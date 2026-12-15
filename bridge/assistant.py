"""Контакт «Claude»: всё, что ему пишут с телефона, уходит в Claude Code,
ответ приходит от него же.

Это обычный контакт в списке — со статусом, «печатает» и историей на
телефоне. Отвечает не API по ключу, а сама программа `claude` в режиме
печати (`claude -p`) — то есть подписка того пользователя, под которым
запущен мост, и его же настройки, разрешения и инструменты. Разговор
живёт как обычный сеанс Claude Code: каждый следующий вопрос продолжает
предыдущий (`--resume`), пока его не забыли командой !reset.

Экран маленький, а каждая лишняя строка — время на GPRS, поэтому подсказка
просит отвечать коротко и без разметки.
"""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
import json
import logging
import os
import pwd
import shlex
import shutil
import signal
import stat
import sys
import time

log = logging.getLogger("assistant")

# Псевдо-чат для контакта: у Telegram таких номеров не бывает (каналы — это
# -100 и десять-одиннадцать цифр), а в базе он живёт рядом с настоящими.
ASSISTANT_PEER = -999_999_999_999_999

DEFAULT_SYSTEM = (
    "С тобой переписываются через ICQ-клиент на кнопочном телефоне с экраном "
    "176×220. Отвечай по-русски, коротко и по делу: обычно одно-три "
    "предложения, в списках — не больше пяти пунктов. Без Markdown, без "
    "таблиц, без заголовков и эмодзи — только простой текст. Если вопрос "
    "требует длинного ответа, дай самое важное и предложи уточнить. Если "
    "нужного инструмента нет или он не разрешён, так и скажи одной фразой."
)
# Картинки от Claude: всё, что он сохранит в этот каталог внутри workdir,
# после ответа уходит на телефон фотографиями (ужатыми под его экран).
OUT_DIR = "out"
IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp")
IMAGES_PROMPT = (
    " Чтобы прислать картинку (карту, график, снимок страницы), сохрани её файлом PNG "
    "или JPEG в каталог {outdir} — мост сам отправит её на телефон, ужав под экран; "
    "в тексте ответа имя файла не упоминай, просто скажи, что на картинке."
)
ROUTE_PROMPT = (
    " Маршрут словами и картой строит команда: {python} {route} \"откуда\" \"куда\" "
    "--out {outdir}/route.png (по умолчанию пешком; --mode bike|car, если просят иначе; "
    "«куда» может быть «метро» — ближайшее; город пиши в адресе отправления, как назвал "
    "человек: \"Симферополь, Гастелло 33\", без города считается Москва); её вывод "
    "перескажи как есть, картинка уйдёт "
    "сама. Если просят по частям или маршрут длиннее километра, добавь --parts N "
    "--parts-dir {parts}: карты частей лягут туда как part-1.png…, а в {outdir} копируй "
    "по одной — сначала первую, по просьбе «дальше» следующую, и пиши шаги только этой части."
)
SNAPSHOT_PROMPT = (
    " Снимок веб-страницы (например, маршрут на картах) делает команда: "
    "{python} {snapshot} URL файл.png — и файл тоже клади в {outdir}."
)
# Инструменты по умолчанию: только сеть. Команды и правка файлов от имени
# пользователя моста с телефона не нужны — а если нужны, это включается в
# настройках явно.
DEFAULT_TOOLS = "WebSearch,WebFetch"


class AssistantError(Exception):
    """`claude` не ответил: не нашёлся, упал, не уложился в срок."""


class Assistant:
    """Разговор с Claude Code от имени одного контакта."""

    def __init__(self, command: str = "claude", workdir: str = "", model: str = "",
                 effort: str = "low", system: str = "", tools: str = DEFAULT_TOOLS,
                 args: str = "", timeout: float = 300.0, session_hours: float = 0.0,
                 run=None):
        self.command = command
        self.workdir = workdir
        self._output_root = os.path.realpath(workdir) if workdir else ""
        self.model = model
        self.effort = effort
        self.outdir = os.path.join(workdir, OUT_DIR) if workdir else ""
        self.system = (system or DEFAULT_SYSTEM) + self._images_prompt()
        self._images: dict[int, tuple[tuple[str, ...], str]] = {}  # номер -> каталог и имя
        self._fresh: list[tuple[int, str]] = []  # что сохранил последний ответ
        self._next_image = 1
        self.tools = tools
        self.args = shlex.split(args) if args else []
        self.timeout = timeout
        self.session_hours = session_hours
        self.session_id: str | None = None
        self.last_asked = 0.0
        self._lock = asyncio.Lock()        # вопросы — по одному, как в чате
        self._run = run or self._spawn     # подмена для проверок

    @property
    def available(self) -> bool:
        return shutil.which(self.command) is not None

    def _images_prompt(self) -> str:
        if not self.outdir:
            return ""
        prompt = IMAGES_PROMPT.format(outdir=self.outdir)
        tools_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools")
        prompt += ROUTE_PROMPT.format(python=sys.executable, route=os.path.join(tools_dir, "route.py"),
                                      outdir=self.outdir,
                                      parts=os.path.join(os.path.dirname(self.outdir), "route"))
        snapshot = os.path.join(tools_dir, "snapshot.py")
        try:
            import playwright  # noqa: F401
        except ImportError:
            return prompt
        return prompt + SNAPSHOT_PROMPT.format(python=sys.executable, snapshot=snapshot,
                                               outdir=self.outdir)

    @contextmanager
    def _output_dir(self, folders, *, create=False):
        # Бот может менять каталоги. Каждый компонент открываем относительно
        # предыдущего дескриптора, включая каталог штатного генератора Codex.
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        os.makedirs(self._output_root, mode=0o700, exist_ok=True)
        directory = os.open(self._output_root, flags)
        try:
            for folder in folders:
                if create or folders == (OUT_DIR,):
                    try:
                        os.mkdir(folder, mode=0o700, dir_fd=directory)
                    except FileExistsError:
                        pass
                child = os.open(folder, flags, dir_fd=directory)
                os.close(directory)
                directory = child
            yield directory
        finally:
            os.close(directory)

    def _image_files(self, folders=(OUT_DIR,)) -> dict[str, int]:
        """Имена и время записи обычных файлов в выбранном каталоге."""
        if not self.outdir:
            return {}
        try:
            files = {}
            with self._output_dir(folders) as directory, os.scandir(directory) as entries:
                for entry in entries:
                    if entry.name.lower().endswith(IMAGE_SUFFIXES):
                        try:
                            info = entry.stat(follow_symlinks=False)
                        except FileNotFoundError:
                            continue
                        if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                            files[entry.name] = info.st_mtime_ns
            return files
        except OSError:
            return {}

    def _collect_images(self, before: dict[str, int], folders=(OUT_DIR,)) -> None:
        """Новые или обновлённые картинки после ответа — под номерами, по
        которым телефон их потом попросит."""
        self._fresh = []
        for name, stamp in sorted(self._image_files(folders).items(), key=lambda kv: kv[1]):
            if before.get(name) == stamp:
                continue
            number = self._next_image
            self._next_image += 1
            self._images[number] = (folders, name)
            self._fresh.append((number, name))
            if len(self._images) > 100:
                self._images.pop(next(iter(self._images)))

    def take_images(self) -> list[tuple[int, str]]:
        """Картинки последнего ответа: (номер, имя файла)."""
        fresh, self._fresh = self._fresh, []
        return fresh

    def photo_bytes(self, number: int, *, maximum: int | None = None) -> bytes | None:
        stored = self._images.get(number)
        if not stored:
            return None
        folders, name = stored
        try:
            with self._output_dir(folders) as directory:
                fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
                with os.fdopen(fd, "rb") as source:
                    info = os.fstat(source.fileno())
                    if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                        if maximum is None:
                            return source.read()
                        if info.st_size <= maximum:
                            data = source.read(info.st_size + 1)
                            return data if len(data) == info.st_size else None
        except OSError:
            pass
        return None

    def reset(self) -> None:
        self.session_id = None

    def argv(self, resume: str | None) -> list[str]:
        cmd = [self.command, "-p", "--output-format", "json",
               "--append-system-prompt", self.system]
        if self.model:
            cmd += ["--model", self.model]
        if self.effort:
            cmd += ["--effort", self.effort]
        if self.tools is not None:
            # --tools ограничивает набор, --allowedTools снимает вопрос
            # «разрешить?», на который в режиме печати некому отвечать.
            cmd += ["--tools", self.tools]
            if self.tools and self.tools != "default":
                cmd += ["--allowedTools", self.tools]
        cmd += self.args
        if resume:
            cmd += ["--resume", resume]
        return cmd

    async def ask(self, text: str) -> str:
        """Один ход разговора: вопрос — ответ. Сеанс продолжается, пока жив."""
        async with self._lock:
            if (self.session_hours and self.session_id
                    and time.time() - self.last_asked > self.session_hours * 3600):
                log.info("сеанс %s залежался — начинаю новый", self.session_id[:8])
                self.session_id = None
            resume = self.session_id
            before = self._image_files()
            reply = await self._run(self.argv(resume), text)
            if reply is None and resume:
                # Сеанс на диске не нашёлся (почистили ~/.claude, сменили
                # каталог) — не страшно, начинаем заново.
                log.info("сеанс %s не продолжился — начинаю новый", resume[:8])
                self.session_id = None
                reply = await self._run(self.argv(None), text)
            if reply is None:
                raise AssistantError("claude вернул не то, что ждали")
            self.last_asked = time.time()
            self._collect_images(before)
            return self._answer(reply)

    def _answer(self, reply: dict) -> str:
        if reply.get("session_id"):
            self.session_id = reply["session_id"]
        answer = str(reply.get("result") or "").strip()
        if reply.get("is_error"):
            log.warning("claude ответил ошибкой: %s", answer[:200])
            raise AssistantError(answer[:200] or "ошибка без текста")
        stop = reply.get("stop_reason") or ""
        if stop == "refusal":
            log.warning("Claude отказал")
            answer = answer or "Claude отказался отвечать."
        elif stop == "max_tokens":
            answer += "\n[ответ обрезан — уточните вопрос]"
        if reply.get("permission_denials"):
            names = sorted({d.get("tool_name", "?") for d in reply["permission_denials"]})
            log.info("claude просил инструменты, но не получил: %s", ", ".join(names))
        return answer or "[пустой ответ]"

    async def _spawn(self, argv: list[str], text: str) -> dict | None:
        """Запускает `claude -p`, вопрос — через stdin, ответ — JSON из stdout.

        None — сеанс не продолжился; ошибка запуска — исключением."""
        if not self.available:
            raise AssistantError(f"программа {self.command!r} не найдена")
        env = dict(os.environ)
        # Мост запускают из-под службы: без терминала claude всё равно
        # работает, но пусть и не пытается его искать. А вход в аккаунт он
        # ищет в ~/.claude — значит, HOME должен быть домом пользователя моста.
        env.setdefault("TERM", "dumb")
        env.setdefault("HOME", pwd.getpwuid(os.getuid()).pw_dir)
        started = time.monotonic()
        try:
            returncode, out, err = await self._communicate(argv, text, env)
        except asyncio.TimeoutError as exc:
            raise AssistantError(f"не ответил за {int(self.timeout)} с") from exc
        except OSError as exc:
            raise AssistantError(f"не запустился: {exc}") from exc
        took = time.monotonic() - started
        stderr = err.decode(errors="replace").strip()
        reply = self._parse(out)
        if reply is None:
            if "No conversation found" in stderr:
                return None
            log.warning("claude завершился с кодом %s за %.0f с: %s",
                        returncode, took, stderr[-300:] or "(тишина)")
            raise AssistantError(stderr.splitlines()[-1][:200] if stderr
                                 else f"код выхода {returncode}")
        log.info("claude ответил за %.0f с (ходов: %s)", took, reply.get("num_turns", "?"))
        if stderr:
            log.debug("claude stderr: %s", stderr[-500:])
        return reply

    async def _communicate(self, argv: list[str], text: str,
                           env: dict[str, str], *, cwd: str | None = None) -> tuple[int, bytes, bytes]:
        # Cancellation during pipe setup can kill only the CLI leader inside
        # asyncio, before we receive its PID. Finish spawning under shield so
        # cleanup can always stop the entire process group.
        spawning = asyncio.create_task(asyncio.create_subprocess_exec(
            *argv, cwd=cwd if cwd is not None else self.workdir or None, env=env, start_new_session=True,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE))
        finished = False
        try:
            proc = await asyncio.shield(spawning)
            out, err = await asyncio.wait_for(proc.communicate(text.encode()),
                                              timeout=self.timeout)
            finished = True
            return proc.returncode, out, err
        finally:
            if not finished:
                cleanup = asyncio.create_task(self._stop_process(spawning))
                cancelled = False
                # A repeated cancel during bridge shutdown must not interrupt
                # cleanup and leave descendants or pipe transports alive.
                while not cleanup.done():
                    try:
                        await asyncio.shield(cleanup)
                    except asyncio.CancelledError:
                        cancelled = True
                cleanup.result()
                if cancelled:
                    raise asyncio.CancelledError

    @staticmethod
    async def _stop_process(spawning: asyncio.Task) -> None:
        try:
            proc = await spawning
        except Exception:
            return  # The original spawn failure is raised by _communicate.
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        await proc.communicate()

    @staticmethod
    def _parse(out: bytes) -> dict | None:
        """Итог — последняя строка JSON с type=result; всё прочее пропускаем."""
        for line in reversed(out.decode(errors="replace").splitlines()):
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                data = json.loads(line)
            except ValueError:
                continue
            if isinstance(data, dict) and data.get("type") == "result":
                return data
        return None
