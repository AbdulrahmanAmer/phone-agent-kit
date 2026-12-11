"""phone-bridge: run and control the bridge from Termux.

  start [--mcp] [--tunnel quick|named|none]   start the bridge (and the connector)
  stop                                        stop it
  kill                                        kill switch: stop everything, sign every client out
  status | check | pair | approve ID | deny ID | pending | token new|off | log [N] | policy
  doctor                                      try each live path on this phone once, with timings
  approvals on|off                            off: run without asking (blocked apps and the log stay)
  call ACTION [values]                        run an action yourself, as the owner
  adb-pair PORT CODE                          pair adb with this phone once (wireless debugging)
  adb-connect PORT                            connect by hand, if the port isn't found by itself
"""

from __future__ import annotations

import argparse
import os
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path

from . import actions, approvals, audit, core, jobs, oauth, sandboxfs, spool, system, terminal, tunnel
from .config import ASK_OFF, BRIDGE, CONFIG_FILE, KINDS, SANDBOX, level, private_dir, settings
from .server import base_url, make_server

PID, LOG = BRIDGE / "serve.pid", BRIDGE / "serve.log"


def _pid() -> int | None:
    """The bridge daemon's pid, or None. A reused pid that isn't the bridge doesn't count."""
    try:
        pid = int(PID.read_text())
        argv = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
    except (OSError, ValueError):
        return None
    return pid if b"phonekit" in argv and b"serve" in argv else None


def _stop_daemon(grace: float = 10) -> bool:
    """Stop the daemon and wait until it's gone, forcing it after `grace` seconds."""
    if not (pid := _pid()):
        PID.unlink(missing_ok=True)
        return False
    for sig, wait in ((signal.SIGTERM, grace), (signal.SIGKILL, 2)):
        with suppress(ProcessLookupError):
            os.kill(pid, sig)
        deadline = time.monotonic() + wait
        while _pid() and time.monotonic() < deadline:
            time.sleep(0.2)
        if not _pid():
            break
    PID.unlink(missing_ok=True)
    return True


# ---------- the daemon ----------
def _purge_screens(keep_seconds: float) -> None:
    with suppress(OSError), sandboxfs.open_dir(f"{SANDBOX}/screens", create=False) as fd:
        for name in os.listdir(fd):
            st = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if time.time() - st.st_mtime > keep_seconds:
                os.unlink(name, dir_fd=fd)


def housekeeping(stop: threading.Event) -> None:
    """Every minute: commit the change log if it moved. Every ten: drop old screenshots and requests."""
    keep, last, tick = settings()["privacy"]["screenshot_keep_hours"] * 3600, 0.0, 0
    while not stop.wait(60):
        with suppress(OSError):
            phone = sandboxfs.host_path(f"{SANDBOX}/.phone")
            changed = max((p.stat().st_mtime for p in phone.rglob("*") if p.is_file()), default=0.0)
            if changed > last and audit.commit():
                last = changed
        tick += 1
        if tick % 10 == 0:
            approvals.prune()
            _purge_screens(keep)


def serve(mcp_on: bool) -> int:
    private_dir(BRIDGE)
    PID.write_text(str(os.getpid()))
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    if system.has("termux-wake-lock"):
        system.run("termux-wake-lock", check=False)
    threads = [threading.Thread(target=spool.serve, args=(stop,), daemon=True),
               threading.Thread(target=housekeeping, args=(stop,), daemon=True)]
    httpd = None
    if mcp_on:
        httpd = make_server()
        threads.append(threading.Thread(target=httpd.serve_forever, daemon=True))
    for t in threads:
        t.start()
    print(f"bridge up: local{' + connector on 127.0.0.1:' + str(httpd.server_port) if httpd else ''}", flush=True)
    stop.wait()
    if httpd:
        httpd.shutdown()
    if system.has("termux-wake-unlock"):
        system.run("termux-wake-unlock", check=False)
    PID.unlink(missing_ok=True)
    return 0


# ---------- commands ----------
def cmd_start(a: argparse.Namespace) -> int:
    mcp_on = a.mcp or settings()["server"]["mcp"]
    if _pid():
        print("The bridge is already running. Use `phone-bridge stop` first to change how it runs.")
        return 1
    with LOG.open("ab") as log:
        subprocess.Popen([sys.executable, "-m", "phonekit", "serve", *(["--mcp"] if mcp_on else [])],
                         stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True,
                         env={**os.environ, "PYTHONPATH": str(Path(__file__).parent.parent)})
    for _ in range(20):
        if _pid():
            break
        time.sleep(0.25)
    else:
        print(f"The bridge didn't start. See {LOG}")
        return 1
    print("Bridge running. In Ubuntu, Claude Code can use: phone help")
    if not mcp_on:
        return 0
    mode = a.tunnel or settings()["server"]["tunnel"]
    if mode != "none":
        try:
            base = tunnel.start(mode)
        except system.PhoneError as e:
            print(e)
            return 1
        print(f"\nConnector address:  {base}/mcp")
        if mode == "quick":
            print("(A quick tunnel gets a new address each start; update the connector, or use a named tunnel.)")
    print(f"Pairing code:       {oauth.new_pairing_code()}   (one use, 10 minutes; new one: phone-bridge pair)")
    print("Kill switch:        phone-bridge kill")
    return 0


