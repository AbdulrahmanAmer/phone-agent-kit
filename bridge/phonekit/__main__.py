"""phone-bridge: run and control the bridge from Termux.

  start [--mcp] [--tunnel quick|named|none]   start the bridge (and the connector)
  stop                                        stop it (and its watchdog)
  retunnel                                    new tunnel and pairing code, bridge untouched
  boot on|off                                 start the bridge when the phone starts (Termux:Boot)
  named HOSTNAME | named off                  a fixed address on your own Cloudflare domain, or back to quick
  kill                                        kill switch: stop everything, sign every client out
  status | check | pair | approve ID | deny ID | pending | token new|off | log [N] | policy
  doctor                                      try each live path on this phone once, with timings
  approvals on|off                            off: run without asking (blocked apps and the log stay)
  call ACTION [values]                        run an action yourself, as the owner
  adb-pair PORT CODE                          pair adb with this phone once (wireless debugging)
  adb-connect PORT                            connect by hand, if the port isn't found by itself
  xos-freezer off|on|status                   Infinix, Tecno, itel: stop XOS freezing Termux (needs adb)
  termux-terminal on|off|status               let Claude open terminals in Termux itself (adb, phone-bridge)
"""

from __future__ import annotations

import argparse
import getpass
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

from . import actions, approvals, audit, core, jobs, oauth, sandboxfs, spool, system, terminal, tunnel, watch, xos
from .config import ASK_OFF, BRIDGE, CONFIG_FILE, KINDS, PREFIX, SANDBOX, level, private_dir, set_server, settings
from .server import base_url, make_server

PID, LOG = BRIDGE / "serve.pid", BRIDGE / "serve.log"
WATCH_PID, WATCH_LOG = BRIDGE / "watch.pid", BRIDGE / "watch.log"
BOOT_FILE = Path.home() / ".termux/boot/phone-bridge"


def _pid(role: str = "serve") -> int | None:
    """The pid of the daemon (serve) or its watchdog (watch), or None. A reused pid doesn't count."""
    try:
        pid = int((PID if role == "serve" else WATCH_PID).read_text())
        argv = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
    except (OSError, ValueError):
        return None
    return pid if b"phonekit" in argv and role.encode() in argv else None


def _stop_daemon(role: str = "serve", grace: float = 10) -> bool:
    """Stop a daemon and wait until it's gone, forcing it after `grace` seconds."""
    pidfile = PID if role == "serve" else WATCH_PID
    if not (pid := _pid(role)):
        pidfile.unlink(missing_ok=True)
        return False
    for sig, wait in ((signal.SIGTERM, grace), (signal.SIGKILL, 2)):
        with suppress(ProcessLookupError):
            os.kill(pid, sig)
        deadline = time.monotonic() + wait
        while _pid(role) and time.monotonic() < deadline:
            time.sleep(0.2)
        if not _pid(role):
            break
    pidfile.unlink(missing_ok=True)
    return True


def _spawn(*args: str, log: Path = LOG) -> None:
    """Start `phonekit ARGS` detached, in its own session, so closing the terminal doesn't stop it."""
    with log.open("ab") as out:
        subprocess.Popen([sys.executable, "-m", "phonekit", *args], stdout=out, stderr=subprocess.STDOUT,
                         stdin=subprocess.DEVNULL, start_new_session=True,
                         env={**os.environ, "PYTHONPATH": str(Path(__file__).parent.parent)})


def _wake_lock(on: bool) -> None:
    """Termux's wake lock keeps the CPU and network up with the screen off. It's one lock for all of
    Termux, so only `stop` and `kill` release it; a daemon restarted by the watchdog never does."""
    if system.has(cmd := "termux-wake-lock" if on else "termux-wake-unlock"):
        system.run(cmd, check=False)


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
    _wake_lock(True)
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
    PID.unlink(missing_ok=True)
    return 0


