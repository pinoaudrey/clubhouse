# HUD snapshot schema (v6)

The `agenthud serve` daemon maintains one JSON snapshot of subscription usage and
live agent activity. It is written atomically to `~/.cache/agenthud/hud.json` on
every meaningful change and served over a loopback HTTP API. This document is the
contract for the Swift HUD app: the field names below are frozen and will not be
renamed.

**v2** added the `setup` block, and later `subscriptions[].read_at`,
`subscriptions[].trees`, and `subscriptions[].active`. **v3** added the `swap`
block. **v4** added `agents[].session_id`, `title`, `surface`, `tty`,
`host_session_id`, and `state_since`, and started to list Claude Desktop app sessions in `agents[]`.
**v5** added the `static` block. **v6** added the `decisions` block.
Everything from v1 is unchanged, and every field added since is optional
on the reading side, so an older snapshot still decodes.

## Serving it

- `GET /v1/hud` returns the snapshot as `application/json`.
- `GET /v1/health` returns `{"ok": true, "version": 6}`.
- Any other path returns `404`.
- The server binds loopback only (default `127.0.0.1:8737`). It sends no
  CORS headers, so a web page in a browser cannot read the snapshot.
- The `Host` header must be an IP address, `localhost`, or the `--host` value. Any
  other name returns `403`. Local tools and the Swift app already send one of these.
- Because the API has no authentication, a non-loopback `--host` (anything other
  than `127.0.0.1`, `::1`, or `localhost`) is refused with a clear error. Set the
  environment variable `AGENTHUD_SERVE_ALLOW_REMOTE=1` to override at your own risk.
- No credentials or tokens ever appear in the snapshot. The only file paths are
  the agent working directories and the Pitch workspace paths inside
  `static.fix_link`.

Run it with `agenthud serve` (or `agenthud --serve`), optionally with `--host` and
`--port`.

## Polling

- Subscription usage polls every 180 seconds (an account whose request cannot be sent because
  the network is down is retried after 15 seconds, doubling up to 180), always through usage.py's cache and
  429 backoff, because the Anthropic usage endpoint is rate-limited per account
  and shared with every live Claude Code session. This daemon is meant to be the
  single resident poller.
- Live activity (running agents and their state) polls every 2 seconds, since it
  is cheap on-disk reads plus one `ps` call. A session's title comes from a
  bounded tail of its transcript, reread only when the file changes.
- Setup health polls every 10 minutes while the setup is clean, and every 60
  seconds while the check finds a problem or cannot answer. It shells out to
  `~/.agents/bin/check-setup.sh`, which starts hundreds of processes, and drift
  arrives at the speed of a person editing a config file. The shorter interval
  makes a fix show soon.
- Swap state polls every 30 seconds. `cswap list --json` answers from claude-swap's
  own usage cache (its auto-rotator is the poller), so this adds nothing to the
  rate-limited usage endpoint; the faster pace exists because a switch lands in
  running sessions within about 30 seconds, and the card claiming the wrong
  account is active is the confusion the block exists to remove.
- Static findings poll every 5 minutes. `~/pitch/bin/static.mjs --json` walks the
  workspace in under a second, and its findings change only when someone edits
  a document there.
- Decisions poll every 30 seconds. The local decision page answers in
  milliseconds, and it sends its own notification for each new card, so the
  count can lag by half a minute.

## Top-level shape

```json
{
  "version": 5,
  "generated_at": "2026-07-21T18:04:05.123456+00:00",
  "subscriptions": [ ... ],
  "agents": [ ... ],
  "value": { ... } | null,
  "soonest_reset": { ... } | null,
  "setup": { ... } | null,
  "swap": { ... } | null,
  "static": { ... } | null,
  "decisions": { ... } | null
}
```

