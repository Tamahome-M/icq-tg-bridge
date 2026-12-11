"""Native packages/release integrity, without SDK, network or user data."""
import binascii
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


def module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    loaded = importlib.util.module_from_spec(spec); spec.loader.exec_module(loaded)
    return loaded


release = module("native_release", ROOT / "tools/native-v8-release.py")
package = module("native_package", ROOT / "native-v8/tools/package.py")
client_tests = module("client_release_tests", ROOT / "tests/test_client_release.py")


class NativeReleaseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "source"; self.root.mkdir()
        # Source fingerprint deliberately excludes build products and data.
        shutil.copytree(ROOT / "native-v8", self.root / "native-v8", ignore=shutil.ignore_patterns("build", "dist", "__pycache__"))
        for source in (*package.ASSETS.values(), ROOT / "telemotomax/COPYING", ROOT / "telemotomax/util/icon/make_icon.py"):
            target = self.root / source.relative_to(ROOT); target.parent.mkdir(parents=True, exist_ok=True); shutil.copyfile(source, target)
        self.dist = self.root / "native-v8/dist"; self.dist.mkdir()
        self.assets = release.release_files(self.root)
        for name in self.assets: (self.dist/name).write_bytes(("package:" + name).encode())
        self.manifest = release.make_manifest(self.root, self.dist)

    def test_source_hash_ignores_build_and_python_cache(self):
        before = release.source_hash(self.root)
        for name in ("build/client.o", "dist/test.bin", "tools/__pycache__/cached.pyc"):
            path = self.root / "native-v8" / name; path.parent.mkdir(parents=True, exist_ok=True); path.write_bytes(b"generated")
        self.assertEqual(before, release.source_hash(self.root))
        (self.root / "native-v8/src/crypto.cpp").write_text("changed")
        self.assertNotEqual(before, release.source_hash(self.root))

    def test_shared_sound_changes_require_native_version(self):
        (self.root / "telemotomax/res/MIDP2/sounds/tg.mp3").write_bytes(b"changed")
        with self.assertRaises(ValueError): release.validate_manifest(self.root, self.manifest)

    def test_all_native_alerts_meet_reader_minimum_and_keep_working_tg(self):
        for name, path in package.ASSETS.items():
            if name.endswith(".mp3"):
                with self.subTest(name=name):
                    package.check_sound(path)
        self.assertEqual(package.ASSETS["sounds/tg.mp3"],
                         ROOT/"telemotomax/res/MIDP2/sounds/tg.mp3")
        for name in ("message", "msg_low", "typing"):
            self.assertEqual(package.ASSETS[f"sounds/{name}.mp3"],
                             ROOT/f"native-v8/sounds/{name}.mp3")

    def test_packaging_rejects_short_audio_even_when_tags_make_file_bigger(self):
        binary = Path(self.tmp.name)/"arm"
        header = bytearray(52); header[:6] = b"\x7fELF\x01\x01"; header[18:20] = b"\x28\x00"
        binary.write_bytes(header)
        for name in ("message", "msg_low", "typing"):
            original = ROOT/f"telemotomax/res/MIDP2/sounds/{name}.mp3"
            if name == "typing":
                self.assertGreater(original.stat().st_size, 4096)
            with self.subTest(name=name), patch.dict(package.ASSETS,
                    {f"sounds/{name}.mp3": original}):
                with self.assertRaisesRegex(ValueError, "4096"):
                    package.inputs(binary)

    def test_status_sprite_change_requires_native_version(self):
        (self.root / "telemotomax/res/GRAPHICS_8BIT/COMMON/statuses.png").write_bytes(b"changed")
        with self.assertRaises(ValueError): release.validate_manifest(self.root, self.manifest)

    def test_every_packaged_shared_asset_is_bound_to_source_fingerprint(self):
        before = release.source_hash(self.root)
        for path in package.ASSETS.values():
            relative = path.relative_to(ROOT)
            staged = self.root / relative
            original = staged.read_bytes()
            with self.subTest(asset=relative):
                try:
                    staged.write_bytes(original + b"changed shared asset")
                    self.assertNotEqual(before, release.source_hash(self.root))
                    with self.assertRaises(ValueError):
                        release.validate_manifest(self.root, self.manifest)
                finally:
                    staged.write_bytes(original)
        self.assertEqual(before, release.source_hash(self.root))

    def test_manifest_rejects_wrong_source_assets_and_sizes(self):
        release.validate_manifest(self.root, self.manifest)
        cases = []
        for key, value in (("schema", 2), ("version", "0.0.0"), ("source_sha256", "a"*64), ("files", {})):
            changed = json.loads(json.dumps(self.manifest)); changed[key] = value; cases.append(changed)
        for size in (0, -1, release.MAX_FILE + 1, "42"):
            changed = json.loads(json.dumps(self.manifest)); changed["files"][release.FILES[0]]["size"] = size; cases.append(changed)
        for changed in cases:
            with self.subTest(manifest=changed), self.assertRaises(ValueError): release.validate_manifest(self.root, changed)

    def test_legacy_release_has_two_files_and_new_releases_require_matching_installer(self):
        for number in ("0.1.23", "0.1.24", "0.1.25", "0.1.99", "0.2.0"):
            with self.subTest(number=number):
                (self.root / "native-v8/VERSION").write_text(number)
                expected = set(release.FILES)
                if number not in ("0.1.23", "0.1.24"):
                    name = f"TeleMotoMax-{number}.lin"
                    (self.dist / name).write_bytes(b"test installer")
                    expected.add(name)
                manifest = release.make_manifest(self.root, self.dist)
                self.assertEqual(set(manifest["files"]), expected)
                release.validate_manifest(self.root, manifest)
                if number == "0.1.24":
                    dest = Path(self.tmp.name) / "legacy-download"
                    def read(url, limit=0):
                        filename = url.rsplit("/", 1)[-1]
                        if filename == release.MANIFEST:
                            return json.dumps(manifest).encode()
                        self.assertIn(filename, expected)
                        return (self.dist / filename).read_bytes()
                    with patch.object(release.common, "read_url", read):
                        release.download(self.root, "owner/repo", dest)
                    self.assertEqual({p.name for p in dest.iterdir()}, expected)
                if len(expected) == 3:
                    del manifest["files"][name]
                else:
                    manifest["files"]["TeleMotoMax-0.1.25.lin"] = manifest["files"][release.FILES[0]]
                with self.assertRaises(ValueError):
                    release.validate_manifest(self.root, manifest)

    def test_download_verifies_every_file_before_replacing(self):
        dest = Path(self.tmp.name)/"installed"; dest.mkdir(); (dest/"previous").write_bytes(b"keep")
        def read(url, limit=0):
            name = url.rsplit("/", 1)[-1]
            if name == release.MANIFEST: return json.dumps(self.manifest).encode()
            return b"damaged" if name.endswith(".lin") else (self.dist/name).read_bytes()
        with patch.object(release.common, "read_url", read), self.assertRaises(ValueError):
            release.download(self.root, "owner/repo", dest)
        self.assertEqual((dest/"previous").read_bytes(), b"keep")

    def test_successful_download_and_symlink_refusal(self):
        dest = Path(self.tmp.name)/"installed"
        def read(url, limit=0):
            name = url.rsplit("/", 1)[-1]
            return json.dumps(self.manifest).encode() if name == release.MANIFEST else (self.dist/name).read_bytes()
        with patch.object(release.common, "read_url", read): release.download(self.root, "owner/repo", dest)
        self.assertEqual({p.name for p in dest.iterdir()}, set(self.assets))
        link = Path(self.tmp.name)/"linked"; link.symlink_to(dest, target_is_directory=True)
        with patch.object(release.common, "read_url", read), self.assertRaises(ValueError): release.download(self.root, "owner/repo", link)

    def test_packages_are_deterministic_and_have_no_account_data(self):
        binary = Path(self.tmp.name)/"arm"
        header = bytearray(52); header[:6] = b"\x7fELF\x01\x01"; header[18:20] = b"\x28\x00"; binary.write_bytes(header)
        first, second = Path(self.tmp.name)/"first", Path(self.tmp.name)/"second"
        package.build(binary, first, binary); package.build(binary, second, binary)
        self.assertEqual({p.name for p in first.iterdir()}, set(self.assets))
        for name in self.assets:
            self.assertEqual((first/name).read_bytes(), (second/name).read_bytes())
            if name.endswith(".lin"):
                script = (first/name).read_bytes()
                self.assertTrue(script.startswith(b"#!/bin/sh\n"))
                self.assertNotIn(b"\r", script)
                header = b"begin 644 TeleMotoMax-Native-V8.pep\n"
                payload = script.split(header, 1)[1].split(b"\n`\nend\n", 1)[0]
                blob = b"".join(binascii.a2b_uu(line) for line in payload.splitlines())
                with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as phone:
                    self.assertEqual(phone.extractfile("app/telemotomax-native").read(), binary.read_bytes())
                    self.assertNotIn("app/data", phone.getnames())
                    self.assertNotIn("app/collect-log-xp.cmd", phone.getnames())
                helper = script.split(b"begin 644 tmm-helper\n", 1)[1].split(b"\n`\nend\n", 1)[0]
                self.assertEqual(b"".join(binascii.a2b_uu(line) for line in helper.splitlines()), binary.read_bytes())
                continue
            with tarfile.open(first/name) as archive:
                for item in archive:
                    self.assertFalse(item.name.startswith("/")); self.assertNotIn("..", Path(item.name).parts)
                    self.assertFalse(item.issym() or item.islnk()); self.assertNotIn("data", Path(item.name).parts)
                prefix = "app/" if name.endswith(".pep") else "TeleMotoMax-Native/"
                self.assertEqual(archive.getmember(prefix+"telemotomax.lin").mode, 0o755)
                self.assertEqual(archive.getmember(prefix+"collect-log.lin").mode, 0o755)
                xp_script = archive.extractfile(prefix+"collect-log-xp.cmd").read()
                self.assertEqual(xp_script, (ROOT/"native-v8/collect-log-xp.cmd").read_bytes())
                self.assertTrue(xp_script.isascii())
                self.assertIn(b"\r\n", xp_script)
                self.assertNotIn(b"\n", xp_script.replace(b"\r\n", b""))
                self.assertIn("sounds/msg_low.mp3", "\n".join(archive.getnames()))
                self.assertEqual(archive.extractfile(prefix+"statuses.png").read(),
                                 package.ASSETS["statuses.png"].read_bytes())
                self.assertEqual(archive.extractfile(prefix+"messages.png").read(),
                                 package.ASSETS["messages.png"].read_bytes())
                for asset, path in package.ASSETS.items():
                    if asset.endswith(".mp3"):
                        self.assertEqual(archive.extractfile(prefix+asset).read(), path.read_bytes())
                self.assertNotIn(prefix+"back.png", archive.getnames())
                if name.endswith(".pep"):
                    ini = archive.extractfile("description.ini").read()
                    self.assertIn(b"Name = TeleMotoMax Native", ini)
                    self.assertIn(b"Exec = telemotomax.lin", ini)

    def test_reject_host_binary(self):
        binary = Path(self.tmp.name)/"x86"; binary.write_bytes(b"\x7fELF\x02\x01" + b"\0"*50)
        with self.assertRaises(ValueError): package.inputs(binary)

    def test_log_collector_current_previous_missing_and_no_private_settings(self):
        directory = Path(self.tmp.name)/"phone files"; directory.mkdir()
        data = directory/"data"; data.mkdir()
        script = directory/"collect-log.lin"
        shutil.copyfile(ROOT/"native-v8/collect-log.lin", script)
        (data/"settings").write_text("password=must-not-appear")
        env = dict(os.environ, TMM_NATIVE_DATA=str(data))
        for have_logs in (True, False):
            for name in ("launcher.log", "launcher.previous.log"):
                if have_logs: (data/name).write_text("test:"+name+"\n")
                else: (data/name).unlink()
            result = subprocess.run(["sh", str(script)], env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            report = (directory/"TeleMotoMax-log.txt").read_text()
            self.assertNotIn("must-not-appear", report)
            self.assertIn("test:launcher.previous.log" if have_logs else "missing or unreadable", report)
            self.assertFalse(list(directory.glob(".tmm-log-*")))
        for name in ("collect-log.lin", "collect-log-xp.cmd"):
            path = self.root/"native-v8"/name
            previous = path.read_bytes()
            path.write_text("changed")
            with self.assertRaises(ValueError): release.validate_manifest(self.root, self.manifest)
            path.write_bytes(previous)

    def test_launcher_discards_firmware_input_echo_but_keeps_errors_and_exit_status(self):
        directory = Path(self.tmp.name)/"phone files"; directory.mkdir()
        data = directory/"private data"
        script = directory/"telemotomax.lin"
        shutil.copyfile(ROOT/"native-v8/telemotomax.lin", script)
        binary = directory/"telemotomax-native"
        binary.write_text('#!/bin/sh\nprintf "native input: dummy-secret\\n"\nprintf "connection error: %s\\n" "$1" >&2\nexit 7\n')
        binary.chmod(0o755)
        env = dict(os.environ, TMM_NATIVE_DATA=str(data))
        for run in ("first", "second"):
            result = subprocess.run(["sh", str(script), run], env=env, capture_output=True)
            self.assertEqual(result.returncode, 7)
            self.assertEqual(result.stdout, b"")
            self.assertEqual((data/"launcher.log").read_text(), "connection error: " + run + "\n")
        self.assertEqual((data/"launcher.previous.log").read_text(), "connection error: first\n")
        collector = directory/"collect-log.lin"
        shutil.copyfile(ROOT/"native-v8/collect-log.lin", collector)
        subprocess.run(["sh", str(collector)], env=env, check=True, capture_output=True)
        report = (directory/"TeleMotoMax-log.txt").read_text()
        self.assertNotIn("dummy-secret", report)
        self.assertIn("connection error: first", report)
        self.assertIn("connection error: second", report)

    def test_publish_keeps_java_latest_and_uses_independent_tag(self):
        calls = []
        def api(owner, path, token, **kwargs):
            calls.append((owner, path, kwargs))
            if path.startswith("releases/tags/"):
                raise release.urllib.error.HTTPError(path, 404, "absent", {}, None)
            if path == "releases":
                payload = json.loads(kwargs["data"])
                self.assertEqual(payload["tag_name"], "telemotomax-native-v" + release.version(self.root))
                self.assertEqual(payload["target_commitish"], "commit")
                self.assertIn(f"TeleMotoMax-{release.version(self.root)}.lin", payload["body"])
                self.assertTrue(payload["draft"])
                return {"id": 99, "assets": [], "upload_url": "https://uploads.github.com/assets{?name}"}
            return {"html_url": "https://github.com/owner/repo/releases/native"}
        with patch.dict(os.environ, GH_TOKEN="test-token"), patch.object(release.common, "api", api), patch.object(release, "download") as verify:
            release.publish(self.root, "owner/repo", self.dist, "commit")
        patches = [json.loads(kw["data"]) for _, _, kw in calls if kw.get("method") == "PATCH"]
        self.assertEqual(patches, [{"draft": False, "make_latest": "false"}])
        uploaded = {release.urllib.parse.parse_qs(release.urllib.parse.urlsplit(path).query)["name"][0]:
                    kw["data"] for _, path, kw in calls if path.startswith("https://uploads.")}
        self.assertEqual(set(uploaded), set(self.assets) | {release.MANIFEST})
        for name in self.assets:
            self.assertEqual(uploaded[name], (self.dist / name).read_bytes())
        verify.assert_called_once()

    def test_published_release_only_verifies_without_mutating_assets(self):
        with patch.dict(os.environ, GH_TOKEN="test-token"), patch.object(release.common, "api", return_value={"draft": False, "html_url": "release"}) as api, patch.object(release, "download") as verify:
            release.publish(self.root, "owner/repo", self.dist, "commit")
        api.assert_called_once()
        verify.assert_called_once()

    def test_bridge_update_does_not_fetch_or_publish_native_packages(self):
        source, assets, _ = client_tests.fixture(Path(self.tmp.name), "1.31")
        shutil.copyfile(ROOT / "tools/native-v8-release.py", source / "tools/native-v8-release.py")
        # Native sources are in Git, but native packages are installed on the
        # handset separately and must not become an updater dependency.
        shutil.rmtree(self.dist)
        helper = client_tests.ReleaseTests()
        helper.root = Path(self.tmp.name)
        install, events, env = helper.prepare_installed()
        with client_tests.serve(source, assets, events) as repo:
            result = helper.run_update(install, repo, env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue((install/"telemotomax/dist/TeleMotoMax-V8.jad").is_file())
        self.assertFalse((install/"native-v8/dist").exists())
        self.assertNotIn("/releases/download/telemotomax-native-", events.read_text())


if __name__ == "__main__": unittest.main()