def watchdog(mcp_on: bool) -> int:
    """The watchdog daemon: one round a minute, see watch.py."""
    private_dir(BRIDGE)
    WATCH_PID.write_text(str(os.getpid()))
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    _wake_lock(True)
    flag = ["--mcp"] if mcp_on else []
    w = watch.Watch(daemon_alive=lambda: _pid() is not None, start_daemon=lambda: _spawn("serve", *flag), mcp=mcp_on)
    watch.log("watchdog up")
    while not stop.wait(60):
        try:
            if (did := w.tick()) != "ok":
                watch.log(did)
        except (system.PhoneError, OSError, ValueError) as e:  # try again next round
            watch.log(f"round failed: {e}")
    WATCH_PID.unlink(missing_ok=True)
    return 0


# ---------- commands ----------
def cmd_start(a: argparse.Namespace) -> int:
    mcp_on = a.mcp or settings()["server"]["mcp"]
    if _pid():
        _ensure_watchdog(mcp_on)
        print("The bridge is already running. Use `phone-bridge stop` first to change how it runs.")
        return 1
    _spawn("serve", *(["--mcp"] if mcp_on else []))
    for _ in range(20):
        if _pid():
            break
        time.sleep(0.25)
    else:
        print(f"The bridge didn't start. See {LOG}")
        return 1
    _ensure_watchdog(mcp_on)
    print("Bridge running, with its watchdog. In Ubuntu, Claude Code can use: phone help")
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


def _ensure_watchdog(mcp_on: bool) -> None:
    if not _pid("watch"):
        _spawn("watch", *(["--mcp"] if mcp_on else []), log=WATCH_LOG)


def cmd_retunnel(_: argparse.Namespace) -> int:
    """A new tunnel (and so a new quick-tunnel address) without touching the bridge."""
    mode = settings()["server"]["tunnel"]
    if mode == "none":
        print("The tunnel is off in config.toml ([server] tunnel = none).")
        return 1
    base = tunnel.start(mode)
    print(f"Connector address:  {base}/mcp")
    print(f"Pairing code:       {oauth.new_pairing_code()}   (one use, 10 minutes; new one: phone-bridge pair)")
    if mode == "quick":
        print("Remove the Phone connector in Claude and add it again with this address and code.")
    return 0


def cmd_named(a: argparse.Namespace) -> int:
    """One-time: a named tunnel on one hostname of the owner's own domain, so the address never changes.

    --token: the tunnel was made in the Cloudflare dashboard; its token is read without echo and kept
    owner-only. Without it: the cert way (`cloudflared tunnel login` first) makes the tunnel and route here.
    """
    if a.hostname == "off":
        tunnel.forget_token()
        set_server(tunnel="quick")
        print("Back to a quick tunnel (new address each start). Restart: phone-bridge stop; phone-bridge start --mcp")
        return 0
    if a.token:
        host = tunnel.hostname(a.hostname)
        prompt = "Paste the tunnel token (or the whole install command), then Enter. It won't show: "
        tunnel.save_token(getpass.getpass(prompt) if sys.stdin.isatty() else sys.stdin.readline())
        url = f"https://{host}"
        set_server(tunnel="named", tunnel_name="", public_url=url, mcp=True)
        where = f"Token saved (owner-only). {url} works once the dashboard routes it to http://localhost:8765."
    else:
        url = tunnel.setup_named(a.hostname)
        tunnel.forget_token()
        set_server(tunnel="named", tunnel_name="phone-kit", public_url=url, mcp=True)
        where = f"Named tunnel ready on {url}: one DNS record for that hostname, nothing else on the domain changed."
    print(f"{where}\nStart it: phone-bridge stop; phone-bridge start --mcp   (the address stays the same from now on)")
    return 0


def cmd_boot(a: argparse.Namespace) -> int:
    """Start the bridge (and its watchdog) when the phone starts. Needs the Termux:Boot app, opened once."""
    if a.state == "off":
        BOOT_FILE.unlink(missing_ok=True)
        print("Off: the bridge no longer starts with the phone.")
        return 0
    BOOT_FILE.parent.mkdir(parents=True, exist_ok=True)
    mcp = " --mcp" if settings()["server"]["mcp"] or tunnel.running() else ""
    BOOT_FILE.write_text(f"#!{PREFIX}/bin/sh\n"
                         f"{PREFIX}/bin/termux-wake-lock\n"
                         "sleep 30  # let Wi-Fi or mobile data come up first\n"
                         f"exec {PREFIX}/bin/phone-bridge start{mcp}\n")
    BOOT_FILE.chmod(0o755)
    print("On: the bridge starts about 30 s after the phone starts. Open the Termux:Boot app once so Android\n"
          "lets it run. After a restart a quick tunnel has a new address: you'll get a notice to re-add it.")
    return 0