def cmd_stop(_: argparse.Namespace) -> int:
    tunnel.stop()
    print("Stopped the bridge." if _stop_daemon() else "The bridge wasn't running.")
    return 0


def cmd_kill(_: argparse.Namespace) -> int:
    """Kill switch: cut the tunnel, stop the bridge, close its terminals, sign everyone out."""
    tunnel.stop()
    _stop_daemon()
    with suppress(system.PhoneError):
        terminal.stop_all()
    oauth.revoke_all()
    for r in approvals.pending():
        approvals.decide(r.id, allow=False)
    audit.record("owner", "kill", {}, "ok")
    system.notify("pk-kill", "Phone bridge switched off", "Tunnel closed, clients signed out.", vibrate=False)
    print("Kill switch done: tunnel closed, bridge stopped, terminals closed, every client signed out.\n"
          "Running jobs were left alone; stop one with: phone-bridge call job_stop ID")
    return 0


def cmd_status(_: argparse.Namespace) -> int:
    cfg, auth = settings(), oauth.summary()
    print(f"Bridge:          {'running' if _pid() else 'stopped'}")
    print(f"Tunnel:          {'up, ' + base_url() + '/mcp' if tunnel.running() else 'down'}")
    print(f"Signed-in apps:  {auth['signed_in']}  (fixed token {'on' if auth['fixed_token'] else 'off'})")
    print(f"Terminals:       {', '.join(terminal.names()) or 'none'}")
    print(f"Waiting for your OK: {len(approvals.pending())}")
    running = [j for j in jobs.all_jobs() if j.state == "running"]
    print(f"Running jobs:    {len(running)}")
    if not cfg["sandbox"]["isolated"]:
        print("Warning: [sandbox] isolated is off, so Claude in Ubuntu can reach Termux's files, including\n"
              "this bridge's OK step. Turn it back on unless you are debugging.")
    return 0


def cmd_check(_: argparse.Namespace) -> int:
    needs = {"termux-battery-status": "termux-api  (and the Termux:API app)", "adb": "android-tools",
             "proot-distro": "proot-distro", "cloudflared": "cloudflared  (only for the connector)",
             "tmux": "tmux  (for the terminal tools)"}
    missing = [pkg for tool, pkg in needs.items() if not system.has(tool)]
    for pkg in missing:
        print(f"missing: pkg install {pkg}")
    adb = "ok"
    try:
        system.Adb.serial()
    except system.PhoneError as e:
        adb = str(e)
    print(f"adb to this phone: {adb}")
    if settings()["server"]["mcp"] or tunnel.running() or _pid():
        _check_connector()
    print("Everything else is in place." if not missing else "")
    return 0


