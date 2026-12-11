# hermes-mobile-plugin

Server-side companion plugin that lets the (separate) Hermes mobile app
talk to a running [hermes-agent](https://github.com/NousResearch/hermes-agent)
over a **private network** (Tailscale/VPN). Works against stock
hermes-agent — no fork changes, nothing exposed to the public internet.

## What it provides

| Surface | What it does |
| --- | --- |
| **Auth provider** (`mobile-device`) | Per-device dashboard sessions: ~15-minute access tokens, 30-day rotating refresh tokens, SHA-256 hashes only at rest, refresh-token **reuse detection** (replaying an older rotated-out token revokes the whole device; the immediately-prior token is forgiven and re-rotated, so a client that's one rotation behind self-heals). Devices live in `~/.hermes/mobile/devices.json`. |
| **CLI** (`hermes mobile`) | `pair` (mint a device + QR), `devices` (list), `revoke <device_id>`. |
| **Platform adapter** (`mobile`) | Makes a paired phone a cron-delivery / `hermes send` target (`mobile:<device_id>`): messages append to a per-device mailbox (`~/.hermes/mobile/mailbox/<device_id>.jsonl`) and fire a **redacted** Expo push ("New message from Hermes"). |
| **Dashboard API** (`/api/plugins/mobile/…`) | `POST /push-token` (register the device's Expo push token), `GET /mailbox` (return + drain queued messages), `GET /me` (device self-info). These routes require a `mobile-device` session — other providers' sessions get 403. |
| **Memory API** (`/api/plugins/mobile/memory/…`) | CRUD for hermes' built-in memory files `MEMORY.md` / `USER.md` (`~/.hermes/memories/`): `GET /memory/files` (list with size/mtime), `GET /memory/files/{name}` (read), `PUT /memory/files/{name}` (atomic full-file replace, ≤ 256 KiB). Open to **any** authenticated dashboard session (browser or device); file names are matched against a fixed allowlist and never path-joined. Full contract: [`docs/MEMORY_API.md`](docs/MEMORY_API.md). |

## Install

```sh
git clone https://github.com/gldc/hermes-mobile-plugin
cd hermes-mobile-plugin
./install.sh                      # symlinks the repo into ~/.hermes/plugins/hermes-mobile
hermes plugins enable hermes-mobile   # user plugins are opt-in
```

`install.sh` is idempotent and refuses to overwrite anything at
`~/.hermes/plugins/hermes-mobile` that is not a symlink.

Optional: `pip install qrcode` for terminal QR rendering during pairing
(without it, `hermes mobile pair` prints the JSON payload to copy
manually).

### Uninstall

```sh
hermes mobile devices            # note any paired devices
hermes mobile revoke <device_id> # revoke each device (recommended)
rm ~/.hermes/plugins/hermes-mobile
rm -rf ~/.hermes/mobile          # device records + mailboxes (optional)
```

## Pairing walkthrough

1. **Bind the dashboard to your tailnet.** Run the dashboard on the
   Tailscale interface (a non-loopback bind engages gated auth mode, so
   every request needs a valid session). The default pairing port is
   `9119`.
2. **Mint a device** on the gateway host:

   ```sh
   hermes mobile pair --name "my-iphone"
   # explicit URL if auto-detection picks the wrong interface:
   hermes mobile pair --name "my-iphone" --url http://100.x.y.z:9119
   ```

   This prints (and QR-encodes) a JSON payload:
   `{"url": "...", "rt": "<refresh token>", "device_id": "..."}`.
3. **Scan the QR with the mobile app** (or paste the JSON). The app
   stores the credentials in the iOS Keychain and bootstraps a session
   by sending one request with only the `hermes_session_rt` cookie —
   the auth middleware calls this plugin's `refresh_session`, which
   rotates the token and returns fresh `hermes_session_at` +
   `hermes_session_rt` cookies.
4. **Done.** The app registers its Expo push token via
   `POST /api/plugins/mobile/push-token` and syncs agent-initiated
   messages from `GET /api/plugins/mobile/mailbox`.

Re-pairing (run `pair` again, revoke the old device) is the recovery
path for an expired or revoked refresh token.

### Sending to the phone

Once paired, the device is a normal platform target whose **`chat_id` is the
device id** (16 hex characters, shown by `hermes mobile devices`, or in the
app's Settings → Device). Address it as `mobile:<device_id>` (case and
surrounding whitespace are ignored). Names are **not** accepted as targets —
they are not unique.

> **hermes ≥ 0.21 has no agent-callable `send_message` tool** (upstream removed
> it on purpose). Agent → phone delivery is cron-only: the agent schedules a job
> with the `cronjob` tool and `deliver=mobile` or `deliver=mobile:<device_id>`.

- **Cron / scheduled delivery:** `deliver=mobile:<device_id>` targets one
  device. Bare `deliver=mobile` uses the default device: set
  `MOBILE_HOME_CHANNEL=<device_id>` in the gateway environment.
- **From a shell:** `hermes send -t mobile:<device_id> "text"`. It runs out of
  process (no gateway needed): the plugin's standalone sender appends to the
  mailbox and fires the same redacted push as the gateway. Run it as the gateway
  user (the image's `docker exec … hermes` shim already drops to it); as root
  (`HERMES_DOCKER_EXEC_AS_ROOT=1`) it refuses rather than create root-owned
  mailbox files the gateway can't read.
- **hermes 0.20 (`send_message` tool):** `send_message(target="mobile:<device_id>")`.
  For a bare `send_message(target="mobile")`, set a home channel in
  `~/.hermes/config.yaml`:

  ```yaml
  platforms:
    mobile:
      home_channel:
        platform: mobile
        chat_id: <device_id>
        name: my-iphone
  ```

An unknown id fails with ``no paired device <id> — see `hermes mobile devices` ``
and a revoked one with `device <id> is revoked`, both before anything is written.

> **Note:** `hermes send --list` does **not** enumerate paired devices —
> `mobile` is outbound-only, so the channel directory (built from live
> connections + inbound session history) has nothing to show for it. Get ids
> from `hermes mobile devices`.

### Session-stop notifications

When a run you started from the app stops — finished, blocked on an approval, or
the agent asks you a question (`clarify`) — and you're not in the app, Hermes
pushes a redacted "come back" notification (also for finished cron runs):
"Your session is ready — tap to check", "Hermes needs your approval", or
"Hermes has a question". A tap opens that session. The device you're using stays
silent (the app suppresses the banner while foreground). The app binds its device
to each session via `POST /api/plugins/mobile/session-claim` so the gateway knows
where to push.
Duplicate approval prompts that hermes coalesces push once, and repeated clarify
questions in one session push at most once per 30 seconds. There is no push for
sudo or secret prompts (hermes exposes no hook for them); those cards appear only
while the chat is open. Enabled by default; disable with
`MOBILE_NOTIFY_ON_SESSION_END=0`. Requires a gateway restart to load the hooks.
To diagnose a missing push, enable `DEBUG` logging for
`hermes_mobile.session_notify` — each ending/approval/clarify session logs whether
it resolved to a device (a silent run that logs "unclaimed" is an attribution miss,
not a push-delivery failure).

## Security notes

- **Private-network only.** The gateway is never exposed publicly:
  bind the dashboard to the Tailscale/VPN interface. Transport
  encryption comes from WireGuard; nothing here weakens the dashboard's
  gated auth mode (it adds a provider, it doesn't bypass the gate).
- **The pairing QR contains a live secret.** The printed JSON embeds a
  working 30-day refresh token. Treat the QR/terminal output like a
  password; the CLI warns accordingly. Anyone who captures it can act
  as that device until you `hermes mobile revoke <device_id>`.
- **Tokens are hashed at rest.** `devices.json` stores SHA-256 hashes
  only, written atomically with `0600` permissions. Refresh tokens
  rotate on every use, and replaying an *older* rotated-out token
  (two+ rotations back) revokes the device (stolen-token containment).
  A replay of the *immediately-prior* token is forgiven and re-rotated —
  the client is one rotation behind (a lost/retried response, or the app
  resuming from background before it persisted the new token), so it
  self-heals regardless of elapsed time rather than getting locked out.
- **Concurrent writers are serialized.** Every change to `devices.json` holds a
  process-wide lock plus an `flock` on the sidecar `devices.json.lock`, so token
  refreshes (threaded at hermes ≥ 0.21) and `hermes mobile pair`/`revoke` from
  another process cannot lose each other's updates. A crashed writer never leaves
  a stale lock. If the CLI runs as root (e.g. `HERMES_DOCKER_EXEC_AS_ROOT=1`; the
  image's exec shim normally runs `docker exec … hermes` as the gateway user), the
  files are handed back to the store directory's owner, and a store directory that
  root creates is handed to its parent's owner, so the gateway user can still read
  them. A write that cannot take the lock within 10 s fails as a transient error
  (the phone retries; it is never asked to re-pair); if the lock file cannot be
  opened or `flock` is unsupported, the store logs a WARNING and serializes
  writers in-process only.
- **Push is redacted by default.** Notification payloads transit Expo
  and APNs, so the adapter sends only "New message from Hermes" — never
  message content. The mailbox (fetched over the VPN) is the source of
  truth; push is a best-effort "go look" signal, and push failures
  never block delivery. Logged Expo errors mask the push token
  (Expo echoes it in `DeviceNotRegistered` tickets).
- **Per-device blast radius.** Each phone has its own credential chain;
  revoking one device touches nothing else.

## Development

```sh
# hermes-agent source on PYTHONPATH (read-only); run at EVERY supported tag.
# v1.0.0 needs a Python 3.14 env synced from its uv.lock (see ci.yml).
for T in v2026.8.18 v2026.9.24 v1.0.0; do
  D="$HOME/.cache/hermes-core/${T}"; mkdir -p "$D"
  git -C /path/to/hermes-agent archive "${T}" | tar -x -C "$D"
  PYTHONPATH="$D" python -m pytest tests/ -q
done
# Locking tests on another filesystem (e.g. Unraid shfs):
HERMES_MOBILE_LOCKTEST_DIR=/mnt/user/appdata/hermes-locktest python -m pytest tests/test_device_store_locking.py -q
```

CI (`.github/workflows/ci.yml`) runs the same loop on every PR and push to `main`.
Each core is a matrix leg: upstream `NousResearch/hermes-agent` at the tag's pinned
commit on `PYTHONPATH`, with the core's own dependencies installed: from
`pyproject.toml` on Python 3.13 for the 0.x tags, and from `uv.lock` on Python 3.14
for v1.0.0. A separate job runs `ruff check .` and `ruff format --check .`
(ruff 0.14.10).

Layout: `hermes_mobile/` (device_store, auth_provider, cli, push,
mailbox, adapter, plugin_api), `dashboard/` (manifest + router shim the
dashboard web server imports), root `__init__.py` + `plugin.yaml`
(hermes directory-plugin entry point), `docs/CONTRACTS.md` (the exact
hermes surfaces this plugin builds against), `docs/MEMORY_API.md` (the
memory-file route contract the mobile app consumes).
