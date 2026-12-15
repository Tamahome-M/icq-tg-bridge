"""Recovery is restricted to a removed Podman container for this exact Codex workspace."""

import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bridge import codex_profile as profile


class LegacyChromiumProfile(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.directory = self.root / "browser"
        self.directory.mkdir(mode=0o700)
        self.key = hashlib.sha256(os.fsencode(self.root)).hexdigest()
        self.name = "telemotomax-codex-" + self.key[:20]
        self.old = "123456abcdef"
        self.target = self.old + "-2"
        self.lock = self.directory / "SingletonLock"
        self.lock.symlink_to(self.target)
        self.cookie = self.directory / "Cookies"
        self.cookie.write_bytes(b"fixture")

    def podman(self, argv, **options):
        self.assertEqual(argv[:2], ["podman", "--remote=false"])
        self.assertGreater(options["timeout"], 0)
        if argv[2:4] == ["container", "exists"]:
            self.assertEqual(argv[4], self.old)
            return subprocess.CompletedProcess(argv, 1)
        self.assertEqual(argv[2], "events")
        self.assertIn("container=" + self.old, argv)
        self.assertIn("label=" + profile.LABEL + "=" + self.key, argv)
        self.assertIn("event=remove", argv)
        return subprocess.CompletedProcess(argv, 0, (self.old + "0" * 52 + " " + self.name + "\n").encode())

    def test_unlock_owned_removed_legacy_container(self):
        socket = self.directory / "SingletonSocket"
        socket.symlink_to("/tmp/nonexistent-test-file")
        with patch.object(profile.subprocess, "run", side_effect=self.podman):
            self.assertTrue(profile.recover_legacy_lock(self.root, self.name))
        self.assertFalse(self.lock.is_symlink())
        self.assertTrue(socket.is_symlink())
        self.assertEqual(self.cookie.read_bytes(), b"fixture")

    def test_running_container_missing_events_other_name_or_unavailable_podman(self):
        for check, feed in [(0, None), (125, None), (1, b""), (1, b"deadbeefffff wrong\n"),
                            (1, (self.old + "0" * 52 + " unrelated\n").encode())]:
            with self.subTest(check=check, feed=feed):
                answers = [subprocess.CompletedProcess([], check)]
                if feed is not None:
                    answers.append(subprocess.CompletedProcess([], 0, feed))
                with patch.object(profile.subprocess, "run", side_effect=answers):
                    self.assertFalse(profile.recover_legacy_lock(self.root, self.name))
                    self.assertEqual(os.readlink(self.lock), self.target)
        with patch.object(profile.subprocess, "run", side_effect=subprocess.TimeoutExpired("podman", 5)):
            self.assertFalse(profile.recover_legacy_lock(self.root, self.name))
        self.assertEqual(os.readlink(self.lock), self.target)

    def test_unknown_hostname_private_paths_and_shared_filesystem(self):
        with patch.object(profile.subprocess, "run") as podman:
            for target in (self.name + "-2", "other-host-123", "../outside"):
                self.lock.unlink()
                self.lock.symlink_to(target)
                self.assertFalse(profile.recover_legacy_lock(self.root, self.name))
                self.assertEqual(os.readlink(self.lock), target)
            self.lock.unlink()
            self.lock.symlink_to(self.target)
            with patch.object(profile, "_local_filesystem", return_value=False):
                self.assertFalse(profile.recover_legacy_lock(self.root, self.name))
            self.directory.chmod(0o755)
            self.assertFalse(profile.recover_legacy_lock(self.root, self.name))
            self.directory.chmod(0o700)
            real = self.root / "real"
            self.directory.rename(real)
            self.directory.symlink_to(real)
            self.assertFalse(profile.recover_legacy_lock(self.root, self.name))
            self.assertEqual(os.readlink(self.lock), self.target)
            podman.assert_not_called()

    def test_replaced_lock_during_ownership_check(self):
        def podman(argv, **options):
            result = self.podman(argv, **options)
            if "events" in argv:
                fresh = self.directory / "fresh"
                fresh.symlink_to("new-host-12")
                fresh.replace(self.lock)
            return result
        with patch.object(profile.subprocess, "run", side_effect=podman):
            self.assertFalse(profile.recover_legacy_lock(self.root, self.name))
        self.assertEqual(os.readlink(self.lock), "new-host-12")


if __name__ == "__main__":
    unittest.main()
