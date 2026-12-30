"""Subscription usage collectors.

- Claude: live usage API (api/oauth/usage) using the OAuth token Claude Code
  stores in the macOS Keychain. Same endpoint the /usage command uses. Those
  access tokens only last ~8 hours and Claude Code renews one lazily, when it
  makes a call of its own, so an account you haven't touched today has a dead
  token on disk. We renew it here from the stored refresh token and write the
  result back, which keeps both tools on one credential.
- Codex: rate_limit snapshots embedded in local rollout files; the newest
  account-wide rate-limit event wins. No API call needed, but data is only as
  fresh as your last Codex turn.
- OpenCode: no subscription quota (BYOK), so we report 7-day API spend from
  its local database instead.
"""

from __future__ import annotations

import getpass
import hashlib
import http.client
import json
import math
import os
import sqlite3
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path

from collectors import _parse_ts
from subscriptions import ClaudeProfile, claude_profiles

# Re-exported: which accounts exist is subscriptions.py's job, but usage.py is
# where the rest of the daemon reaches for them.
__all__ = [
    "ClaudeCredentials",
    "ClaudeProfile",
    "ToolUsage",
    "UsageWindow",
    "claude_profiles",
    "collect_usage",
    "fetch_claude_usage_for",
    "fetch_claude_usages",
    "fetch_codex_usage",
    "fetch_opencode_usage",
]

# The usage endpoint rate-limits per account, and every Claude Code session
# polls it too, so the dashboard has to be a light touch: reuse a recent
# reading instead of re-asking, and back off hard once we're told to.
USAGE_CACHE_TTL_SECONDS = 120
RATE_LIMIT_BACKOFF_START = 120.0  # first cooldown after a 429
RATE_LIMIT_BACKOFF_MAX = 900.0  # doubles per repeat 429, capped at 15 minutes
# A credential that needs a human can't heal on the next poll, and re-firing a
# dead token every few minutes is exactly what earns the account a 429. Sit out.
AUTH_FAILURE_COOLDOWN_SECONDS = 900.0
# An account that did reach a server waits for the next normal poll. Without
# this, early retries for an account that lost the network would ask again for
# this one too, once its reading is older than the cache allows. Just under the
# daemon's 180 second poll interval.
ANSWERED_HOLD_SECONDS = 170.0

# Claude Code's own OAuth client and token endpoint, read out of the 2.1.x
# binary's string table rather than from memory. Access tokens live ~8 hours and
# are only renewed when Claude Code itself makes a call, so an account you
# haven't used today has a dead token sitting in the Keychain -- which is why
# the dashboard has to be able to refresh one on its own.
CLAUDE_OAUTH_CLIENT_ID = "9d1c250a-e61b-44d9-88ed-5944d1962f5e"
CLAUDE_OAUTH_TOKEN_URL = "https://platform.claude.com/v1/oauth/token"
CLAUDE_USER_AGENT = "claude-code/2.0.0"
# Refresh a little before the stated expiry: a token that dies in the next few
# minutes is already useless to a poller that only wakes every three.
TOKEN_REFRESH_SKEW_SECONDS = 300.0
SECURITY_LINE_LIMIT = 4096  # MAX_LINE_LEN in Apple's SecurityTool, for `security -i`
REFRESHED_LOGIN_HEADROOM = 256  # a renewed login can be a little longer than the old one


@dataclass
class UsageWindow:
    label: str  # "5h", "7d", ...
    pct: float | None  # 0-100
    resets_at: datetime | None = None


@dataclass
class ToolUsage:
    tool: str
    plan: str = ""
    windows: list[UsageWindow] = field(default_factory=list)
    note: str = ""
    error: str | None = None
    # The Claude config tree this reading came from, as a string. It is how a
    # reading is attributed to a subscription: a label could be shared by two
    # accounts, a tree cannot. Empty for codex and opencode.
    config_dir: str = ""
    # When these numbers were actually true. Not when the snapshot was built:
    # Claude is polled every few minutes, but Codex is only as fresh as your last
    # Codex turn, which can be days ago, and a stale percentage presented as a
    # current one is the failure this whole readout exists to avoid.
    read_at: datetime | None = None
    # BYOK tools (opencode) have no quota %, so they report dollar spend instead;
    # the renderer drops this into the 7d column in place of a utilization bar.
    spend: float | None = None
    spend_sessions: int | None = None
    spend_days: int = 7
    # set when the bars come from cache rather than a live call (e.g. we're in a
    # rate-limit cooldown); the renderer shows it next to the bars.
    stale: str = ""
    # The request never left this machine because of the network, so it is worth
    # another try before the next poll. Never set once a server may have got it.
    network_failed: bool = False