| field | type | meaning |
|---|---|---|
| `version` | int | Schema version. `6` for this contract. |
| `generated_at` | ISO8601 string with offset | When this snapshot was built (UTC). |
| `subscriptions` | array | One entry per Claude account plus Codex. OpenCode is BYOK, not a subscription, so it never appears here. |
| `agents` | array | Every running claude / codex / opencode session detected right now: terminal sessions, plus Claude Desktop app sessions. |
| `value` | object or null | Dollar value delivered vs. subscription cost. `null` when the pricing collector is unavailable. |
| `soonest_reset` | object or null | The single earliest-resetting window across all subscriptions, or `null` when no window reports a reset time. |
| `setup` | object or null | Whether the shared agent setup in `~/.agents` is healthy, verbatim from `check-setup.sh --json`. `null` means the question could not be asked, or the first check after launch has not ended — **never that the setup is fine**. |
| `swap` | object or null | claude-swap's account rotation state: the managed slots, which one holds the default profile's credential, and whether the auto-rotator is alive. `null` means cswap is absent or could not answer — the card omits the auto-rotation state from the ACCOUNTS rule, **never renders it as "rotation off"**. |
| `decisions` | object or null | The decisions that wait for an answer on the local decision page, or what stops the page from giving them. `null` only before the first poll. |
| `static` | object or null | The count of Static findings in the Pitch workspace (`~/pitch`), and the link that sends them to the Raya seat in a new Claude Code session. `null` means the question could not be asked, **never that there are no findings**. |

## `subscriptions[]`

```json
{
  "id": "claude-team",
  "provider": "claude",
  "label": "Claude Team",
  "trees": ["cswap:team"],
  "active": false,
  "read_at": "2026-08-02T21:38:04+00:00",
  "windows": [ ... ],
  "tightest": { "kind": "session_5h", "pct_left": 62, "resets_at": "..." } | null,
  "stale": null,
  "active_agents": 2
}
```

A Claude subscription is an **organization**, not a config directory. Claude Code
keeps one tree per account you are signed into — the built-in `~/.claude` plus any
`~/.claude-<name>` made with `CLAUDE_CONFIG_DIR` — but the tree is only where the
session state lives; the organization is what holds the quota. So two trees signed
into one organization are reported as **one** subscription naming both, and two
trees on different organizations stay apart even when the same person owns both.
`accountUuid` is deliberately not used: it is the same person on both, so keying
on it would fold two real subscriptions into one and halve the quota reported.

The organization is read from the account metadata Claude Code keeps beside each
tree, and that file is rewritten as sessions come and go, so a tree can go on
naming an organization it no longer spends against. The credential the tree
actually holds settles it: when the plan on that credential contradicts the
organization on file, the tree is reported on its own, named by the credential.
Otherwise a tree carrying a stale claim collapses into somebody else's
subscription and its reading is dropped as a duplicate, which takes a whole plan
off the readout at the moment its quota is most worth seeing.