def cmd_stop(_: argparse.Namespace) -> int:
    _stop_daemon("watch")  # first, so it doesn't start the bridge again
    tunnel.stop()
    print("Stopped the bridge." if _stop_daemon() else "The bridge wasn't running.")
    _wake_lock(False)
    return 0


def cmd_kill(_: argparse.Namespace) -> int:
    """Kill switch: cut the tunnel, stop the bridge, close its terminals, sign everyone out."""
    _stop_daemon("watch")
    tunnel.stop()
    _stop_daemon()
    _wake_lock(False)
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
    print(f"Watchdog:        {'running' if _pid('watch') else 'stopped'}")
    print(f"Start at boot:   {'on' if BOOT_FILE.exists() else 'off'}")
    print(f"Tunnel:          {'up, ' + base_url() + '/mcp' if tunnel.running() else 'down'}")
    print(f"Signed-in apps:  {auth['signed_in']}  (fixed token {'on' if auth['fixed_token'] else 'off'})")
    print(f"Terminals:       {', '.join(terminal.names()) or 'none'}"
          f"  (Termux terminals {'on' if cfg['server']['termux_terminal'] else 'off'})")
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


def cmd_xos_freezer(a: argparse.Namespace) -> int:
    """XOS's own freezer stops Termux 5 s after it leaves the screen, and the tunnel with it. See xos.py."""
    if a.state != "status":
        xos.set_freezer(a.state == "on", any_version=a.any_version)
        set_server(xos_freezer="" if a.state == "on" else "off")
        audit.record("owner", "xos-freezer", {"state": a.state}, "ok")
    if not (version := xos.usf_version()):
        print("This isn't an XOS phone (no Usf), so there's no XOS freezer.")
        return 0
    on, frozen = xos.freezer_on(), xos.termux_frozen()
    print(f"XOS freezer:     {'on' if on else 'off' if on is False else 'unknown'}  (Usf {version})")
    print(f"Termux frozen:   {'yes' if frozen else 'no' if frozen is False else 'unknown'}")
    print(f"Kept off:        {'yes, by the watchdog' if settings()['server']['xos_freezer'] == 'off' else 'no'}")
    if a.state == "off" and not BOOT_FILE.exists():
        print("XOS may turn it back on after a restart. So the watchdog runs then too: phone-bridge boot on")
    elif a.state == "on":
        print("On again: XOS will freeze Termux about 5 s after it leaves the screen, and Claude loses the phone.")
    return 0