# ---------- doctor: each live path once, on the real phone ----------
def _doctor_checks() -> list[tuple[str, Callable[[], str]]]:
    def adb() -> str:
        return f"connected ({system.Adb.serial().split(':')[0]})"

    def shell() -> str:  # the persistent adb shell every tap and check goes through
        system.Adb.shell("true")
        return "open"

    def screen() -> str:
        front, state = system.screen_info()
        if state != "on":
            raise system.PhoneError(f"screen is {state or 'unknown'}; wake and unlock it, then run doctor again")
        return f"on, {front or 'unknown app'} in front"

    def screenshot() -> str:
        img, mime = actions._capture()
        note = "" if mime == "image/jpeg" else "  (large: pkg install python-pillow makes it small and fast)"
        return f"{len(img) // 1024} KB {mime.split('/')[1]}{note}"

    def keys() -> str:
        system.Adb.shell("input", "keyevent", "KEYCODE_UNKNOWN")  # a key with no effect
        return "accepted"

    def reading() -> str:
        return f"{len(actions._ui_nodes())} items read"

    def tmux() -> str:
        name = "doctor"
        if name in terminal.names():
            terminal.stop(name)
        terminal.start("termux", name)
        try:
            if "pk-doctor-ok" not in terminal.send("echo pk-doctor-ok", name, True, 1):
                raise system.PhoneError("typed into tmux but couldn't read it back")
        finally:
            terminal.stop(name)
        return "typed and read back"

    def termux_api() -> str:
        if not (bat := system.termux_json("termux-battery-status")):
            raise system.PhoneError("no answer: pkg install termux-api, and install the Termux:API app")
        return f"battery {bat.get('percentage', '?')}%"

    def awake() -> str:
        out = system.Adb.shell("sh", "-c", "dumpsys power | grep -ci 'termux.*wake'; "
                               "dumpsys deviceidle whitelist | grep -c com.termux; true")
        held, exempt = (int(n) for n in [*out.split(), "0", "0"][:2])
        if not exempt:
            raise system.PhoneError("Termux is battery-optimized; set it to Unrestricted in its app info")
        return f"wake lock {'held' if held else 'not held (the bridge takes it while running)'}, battery: unrestricted"

    def bridge() -> str:
        if not _pid():
            raise system.PhoneError("stopped. Start it with: phone-bridge start --mcp")
        return f"running, tunnel {'up' if tunnel.running() else 'down'}"

    return [("bridge", bridge), ("adb", adb), ("adb shell", shell), ("screen", screen), ("screenshot", screenshot),
            ("keys", keys), ("screen reading", reading), ("tmux terminal", tmux), ("termux-api", termux_api),
            ("stays awake", awake)]


def cmd_doctor(_: argparse.Namespace) -> int:
    """Runs each live path once and times it. Prints no address, code or token."""
    failed = 0
    for label, check in _doctor_checks():
        t = time.perf_counter()
        try:
            ok, detail = True, check()
        except (system.PhoneError, ValueError, OSError) as e:
            ok, detail = False, str(e)
        failed += not ok
        print(f"{'PASS' if ok else 'FAIL'}  {label:15} {(time.perf_counter() - t) * 1000:6.0f} ms  {detail}")
    print("All good." if not failed else f"{failed} check(s) failed; the hint is on each FAIL line.")
    return 1 if failed else 0


