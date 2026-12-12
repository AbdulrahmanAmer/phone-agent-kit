"""Off-phone tests for the phone bridge. Run: python3 -m unittest discover -s tests

Fakes Termux:API, adb (the phone's own wireless debugging), am/pm, proot-distro, tmux and
cloudflared on PATH, plus a fake Ubuntu rootfs, so it checks the bridge's logic and its
guards, not real phone behaviour.
"""

from __future__ import annotations

import base64
import dataclasses
import hashlib
import http.client
import io
import json
import os
import re
import secrets
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
import urllib.error
import urllib.request
import zipfile
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlencode, urlsplit

KIT = Path(__file__).resolve().parent.parent
T = Path(tempfile.mkdtemp(prefix="pk-bridge-"))
PREFIX, STATE, BIN, SYS = T / "usr", T / "state", T / "bin", T / "sys"
ROOTFS = PREFIX / "var/lib/proot-distro/containers/ubuntu/rootfs"
LOG = T / "calls.log"
os.environ.update(PREFIX=str(PREFIX), PK_STATE_DIR=str(STATE), PK_SYSROOT=str(SYS), CALLS=str(LOG),
                  FAKE_ROOTFS=str(ROOTFS), FAKE_T=str(T), PATH=f"{BIN}:{os.environ['PATH']}")
sys.path.insert(0, str(KIT / "bridge"))

PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9aw"
                       "AAAABJRU5ErkJggg==")
UI = """<?xml version='1.0' encoding='UTF-8'?><hierarchy rotation="0">
<node text="" content-desc="" clickable="false" bounds="[0,0][1080,2400]">
<node text="Send" clickable="true" bounds="[900,2200][1060,2300]" resource-id="com.x:id/send"/>
<node text="" content-desc="Back" clickable="true" bounds="[0,100][100,200]"/>
<node text="Hello there" clickable="false" bounds="[100,500][980,600]"/></node></hierarchy>"""

FAKES = {
    # adb as the bridge uses it: one-shot commands, and the long-lived `adb -s S shell` reading commands
    # from stdin, each ending with `; echo MARK$?`. Files in FAKE_T set the phone's state.
    "adb": f"""#!{sys.executable}
import os, re, sys, time
a = sys.argv[1:]
T = os.environ["FAKE_T"]
log = lambda line: open(os.environ["CALLS"], "a").write(line + "\\n")
has = lambda f: os.path.exists(T + "/" + f)
read = lambda f, d="": open(T + "/" + f).read().strip() if has(f) else d
log("adb " + " ".join(a))
devs = open(T + "/adb_devices").read().splitlines()
listen = read("adb_listen")
if a[:1] == ["devices"]:
    print("List of devices attached"); print("\\n".join(devs)); sys.exit()
if a[:1] in (["connect"], ["disconnect"]):
    devs = [d for d in devs if not d.startswith(a[1] + "\\t")]
    ok = a[0] == "connect" and a[1].rsplit(":", 1)[1] == listen
    open(T + "/adb_devices", "w").write("".join(d + "\\n" for d in devs + [a[1] + "\\tdevice"] * ok))
    print(("connected to " if ok else "failed to connect to ") + a[1]); sys.exit()
if a[:1] == ["pair"]:
    print("Successfully paired to " + a[1]); sys.exit()
if a[:2] == ["mdns", "services"]:
    print("List of discovered mdns services")
    if has("mdns"):
        print(read("mdns"))
    sys.exit()
serial = a[1] if a[:1] == ["-s"] else ""
a = a[2:] if a[:1] == ["-s"] else a
if not any(d.startswith(serial + "\\t") and d.endswith("device") for d in devs):
    print("error: device '" + serial + "' not found", file=sys.stderr); sys.exit(1)


def front() -> str:
    later = read("front_at").split()  # "pkg epoch": the app comes to the front at that time (slow launch)
    if later and time.time() >= float(later[1]):
        open(T + "/front", "w").write(later[0]); os.remove(T + "/front_at")
    return read("front")


# XOS's Usf. Files: usf (its version; none = not an XOS phone), hiber (on|off), usf_refuses,
# cgroup_freeze, pushed_dex (the helper as pushed to the shell user's folder).
def xos(cmd: str) -> int | None:
    import hashlib
    if "dumpsys package com.transsion.usf" in cmd:
        if has("usf"):
            print("    versionName=" + read("usf"))
    elif "-hiber is_enabled_hiber" in cmd:
        if has("usf"):
            print("is_enabled_hiber: result=" + str(read("hiber", "on") == "on").lower())
    elif "cgroup.freeze" in cmd:
        has("cgroup_freeze") and print(read("cgroup_freeze"))
    elif "sha256sum" in cmd and has("pushed_dex"):
        print(hashlib.sha256(open(T + "/pushed_dex", "rb").read()).hexdigest() + "  /data/local/tmp/x")
    elif "app_process" in cmd:
        if has("usf_refuses"):
            print("java.lang.SecurityException: Binder invocation to an incorrect interface"); return 1
        state = cmd.split()[-1].strip("'")
        open(T + "/hiber", "w").write(state); print("hiber " + state)
    else:
        return None
    return 0


# App testing. Files: pid (the app's process), logcat, gfxinfo, install_fails; recording/rec_stop while
# screenrecord runs.
def testing(cmd: str) -> int | None:
    if "getprop ro.product.model" in cmd:
        print("Acme P1"); print("15")
    elif cmd.startswith("pm install"):
        if has("install_fails"):
            print("Failure [INSTALL_FAILED_UPDATE_INCOMPATIBLE]"); return 1
        print("Success")
    elif "pidof" in cmd:
        has("pid") and print(read("pid"))
    elif cmd.startswith("date"):
        print(f"{{time.time():.3f}}")
    elif cmd.startswith("logcat"):
        print(read("logcat"))
    elif cmd.startswith("dumpsys gfxinfo"):
        print(read("gfxinfo"))
    elif cmd.startswith("screenrecord"):
        open(T + "/recording", "w").write("mp4")
        for _ in range(100):
            if has("rec_stop"):
                break
            time.sleep(0.1)
    elif "pkill -INT screenrecord" in cmd:
        open(T + "/rec_stop", "w").close()
    else:
        return None
    return 0


def shell(cmd: str) -> int:
    if "AppLabels" in cmd:  # the app-names helper: "package<TAB>name" lines from $FAKE_T/labels
        print(read("labels")); return 1 if has("labels_fail") else 0
    if (code := xos(cmd)) is not None:
        return code
    if (code := testing(cmd)) is not None:
        return code
    if cmd.startswith("dumpsys input"):  # the input dispatcher's windows, top first, from $FAKE_T/input
        print(read("input")); return 0
    if cmd.startswith("sleep"):
        time.sleep(float(cmd.split()[1]))
    if "deviceidle" in cmd:  # doctor: wake locks held by Termux, then whether it's exempt from battery limits
        print("1"); print("0" if has("optimized") else "1"); return 0
    if has("input_fails") and cmd.startswith("input"):
        print("Exception occurred while executing 'tap'"); return 255
    if "dumpsys window" in cmd or "dumpsys power" in cmd:
        print("  mCurrentFocus=Window{{4f2a u0 " + front() + "/" + front() + ".Main}}")
        state = read("screen", "on")
        print("  mWakefulness=" + ("Asleep" if state == "off" else "Awake"))
        print("    mDreamingLockscreen=" + ("true" if state == "locked" else "false"))
    if "input_method" in cmd:
        print("  mInputShown=" + ("false" if has("no_keyboard") else "true"))
    if "resolve-activity" in cmd:
        pkg = cmd.split()[-1]
        print("priority=0 preferredOrder=0 match=0x108000 specificIndex=-1 isDefault=false")
        print({{"org.telegram.messenger": "org.telegram.messenger/org.telegram.ui.LaunchActivity",
               "com.android.chrome": "com.android.chrome/com.google.android.apps.chrome.Main"}}.get(pkg,
              "No activity found"))
    elif cmd.startswith("am start"):
        comp = cmd.split()[3]
        print("Starting: Intent {{ cmp=" + comp + " }}")
        if not has("launch_never"):
            delay = float(read("launch_delay", "0"))
            open(T + "/front_at", "w").write(comp.split("/")[0] + " " + str(time.time() + delay))
    return 0


if a == ["shell", "-T"]:  # the persistent shell (no terminal)
    if has("shell_dies"):
        sys.exit(0)
    for line in sys.stdin:
        m = re.fullmatch(r"(.*) </dev/null 2>&1; echo (\\S+)\\$\\?\\n", line)
        log("adb -s " + serial + " shell " + m[1])
        code = shell(m[1])
        print(m[2] + str(code), flush=True)
    sys.exit()
if a[:1] == ["push"]:
    import shutil; shutil.copy(a[1], T + ("/pushed_apk" if a[2].endswith(".apk") else "/pushed_dex"))
    print("1 file pushed"); sys.exit()
if a[:1] == ["pull"]:
    import shutil; shutil.copy(T + "/recording", a[2]); print("1 file pulled"); sys.exit()
cmd = " ".join(a[1:])
if a[:1] == ["exec-out"] and "screencap" in cmd:
    sys.stdout.buffer.write(b"" if has("screencap_empty") else {PNG!r})
elif a[:1] == ["exec-out"] and "uiautomator" in cmd:
    sys.stdout.write({UI!r} + "UI hierchary dumped to: /dev/tty")
else:
    sys.exit(shell(cmd))
""",
    "getprop": '#!/bin/sh\n[ "$1" = service.adb.tls.port ] && [ -f "$FAKE_T/tls_port" ] && cat "$FAKE_T/tls_port"\n'
               'exit 0',
    "termux-battery-status": '#!/bin/sh\necho \'{"percentage": 81, "status": "DISCHARGING", '
                             '"temperature": 33.4, "plugged": "UNPLUGGED"}\'',
    # With notify_hang, it stalls like termux-api when the app doesn't answer, with a helper holding the pipes.
    "termux-notification": '#!/bin/sh\necho "notify $*" >> "$CALLS"\n'
                           '[ -f "$FAKE_T/notify_hang" ] && { sleep 300 & wait; }\n'
                           '[ -f "$FAKE_T/notify_fail" ] && { echo "Termux:API is not installed" >&2; exit 1; }\nexit 0',
    "termux-notification-remove": '#!/bin/sh\necho "notify-remove $*" >> "$CALLS"',
    "am": '#!/bin/sh\necho "am $*" >> "$CALLS"\necho "Starting: Intent"',
    "pm": '#!/bin/sh\nprintf "package:com.android.chrome\\npackage:com.whatsapp\\npackage:com.mybank.app\\n'
          'package:com.anthropic.duet.test\\n"',
    # Runs the command in the fake rootfs, with /root mapped to it, like the shell tests.
    "proot-distro": """#!/bin/bash
echo "proot-distro $*" >> "$CALLS"
s="${@: -1}"; s="${s//\\/root/$FAKE_ROOTFS/root}"
HOME="$FAKE_ROOTFS/root" exec bash -c "$s"
""",
    "tmux": """#!/bin/bash
echo "tmux $*" >> "$CALLS"
s() { local t="${1#=}"; t="${t%:}"; echo "$FAKE_T/tmux.$t"; }
case "$1" in
  has-session) [[ -e "$(s "$3")" ]] ;;
  new-session) printf 'started\\n' > "$(s "$4")" ;;
  kill-session) rm -f "$(s "$3")" ;;
  list-sessions) for f in "$FAKE_T"/tmux.*; do [[ -e "$f" ]] && echo "${f##*/tmux.}"; done; true ;;
  send-keys) f="$(s "$3")"; [[ -e "$f" ]] || exit 1; shift 3; [[ "$1" == -l ]] && shift 2; echo "$*" >> "$f" ;;
  capture-pane) cat "$(s "$5")" ;;
esac
""",
    "cloudflared": """#!/bin/bash
echo "cloudflared $*${TUNNEL_TOKEN:+ [token in env: ${#TUNNEL_TOKEN} chars]}" >> "$CALLS"
case "$2" in
  list) echo '[]'; exit 0 ;;
  create) exit 0 ;;
  route) [ -f "$FAKE_T/dns_taken" ] && { echo "An A, AAAA, or CNAME record with that host already exists" >&2; exit 1; }
         exit 0 ;;
esac
[ -f "$FAKE_T/slow_stop" ] && trap 'sleep 2; exit 0' TERM  # cloudflared's grace period
fake-ready &
echo "INF |  https://quiet-fox-bright.trycloudflare.com  |" >&2
[ -n "$FAKE_NO_REGISTER" ] || echo "INF Registered tunnel connection connIndex=0 location=mrs01 protocol=quic" >&2
sleep 300
""",
    # cloudflared's /ready page: the live connections to Cloudflare, from $FAKE_T/ready (default 4)
    "fake-ready": """#!/usr/bin/env python3
import http.server, json, os, sys

class Ready(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        f = os.path.join(os.environ["FAKE_T"], "ready")
        n = int(open(f).read()) if os.path.exists(f) else 4
        body = json.dumps({"status": 200 if n else 503, "readyConnections": n}).encode()
        self.send_response(200 if n else 503)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass

srv = http.server.HTTPServer(("127.0.0.1", 0), Ready)
print(f"INF Starting metrics server on 127.0.0.1:{srv.server_port}/metrics", file=sys.stderr, flush=True)
srv.serve_forever()
""",
}


