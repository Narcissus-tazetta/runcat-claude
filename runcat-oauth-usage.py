#!/usr/bin/env python3
"""
RunCat Neo — Claude account usage sample (Keychain + OAuth usage API).

Why this exists
----------------
RunCat Neo's official Claude Code sample (docs/samples/claude-code) writes its
Custom Metrics JSON from Claude Code's `statusLine` hook. That hook only fires
from the Claude Code *CLI*, once per turn in a terminal session — the Claude
desktop app never invokes it, so a RunCat card built purely on statusLine goes
stale the moment you stop using the terminal.

This script sidesteps that by reading the same OAuth credentials Claude Code
itself stores in the macOS Keychain and polling Anthropic's account-level
usage endpoint directly, on a timer (see the accompanying launchd plist). That
endpoint reports 5-hour / 7-day rate-limit utilization for the account as a
whole, so it updates the same whether you're driving Claude Code from a
terminal, the desktop app, or nothing at all right now — there's no
per-client hook to depend on.

It intentionally does NOT try to reproduce the `Model` / `Context` rows from
the official sample — those numbers only exist inside an active session and
aren't exposed by any account-level API. Run this alongside the official
statusLine sample (as a second Custom Metrics source) rather than instead of
it: that one stays the best source for Model/Context during CLI sessions,
this one keeps 5h/7d fresh everywhere.

Output shape (see ../docs/CustomMetricsSchema.md upstream):

    {
      "title": "Claude Usage",
      "symbol": "gauge.medium",
      "metricsBarValue": "23%",
      "metrics": [
        {"title": "5h", "formattedValue": "23% (~14:30)",     "normalizedValue": 0.23},
        {"title": "7d", "formattedValue": "61% (~8/6 03:00)", "normalizedValue": 0.61}
      ],
      "lastUpdatedDate": "2026-08-02T01:20:00Z"
    }

Token handling and why it writes to the Keychain
--------------------------------------------------
Claude Code's OAuth access token is short-lived (about an hour) and is
normally refreshed automatically every time the CLI runs. If you only use the
desktop app for a while, the CLI's Keychain-stored token just sits there and
expires — which is exactly the case this sample exists to route around, so it
has to be able to refresh it itself:

1. Read `claudeAiOauth` from the Keychain item `Claude Code-credentials`.
2. If `expiresAt` is in the past (or about to be), POST the `refreshToken` to
   Anthropic's OAuth token endpoint for a new access token — the same
   `refresh_token` grant, client ID, and endpoint Claude Code itself uses.
3. *Immediately* write the refreshed `accessToken` / `refreshToken` /
   `expiresAt` back to the *same* Keychain item with
   `security add-generic-password -U` (update in place — never deletes or
   recreates the item). This is exactly what Claude Code's own CLI does after
   a refresh, so this keeps your normal `claude` login working too, it does
   not create a second credential.
4. Only ever a GET to the usage endpoint and a POST to the token endpoint;
   the token is never logged, written anywhere else, or put in argv/`ps`.

The "immediately" in step 3 is load-bearing. The token endpoint may rotate the
refresh token, invalidating the old one server-side the moment it responds, so
persisting is the very next thing that happens after a successful refresh —
never deferred until after the usage fetch. Otherwise any later failure (usage
API down, response shape changed) would leave the Keychain holding a refresh
token the server has already retired, breaking `claude` itself and requiring a
full re-login.

Set `RUNCAT_NO_KEYCHAIN_WRITE=1` (or `true`/`yes`/`on`) to keep this fully
read-only: a refreshed token is then only kept in memory for the current run,
so a fresh one gets fetched again on the next scheduled run instead of
expiring outright. Any other value, including `0`, leaves write-back enabled.

Security notes
---------------
- Claude Code's Keychain item normally allow-lists the `security` binary, so
  reads/writes should happen silently with no Keychain prompt. If macOS
  *does* prompt, choose "Always Allow".
- Reading the token (the common case, when it isn't expiring soon) never
  puts it in argv/`ps` output — `security find-generic-password -w` returns
  it on stdout only. Persisting a *refreshed* token is a different call,
  `security add-generic-password -U -w <value>`, and the macOS `security`
  CLI only accepts that value as an argument (it has no stdin form) — so for
  the brief moment that command runs, the full credentials JSON is visible
  in this process's argv to anything else on the same Mac with `ps`/proc
  access. Set `RUNCAT_NO_KEYCHAIN_WRITE=1` if you'd rather avoid that
  entirely (see below).
- A generic-password item is keyed by (service, account), so the write-back
  reuses the *existing* item's `acct` attribute, read back off the item
  itself. It is never guessed from `whoami`/`$USER`: writing with the wrong
  account would silently create a second `Claude Code-credentials` item
  rather than update the real one, and later reads could then pick up
  whichever one the search happens to hit first. If `acct` cannot be read,
  the write is skipped with a warning instead.
- A Keychain read that *fails* is treated differently from one that finds
  nothing: only a genuine "not found" (`security` exit 44) falls back to
  `~/.claude/.credentials.json`. A transient failure aborts the run, because
  silently switching stores would send the refreshed token somewhere Claude
  Code doesn't read on macOS and desynchronize the two copies.
- Neither `/api/oauth/usage` nor the token-refresh endpoint is publicly
  documented — both are the same ones the Claude Code CLI/desktop app use
  internally, identified by inspecting several existing open-source Claude
  usage trackers that already rely on them. They may change without notice.
  This script fails closed: on any error it prints to stderr and leaves both
  the Keychain item and the last-good JSON snapshot untouched.
- Nothing here talks to any server other than `api.anthropic.com` and
  `platform.claude.com`.
"""

