# Use the phone from Claude as a custom connector (MCP)

This adds the phone to Claude as a connector, the same way you add any app. Claude can then
use the phone's tools in any conversation, including Claude Duet calls, with **no Claude
Code session and no Claude Code usage**. It's an alternative to Remote Control (`phone-rc`);
you can use either or both.

How it works: `phone-bridge` serves MCP on `127.0.0.1:8765`, and a Cloudflare tunnel gives it
an `https://` address. Claude signs in with OAuth; you approve it with a one-time pairing
code shown in Termux. Anything that changes the phone still asks you on the phone first.

## 1. Start it on the phone

```bash
pkg install cloudflared
phone-bridge start --mcp
```

It prints:

```
Connector address:  https://<random-words>.trycloudflare.com/mcp
Pairing code:       48291637   (one use, 10 minutes; new one: phone-bridge pair)
Kill switch:        phone-bridge kill
```

## 2. Add it in Claude

Do this on claude.ai or the Claude desktop app, signed in to the account you use in
Claude Duet (any plan; the Free plan allows one custom connector):

1. **Customize → Connectors → Add custom connector.**
2. Give it a name, such as Phone, and paste the connector address from step 1 as the URL.
3. Leave the OAuth Client ID and Secret empty, so Claude registers itself. Click **Add**.
4. Click **Connect**. A page "Connect your phone" opens. Type the pairing code, click
   **Connect**. You're sent back to Claude.
5. In a conversation, turn the Phone connector on, and ask "What's my phone's battery?"
   Claude calls `overview` or `status`.

The auth method can't be changed after adding. To start over, remove the connector and add
it again.

### If adding it fails

Run `phone-bridge check`. It tests each hop and prints status codes only, never the address
or the pairing code, so you can share its output:

- **On this phone** should be 200 / 401. Anything else: `phone-bridge stop`, then `phone-bridge start --mcp`.
- **Tunnel** should have 1 or more connections to Cloudflare.
- **Public address** should be 200 / 401. A 530 means the tunnel isn't live yet; a 502 means it can't
  reach the bridge. If it's 200 / 401 here but Claude still fails, the connector has an older address:
  remove it and add it again with the address `phone-bridge status` shows.

## 3. Keep the address

Two ways, both free. Pick one.

### A. Quick tunnel (no domain needed, the default)

`phone-bridge start --mcp` starts the bridge, the tunnel and a **watchdog**. The address lives as
long as the cloudflared process lives:

- **Network drops** (Wi-Fi off, mobile data gone, switching networks, for seconds or minutes) don't
  change it. cloudflared reconnects by itself and keeps retrying forever; Claude's calls fail only
  while the phone is offline.
- The watchdog checks once a minute. It restarts the bridge if it died (the address stays), never
  stops a quick tunnel's cloudflared over errors, and sends a notice (with no address in it) when the public address
  has been dead for 5 minutes, and again when it's back.
- `phone-bridge boot on` starts everything about 30 s after the phone starts (needs the
  Termux:Boot app, opened once). The wake lock keeps Termux running with the screen off.

**What still changes the address**, so you remove and re-add the connector:

- the phone restarts (Termux:Boot brings the bridge back, with a new address and a notice);
- Termux is force-closed, or Android kills it;
- `phone-bridge stop`, `kill` or `retunnel`;
- Cloudflare drops the quick tunnel. Quick tunnels are for testing and have no uptime guarantee,
  so this can happen without warning.

After any of these: `phone-bridge status` shows the new address on the phone, `phone-bridge pair`
gives a code, then remove and re-add the connector. `phone-bridge retunnel` makes a new tunnel by hand.