| field | type | meaning |
|---|---|---|
| `id` | string | Stable id, derived from the organization: `claude-<plan>` (`claude-max`, `claude-team`, `claude-pro`, …). Two organizations on one plan are told apart by name (`claude-team-carepilot`) and, failing that, by a slice of the organization uuid. A tree with no readable account keeps a directory-derived id (`claude-default`, `claude-<suffix>`) so it is still reported rather than dropped. Codex is always `codex`. A cswap account with no config tree on the machine gets `claude-<8 chars of the organization uuid>` until a profile exists for it. |
| `provider` | `"claude"` \| `"codex"` | Which vendor this subscription is. |
| `label` | string | Display name, e.g. `Claude Max`, `Claude Team`, `Claude Team (CarePilot)`, `Codex Pro`. |
| `trees` | array of strings | The config trees signed into this subscription, e.g. `["~/.claude", "~/.claude-work"]`. More than one means they were collapsed into this entry. Empty for Codex, and for a reading the daemon could not attribute to a tree. |
| `active` | bool | Whether a session started right now with no account named would spend this subscription. Exactly one Claude subscription is active at a time: claude-swap switches accounts by rewriting `~/.claude`, so this moves as it swaps and is the only field that says which plan is currently paying. Always `true` for Codex, which has one login and no switcher. `false` for a reading the daemon could not attribute to a tree, since an unattributed reading cannot be shown to be the live one. Absent in snapshots from a daemon older than this field; decode it as `false`. |
| `read_at` | ISO8601 string, or null | When these numbers were last **true** — not when the snapshot was built. Claude is re-read on the usage poll, so this tracks it closely. Codex has no API to ask: its figures come out of a rollout file written as a side effect of a turn. The daemon uses the newest account-wide rate-limit event timestamp, falling back to the file mtime only for older event records that did not carry a timestamp, so a model-specific limit or another active session cannot overwrite the subscription reading. A reader must treat an old `read_at` as a reason to say so, because a weekly window that has since reset makes an old percentage wrong rather than merely late. `null` when the reading carries no timestamp (an older daemon, or a subscription with no successful read yet). When the tree's own read fails (cswap invalidates the token of every inactive profile when it switches and at boot), the daemon uses the reading `cswap list --json` holds for that account, and `read_at` is the time cswap fetched it. |
| `windows` | array | The usage windows this subscription reports (see below). |
| `tightest` | object or null | The window with the least headroom (lowest `pct_left`), copied out for quick access. `null` when no window has a percentage. Carries `kind`, `pct_left`, `resets_at`. |
| `stale` | string or null | `null` when the reading is fresh. A human reason like `"rate limited, retry 4m"` when the values are last-good rather than current (rate limit cooldown or a fetch failure). Stale data is never presented as fresh: the windows keep their last-good numbers and this field says why. |
| `active_agents` | int | How many entries in `agents[]` are attributed to this subscription. |

### `subscriptions[].windows[]`

```json
{
  "kind": "session_5h",
  "pct_left": 62,
  "resets_at": "2026-07-21T22:00:00+00:00",
  "pace": { "projected_dry_at": "2026-07-21T21:10:00+00:00", "margin_seconds": -3000 } | null
}
```

| field | type | meaning |
|---|---|---|
| `kind` | string | The window type. Claude reports `session_5h` (the 5-hour session limit), `weekly_7d` (the 7-day limit), `weekly_fable` (the model-scoped weekly limit, Fable on Max/Team), and `spend` (the Enterprise monthly spend cap, which has no fixed duration and so never carries `pace`). Codex reports `session_5h` and `weekly`. |
| `pct_left` | int 0-100, or null | Percent of the quota still available (`100 - utilization`). `null` when the subscription doesn't report a percentage for this window. |
| `resets_at` | ISO8601 string, or null | When the window rolls over. `null` when unknown. |
| `pace` | object or null | A linear burn projection, computed only for the subscription's tightest window and only when computable (needs a reset time and some usage). `null` on every other window. |

`pace.projected_dry_at` is when the quota would hit zero if the average burn since
the window opened continued. `pace.margin_seconds` is how many seconds of slack
that leaves before `resets_at`: positive means the window resets before you run
dry (safe), negative means you would run out first at the current pace.

## `agents[]`

```json
{
  "pid": 59001,
  "tool": "claude",
  "project": "web-app",
  "cwd": "/Users/you/Repos/web-app",
  "state": "working",
  "action": "editing auth.py",
  "since_seconds": 720,
  "subscription_id": "claude-team",
  "session_id": "6fbc7a17-095c-418c-af8e-775f82eb083d",
  "title": "Fix the login redirect",
  "surface": "terminal",
  "tty": "ttys012",
  "host_session_id": null,
  "state_since": "2026-10-02T18:50:01.780000+00:00"
}
```

Claude sessions come from the record Claude Code writes for each live session,
`<tree>/sessions/<pid>.json`, in every config tree (the default `~/.claude`,
sibling `~/.claude-<name>` trees, and claude-swap profiles). A record counts only
while its pid is alive and the process start time matches the record's
`procStart`, so a record left behind by a dead process, or a pid the system has
since reused, never shows as a session. Headless SDK runs (`entrypoint:
"sdk-cli"`) are left out, because they never wait on a person. Codex and
opencode still come from a `ps` scan of processes with a terminal.