import json
import os
import re
import subprocess
import sys
import tempfile
import time
import traceback
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path


def _env_flag(name):
    """True only for an explicit affirmative, so `NAME=0` reads as off, not as 'non-empty'."""
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


OUT = Path(os.environ.get("RUNCAT_OUT_FILE") or str(Path.home() / ".claude" / "runcat-oauth-usage.json"))
KEYCHAIN_SERVICE = "Claude Code-credentials"
CREDENTIALS_FILE = Path.home() / ".claude" / ".credentials.json"
USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
TOKEN_URL = "https://platform.claude.com/v1/oauth/token"
OAUTH_CLIENT_ID = "9d1c250a-e61b-44d9-88ed-5944d1962f5e"  # Claude Code's public OAuth client ID
USER_AGENT = "runcat-claude-oauth-usage/1.0"
REQUEST_TIMEOUT = 10
NO_KEYCHAIN_WRITE = _env_flag("RUNCAT_NO_KEYCHAIN_WRITE")
SECURITY_NOT_FOUND = 44  # `security`'s exit code for "no such item", vs. any other read failure
DEFAULT_TOKEN_LIFETIME = 3600  # fallback when the token response omits `expires_in`


def warn(msg):
    print(f"runcat-oauth-usage: {msg}", file=sys.stderr)


def _run(args, **kwargs):
    return subprocess.run(args, capture_output=True, text=True, timeout=5, **kwargs)


def keychain_account():
    """The existing item's `acct` attribute, or None if it can't be read.

    Deliberately never falls back to `whoami`/$USER. Generic-password items are keyed by
    (service, account), so `add-generic-password -U` with a guessed account would not update
    the existing item — it would add a *second* one under the same service name.
    """
    try:
        result = _run(["security", "find-generic-password", "-s", KEYCHAIN_SERVICE])
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    # Attributes go to stdout, but read both so a `security` that logs them elsewhere still works.
    m = re.search(r'^\s*"acct"<blob>="(.*)"\s*$', result.stdout + result.stderr, re.MULTILINE)
    return m.group(1) if m else None


def load_credentials():
    """Returns (creds_dict, source) with source 'keychain' or 'file', or (None, None) if absent.

    Raises RuntimeError when a store exists but could not be read. That distinction matters:
    treating a transient Keychain failure as "not found" would fall through to the file and
    send any refreshed token to a store the `claude` CLI doesn't read on macOS, leaving the
    two copies permanently out of sync.
    """
    raw, source = None, None
    try:
        result = _run(["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-w"])
    except (OSError, subprocess.SubprocessError) as e:
        raise RuntimeError(f"could not read the Keychain: {e}") from e

    if result.returncode == 0:
        if not result.stdout.strip():
            raise RuntimeError(f"Keychain item '{KEYCHAIN_SERVICE}' exists but returned an empty value")
        raw, source = result.stdout, "keychain"
    elif result.returncode != SECURITY_NOT_FOUND:
        detail = result.stderr.strip() or f"exit {result.returncode}"
        raise RuntimeError(f"could not read the Keychain: {detail}")

    if raw is None and CREDENTIALS_FILE.exists():
        try:
            raw, source = CREDENTIALS_FILE.read_text(encoding="utf-8"), "file"
        except OSError as e:
            raise RuntimeError(f"could not read {CREDENTIALS_FILE}: {e}") from e

    if raw is None:
        return None, None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        raise RuntimeError(f"credentials from {source} are not valid JSON: {e}") from e
    if not isinstance(data.get("claudeAiOauth"), dict):
        raise RuntimeError(f"credentials from {source} have no 'claudeAiOauth' object")
    return data, source


