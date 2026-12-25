"""Detect currently running claude / codex / opencode / gemini sessions.

Claude Code announces itself: every live session, terminal or Desktop app,
writes `<tree>/sessions/<pid>.json` with its transcript id, working directory,
status, and name. Those records are the source for Claude, checked against the
process table so a record left behind by a dead process (or one whose pid has
since been reused) never reports as a session.

The other CLIs say nothing on disk, so they come from a scan of the process
table for the binaries with a real controlling terminal (which filters out
desktop apps, dev servers, and crashpad helpers), with each process's working
directory resolved so the dashboard can match it back to a session title.
"""

from __future__ import annotations

import glob
import json
import os
import re
import subprocess
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

from activity import claude_status, claude_title
from subscriptions import config_trees

_TOOL_PATTERNS = {
    "codex": re.compile(r"(?:^|\s|/)codex(?:\s|$)"),
    "opencode": re.compile(r"(?:^|\s|/)opencode(?:\s|$)"),
    # Gemini is a Node CLI, so a running session shows up as
    # `node .../@google/gemini-cli/bundle/gemini.js`; match the entrypoint
    # filename (and the bare `gemini` command) rather than a native binary.
    "gemini": re.compile(r"(?:^|\s|/)gemini(?:-cli)?(?:\.js)?(?:\s|$)"),
}

# lines that look like a match but aren't an interactive agent session
_EXCLUDE = re.compile(r"agenthud|grep|pgrep|/bin/z?sh -c|/bin/ba?sh -c|-z?sh\b|--version|--help")

# Claude Code entrypoints that never wait on a person. An SDK run is headless,
# so listing it would only add sessions nobody can bring forward.
_HEADLESS_ENTRYPOINTS = {"sdk-cli"}


@dataclass
class RunningAgent:
    tool: str
    pid: int
    tty: str
    elapsed: str  # friendly: "4h 12m"
    cwd: str
    title: str = ""  # what to call the session ("" when the tool gives no way to tell)
    session_id: str = ""  # exact transcript id when the tool exposes one
    # live activity: claude's comes with its session record, the rest is filled
    # in by activity.enrich (defaults = not-yet-known)
    state: str = "unknown"  # "working" | "idle" | "waiting" | "unknown"
    label: str = ""  # current action, e.g. "running command"
    tokens: int = 0  # live token count for this session (0 if unknown)
    surface: str = "terminal"  # "terminal" | "desktop" (the Claude Desktop app)
    host_session_id: str = ""  # the Desktop app's own id for the session ("local_…")
    state_since: datetime | None = None  # when `state` last changed (None if unknown)


def _etime_seconds(etime: str) -> int:
    """ps etime is [[dd-]hh:]mm:ss."""
    days = 0
    if "-" in etime:
        day_part, etime = etime.split("-", 1)
        days = int(day_part)
    parts = [int(p) for p in etime.split(":")]
    hours, minutes, seconds = ([0, 0, 0] + parts)[-3:]
    return ((days * 24 + hours) * 60 + minutes) * 60 + seconds


