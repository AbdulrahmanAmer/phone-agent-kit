# The phone bridge (phase 1)

The bridge is what lets Claude see and control the phone itself, not just run commands in
Ubuntu. It runs in Termux, outside Ubuntu, so Claude can ask it for things but can't change
its rules, its log or its OK step.

```
Claude Code in Ubuntu ──`phone status`──┐
                                         ├─► phone-bridge (Termux) ─► adb to this phone, Termux:API, am
Claude through the connector ──MCP──────┘        │  rules, OK step, log
                                                  └─► notification on the phone
```

## One-time setup

1. Run `setup.sh` (it adds `python`, `termux-api` and `android-tools`, and the `phone`
   command inside Ubuntu). Install the **Termux:API** app too.
2. Turn on **Wireless debugging**: Settings → Developer options → Wireless debugging.
   Android needs Wi-Fi for this, and many phones turn it off after a restart.
3. Pair adb with the phone itself, once. Tap **Pair device with pairing code**, keep that
   screen open in split screen with Termux, and run (port and code from that screen):

   ```bash
   phone-bridge adb-pair 37123 482916
   ```

   It then connects by itself. The connect port is the one under **IP address & Port**, not
   the pairing port, and Android changes it each time Wireless debugging turns on. The bridge
   looks it up again whenever the connection drops. If it ever can't, connect by hand with
   that port:

   ```bash
   phone-bridge adb-connect 40139
   ```
4. `phone-bridge check` lists anything missing, and whether adb reaches the phone.
5. `phone-bridge start`. Claude Code (`phone-rc start`) can now run `phone help`.

## What Claude can do