def persist_credentials(creds, source):
    """Writes refreshed credentials back to whichever store they came from.

    Never raises: the in-memory token still works for this run either way. But every failure
    is reported, because a silent one means the stored refresh token may now be the retired
    half of a rotation and only the log would ever say so.
    """
    if NO_KEYCHAIN_WRITE:
        return
    raw = json.dumps(creds)
    try:
        if source == "keychain":
            account = keychain_account()
            if account is None:
                warn(
                    f"could not read the '{KEYCHAIN_SERVICE}' item's account attribute; "
                    "skipping write-back rather than risk creating a duplicate Keychain item"
                )
                return
            result = _run(
                ["security", "add-generic-password", "-U", "-s", KEYCHAIN_SERVICE, "-a", account, "-w", raw]
            )
            if result.returncode != 0:
                # `raw` is in this command's argv, so scrub it before echoing security's output.
                detail = result.stderr.strip().replace(raw, "<credentials>") or f"exit {result.returncode}"
                warn(f"Keychain write-back failed: {detail}")
        elif source == "file":
            fd, tmp = tempfile.mkstemp(prefix=".claude-creds-", dir=str(CREDENTIALS_FILE.parent))
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(raw)
                os.chmod(tmp, 0o600)
                os.replace(tmp, CREDENTIALS_FILE)
            except BaseException:
                Path(tmp).unlink(missing_ok=True)
                raise
    except (OSError, subprocess.SubprocessError) as e:
        warn(f"could not persist refreshed credentials to {source}: {e}")


def refresh_access_token(creds):
    """Mutates creds["claudeAiOauth"] in place with a new access token; returns it, or None."""
    oauth = creds["claudeAiOauth"]
    refresh_token = oauth.get("refreshToken")
    if not refresh_token:
        return None

    body = json.dumps(
        {"grant_type": "refresh_token", "refresh_token": refresh_token, "client_id": OAUTH_CLIENT_ID}
    ).encode("utf-8")
    req = urllib.request.Request(
        TOKEN_URL,
        data=body,
        method="POST",
        headers={"Content-Type": "application/json", "user-agent": USER_AGENT},
    )
    try:
        with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
            tok = json.load(resp)
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError):
        return None

    access_token = tok.get("access_token")
    if not access_token:
        return None

    oauth["accessToken"] = access_token
    if tok.get("refresh_token"):
        oauth["refreshToken"] = tok["refresh_token"]
    # Always stamp a fresh expiry. Leaving a stale one behind would make both this script and
    # the `claude` CLI treat a perfectly good token as expired and re-refresh on every run.
    try:
        lifetime = float(tok.get("expires_in"))
    except (TypeError, ValueError):
        lifetime = DEFAULT_TOKEN_LIFETIME
    if not lifetime > 0:  # inverted so NaN (which json accepts) lands here too, not in int()
        lifetime = DEFAULT_TOKEN_LIFETIME
    oauth["expiresAt"] = int((time.time() + lifetime) * 1000)
    return access_token


def refresh_and_persist(creds, source):
    """Refreshes the access token and writes it back immediately. Returns the token, or None.

    The write happens here, not at the end of main(), because the token endpoint may rotate
    the refresh token — retiring the old one server-side as soon as it responds. Deferring the
    write until after the usage fetch would mean any later failure silently strands the account
    on a refresh token the server no longer honors.
    """
    token = refresh_access_token(creds)
    if token is not None:
        persist_credentials(creds, source)
    return token


def fetch_usage(token):
    req = urllib.request.Request(
        USAGE_URL,
        headers={
            "Authorization": f"Bearer {token}",
            "anthropic-beta": "oauth-2025-04-20",
            "accept": "application/json",
            "user-agent": USER_AGENT,
        },
    )
    with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
        return json.load(resp)


def expires_at_seconds(oauth):
    """`expiresAt` (epoch ms) as epoch seconds; 0 — i.e. 'refresh now' — if unusable.

    `.get(key, default)` alone isn't enough: the key can be present but null, and dividing
    that raises a TypeError no caller here is prepared for.
    """
    try:
        return float(oauth.get("expiresAt") or 0) / 1000
    except (TypeError, ValueError):
        return 0.0


