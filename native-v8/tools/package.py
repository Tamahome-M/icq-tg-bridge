"""Reproducible native V8 tar/PEP packages; explicit public file allowlist."""
import argparse
import binascii
import configparser
import hashlib
import gzip
import io
from pathlib import Path
import re
import tarfile

ROOT = Path(__file__).resolve().parents[1]
ASSETS = {
    **{f"sounds/{name}.mp3": ROOT / f"sounds/{name}.mp3"
       for name in ("message", "msg_low", "typing")},
    "sounds/tg.mp3": ROOT.parent / "telemotomax/res/MIDP2/sounds/tg.mp3",
    "logo.png": ROOT / "resources/logo.png",
    "status-icons.ezx": ROOT / "resources/status-icons.ezx",
    "icon.png": ROOT.parent / "telemotomax/res/GRAPHICS_32BIT/COMMON/icon.png",
    "messages.png": ROOT.parent / "telemotomax/res/GRAPHICS_8BIT/COMMON/messages.png",
    "statuses.png": ROOT.parent / "telemotomax/res/GRAPHICS_8BIT/COMMON/statuses.png",
    "smiles.png": ROOT.parent / "telemotomax/res/GRAPHICS_32BIT/MODULES/SMILES_STD/smiles.png",
    "smiles.txt": ROOT.parent / "telemotomax/res/GRAPHICS_32BIT/MODULES/SMILES_STD/smiles.txt",
}


def check_sound(path):
    # V8's ringtone MP3 reader requires a full 4096-byte initial read after
    # skipping ID3v2. A short read returns MPError 2 even for a valid MP3.
    data = path.read_bytes()
    offset = 0
    if data[:3] == b"ID3":
        if len(data) < 10 or any(value & 0x80 for value in data[6:10]):
            raise ValueError(f"Invalid MP3 tag: {path.name}")
        offset = 10 + sum(data[6+i] << (7 * (3-i)) for i in range(4))
    if len(data) - offset < 4096:
        raise ValueError(f"V8 MP3 reader needs 4096 bytes after ID3: {path.name}")


def version():
    text = (ROOT / "VERSION").read_text().strip()
    if not re.fullmatch(r"\d+\.\d+\.\d+", text):
        raise ValueError("Invalid native version")
    return text


def check_arm(header):
    if len(header) < 52 or header[:6] != b"\x7fELF\x01\x01" or header[18:20] != b"\x28\x00":
        raise ValueError("Expected a little-endian ELF32 ARM executable")


def inputs(binary):
    check_arm(binary.read_bytes()[:52])
    for name, path in ASSETS.items():
        if name.endswith(".mp3"):
            check_sound(path)
    result = dict(ASSETS)
    result.update({"telemotomax-native": binary, "telemotomax.lin": ROOT / "telemotomax.lin",
                   "collect-log.lin": ROOT / "collect-log.lin",
                   "install-status-icons.lin": ROOT / "install-status-icons.lin",
                   "restore-status-icons.lin": ROOT / "restore-status-icons.lin",
                   "collect-log-xp.cmd": ROOT / "collect-log-xp.cmd",
                   "features.tsv": ROOT / "features.tsv",
                   "README.md": ROOT / "README.md", "COPYING": ROOT.parent / "telemotomax/COPYING"})
    return result


def archive(files, format=tarfile.USTAR_FORMAT):
    buffer = io.BytesIO()
    with gzip.GzipFile(fileobj=buffer, mode="wb", filename="", mtime=0) as compressed:
        with tarfile.open(fileobj=compressed, mode="w", format=format) as output:
            directories = set()
            for name in files:
                for parent in Path(name).parents:
                    if str(parent) != ".": directories.add(parent.as_posix() + "/")
            for name in sorted(directories):
                item = tarfile.TarInfo(name); item.type = tarfile.DIRTYPE; item.mode = 0o755
                output.addfile(item)
            for name, (blob, executable) in sorted(files.items()):
                item = tarfile.TarInfo(name); item.mode = 0o755 if executable else 0o644; item.size = len(blob)
                output.addfile(item, io.BytesIO(blob))
    return buffer.getvalue()


def uuencode(data, name):
    # SAedition's BusyBox corrupts some padded base64 payloads. Its traditional
    # uu decoder works, including when File Manager supplies the shell on stdin.
    lines = [binascii.b2a_uu(data[i:i + 45], backtick=True) for i in range(0, len(data), 45)]
    return f"begin 644 {name}\n" + b"".join(lines).decode("ascii") + "`\nend"