def setUpModule() -> None:
    BIN.mkdir(parents=True)
    for name, body in FAKES.items():
        (BIN / name).write_text(textwrap.dedent(body))
        (BIN / name).chmod(0o755)
    (ROOTFS / "usr").mkdir(parents=True)
    (ROOTFS / "root/phone").mkdir(parents=True)
    (SYS / "proc").mkdir(parents=True)
    (SYS / "proc/meminfo").write_text("MemTotal: 11534336 kB\nMemAvailable: 5767168 kB\n")
    for i, (temp, kind) in enumerate([("41000", "cpu-big"), ("47800", "battery")]):
        z = SYS / f"sys/class/thermal/thermal_zone{i}"
        z.mkdir(parents=True)
        (z / "temp").write_text(temp)
        (z / "type").write_text(kind)
    front("com.android.chrome")
    adb_devices("127.0.0.1:37011\tdevice")


def adb_devices(*lines: str) -> None:
    (T / "adb_devices").write_text("".join(f"{ln}\n" for ln in lines))


def tearDownModule() -> None:
    subprocess.run(["pkill", "-f", "trycloudflare|sleep 300|fake-ready"], check=False, capture_output=True)
    shutil.rmtree(T, ignore_errors=True)


def front(pkg: str) -> None:
    (T / "front").write_text(pkg)


def wait_until(ok: Callable[[], bool], seconds: float = 10) -> bool:
    deadline = time.monotonic() + seconds
    while not ok():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.2)
    return True


def calls() -> str:
    return LOG.read_text() if LOG.exists() else ""


from phonekit import __main__ as bridge_main
from phonekit import (
    actions,
    appnames,
    approvals,
    audit,
    config,
    core,
    devtest,
    jobs,
    mcp,
    oauth,
    server,
    spool,
    system,
    terminal,
    tunnel,
    watch,
    xos,
)
from phonekit.__main__ import main as cli


def configure(toml: str = "") -> None:
    config.private_dir(config.BRIDGE)
    config.CONFIG_FILE.write_text(toml)
    config.settings.cache_clear()


class Base(unittest.TestCase):
    def setUp(self) -> None:
        configure("[approvals]\nwait_seconds = 1\n")
        LOG.write_text("")
        front("com.android.chrome")
        oauth.FAILURES._hits.clear()
        shutil.rmtree(approvals.DIR, ignore_errors=True)
        appnames.CACHE.unlink(missing_ok=True)


class Reports(Base):
    def test_status(self) -> None:
        r = core.call("local", "status")
        self.assertEqual(r.code, 0)
        self.assertIn("Battery: 81%, discharging", r.text)
        self.assertIn("Memory: 5.5 GB free of 11.0 GB", r.text)
        self.assertIn("Hottest sensor: 47.8 C (battery)  Hot", r.text)
        self.assertIn("In front: com.android.chrome", r.text)

    def test_apps_filter(self) -> None:
        self.assertIn("com.whatsapp", core.call("local", "apps", {"filter": "whats"}).text)

    def test_screen_text_and_tap_text(self) -> None:
        txt = core.call("local", "screen_text").text
        self.assertIn("* (980,2250) Send", txt)
        self.assertIn("  (540,550) Hello there", txt)
        self.assertEqual(core.call("local", "tap_text", {"text": "send"}).code, 0)
        self.assertIn("shell input tap 980 2250", calls())

    def test_screenshot_saved_in_sandbox_not_git(self) -> None:
        r = core.call("local", "screenshot")
        self.assertEqual(r.code, 0, r.text)
        self.assertTrue(r.image.startswith(b"\x89PNG") or r.mime == "image/jpeg")
        self.assertEqual(len(list((ROOTFS / "root/phone/screens").iterdir())), 1)
        self.assertIn("screens/", (KIT / "templates/.gitignore").read_text())


class Controls(Base):
    def test_dnd_and_brightness(self) -> None:
        core.call("local", "dnd", {"mode": "on"})
        core.call("local", "brightness", {"level": 120})
        self.assertIn("shell cmd notification set_dnd on", calls())
        self.assertIn("shell settings put system screen_brightness 120", calls())

    def test_bad_values_refused_before_anything_runs(self) -> None:
        self.assertEqual(core.call("local", "dnd", {"mode": "loud"}).code, 1)
        self.assertEqual(core.call("local", "tap", {"x": -5, "y": 1}).code, 1)
        self.assertEqual(core.call("local", "key", {"key": "power; reboot"}).code, 1)
        self.assertEqual(core.call("local", "open_app", {"package": "com.x; rm -rf /"}).code, 1)
        self.assertNotIn("adb", calls())

    def test_type_text_is_quoted_for_the_device_shell(self) -> None:
        core.call("local", "type_text", {"text": "it's 50% off; ok"})
        self.assertIn("""shell input text 'it'"'"'s%s50\\%%soff;%sok'""", calls())

    def test_open_chat_never_sends_and_masks_number(self) -> None:
        r = core.call("local", "open_chat", {"number": "+20 100 123 4567", "draft": "On my way"})
        self.assertIn("Nothing was sent", r.text)
        self.assertIn("am start -a android.intent.action.VIEW -d https://wa.me/201001234567?text=On%20my%20way "
                      "-p com.whatsapp", calls())
        last = audit.tail(1)[0]
        self.assertEqual(last["args"], {"number": "<number ending 67>", "draft": "<9 characters>", "app": "whatsapp"})
        self.assertNotIn("1001234567", (ROOTFS / "root/phone/.phone/actions.txt").read_text())

    def test_open_app_goes_through_adb(self) -> None:
        """Termux's own am can't resolve other apps' start screens on newer Android; the adb shell can."""
        r = core.call("local", "open_app", {"package": "org.telegram.messenger"})
        self.assertEqual(r.code, 0)
        self.assertTrue(r.text.startswith("Done: org.telegram.messenger is in front."), r.text)
        self.assertIn("am start -n org.telegram.messenger/org.telegram.ui.LaunchActivity", calls())
        self.assertNotIn("\nam start", calls())  # not Termux's own am
        r = core.call("local", "open_app", {"package": "com.example.nothing"})
        self.assertIn("no start screen", r.text)

    def test_open_app_without_adb_uses_termux_am(self) -> None:
        adb_devices()
        self.addCleanup(adb_devices, "127.0.0.1:37011\tdevice")
        with mock.patch.object(system.Adb, "_candidates", return_value=iter(())):
            system.Adb._serial = None
            r = core.call("local", "open_app", {"package": "org.telegram.messenger"})
        self.assertEqual(r.code, 0, r.text)
        self.assertIn("am start -a android.intent.action.MAIN", calls())

    def test_blocked_apps(self) -> None:
        self.assertIn("blocked list", core.call("local", "open_app", {"package": "com.mybank.app"}).text)
        front("com.mybank.app")
        for name, args in (("screenshot", {}), ("screen_text", {}), ("tap", {"x": 1, "y": 1})):
            r = core.call("local", name, args)
            self.assertEqual(r.code, 1)
            self.assertIn("blocked list", r.text)
        self.assertNotIn("screencap", calls())
        self.assertNotIn("input tap", calls())


class Policy(Base):
    def test_deny_hides_and_refuses(self) -> None:
        names = {a.name for a in core.visible("mcp")}
        self.assertIn("status", names)
        configure('[mcp]\njob = "deny"\n')
        names = {a.name for a in core.visible("mcp")}
        self.assertNotIn("term_run", names)
        self.assertIn("turned off", core.call("mcp", "term_run", {"text": "hi"}).text)

    def test_bad_level_fails_loudly(self) -> None:
        configure('[mcp]\ncontrol = "yes please"\n')
        with self.assertRaises(ValueError):
            config.settings()

    def test_isolated_by_default(self) -> None:
        self.assertIn("--isolated", config.distro_login("true"))
        configure("[sandbox]\nisolated = false\n")
        self.assertNotIn("--isolated", config.distro_login("true"))
        self.assertIn("isolated sandbox", core.call("mcp", "job_start", {"command": "true"}).text)