# ---------------------------------------------------------------- claude


def _pretty_plan(raw: str) -> str:
    return raw.strip().replace("claude_", "").replace("_", " ").title()


def _read_json(path: Path) -> dict | None:
    try:
        with open(path) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def _keychain_service(profile: ClaudeProfile) -> str:
    """The macOS Keychain service Claude Code stores this account's token under.
    The default ~/.claude uses the bare name; a non-default CLAUDE_CONFIG_DIR
    gets a `-<sha256(path)[:8]>` suffix (verified against Claude Code 2.1.x)."""
    if profile.default:
        return "Claude Code-credentials"
    digest = hashlib.sha256(str(profile.config_dir).encode()).hexdigest()[:8]
    return f"Claude Code-credentials-{digest}"


@dataclass
class ClaudeCredentials:
    """One account's stored OAuth blob, plus where it came from so a refreshed
    token can be written back to the same place Claude Code will read it."""

    oauth: dict  # the whole claudeAiOauth object, kept intact for write-back
    keychain_service: str | None = None
    file_path: Path | None = None
    store: dict = field(default_factory=dict)  # the entry around it, MCP sign-ins included

    @property
    def token(self) -> str:
        return self.oauth.get("accessToken") or ""

    @property
    def plan(self) -> str:
        return _pretty_plan(self.oauth.get("subscriptionType", "") or "")

    @property
    def refresh_token(self) -> str | None:
        return self.oauth.get("refreshToken")

    @property
    def expires_at(self) -> float | None:
        """Epoch seconds, or None when the entry doesn't record one."""
        raw = self.oauth.get("expiresAt")
        return raw / 1000.0 if isinstance(raw, (int, float)) else None

    def expired(self, skew: float = TOKEN_REFRESH_SKEW_SECONDS) -> bool:
        """True when the access token is past (or nearly past) its life. An
        entry with no expiry recorded can't be judged, so we assume it works
        and let a 401 tell us otherwise."""
        expires = self.expires_at
        return expires is not None and expires - skew <= time.time()


def _profile_credentials(profile: ClaudeProfile) -> ClaudeCredentials | None:
    """The stored credentials for a profile. Prefer the config dir's own
    .credentials.json (Linux); on macOS fall back to the Keychain entry for
    this account (bare name for the default, hashed suffix otherwise)."""
    path = profile.config_dir / ".credentials.json"
    store = _read_json(path) or {}
    oauth = store.get("claudeAiOauth") or {}
    if oauth.get("accessToken"):
        return ClaudeCredentials(oauth=oauth, file_path=path, store=store)
    return _keychain_claude_credentials(_keychain_service(profile))


