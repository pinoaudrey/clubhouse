"""Tests for running-agent detection: the ps scan for the terminal CLIs and the
per-pid session records Claude Code writes."""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))


# ---------------------------------------------------------------- agents


@pytest.fixture(autouse=True)
def _no_real_lsof(monkeypatch: pytest.MonkeyPatch):
    import agents as agents_module

    monkeypatch.setattr(agents_module, "_cwd_cache", {})
    monkeypatch.setattr(agents_module, "_cwd_for_pid", lambda pid: "")


def test_parse_ps_detects_only_terminal_agents():
    from agents import _parse_ps, _terminal_agents

    ps_output = """\
 64028 ttys003   01:48:12 Fri Oct  2 16:17:44 2026 opencode
 59001 ttys005      12:03 Fri Oct  2 16:17:44 2026 /Users/josephtutera/.local/bin/claude --resume abc-123
 59002 ttys005      12:03 Fri Oct  2 16:17:44 2026 /bin/zsh -c codex --resume abc-123
  1046 ??      07-09:23:04 Fri Oct  2 16:17:44 2026 /Applications/Claude.app/Contents/Frameworks/Electron Framework.framework/Helpers/chrome_crashpad_handler --monitor-self
 30591 ??      07-03:02:18 Fri Oct  2 16:17:44 2026 node /Users/x/Repos/prototype-ehr/.claude/worktrees/foo/platform/node_modules/.bin/../tsx/dist/cli.mjs watch src/index.ts
 60200 ttys007      03:45 Fri Oct  2 16:17:44 2026 node /Users/josephtutera/.nvm/versions/node/v24.14.1/bin/codex
 61000 ttys008      01:10 Fri Oct  2 16:17:44 2026 nvim claude.md
"""
    agents = _terminal_agents(_parse_ps(ps_output))
    tools = sorted(a.tool for a in agents)
    # claude comes from its session records instead; shell wrapper, desktop app,
    # dev server, and editor are all excluded
    assert tools == ["codex", "opencode"]
    opencode = next(a for a in agents if a.tool == "opencode")
    assert opencode.pid == 64028
    assert opencode.tty == "ttys003"
    assert opencode.elapsed == "1h 48m"


def test_parse_ps_keeps_one_codex_agent_per_terminal():
    from agents import _parse_ps, _terminal_agents

    ps_output = """\
 60200 ttys007      03:45 Fri Oct  2 16:17:44 2026 node /Users/josephtutera/.nvm/versions/node/v24.14.1/bin/codex
 60201 ttys007      03:45 Fri Oct  2 16:17:44 2026 /Users/josephtutera/.nvm/versions/node/v24.14.1/lib/node_modules/@openai/codex/vendor/bin/codex
"""

    agents = _terminal_agents(_parse_ps(ps_output))

    assert [(agent.tool, agent.pid, agent.tty) for agent in agents] == [("codex", 60200, "ttys007")]


def test_elapsed_formatting():
    from agents import _elapsed

    assert _elapsed("12:03") == "12m"
    assert _elapsed("01:48:12") == "1h 48m"
    assert _elapsed("07-09:23:04") == "7d 9h"


# ---------------------------------------------------------------- claude records

# What Claude Code writes for a live session, trimmed to the fields read here.
_PROC_START = "Fri Oct  2 16:17:44 2026"


def _record(pid: int, **kw) -> dict:
    record = {
        "pid": pid,
        "sessionId": f"sess-{pid}",
        "cwd": "/Users/you/Repos/web-app",
        "startedAt": 1790957865918,
        "procStart": _PROC_START,
        "entrypoint": "cli",
        "status": "idle",
        "statusUpdatedAt": 1790963152570,
    }
    record.update(kw)
    return record


def _write_records(tree: Path, *records: dict) -> None:
    (tree / "sessions").mkdir(parents=True, exist_ok=True)
    for record in records:
        (tree / "sessions" / f"{record['pid']}.json").write_text(json.dumps(record))
    # the encryption key Claude Code keeps beside each record is not a record
    (tree / "sessions" / "1.abcdef.key").write_text("secret")


class _Result:
    def __init__(self, stdout: str):
        self.stdout = stdout


def _fake_ps(monkeypatch: pytest.MonkeyPatch, rows: dict[int, tuple[str, str, str]], command: str = "claude"):
    """Answer the process scan with `rows` (pid -> tty, etime, lstart); any pid not
    listed is dead. Records the env of each scan."""
    import agents as agents_module

    calls = []

    def fake_run(cmd, **kwargs):
        assert cmd[0] == "ps"
        calls.append(kwargs.get("env") or {})
        return _Result("".join(
            f"{pid} {tty} {etime} {lstart} {command}\n" for pid, (tty, etime, lstart) in rows.items()
        ))

    monkeypatch.setattr(agents_module.subprocess, "run", fake_run)
    return calls


