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

The tunnel uses HTTP/2 by default (`[server] protocol`), since mobile networks often drop QUIC.

A **quick tunnel** needs no account, but its address changes every time the bridge starts,
and Cloudflare gives it no uptime guarantee. After each restart, remove the connector and add
it with the new address (and a new pairing code).

For a fixed address, use a **named tunnel** (free Cloudflare account and a domain you own):

```bash
cloudflared tunnel login
cloudflared tunnel create phone
cloudflared tunnel route dns phone phone.example.com
```

`~/.cloudflared/config.yml`:

```yaml
tunnel: phone
credentials-file: /data/data/com.termux/files/home/.cloudflared/<tunnel-id>.json
ingress:
  - hostname: phone.example.com
    service: http://127.0.0.1:8765
  - service: http_status:404
```

Then in `~/.phone-kit/bridge/config.toml`:

```toml
[server]
mcp = true
tunnel = "named"
tunnel_name = "phone"
public_url = "https://phone.example.com"
```

and `phone-bridge start`. The connector keeps working across restarts; Claude refreshes its
sign-in by itself for 30 days.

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