def get_usage(creds, source):
    """Fetches the usage payload, refreshing the access token proactively or reactively as needed.

    Any refresh is persisted before this returns, so callers can fail freely afterwards.
    """
    oauth = creds["claudeAiOauth"]
    refreshed = False

    # A missing accessToken takes the same path as an expired one, rather than KeyError-ing below.
    if not oauth.get("accessToken") or expires_at_seconds(oauth) <= time.time() + 120:
        if refresh_and_persist(creds, source) is None:
            raise RuntimeError("access token missing or expired, and refresh failed")
        refreshed = True

    try:
        return fetch_usage(oauth["accessToken"])
    except urllib.error.HTTPError as e:
        if e.code != 401 or refreshed:
            raise
        if refresh_and_persist(creds, source) is None:
            raise
        return fetch_usage(oauth["accessToken"])


def format_reset(resets_at):
    """'~14:30' if the reset falls today (local time), else '~8/6 14:30'; None if unparseable.

    The reset stamp is cosmetic, so anything unexpected just drops the suffix rather than
    taking the whole row (or the run) down with it.
    """
    if not isinstance(resets_at, str) or not resets_at:
        return None
    try:
        dt = datetime.fromisoformat(resets_at.replace("Z", "+00:00")).astimezone()
    except (ValueError, OverflowError, OSError):
        return None
    today = datetime.now().astimezone().date()
    if dt.date() == today:
        return dt.strftime("%H:%M")
    return f"{dt.month}/{dt.day} {dt.strftime('%H:%M')}"


def window_metric(payload, key, title):
    """One metrics row from a usage window, or None if the window is absent or malformed.

    This endpoint is undocumented and may change shape without notice, so a value that isn't
    a number drops the row instead of raising — main() reports "no usable data" and leaves
    the previous snapshot in place.
    """
    if not isinstance(payload, dict):
        return None
    w = payload.get(key)
    if not isinstance(w, dict):
        return None
    try:
        pct = float(w.get("utilization"))
    except (TypeError, ValueError):
        return None
    if pct != pct:  # NaN, which would survive the clamp below and poison the JSON
        return None
    pct = max(0.0, min(100.0, pct))
    reset = format_reset(w.get("resets_at"))
    value = f"{pct:g}%" + (f" (~{reset})" if reset else "")
    return {"title": title, "formattedValue": value, "normalizedValue": round(pct / 100, 4)}


def write_snapshot(metrics):
    bar_pct = max(m["normalizedValue"] for m in metrics) * 100
    snapshot = {
        "title": "Claude Usage",
        "symbol": "gauge.medium",
        "metricsBarValue": f"{bar_pct:g}%",
        "metrics": metrics,
        "lastUpdatedDate": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".runcat-", dir=str(OUT.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(snapshot, f, ensure_ascii=False)
        os.replace(tmp_path, OUT)
    except BaseException:
        Path(tmp_path).unlink(missing_ok=True)
        raise


def main():
    try:
        creds, source = load_credentials()
    except RuntimeError as e:
        warn(f"{e}")
        return 1
    if creds is None:
        warn(
            f"no Claude Code credentials found (Keychain '{KEYCHAIN_SERVICE}' or "
            f"{CREDENTIALS_FILE}). Run `claude` once to authenticate, then retry."
        )
        return 1

    try:
        payload = get_usage(creds, source)
    except urllib.error.HTTPError as e:
        if e.code == 401:
            warn(
                "usage API returned HTTP 401 even after a token refresh attempt — "
                "run `claude` once to re-authenticate, then retry."
            )
        else:
            warn(f"usage API returned HTTP {e.code}")
        return 1
    except (urllib.error.URLError, TimeoutError, OSError, RuntimeError) as e:
        warn(f"request failed: {e}")
        return 1
    except json.JSONDecodeError as e:
        warn(f"usage API returned invalid JSON: {e}")
        return 1

    metrics = [
        m
        for m in (window_metric(payload, "five_hour", "5h"), window_metric(payload, "seven_day", "7d"))
        if m is not None
    ]
    if not metrics:
        warn(
            "usage API response had no usable five_hour/seven_day data "
            "(new account, or the endpoint's response shape changed)"
        )
        return 1

    try:
        write_snapshot(metrics)
    except OSError as e:
        warn(f"could not write {OUT}: {e}")
        return 1
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
    except Exception:
        # Fail closed on anything unforeseen: the previous snapshot and the stored credentials
        # are both left as they were, and the traceback lands in the launchd error log.
        warn("unexpected error, leaving the last-good snapshot in place:")
        traceback.print_exc()
        sys.exit(1)