class OkStep(Base):
    def owner(self, allow: bool, after: float = 0.2) -> threading.Thread:
        def press() -> None:
            deadline = time.time() + 5
            while time.time() < deadline:
                if pending := approvals.pending():
                    time.sleep(after)
                    cli(["approve" if allow else "deny", pending[0].id])
                    return
                time.sleep(0.05)
        t = threading.Thread(target=press)
        t.start()
        return t

    def test_allow_runs_once(self) -> None:
        configure("[approvals]\nwait_seconds = 5\n")
        t = self.owner(allow=True)
        r = core.call("mcp", "dnd", {"mode": "priority"})
        t.join()
        self.assertEqual(r.code, 0, r.text)
        self.assertIn("set_dnd priority", calls())
        self.assertIn("--button1 Allow", calls())
        self.assertRegex(calls(), r"phonekit approve [0-9a-f]{6}")

    def test_allow_button_works_without_termux_setup(self) -> None:
        """Termux runs a button's command with a bare environment: no PATH, no termux-exec."""
        req = approvals.ask("mcp", "tap", {"x": 1, "y": 2}, "Tap (x 1, y 2)")
        line = system.bridge_cmd("approve", req.id)
        subprocess.run(["/bin/sh", "-c", line], env={}, check=True, timeout=30)
        self.assertEqual(approvals.load(req.id).state, "approved")
        self.assertIn(f"{req.id} Tap (x 1, y 2): approved", (config.BRIDGE / "buttons.log").read_text())

    def test_approvals_off_runs_without_asking_but_keeps_the_limits(self) -> None:
        self.addCleanup(config.ASK_OFF.unlink, missing_ok=True)
        with redirect_stdout(io.StringIO()):
            cli(["approvals", "off"])
        r = core.call("mcp", "dnd", {"mode": "priority"})
        self.assertEqual(r.code, 0, r.text)
        self.assertIn("set_dnd priority", calls())
        self.assertEqual(approvals.pending(), [])
        for _ in range(50):  # the quiet activity notice is posted on its own thread
            if "--id pk-activity" in calls():
                break
            time.sleep(0.05)
        self.assertRegex(calls(), r"--id pk-activity --title Claude ran .*--priority low")
        self.assertNotIn("Allow", calls())
        self.assertIn("blocked list", core.call("mcp", "open_app", {"package": "com.mybank.app"}).text)
        self.assertEqual(core.call("mcp", "claude_send", {"text": "hi"}).code, 1)  # "deny" still holds
        self.assertIn("approvals", [e["action"] for e in audit.tail(20)])
        with redirect_stdout(io.StringIO()) as out:
            cli(["approvals", "on"])
        self.assertIn("Approvals are on", out.getvalue())
        configure("[approvals]\nwait_seconds = 0\n")
        self.assertIn("Waiting for the owner's OK", core.call("mcp", "tap", {"x": 1, "y": 1}).text)

    def test_deny_does_nothing(self) -> None:
        configure("[approvals]\nwait_seconds = 5\n")
        t = self.owner(allow=False)
        r = core.call("mcp", "tap", {"x": 5, "y": 5})
        t.join()
        self.assertIn("said no", r.text)
        self.assertNotIn("input tap", calls())

    def test_late_ok_through_approval_check(self) -> None:
        r = core.call("mcp", "key", {"key": "home"})
        self.assertEqual(r.code, 4)
        rid = r.text.split("request ")[1][:6]
        self.assertEqual(core.call("mcp", "approval_check", {"id": rid}).code, 4)
        cli(["approve", rid])
        self.assertIn("local", [e["via"] for e in audit.tail(50)])
        self.assertEqual(core.call("local", "approval_check", {"id": rid}).code, 1)  # other channel can't spend it
        self.assertEqual(core.call("mcp", "approval_check", {"id": rid}).code, 0)
        self.assertIn("KEYCODE_HOME", calls())
        self.assertIn("is used", core.call("mcp", "approval_check", {"id": rid}).text)  # no replay

    def test_requests_are_private_files(self) -> None:
        req = approvals.ask("mcp", "type_text", {"text": "secret"}, "Type text")
        self.assertEqual(oct(req.path.stat().st_mode & 0o777), "0o600")
        self.assertNotIn("secret", calls())  # the notification shows only the masked summary


class Jobs(Base):
    def test_job_runs_reports_and_is_seen_once(self) -> None:
        r = core.call("mcp", "job_list")
        self.assertEqual(r.code, 0)
        configure('[mcp]\njob = "allow"\n')
        r = core.call("mcp", "job_start", {"command": "echo building; echo token=abc >&2; exit 3", "name": "build"})
        jid = r.text.split()[2]
        done = core.call("mcp", "job_wait", {"id": jid, "seconds": 20})
        self.assertIn("failed, exit 3", done.text)
        self.assertIn("building", done.text)
        summary = (ROOTFS / f"root/phone/.phone/jobs/{jid}.md").read_text()
        self.assertIn("exit 3", summary)
        self.assertEqual(summary, (ROOTFS / "root/phone/.phone/last-job.md").read_text())
        note = next(ln for ln in calls().splitlines() if "pk-job-" in ln)
        self.assertIn("Phone job failed: build", note)
        self.assertNotIn("token=abc", note)  # notifications carry name and exit code only
        self.assertIn("--isolated", calls())

    def test_overview_reports_finished_job_once(self) -> None:
        job = jobs.start("tiny", "true")
        for _ in range(100):
            if jobs.get(job.id).state != "running":
                break
            time.sleep(0.1)
        first = core.call("mcp", "overview").text
        self.assertIn("Finished since last look", first)
        self.assertIn(f"{job.id} tiny: done", first)
        self.assertNotIn(f"{job.id} tiny", core.call("mcp", "overview").text)

    def test_change_log_committed_to_sandbox_git(self) -> None:
        repo = ROOTFS / "root/phone"
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        core.call("local", "status")
        self.assertTrue(audit.commit())
        log = subprocess.run(["git", "-C", str(repo), "log", "--format=%an: %s", "--", ".phone"],
                             capture_output=True, text=True, check=True).stdout
        self.assertIn("Phone bridge: Phone actions and job results", log)


class Terminals(Base):
    def setUp(self) -> None:
        super().setUp()
        for f in T.glob("tmux.*"):
            f.unlink()

    def test_claude_in_one_call_then_type_and_read_back(self) -> None:
        r = core.call("mcp", "term_start", {"where": "claude"}, approved=True)
        self.assertIn("tmux attach -t pk-claude", r.text)
        self.assertRegex(calls(), r"tmux new-session -d -s pk-claude .*--isolated .*claude \$s; exec bash -i")
        r = core.call("mcp", "term_run", {"text": "list files", "wait": 0}, approved=True)
        self.assertIn("tmux send-keys -t =pk-claude: -l -- list files", calls())
        self.assertIn("tmux send-keys -t =pk-claude: Enter", calls())
        self.assertIn("list files", r.text)  # read back from the terminal, not assumed
        self.assertEqual(core.call("mcp", "term_keys", {"keys": ["1", "enter"], "wait": 0}, approved=True).code, 0)
        self.assertEqual(core.call("mcp", "term_keys", {"keys": ["rm -rf"]}, approved=True).code, 1)
        cli(["kill"])
        self.assertIn("tmux kill-session -t =pk-claude", calls())

    def test_termux_terminals_only_while_the_owner_has_them_on(self) -> None:
        r = core.call("mcp", "term_start", {"where": "termux"}, approved=True)
        self.assertEqual(r.code, 1)
        self.assertIn("phone-bridge termux-terminal on", r.text)
        self.assertNotIn("new-session", calls())
        with redirect_stdout(io.StringIO()):
            cli(["termux-terminal", "on"])
        self.addCleanup(lambda: configure("[approvals]\nwait_seconds = 1\n"))
        r = core.call("mcp", "term_start", {"where": "termux"}, approved=True)
        self.assertIn("stays open when the bridge restarts", r.text)
        self.assertRegex(calls(), r"tmux new-session -d -s pk-termux -x 120 -y 40\n")  # Termux's own shell
        self.assertIn("phone-bridge doctor", core.call("mcp", "term_run", {"text": "phone-bridge doctor", "wait": 0},
                                                       approved=True).text)
        for where, name in (("ubuntu", "termux-x"), ("termux", "logs")):
            self.assertEqual(core.call("local", "term_start", {"where": where, "name": name}).code, 1)
        self.assertEqual(audit.tail(1)[0]["action"], "term_start")
        with redirect_stdout(io.StringIO()):
            cli(["termux-terminal", "off"])
        self.assertIn("tmux kill-session -t =pk-termux", calls())
        core.call("local", "term_start", {"where": "ubuntu"})
        (T / "tmux.pk-termux").write_text("left over\n")
        r = core.call("local", "term_read", {"name": "termux"})
        self.assertIn("turned off", r.text)

    def test_reading_needs_no_ok_but_typing_does(self) -> None:
        configure("[approvals]\nwait_seconds = 0\n")
        core.call("mcp", "term_start", {"where": "ubuntu"})  # asks first: not started
        self.assertNotIn("new-session", calls())
        core.call("local", "term_start", {"where": "ubuntu"})
        self.assertEqual(core.call("mcp", "term_read").code, 0)
        self.assertEqual(core.call("mcp", "term_run", {"text": "x"}).code, 4)

    def test_missing_session_and_missing_tmux(self) -> None:
        r = core.call("local", "term_read", {"name": "nope"})
        self.assertEqual(r.code, 1)
        self.assertIn("None is running", r.text)
        with mock.patch.object(terminal, "has", return_value=False):
            self.assertIn("pkg install tmux", core.call("local", "term_start", {"where": "ubuntu"}).text)
        core.call("local", "term_start", {"where": "ubuntu"})
        core.call("local", "term_start", {"where": "claude"})
        self.assertIn("Say which terminal. Running: claude, ubuntu", core.call("local", "term_read").text)


class Scenarios(Base):
    """What happens on a real phone: each case must end in an honest Done, Sent or Failed."""

    def flag(self, name: str, text: str = "") -> None:
        (T / name).write_text(text)
        self.addCleanup((T / name).unlink, missing_ok=True)

    def reset_adb(self) -> None:
        if system.Adb._sh:
            system.Adb._sh.close()
        system.Adb._sh = system.Adb._serial = None

    def test_adb_disconnected(self) -> None:
        self.reset_adb()
        adb_devices()
        self.addCleanup(adb_devices, "127.0.0.1:37011\tdevice")
        self.addCleanup(self.reset_adb)
        with mock.patch.object(system.Adb, "_candidates", return_value=iter(())):
            r = core.call("local", "tap", {"x": 1, "y": 1})
        self.assertEqual(r.code, 1)
        self.assertRegex(r.text, r"^Failed: Can't reach the phone over wireless debugging")

    def test_screen_off_and_locked(self) -> None:
        self.flag("screen", "off")
        r = core.call("local", "tap", {"x": 1, "y": 1})
        self.assertIn("Failed: the screen is off", r.text)
        self.assertNotIn("input tap", calls())
        self.assertEqual(core.call("local", "key", {"key": "wakeup"}).code, 0)
        self.flag("screen", "locked")
        self.assertIn("never enters the PIN", core.call("local", "screenshot").text)

    def test_app_not_installed_or_blocked(self) -> None:
        self.assertIn("no start screen", core.call("local", "open_app", {"package": "com.example.nothing"}).text)
        self.assertIn("blocked list", core.call("local", "open_app", {"package": "com.mybank.app"}).text)

    def test_slow_launch_then_one_that_never_shows(self) -> None:
        self.flag("launch_delay", "1.5")
        r = core.call("local", "open_app", {"package": "org.telegram.messenger"})
        self.assertTrue(r.text.startswith("Done: org.telegram.messenger is in front."), r.text)
        self.flag("launch_never")
        r = core.call("local", "open_app", {"package": "com.android.chrome"})
        self.assertIn("Sent, not confirmed", r.text)

    def test_typing_into_termux_or_with_no_field(self) -> None:
        front("com.termux")
        self.assertIn("use term_run", core.call("local", "type_text", {"text": "ls"}).text)
        front("com.android.chrome")
        self.flag("no_keyboard")
        self.assertIn("No keyboard is up", core.call("local", "type_text", {"text": "hi"}).text)

    def test_input_refused_is_reported(self) -> None:
        self.flag("input_fails")
        r = core.call("local", "swipe", {"x1": 1, "y1": 1, "x2": 2, "y2": 2})
        self.assertEqual(r.code, 1)
        self.assertIn("failed on the phone", r.text)

    def test_screenshot_comes_back_as_a_small_picture(self) -> None:
        big = io.BytesIO()
        __import__("PIL.Image").Image.new("RGB", (1080, 2400), "white").save(big, "PNG")
        with mock.patch.object(system.Adb, "exec_out", return_value=big.getvalue()):
            r = core.call("local", "screenshot")
        self.assertEqual(r.mime, "image/jpeg")
        self.assertEqual(__import__("PIL.Image").Image.open(io.BytesIO(r.image)).size, (720, 1600))
        r = core.call("local", "tap", {"x": 5, "y": 5, "screenshot": True})
        self.assertIsNotNone(r.image)
        self.assertIn("Screenshot after", r.text)

    def test_screenshot_failed(self) -> None:
        self.flag("screencap_empty")
        self.assertIn("Failed: The screenshot came back empty", core.call("local", "screenshot").text)

    def test_adb_shell_reopens_after_dying_and_after_a_stuck_command(self) -> None:
        system.Adb.shell("true")
        system.Adb._sh.close()
        self.assertEqual(core.call("local", "tap", {"x": 2, "y": 2}).code, 0)
        with self.assertRaises(system.PhoneError):
            system.Adb.shell("sleep", "5", timeout=0.5)
        self.assertEqual(core.call("local", "tap", {"x": 3, "y": 3}).code, 0)
        self.reset_adb()
        self.flag("shell_dies")
        self.assertIn("keeps closing", core.call("local", "tap", {"x": 4, "y": 4}).text)

    def test_concurrent_calls_get_their_own_answers(self) -> None:
        with ThreadPoolExecutor(8) as pool:
            out = list(pool.map(lambda i: core.call("local", "tap", {"x": i, "y": i}), range(16)))
        for i, r in enumerate(out):
            self.assertEqual(r.code, 0)
            self.assertIn(f"tap at {i},{i}", r.text)
        self.assertEqual(calls().count("shell input tap"), 16)

    def test_failing_notification_never_blocks_a_call(self) -> None:
        self.flag("notify_fail")
        configure("[approvals]\nwait_seconds = 0\n")
        started = time.monotonic()
        self.assertEqual(core.call("mcp", "tap", {"x": 1, "y": 1}).code, 4)
        self.assertLess(time.monotonic() - started, 5)

    def test_doctor_runs_every_live_path(self) -> None:
        for f in T.glob("tmux.*"):
            f.unlink()
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli(["doctor"])
        out = buf.getvalue()
        for label in ("adb shell", "screenshot", "keys", "tmux terminal", "termux-api", "stays awake"):
            self.assertRegex(out, rf"PASS  {label}\s+\d+ ms")
        self.assertEqual(code, 1)  # the bridge daemon isn't running here
        self.assertNotIn("trycloudflare", out)
        self.flag("optimized")
        with redirect_stdout(io.StringIO()) as buf:
            cli(["doctor"])
        self.assertIn("FAIL  stays awake", buf.getvalue())