def cmd_termux_terminal(a: argparse.Namespace) -> int:
    """Whether Claude may open terminals in Termux itself, where adb and phone-bridge are."""
    if a.state != "status":
        set_server(termux_terminal=a.state == "on")
        audit.record("owner", "termux-terminal", {"state": a.state}, "ok")
        if a.state == "off":
            for name in filter(terminal.is_termux, terminal.names()):
                terminal.stop(name)
    on = settings()["server"]["termux_terminal"]
    print(f"Termux terminals: {'on' if on else 'off'}")
    if on:
        print("Claude can run any command Termux can (adb, logcat, phone-bridge), including ones that change the\n"
              "bridge's own settings. Every call is in phone-bridge log; phone-bridge kill closes the terminals.")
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
        if not held and _pid():
            raise system.PhoneError("wake lock not held while the bridge runs; run: termux-wake-lock")
        if paused := watch.pauses(WATCH_LOG):
            raise system.PhoneError(f"the phone froze Termux in the background {paused} time(s) today, cutting "
                                    "Claude off. Phone settings to change: docs/CONNECTOR.md, Keep Termux running")
        return f"wake lock {'held' if held else 'not held (the bridge takes it)'}, battery: unrestricted, never paused"

    def freezer() -> str:
        if not system.Adb.connected():
            return "not checked without adb (see the adb line)"
        if not (version := xos.usf_version()):
            return "not an XOS phone"
        if xos.termux_frozen():
            raise system.PhoneError("XOS has frozen Termux's apps right now. Run: phone-bridge xos-freezer off")
        if xos.freezer_on() is not False:
            raise system.PhoneError("on: XOS freezes Termux 5 s after it leaves the screen and Claude gets Bad "
                                    "Gateway. Run: phone-bridge xos-freezer off")
        return f"off (Usf {version})"

    def bridge() -> str:
        if not _pid():
            raise system.PhoneError("stopped. Start it with: phone-bridge start --mcp")
        if not _pid("watch"):
            raise system.PhoneError("running, but its watchdog isn't. Run: phone-bridge start --mcp")
        return f"running with its watchdog, tunnel {'up' if tunnel.running() else 'down'}"

    def edge() -> str:  # what Cloudflare sees, not just a running process
        if not tunnel.running():
            return "tunnel off" if not settings()["server"]["mcp"] else "tunnel down (the watchdog restarts it)"
        if not (n := tunnel.ready()):
            raise system.PhoneError("no live connection to Cloudflare (the network or the ISP is dropping it; "
                                    "the watchdog restarts a named tunnel after 2 minutes)" if n == 0 else
                                    "cloudflared doesn't report its connections. Run: pkg upgrade cloudflared")
        return f"{n} live connection(s) to Cloudflare"

    def public() -> str:  # the way Claude comes in; prints the status only, never the address
        cfg = settings()["server"]
        if not cfg["mcp"] and not tunnel.running():
            return "connector off"
        if not tunnel.running():
            raise system.PhoneError("tunnel down. Run: phone-bridge retunnel")
        if (code := watch.probe(base_url() + watch.META)) != 200:
            raise system.PhoneError(f"answers {code or 'nothing'} (530 = Cloudflare can't reach the tunnel yet; "
                                    "it retries by itself. If it stays: phone-bridge retunnel)")
        return "answers 200"

    return [("bridge", bridge), ("cloudflare", edge), ("public address", public), ("adb", adb), ("adb shell", shell),
            ("screen", screen), ("screenshot", screenshot), ("keys", keys), ("screen reading", reading),
            ("tmux terminal", tmux), ("termux-api", termux_api), ("xos freezer", freezer), ("stays awake", awake)]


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
    print(f"connector, tunnel:         running, {tunnel.ready()} live connection(s) to Cloudflare   (want 1 or more)")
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
                     ("doctor", cmd_doctor), ("retunnel", cmd_retunnel)):
        sub.add_parser(name).set_defaults(fn=fn)
    nm = sub.add_parser("named")
    nm.add_argument("hostname", help="e.g. phone.example.com, or off")
    nm.add_argument("--token", action="store_true", help="the tunnel was made in the Cloudflare dashboard")
    nm.set_defaults(fn=cmd_named)
    bt = sub.add_parser("boot")
    bt.add_argument("state", choices=("on", "off"))
    bt.set_defaults(fn=cmd_boot)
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
    xf = sub.add_parser("xos-freezer", help="Infinix, Tecno, itel: XOS's freezer stops Termux in the background")
    xf.add_argument("state", choices=("off", "on", "status"))
    xf.add_argument("--any-version", action="store_true", help="try on a Usf version the kit wasn't checked on")
    xf.set_defaults(fn=cmd_xos_freezer)
    tt = sub.add_parser("termux-terminal", help="let Claude open terminals in Termux itself (adb, phone-bridge)")
    tt.add_argument("state", choices=("on", "off", "status"))
    tt.set_defaults(fn=cmd_termux_terminal)
    sv = sub.add_parser("serve")  # internal: the daemon
    sv.add_argument("--mcp", action="store_true")
    sv.set_defaults(fn=lambda a: serve(a.mcp))
    wd = sub.add_parser("watch")  # internal: the watchdog
    wd.add_argument("--mcp", action="store_true")
    wd.set_defaults(fn=lambda a: watchdog(a.mcp))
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