| field | type | meaning |
|---|---|---|
| `pid` | int | Process id of the agent session. |
| `tool` | `"claude"` \| `"codex"` \| `"opencode"` | Which CLI this is. |
| `project` | string | Basename of the working directory. |
| `cwd` | string | Full working directory path. |
| `state` | `"working"` \| `"waiting"` \| `"idle"` | Live status. `waiting` means it is blocked on the user (e.g. a permission prompt or a question). For Claude it is the session record's own `status`. An unknown status is reported as `idle`. |
| `action` | string or null | The current action text (e.g. `editing auth.py`) when known, else `null`. For a `waiting` Claude session it is what the session waits for (e.g. `input needed`). |
| `since_seconds` | int or null | Approximate session uptime in seconds, or `null` when not derivable. |
| `subscription_id` | string or null | The subscription this agent spends against, when determinable. Codex agents are always `codex`; a Claude agent is matched to the config tree holding its per-pid session file, and from there to that tree's subscription; opencode and unresolved agents are `null`. |
| `session_id` | string or null | The transcript id the session writes. `null` when the tool does not expose one. Added in v4. |
| `title` | string or null | What to call the session. For Claude, best source first: the name the person gave it (or the name the Desktop app gave it), the newest AI title in the transcript, the newest prompt typed, then the working directory's basename. A name Claude Code made up from the directory is skipped. `null` for tools with no title source. Added in v4. |
| `surface` | `"terminal"` \| `"desktop"` | Where the session lives. `desktop` is the Claude Desktop app, which has no terminal to raise; everything else is `terminal`. Absent before v4; decode it as `terminal`. |
| `tty` | string or null | The session's controlling terminal as `ps` names it (`ttys012`), which is how a reader finds the Terminal tab to bring forward. `null` for `desktop` sessions and when unknown. Added in v4. |
| `host_session_id` | string or null | The Claude Desktop app's own id for a `desktop` session (`local_e9459081-…`), which its `claude://code/continue?session=<id>` link opens. `null` for `terminal` sessions. Added in v4. |
| `state_since` | ISO8601 string, or null | When `state` last changed: for a `waiting` session, when it started to wait; for an `idle` one, when it finished. A timestamp rather than a running count, so the snapshot does not change every second while nothing happens. `null` when unknown (every non-Claude agent today). Added in v4. |

## `value`

```json
{
  "today_usd": 42.10,
  "month_usd": 830.55,
  "subs_cost_usd": 400.0,
  "multiple": 2.08,
  "by_sub": { "claude-team": { "today_usd": 30.0, "month_usd": 600.0 } }
}
```

`null` as a whole when the pricing module is not present on this build, or when
its output cannot be JSON-serialized (the daemon validates the block and drops it
rather than crash). When present, the daemon prefers `pricing.hud_value()`, which
returns exactly this contract; older builds exposing only `collect_value()` are
coerced down to it. The block estimates the API-equivalent dollar value of the
work done today and this month, the flat monthly subscription cost
(`subs_cost_usd`, may be `null`), the value-to-cost `multiple` (may be `null`),
and a per-subscription breakdown keyed by subscription id.

## `soonest_reset`

```json
{ "subscription_id": "claude-team", "kind": "session_5h", "resets_at": "2026-07-21T22:00:00+00:00" }
```

The earliest upcoming window reset across every subscription, so the HUD can show
a single "next reset" without walking the whole tree. `null` when nothing reports
a reset time.

## `setup`

```json
{
  "version": 1,
  "generated_at": "2026-08-03T01:23:32+00:00",
  "problems": 2,
  "sections": [
    {
      "title": "every Claude account behaves the same",
      "label": "accounts",
      "summary": "model",
      "status": "problem",
      "results": [
        {
          "status": "problem",
          "message": ".claude-team differs from ~/.claude in: model",
          "fix": "decide which is right, apply it to both, then",
          "fix_command": "bin/capture.sh"
        }
      ]
    }
  ]
}
```

