# phone-agent-kit

Turn an Android phone into a Claude Code computer with no PC. You get two things:

1. **"Hey Claude" wake word.** The phone listens offline and opens Claude Duet when you
   say the phrase. When Claude Duet is your default digital assistant, its voice starts by itself
   (see [the honest limit](#the-honest-limit)).
2. **Claude Code on the phone (phase 0).** Claude Code runs inside Ubuntu in Termux and
   connects with `claude remote-control`, so the phone shows up as a computer in Claude
   Duet and in claude.ai. Claude works in a sandbox folder that is a git repo.
3. **Phone reports and controls (phase 1).** The phone bridge lets Claude read the battery,
   storage, apps and screen, tap and type, set Do Not Disturb, open a WhatsApp chat without
   sending, and run long jobs that notify you when they finish. Changes can ask you on the
   phone first, and every action is logged. Use it from Claude Code on the phone, or add the
   phone to Claude as a **custom connector** with no Claude Code at all. Claude Code can also
   test the apps it builds on the phone itself: install the APK, drive it, read its log, check
   frame times and record the screen.
   See [docs/BRIDGE.md](docs/BRIDGE.md) and [docs/CONNECTOR.md](docs/CONNECTOR.md).

Written for a MediaTek Dimensity 8350 phone, but it should work
on any 64-bit ARM phone on Android 10 or later. **Tested on one real phone so far:** an
Infinix GT 30 Pro (XOS, Android 15). See [What was tested](#what-was-tested).

## Install

You need [Termux](https://github.com/termux/termux-app) from F-Droid or GitHub (not
Google Play), plus the **Termux:API** app from the same place for the microphone.
Open Termux and paste:

```bash
pkg update -y && pkg install -y git && git clone https://github.com/AbdulrahmanAmer/phone-agent-kit ~/phone-agent-kit && bash ~/phone-agent-kit/setup.sh
```

Only the wake word (about 40 MB, no Ubuntu):

```bash
bash ~/phone-agent-kit/setup.sh --wake-only
```

See every step without changing anything: `bash ~/phone-agent-kit/setup.sh --dry-run`.
Keep Termux open in front until setup finishes, because Android can stop it in the background.
Ubuntu only gets the packages the kit needs, in small steps that are retried if Android stops
them. Add `--full-upgrade` to also upgrade every Ubuntu package.
Setup is safe to re-run; it skips what is already done and logs to `~/.phone-kit/logs/`.

## Use it

```bash
phone-wake start        # listen for "Hey Claude"
phone-wake phrase "hey jarvis"   # change the phrase (two or three words work best)
phone-wake stop

phone-rc login          # sign in to Claude yourself (claude.ai account, not an API key)
phone-rc start          # the phone appears as the computer "Phone" in Claude Duet
phone-device-check      # chip, RAM, storage, GPU, battery, temperatures, model size

phone-bridge adb-pair PORT CODE   # once, with Wireless debugging on (docs/BRIDGE.md)
phone-bridge adb-connect PORT     # only if it can't find the connect port by itself
phone-bridge start      # Claude Code can now run `phone status`, `phone dnd on`, ...
phone-bridge start --mcp          # also serve the custom connector through a tunnel, with a watchdog
phone-bridge boot on              # start it all when the phone starts (Termux:Boot)
phone-bridge named phone.example.com   # optional: a fixed address on your own Cloudflare domain
phone-bridge kill       # kill switch
```

Without a domain, the connector address survives network drops but changes when the phone
restarts, Termux is closed, or Cloudflare drops the quick tunnel; you then re-add the connector
once. With a domain on Cloudflare it never changes. See docs/CONNECTOR.md, "Keep the address".

## Phase 0 success test (Gate 0)

1. `phone-rc start`. The first time, answer `y` to "Trust /root/phone?" and
   "Enable Remote Control?".
2. In Claude Duet, ask for a task on your computer **Phone**, for example
   "print uname -a and free memory". It should answer from the phone.
3. Turn the screen off for 30 minutes, then ask again. It should still answer.
   If it doesn't, do the [keep-alive steps](#keep-it-running) and try again.

Phase 0 passes when all three work.

## Phase 1 success test (Gate 1)

From a Claude Duet call, ask for these five on the phone: a battery and storage report, Do
Not Disturb on, WhatsApp opened to a chat without sending, a screenshot described, and the
list of installed apps. Gate 1 passes when at least 4 of 5 work with no PC, every change was
asked first, and every change is in the sandbox's `git log`.
[The commands behind each task.](docs/BRIDGE.md#the-five-gate-1-tasks)

## Keep it running

Android stops background apps. Do these once:

- **Android 12 or later:** Settings → Developer options → turn on
  "Disable child process restrictions" (or the phantom process killer stops Claude Code).
- Settings → Apps → Termux → Battery → **Unrestricted**. Do the same for Termux:API.
- For the wake word to open Claude Duet while Termux is in the background: wireless debugging
  (as for the bridge), or as a fallback
  Settings → Apps → Termux → **Display over other apps** → allow.
- **Infinix, Tecno, itel (XOS):** XOS freezes Termux 5 s after it leaves the screen, whatever
  the battery settings say, and Claude gets Bad Gateway. Turn that off with
  `phone-bridge xos-freezer off` (needs Wireless debugging). See
  [docs/CONNECTOR.md](docs/CONNECTOR.md#infinix-tecno-and-itel-xos-turn-off-xoss-freezer).
- Optional: `phone-wake boot on` starts listening at power-on. It needs the
  [Termux:Boot](https://github.com/termux/termux-boot) app, opened once.

## What each script does and changes

| Command | What it does | What it changes |
|---|---|---|
| `setup.sh` | Runs everything below in order, with a wake lock during setup | Termux packages, `~/.phone-kit/`, `$PREFIX/share/phone-agent-kit/`, four commands in `$PREFIX/bin` |
| `phone-wake setup` | Installs `python`, `python-pip`, `pulseaudio`, `termux-api`, `android-tools`, `bzip2`; installs the [sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx) speech engine from hash-pinned wheels; downloads a 3.3M-parameter keyword model (checksum checked); asks for the microphone once | Termux packages, Python site-packages, `~/.phone-kit/wake/` |
| `phone-wake start` | Records the mic with PulseAudio, spots the phrase on the phone's CPU, opens Claude Duet on a hit (5 s cooldown, short vibration) | Holds a wake lock while listening. Android shows the microphone dot |
| `phone-rc` | Starts `claude remote-control --name Phone --spawn same-dir` in `/root/phone`, with ask-first permissions, in the isolated sandbox (Ubuntu can't see Termux's or Android's files) | Wake lock while running |
| `phone-device-check` | Read-only report; writes JSON and text to `~/.phone-kit/reports/` and copies the JSON into the sandbox for Claude | Report files only |
| Ubuntu steps | `proot-distro install ubuntu`, then `curl`, `git` and Claude Code from Anthropic's installer (`https://claude.ai/install.sh`), version 2.1.321 or later | Ubuntu under `$PREFIX/var/lib/proot-distro/` |
| `phone-bridge` | Phone reports and controls for Claude through adb to the phone itself, Termux:API and `am`; the OK step, the change log, background jobs; with `--mcp`, the custom connector and a Cloudflare tunnel | `~/.phone-kit/bridge/`, `~/.phone-kit/jobs/`, files under `/root/phone/.phone/` and `/root/phone/screens/`, a wake lock while running |
| Sandbox | `/root/phone` in Ubuntu: a git repo with `CLAUDE.md` rules (stay in the folder, ask before installs or deletes, never send messages, commit after each task) | That folder |

Your sign-in is never read, stored or printed by these scripts. You sign in yourself.

**Permissions.** Claude Code threads on your own computer run in auto mode unless told
otherwise. `phone-rc` passes `templates/rc-settings.json`
(`"disableAutoMode": "disable"`, default mode "default"), so Claude asks before it
edits files or runs commands. Remove `--settings` from `bin/phone-rc` only if you
want auto mode.

## Undo

```bash
bash $PREFIX/share/phone-agent-kit/uninstall.sh            # asks first
bash $PREFIX/share/phone-agent-kit/uninstall.sh --dry-run  # shows what it would remove
```

It stops the wake word and deletes its model and settings, switches the bridge off with its
kill switch, backs up the sandbox to `~/phone-sandbox-<time>.tar.gz`, removes the four commands and the kit copy, removes
Ubuntu only if setup installed it (`--keep-ubuntu` keeps it), and deletes `~/.phone-kit`
(`--keep-logs` keeps it). It leaves the Termux packages and the speech engine and prints
the commands to remove them. Remove only the wake word with `phone-wake remove`.

## The wake word

- **Engine:** sherpa-onnx keyword spotting with the
  [GigaSpeech 3.3M zipformer model](https://github.com/k2-fsa/sherpa-onnx/releases/tag/kws-models)
  (Apache-2.0). It runs fully offline; audio never leaves the phone.
- **Any phrase:** the model is open vocabulary, so `phone-wake phrase` takes any English
  words. The kit spells the phrase into the model's word pieces itself (a small
  SentencePiece reader in `wake/listen.py`), which matched the official library on 20 of
  20 test phrases.
- **Tuning:** in `~/.phone-kit/wake/config`, raise `THRESHOLD` (default 0.2) if it wakes
  by mistake, lower it if it misses you. `phone-wake test my.wav` checks a 16 kHz mono
  recording.
- **Battery:** not measured yet. The model is small: it ran about 30 times faster than
  real time on one laptop CPU core (a phone core is slower), but continuous listening keeps the CPU and mic awake.
  Measure with `phone-device-check` before and after an hour.

### The honest limit

Claude Duet has no public link or Android intent that starts a voice call directly, and
neither does the regular Claude app (its assistant intents open text chat). So a wake
opens Claude Duet and you tap voice once.

When Claude Duet is your default digital assistant, a wake presses the assistant key instead
(`phone-wake mode auto`, the default), which starts its voice the way a long press on home does.
If that doesn't bring Claude Duet up, the wake opens its start screen. Both go through adb to the
phone itself (wireless debugging), because Android blocks Termux from opening apps while it's in
the background; each wake writes what came to the front in `phone-wake log`. Without adb it falls
back to Termux's own `am`.

The listener makes way on the microphone: while Claude Duet, another app or a phone call is
recording, it stops recording and waits, then listens again (`phone-wake mic` shows who has it;
`phone-wake mic off` turns this off). That also needs adb; without it, a Claude Duet call can lose
the microphone to the listener. `phone-wake duet` shows whether Android may stop Claude Duet in the
background, and `phone-wake duet unrestrict` turns its battery optimization off.

If the app can't be found, run `phone-wake app` to see what was detected, and
`phone-wake app <package>` to set it.

## What was tested

On a real phone, an Infinix GT 30 Pro (XOS, Android 15), in December 2026: setup, the bridge and its
watchdog, adb to the phone itself, Claude Code signed in inside Ubuntu, the connector from claude.ai
through a named tunnel, opening apps, a YouTube search and subscribe end to end through the connector,
and `phone-bridge doctor`. Found there and fixed:

- **XOS's freezer** stopped Termux in the background (Bad Gateway). It was turned off by hand with
  the same call `phone-bridge xos-freezer off` makes. `xos-freezer status` and doctor's check have run on
  the phone; `xos-freezer off` itself hasn't yet.
- **A notification over the app** took a tap meant for YouTube's search button and opened another
  app, which then got the typing. Taps now refuse a point that a notification covers, and taps and
  typing take `expect_package`. Read from Android's window list in tests only; not yet run on the phone.
- **App names**: "Claude" opened the regular Claude app when Claude Duet was meant. `open-app` and
  `expect_package` now take names ("Duet" is Claude Duet), from `[apps]` in config.toml and the names
  on the home screen. The helper that reads those names hasn't run on the phone yet; until it has,
  `[apps]` names and packages are what's tested.

On a Linux machine:

- `tests/run-tests.sh`: 70 checks with a fake Termux, fake sysfs and procfs, a fake
  proot-distro (both its new and old folder layouts), fake apt and installer, and fake
  `am`, `pm`, PulseAudio and microphone. It covers dry runs changing nothing, a full
  install, re-runs being idempotent, `phone-rc` arguments, the device report's numbers,
  the wake word end to end (a recording of "light up" in, `am start` for Claude Duet
  out), opening Claude Duet and making way on the microphone through a fake adb, and uninstall.
- The real speech engine and model, on the x86 build of the same sherpa-onnx version:
  synthetic "Hey Claude" from two different voices was caught in 4 of 4 clips at the
  default settings; unrelated sentences, "Okay Claude" and "Hey Jarvis" never woke it;
  "Hey Claudia" did.
- `tests/test_bridge.py` (also run by `run-tests.sh`): 116 tests of the bridge with fake
  adb, Termux:API, `am`, `pm`, proot-distro, tmux and cloudflared. They cover every report
  and control, refusing bad values before anything runs, blocked apps, masking in the log,
  the OK step (allow, deny, late OK, no replay, no use from the other channel), jobs and
  their notifications, the change log reaching `git log`, terminals in tmux, real-phone
  cases (adb gone, screen off or locked, slow or missing apps, Termux in front, no text
  field, a dying or stuck adb shell, a dropped tunnel, many calls at once, a failing
  notification, `phone-bridge doctor`), the watchdog (a dead bridge restarts, a dead address
  is reported once and a quick tunnel is never stopped over it, a named tunnel cut off from
  Cloudflare, a named tunnel whose address stays dead or a dead cloudflared it started itself is
  restarted, a round that comes minutes late is logged as the phone pausing Termux and fails
  `doctor`), XOS's freezer (turned off and read back, kept off by the watchdog, only on XOS, an
  unchecked Usf version, a refused call, the helper checked against its source), taps refused under a notification and typing refused
  when another app took over, app names (set names, home-screen names, candidates instead of a guess,
  no adb), Termux terminals only while turned on, boot start, the named tunnel
  touching only its own hostname, its dashboard token kept owner-only and never shown,
  the `phone` client end to end, a planted link in the sandbox, the full connector sign-in
  (registration, pairing code, PKCE, refresh rotation, lockout, rate limit, kill switch)
  and MCP itself.
- `tests/test_wake.py`: 16 tests of the wake word's Android side: who records, calls, the app in
  front, the assistant key with the start screen as fallback, leaving a running Duet call alone, and
  the listener letting go of the recorder and coming back.
- `shellcheck` on every script and `ruff` on the Python, with no warnings.

Not tested on a phone yet: the wake word (whether Termux's pip accepts the Android wheels,
microphone access through PulseAudio, Android's exact output for who records, the assistant
key starting Claude Duet's voice), battery
drain, whether Claude Code runs under `--isolated`, finding adb's port by mDNS, the
notification buttons, a restart with XOS's freezer kept off, long screen-off periods, the helper
that reads app names, a Termux terminal, and app testing (install, log, frames, recording).

## Sources

- Claude Code Remote Control: <https://code.claude.com/docs/en/remote-control>
- proot-distro: <https://github.com/termux/proot-distro>
- Claude Code on Android, community notes and a native alternative:
  <https://github.com/ferrumclaudepilgrim/claude-code-android>
- sherpa-onnx Android wheels for Termux: <https://pypi.org/project/sherpa-onnx/#files>
  and <https://github.com/k2-fsa/sherpa-onnx/pull/3922>
- Termux:API: <https://github.com/termux/termux-api>
- MCP transport (streamable HTTP) and authorization: <https://modelcontextprotocol.io/specification/2025-11-25>
- Claude custom connectors: <https://claude.com/docs/connectors/custom> and
  <https://claude.com/docs/connectors/building/authentication>
- Cloudflare quick tunnels: <https://developers.cloudflare.com/tunnel/get-started/quick-tunnels/>

## License

MIT. The wake model is Apache-2.0 and is downloaded, not included.