class Spool(Base):
    req = ROOTFS / "root/.phone-bridge/req"
    res = ROOTFS / "root/.phone-bridge/res"

    def ask(self, *argv: str) -> tuple[int, str]:
        rid = secrets.token_hex(4)
        self.req.mkdir(parents=True, exist_ok=True)
        (self.req / f"{rid}.req").write_bytes(b"".join(a.encode() + b"\0" for a in argv))
        with ThreadPoolExecutor(1) as pool:
            spool.poll_once(pool)
        return int((self.res / f"{rid}.rc").read_text()), (self.res / f"{rid}.out").read_text()

    def test_round_trip_and_cli_words(self) -> None:
        code, out = self.ask("dnd", "alarms")
        self.assertEqual(code, 0)
        self.assertIn("Do Not Disturb: alarms", out)
        code, out = self.ask("open-chat", "+201001234567", "--draft", "hi")
        self.assertEqual(code, 0, out)
        code, out = self.ask("help")
        self.assertIn("job-start", out)
        self.assertNotIn("claude-send", out)

    def test_planted_link_is_never_written_through(self) -> None:
        outside = T / "outside"
        outside.mkdir()
        shutil.rmtree(self.res, ignore_errors=True)
        self.res.symlink_to(outside)
        try:
            with self.assertRaises(OSError):
                self.ask("status")
            self.assertEqual(list(outside.iterdir()), [])
        finally:
            self.res.unlink()

    def test_client_end_to_end(self) -> None:
        stop = threading.Event()
        t = threading.Thread(target=spool.serve, args=(stop, 0.05))
        t.start()
        try:
            env = {**os.environ, "PHONE_SPOOL": str(ROOTFS / "root/.phone-bridge")}
            p = subprocess.run(["bash", str(KIT / "bridge/phone"), "status"], capture_output=True, text=True,
                               env=env, timeout=30, check=False)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertIn("Battery: 81%", p.stdout)
            p = subprocess.run(["bash", str(KIT / "bridge/phone"), "tap", "nope", "1"], capture_output=True,
                               text=True, env=env, timeout=30, check=False)
            self.assertEqual(p.returncode, 1)
        finally:
            stop.set()
            t.join()


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class Connector(Base):
    @classmethod
    def setUpClass(cls) -> None:
        cls.httpd = server.make_server(0)
        cls.base = f"http://127.0.0.1:{cls.httpd.server_port}"
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        cls.open = urllib.request.build_opener(NoRedirect).open

    @classmethod
    def tearDownClass(cls) -> None:
        cls.httpd.shutdown()

    def setUp(self) -> None:
        super().setUp()
        (config.BRIDGE / "public_url").write_text(self.base)
        oauth.revoke_all()

    def http(self, method: str, path: str, data: bytes | None = None, headers: dict | None = None):
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=headers or {})
        try:
            r = self.open(req, timeout=20)
        except urllib.error.HTTPError as e:
            r = e
        return r.status, dict(r.headers), r.read()

    def post_json(self, path: str, body: dict, token: str | None = None, **h):
        headers = {"Content-Type": "application/json", **({"Authorization": f"Bearer {token}"} if token else {}), **h}
        s, hd, b = self.http("POST", path, json.dumps(body).encode(), headers)
        return s, hd, json.loads(b) if b else None

    def post_form(self, path: str, form: dict, **h):
        return self.http("POST", path, urlencode(form).encode(),
                         {"Content-Type": "application/x-www-form-urlencoded", **h})

    def sign_in(self, redirect: str = "https://claude.ai/api/mcp/auth_callback") -> dict:
        s, _, client = self.post_json("/register", {"redirect_uris": [redirect], "client_name": "Claude"})
        self.assertEqual(s, 201)
        verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        q = {"response_type": "code", "client_id": client["client_id"], "redirect_uri": redirect,
             "code_challenge": challenge, "code_challenge_method": "S256", "state": "xyz",
             "resource": f"{self.base}/mcp", "scope": "phone offline_access"}
        s, hd, page = self.http("GET", "/authorize?" + urlencode(q))
        self.assertEqual(s, 200)
        self.assertIn(b"pairing_code", page)
        self.assertIn("frame-ancestors 'none'", hd["Content-Security-Policy"])
        code = oauth.new_pairing_code()
        browser = {"Origin": "null"}  # what a browser sends from a page with Referrer-Policy no-referrer
        s, _, page = self.post_form("/authorize", {**q, "decision": "allow", "pairing_code": "00000000"}, **browser)
        self.assertIn(b"isn&#x27;t right", page)
        s, hd, _ = self.post_form("/authorize", {**q, "decision": "allow", "pairing_code": code}, **browser)
        self.assertEqual(s, 302)
        loc = urlsplit(hd["Location"])
        back = parse_qs(loc.query)
        self.assertEqual(f"{loc.scheme}://{loc.netloc}{loc.path}", redirect)
        self.assertEqual(back["state"], ["xyz"])
        form = {"grant_type": "authorization_code", "code": back["code"][0], "redirect_uri": redirect,
                "client_id": client["client_id"], "code_verifier": verifier, "resource": f"{self.base}/mcp"}
        s, hd, body = self.post_form("/token", form)
        self.assertEqual(s, 200, body)
        self.assertEqual(hd["Cache-Control"], "no-store")
        tok = json.loads(body)
        s, _, again = self.post_form("/token", form)
        self.assertEqual(json.loads(again)["error"], "invalid_grant")  # codes are single use
        return {**tok, "client_id": client["client_id"]}

    def test_discovery(self) -> None:
        s, hd, _ = self.post_json("/mcp", {"jsonrpc": "2.0", "id": 1, "method": "ping"})
        self.assertEqual(s, 401)
        self.assertIn(f'resource_metadata="{self.base}/.well-known/oauth-protected-resource"', hd["WWW-Authenticate"])
        _, _, meta = self.http("GET", "/.well-known/oauth-protected-resource")
        self.assertEqual(json.loads(meta)["resource"], f"{self.base}/mcp")
        _, _, meta = self.http("GET", "/.well-known/oauth-authorization-server")
        meta = json.loads(meta)
        self.assertEqual(meta["code_challenge_methods_supported"], ["S256"])
        self.assertEqual(meta["registration_endpoint"], f"{self.base}/register")

    def test_registration_only_for_claude_return_addresses(self) -> None:
        for bad in ("https://evil.example/cb", "http://10.0.0.5/cb", "javascript:alert(1)"):
            s, _, b = self.post_json("/register", {"redirect_uris": [bad]})
            self.assertEqual((s, b["error"]), (400, "invalid_redirect_uri"))
        s, _, _ = self.post_json("/register", {"redirect_uris": ["http://localhost:53682/callback"]})
        self.assertEqual(s, 201)

    def test_full_flow_tools_and_refresh_rotation(self) -> None:
        tok = self.sign_in()
        s, _, init = self.post_json("/mcp", {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                             "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                                                        "clientInfo": {"name": "t", "version": "1"}}},
                                    tok["access_token"])
        self.assertEqual(init["result"]["protocolVersion"], "2025-06-18")
        self.assertIn("overview", init["result"]["instructions"])
        s, _, _ = self.post_json("/mcp", {"jsonrpc": "2.0", "method": "notifications/initialized"},
                                 tok["access_token"])
        self.assertEqual(s, 202)
        _, _, tools = self.post_json("/mcp", {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                                     tok["access_token"])
        by_name = {t["name"]: t for t in tools["result"]["tools"]}
        self.assertTrue(by_name["status"]["annotations"]["readOnlyHint"])
        self.assertTrue(by_name["tap"]["annotations"]["destructiveHint"])
        self.assertNotIn("claude_send", by_name)
        _, _, res = self.post_json("/mcp", {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                                            "params": {"name": "screenshot", "arguments": {}}},
                                   tok["access_token"])
        self.assertIn("Waiting for the owner's OK", res["result"]["content"][0]["text"])  # screen asks first
        _, _, res = self.post_json("/mcp", {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                                            "params": {"name": "status", "arguments": {}}}, tok["access_token"])
        self.assertFalse(res["result"]["isError"])
        _, _, res = self.post_json("/mcp", {"jsonrpc": "2.0", "id": 5, "method": "tools/call",
                                            "params": {"name": "nope", "arguments": {}}}, tok["access_token"])
        self.assertEqual(res["error"]["code"], -32602)
        refresh = {"grant_type": "refresh_token", "refresh_token": tok["refresh_token"], "client_id": tok["client_id"]}
        s, _, new = self.post_form("/token", refresh)
        self.assertEqual(s, 200)
        s, _, again = self.post_form("/token", refresh)
        self.assertEqual(json.loads(again)["error"], "invalid_grant")  # rotated: the old one is spent
        self.assertTrue(oauth.bearer_ok(f"Bearer {json.loads(new)['access_token']}"))

    def test_shared_connection_stays_in_step(self) -> None:
        """cloudflared reuses one connection for many visitors, like here: a refused MCP call with a
        body, then the owner's code on the consent page. An unread body broke the second request."""
        conn = http.client.HTTPConnection("127.0.0.1", self.httpd.server_port, timeout=20)
        try:
            ping = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"})
            conn.request("POST", "/mcp", ping, {"Content-Type": "application/json"})
            r = conn.getresponse()
            r.read()
            self.assertEqual(r.status, 401)
            conn.request("POST", "/nowhere", "x" * 50, {"Content-Type": "text/plain"})
            r = conn.getresponse()
            r.read()
            self.assertEqual(r.status, 404)
            conn.request("POST", "/register", json.dumps({"redirect_uris": ["https://claude.ai/api/mcp/auth_callback"]}),
                         {"Content-Type": "application/json", "Transfer-Encoding": "chunked"}, encode_chunked=True)
            r = conn.getresponse()
            self.assertEqual(r.status, 201, r.read())
            conn.request("GET", "/.well-known/oauth-authorization-server")
            r = conn.getresponse()
            r.read()
            self.assertEqual(r.status, 200)
        finally:
            conn.close()

    def test_pairing_code_locks_after_five_wrong_tries(self) -> None:
        code = oauth.new_pairing_code()
        for _ in range(5):
            self.assertFalse(oauth.check_pairing_code("12345678" if code != "12345678" else "87654321"))
        with self.assertRaises(oauth.OAuthError):
            oauth.check_pairing_code(code)

    def test_kill_switch_signs_everyone_out(self) -> None:
        tok = self.sign_in()
        self.assertTrue(oauth.bearer_ok(f"Bearer {tok['access_token']}"))
        cli(["kill"])
        self.assertFalse(oauth.bearer_ok(f"Bearer {tok['access_token']}"))
        self.assertIn("Phone bridge switched off", calls())

    def test_job_start_answers_while_the_phone_stalls(self) -> None:
        """The tunnel gives up on slow answers (Bad Gateway): a job that needs the owner's OK must come back
        "waiting" quickly, even when the Allow notification itself hangs, and the connection must stay usable."""
        configure("[approvals]\nwait_seconds = 45\n")
        (T / "notify_hang").touch()
        self.addCleanup((T / "notify_hang").unlink)
        with mock.patch.object(core, "MCP_MAX_WAIT", 1):
            fixed = oauth.new_static_token()
            conn = http.client.HTTPConnection("127.0.0.1", self.httpd.server_port, timeout=20)
            self.addCleanup(conn.close)
            head = {"Authorization": f"Bearer {fixed}", "Content-Type": "application/json"}

            def rpc(method: str, params: dict) -> dict:
                conn.request("POST", "/mcp", json.dumps({"jsonrpc": "2.0", "id": 1, "method": method,
                                                         "params": params}), head)
                return json.loads(conn.getresponse().read())

            began = time.monotonic()
            res = rpc("tools/call", {"name": "job_start", "arguments": {"command": "echo ok; uname -m"}})
            self.assertLess(time.monotonic() - began, 5)
            text = res["result"]["content"][0]["text"]
            self.assertIn("Waiting for the owner's OK", text)
            rid = re.search(r"request ([0-9a-f]{6})", text)[1]
            approvals.decide(rid, allow=True)
            res = rpc("tools/call", {"name": "approval_check", "arguments": {"id": rid}})
            self.assertIn("Started job", res["result"]["content"][0]["text"])
            began = time.monotonic()
            res = rpc("tools/call", {"name": "overview", "arguments": {}})  # still answers after the stall
            self.assertLess(time.monotonic() - began, 5)
            self.assertIn("Battery: 81%", res["result"]["content"][0]["text"])

    def test_a_dropped_connection_mid_call_leaves_the_bridge_answering(self) -> None:
        """The tunnel can drop while a request is half sent; the next one must still work."""
        with socket.create_connection(("127.0.0.1", self.httpd.server_port)) as raw:
            raw.sendall(b"POST /mcp HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\n"
                        b"Content-Length: 500\r\n\r\n{\"jsonrpc\"")
        tok = self.sign_in()["access_token"]
        s, _, body = self.post_json("/mcp", {"jsonrpc": "2.0", "id": 1, "method": "ping"}, tok)
        self.assertEqual((s, body["result"]), (200, {}))

    def test_a_crashing_tool_still_answers(self) -> None:
        fixed = oauth.new_static_token()
        broken = dataclasses.replace(actions.REGISTRY["status"], fn=mock.Mock(side_effect=RuntimeError("boom")))
        with mock.patch.dict(actions.REGISTRY, status=broken):
            s, _, b = self.post_json("/mcp", {"jsonrpc": "2.0", "id": 7, "method": "tools/call",
                                              "params": {"name": "status", "arguments": {}}}, fixed)
        self.assertEqual((s, b["id"], b["error"]["code"]), (200, 7, -32603))
        self.assertIn("RuntimeError: boom", (config.BRIDGE / "serve.log").read_text())

    def test_fixed_token_origin_and_rate_limit(self) -> None:
        fixed = oauth.new_static_token()
        s, _, b = self.post_json("/mcp", {"jsonrpc": "2.0", "id": 1, "method": "ping"}, fixed)
        self.assertEqual((s, b["result"]), (200, {}))
        s, _, _ = self.post_json("/mcp", {"jsonrpc": "2.0", "id": 1, "method": "ping"}, fixed,
                                 Origin="https://evil.example")
        self.assertEqual(s, 403)
        s, _, _ = self.post_json("/mcp", {"jsonrpc": "2.0", "id": 1, "method": "ping"}, fixed, Origin="null")
        self.assertEqual(s, 403)  # only the consent form may come from an opaque origin
        s, _, b = self.post_json("/mcp", [{"jsonrpc": "2.0", "id": 1, "method": "ping"}], fixed)
        self.assertEqual(b["error"]["code"], -32600)
        for _ in range(20):
            self.post_json("/mcp", {"jsonrpc": "2.0", "id": 1, "method": "ping"}, "wrong")
        s, _, _ = self.post_json("/mcp", {"jsonrpc": "2.0", "id": 1, "method": "ping"}, fixed)
        self.assertEqual(s, 429)

    def test_secrets_stored_as_hashes_only(self) -> None:
        tok = self.sign_in()
        stored = (config.BRIDGE / "oauth.json").read_text()
        self.assertNotIn(tok["access_token"], stored)
        self.assertNotIn(tok["refresh_token"], stored)
        self.assertEqual(oct((config.BRIDGE / "oauth.json").stat().st_mode & 0o777), "0o600")
        self.assertNotIn("code=", (config.BRIDGE / "server.log").read_text())


class Tunnel(Base):
    def test_quick_tunnel_address_and_stop(self) -> None:
        url = tunnel.start("quick", wait=10)
        self.assertEqual(url, "https://quiet-fox-bright.trycloudflare.com")
        self.assertEqual(server.base_url(), url)
        self.assertIn("cloudflared tunnel --no-autoupdate --protocol http2 --url http://127.0.0.1:8765", calls())
        self.assertTrue(tunnel.stop())
        self.assertIsNone(tunnel.running())

    def test_address_only_once_cloudflare_routes_to_it(self) -> None:
        with mock.patch.dict(os.environ, FAKE_NO_REGISTER="1"), self.assertRaises(system.PhoneError):
            tunnel.start("quick", wait=2)
        self.assertIsNone(tunnel.running())

    def test_check_hides_address_and_code(self) -> None:
        tunnel.start("quick", wait=10)
        try:
            buf = io.StringIO()
            with mock.patch.object(bridge_main, "_probe", return_value="200"), redirect_stdout(buf):
                bridge_main._check_connector()
            out = buf.getvalue()
            self.assertIn("4 live connection(s) to Cloudflare", out)
            self.assertIn("public address: 200 / 200", out)
            self.assertNotIn("trycloudflare", out)
        finally:
            tunnel.stop()

    def test_named_tunnel_needs_its_address(self) -> None:
        from phonekit.system import PhoneError
        with self.assertRaises(PhoneError):
            tunnel.start("named")


class Watchdog(Base):
    """The tunnel's address must outlive network drops: the watchdog never stops cloudflared over errors."""

    def setUp(self) -> None:
        super().setUp()
        configure("[watch]\nnotify_after = 3\n")
        tunnel.start("quick", wait=10)
        self.restarts: list[int] = []
        self.alive = True
        self.answers: list[int | None] = []
        self.w = watch.Watch(daemon_alive=lambda: self.alive, start_daemon=lambda: self.restarts.append(1),
                             check=lambda url: self.answers.pop(0))
        LOG.write_text("")

    def tearDown(self) -> None:
        tunnel.stop()

    def notices(self) -> list[str]:
        return [ln for ln in calls().splitlines() if ln.startswith("notify") and "pk-tunnel" in ln]

    def test_a_dead_bridge_restarts_and_the_tunnel_stays(self) -> None:
        pid, self.alive, self.answers = tunnel.running(), False, [200]
        self.assertEqual(self.w.tick(), "bridge restarted")
        self.assertEqual(self.restarts, [1])
        self.assertEqual(tunnel.running(), pid)

    def test_a_dead_address_is_reported_once_and_cloudflared_is_left_alone(self) -> None:
        pid = tunnel.running()
        self.answers = [530, None, 530, 530, 530, 200]
        for _ in range(5):
            self.w.tick()
        self.assertEqual(tunnel.running(), pid, "a network drop must never cost the address")
        self.assertNotIn("cloudflared tunnel", calls())
        self.assertEqual(len(self.notices()), 1)
        self.assertIn("unreachable", self.notices()[0])
        self.assertEqual(self.w.tick(), "ok")
        self.assertIn("is back", self.notices()[-1])
        self.assertNotIn("trycloudflare", calls())

    def test_a_gone_tunnel_gets_a_new_one_and_a_notice_without_the_address(self) -> None:
        tunnel.stop()
        self.assertIn("new quick tunnel", self.w.tick())
        self.assertTrue(tunnel.running())
        self.assertIn("new address", self.notices()[0])
        self.assertNotIn("trycloudflare", "".join(self.notices()))

    def test_new_tunnel_only_when_the_owner_asked_for_it(self) -> None:
        configure("[watch]\nnotify_after = 1\nnew_tunnel_after = 2\n")
        pid, self.answers = tunnel.running(), [530, 530]
        self.w.tick()
        self.assertEqual(tunnel.running(), pid)
        self.assertIn("new quick tunnel", self.w.tick())
        self.assertNotEqual(tunnel.running(), pid)

    def test_a_tunnel_cut_off_from_cloudflare_is_restarted_when_its_address_stays(self) -> None:
        tunnel.stop()
        configure("[server]\ntunnel = \"named\"\npublic_url = \"https://phone.example.com\"\n"
                  "tunnel_name = \"phone-kit\"\n\n[watch]\nnotify_after = 3\n")
        tunnel.start("named", wait=10)
        self.assertTrue(wait_until(lambda: tunnel.ready() == 4), "cloudflared's /ready page answers")
        pid, self.answers = tunnel.running(), [502, 502]
        (T / "ready").write_text("0")
        try:
            self.assertIn("no connection to Cloudflare (1 in a row)", self.w.tick())
            self.assertEqual(tunnel.running(), pid, "one round can be a blip")
            self.assertIn("tunnel restarted", self.w.tick())
            self.assertNotEqual(tunnel.running(), pid)
            self.assertIn("The address is the same", self.notices()[-1])
        finally:
            (T / "ready").unlink()

    def test_a_named_tunnel_whose_address_is_dead_is_restarted_though_cloudflare_counts_links(self) -> None:
        """Half-open links: cloudflared still counts its 4 connections while the address answers 530."""
        tunnel.stop()
        configure("[server]\ntunnel = \"named\"\npublic_url = \"https://phone.example.com\"\n"
                  "tunnel_name = \"phone-kit\"\n\n[watch]\nnotify_after = 3\n")
        tunnel.start("named", wait=10)
        self.assertTrue(wait_until(lambda: tunnel.ready() == 4))
        pid, self.answers = tunnel.running(), [530, 530]
        self.assertIn("(1 in a row)", self.w.tick())
        self.assertEqual(tunnel.running(), pid, "one round can be a blip")
        self.assertIn("tunnel restarted", self.w.tick())
        self.assertNotEqual(tunnel.running(), pid)

    def test_a_round_that_comes_minutes_late_is_logged_as_the_phone_pausing_termux(self) -> None:
        now = [1000.0]
        self.w.clock, self.answers = (lambda: now[0]), [200, 200, 200]
        self.assertEqual(self.w.tick(), "ok")
        now[0] += 60
        self.assertEqual(self.w.tick(), "ok", "a round a minute later is on time")
        now[0] += 600
        self.assertIn(f"{watch.PAUSED} for 10 min", self.w.tick())

    def test_doctor_fails_stays_awake_when_the_phone_paused_termux_today(self) -> None:
        log = T / "watch.log"
        old = "2000-01-01 00:00:00 the phone paused Termux for 9 min in the background\n"
        log.write_text(old)
        self.assertEqual(watch.pauses(log), 0, "only recent pauses count")
        log.write_text(old + f"{time.strftime('%Y-%m-%d %H:%M:%S')} {watch.PAUSED} for 6 min in the background\n")
        self.assertEqual(watch.pauses(log), 1)
        with (mock.patch.object(bridge_main, "WATCH_LOG", log), mock.patch.object(watch, "probe", return_value=200),
              redirect_stdout(io.StringIO()) as buf):
            cli(["doctor"])
        self.assertRegex(buf.getvalue(), r"FAIL  stays awake.*froze Termux in the background 1 time")
        self.assertIn("Keep Termux running", buf.getvalue())

    def test_a_dead_cloudflared_started_by_the_watchdog_is_seen_as_dead(self) -> None:
        """Once the watchdog starts cloudflared it's its child: dead, it lingers as a zombie, which a
        plain kill(pid, 0) takes for alive, so the tunnel would never be restarted again."""
        tunnel.stop()
        self.w.tick()  # starts it, as the watchdog's own child
        pid = tunnel.running()
        os.killpg(pid, signal.SIGKILL)
        time.sleep(0.3)
        self.assertIsNone(tunnel.running())
        self.assertIn("The tunnel process had stopped", self.w.tick())
        self.assertTrue(tunnel.running())

    def test_boot_file(self) -> None:
        with mock.patch.object(bridge_main, "BOOT_FILE", T / "boot/phone-bridge"), redirect_stdout(io.StringIO()):
            self.assertEqual(cli(["boot", "on"]), 0)
            body = (T / "boot/phone-bridge").read_text()
            self.assertIn("termux-wake-lock", body)
            self.assertIn("phone-bridge start --mcp", body)
            self.assertEqual(cli(["boot", "off"]), 0)
        self.assertFalse((T / "boot/phone-bridge").exists())

    def test_doctor_shows_a_dead_address_by_its_status_only(self) -> None:
        with mock.patch.object(watch, "probe", return_value=530), redirect_stdout(io.StringIO()) as buf:
            cli(["doctor"])
        self.assertIn("FAIL  public address", buf.getvalue())
        self.assertIn("answers 530", buf.getvalue())
        self.assertNotIn("trycloudflare", buf.getvalue())


class NamedTunnel(Base):
    """A fixed address on the owner's own domain: one hostname, nothing else on the domain touched."""

    def setUp(self) -> None:
        super().setUp()
        self.home = T / "home"
        shutil.rmtree(self.home, ignore_errors=True)
        (self.home / ".cloudflared").mkdir(parents=True)
        configure("[server]\nport = 8765\n\n[watch]\nnotify_after = 5\n")

    def named(self, *argv: str) -> tuple[int, str]:
        with mock.patch.dict(os.environ, HOME=str(self.home)), redirect_stdout(io.StringIO()) as out:
            return cli(["named", *argv]), out.getvalue()

    def test_needs_the_owners_cloudflare_sign_in_first(self) -> None:
        with mock.patch.dict(os.environ, HOME=str(self.home)), redirect_stdout(io.StringIO()), \
                mock.patch("sys.stderr", io.StringIO()) as err:
            self.assertEqual(cli(["named", "phone.example.com"]), 1)
        self.assertIn("cloudflared tunnel login", err.getvalue())

    def test_one_hostname_routed_and_the_rest_of_the_config_kept(self) -> None:
        (self.home / ".cloudflared/cert.pem").write_text("x")
        code, out = self.named("phone.example.com")
        self.assertEqual(code, 0, out)
        self.assertIn("cloudflared tunnel create phone-kit", calls())
        self.assertIn("cloudflared tunnel route dns phone-kit phone.example.com", calls())
        self.assertNotIn("overwrite", calls())
        cfg = config.settings()
        self.assertEqual((cfg["server"]["tunnel"], cfg["watch"]["notify_after"]), ("named", 5))
        self.assertEqual(server.base_url(), "https://phone.example.com")
        tunnel.start("named")
        try:
            self.assertIn("--protocol http2 run --url http://127.0.0.1:8765 phone-kit", calls())
        finally:
            tunnel.stop()
        self.assertEqual(self.named("off")[0], 0)
        self.assertNotEqual(server.base_url(), "https://phone.example.com")

    def test_a_taken_hostname_is_left_alone(self) -> None:
        (self.home / ".cloudflared/cert.pem").write_text("x")
        (T / "dns_taken").write_text("")
        try:
            with mock.patch("sys.stderr", io.StringIO()):
                self.assertEqual(self.named("www.example.com")[0], 1)
        finally:
            (T / "dns_taken").unlink()
        self.assertEqual(config.settings()["server"]["tunnel"], "quick")

    def test_rejects_what_isnt_a_hostname(self) -> None:
        (self.home / ".cloudflared/cert.pem").write_text("x")
        with mock.patch("sys.stderr", io.StringIO()):
            self.assertEqual(self.named("example.com; rm -rf ~")[0], 1)


class TokenTunnel(Base):
    """The dashboard way: no cloudflared sign-in on the phone, the token kept owner-only and never shown."""

    SECRET = base64.b64encode(json.dumps({"a": "acct" * 8, "t": "tunnel-id" * 4, "s": "c2VjcmV0" * 6}).encode()).decode()

    def setUp(self) -> None:
        super().setUp()
        tunnel.forget_token()
        configure("[server]\nport = 8765\n\n[watch]\nnotify_after = 5\n")

    def named(self, *argv: str, pasted: str = "") -> tuple[int, str, str]:
        with mock.patch("sys.stdin", io.StringIO(pasted + "\n")), redirect_stdout(io.StringIO()) as out, \
                mock.patch("sys.stderr", io.StringIO()) as err:
            return cli(["named", *argv]), out.getvalue(), err.getvalue()

    def test_runs_by_token_kept_private_and_never_shown(self) -> None:
        code, out, err = self.named("phone.example.com", "--token",
                                    pasted=f"sudo cloudflared service install {self.SECRET}")
        self.assertEqual(code, 0, err)
        self.assertEqual(stat.S_IMODE(tunnel.TOKEN.stat().st_mode), 0o600)
        self.assertEqual(server.base_url(), "https://phone.example.com")
        tunnel.start("named")
        try:
            self.assertIn("--protocol http2 run [token in env", calls())
            for seen in (out, err, calls(), tunnel.LOG.read_text(), config.CONFIG_FILE.read_text()):
                self.assertNotIn(self.SECRET[:20], seen)
        finally:
            tunnel.stop()
        self.assertEqual(self.named("off")[0], 0)
        self.assertFalse(tunnel.TOKEN.exists())

    def test_rejects_what_isnt_a_token_without_repeating_it(self) -> None:
        code, _, err = self.named("phone.example.com", "--token", pasted="eyJnot-a-real-token-but-long-enough-to-look-like-one")
        self.assertEqual(code, 1)
        self.assertNotIn("eyJnot", err)
        self.assertFalse(tunnel.TOKEN.exists())
        self.assertEqual(config.settings()["server"]["tunnel"], "quick")

    def test_stop_waits_out_cloudflareds_grace_period(self) -> None:
        """A stopping cloudflared lingers up to 30 s; the next one must not start beside it."""
        (T / "slow_stop").write_text("")
        try:
            tunnel.start("quick")
            pid = tunnel.running()
            t0 = time.monotonic()
            self.assertTrue(tunnel.stop())
            self.assertGreater(time.monotonic() - t0, 1.5)
            self.assertIsNone(tunnel.running())
            self.assertFalse(Path(f"/proc/{pid}").exists(), "the old cloudflared is fully gone")
        finally:
            (T / "slow_stop").unlink()

    def test_a_restart_keeps_the_last_runs_log(self) -> None:
        tunnel.start("quick")
        tunnel.LOG.write_text("ERR the evidence\n")
        tunnel.start("quick")
        try:
            self.assertIn("the evidence", tunnel.LOG.with_suffix(".log.1").read_text())
            self.assertNotIn("the evidence", tunnel.LOG.read_text())
        finally:
            tunnel.stop()

    def test_a_restart_by_the_watchdog_uses_the_token_too(self) -> None:
        self.assertEqual(self.named("phone.example.com", "--token", pasted=self.SECRET)[0], 0)
        tunnel.start(config.settings()["server"]["tunnel"])
        try:
            tunnel.stop()
            tunnel.start("named")
            self.assertEqual(calls().count("[token in env"), 2)
        finally:
            tunnel.stop()


class Daemon(Base):
    def test_stop_then_start_right_away(self) -> None:
        self.assertEqual(cli(["start"]), 0)
        try:
            for _ in range(20):
                if bridge_main._pid("watch"):
                    break
                time.sleep(0.25)
            self.assertTrue(bridge_main._pid("watch"), "start must bring up the watchdog")
            self.assertEqual(cli(["stop"]), 0)
            self.assertIsNone(bridge_main._pid("watch"))
            self.assertEqual(cli(["start"]), 0, "start after stop must not say it's still running")
        finally:
            cli(["stop"])
        self.assertFalse(bridge_main.PID.exists())

    def test_reused_pid_is_not_the_bridge(self) -> None:
        bridge_main.PID.write_text(str(os.getpid()))
        self.assertIsNone(bridge_main._pid())

    def test_stuck_daemon_is_forced(self) -> None:
        ignore_term = "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)"
        stuck = subprocess.Popen([sys.executable, "-c", ignore_term, "phonekit", "serve"])
        try:
            time.sleep(0.3)
            bridge_main.PID.write_text(str(stuck.pid))
            self.assertTrue(bridge_main._stop_daemon(grace=0.5))
            self.assertIsNotNone(stuck.wait(timeout=5))
        finally:
            stuck.kill()


class AdbDiscovery(Base):
    """The connect port differs from the pairing port and changes after a toggle or reboot."""

    def setUp(self) -> None:
        super().setUp()
        adb_devices()
        for f in ("tls_port", "mdns", "adb_listen"):
            (T / f).unlink(missing_ok=True)
        system.Adb.PORT_FILE.unlink(missing_ok=True)
        system.Adb._serial = None
        self.no_scan = mock.patch.object(system.Adb, "SCAN", range(0))
        self.no_scan.start()

    def tearDown(self) -> None:
        mock.patch.stopall()
        adb_devices("127.0.0.1:37011\tdevice")
        system.Adb._serial = None

    def cli_out(self, *argv: str) -> tuple[int, str]:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli(list(argv))
        return rc, buf.getvalue()

    def test_pair_then_connects_on_the_announced_port(self) -> None:
        (T / "tls_port").write_text("40139\n")
        (T / "adb_listen").write_text("40139")
        rc, out = self.cli_out("adb-pair", "33599", "902721")
        self.assertEqual(rc, 0, out)
        self.assertIn("Connected: 127.0.0.1:40139", out)
        self.assertNotIn("adb connect 127.0.0.1:33599", calls())
        self.assertEqual(system.Adb.PORT_FILE.read_text(), "40139")

    def test_new_port_after_toggle_found_by_mdns(self) -> None:
        adb_devices("127.0.0.1:40139\toffline")
        system.Adb.PORT_FILE.write_text("40139")
        system.Adb._serial = "127.0.0.1:40139"
        (T / "mdns").write_text("adb-1501225592100015-RRwYwy\t_adb-tls-connect._tcp\t192.168.1.8:41555")
        (T / "adb_listen").write_text("41555")
        self.assertEqual(system.Adb.serial(), "127.0.0.1:41555")
        self.assertIn("adb disconnect 127.0.0.1:40139", calls())
        self.assertEqual(system.Adb.PORT_FILE.read_text(), "41555")

    def test_scan_finds_the_port_when_nothing_announces_it(self) -> None:
        with socket.socket() as srv:
            srv.bind(("127.0.0.1", 0))
            srv.listen()
            port = srv.getsockname()[1]
            (T / "adb_listen").write_text(str(port))
            with mock.patch.object(system.Adb, "SCAN", range(port - 50, port + 50)):
                self.assertEqual(system.Adb.serial(), f"127.0.0.1:{port}")

    def test_manual_connect(self) -> None:
        (T / "adb_listen").write_text("40139")
        rc, out = self.cli_out("adb-connect", "33599")
        self.assertEqual(rc, 1)
        self.assertIn("not the pairing port", out)
        rc, out = self.cli_out("adb-connect", "40139")
        self.assertEqual(rc, 0, out)
        self.assertIn("Connected: 127.0.0.1:40139", out)

    def test_not_found_points_to_adb_connect(self) -> None:
        with self.assertRaises(system.PhoneError) as e:
            system.Adb.serial()
        self.assertIn("phone-bridge adb-connect PORT", str(e.exception))

class XosFreezer(Base):
    """XOS's Usf freezer stops Termux 5 s after it leaves the screen. The kit turns it off, only on XOS."""

    def setUp(self) -> None:
        super().setUp()
        for f in ("usf", "hiber", "usf_refuses", "cgroup_freeze", "pushed_dex"):
            (T / f).unlink(missing_ok=True)
        (T / "usf").write_text("26.08.05.001")
        self.boot = mock.patch.object(bridge_main, "BOOT_FILE", T / "boot/phone-bridge")
        self.boot.start()
        self.addCleanup(self.boot.stop)

    def run_cli(self, *argv: str) -> tuple[int, str]:
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(out):
            return cli(list(argv)), out.getvalue()

    def test_off_turns_it_off_reads_it_back_and_the_watchdog_keeps_it_off(self) -> None:
        rc, out = self.run_cli("xos-freezer", "off")
        self.assertEqual(rc, 0, out)
        self.assertIn("XOS freezer:     off", out)
        self.assertIn("phone-bridge boot on", out)  # so the watchdog also runs after a restart
        self.assertEqual(config.settings()["server"]["xos_freezer"], "off")
        self.assertEqual(hashlib.sha256((T / "pushed_dex").read_bytes()).hexdigest(), xos.HELPER_SHA256)
        (T / "hiber").write_text("on")  # XOS turned it back on
        w = watch.Watch(daemon_alive=lambda: True, start_daemon=lambda: None, mcp=False)
        self.assertIn("turned it off again", w.tick())
        self.assertEqual((T / "hiber").read_text(), "off")
        self.assertEqual(w.tick(), "ok")

    def test_the_helper_is_pushed_only_once_and_only_when_it_matches_its_source(self) -> None:
        self.run_cli("xos-freezer", "off")
        LOG.write_text("")
        self.run_cli("xos-freezer", "off")
        self.assertNotIn(" push ", calls())
        with mock.patch.object(xos, "HELPER_SHA256", "0" * 64):
            rc, out = self.run_cli("xos-freezer", "on")
        self.assertEqual(rc, 1)
        self.assertIn("doesn't match its checksum", out)
        self.assertEqual((T / "hiber").read_text(), "off")

    def test_the_committed_helper_matches_its_checksum(self) -> None:
        self.assertEqual(hashlib.sha256(xos.HELPER.read_bytes()).hexdigest(), xos.HELPER_SHA256)
        self.assertEqual(xos.HELPER.read_bytes()[:4], b"dex\n")

    def test_nothing_happens_on_a_phone_without_xos(self) -> None:
        (T / "usf").unlink()
        rc, out = self.run_cli("xos-freezer", "off")
        self.assertEqual(rc, 1)
        self.assertIn("isn't an XOS phone", out)
        self.assertNotIn("app_process", calls())
        self.assertEqual(config.settings()["server"]["xos_freezer"], "")

    def test_an_unchecked_usf_version_needs_any_version(self) -> None:
        (T / "usf").write_text("36.0.0.1")
        rc, out = self.run_cli("xos-freezer", "off")
        self.assertEqual((rc, "app_process" in calls()), (1, False))
        self.assertIn("--any-version", out)
        rc, out = self.run_cli("xos-freezer", "off", "--any-version")
        self.assertEqual(rc, 0, out)

    def test_a_refused_call_is_reported_and_the_choice_isnt_saved(self) -> None:
        (T / "usf_refuses").touch()
        rc, out = self.run_cli("xos-freezer", "off")
        self.assertEqual(rc, 1)
        self.assertIn("incorrect interface", out)
        self.assertEqual(config.settings()["server"]["xos_freezer"], "")

    def test_on_and_status(self) -> None:
        self.run_cli("xos-freezer", "off")
        rc, out = self.run_cli("xos-freezer", "on")
        self.assertEqual(rc, 0, out)
        self.assertIn("XOS freezer:     on", out)
        self.assertEqual(config.settings()["server"]["xos_freezer"], "")
        (T / "cgroup_freeze").write_text("1")
        self.assertIn("Termux frozen:   yes", self.run_cli("xos-freezer", "status")[1])

    def test_doctor_names_the_freezer_and_the_fix(self) -> None:
        for state, want in (("on", "FAIL  xos freezer"), ("off", "PASS  xos freezer")):
            (T / "hiber").write_text(state)
            out = self.run_cli("doctor")[1]
            self.assertIn(want, out)
        (T / "cgroup_freeze").write_text("1")
        self.assertIn("frozen Termux's apps right now", self.run_cli("doctor")[1])
        (T / "usf").unlink()
        self.assertIn("not an XOS phone", self.run_cli("doctor")[1])

    def test_the_watchdog_leaves_it_alone_unless_the_owner_chose_off(self) -> None:
        w = watch.Watch(daemon_alive=lambda: True, start_daemon=lambda: None, mcp=False)
        self.assertEqual(w.tick(), "ok")
        self.assertNotIn("is_enabled_hiber", calls())


def input_windows(*above: str) -> None:
    """Android's input dispatcher with these windows over Chrome (the app in front), top first."""
    app = ("name='Window{2b u0 com.android.chrome/com.google.android.apps.chrome.Main}', id=2, displayId=0, "
           "inputConfig=0x0, alpha=1.00, frame=[0,0][1080,2400], globalScale=1.000000, "
           "touchableRegion=[0,0][1080,2400], ownerPid=1200, ownerUid=10120, dispatchingTimeout=5000ms")
    rows = "".join(f"      {i}: {w}\n" for i, w in enumerate([*above, app]))
    (T / "input").write_text(f"INPUT MANAGER (dumpsys input)\nInput Dispatcher State:\n  Display: 0\n"
                             f"    Windows:\n{rows}  Global monitors on display 0:\n    0: name='PointerEventDispatcher0'\n")


def window(name: str, region: str, uid: int = 10050, config: str = "TRUSTED_OVERLAY") -> str:
    return (f"name='Window{{1a u0 {name}}}', id=1, displayId=0, inputConfig={config}, alpha=1.00, "
            f"frame=[0,0][1080,2400], globalScale=1.000000, touchableRegion={region}, ownerPid=900, "
            f"ownerUid={uid}, dispatchingTimeout=5000ms")


class TapSafety(Base):
    """A notification that drops over the app must not take a tap, and typing must not go to an app that took over."""

    HEADS_UP = window("NotificationShade", "[0,0][1080,400]")

    def setUp(self) -> None:
        super().setUp()
        self.addCleanup((T / "input").unlink, missing_ok=True)

    def tapped(self) -> bool:
        return "input tap" in calls()

    def test_a_notification_over_the_point_takes_no_tap(self) -> None:
        input_windows(self.HEADS_UP)
        r = core.call("local", "tap", {"x": 980, "y": 160})
        self.assertEqual(r.code, 1)
        self.assertIn("NotificationShade is over com.android.chrome at 980,160", r.text)
        self.assertFalse(self.tapped())
        r = core.call("local", "tap", {"x": 540, "y": 1200})  # below the notification
        self.assertEqual(r.code, 0, r.text)
        self.assertIn("on com.android.chrome", r.text)

    def test_hidden_windows_the_apps_own_popups_and_an_unknown_layout_dont_block(self) -> None:
        for above in (window("NotificationShade", "[0,0][1080,2400]", config="NOT_VISIBLE|TRUSTED_OVERLAY"),
                      window("PopupWindow:4f2a", "[0,0][1080,2400]", uid=10120)):
            input_windows(above)
            self.assertEqual(core.call("local", "tap", {"x": 980, "y": 160}).code, 0)
        (T / "input").write_text("Input Manager State: something else\n")
        self.assertEqual(core.call("local", "tap", {"x": 980, "y": 160}).code, 0)

    def test_tap_text_checks_the_point_it_found(self) -> None:
        input_windows(window("NotificationShade", "[880,2150][1080,2400]"))
        r = core.call("local", "tap_text", {"text": "Send"})
        self.assertIn("Not tapped", r.text)
        self.assertFalse(self.tapped())

    def test_expect_package_stops_taps_typing_and_enter_going_to_an_app_that_took_over(self) -> None:
        front("com.anthropic.duet.test")
        for name, args in (("tap", {"x": 5, "y": 5}), ("type_text", {"text": "lofi"}), ("key", {"key": "enter"})):
            r = core.call("local", name, {**args, "expect_package": "com.google.android.youtube"})
            self.assertEqual(r.code, 1, name)
            self.assertIn("com.anthropic.duet.test is in front, not com.google.android.youtube", r.text)
        self.assertNotIn("input ", calls())
        self.assertEqual(core.call("local", "key", {"key": "home", "expect_package": "x.y"}).code, 0)

    def test_open_app_waits_and_says_when_something_took_over(self) -> None:
        with mock.patch.object(system, "foreground_app",
                               side_effect=["org.telegram.messenger", "com.anthropic.duet.test"]):
            r = core.call("local", "open_app", {"package": "org.telegram.messenger"})
        self.assertIn("then com.anthropic.duet.test came to the front", r.text)
        r = core.call("local", "open_app", {"package": "org.telegram.messenger"})
        self.assertIn("expect_package=org.telegram.messenger", r.text)


class AppNames(Base):
    """'Duet' means Claude Duet and 'Claude' the regular Claude app; other names come from the launcher."""

    LABELS = (("com.google.android.youtube", "YouTube"), ("com.google.android.apps.youtube.music", "YouTube Music"),
              ("com.transsion.gallery", "Gallery"), ("com.android.dialer", "Phone"),
              ("com.transsion.phonemaster", "Phone Master"), ("com.booking", "Booking.com"),
              ("org.telegram.messenger", "Telegram"))

    def setUp(self) -> None:
        super().setUp()
        (T / "labels").write_text("".join(f"{p}\t{n}\n" for p, n in self.LABELS) + "W/ActivityThread: noise\n")
        for f in ("labels_fail", "pushed_dex"):
            (T / f).unlink(missing_ok=True)
        self.addCleanup((T / "labels").unlink, missing_ok=True)

    def helper_runs(self) -> int:
        return calls().count("AppLabels")

    def test_set_names_win_and_ignore_case_and_spaces(self) -> None:
        for name, pkg in (("Duet", "com.anthropic.aibo"), ("  claude   DUET ", "com.anthropic.aibo"),
                          ("Claude", "com.anthropic.claude"), ("termux", "com.termux")):
            self.assertEqual(appnames.resolve(name), pkg)
        self.assertEqual(self.helper_runs(), 0)

    def test_launcher_names_exact_first_then_start_and_ambiguity_lists_candidates(self) -> None:
        self.assertEqual(appnames.resolve("gallery"), "com.transsion.gallery")
        self.assertEqual(appnames.resolve("Phone"), "com.android.dialer")  # exact beats "Phone Master"
        self.assertEqual(appnames.resolve("phone mas"), "com.transsion.phonemaster")
        self.assertEqual(appnames.resolve("Booking.com"), "com.booking")  # looks like a package, isn't one
        with self.assertRaises(system.PhoneError) as e:
            appnames.resolve("you")
        self.assertIn("fits 2 apps: YouTube (com.google.android.youtube); YouTube Music", str(e.exception))
        self.assertEqual(self.helper_runs(), 1)  # read once, then cached
        self.assertEqual(hashlib.sha256((T / "pushed_dex").read_bytes()).hexdigest(), appnames.HELPER_SHA256)

    def test_unknown_names_read_the_phone_again_only_when_the_cache_is_old(self) -> None:
        appnames.resolve("gallery")
        with self.assertRaises(system.PhoneError) as e:
            appnames.resolve("Nothing Like This")
        self.assertIn("No app called 'Nothing Like This'", str(e.exception))
        self.assertEqual(self.helper_runs(), 1)
        with mock.patch.object(appnames, "STALE", -1):
            self.assertRaises(system.PhoneError, appnames.resolve, "Nothing Like This")
        self.assertEqual(self.helper_runs(), 2)

    def test_packages_need_no_lookup_and_a_broken_helper_leaves_names_to_config(self) -> None:
        self.assertEqual(appnames.resolve("com.example.app"), "com.example.app")
        self.assertEqual(self.helper_runs(), 0)
        (T / "labels_fail").touch()
        self.assertRaises(system.PhoneError, appnames.resolve, "Gallery")
        self.assertEqual(appnames.resolve("Telegram"), "org.telegram.messenger")

    def test_open_app_and_expect_package_take_names(self) -> None:
        r = core.call("local", "open_app", {"package": "Telegram"})
        self.assertTrue(r.text.startswith("Done: org.telegram.messenger is in front."), r.text)
        front("com.anthropic.aibo")
        r = core.call("local", "type_text", {"text": "hi", "expect_package": "YouTube"})
        self.assertIn("com.anthropic.aibo is in front, not com.google.android.youtube", r.text)
        self.assertEqual(core.call("local", "type_text", {"text": "hi", "expect_package": "duet"}).code, 0)
        r = core.call("local", "open_app", {"package": "you"})
        self.assertEqual(r.code, 1)
        self.assertIn("fits 2 apps", r.text)

    def test_apps_lists_name_then_package_and_falls_back_to_packages(self) -> None:
        txt = core.call("local", "apps", {"filter": "phone"}).text
        self.assertIn("2 apps:\nPhone: com.android.dialer\nPhone Master: com.transsion.phonemaster", txt)
        self.assertNotIn("YouTube", txt)
        self.assertIn("Also these names", core.call("local", "apps", {"filter": "duet"}).text)
        appnames.CACHE.unlink()
        (T / "labels_fail").touch()
        txt = core.call("local", "apps").text
        self.assertIn("com.whatsapp", txt)
        self.assertIn("Names need wireless debugging", txt)

    def test_names_in_config_are_checked(self) -> None:
        configure('[apps]\n"My Notes" = "com.example.notes"\n')
        self.assertEqual(appnames.resolve("my notes"), "com.example.notes")
        configure('[apps]\nnotes = "rm -rf /"\n')
        self.assertRaises(ValueError, config.settings)

    def test_helper_is_the_one_built_from_source(self) -> None:
        self.assertEqual(hashlib.sha256(appnames.HELPER.read_bytes()).hexdigest(), appnames.HELPER_SHA256)
        self.assertEqual(appnames.HELPER.read_bytes()[:4], b"dex\n")


def axml(package: str, *, utf8: bool = False) -> bytes:
    """A compiled AndroidManifest.xml with <manifest package=...>, as aapt2 writes one."""
    strings = ["android", "manifest", "package", package]
    if utf8:
        data = [bytes([len(x), len(x.encode())]) + x.encode() + b"\0" for x in strings]
    else:
        data = [struct.pack("<H", len(x)) + x.encode("utf-16-le") + b"\0\0" for x in strings]
    offsets = [sum(map(len, data[:i])) for i in range(len(data))]
    body = b"".join(data)
    body += b"\0" * (-len(body) % 4)
    start = 28 + 4 * len(strings)
    pool = struct.pack("<HHIIIIII", 1, 28, start + len(body), len(strings), 0, 0x100 if utf8 else 0, start, 0)
    pool += struct.pack(f"<{len(strings)}I", *offsets) + body
    attr = struct.pack("<IIIHBBI", 0xFFFFFFFF, 2, 3, 8, 0, 3, 3)
    elem = struct.pack("<HHIIIIIHHHHHH", 0x0102, 16, 36 + len(attr), 1, 0xFFFFFFFF, 0xFFFFFFFF, 1, 20, 20, 1, 0, 0, 0)
    elem += attr
    return struct.pack("<HHI", 3, 8, 8 + len(pool) + len(elem)) + pool + elem


def apk(path: str, package: str) -> None:
    dest = ROOTFS / path.lstrip("/")
    dest.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(dest, "w") as z:
        z.writestr("AndroidManifest.xml", axml(package))
        z.writestr("classes.dex", b"dex\n035\0")


class AppTesting(Base):
    """Claude Code testing its own builds on the phone: install, log, frames, screen recording."""

    def setUp(self) -> None:
        super().setUp()
        for f in ("pid", "logcat", "gfxinfo", "install_fails", "recording", "rec_stop", "pushed_apk"):
            (T / f).unlink(missing_ok=True)
        for old in (ROOTFS / "root/phone/screens").glob("rec-*"):
            old.unlink()

    def test_the_check_says_ok(self) -> None:
        ok = ("OK: adb reaches the phone (Acme P1, Android 15). "
              "App testing: apk-install, logcat, frames, record-start, record-stop.")
        self.assertEqual(spool.answer(["test-check"]), (0, ok))

    def test_manifest_package_both_string_encodings(self) -> None:
        self.assertEqual(devtest.manifest_package(axml("dev.phone.drift")), "dev.phone.drift")
        self.assertEqual(devtest.manifest_package(axml("dev.phone.drift", utf8=True)), "dev.phone.drift")

    def test_installs_a_sandbox_build(self) -> None:
        apk("/root/phone/drift/out/Drift.apk", "dev.phone.drift")
        r = core.call("local", "apk_install", {"path": "/root/phone/drift/out/Drift.apk"})
        self.assertEqual(r.code, 0, r.text)
        self.assertIn("installed dev.phone.drift", r.text)
        self.assertIn("pm install -r -t /data/local/tmp/phone-kit/install.apk", calls())
        self.assertTrue((T / "pushed_apk").exists())
        (T / "install_fails").touch()
        r = core.call("local", "apk_install", {"path": "/root/phone/drift/out/Drift.apk"})
        self.assertIn("INSTALL_FAILED_UPDATE_INCOMPATIBLE", r.text)

    def test_install_refuses_blocked_apps_other_folders_and_links(self) -> None:
        apk("/root/phone/x/Bank.apk", "com.acme.bank")
        self.assertIn("blocked list", core.call("local", "apk_install", {"path": "/root/phone/x/Bank.apk"}).text)
        self.assertNotIn("pm install", calls())
        self.assertEqual(core.call("local", "apk_install", {"path": "/root/other/Drift.apk"}).code, 1)
        self.assertEqual(core.call("local", "apk_install", {"path": "/root/phone/../x.apk"}).code, 1)
        (ROOTFS / "root/phone/link.apk").symlink_to(STATE / "bridge/config.toml")
        self.assertIn("no such plain file", core.call("local", "apk_install", {"path": "/root/phone/link.apk"}).text)
        (ROOTFS / "root/phone/bad.apk").write_text("not a zip")
        self.assertIn("isn't an APK", core.call("local", "apk_install", {"path": "/root/phone/bad.apk"}).text)

    def test_log_of_the_app_only(self) -> None:
        r = core.call("local", "logcat", {"package": "dev.phone.drift"})
        self.assertEqual((r.code, r.text), (1, "dev.phone.drift isn't running. Open it with: phone open-app dev.phone.drift"))
        (T / "pid").write_text("4242")
        (T / "logcat").write_text("12-11 23:59:00.1 I/Drift: state=menu\n12-11 23:59:01.2 I/Drift: state=playing score=0")
        r = core.call("local", "logcat", {"package": "dev.phone.drift", "grep": "state=playing"})
        self.assertEqual(r.text.splitlines()[0], "12-11 23:59:01.2 I/Drift: state=playing score=0")
        self.assertIn("--pid=4242", calls())
        r = core.call("local", "logcat", {"package": "dev.phone.drift", "grep": "game over", "wait": 1})
        self.assertEqual(r.code, 4)
        self.assertEqual(core.call("local", "logcat", {"package": "dev.phone.drift", "grep": "("}).code, 1)
        self.assertIn("blocked list", core.call("local", "logcat", {"package": "com.mybank.app"}).text)

    def test_frame_times(self) -> None:
        (T / "gfxinfo").write_text("Stats since: 1234ns\nTotal frames rendered: 1800\n"
                                   "Janky frames: 27 (1.50%)\n50th percentile: 6ms\n90th percentile: 9ms\n"
                                   "95th percentile: 12ms\n99th percentile: 21ms\nNumber Missed Vsync: 3\n")
        r = core.call("local", "frames", {"package": "dev.phone.drift", "reset": True})
        self.assertEqual(r.text, "dev.phone.drift: frames 1800, janky 27 (1.50%), p50 6ms, p90 9ms, p95 12ms, "
                                 "p99 21ms, missed vsync 3 (counters reset)")
        self.assertIn("dumpsys gfxinfo dev.phone.drift reset", calls())

    def test_recording_is_saved_in_the_sandbox(self) -> None:
        self.assertIn("Recording the screen for up to 5 s", core.call("local", "record_start", {"seconds": 5}).text)
        self.assertEqual(core.call("local", "record_start").code, 1)  # one at a time
        r = core.call("local", "record_stop")
        self.assertEqual(r.code, 0, r.text)
        saved = re.search(r"to (/root/phone/screens/rec-\S+\.mp4)", r.text)[1]
        self.assertEqual((ROOTFS / saved.lstrip("/")).read_text(), "mp4")
        self.assertEqual(core.call("local", "record_stop").code, 1)

    def test_recording_throws_away_a_blocked_app(self) -> None:
        core.call("local", "record_start", {"seconds": 30})
        front("com.mybank.app")
        self.assertTrue(wait_until(lambda: (T / "rec_stop").exists()))
        self.assertIn("thrown away", core.call("local", "record_stop").text)
        self.assertFalse(list((ROOTFS / "root/phone/screens").glob("rec-*")))

    def test_the_connector_doesnt_get_them(self) -> None:
        names = {t["name"] for t in mcp.tool_list()}
        self.assertTrue({"apk_install", "logcat", "frames", "record_start"}.isdisjoint(names))
        self.assertIn("test_check", names)


if __name__ == "__main__":
    unittest.main()