def _etime_later(etime: str, seconds: float) -> str:
    """What ps would print for the same process `seconds` later."""
    minutes, sec = divmod(_etime_seconds(etime) + int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    days, hours = divmod(hours, 24)
    if days:
        return f"{days:02d}-{hours:02d}:{minutes:02d}:{sec:02d}"
    return f"{hours:02d}:{minutes:02d}:{sec:02d}" if hours else f"{minutes:02d}:{sec:02d}"


def _elapsed(etime: str) -> str:
    """ps etime, compressed to '2d 4h' / '4h 12m' / '12m'."""
    total_min = _etime_seconds(etime) // 60
    if total_min >= 24 * 60:
        return f"{total_min // (24 * 60)}d {(total_min % (24 * 60)) // 60}h"
    if total_min >= 60:
        return f"{total_min // 60}h {total_min % 60}m"
    return f"{max(total_min, 1)}m"


@dataclass(frozen=True)
class _Process:
    pid: int
    tty: str
    etime: str
    lstart: str
    command: str


def _processes() -> list[_Process]:
    """Every process on the machine, from one `ps`, in pid order.

    `lstart` is read in UTC with the C locale, because that is how Claude Code
    writes the `procStart` it compares against ("Fri Oct  2 16:17:44 2026")."""
    try:
        out = subprocess.run(
            ["ps", "ax", "-ww", "-o", "pid=,tty=,etime=,lstart=,command="],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=5,
            env={**os.environ, "TZ": "UTC", "LC_ALL": "C"},
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    return _parse_ps(out.stdout)


def _parse_ps(output: str) -> list[_Process]:
    processes = []
    for line in output.splitlines():
        parts = line.split(None, 8)  # lstart is five words
        if len(parts) == 9 and parts[0].isdigit():
            pid, tty, etime, *lstart, command = parts
            processes.append(_Process(int(pid), tty, etime, " ".join(lstart), command))
    return processes


def _terminal_tool(proc: _Process) -> str | None:
    """Which terminal CLI this process is, if it is one."""
    if proc.tty == "??" or _EXCLUDE.search(proc.command):
        return None
    return next((tool for tool, pattern in _TOOL_PATTERNS.items() if pattern.search(proc.command)), None)


def _terminal_agents(processes: list[_Process]) -> list[RunningAgent]:
    agents = []
    codex_ttys: set[str] = set()
    for proc in processes:
        tool = _terminal_tool(proc)
        # The Codex CLI is a Node wrapper around a native binary. Both
        # processes share the terminal, but represent one interactive
        # session. `ps ax` is PID ordered, so the wrapper arrives first.
        if tool is None or (tool == "codex" and proc.tty in codex_ttys):
            continue
        agents.append(RunningAgent(tool=tool, pid=proc.pid, tty=proc.tty,
                                   elapsed=_elapsed(proc.etime), cwd=_cwd_for(proc)))
        if tool == "codex":
            codex_ttys.add(proc.tty)
    return agents


# pid -> (lstart, when it was read, cwd). A terminal CLI keeps the directory it
# started in, so one `lsof` a minute is enough for a process. The first seconds
# are not cached, because a CLI can change directory while it starts.
_CWD_TTL_SECONDS = 60.0
_cwd_cache: dict[int, tuple[str, float, str]] = {}


def _cwd_for(proc: _Process) -> str:
    now = time.monotonic()
    known = _cwd_cache.get(proc.pid)
    if known and known[0] == proc.lstart and now - known[1] < _CWD_TTL_SECONDS:
        return known[2]
    cwd = _cwd_for_pid(proc.pid)
    if cwd and not proc.etime.startswith("00:0"):  # under 10 seconds old
        _cwd_cache[proc.pid] = (proc.lstart, now, cwd)
    return cwd


def _cwd_for_pid(pid: int) -> str:
    try:
        out = subprocess.run(
            ["lsof", "-a", "-p", str(pid), "-d", "cwd", "-Fn"],
            capture_output=True,
            text=True,
            timeout=3,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    for line in out.stdout.splitlines():
        if line.startswith("n/"):
            return line[1:]
    return ""


def _read_json(path: str | Path) -> dict | None:
    try:
        with open(path) as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _parse_lstart(text: str) -> float | None:
    try:
        began = datetime.strptime(text, "%a %b %d %H:%M:%S %Y")
    except ValueError:
        return None
    return began.replace(tzinfo=timezone.utc).timestamp()


def _same_process(record: dict, lstart: str) -> bool:
    """Whether the live process at this pid is the one that wrote the record.

    pids are reused, so liveness alone would let a stale record describe some
    unrelated process. `procStart` is the process start time as `ps` prints it,
    so an exact match settles it. A record without one falls back to a sanity
    check: the process must have started no later than the session did, which
    a reused pid (started afterwards) fails."""
    proc_start = record.get("procStart")
    if isinstance(proc_start, str) and proc_start.strip():
        return " ".join(proc_start.split()) == lstart
    started_ms = record.get("startedAt")
    began = _parse_lstart(lstart)
    if not isinstance(started_ms, (int, float)) or began is None:
        return False
    return began <= started_ms / 1000 + 1  # lstart has one-second resolution


_Records = dict[int, tuple[dict, Path]]


def _claude_records(trees: list[str | Path]) -> _Records:
    """pid -> (record, tree) for every interactive session on record, live or not."""
    records: _Records = {}
    for tree in trees:
        for path in glob.glob(str(Path(tree) / "sessions" / "*.json")):
            stem = Path(path).stem
            if not stem.isdigit():
                continue
            record = _read_json(path)
            if not record or record.get("entrypoint") in _HEADLESS_ENTRYPOINTS:
                continue
            records.setdefault(int(stem), (record, Path(tree)))
    return records


def _claude_sessions(records: _Records, processes: list[_Process]) -> list[RunningAgent]:
    """Every live interactive Claude Code session, from the per-pid records Claude
    Code writes, with status and title attached."""
    table = {proc.pid: proc for proc in processes}
    agents = []
    for pid, (record, tree) in records.items():
        proc = table.get(pid)
        if proc is None or not _same_process(record, proc.lstart):
            continue
        desktop = record.get("entrypoint") == "claude-desktop"
        status = claude_status(record)
        cwd = record.get("cwd") if isinstance(record.get("cwd"), str) else ""
        host_id = record.get("hostSessionId") if desktop else ""
        agents.append(RunningAgent(
            tool="claude",
            pid=pid,
            tty="" if desktop or proc.tty in ("??", "-") else proc.tty,
            elapsed=_elapsed(proc.etime),
            cwd=cwd,
            title=claude_title(record, tree),
            session_id=status.session_id,
            state=status.state,
            label=status.label,
            surface="desktop" if desktop else "terminal",
            host_session_id=host_id if isinstance(host_id, str) else "",
            state_since=status.since,
        ))
    return agents


# Between two reads of the process table the activity poll asks only whether the
# processes it knows still run, which needs no `ps`. A terminal CLI announces
# itself nowhere, so a new one waits for the next read: this is the longest wait.
_PROCESS_READ_SECONDS = 10.0


@dataclass(frozen=True)
class _ProcessTable:
    read_at: float  # time.monotonic()
    claimed: frozenset  # the processes the session records named at that read
    processes: list[_Process]  # only those a record names, and the terminal CLIs


_process_table: _ProcessTable | None = None


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:  # it runs, as another user
        pass
    return True


def _agent_processes(records: _Records) -> list[_Process]:
    """The processes that can be a session, from the last `ps` while it still
    holds. It is read again at once when a record names a process it did not
    name before, or when a known process ends. A status change is neither."""
    global _process_table
    now = time.monotonic()
    # As text, because a record can hold any JSON.
    claimed = frozenset((pid, str(record.get("procStart")), str(record.get("startedAt")))
                        for pid, (record, _) in records.items())
    table = _process_table
    if (table and now - table.read_at < _PROCESS_READ_SECONDS and claimed <= table.claimed
            and all(_alive(proc.pid) for proc in table.processes)):
        return [replace(proc, etime=_etime_later(proc.etime, now - table.read_at))
                for proc in table.processes]
    everything = _processes()
    processes = [proc for proc in everything if proc.pid in records or _terminal_tool(proc)]
    # An empty answer is a failed `ps`, so the next poll asks again.
    _process_table = _ProcessTable(now, claimed, processes) if everything else None
    return processes


def running_agents(trees: list[str | Path] | None = None) -> list[RunningAgent]:
    """Claude sessions from their per-pid records in every config tree, plus
    the other CLIs, both checked against one view of the process table. This runs
    every two seconds, so each process it starts counts."""
    records = _claude_records(config_trees() if trees is None else trees)
    processes = _agent_processes(records)
    agents = [*_claude_sessions(records, processes), *_terminal_agents(processes)]
    alive = {proc.pid for proc in processes}
    for pid in [p for p in _cwd_cache if p not in alive]:
        del _cwd_cache[pid]
    agents.sort(key=lambda a: (a.tool, a.pid))
    return agents
