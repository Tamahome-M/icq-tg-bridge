"""Rootless Podman workspace shared by this contact's Codex CLI and browser."""

import asyncio
import csv
import hashlib
import io
import json
import logging
import os
from pathlib import Path
import pwd
import shutil
import subprocess
import sys

from .assistant import AssistantError
from .codex_profile import LABEL, recover_legacy_lock


IMAGE = "localhost/telemotomax-codex:1"
PODMAN = ("podman", "--remote=false")
BROWSER_ARGS = ["--headless", "--sandbox", "--executable-path", "/usr/bin/chromium",
                "--user-data-dir", "/work/browser", "--output-dir", "/work/out"]
log = logging.getLogger("codex")


class PodmanSession:
    def __init__(self, workdir: str):
        self.root = Path(workdir).resolve()
        self.key = hashlib.sha256(os.fsencode(self.root)).hexdigest()
        self.name = "telemotomax-codex-" + self.key[:20]
        self.container = ""

    @property
    def available(self):
        return os.geteuid() != 0 and shutil.which("podman") is not None

    @staticmethod
    def environment():
        # OpenRC may keep root's HOME or runtime directory after dropping UID.
        env = os.environ.copy()
        if not env.get("HOME") or not os.access(env["HOME"], os.W_OK | os.X_OK):
            env["HOME"] = pwd.getpwuid(os.getuid()).pw_dir
        runtime = env.get("XDG_RUNTIME_DIR")
        if runtime and not os.access(runtime, os.W_OK | os.X_OK):
            env.pop("XDG_RUNTIME_DIR")
        return env

    def run_options(self):
        if not self.available:
            raise AssistantError("нужен rootless Podman под пользователем службы")
        service_home = Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
        if any(path.is_relative_to(self.root) for path in (service_home, Path(__file__).resolve().parents[1])):
            raise AssistantError("для [codex] workdir нужен отдельный каталог")
        mount = io.StringIO()
        csv.writer(mount, lineterminator="").writerow(
            ["type=bind", "src=" + str(self.root), "dst=/work", "bind-nonrecursive"])
        return ["--pull=never", "--userns=keep-id", "--user", f"{os.getuid()}:{os.getgid()}",
                "--read-only", "--cap-drop=all", "--security-opt=no-new-privileges",
                "--http-proxy=false", "--env-host=false", "--image-volume=ignore", "--network=pasta",
                "--pid=private", "--ipc=private",
                "--env=HOME=/work/home", "--env=CODEX_HOME=/work/home/.codex",
                "--mount", mount.getvalue(), "--workdir=/work"]

    @staticmethod
    def _control(*args, timeout=30):
        result = subprocess.run([*PODMAN, *args], cwd="/", env=PodmanSession.environment(),
                                capture_output=True, text=True, timeout=timeout)
        if result.returncode:
            reason = result.stderr.strip().splitlines()
            raise AssistantError(reason[-1] if reason else f"podman {args[0]}: {result.returncode}")
        return result.stdout.strip()

    def _verified_options(self):
        options = self.run_options()
        if not self.container and self._control("info", "--format", "{{.Host.Security.Rootless}}") != "true":
            raise AssistantError("для Codex нужен локальный rootless Podman")
        return options

    def _inspect(self, reference, created):
        data = json.loads(self._control("container", "inspect", reference))[0]
        if (data["Config"].get("Labels") or {}).get(LABEL) != self.key:
            raise AssistantError("имя контейнера Codex занято")
        # System containers.conf can add host volumes even to a new container.
        mounts = [(m["Type"], m["Source"], m["Destination"]) for m in data["Mounts"]]
        if mounts != [("bind", str(self.root), "/work")] or not data["HostConfig"]["ReadonlyRootfs"]:
            if created:
                self._control("rm", data["Id"])
            raise AssistantError("контейнер Codex должен монтировать только workdir в /work")
        return data

    def _prepare(self, argv):
        options = self._verified_options()
        # The CLI owns this container. Playwright starts Chromium only on a browser tool
        # call. CLI exit also reaps any MCP/browser children, including on a timeout.
        self.container = self._control(
            "create", "--rm", "--init", "--interactive", "--name", self.name + "-turn",
            "--hostname", self.name, "--label", f"{LABEL}={self.key}", *options,
            "--cap-add=SYS_CHROOT", "--entrypoint", "/bin/sh", IMAGE, "-c",
            'umask 077; mkdir -p "$HOME" "$CODEX_HOME" /work/out && exec "$@"', "codex-turn",
            *argv, timeout=180)
        self._inspect(self.container, created=True)
        recover_legacy_lock(self.root, self.name, podman_env=self.environment())
        return self.container

    async def prepare(self, argv):
        # The caller's finally removes our exact ID even if create finished after cancellation.
        task = asyncio.create_task(asyncio.to_thread(self._prepare, argv))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            await asyncio.gather(task, return_exceptions=True)
            raise

    async def close(self):
        if self.container:
            container = self.container
            try:
                await asyncio.to_thread(self._control, "rm", "--force", "--ignore", "--time=3", container)
                self.container = ""
            except (OSError, subprocess.SubprocessError, AssistantError) as exc:
                log.warning("не удалось остановить контейнер Codex: %s", exc)

    def login(self, command):
        options = self._verified_options()
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        flags = ["--interactive", "--tty"] if sys.stdin.isatty() else ["--interactive"]
        container = self._control("create", "--rm", "--init", *flags, "--label", f"{LABEL}={self.key}",
                                  *options, IMAGE, command, "login", "--device-auth", timeout=180)
        try:
            self._inspect(container, created=True)
            return subprocess.run([*PODMAN, "start", "--attach", "--interactive", container],
                                  cwd="/", env=self.environment()).returncode
        finally:
            # An interrupted device login must not keep a spare container running.
            self._control("rm", "--force", "--ignore", container)
