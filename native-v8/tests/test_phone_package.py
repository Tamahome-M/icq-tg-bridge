"""Exercise the Bluetooth update with real release PEPs and SAedition BusyBox.

The native installer UI is the boundary. Its OK, Cancel and partial outcomes
run in a temporary phone tree. No connection to a phone is needed.
"""
import argparse
import os
from pathlib import Path
import shlex
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from package import build_phone

args = None


class BluetoothTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if args is None:
            raise unittest.SkipTest("Run this integration test with release PEPs and a V8 firmware tree")
        cls.temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.temp.cleanup)
        target = Path(cls.temp.name) / "TeleMotoMax.lin"
        build_phone(args.pep, target, args.helper)
        cls.script = target.read_text()

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.app = self.root / "storage/TeleMotoMax-Native"
        self.app.parent.mkdir()
        self.registry = self.root / "am/UserRegistry"
        self.registry.parent.mkdir()
        (self.root / "proc").mkdir()
        (self.root / "packman").mkdir()
        self.data = self.root / "appwrite/TeleMotoMaxNative"
        self.data.mkdir(parents=True)
        for name in ("settings.ini", "history.dat"):
            (self.data / name).write_bytes(b"personal test data\n")
        arm = f"{shlex.quote(str(args.qemu))} -L {shlex.quote(str(args.firmware))}"
        busybox = shlex.quote(str(args.firmware / "bin/busybox"))

        def executable(file, body):
            path = self.root / file
            path.write_text("#!/bin/sh\n" + body)
            path.chmod(0o755)

        executable("arm", f'exec {arm} "$@"\n')
        executable("bb", 'case "$1" in\nkillall) exit 0 ;;\n'
                   'df) echo "store 10000 20 9980 1% /"; exit 0 ;;\nesac\n'
                   f'exec {arm} {busybox} "$@"\n')
        executable("radio", 'exit "$CHOICE"\n')
        executable("notify", 'echo "$2" >> "$FIXTURE/notifications"\n')
        executable("packman/vinstaller", 'exec python3 "$FIXTURE/install.py" "$1"\n')
        (self.root / "install.py").write_text("""
import os, shutil, sys, tarfile
from pathlib import Path
root = Path(os.environ['FIXTURE'])
assert Path.cwd() == root / 'packman'
assert os.umask(0o22) == 0o22
assert 'LD_PRELOAD' not in os.environ
with (root / 'calls').open('a') as stream: stream.write('vinstaller\\n')
action = os.environ['INSTALL']
if action == 'cancel': sys.exit(0)
app = root / 'storage/TeleMotoMax-Native'
if app.exists(): shutil.rmtree(app)
with tarfile.open(sys.argv[1]) as archive:
    archive.extractall(root / 'unpack', filter='data')
(root / 'unpack/app').rename(app)
if action == 'partial': (app / 'smiles.txt').unlink()
if action != 'nomenu':
    (root / 'am/UserRegistry').write_text('[tmm]\\nName = TeleMotoMax Native\\n'
        f'Directory = {app}/\\nExec = telemotomax.lin\\nAttribute = 1\\n')
""")
        executable("run-temp", '[ -x ./app/telemotomax-native ] && [ ! -e ./app/README.md ] &&\n'
                   'cp "$FIXTURE/native-probe" ./app/telemotomax-native && exec /bin/sh ./app/telemotomax.lin\n')
        executable("native-probe", '[ -s sounds/typing.mp3 ] && [ -s smiles.png ] && pwd > "$FIXTURE/ran" || exit 1\n'
                   'while [ -f "$FIXTURE/wait" ]; do sleep 0.1; done\n'
                   '[ -s logo.png ] && echo done > "$FIXTURE/finished"\n')
        script = self.script
        replacements = {
            "/bin/busybox": str(self.root / "bb"),
            "/etc/initservices/services/ezxenv.sh": str(self.root / "unused-environment"),
            "/usr/sbin/showRadio": str(self.root / "radio"),
            "/usr/sbin/showNotify": str(self.root / "notify"),
            "/usr/SYSqtapp/packman": str(self.root / "packman"),
            "/ezxlocal/download/mystuff": str(self.app.parent),
            "/ezxlocal/download/appwrite/am": str(self.registry.parent),
            "/tmp/tmm-native-install.lock": str(self.root / "lock"),
            "/tmp/v8-mods-install.lock": str(self.root / "other-lock"),
            "/tmp/tmm-bt.XXXXXX": str(self.root / "work.XXXXXX"),
            ' --check-idle "$app" /proc': f' --check-idle "$app" "{self.root}/proc"',
            './tmm-helper --check-idle': f'"{self.root}/arm" ./tmm-helper --check-idle',
            '"$work/tmm-helper" --repair-menu': f'"{self.root}/arm" "$work/tmm-helper" --repair-menu',
            '/bin/sh ./app/telemotomax.lin': str(self.root / "run-temp"),
        }
        for old, new in replacements.items():
            self.assertIn(old, script)
            script = script.replace(old, new)
        self.launcher = self.root / "transferred.lin"
        self.launcher.write_text(script)

    def start_phone(self, choice, action):
        env = dict(os.environ, CHOICE=str(choice), INSTALL=action, FIXTURE=str(self.root),
                   TMM_NATIVE_DATA=str(self.data))
        return subprocess.Popen([args.qemu, "-L", args.firmware, args.firmware / "bin/busybox",
                                 "sh", self.launcher], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def run_phone(self, *, choice=1, action="install", success=True):
        with self.start_phone(choice, action) as proc:
            _, errors = proc.communicate(timeout=30)
        notifications = self.root / "notifications"
        message = notifications.read_text() if notifications.exists() else ""
        self.assertEqual(proc.returncode == 0, success, (errors, message))
        self.assertFalse((self.root / "lock").exists())
        self.assertFalse(list(self.root.glob("work.*")))
        self.assertEqual({p.name: p.read_bytes() for p in self.data.iterdir() if p.name != "launcher.log"},
                         {k: b"personal test data\n" for k in ("settings.ini", "history.dat")})
        return message

    def prior_install(self):
        with tarfile.open(args.previous) as archive:
            archive.extractall(self.root / "previous", filter="data")
        (self.root / "previous/app").rename(self.app)
        self.registry.write_text(f"[tmm]\nName = TeleMotoMax Native\nDirectory = {self.app}/\n"
                                 "Exec = telemotomax.lin\nAttribute = 2\n")

    def test_first_install_and_repeat(self):
        self.assertIn("Установлено", self.run_phone())
        self.assertIn("Attribute = 2", self.registry.read_text())
        self.assertIn("уже установлена", self.run_phone())
        self.assertEqual((self.root / "calls").read_text(), "vinstaller\n")
        self.assertFalse((self.app / "README.md").exists())

    def test_upgrade(self):
        self.prior_install()
        old = (self.app / "telemotomax-native").read_bytes()
        self.assertIn("Установлено", self.run_phone())
        with tarfile.open(args.pep) as archive:
            expected = archive.extractfile("app/telemotomax-native").read()
        self.assertNotEqual(old, expected)
        self.assertEqual(expected, (self.app / "telemotomax-native").read_bytes())

    def test_cancelled_upgrade(self):
        self.prior_install()
        old = (self.app / "telemotomax-native").read_bytes()
        self.assertIn("не установлены", self.run_phone(action="cancel", success=False))
        self.assertEqual((self.app / "telemotomax-native").read_bytes(), old)

    def test_missing_menu(self):
        self.assertIn("запись в меню", self.run_phone(action="nomenu", success=False))

    def test_partial_install(self):
        self.assertIn("не установлены", self.run_phone(action="partial", success=False))

    def test_cancel_at_first_dialog(self):
        self.assertEqual(self.run_phone(choice=0), "")
        self.assertFalse((self.root / "calls").exists())

    def test_running_client(self):
        self.prior_install()
        process = self.root / "proc/123"
        process.mkdir()
        (process / "exe").symlink_to(self.app / "telemotomax-native")
        self.assertIn("Полностью закройте", self.run_phone(success=False))
        self.assertFalse((self.root / "calls").exists())

    def test_corrupt_transfer(self):
        text = self.launcher.read_text()
        start = text.index("\n", text.index("begin 644 TeleMotoMax-Native-V8.pep")) + 3
        substitute = "!" if text[start] != "!" else "#"
        self.launcher.write_text(text[:start] + substitute + text[start + 1:])
        self.assertIn("повреждён", self.run_phone(success=False))
        self.assertFalse((self.root / "calls").exists())

    def test_temporary_launch(self):
        self.prior_install()
        old = (self.app / "telemotomax-native").read_bytes()
        self.run_phone(choice=2)
        self.assertTrue((self.root / "ran").exists())
        self.assertTrue((self.root / "finished").exists())
        self.assertFalse((self.root / "calls").exists())
        self.assertEqual((self.app / "telemotomax-native").read_bytes(), old)

    def test_temporary_resources_outlive_parent_term(self):
        wait = self.root / "wait"
        wait.touch()
        with self.start_phone(2, "install") as proc:
            try:
                until = time.monotonic() + 15
                while not (self.root / "ran").exists():
                    self.assertIsNone(proc.poll())
                    self.assertLess(time.monotonic(), until)
                    time.sleep(0.05)
                app = Path((self.root / "ran").read_text().strip())
                proc.send_signal(signal.SIGTERM)
                time.sleep(0.2)
                self.assertTrue((app / "sounds/typing.mp3").is_file())
                self.assertTrue((self.root / "lock").is_dir())
            finally:
                wait.unlink()
                proc.communicate(timeout=10)
        self.assertTrue((self.root / "finished").exists())
        self.assertFalse(app.exists())
        self.assertFalse((self.root / "lock").exists())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for option in ("pep", "previous", "helper", "qemu", "firmware"):
        parser.add_argument("--" + option, type=Path, required=True)
    args, rest = parser.parse_known_args()
    unittest.main(argv=[sys.argv[0], *rest])