def test_claude_sessions_keep_desktop_and_drop_headless(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from agents import running_agents

    tree = tmp_path / ".claude"
    _write_records(
        tree,
        _record(100, entrypoint="cli", status="waiting", waitingFor="input needed"),
        _record(200, entrypoint="claude-desktop", status="busy", hostSessionId="local_e945"),
        _record(300, entrypoint="sdk-cli", status="busy"),  # headless, never waits on you
    )
    calls = _fake_ps(monkeypatch, {
        100: ("ttys012", "12:03", _PROC_START),
        200: ("??", "01:48:12", _PROC_START),
        300: ("??", "05:00", _PROC_START),
    })

    agents = {a.pid: a for a in running_agents([tree])}
    assert sorted(agents) == [100, 200]
    cli, desktop = agents[100], agents[200]
    assert (cli.surface, cli.tty, cli.state, cli.label) == ("terminal", "ttys012", "waiting", "input needed")
    assert (desktop.surface, desktop.tty, desktop.state) == ("desktop", "", "working")
    assert desktop.host_session_id == "local_e945" and cli.host_session_id == ""
    assert cli.session_id == "sess-100" and cli.cwd == "/Users/you/Repos/web-app"
    assert cli.elapsed == "12m"
    assert cli.state_since == datetime.fromtimestamp(1790963152.570, tz=timezone.utc)
    # procStart is written in UTC, so the comparison must read lstart in UTC too
    assert [env.get("TZ") for env in calls] == ["UTC"]


def test_claude_sessions_drop_dead_and_reused_pids(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from agents import running_agents

    tree = tmp_path / ".claude"
    _write_records(
        tree,
        _record(100),  # the process is gone; the record was left behind
        _record(200),  # pid alive, but it is some newer process reusing it
        _record(300),  # the real thing
    )
    _fake_ps(monkeypatch, {
        200: ("ttys002", "00:30", "Fri Oct  2 18:00:00 2026"),
        300: ("ttys003", "00:30", "Fri Oct 2 16:17:44 2026"),  # spacing differs, same time
    })
    assert [a.pid for a in running_agents([tree])] == [300]


def test_claude_sessions_without_proc_start_check_the_start_time(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from agents import running_agents

    tree = tmp_path / ".claude"
    started_ms = int(datetime(2026, 10, 2, 16, 17, 45, tzinfo=timezone.utc).timestamp() * 1000)
    old = _record(100, startedAt=started_ms)
    reused = _record(200, startedAt=started_ms)
    del old["procStart"], reused["procStart"]
    _write_records(tree, old, reused)
    _fake_ps(monkeypatch, {
        100: ("ttys001", "00:30", "Fri Oct  2 16:17:44 2026"),  # started before the session did
        200: ("ttys002", "00:30", "Fri Oct  2 19:00:00 2026"),  # started after it: a reused pid
    })
    assert [a.pid for a in running_agents([tree])] == [100]


def test_claude_sessions_read_every_config_tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from agents import running_agents

    _write_records(tmp_path / ".claude", _record(100))
    _write_records(tmp_path / "cswap-profile", _record(200, entrypoint="claude-desktop"))
    _fake_ps(monkeypatch, {
        100: ("ttys001", "00:30", _PROC_START),
        200: ("??", "00:30", _PROC_START),
    })
    found = running_agents([tmp_path / ".claude", tmp_path / "cswap-profile"])
    assert sorted(a.pid for a in found) == [100, 200]


def test_running_agents_joins_claude_records_and_the_ps_scan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import agents as agents_module

    tree = tmp_path / ".claude"
    _write_records(tree, _record(56817, sessionId="sess-4b5d", name="Fix the login", nameSource="user"))
    # the terminal claude shows up in ps too; its record is what counts
    ps = _Result(f"56817 ttys003 05:00 {_PROC_START} claude\n60200 ttys007 03:45 {_PROC_START} codex\n")
    monkeypatch.setattr(agents_module.subprocess, "run", lambda cmd, **kwargs: ps)
    monkeypatch.setattr(agents_module, "_cwd_for_pid", lambda pid: "/Users/you/Repos/api")

    agents = agents_module.running_agents([tree])
    assert [(a.tool, a.pid) for a in agents] == [("claude", 56817), ("codex", 60200)]
    assert agents[0].session_id == "sess-4b5d" and agents[0].title == "Fix the login"
    assert agents[1].cwd == "/Users/you/Repos/api" and agents[1].surface == "terminal"


def test_a_directory_read_while_a_process_starts_is_not_kept(monkeypatch: pytest.MonkeyPatch):
    import agents as agents_module

    cwds = iter(["/Users/you", "/Users/you/Repos/api"])
    monkeypatch.setattr(agents_module, "_cwd_for_pid", lambda pid: next(cwds))
    seen = [agents_module._cwd_for(agents_module._Process(7, "ttys001", etime, _PROC_START, "opencode"))
            for etime in ("00:01", "00:12", "00:14")]
    assert seen == ["/Users/you", "/Users/you/Repos/api", "/Users/you/Repos/api"]


def test_a_process_is_asked_for_its_directory_once_a_minute(monkeypatch: pytest.MonkeyPatch):
    import agents as agents_module

    asked: list[int] = []
    clock = [1000.0]
    monkeypatch.setattr(agents_module, "_cwd_for_pid", lambda pid: (asked.append(pid), "/Users/you/api")[1])
    monkeypatch.setattr(agents_module.time, "monotonic", lambda: clock[0])

    _fake_ps(monkeypatch, {60200: ("ttys007", "03:45", _PROC_START)}, command="codex")
    for _ in range(3):
        [agent] = agents_module.running_agents([])
        assert agent.cwd == "/Users/you/api"
    assert asked == [60200]

    clock[0] += agents_module._CWD_TTL_SECONDS
    agents_module.running_agents([])
    assert asked == [60200, 60200]

    # a reused pid is a new process, whatever the cache says
    _fake_ps(monkeypatch, {60200: ("ttys007", "00:01", "Fri Oct  2 18:00:00 2026")}, command="codex")
    agents_module.running_agents([])
    assert asked == [60200, 60200, 60200]

    _fake_ps(monkeypatch, {})
    agents_module.running_agents([])
    assert agents_module._cwd_cache == {}


def test_a_failed_directory_read_is_tried_again(monkeypatch: pytest.MonkeyPatch):
    import agents as agents_module

    answers = ["", "/Users/you/api"]
    monkeypatch.setattr(agents_module, "_cwd_for_pid", lambda pid: answers.pop(0))
    _fake_ps(monkeypatch, {60200: ("ttys007", "03:45", _PROC_START)}, command="codex")
    assert [agents_module.running_agents([])[0].cwd for _ in range(2)] == ["", "/Users/you/api"]


# ---------------------------------------------------------------- when ps is read

_POLL = 2.0  # serve.ACTIVITY_POLL_SECONDS


class _Machine:
    """A process table, a clock, and the count of `ps` reads."""

    def __init__(self):
        self.now = 1000.0
        self.reads = 0
        self.broken = False
        self.rows: dict[int, tuple[str, float, str, str]] = {}

    def start(self, pid, command="claude", tty="ttys001", lstart=_PROC_START, age=600):
        self.rows[pid] = (tty, self.now - age, lstart, command)

    def ps(self, cmd, **kwargs):
        from agents import _etime_later

        assert cmd[0] == "ps"
        self.reads += 1
        if self.broken:
            raise OSError("too many open files")
        return _Result("".join(
            f"{pid} {tty} {_etime_later('00:00', self.now - began)} {lstart} {command}\n"
            for pid, (tty, began, lstart, command) in sorted(self.rows.items())
        ) + f"1 ?? 99-00:00:00 {_PROC_START} /sbin/launchd\n")

    def poll(self, *trees, after=_POLL):
        from agents import running_agents

        self.now += after
        return running_agents(list(trees))


@pytest.fixture
def machine(monkeypatch: pytest.MonkeyPatch) -> _Machine:
    import agents as agents_module

    m = _Machine()
    monkeypatch.setattr(agents_module.subprocess, "run", m.ps)
    monkeypatch.setattr(agents_module.time, "monotonic", lambda: m.now)
    monkeypatch.setattr(agents_module, "_alive", lambda pid: pid in m.rows)
    return m


def _pids(agents) -> list[int]:
    return [a.pid for a in agents]


def _gap() -> float:
    from agents import _PROCESS_READ_SECONDS

    return _PROCESS_READ_SECONDS


def test_quiet_polls_share_one_ps(tmp_path: Path, machine: _Machine):
    _write_records(tmp_path, _record(100))
    machine.start(100)
    for _ in range(int(_gap() / _POLL)):
        # the status moves all the time and says nothing about the process
        _write_records(tmp_path, _record(100, status="busy", statusUpdatedAt=int(machine.now)))
        [agent] = machine.poll(tmp_path)
        assert agent.state == "working"
    assert machine.reads == 1
    machine.poll(tmp_path)
    assert machine.reads == 2


def test_no_sessions_still_share_one_ps(machine: _Machine):
    for _ in range(int(_gap() / _POLL)):
        assert machine.poll() == []
    assert machine.reads == 1


def test_a_new_record_shows_on_the_next_poll(tmp_path: Path, machine: _Machine):
    _write_records(tmp_path, _record(100))
    machine.start(100)
    machine.poll(tmp_path)
    machine.start(200, age=0)
    _write_records(tmp_path, _record(200))
    assert _pids(machine.poll(tmp_path)) == [100, 200]


def test_a_record_that_now_names_another_process_is_checked_at_once(tmp_path: Path, machine: _Machine):
    _write_records(tmp_path, _record(100))
    machine.start(100)
    machine.poll(tmp_path)
    later = "Fri Oct  2 18:00:00 2026"
    machine.start(100, lstart=later, age=0)
    _write_records(tmp_path, _record(100, procStart=later, sessionId="sess-new"))
    [agent] = machine.poll(tmp_path)
    assert (agent.session_id, agent.elapsed) == ("sess-new", "1m")


def test_a_session_whose_record_is_gone_leaves_on_the_next_poll(tmp_path: Path, machine: _Machine):
    _write_records(tmp_path, _record(100), _record(200))
    machine.start(100)
    machine.start(200)
    machine.poll(tmp_path)
    (tmp_path / "sessions" / "100.json").unlink()
    assert _pids(machine.poll(tmp_path)) == [200]
    assert machine.reads == 1


@pytest.mark.parametrize("command", ["claude", "codex", "opencode"])
def test_a_process_that_ends_leaves_on_the_next_poll(tmp_path: Path, machine: _Machine, command: str):
    if command == "claude":
        _write_records(tmp_path, _record(100))
    machine.start(100, command)
    assert _pids(machine.poll(tmp_path)) == [100]
    del machine.rows[100]  # a crash: the record, if there is one, stays behind
    assert machine.poll(tmp_path) == []


def test_a_record_left_behind_does_not_cause_a_ps_on_each_poll(tmp_path: Path, machine: _Machine):
    _write_records(tmp_path, _record(100))
    machine.start(200, "codex")
    assert [_pids(machine.poll(tmp_path)) for _ in range(3)] == [[200]] * 3
    assert machine.reads == 1


def test_a_reused_pid_shows_the_old_session_no_longer_than_the_gap(tmp_path: Path, machine: _Machine):
    _write_records(tmp_path, _record(100))
    machine.start(100)
    machine.poll(tmp_path)
    machine.start(100, "vim", lstart="Fri Oct  2 18:00:00 2026", age=0)
    assert machine.poll(tmp_path, after=_gap()) == []


@pytest.mark.parametrize("command", ["codex", "opencode", "gemini"])
def test_a_new_terminal_cli_shows_at_the_gap(tmp_path: Path, machine: _Machine, command: str):
    _write_records(tmp_path, _record(100))
    machine.start(100)
    machine.poll(tmp_path)
    machine.start(200, command, tty="ttys002", age=0)
    assert _pids(machine.poll(tmp_path, after=_gap() - 0.5)) == [100]
    assert sorted(_pids(machine.poll(tmp_path, after=0.5))) == [100, 200]


def test_a_failed_ps_is_asked_again_on_the_next_poll(tmp_path: Path, machine: _Machine):
    _write_records(tmp_path, _record(100))
    machine.start(100)
    machine.poll(tmp_path)
    machine.broken = True
    assert machine.poll(tmp_path, after=_gap()) == []
    machine.broken = False
    assert _pids(machine.poll(tmp_path)) == [100]


def test_the_uptime_moves_on_between_reads(tmp_path: Path, machine: _Machine):
    _write_records(tmp_path, _record(100))
    machine.start(100, age=59 * 60 + 53)
    assert [a.elapsed for _ in range(4) for a in machine.poll(tmp_path)] == ["59m", "59m", "59m", "1h 0m"]
    assert machine.reads == 1


def test_another_home_is_read_at_once(tmp_path: Path, machine: _Machine, monkeypatch: pytest.MonkeyPatch):
    from agents import running_agents

    for home, pid in (("one", 100), ("two", 200)):
        _write_records(tmp_path / home / ".claude", _record(pid))
        machine.start(pid)
    seen = []
    for home in ("one", "two"):
        monkeypatch.setenv("HOME", str(tmp_path / home))
        seen.append(_pids(running_agents()))
    assert seen == [[100], [200]]


def test_etime_later_reads_like_ps():
    from agents import _etime_later

    assert _etime_later("00:01", 0.9) == "00:01"
    assert _etime_later("59:58", 4) == "01:00:02"
    assert _etime_later("23:59:58", 4) == "01-00:00:02"
    assert _etime_later("07-09:23:04", 60) == "07-09:24:04"


def test_alive_asks_about_real_processes(monkeypatch: pytest.MonkeyPatch):
    import os
    import subprocess

    monkeypatch.undo()
    from agents import _alive

    child = subprocess.Popen([sys.executable, "-c", ""])
    child.wait()
    assert _alive(os.getpid()) and not _alive(child.pid)