def _probe(url: str, method: str = "GET") -> str:
    """The HTTP status an address answers with, without following redirects."""
    req = urllib.request.Request(url, method=method, data=b"{}" if method == "POST" else None,
                                 headers={"Content-Type": "application/json", "User-Agent": "phone-bridge-check"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return str(r.status)
    except urllib.error.HTTPError as e:
        return str(e.code)
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        return f"no answer ({getattr(e, 'reason', e)})"


def _check_connector() -> None:
    """Checks each hop of the connector, printing status codes only, never the address or a code."""
    meta = "/.well-known/oauth-protected-resource"
    local = f"http://127.0.0.1:{settings()['server']['port']}"
    print(f"connector, on this phone:  {_probe(local + meta)} / {_probe(local + '/mcp', 'POST')}"
          "   (want 200 / 401; otherwise restart with: phone-bridge start --mcp)")
    if not tunnel.running():
        print("connector, tunnel:         down")
        return
    print(f"connector, tunnel:         running, {tunnel.connections()} connection(s) to Cloudflare   (want 1 or more)")
    public = base_url()
    print(f"connector, public address: {_probe(public + meta)} / {_probe(public + '/mcp', 'POST')}"
          "   (want 200 / 401; 530 or 1033 = tunnel not live yet, 502 = tunnel can't reach the bridge)")


def cmd_pair(_: argparse.Namespace) -> int:
    print(f"Pairing code: {oauth.new_pairing_code()}  (one use, 10 minutes, 5 tries)")
    return 0


def cmd_approvals(a: argparse.Namespace) -> int:
    """The owner's switch for the Allow step. Off: "ask" acts as "allow"; "deny" and blocked apps still hold."""
    if a.state:
        private_dir(BRIDGE)
        if a.state == "off":
            ASK_OFF.touch()
        else:
            ASK_OFF.unlink(missing_ok=True)
        audit.record("owner", "approvals", {"state": a.state}, "ok")
    if ASK_OFF.exists():
        print("Approvals are off: Claude's actions run without asking. A quiet notification shows the "
              "latest one, and `phone-bridge log` lists them all. Turn back on: phone-bridge approvals on")
    else:
        print("Approvals are on: changes wait for your Allow on the phone.")
    return 0


def cmd_decide(a: argparse.Namespace) -> int:
    req = approvals.decide(a.id, allow=a.cmd == "approve")
    if req is None:
        print(f"No request {a.id}.")
        return 1
    audit.record("owner", a.cmd, {"request": a.id, "action": req.action}, req.state)
    print(f"{req.id} {req.summary}: {req.state}")
    return 0


def cmd_pending(_: argparse.Namespace) -> int:
    for r in approvals.pending():
        print(f"{r.id}  {r.via:5} {r.summary}")
    return 0


def cmd_token(a: argparse.Namespace) -> int:
    if a.what == "off":
        oauth.STATIC.unlink(missing_ok=True)
        print("Fixed token removed.")
    else:
        print(f"Fixed token (shown once; send it as `Authorization: Bearer ...`):\n{oauth.new_static_token()}")
    return 0


def cmd_log(a: argparse.Namespace) -> int:
    for e in audit.tail(a.n):
        print(f"{e['t']} {e['via']:5} {e['action']} {e['args']} -> {e['outcome']}")
    return 0


def cmd_policy(_: argparse.Namespace) -> int:
    cfg = settings()
    print(f"{'kind':8} {'local':6} connector   (edit {CONFIG_FILE})")
    for k in KINDS:
        print(f"{k:8} {level('local', k):6} {level('mcp', k)}")
    if ASK_OFF.exists():
        print("Approvals are off: every \"ask\" runs without asking. Turn back on: phone-bridge approvals on")
    print("Blocked apps:", ", ".join(cfg["privacy"]["blocked_apps"]))
    return 0


def cmd_call(a: argparse.Namespace) -> int:
    act = core.REGISTRY.get(a.action.replace("-", "_"))
    if act is None:
        print(spool.help_text())
        return 1
    res = core.call("local", act.name, act.from_argv(a.values))
    print(res.text)
    return res.code


def cmd_adb_pair(a: argparse.Namespace) -> int:
    print(system.run("adb", "pair", f"127.0.0.1:{a.port}", a.code, timeout=30, check=False))
    return _adb_report()


def cmd_adb_connect(a: argparse.Namespace) -> int:
    if not system.Adb.connect(a.port):
        print(f"Couldn't connect on port {a.port}. Use the port under \"IP address & Port\" on the "
              "Wireless debugging screen, not the pairing port.")
        return 1
    return _adb_report()


def _adb_report(tries: int = 3) -> int:
    """Find the connect port after pairing; Android can take a moment to announce it."""
    for i in range(tries):
        try:
            print(f"Connected: {system.Adb.serial()}")
            return 0
        except system.PhoneError as e:
            if i == tries - 1:
                print(e)
            else:
                time.sleep(2)
    return 1


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="phone-bridge", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("start")
    s.add_argument("--mcp", action="store_true", help="also serve the custom connector")
    s.add_argument("--tunnel", choices=("quick", "named", "none"))
    s.set_defaults(fn=cmd_start)
    for name, fn in (("stop", cmd_stop), ("kill", cmd_kill), ("status", cmd_status), ("check", cmd_check),
                     ("pair", cmd_pair), ("pending", cmd_pending), ("policy", cmd_policy),
                     ("doctor", cmd_doctor)):
        sub.add_parser(name).set_defaults(fn=fn)
    ap = sub.add_parser("approvals")
    ap.add_argument("state", nargs="?", choices=("on", "off"))
    ap.set_defaults(fn=cmd_approvals)
    for name in ("approve", "deny"):
        d = sub.add_parser(name)
        d.add_argument("id")
        d.set_defaults(fn=cmd_decide)
    t = sub.add_parser("token")
    t.add_argument("what", choices=("new", "off"))
    t.set_defaults(fn=cmd_token)
    lg = sub.add_parser("log")
    lg.add_argument("n", nargs="?", type=int, default=20)
    lg.set_defaults(fn=cmd_log)
    c = sub.add_parser("call")
    c.add_argument("action")
    c.add_argument("values", nargs=argparse.REMAINDER)
    c.set_defaults(fn=cmd_call)
    ap = sub.add_parser("adb-pair", help="pair adb once: Wireless debugging > Pair device with pairing code")
    ap.add_argument("port")
    ap.add_argument("code")
    ap.set_defaults(fn=cmd_adb_pair)
    ac = sub.add_parser("adb-connect", help="connect adb by hand, with the port under IP address & Port")
    ac.add_argument("port", type=int)
    ac.set_defaults(fn=cmd_adb_connect)
    sv = sub.add_parser("serve")  # internal: the daemon
    sv.add_argument("--mcp", action="store_true")
    sv.set_defaults(fn=lambda a: serve(a.mcp))
    jr = sub.add_parser("job-run")  # internal: one detached job
    jr.add_argument("id")
    jr.set_defaults(fn=lambda a: jobs.run(a.id))
    a = p.parse_args(argv)
    try:
        return a.fn(a)
    except (system.PhoneError, ValueError) as e:
        print(e, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
