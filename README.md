# runcat-claude

A [RunCat Neo](https://github.com/runcat-dev/RunCatNeo) Custom Metrics source that shows your
Claude account's 5-hour / 7-day rate-limit usage — and, unlike the official
[`claude-code` sample](https://github.com/runcat-dev/RunCatNeo/tree/main/docs/samples/claude-code),
updates whether you're using the Claude Code **CLI** or the Claude **desktop app**.

```text
macOS Keychain (Claude Code-credentials)
        │  read via `security`, refreshed + written back if expired
        ▼
runcat-oauth-usage.py ──▶ GET api.anthropic.com/api/oauth/usage
        │  every 3 min, via launchd
        ▼
~/.claude/runcat-oauth-usage.json ──▶ RunCat Neo Custom Metrics card
```

## Why this exists

RunCat Neo's official Claude Code sample writes its Custom Metrics JSON from Claude Code's
`statusLine` hook. That hook is a **CLI-only** feature — Claude Code fires it once per turn when
you're driving a terminal session, but the Claude desktop app never calls it. If you split your
time between the terminal and the desktop app, the official card silently goes stale the moment
you leave the terminal, with no error shown (verified empirically: the `runcat-usage.json` mtime
simply stops advancing).

This sample sidesteps the hook entirely. Claude Code stores its own OAuth token in the macOS
Keychain and uses it to call Anthropic's account-level usage endpoint. That endpoint reports
usage for the account as a whole, so polling it on a timer works no matter which client (or none)
you're currently using.

**Run this alongside the official sample, not instead of it.** The official one is still the only
way to get live `Model` / `Context` rows (those only exist inside an active session, no
account-level API exposes them) — you just accept that they only update in CLI sessions. This one
adds a second, always-fresh `5h` / `7d` card.

## Setup

1. Make sure you've signed in at least once: `claude` (any prompt, then exit).
2. Run the installer:
   ```bash
   ./install.sh
   ```
   This copies `runcat-oauth-usage.py` to `~/.claude/`, installs a launchd LaunchAgent that runs it
   every 3 minutes, and runs it once immediately so you can see it work.
3. In RunCat Neo, open **Settings → Metrics → Custom Metrics**, click **Add Custom Metrics
   Source**, and choose `~/.claude/runcat-oauth-usage.json` (press `⌘⇧.` in the open panel to show
   hidden files). The card appears immediately.
4. Optional: click the Metrics Bar and flip the source's toggle to show the busier of the two
   windows (`metricsBarValue`) directly in the menu bar.

To remove it: `./uninstall.sh`.

## What it displays

- **5h**, **7d** — percentage of each rate-limit window used, plus when it resets: `23% (~14:30)`
  when the reset falls later today, `61% (~8/6 03:00)` when it crosses into another day.
- Rows are omitted (not zeroed) if the API doesn't report a window — e.g. brand-new accounts
  before their first request, or a window that comes back in an unexpected shape. If neither row
  survives, the script errors out and leaves the previous snapshot alone rather than writing a
  card that reads 0%.

## Security

- **Reading** the token is read-only, via the same `security find-generic-password -w` call these
  tools all use. It's held in memory only, for the length of one HTTPS request — never written to
  disk, never logged.
- **Refreshing** it is the part worth understanding before you install this. Claude Code's access
  token is short-lived (roughly an hour) and normally auto-refreshes every time the CLI runs — if
  you're only using the desktop app for a while, the CLI's Keychain token just sits there and
  expires, which is exactly the situation this script exists to route around. So when the token is
  expired (or a request comes back `401`), it POSTs the `refreshToken` to Anthropic's OAuth token
  endpoint and writes the new `accessToken`/`refreshToken` back into the *same* Keychain item with
  `security add-generic-password -U` (updates in place — never deletes or recreates the item).
  This is the same `refresh_token` grant, client ID, and endpoints several other open-source Claude
  usage trackers already use; it also means your regular `claude` CLI login keeps working, since
  it's the same credential being kept fresh.
  - That write-back happens *immediately* after a successful refresh, before the usage request is
    even attempted. The token endpoint may rotate the refresh token — retiring the old one the
    moment it responds — so persisting late would mean a subsequent failure (API down, response
    shape changed) strands your account on a refresh token the server no longer honors, breaking
    `claude` itself.
  - The macOS `security` CLI has no way to pass that write value except as an argument, so for the
    brief moment `add-generic-password` runs, the full credentials JSON is visible in this
    process's argv to anything else on the same Mac with `ps`/proc access (not sent anywhere).
  - Which item gets updated is never guessed. Generic-password items are keyed by
    (service, account), so the script reads the existing item's `acct` attribute off the item
    itself; if it can't, it skips the write with a warning rather than risk creating a second
    `Claude Code-credentials` item. It also treats a *failed* Keychain read differently from an
    empty one — only a genuine "not found" falls back to `~/.claude/.credentials.json`, so a
    transient failure can't silently redirect your refreshed token to the wrong store.
  - Set `RUNCAT_NO_KEYCHAIN_WRITE=1` to disable this entirely — the script still refreshes the
    token to keep working, it just keeps the refreshed one in memory only, so it repeats the
    refresh call on every scheduled run instead of persisting it. `true`/`yes`/`on` work too;
    anything else, **including `0`**, leaves write-back enabled. If it's set in your shell when
    you run `./install.sh`, the installer copies it into the plist for you.
- Claude Code's Keychain item normally allow-lists the `security` binary, so both the read and the
  write should happen silently with no Keychain prompt. If macOS *does* prompt, choose **Always
  Allow**; if you choose **Deny**, the script fails closed and prints why to stderr /
  `~/Library/Logs/runcat-oauth-usage.log`.
- Neither `GET /api/oauth/usage` nor the token-refresh endpoint is **publicly documented** by
  Anthropic — both are the same ones the Claude Code CLI and desktop app use internally, identified
  by inspecting several existing open-source Claude usage trackers that already rely on them. They
  may change or disappear without notice. This script fails closed (prints an error, leaves the
  Keychain item and the last-good JSON snapshot untouched) rather than ever writing garbage.
- Nothing here talks to any server other than `api.anthropic.com` and `platform.claude.com`.
- **This repo's own testing of the refresh-and-persist path is limited** — the read path (fetching
  usage with an already-valid token) was verified against a real account; the write-back-to-Keychain
  path was written to match the documented behavior of multiple independent reference
  implementations but has *not* been exercised end-to-end here. Read `runcat-oauth-usage.py` before
  running it, and keep an eye on `~/Library/Logs/runcat-oauth-usage.log` after installing.

## Customizing

- `RUNCAT_OUT_FILE` overrides where the snapshot is written (default `~/.claude/runcat-oauth-usage.json`).
  Export it before running `./install.sh` (`RUNCAT_OUT_FILE=… ./install.sh` works too) and the
  installer bakes it into the installed
  plist's `EnvironmentVariables`, so the scheduled agent writes there too — the launchd job doesn't
  inherit your shell's environment, so setting it only in your shell profile would have no effect on
  it. `./uninstall.sh` reads the path back out of the plist and cleans up the right file.
- `StartInterval` in `local.runcat-claude.oauth-usage.plist` controls the polling cadence (default
  180s). The 5h/7d numbers don't move fast; there's little reason to go below ~60s.
  - There is nothing on the RunCat Neo side to "match" this to. Per
    [`CustomMetricsSchema.md`](https://github.com/runcat-dev/RunCatNeo/blob/main/docs/CustomMetricsSchema.md),
    RunCat watches the JSON file with a filesystem-event source (`DispatchSource`) and updates the
    card the instant the file changes — it never polls the file itself. `StartInterval` here is the
    only cadence in play: it's how often *this script* refreshes the file, not how often RunCat
    checks it. (RunCat's own CPU/GPU sampling rate for the running-cat animation is a separate,
    unrelated setting and has no effect on Custom Metrics cards.)
- The output JSON shape is documented in RunCat Neo's
  [`CustomMetricsSchema.md`](https://github.com/runcat-dev/RunCatNeo/blob/main/docs/CustomMetricsSchema.md).
  Edit the `write_snapshot()` function in `runcat-oauth-usage.py` to add rows or change the title/symbol.

## Troubleshooting

- **Card never appears** → run `~/.claude/runcat-oauth-usage.py` by hand and read stderr:
  ```bash
  python3 ~/.claude/runcat-oauth-usage.py && cat ~/.claude/runcat-oauth-usage.json
  ```
- **"no Claude Code credentials found"** → run `claude` once to sign in, then retry.
- **"HTTP 401 even after a token refresh attempt"** → the refresh token itself is no longer valid
  (very old / revoked elsewhere). Run `claude` once to fully re-authenticate, then retry.
- **Card stops updating** → confirm the agent is still loaded:
  ```bash
  launchctl print gui/$(id -u)/local.runcat-claude.oauth-usage
  ```
  and check `~/Library/Logs/runcat-oauth-usage.log` for the last error.
- **Card footer shows "Last updated: Failed" in red** → the JSON file became unreadable; re-run
  the script by hand (above), the card recovers on the next successful write.

## Requirements

- macOS (reads the macOS Keychain — there's no equivalent on Linux/Windows for this particular
  sample; the official statusLine sample is cross-platform if you need that instead).
- Python 3 (ships with macOS) and a Claude Code login (`claude`).
- [RunCat Neo](https://apps.apple.com/jp/app/runcat-neo/id6757801838?mt=12).

## License

MIT — see [LICENSE](LICENSE).
