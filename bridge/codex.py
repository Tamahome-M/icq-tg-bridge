"""Отдельный контакт Codex: один диалог через `codex exec --json`."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import subprocess
import time
import uuid

from .assistant import Assistant, AssistantError
from .codex_podman import BROWSER_ARGS, PODMAN, PodmanSession

log = logging.getLogger("codex")
CODEX_PEER = -999_999_999_999_998


class CodexAssistant(Assistant):
    def __init__(self, command: str = "codex", workdir: str = "", model: str = "",
                 effort: str = "low", system: str = "", sandbox: str = "read-only",
                 search: bool = True, args: str = "", timeout: float = 300,
                 session_hours: float = 0, run=None):
        if sandbox not in ("read-only", "workspace-write", "danger-full-access", "podman"):
            raise ValueError("[codex] sandbox: read-only, workspace-write, danger-full-access или podman")
        self.podman = PodmanSession(workdir) if sandbox == "podman" else None
        self.sandbox = sandbox
        self.search = search
        self._generation = 0
        super().__init__(command, str(self.podman.root) if self.podman else workdir, model, effort, system, None, args,
                         timeout, session_hours, run)

    def _images_prompt(self) -> str:
        if self.podman:
            return (" Работай с веб-страницами в своём браузере через инструменты browser. "
                    "Для схем и графиков доступен Python с Pillow. "
                    "Чтобы прислать скриншот или программно нарисованную картинку, "
                    "сохрани её в PNG или JPEG непосредственно в /work/out. "
                    "Результат встроенного генератора изображений мост сам найдёт в текущем сеансе. "
                    "Опиши картинку коротко, она придёт на телефон фотографией.")
        return super()._images_prompt() if self.sandbox != "read-only" else ""

    @property
    def available(self) -> bool:
        return self.podman.available if self.podman else super().available

    def reset(self) -> None:
        self._generation += 1
        super().reset()

    def _generated_dir(self, thread: str | None) -> tuple[str, ...] | None:
        if self.podman and thread:
            try:
                return ("home", ".codex", "generated_images", str(uuid.UUID(thread)))
            except ValueError:
                pass
        return None

    def argv(self, resume: str | None) -> list[str]:
        # Настройки перед exec применяются и к новому запуску, и к resume.
        # Podman provides the OS boundary for the CLI, its tools and Chromium.
        mode = "danger-full-access" if self.podman else self.sandbox
        cmd = [self.command, "--ask-for-approval", "never", "--sandbox", mode,
               "-c", "developer_instructions=" + json.dumps(self.system, ensure_ascii=False),
               "-c", 'web_search="live"' if self.search else 'web_search="disabled"']
        if self.podman:
            cmd += ["-c", 'mcp_servers.browser.command="playwright-mcp"',
                    "-c", "mcp_servers.browser.args=" + json.dumps(BROWSER_ARGS)]
        if self.model:
            cmd += ["--model", self.model]
        if self.effort:
            cmd += ["-c", "model_reasoning_effort=" + json.dumps(self.effort)]
        cmd += self.args
        cmd += ["exec", "--json", "--skip-git-repo-check"]
        if resume:
            cmd += ["resume", resume]
        return cmd + ["-"]

    async def ask(self, text: str) -> str:
        async with self._lock:
            if (self.session_hours and self.session_id
                    and time.time() - self.last_asked > self.session_hours * 3600):
                self.reset()
            generation = self._generation
            resume = self.session_id
            before = self._image_files()
            previous_dir = self._generated_dir(resume)
            previous_images = self._image_files(previous_dir) if previous_dir else {}
            reply = await self._run(self.argv(resume), text)
            if reply is None and resume:
                log.info("сеанс %s не найден — начинаю новый", resume[:8])
                if generation == self._generation:
                    self.session_id = None
                reply = await self._run(self.argv(None), text)
            if reply is None:
                raise AssistantError("Codex вернул не то, что ждали")
            if reply.get("is_error"):
                raise AssistantError(str(reply.get("result") or "ошибка без текста")[:200])
            if generation == self._generation and reply.get("session_id"):
                self.session_id = reply["session_id"]
            self.last_asked = time.time()
            self._collect_images(before)
            if not self._fresh:
                generated_dir = self._generated_dir(reply.get("session_id") or resume)
                if generated_dir:
                    self._collect_images(previous_images if generated_dir == previous_dir else {}, generated_dir)
            return str(reply.get("result") or "").strip() or ("Готово." if self._fresh else "[пустой ответ]")

    @staticmethod
    def _parse(out: bytes) -> dict | None:
        thread = answer = error = ""
        completed = failed = False
        for line in out.decode(errors="replace").splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            kind = event.get("type")
            if kind == "thread.started":
                thread = str(event.get("thread_id") or "")
            elif kind == "item.completed":
                item = event.get("item") or {}
                if isinstance(item, dict) and item.get("type") == "agent_message":
                    answer = str(item.get("text") or "")
            elif kind == "turn.completed":
                completed = True
            elif kind == "turn.failed":
                failed = True
                detail = event.get("error") or {}
                error = str(detail.get("message") or "ошибка Codex") if isinstance(detail, dict) else str(detail)
            elif kind == "error":
                error = str(event.get("message") or "ошибка Codex")
        if failed or (error and not completed):
            return {"session_id": thread, "result": error, "is_error": True}
        if not completed:
            return None
        return {"session_id": thread, "result": answer, "is_error": False}

    async def _spawn(self, argv: list[str], text: str) -> dict | None:
        if not self.available:
            if self.podman:
                raise AssistantError("нужен rootless Podman под пользователем службы")
            raise AssistantError(f"программа {self.command!r} не найдена")
        env = self.podman.environment() if self.podman else dict(os.environ)
        env.setdefault("TERM", "dumb")
        started = time.monotonic()
        try:
            if self.podman:
                container = await self.podman.start()
                # A crashed bridge can leave podman exec's remote process alive.
                argv = [*PODMAN, "exec", "--interactive", container, "timeout", "--kill-after=3s",
                        str(max(1, math.ceil(self.timeout)) + 5), *argv]
            returncode, out, err = await self._communicate(argv, text, env, cwd="/" if self.podman else None)
        except (asyncio.CancelledError, asyncio.TimeoutError) as exc:
            if self.podman:
                await self.podman.close()
            if isinstance(exc, asyncio.CancelledError):
                raise
            raise AssistantError(f"не ответил за {int(self.timeout)} с") from exc
        except (OSError, subprocess.SubprocessError) as exc:
            raise AssistantError(f"не запустился: {exc}") from exc
        stderr = err.decode(errors="replace").strip()
        reply = self._parse(out)
        if returncode or reply is None:
            detail = str(reply.get("result") or "") if reply and reply.get("is_error") else stderr
            missing = ("no session found", "no conversation found", "no rollout found", "could not find session")
            if "resume" in argv and any(reason in detail.lower() for reason in missing):
                return None
            if reply and reply.get("is_error"):
                return reply
            raise AssistantError(detail.splitlines()[-1][:200] if detail
                                 else f"код выхода {returncode}, нет завершённого ответа")
        log.info("Codex ответил за %.0f с", time.monotonic() - started)
        return reply