Things that help it last: Termux's battery use set to Unrestricted; Termux locked in recent apps;
on Android 12 and later, **Developer options > Disable child process restrictions** (the "phantom
process killer" otherwise stops background processes); HTTP/2 (the default here), since mobile
networks often drop QUIC.

### B. Named tunnel on your own domain (fixed address)

If a domain of yours is on Cloudflare (free plan is fine), the address never changes: restarts,
reboots and a new tunnel all keep it. Only one DNS record is added, for the hostname you pick;
the domain's other records, like its websites, aren't touched, and the setup stops if that
hostname already has a record.

There are two ways to set it up. Both use HTTP/2, the watchdog and boot start the same way.
Because the address stays the same, the watchdog also restarts cloudflared when it keeps running
but has had no connection to Cloudflare for 2 minutes in a row (it asks cloudflared's own status
page on 127.0.0.1, at the port cloudflared logs when it starts), or when the public address has
failed 2 checks in a row though cloudflared still counts its connections (links that are open on
the phone but dead on the way). On a network that cuts long connections, that
brings Claude's calls back within about 2 minutes instead of leaving them failing with 530.

**Made in the dashboard (no sign-in on the phone).** Use this if `cloudflared tunnel login`
times out or never downloads its file.

1. In the Cloudflare dashboard, open **Networking > Tunnels** (older accounts: **Zero Trust >
   Networks > Tunnels**), press **Create a tunnel**, name it `phone-kit`, press **Create Tunnel**.
2. On the install page, copy the install command. The token is the long text in it that starts
   with `eyJ`. Don't run that command on the phone.
3. Open the tunnel's **Routes** tab, **Add route > Published application**: subdomain `phone`,
   your domain, service URL `http://localhost:8765`, then **Add route**.
4. On the phone: `phone-bridge named phone.example.com --token`, and paste the token (or the
   whole command) when asked. Nothing shows while you paste. It's kept owner-only in
   `~/.phone-kit/bridge/tunnel.token`, handed to cloudflared in its environment, and never
   printed or logged.

**Made from the phone (cert sign-in).**

1. Once, sign in to Cloudflare: `cloudflared tunnel login`. Open the link it prints, pick the
   domain, press **Authorize**.
2. `phone-bridge named phone.example.com` creates the tunnel `phone-kit` and adds the one record.

Then for either: `phone-bridge stop; phone-bridge start --mcp`, and add the connector with
`https://phone.example.com/mcp` one last time.

`phone-bridge named off` goes back to quick tunnels and deletes a saved token.

**Optional extra lock: Cloudflare Access.** The connector already needs your pairing code and its
own sign-in. To also ask for your email code, make a self-hosted Access application for
`phone.example.com` with the path `authorize` **only**. Claude's servers call `/mcp`, `/token`,
`/register` and `/.well-known/...` without a browser, so putting Access on the whole hostname would
break the connector; `/authorize` is the one page you open in a browser while connecting.

## 4. Keep Termux running

Many Android phones freeze or cut the network of apps in the background to save battery. When
that happens to Termux, the bridge, the watchdog and the tunnel all stop at once and Claude gets
`Bad Gateway` until Termux is opened again. The watchdog notices afterwards: a round that comes
minutes late is logged as `the phone paused Termux`, and `phone-bridge doctor` then fails
**stays awake**. Turn these off for **Termux** (and **Termux:API**, **Termux:Boot**). Menu names
vary by phone and system version.

Every phone:

- Settings → Apps → Termux → Battery → **Unrestricted** (`phone-bridge doctor` checks this).
- Keep the Termux notification with its wake lock on: `phone-bridge start` takes it.
- Lock Termux in the recent-apps screen so cleaning recents doesn't close it.

Infinix and Tecno (XOS / HiOS), from
[Salestrail: Infinix devices](https://intercom.help/salestrail/en/articles/10506772-infinix-devices)
and [Don't kill my app: Tecno](https://dontkillmyapp.com/tecno):

- Battery Lab (or Power Marathon) → Battery Optimization → Termux → **Unrestricted**, and turn
  off **Power Saving Management For Apps** for Termux.
- Apps Management → More Settings → Auto-start Management (or Phone Master / XManager →
  Auto Start) → Termux **on**.
- Settings → Apps → Termux → Battery Saver → **Allow Background Running**, and Other
  Permissions → **Allow Background Launch** and **Allow Run in Background**.
- Battery settings: turn off **Screen off sleep**, **Screen off push block**, **Sleep Mode
  Optimization** and **Power Boost** (Power Marathon).

Android's own freezer for cached apps
([Android docs: cached apps freezer](https://source.android.com/docs/core/perf/cached-apps-freezer))
can be switched off under Developer options → **Suspend execution for cached apps**, where the
phone offers it. It only affects apps Android has already cached, so the settings above matter more.

## Security

- The bridge listens only on `127.0.0.1`; the tunnel is the only way in.
- Every MCP call needs a sign-in token. Claude gets one only after you type the pairing code,
  which shows only in Termux (never in a notification), works once, expires in 10 minutes and
  locks after 5 wrong tries. Only Claude's own return addresses
  (`https://claude.ai/api/mcp/auth_callback`, `https://claude.com/...`) and local ones for
  Claude Code can register.
- Tokens last 1 hour; refresh tokens 30 days and work once each. Only their hashes are
  stored, in `~/.phone-kit/bridge/` (owner-only files). After 20 failed tries an address is
  blocked for 10 minutes.
- Through the connector, screen, control and job actions ask on the phone first by default.
- **Kill switch:** `phone-bridge kill` closes the tunnel, stops the bridge, closes its
  terminals, signs every connected app out and denies waiting requests. To use the
  connector again: `phone-bridge start --mcp`, then **Connect** again in Claude with a new
  pairing code.

## Claude Code on the phone, in a terminal

`term_start` with `where = claude` starts Claude Code in a tmux terminal inside the isolated
sandbox; `term_run`, `term_keys` and `term_read` type into it and read it back.

- It uses the ask-first settings from `phone-rc` when they exist.
- It's signed in to **whichever Claude account you choose**, and uses that account's Claude
  Code usage. You sign in yourself, once, by attaching to the terminal.
- Watch it live in Termux: `tmux attach -t pk-claude` (detach with Ctrl+B, then D). The
  kill switch closes it.

## Which account goes where

| Path | Needs Claude Code signed in? | Whose usage |
|---|---|---|
| Remote Control (`phone-rc start`) | Yes, to the **same** account as Claude Duet | That account's Claude Code usage |
| Connector, phone tools only | No | Normal chat usage of the account that added the connector |
| Connector + Claude Code in a terminal | Yes, to **any** account you pick | The picked account's Claude Code usage |

## Other clients

- **Claude Code** on another computer:
  `claude mcp add --transport http phone https://<address>/mcp`, then `/mcp` to sign in
  (it uses a local return address, which the bridge accepts).
- **Apps that send a header** instead of signing in: `phone-bridge token new` prints a fixed
  token once; send it as `Authorization: Bearer <token>`. `phone-bridge token off` removes it.
  Claude's own "request headers" option is limited to some organizations; prefer the sign-in.

## Limits

- JSON responses only, no streaming: quick tunnels don't carry server-sent events, and every
  phone tool answers within a minute.
- The phone has to be awake enough to answer: the bridge holds a Termux wake lock, but do
  the [keep-alive steps](../README.md#keep-it-running).
- Sources: Claude's custom connector and authentication docs
  (<https://claude.com/docs/connectors/custom>,
  <https://claude.com/docs/connectors/building/authentication>), Cloudflare quick tunnels
  (<https://developers.cloudflare.com/tunnel/get-started/quick-tunnels/>).
