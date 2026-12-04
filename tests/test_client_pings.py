"""Exercise actual Icq/TimerTasks ping thresholds without waiting real minutes.

Usage: python tests/test_client_pings.py BUILD_WORK [COMPILED_CLASSES]
The real communication loop and network error handler run with a gated socket.
The scheduler records reconnects instead of logging in to a real bridge.
"""

from pathlib import Path
import os
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tests.test_client_lifecycle import STUBS as BASE


def run(work: Path, classes: Path) -> None:
    stubs = dict(BASE)
    stubs["jimm/Options.java"] = stubs["jimm/Options.java"].replace(
        "public static int pingMissLimit() { return 3; }",
        "public static int limit=3; public static boolean keepalive=true; "
        "public static int pingMissLimit() { return limit; }",
    ).replace("key == 149 || key == 128", "key == 149 || (key == 128 && keepalive)")
    stubs["jimm/ConnLog.java"] = """package jimm;
public class ConnLog { public static void note(String text) {} }
"""
    stubs["jimm/Threads.java"] = """package jimm;
public class Threads {
 public static volatile int retries;
 public static void cancelReconnect() {}
 public static synchronized void reconnect() { retries++; }
 public static synchronized void reconnect(long delay) { retries++; }
}
"""
    stubs["jimm/ContactList.java"] = """package jimm;
public class ContactList {
 public static void playSoundNotification(int type) {}
 public static void setStatusesOffline() {}
}
"""
    stubs["jimm/JimmUI.java"] = stubs["jimm/JimmUI.java"].replace(
        "public class JimmUI {", "public class JimmUI { public static javax.microedition.lcdui.Image statusOfflineImg;"
    )
    stubs["jimm/SplashCanvas.java"] = """package jimm;
public class SplashCanvas {
 public static volatile String error;
 public static void resetLastTask() {}
 public static void setStatusToDraw(javax.microedition.lcdui.Image image) {}
 public static void setErrFlag(boolean flag) {}
 public static void setLastErrCode(String text) { error = text; }
}
"""
    stubs["jimm/comm/connections/SOCKETConnection.java"] = """package jimm.comm.connections;
public class SOCKETConnection extends jimm.comm.ClientPingTest.Socket {
 public SOCKETConnection() {}
 public SOCKETConnection(int type) { typeNetwork=type; }
}
"""
    cp = os.pathsep.join(str(p) for p in [classes, *sorted((work / "wtk/lib").glob("*.jar"))])
    with tempfile.TemporaryDirectory(prefix="tmm-pings-") as directory:
        target = Path(directory)
        sources = []
        for name, source in stubs.items():
            path = target / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(source, encoding="utf-8")
            sources.append(str(path))
        subprocess.run([str(work / "jdk/bin/javac"), "-encoding", "UTF-8", "-cp", cp,
                        "-d", str(target), *sources, str(ROOT / "tests/java/ClientPingTest.java")], check=True)
        subprocess.run([str(work / "jdk/bin/java"), "-cp", str(target) + os.pathsep + cp,
                        "jimm.comm.ClientPingTest"], check=True, timeout=30)


if __name__ == "__main__":
    workspace = Path(sys.argv[1]).resolve()
    run(workspace, Path(sys.argv[2]).resolve() if len(sys.argv) > 2 else workspace / "src/build/compile/classes")