Passed through verbatim from `~/.agents/bin/check-setup.sh --json`, which is the
same gate a human runs in a terminal. The daemon deliberately performs no checks
of its own: two implementations would eventually disagree about what healthy
means, and the HUD is the one nobody re-derives. `version` here is the
check-setup contract's own, independent of the snapshot's.

| field | type | meaning |
|---|---|---|
| `problems` | int | How many results across all sections are problems. |
| `sections[].title` | string | The full sentence the terminal prints. |
| `sections[].label` | string | A short name for one row in a panel, e.g. `accounts`. |
| `sections[].summary` | string | The section's roll-up: `12 on PATH` when it is fine, or what went wrong (`model`, `3 files`) when it is not. |
| `sections[].status` | `"ok"` \| `"problem"` | `problem` when any result in the section is. |
| `results[].status` | `"ok"` \| `"warn"` \| `"problem"` | The level of this result. A `warn` never makes the section a problem. |
| `results[].message` | string | The line the terminal prints for this result. |
| `results[].fix` | string | The prose part of the fix, possibly empty. |
| `results[].fix_command` | string | The runnable part, split out so a reader can offer it as copyable. Empty when the fix is prose all the way through. |

`null` rather than an object whenever the question could not be asked: no script,
a script that predates `--json`, a crash, a hang, or output that is not the
contract. **A reader must render `null` as unknown, not as healthy.** A green
panel that is really "we could not ask" is worse than no panel, and the daemon
clears the block on a failed poll rather than holding the last good answer, so
the card can never show yesterday's all-clear.

The check exiting non-zero is *success*: exit 1 is how it reports problems. Only
exit 2, its own "I could not run", produces a `null` block.

## `swap`

```json
{
  "active_slot": 1,
  "accounts": [
    {
      "slot": 1,
      "alias": "work",
      "email": "audrey@carepilot.com",
      "organization_uuid": "780d6270-...",
      "subscription_id": "claude-team",
      "active": true
    }
  ],
  "auto": { "running": true, "threshold": 90 } | null
}
```

Read from `cswap list --json` (claude-swap's documented scripting interface,
schemaVersion 1), which answers from its own cache. cswap can rotate which
account holds the default `~/.claude` profile's credential mid-session, so a
config tree no longer implies an account; this block is the card's answer to
"which account is billing right now".

| field | type | meaning |
|---|---|---|
| `active_slot` | int or null | The cswap slot whose credential the default profile currently holds. `null` when cswap could not say. |
| `accounts[].slot` | int | cswap's slot number for this account. |
| `accounts[].alias` | string or null | The short name its owner gave it (`work`, `personal`). |
| `accounts[].email` | string or null | The account's email, a display fallback when there is no alias. |
| `accounts[].organization_uuid` | string or null | The organization the account belongs to — the same key `subscriptions[]` entries are grouped by. |
| `accounts[].subscription_id` | string or null | The `subscriptions[]` entry this account resolves to on this machine, joined by organization uuid. `null` when the organization is not signed in here; an account is never guessed onto another subscription. |
| `accounts[].active` | bool | Whether this slot holds the default profile's credential. This is the same fact `subscriptions[].active` reports, reached through cswap instead of through the tree; the two can disagree only transiently, because subscriptions rebuild on the slower usage poll. A reader showing both should use the same words for them. |
| `auto` | object or null | The auto-rotator's state: `running` (a `cswap auto` process is alive) and `threshold` (the window percentage it switches at, `null` when unreadable or when the rotator is not running). The whole object is `null` when the question could not be asked — **unknown, never "off"**: a rotator we could not see might be switching accounts right now. |

`null` as a whole whenever cswap is absent, hangs, fails, or answers outside the
contract. The daemon clears the block on a failed poll rather than holding the
last good answer, because the block's entire claim is about *right now*.

## `static`