def _read_keychain_store(service: str, account: str | None = None) -> dict | None:
    """The whole JSON object in a Claude Code Keychain entry, or None when it's
    missing, locked, or not JSON."""
    try:
        out = subprocess.run(
            ["security", "find-generic-password", *(["-a", account] if account else []),
             "-s", service, "-w"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if out.returncode != 0:
        return None
    try:
        store = json.loads(out.stdout)
    except ValueError:
        try:  # `security` prints an entry with any non-ASCII character as hex
            store = json.loads(bytes.fromhex(out.stdout))
        except ValueError:
            return None
    return store if isinstance(store, dict) else None


def _keychain_claude_credentials(service: str = "Claude Code-credentials") -> ClaudeCredentials | None:
    """Read a Claude Code Keychain entry, or None when it holds no login."""
    store = _read_keychain_store(service) or {}
    oauth = store.get("claudeAiOauth") or {}
    if not oauth.get("accessToken"):
        return None
    return ClaudeCredentials(oauth=oauth, keychain_service=service, store=store)


def _keychain_account() -> str:
    """The Keychain item's account field. Claude Code stores credentials under
    the login name, and updating an item requires matching it."""
    return getpass.getuser()


def _security_quote(value: str) -> str:
    """Quote one argument for `security -i`, whose interactive mode re-parses
    each line with shell-like rules. The payload is JSON, so it is full of the
    quotes and backslashes that tokenizer treats as syntax."""
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _keychain_write_command(creds: ClaudeCredentials, store: dict) -> str:
    return " ".join([
        "add-generic-password -U",
        "-a", _security_quote(_keychain_account()),
        "-s", _security_quote(creds.keychain_service or ""),
        "-w", _security_quote(json.dumps(store, separators=(",", ":"))),
    ]) + "\n"


def _can_write_back(creds: ClaudeCredentials) -> bool:
    """False when the Keychain entry is too long for `security -i`, which reads
    4096 bytes a line. A longer entry would be cut, so the caller must not
    spend the refresh token on a login it cannot save."""
    if creds.file_path is not None or not creds.keychain_service:
        return True
    command = _keychain_write_command(creds, {**creds.store, "claudeAiOauth": creds.oauth})
    return len(command.encode()) <= SECURITY_LINE_LIMIT - REFRESHED_LOGIN_HEADROOM


def _login_changed(creds: ClaudeCredentials, current: dict) -> bool:
    """True when the entry no longer holds the login that was refreshed: Claude
    Code renewed it, or the user signed in to another account or signed out."""
    read = creds.store.get("claudeAiOauth")
    if not read:
        return False
    return (current.get("claudeAiOauth") or {}).get("refreshToken") != read.get("refreshToken")


def _persist_credentials(creds: ClaudeCredentials) -> bool:
    """Write the login back where it came from, so Claude Code and the dashboard
    keep sharing one credential. This matters most when the server rotates the
    refresh token: a new one we kept to ourselves would strand Claude Code
    holding a dead one.

    Claude Code keeps other keys in the same entry, such as MCP sign-ins. Read
    the entry again and replace the login only, so those keys survive. When the
    login itself changed since we read it, it is newer than ours and stays."""
    if creds.file_path is not None:
        current = _read_json(creds.file_path) or creds.store
        if _login_changed(creds, current):
            return True
        store = {**current, "claudeAiOauth": creds.oauth}
        try:
            creds.file_path.write_text(json.dumps(store))
            creds.file_path.chmod(0o600)
        except OSError:
            return False
        return True
    if not creds.keychain_service:
        return False
    # By account, because that is the item the write below lands on.
    current = _read_keychain_store(creds.keychain_service, _keychain_account()) or creds.store
    if _login_changed(creds, current):
        return True
    store = {**current, "claudeAiOauth": creds.oauth}
    # Fed over stdin rather than argv: a token in a command line is visible to
    # every process on the machine via `ps` for as long as the call runs.
    command = _keychain_write_command(creds, store)
    if len(command.encode()) >= SECURITY_LINE_LIMIT:
        return False
    try:
        out = subprocess.run(["security", "-i"], input=command,
                             capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return out.returncode == 0


def _never_sent(exc: Exception, req: urllib.request.Request) -> bool:
    """True when the server cannot have received the whole request. urllib wraps
    a failure to connect or to send in URLError. A failure while it waits for the
    answer, or reads it, is raised unwrapped. A redirect is an answer, whatever
    happens on the way to the new address."""
    return isinstance(exc, urllib.error.URLError) and not hasattr(req, "redirect_dict")


def _post_json(url: str, body: dict, timeout: float = 10) -> dict | None:
    """POST a token request and decode the JSON reply, or None when the server
    refused it (4xx).

    Raises TransientFailure when the request was never sent, which is safe to
    repeat at once. When it was sent and no clear answer came back, the server
    may already have replaced the refresh token, so AuthExpired or RateLimited
    keeps the account waiting as long as a refusal does."""
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": CLAUDE_USER_AGENT,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode()) or {}  # never None: that means refused
    except urllib.error.HTTPError as exc:
        if exc.code == 429:
            wait = _retry_after_seconds(exc.headers) or 0.0
            raise RateLimited(max(wait, AUTH_FAILURE_COOLDOWN_SECONDS)) from exc
        if 400 <= exc.code < 500 and exc.code != 408:  # 408 is a timeout, not a refusal
            return None
        raise AuthExpired(SIGN_IN_SERVICE_ERROR) from exc
    except _NETWORK_ERRORS as exc:
        if not _never_sent(exc, req):
            raise AuthExpired(SIGN_IN_NO_ANSWER) from exc
        if _is_bad_certificate(exc):
            raise TransientFailure(BAD_CERTIFICATE) from exc
        raise TransientFailure(NO_NETWORK, network=True) from exc
    except ValueError as exc:  # an answer that is not JSON
        raise AuthExpired(SIGN_IN_SERVICE_ERROR) from exc


def _refresh_claude_token(creds: ClaudeCredentials) -> ClaudeCredentials | None:
    """Mint a fresh access token from the stored refresh token and persist the
    result. None when there's nothing to refresh with or the grant is refused,
    which means the account genuinely needs `claude auth login`. Raises
    like _post_json when the server did not decide.

    A connection can also drop after the server has rotated the refresh token.
    The new one is then lost, so the next try is refused and says signed out."""
    if not creds.refresh_token:
        return None
    payload = _post_json(CLAUDE_OAUTH_TOKEN_URL, {
        "grant_type": "refresh_token",
        "refresh_token": creds.refresh_token,
        "client_id": CLAUDE_OAUTH_CLIENT_ID,
    })
    if payload is None:
        return None
    access = payload.get("access_token") if isinstance(payload, dict) else None
    if not access:
        raise AuthExpired(SIGN_IN_SERVICE_ERROR)

    oauth = dict(creds.oauth)
    oauth["accessToken"] = access
    # Take the rotated refresh token whenever one comes back; keeping the old
    # one would leave the next refresh (ours or Claude Code's) holding a dud.
    if payload.get("refresh_token"):
        oauth["refreshToken"] = payload["refresh_token"]
    now = time.time()
    if payload.get("expires_in"):
        oauth["expiresAt"] = int((now + float(payload["expires_in"])) * 1000)
    if payload.get("refresh_token_expires_in"):
        oauth["refreshTokenExpiresAt"] = int((now + float(payload["refresh_token_expires_in"])) * 1000)
    if isinstance(payload.get("scope"), str):
        oauth["scopes"] = payload["scope"].split()

    refreshed = replace(creds, oauth=oauth)
    if not _persist_credentials(refreshed):
        # Non-fatal for this read, but the next process start would fall back to
        # the stale entry, so say so rather than failing silently.
        print("agenthud: refreshed a Claude token but could not write it back", file=sys.stderr)
        return refreshed
    # What the entry holds now, so a second refresh can tell it is still ours.
    return replace(refreshed, store={**creds.store, "claudeAiOauth": oauth})


def _parse_claude_usage(payload: dict) -> list[UsageWindow]:
    windows = []
    for key, label in (("five_hour", "5h"), ("seven_day", "7d")):
        data = payload.get(key)
        if not isinstance(data, dict):
            continue
        pct = data.get("utilization")
        windows.append(
            UsageWindow(
                label=label,
                pct=float(pct) if pct is not None else None,
                resets_at=_parse_ts(data.get("resets_at")),
            )
        )
    # The model-scoped weekly limit (Fable on Max/Team) isn't a top-level key;
    # it only shows up in the `limits` array as a "weekly_scoped" entry tagged
    # with the model's display name. Surface it as its own window.
    for lim in payload.get("limits", []):
        if not isinstance(lim, dict) or lim.get("kind") != "weekly_scoped":
            continue
        name = ((lim.get("scope") or {}).get("model") or {}).get("display_name")
        if not name:
            continue
        pct = lim.get("percent")
        windows.append(
            UsageWindow(
                label=name.lower(),  # e.g. "fable"
                pct=float(pct) if pct is not None else None,
                resets_at=_parse_ts(lim.get("resets_at")),
            )
        )
        break  # one scoped limit is enough
    # An Enterprise (spend-cap) account reports every rate window as null; its
    # one limit is the monthly `spend` block. Surface it as a window so the
    # card gets a bar instead of rendering empty. Only when no rate window
    # exists: on Max/Team the spend block is extra-usage credits, a different
    # thing, and those cards already have their windows.
    spend = payload.get("spend")
    if not windows and isinstance(spend, dict) and spend.get("percent") is not None:
        windows.append(UsageWindow(label="spend", pct=float(spend["percent"])))
    return windows


class RateLimited(Exception):
    """The usage endpoint returned 429. `retry_after` is its own advice in
    seconds when it sent a Retry-After header, else None."""

    def __init__(self, retry_after: float | None = None):
        super().__init__("rate limited")
        self.retry_after = retry_after


class Unauthorized(Exception):
    """The usage endpoint returned 401: the access token is expired, revoked,
    or was rotated out from under us. Worth exactly one refresh-and-retry."""


NO_NETWORK = "no network · retries by itself"
NO_ANSWER = "no answer from the server · retries by itself"
SIGN_IN_NO_ANSWER = "no answer from the sign-in service · retry {wait}"
SIGN_IN_SERVICE_ERROR = "sign-in service error · retry {wait}"
RENEWAL_NOT_SENT = "login refused, could not renew it · retry {wait}"
# No answer, or one cut off on the way: DNS, refused, reset, TLS, timeout.
# HTTPError is an OSError too, so catch it first.
_NETWORK_ERRORS = (OSError, http.client.HTTPException)
BAD_CERTIFICATE = "certificate refused · check the clock and any proxy"


def _is_bad_certificate(exc: Exception) -> bool:
    """A certificate this machine does not trust. The network is up and a quick
    retry does not help, so it must not read as a lost connection."""
    return isinstance(getattr(exc, "reason", exc), ssl.SSLCertVerificationError)


class TransientFailure(Exception):
    """A token refresh was never sent, so the refresh token is untouched and it
    earns no cooldown. `network` is True when a sooner retry is worth it."""

    def __init__(self, message: str, network: bool = False):
        super().__init__(message)
        self.network = network


class AuthExpired(Exception):
    """The account sits out: no credentials, a refresh the server refused, or a
    refresh with no clear answer. Carries the message shown on the row, where
    "{wait}" stands for the time left."""


@dataclass
class _ProfileCache:
    """Per-account fetch state: the last good reading and any active cooldown."""

    usage: ToolUsage | None = None
    fetched_at: float = 0.0  # time.monotonic() of that reading
    cooldown_until: float = 0.0  # don't call the endpoint again before this
    backoff: float = 0.0  # current 429 penalty, doubles per repeat
    # Why we're sitting out, as a marker template; "{wait}" (when present) is
    # filled with the time left so a rate limit can count itself down.
    cooldown_reason: str = ""
    # What to serve instead of an early second request, and until when.
    held: ToolUsage | None = None
    held_until: float = 0.0
    # The organization these readings belong to. A tree can change accounts
    # under the same path (cswap switch, /login), and the new account must not
    # inherit the old one's numbers or cooldown.
    org_uuid: str | None = None


_claude_cache: dict[str, _ProfileCache] = {}


def _cache_entry(profile: ClaudeProfile) -> _ProfileCache:
    org_uuid = profile.org.uuid if profile.org is not None else None
    key = str(profile.config_dir)
    entry = _claude_cache.get(key)
    if entry is None or entry.org_uuid != org_uuid:
        entry = _claude_cache[key] = _ProfileCache(org_uuid=org_uuid)
    return entry


def _retry_after_seconds(headers) -> float | None:
    """Retry-After as seconds. The endpoint doesn't send one today, but honor
    it if that changes; an HTTP-date form is ignored in favor of our backoff."""
    try:
        return max(0.0, float(headers.get("Retry-After")))
    except (AttributeError, TypeError, ValueError):
        return None


def _short_delay(seconds: float) -> str:
    # Round up: a wait of 45 s read back from a large monotonic clock can come out as 44.999...
    seconds = max(0, math.ceil(seconds - 1e-6))
    return f"{seconds}s" if seconds < 60 else f"{round(seconds / 60)}m"


def _copy(usage: ToolUsage) -> ToolUsage:
    """Hand out a copy: callers stamp .config_dir on what they get back, and the
    cache must not see it."""
    return replace(usage, windows=list(usage.windows))


def _cooldown_marker(entry: _ProfileCache, now: float) -> str:
    """The stored reason, with any "{wait}" filled in from the time left. A rate
    limit counts itself down; a dead credential just says what to go do."""
    if "{wait}" in entry.cooldown_reason:
        return entry.cooldown_reason.format(wait=_short_delay(entry.cooldown_until - now))
    return entry.cooldown_reason


def _serve_cached(entry: _ProfileCache, marker: str, plan: str = "") -> ToolUsage:
    """Last known bars flagged with why they're old; a bare note if we never
    got a reading at all. Either way it stays inside the usage columns instead
    of spilling a raw exception across the row."""
    if entry.usage is not None:
        return replace(_copy(entry.usage), stale=marker)
    return ToolUsage(tool="claude", plan=plan, error=marker)


def _claude_usage_from_token(token: str, plan: str) -> ToolUsage:
    req = urllib.request.Request(
        "https://api.anthropic.com/api/oauth/usage",
        headers={
            "Authorization": f"Bearer {token}",
            "anthropic-beta": "oauth-2025-04-20",
            "User-Agent": CLAUDE_USER_AGENT,
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            payload = json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        if exc.code == 429:
            raise RateLimited(_retry_after_seconds(exc.headers)) from exc
        if exc.code == 401:
            raise Unauthorized() from exc
        return ToolUsage(tool="claude", plan=plan, error=str(exc)[:60])
    except _NETWORK_ERRORS as exc:
        if _is_bad_certificate(exc):
            return ToolUsage(tool="claude", plan=plan, error=BAD_CERTIFICATE)
        if not _never_sent(exc, req):
            return ToolUsage(tool="claude", plan=plan, error=NO_ANSWER)
        return ToolUsage(tool="claude", plan=plan, error=NO_NETWORK, network_failed=True)
    except Exception as exc:  # network down, DNS, timeout
        # The type only: the text of an error can quote the request header.
        return ToolUsage(tool="claude", plan=plan, error=f"usage check failed ({type(exc).__name__}) · retries by itself")
    return ToolUsage(
        tool="claude",
        plan=plan,
        windows=_parse_claude_usage(payload),
        read_at=datetime.now(timezone.utc),
    )


SIGNED_OUT = "signed out · run claude auth login"
RENEW_IN_CLAUDE_CODE = "login expired · open Claude Code to renew it"


def _refreshed_or_signed_out(creds: ClaudeCredentials) -> ClaudeCredentials:
    if not _can_write_back(creds):
        raise AuthExpired(RENEW_IN_CLAUDE_CODE)
    fresh = _refresh_claude_token(creds)
    if fresh is None:
        raise AuthExpired(SIGNED_OUT)
    return fresh


def _read_claude_usage(profile: ClaudeProfile) -> tuple[ToolUsage, bool]:
    """One live reading for a profile, renewing the OAuth token when it needs
    it. Raises RateLimited or AuthExpired for the caller to turn into a
    cooldown, and TransientFailure when the token could not be renewed yet;
    anything else comes back as a ToolUsage with .error set. The second value is
    True when the reading cost a token refresh."""
    creds = _profile_credentials(profile)
    if creds is None:
        raise AuthExpired("unlock Keychain or sign in to Claude Code")

    # Claude Code only renews a token when it makes its own call, so an account
    # left idle has a dead one on disk. Spend the refresh, not a doomed request.
    renewed = creds.expired()
    if renewed:
        creds = _refreshed_or_signed_out(creds)

    try:
        return _claude_usage_from_token(creds.token, creds.plan), renewed
    except Unauthorized:
        # The stored expiry lied: revoked, or rotated by another tool. One
        # refresh, one retry, then we accept that a human has to step in.
        try:
            creds = _refreshed_or_signed_out(creds)
        except TransientFailure as exc:
            # The next try sends the same refused token to the usage endpoint
            # first, and repeating that is what earns a 429.
            raise AuthExpired(RENEWAL_NOT_SENT) from exc
        try:
            return _claude_usage_from_token(creds.token, creds.plan), True
        except Unauthorized as exc:
            raise AuthExpired(SIGNED_OUT) from exc


def fetch_claude_usage_for(profile: ClaudeProfile, force: bool = False) -> ToolUsage:
    """Usage for one account, served from cache when that's good enough.

    `force` (the TUI's manual refresh) skips the freshness check but never a
    cooldown, so holding down the refresh key can't dig the hole deeper.
    """
    entry = _cache_entry(profile)
    now = time.monotonic()

    if not force and entry.usage is not None and now - entry.fetched_at < USAGE_CACHE_TTL_SECONDS:
        return _copy(entry.usage)
    if now < entry.cooldown_until:
        return _serve_cached(entry, _cooldown_marker(entry, now))
    if not force and entry.held is not None and now < entry.held_until:
        return _copy(entry.held)

    entry.held = None
    renewed = False
    try:
        usage, renewed = _read_claude_usage(profile)
    except RateLimited as exc:
        entry.backoff = min(max(entry.backoff * 2, RATE_LIMIT_BACKOFF_START), RATE_LIMIT_BACKOFF_MAX)
        wait = exc.retry_after if exc.retry_after is not None else entry.backoff
        entry.cooldown_reason = "rate limited · retry {wait}"
        entry.cooldown_until = now + wait
        served = _serve_cached(entry, _cooldown_marker(entry, now))
        # A short Retry-After can end before the next normal poll.
        entry.held, entry.held_until = _copy(served), now + ANSWERED_HOLD_SECONDS
        return served
    except AuthExpired as exc:
        entry.cooldown_reason = str(exc)
        entry.cooldown_until = now + AUTH_FAILURE_COOLDOWN_SECONDS
        return _serve_cached(entry, _cooldown_marker(entry, now))
    except TransientFailure as exc:
        usage = ToolUsage(tool="claude", error=str(exc), network_failed=exc.network)

    # A new login that could not be written back is lost after this read, so the
    # next read refreshes again. That must not happen sooner than the normal poll.
    early = usage.network_failed and not renewed
    if usage.error:  # transient (network, DNS): retry next poll, don't cache
        served = replace(_serve_cached(entry, usage.error, plan=usage.plan), network_failed=early)
    else:
        served = usage
    if not early:
        entry.held, entry.held_until = _copy(served), now + ANSWERED_HOLD_SECONDS
    if usage.error:
        return served
    entry.usage, entry.fetched_at = usage, now
    entry.backoff, entry.cooldown_until, entry.cooldown_reason = 0.0, 0.0, ""
    return _copy(usage)


def fetch_claude_usages(profiles: list[ClaudeProfile] | None = None, force: bool = False) -> list[ToolUsage]:
    """One ToolUsage per Claude config tree, each stamped with the tree it came
    from so the caller can attribute it to a subscription. Pass `profiles` to
    reuse a discovery the caller has already done, so the reading and the
    identity can never come from two different scans of the machine."""
    profiles = claude_profiles() if profiles is None else profiles
    usages = []
    for profile in profiles:
        usage = fetch_claude_usage_for(profile, force=force)
        usage.config_dir = str(profile.config_dir)
        usages.append(usage)
    return usages


# ---------------------------------------------------------------- codex


def _window_label(minutes) -> str:
    if minutes == 300:
        return "5h"
    if minutes == 10080:
        return "7d"
    if isinstance(minutes, (int, float)):
        hours = minutes / 60
        if hours >= 24 and hours % 24 == 0:
            return f"{int(hours / 24)}d"
        if hours >= 1:
            return f"{int(hours)}h"
    return f"{minutes}m"


@dataclass
class _RolloutScan:
    """What one Codex rollout said about rate limits, and how far it was read.
    Rollouts are append-only and reach hundreds of MB, so a file that grew is
    read from `offset`, not from the start."""

    mtime_ns: int = 0
    size: int = 0
    inode: int = 0
    offset: int = 0  # end of the last complete line that was read
    tail: bytes = b""  # the bytes just before `offset`, to prove the file only grew
    # Read the whole file again next time. An event with no timestamp takes the
    # file's mtime, which moves with every write, and an event on a line that has
    # no newline yet can still change.
    from_start: bool = False
    latest: tuple[datetime, dict] | None = None
    account_latest: tuple[datetime, dict] | None = None


_ROLLOUT_TAIL_BYTES = 256
_rollout_scans: dict[str, _RolloutScan] = {}


def _newer(best: tuple[datetime, dict] | None, found: tuple[datetime, dict] | None):
    if best is None or (found is not None and found[0] > best[0]):
        return found
    return best


def _scan_rollout(path: Path) -> _RolloutScan | None:
    """The newest rate-limit events in one rollout, or None when it cannot be
    read. Reads only what was written since the last call."""
    key = str(path)
    known = _rollout_scans.get(key)
    try:
        with path.open("rb") as fh:
            stat = os.fstat(fh.fileno())
            if known and (known.mtime_ns, known.size, known.inode) == (
                stat.st_mtime_ns, stat.st_size, stat.st_ino
            ):
                return known
            scan = _resumed(fh, known, stat) or _RolloutScan()
            fh.seek(scan.offset)
            fallback_at = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc)
            for line in fh:
                if line.endswith(b"\n"):
                    scan.offset += len(line)
                    scan.tail = line[-_ROLLOUT_TAIL_BYTES:]
                elif b'"rate_limits"' in line:
                    scan.from_start = True
                if b'"rate_limits"' in line:
                    _fold_rate_limits(scan, line, fallback_at)
    except OSError:
        return None
    scan.mtime_ns, scan.size, scan.inode = stat.st_mtime_ns, stat.st_size, stat.st_ino
    _rollout_scans[key] = scan
    return scan


def _resumed(fh, known: _RolloutScan | None, stat: os.stat_result) -> _RolloutScan | None:
    """A copy of the known scan to continue from, or None when the file must be
    read from the start: it was replaced, cut, or rewritten."""
    if known is None or known.from_start or known.inode != stat.st_ino or stat.st_size < known.size:
        return None
    fh.seek(known.offset - len(known.tail))
    if fh.read(len(known.tail)) != known.tail:
        return None
    return replace(known)


def _fold_rate_limits(scan: _RolloutScan, line: bytes, fallback_at: datetime) -> None:
    try:
        event = json.loads(line.decode("utf-8", "replace"))
    except ValueError:
        return
    rl = (event.get("payload") or {}).get("rate_limits")
    if not isinstance(rl, dict):
        return
    event_at = _parse_ts(event.get("timestamp"))
    if event_at is None:
        scan.from_start = True
        event_at = fallback_at
    if event_at.tzinfo is None:
        event_at = event_at.replace(tzinfo=timezone.utc)
    scan.latest = _newer(scan.latest, (event_at, rl))
    # Codex can emit a model-specific limit alongside the account-wide one. The
    # HUD has one Codex subscription, so it must show the account limit when it
    # is present.
    if rl.get("limit_id") == "codex":
        scan.account_latest = _newer(scan.account_latest, (event_at, rl))


def fetch_codex_usage(root: Path | None = None, scan: int = 40) -> ToolUsage:
    root = root or Path.home() / ".codex"
    sessions_dir = root / "sessions"
    if not sessions_dir.is_dir():
        return ToolUsage(tool="codex", error="no codex sessions found")
    files = sorted(sessions_dir.glob("**/rollout-*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)[:scan]
    latest: tuple[datetime, dict] | None = None
    account_latest: tuple[datetime, dict] | None = None
    for path in files:
        found = _scan_rollout(path)
        if found is None:
            continue
        latest = _newer(latest, found.latest)
        account_latest = _newer(account_latest, found.account_latest)
    in_scan = {str(path) for path in files}
    for key in [k for k in _rollout_scans if k not in in_scan]:
        del _rollout_scans[key]
    latest = account_latest or latest
    if latest is None:
        return ToolUsage(tool="codex", error="no rate-limit data yet")

    read_at, rate_limits = latest
    windows = []
    for key in ("secondary", "primary"):  # show the short window first
        data = rate_limits.get(key)
        if not isinstance(data, dict):
            continue
        resets = data.get("resets_at")
        windows.append(
            UsageWindow(
                label=_window_label(data.get("window_minutes")),
                pct=data.get("used_percent"),
                resets_at=datetime.fromtimestamp(resets, tz=timezone.utc) if resets else None,
            )
        )
    # A rollout file can be touched by another active session after this event,
    # so its mtime does not say which quota snapshot is newest. Codex records
    # the event time itself; old rollouts without that field fall back to mtime.
    return ToolUsage(
        tool="codex",
        plan=(rate_limits.get("plan_type") or "").title(),
        windows=windows,
        read_at=read_at,
        note=f"as of {read_at.astimezone().strftime('%b %d %-I:%M %p')}",
    )


# ---------------------------------------------------------------- opencode


def fetch_opencode_usage(db_path: Path | None = None) -> ToolUsage:
    db_path = db_path or Path.home() / ".local" / "share" / "opencode" / "opencode.db"
    if not db_path.is_file():
        return ToolUsage(tool="opencode", error="no opencode database found")
    cutoff_ms = int((time.time() - 7 * 86400) * 1000)
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            count, spend = con.execute(
                "SELECT COUNT(*), COALESCE(SUM(cost), 0) FROM session "
                "WHERE time_archived IS NULL AND time_updated > ?",
                (cutoff_ms,),
            ).fetchone()
        finally:
            con.close()
    except sqlite3.Error as exc:
        return ToolUsage(tool="opencode", error=str(exc)[:60])
    return ToolUsage(
        tool="opencode",
        plan="pay-as-you-go",
        spend=float(spend),
        spend_sessions=int(count),
        spend_days=7,
        # kept for the --usage text dump and back-compat; the TUI uses the fields
        note=f"${spend:.2f} across {count} session{'s' if count != 1 else ''} · 7d",
    )


# ---------------------------------------------------------------- combined


def collect_usage(
    profiles: list[ClaudeProfile] | None = None, force: bool = False
) -> tuple[list[ToolUsage], datetime]:
    usages = [*fetch_claude_usages(profiles, force=force), fetch_codex_usage(), fetch_opencode_usage()]
    return usages, datetime.now(timezone.utc)
