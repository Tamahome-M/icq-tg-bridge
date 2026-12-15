"""Recover Chromium's legacy, container-ID hostname lock after an unclean shutdown."""

from contextlib import contextmanager
import hashlib
import logging
import os
import re
import stat
import subprocess


LABEL = "org.telemotomax.codex-workspace"
_LOCK = "SingletonLock"
_LEGACY_TARGET = re.compile(r"([0-9a-f]{12})-[1-9][0-9]{0,9}")
log = logging.getLogger("codex")


@contextmanager
def _private_dir(path, *, dir_fd=None):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise PermissionError("not a private directory of the service user")
        yield fd
    finally:
        os.close(fd)


def _local_filesystem(fd):
    # Do not unlock a profile on a network filesystem, which another host could be using.
    with open(f"/proc/self/fdinfo/{fd}", encoding="ascii") as info:
        mount = next((line.split()[1] for line in info if line.startswith("mnt_id:")), "")
    with open("/proc/self/mountinfo", "rb") as mounts:
        for line in mounts:
            if line.split(b" ", 1)[0] == mount.encode():
                fs = line.partition(b" - ")[2].split(b" ", 1)[0]
                return fs in (b"ext2", b"ext3", b"ext4", b"xfs", b"btrfs", b"f2fs", b"zfs", b"tmpfs", b"overlay")
    return False


def _removed_container(old_id, name, key, env):
    args = ["podman", "--remote=false"]
    options = dict(cwd="/", env=env, capture_output=True, timeout=5)
    gone = subprocess.run([*args, "container", "exists", old_id], **options)
    if gone.returncode != 1:
        return False
    events = subprocess.run([*args, "events", "--stream=false", "--filter", "type=container",
                             "--filter", "event=remove", "--filter", f"container={old_id}",
                             "--filter", f"label={LABEL}={key}", "--format", "{{.ID}} {{.Name}}"], **options)
    if events.returncode:
        return False
    rows = events.stdout.splitlines()
    return len(rows) == 1 and re.fullmatch(old_id.encode() + rb"[0-9a-f]{52} " + re.escape(name.encode()),
                                            rows[0]) is not None


def recover_legacy_lock(root, name, *, podman_env=None):
    """Called while the bridge owns its named per-turn container, before launching Chromium."""
    try:
        with _private_dir(root) as work, _private_dir("browser", dir_fd=work) as profile:
            lock = os.stat(_LOCK, dir_fd=profile, follow_symlinks=False)
            if not stat.S_ISLNK(lock.st_mode) or lock.st_uid != os.geteuid():
                return False
            target = os.readlink(_LOCK, dir_fd=profile)
            old = _LEGACY_TARGET.fullmatch(target)
            if not old:
                return False
            key = hashlib.sha256(os.fsencode(root)).hexdigest()
            try:
                removed = _local_filesystem(profile) and _removed_container(old[1], name, key, podman_env)
            except (OSError, subprocess.SubprocessError):
                removed = False
            if removed:
                current = os.stat(_LOCK, dir_fd=profile, follow_symlinks=False)
                if (os.path.samestat(lock, current) and current.st_ctime_ns == lock.st_ctime_ns
                        and os.readlink(_LOCK, dir_fd=profile) == target):
                    os.unlink(_LOCK, dir_fd=profile)
                    log.info("Chromium: снята блокировка профиля удалённого контейнера Codex")
                    return True
            log.warning("Chromium: блокировка профиля сохранена. Проверьте, какой контейнер использует "
                        "[codex].workdir/browser, если браузер сообщает о занятом профиле")
    except OSError:
        # A missing profile is normal on first use. A failed migration must not block Codex.
        return False
    return False