```json
{
  "generated_at": "2026-10-29T19:34:00.000Z",
  "score": 102,
  "band": "CRITICAL",
  "count": 34,
  "fix_link": "claude://code/new?q=raya%20please%20fix%0A...&folder=%2FUsers%2F...%2Fpitch" | null
}
```

Read from `~/pitch/bin/static.mjs --json` (`PITCH_DIR` moves it). The engine
builds the prompt and the link, so the card and the Pitch dashboard send the
same request.

| field | type | meaning |
|---|---|---|
| `generated_at` | ISO8601 string or null | When the engine scored the workspace. |
| `score` | int | The weighted Static score. Each finding adds its detector's weight. |
| `band` | string | `CLEAR`, `LOW`, `ELEVATED`, `HIGH`, or `CRITICAL`, from the score. |
| `count` | int | How many findings the engine lists. This is the number the card shows. |
| `fix_link` | string or null | A `claude://code/new?` link that opens a new Claude Code session in the workspace, with a prompt that asks the Raya seat to fix every listed finding. The session starts only when it is sent. `null` when there is nothing to send, or when the engine gave a link with any other scheme. |

`null` as a whole when the workspace or `node` is missing, or when the engine
fails, hangs, or answers outside the contract. An engine without the `fix` field
still produces a block when its score is 0, and `null` otherwise.

## `decisions`

```json
{
  "count": 3,
  "oldest": [
    { "title": "Which name fits the new settings widget?", "type": "Pick a name" }
  ],
  "state": "ok"
}
```

```json
{
  "count": 0,
  "oldest": [],
  "state": "page_down",
  "problem_code": "not_running",
  "fix": "In a terminal, run:",
  "fix_command": "<this Mac's own start command>"
}
```

Read from `GET http://127.0.0.1:4820/api/queue`, the local decision page, with
a 45-second timeout, longer than the page's own wait for the Inbox, on its own
thread. A read that fails in any way gives a problem block, never the last
count. The page answers `{"cards": [...]}`, or `{"problem":
{"code": ...}}` with an error status when the Inbox behind it cannot give the
cards. The card text comes from agents, so the daemon passes on only short
plain text: no ids, no links, no markup.

| field | type | meaning |
|---|---|---|
| `count` | int | How many cards wait. `0` in every state but `ok`. |
| `oldest` | array | The first cards in the page's own order, at most 3. The cards carry no time, so the page's order stands for age. Empty in every state but `ok`. |
| `oldest[].title` | string | The question, on one line, cut to 80 characters. `untitled decision` when the card has none. |
| `oldest[].type` | string or null | A short label for the kind of ask (`Pick a name`, `Send as you`), cut to 40 characters. |
| `state` | `"ok"` \| `"page_down"` \| `"inbox_problem"` | `ok`: the page answered with the cards. `page_down`: nothing answered on the port, or the answer took longer than the timeout. `inbox_problem`: the page runs but could not give the cards, or gave an answer outside this contract. |
| `problem_code` | string, absent when `ok` | For `page_down`: `not_running` or `not_answering`. For `inbox_problem`: the page's own problem code (`stopped`, `decisions_off`, ...), or `bad_answer` for an answer outside the contract (a broken or cut answer, or one larger than 1 MB). Only a lowercase word passes through. |
| `fix` | string, absent when `ok` | What to do, in words. For `inbox_problem` it sends the reader to the page, which shows the fix for each problem code. For `bad_answer` it says to bring the two versions together. |
| `fix_command` | string, `page_down` only, optional | The command that starts the page, ready to copy. This repo is public, so the daemon reads it from `~/.config/clubhouse/decision-page.json` (`{"fix": "<words>", "fix_command": "<command>"}`) on the Mac. Without that file, `fix` says how to set it. |

A reader shows a row for `ok` with a count above zero, and for each problem
state. An `ok` with nothing waiting shows nothing. The only address a reader
opens is the page itself, `http://127.0.0.1:4820`, never a link from the card
text. The page sends its own notification for each new card, so a reader sends
none.
