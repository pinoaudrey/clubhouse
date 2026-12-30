# clubhouse

Forked from josephtutera/agent-hud. The app was Agent HUD until 2026-10-06.
The Python package, the `agenthud` CLI, and `~/.cache/agenthud` keep the old name.

A macOS menu-bar readout for what decides whether a working day goes well: the
sessions waiting on you, how much subscription quota is left across Claude and
Codex, and whether the shared agent setup in `~/.agents` is still healthy. The
daemon still prices usage at API rates (`pricing.py`), but the card no longer
shows that figure.

It is read-only. Nothing in here mutates the machine; the worst it can do is
tell you to go run something yourself. Click a setup problem, and the card opens
a new Claude Code session in `~/.agents` with a prompt asking the Raya seat to
fix that problem. The prompt waits in the composer, and the session starts only
when you send it. The STATIC panel counts the findings that `~/pitch/bin/static.mjs`
lists, and its "send all N to Raya" control opens the same kind of session in
`~/pitch`. The count turns red at 20.

Two halves:

- **`agenthud serve`** — a resident Python daemon that polls subscription usage
  and live agent activity, folds them into one snapshot, writes it atomically to
  `~/.cache/agenthud/hud.json`, and serves it on `http://127.0.0.1:8737/v1/hud`.
  Standard library only, so it runs against a bare `python3`.
- **`hud/`** — a SwiftPM package holding `HUDCore` (the contract structs, theme
  tokens, formatting helpers, and SwiftUI views) and `agenthud-hud`, the thin
  AppKit menu-bar shell that renders them.