def build_phone(source, output, helper):
    # Read only regular release files. The handset PEP deliberately omits PC-only files.
    files = {}
    omitted = {"app/README.md", "app/features.tsv", "app/collect-log-xp.cmd"}
    with tarfile.open(source, "r:gz") as release:
        for item in release:
            if item.isdir():
                continue
            name = item.name
            if (not item.isfile() or item.size > 2097152 or ".." in Path(name).parts or
                    not re.fullmatch(r"(?:app/[\w.-]+(?:/[\w.-]+)*|description\.ini|icon\.png)", name, re.ASCII)
                    or name in files):
                raise ValueError(f"Unexpected file in native PEP: {name}")
            if name not in omitted:
                files[name] = release.extractfile(item).read(), bool(item.mode & 0o111)
    payload = archive(files, format=tarfile.GNU_FORMAT)
    meta = configparser.ConfigParser(interpolation=None)
    meta.read_string(files["description.ini"][0].decode("utf-8"))
    app = meta["InstallApp"]
    if (dict(meta["Actions"]) != {"installapp": "1", "addapptomenu": "1"} or
            app["Name"] != "TeleMotoMax Native" or app["Exec"] != "telemotomax.lin" or
            app["InstallPath"] != "/ezxlocal/download/mystuff/TeleMotoMax-Native/" or
            not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", app["Version"])):
        raise ValueError("Unexpected TeleMotoMax PEP metadata")
    runtime = {name[4:]: data for name, (data, _) in files.items() if name.startswith("app/")}
    helper_data = helper.read_bytes()
    check_arm(runtime["telemotomax-native"][:52])
    check_arm(helper_data[:52])
    if not runtime["telemotomax.lin"].startswith(b"#!/bin/sh\n") or runtime["icon.png"] != files["icon.png"][0]:
        raise ValueError("Unexpected native launcher or icon")
    checks = "".join(f"{hashlib.md5(data).hexdigest()}  {name}\n" for name, data in sorted(runtime.items()))
    template = (ROOT / "tools/bluetooth/installer.lin.in").read_text(encoding="utf-8")
    replacements = {
        "VERSION": app["Version"],
        "APP_MD5": checks.rstrip("\n"),
        "PEP_SHA1": hashlib.sha1(payload).hexdigest(),
        "HELPER_SHA1": hashlib.sha1(helper_data).hexdigest(),
        "PEP": uuencode(payload, "TeleMotoMax-Native-V8.pep"),
        "HELPER": uuencode(helper_data, "tmm-helper"),
        # vInstaller also needs room for its temporary copy of the package.
        "FREE_KIB": str(max(2048, (sum(map(len, runtime.values())) + len(payload) + 1023) // 1024 + 256)),
    }
    rendered = re.sub(r"@([A-Z0-9_]+)@", lambda match: replacements[match[1]], template)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(rendered.encode("utf-8"))


def build(binary, output, helper=None):
    app = {name: (path.read_bytes(), name == "telemotomax-native" or name.endswith(".lin")) for name, path in inputs(binary).items()}
    output.mkdir(parents=True, exist_ok=True)
    (output / "TeleMotoMax-Native-V8.tar.gz").write_bytes(archive({"TeleMotoMax-Native/" + n: v for n, v in app.items()}))
    description = f"""[Actions]
InstallApp = 1
AddAppToMenu = 1

[InstallApp]
Name = TeleMotoMax Native
Exec = telemotomax.lin
Args =
InstallPath = /ezxlocal/download/mystuff/TeleMotoMax-Native/
AppLockable = 0
Daemon = 0
Author = TeleMotoMax / Codex
Version = {version()}
Icon = icon.png
BigIcon = icon.png
AniIcon = icon.png

[AddAppToMenu]
ParentFolderID = AM_ROOT_FOLDER
"""
    pep = {"app/" + n: v for n, v in app.items()}
    pep["description.ini"] = (description.encode(), False)
    pep["icon.png"] = (ASSETS["icon.png"].read_bytes(), False)
    package = output / "TeleMotoMax-Native-V8.pep"
    package.write_bytes(archive(pep))
    build_phone(package, output / f"TeleMotoMax-{version()}.lin", helper or binary.with_name("tmm-helper"))
    print(f"Native {version()} packages: {output}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--helper", type=Path, help="built ARM tmm-helper (defaults to the binary directory)")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    build(args.binary, args.output, args.helper)