| Kind | Actions | Claude Code (`phone`) | Connector |
|---|---|---|---|
| read | `overview`, `status`, `apps`, `job-status`, `job-wait`, `job-list`, `actions-log`, `notify-me` | allow | allow |
| read | `term-read` (a terminal's last lines) | allow | allow |
| screen | `screenshot` (returns the picture), `screen-text` | allow | ask |
| control | `tap`, `tap-text`, `swipe`, `type-text`, `key`, `open-app`, `open-chat`, `dnd`, `brightness` | allow | ask |
| job | `job-start`, `job-stop`, `term-start`, `term-run`, `term-keys`, `term-stop` | allow | ask |
| read | `test-check` (prints OK when app testing can reach adb) | allow | allow |
| test | `apk-install` (an .apk under /root/phone), `logcat` (one app's log), `frames` (dumpsys gfxinfo), `record-start`, `record-stop` (video to screens/) | allow | deny |

Every action answers with what it can show: **Done** when it checked the result (for example
`open-app` sees the app in front), **Sent** when Android accepted it but nothing can confirm
the app took it (pass `screenshot=true` to see), or **Failed** with the reason, such as the
screen being off or locked. Taps, keys and checks share one open adb shell, so they don't
start adb each time.

**Pop-ups and apps that take over.** A notification can drop over the app between two calls.
`tap` and `tap-text` read Android's own list of windows first and refuse when another app's window
(a heads-up notification, a system panel) would take the touch at that point; they say which one,
and Claude can wait a few seconds and try again. `tap`, `tap-text`, `type-text` and `key` (enter,
delete, tab) also take `expect_package`: they refuse, and send nothing, when a different app is in
front, for example after a notification tap opened another app. `open-app` waits a second after the
app comes up and says so if something else came to the front.

**Apps by name.** `open-app` and `expect_package` take an app's name as well as its package: "Duet"
is Claude Duet (`com.anthropic.aibo`) and "Claude" the regular Claude app (`com.anthropic.claude`).
Names come from `[apps]` in `config.toml` first, which you can edit, then from the names on the home
screen, which a small helper (`bridge/android/AppLabels.java`) reads through adb and the bridge keeps
in `apps.json`. Case doesn't matter; an exact name wins over one that only starts with it, and a name
that fits more than one app comes back with the candidates rather than a guess. `apps` lists each
app's name and package. Without wireless debugging, only `[apps]` names and packages work.

**Terminals.** `term-start` opens a tmux terminal inside the isolated Ubuntu sandbox:
`ubuntu` for a shell, or `claude` to start Claude Code in one step. A `termux` terminal runs in
Termux itself, so Claude can run `adb shell`, `logcat`, `dumpsys` or `phone-bridge doctor` with no
screen involved; it is off until you run `phone-bridge termux-terminal on`, because it can do
anything Termux can, including changing the bridge's own settings and approving its own requests.
Its names start with `termux` (`termux`, `termux-logs`). Every call is in the change log,
`phone-bridge termux-terminal off` closes them, and so does the kill switch. Terminals run in tmux,
apart from the bridge, so they stay open when the bridge restarts. `term-run` types and
presses Enter, `term-keys` presses keys like `1`, `enter` or `ctrl-c`, and both return the
terminal's screen, so Claude sees what happened instead of guessing. Watch one in Termux with
`tmux attach -t pk-claude` (detach with Ctrl+B, then D). They need `pkg install tmux`.

Claude Code is set to **allow** because it already asks you in Claude Duet before every
command it runs. Change any level in `~/.phone-kit/bridge/config.toml` (allow, ask, deny),
then `phone-bridge stop && phone-bridge start`. `phone-bridge policy` shows what is set.

- **ask** means the phone shows a notification, "Claude asks: …", with **Allow** and
  **Deny**. Nothing happens until you press Allow. If you take longer than 10 seconds, Claude
  is told it's waiting and can check again later with `approval_check`. Requests expire
  after 5 minutes and run at most once.
  If tapping Allow does nothing, run `phone-bridge approve ID` in Termux (the ID is in the
  notification), and see `~/.phone-kit/bridge/buttons.log` for what the button ran.
  To stop being asked at all, run `phone-bridge approvals off`: every "ask" then runs at once,
  a quiet notification shows the latest action, and `phone-bridge log` lists them. "deny",
  blocked apps and the kill switch still hold. `phone-bridge approvals on` brings the step back.
- **Blocked apps.** While a banking, wallet, payment, crypto, authenticator or password app
  is in front, screenshots, reading the screen, taps and typing are refused, and
  `open-app` refuses to open one. The list is in `config.toml` under `[privacy]`.
- **App testing** is for Claude Code's own builds. Ubuntu can't reach adb, so it asks the bridge:
  `apk-install` takes only an .apk inside `/root/phone` and reads its package first (a blocked
  one is refused); `logcat` shows only that app's process; a screen recording stops and is thrown
  away when a blocked app comes to the front. The connector doesn't get these unless you set
  `[mcp] test` in `config.toml`.
- `open-chat` opens a WhatsApp chat, optionally with a draft in the box. It never presses
  send; you do.

## The five Gate 1 tasks

Ask from a Claude Duet call, through Remote Control (`phone-rc start`) or the connector:

| Task | Action |
|---|---|
| Battery and storage report | `phone status` |
| Turn on Do Not Disturb | `phone dnd on` (or `priority`, `alarms`, `off`) |
| Open WhatsApp to a chat without sending | `phone open-chat +201001234567 --draft "On my way"` |
| Screenshot and describe the screen | `phone screenshot`, then Claude reads `/root/phone/screens/…` (or `phone screen-text`) |
| List installed apps | `phone apps` (names and packages) |

Gate 1 passes when at least 4 of 5 work with no PC, every change was asked first, and every
change is in the change log (`git log -- .phone` in `/root/phone`).

## Job-done updates ("wake up and tell me")

- `phone job-start "make build" --name build` runs a command in the sandbox in the
  background. It keeps running after the call or the session ends.
- When it ends, the phone shows "Phone job finished: build" (only the name and exit code,
  never output), and tapping it opens Claude Duet.
- A summary lands in `/root/phone/.phone/jobs/<id>.md` and `.phone/last-job.md`, so the next
  Claude session starts with the result. `phone overview` lists jobs that finished since
  Claude last looked, once.
- To have Claude report back in the same conversation, Claude runs `phone job-wait ID` as a
  background task; when it returns, Claude replies with the result in that thread.
- The kit can't post into your Claude Duet chat by itself: there is no way for it to write
  there. The notification, the summary file and Claude's own reply are how you hear back.

## Change log and personal data

- Every call, from either channel, goes into `~/.phone-kit/bridge/actions.jsonl` in Termux,
  where Claude can't edit it. Message text and phone numbers are masked as
  `<number ending 67>` or `<9 characters>`. `phone-bridge log` shows it.
- A copy goes to `/root/phone/.phone/actions.txt`, and the bridge commits the `.phone`
  folder to the sandbox's git history about once a minute, as "Phone bridge".
- **Isolation.** Claude Code and jobs run in Ubuntu with `proot-distro login --isolated`.
  By default proot-distro shows Ubuntu your Termux home, Termux's programs and the phone's
  shared storage (photos, downloads). Isolated, Ubuntu sees none of those, so Claude can't
  read your files or press the bridge's Allow for you. Set `PHONE_ISOLATED=0` only to debug.
- The bridge writes into Ubuntu without following links, so a link planted in the sandbox
  can't redirect a write into Termux.
- Screenshots stay in `/root/phone/screens/` for 24 hours and are never committed.

## Every phone-bridge command

```
phone-bridge start [--mcp] [--tunnel quick|named|none]   start (with the connector)
phone-bridge stop                stop the bridge, its watchdog and the tunnel
phone-bridge retunnel            new tunnel and pairing code; the bridge keeps running
phone-bridge boot on | off       start the bridge when the phone starts (Termux:Boot)
phone-bridge named HOST [--token] | off   fixed address on your own Cloudflare domain
                                 (--token: tunnel made in the dashboard), or back to quick
phone-bridge doctor              try each live path once (adb, screen, keys, tmux, Termux:API,
                                 XOS freezer, wake lock) and print PASS or FAIL with its time
phone-bridge kill                kill switch: tunnel, bridge and terminals off,
                                 every connected app signed out, waiting requests denied
phone-bridge status | check | policy | log [N] | pending
phone-bridge approve ID | deny ID        what the notification buttons run
phone-bridge approvals [on|off]         off: "ask" runs without asking (deny and blocked apps hold)
phone-bridge pair                new pairing code for the connector
phone-bridge token new | off     fixed token for apps that send a header
phone-bridge call ACTION ...     run an action yourself
phone-bridge adb-pair PORT CODE  pair adb with this phone once
phone-bridge adb-connect PORT    connect by hand, with the port under IP address & Port
phone-bridge xos-freezer off | on | status [--any-version]
                                 Infinix, Tecno, itel: stop XOS freezing Termux in the
                                 background (see docs/CONNECTOR.md); needs adb
phone-bridge termux-terminal on | off | status
                                 let Claude open terminals in Termux itself (adb, phone-bridge)
```