This is a fork of [agent-dash](https://github.com/josephtutera/agent-dash),
which paired the same daemon with a terminal TUI. The TUI is gone; the daemon
and the HUD came across intact.

## Run it

```sh
cd hud
swift build -c release
swift run agenthud-hud          # menu-bar app, no dock icon
```

Launching the app is all it takes: it checks whether a daemon is already
answering on the loopback port and starts `python3 main.py serve` itself if not,
stopping it again on quit. To run the daemon on its own instead:

```sh
python3 main.py serve           # --host / --port to move it
```

## Install it as an app

```sh
cd hud
./build-app.sh --install        # builds Clubhouse.app and copies it to /Applications (~/Applications without admin)
```

The bundle records this checkout's path in `AHDaemonRoot`, so an installed copy
still finds the daemon as long as the checkout stays put. Add it under System
Settings > General > Login Items to have it start with the machine.

## Preview render (the review artifact)

The card renders headlessly to a PNG from a committed fixture snapshot, so a
reviewer can see the UI without running the menu bar:

```sh
swift run agenthud-hud --render-preview preview.png                        # problems, dark
swift run agenthud-hud --render-preview-light preview-light.png            # problems, light
swift run agenthud-hud --render-preview-clear preview-all-clear.png        # all clear, dark
swift run agenthud-hud --render-preview-clear-light preview-all-clear-light.png
swift run agenthud-hud --render-preview-menubar preview-menubar.png
swift run agenthud-hud --render-preview-menubar-light preview-menubar-light.png
swift run agenthud-hud --render-preview-decisions-down preview-decisions-down.png
swift run agenthud-hud --render-preview-decisions-down-light preview-decisions-down-light.png
```

The card follows the system appearance: every semantic colour is a
`Theme.dynamic(light:dark:)` pair, and a test resolves each one against both
appearances and fails if the two match, so a token added as a plain hex cannot
ship looking right on only one card.

## Tests

```sh
cd hud && swift test            # HUDCore: decoding, formatting, derivations, render smoke
python3 -m pytest tests         # the daemon: collectors, usage, pricing, snapshot, HTTP
```

## Where things live

| Path | What it is |
|---|---|
| `serve.py` | the daemon: polling, snapshot assembly, atomic write, loopback HTTP |
| `usage.py` | Claude usage over OAuth (with Keychain token refresh and 429 backoff), Codex from its newest account-wide rollout rate-limit event, OpenCode spend |
| `pricing.py` | what the same usage would have cost at published API rates |
| `agents.py` / `activity.py` | which agent sessions are running, and what each is doing |
| `subscriptions.py` | which Claude organizations this machine is signed into, and what to call them |
| `setup_health.py` | runs `~/.agents/bin/check-setup.sh --json` and folds the answer in |
| `static_debt.py` | runs `~/pitch/bin/static.mjs --json` for the Static count and the fix-session link |
| `decisions.py` | reads the open cards from the local decision page (`127.0.0.1:4820/api/queue`) for the decisions count |
| `collectors.py` / `models.py` | the shared session model the collectors are built on |
| `docs/hud-schema.md` | the frozen snapshot contract the Swift app decodes |
| `hud/Sources/HUDCore` | contract structs, theme, formatting, and every SwiftUI view |
| `hud/Sources/agenthud-hud` | the AppKit shell: status item, panel, daemon launcher |

## The card

Each section is a plain list: **NEEDS YOU** (only when something does),
**ACCOUNTS** (with the auto-rotation state on the right when cswap manages
the machine), **SETUP**, **STATIC**.

A limits row is one window on one plan — what it is, a fuel bar for how much is
left, the number, and when it comes back. It used to be three pods each
headlining "the window with the least headroom", and that number was the
problem: which window it quoted moved with whatever happened to be tightest, so
the same big figure meant the 5-hour session on one plan and the Fable weekly on
another, and the reset line under it moved too. There is no headline now, and
nothing shifts.

## Needs you

Sessions sit stopped while you work elsewhere. The daemon reads the record
Claude Code writes for every live session, terminal or Desktop app, so it knows
which ones wait on you and what they wait for.

- **The menu bar** leads with a coral pill that counts the sessions blocked on
  you and the decisions that wait on the decision page. It is absent at zero.
- **The card** opens with NEEDS YOU, in up to three groups. **Blocked** lists
  the waiting sessions, longest wait first, with what each waits for.
  **Decisions** is one row: how many cards wait on the decision page, and the
  first title with its type. A click opens the page. When the page does not
  run, the row says so and gives the command that starts it, and a click
  copies that command. **Finished** lists the sessions that went idle in the
  last two hours, newest first.
- **A click on a row** brings that session forward. A terminal session selects
  its Terminal.app tab by tty and raises the window. The first click triggers
  the macOS Automation prompt for Terminal. A Desktop session opens in the
  Claude app through `claude://code/continue?session=<id>`. A build of the app
  that ignores the link still comes to the front.
- **A notification** goes out when a session starts to wait. A click on it does
  what a click on the row does. The notification goes away when the wait ends.
  The sessions that are already waiting at launch do not send one, and a
  finished session never does. The first launch asks for permission. The
  notifications work only in `Clubhouse.app`, because `swift run` has no bundle
  id. A decision sends no notification from here: the page sends its own.

## The menu bar

The needs-you pill when a session waits on you (see below), one readout for the
signed-in Claude plan, and a single amber dot when the agent setup has problems
(nothing at all when it is clean, or when the daemon could not check it).

The readout is `P 61 5h`: a letter for the account, the percent left in that
plan's 5-hour session window, and a tag that names the window. `P` is a plan you
hold yourself (Max, Pro, or an individual org) and `W` is a seat at work (Team or
Enterprise); the letter comes from the plan word in the subscription id, and an
id that names no plan shows `?`. The number is always the 5-hour window, so it
means the same thing at every glance; the weekly and Fable limits read on the
card. A plan with no 5-hour window (an Enterprise seat, whose one limit is the
spend cap) shows its tightest window instead, and the tag says so: `$` for the
spend cap.

The bar speaks for one plan because that is the one a bare `claude` spends right
now. Every other plan, and every window of each plan, reads on the card a click
away. Codex stays off the bar: it has no session limit and no switcher, so it
never changes "can I keep working right now" from one minute to the next.

The number is in the bar's own ink while the plan is healthy, and takes the
severity colour under 25% left, the same threshold at which a pod lights. Which
account is signed in never colours anything. A plan with no reading, or with a
reading older than ten minutes, keeps its letter and shows a dim dash in place
of the number: absence must never read as healthy. A rate-limit cooldown keeps
the last number, because the daemon dates a cached reading from its last good
read, so a plan that cannot recover still turns into the dash.
With no Claude plan signed in, or the daemon offline, the bar shows two dim
dashes.

Deliberately no countdown. The only one that fits in a status item is the soonest
reset across every plan, which is a single number that does not say which plan it
belongs to. The card gives each plan its own resets.

That colour is why the status item is **not** a template image, which is the
conventional choice. A template throws its pixels away and takes AppKit's tint,
guaranteeing contrast over any wallpaper, but it would also flatten green, amber
and red into one shade. So the glance draws in real colour and resolves
everything that is not severity against the menu bar's own appearance instead,
re-rendering whenever that appearance changes.

## Setup health

The panel is a passthrough of `~/.agents/bin/check-setup.sh --json`, which is the
same gate a human runs in a terminal. The daemon performs no checks of its own,
so the panel and the terminal cannot drift apart.

It fails closed. The check exiting non-zero is *success* — that is how it reports
problems — but anything meaning "we could not ask" (no script, a script that
predates `--json`, a crash, a hang, output that is not the contract) produces no
block at all, and the card says **setup unknown** rather than showing a green
panel nobody established. The daemon clears the block on a failed poll rather
than holding the last good answer, so the card can never show yesterday's
all-clear.

## Staying current

| what can go stale | what happens |
|---|---|
| the Claude OAuth token (they last ~8h) | refreshed from the stored refresh token before it expires, and once more on a 401; the new token is written back so Claude Code and the HUD keep sharing one credential. The rest of the entry, such as MCP sign-ins, stays as it was |
| a Keychain entry too long for `security -i` (about 3.5 KB, so several MCP sign-ins) | the token is not refreshed, because the new one could not be saved; the pod says `login expired · open Claude Code to renew it` |
| the refresh token itself, or a signed-out account | the reading keeps its last-good numbers and the pod says `signed out · run claude auth login`, then sits out 15 minutes rather than hammering a dead credential |
| a locked Keychain | same, with `unlock Keychain or sign in to Claude Code` |
| the usage endpoint rate-limiting us | exponential backoff from 2 to 15 minutes, and the pod says `rate limited · retry 4m` |
| the network | the pod shows the last-good numbers and says `no network · retries by itself`; accounts whose request could not be sent are asked again after 15 seconds, then 30, 60, 120 and 180, until one works. A token refresh that could not be sent is retried too, not taken for a sign-out. One that was sent but got no clear answer waits 15 minutes, because the service may already have replaced the refresh token. So does a login that the usage endpoint refused and that could not be renewed. An HTTP error or a lost answer from the usage endpoint is not retried early, and a rate limit always waits out its cooldown |
| Codex figures going old | Codex has no API — its numbers come from the newest account-wide rate-limit event written by a turn — so the reading carries `read_at`, and a pod older than 10 minutes says `as of 3d ago` |
| the daemon dying | the app notices it has no snapshot and restarts it, backing off from 15 seconds to 5 minutes so a port held by something else cannot cause a spawn loop |
| `check-setup.sh` being absent, old, slow or broken | the setup block is omitted and the card says **setup unknown**, never a false all-clear |

Poll intervals: live agent activity every 2s, setup health every 10 minutes
(every 60s while it finds a problem or cannot answer), subscription usage every
180s. Usage is deliberately slow and always goes through `usage.py`'s own cache
and backoff, because the endpoint is rate-limited per account and every running
Claude Code session polls it too.

## Safety

The HTTP API has no authentication, so it refuses to bind anything but loopback
unless `AGENTHUD_SERVE_ALLOW_REMOTE=1` is set. It sends no CORS headers and
rejects a request whose `Host` is not an IP address, `localhost`, or the `--host`
value, so a web page open in your browser cannot read the snapshot. No
credentials, tokens, or paths beyond an agent's working directory ever reach the
snapshot.
