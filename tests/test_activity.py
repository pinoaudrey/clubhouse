"""Tests for live agent activity: the per-tool status readers and enrich()."""

from __future__ import annotations

import io
import json
import os
import shutil
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from helpers import _write_jsonl

from activity import codex_status_for_file


# ---------------------------------------------------------------- live activity


def test_claude_status_maps_each_status_word():
    from activity import claude_status

    assert claude_status({"status": "busy"}).state == "working"
    assert claude_status({"status": "idle"}).state == "idle"
    assert claude_status({}).state == "unknown"

    waiting = claude_status({
        "sessionId": "S1", "status": "waiting", "waitingFor": "input needed",
        "statusUpdatedAt": 1790963152570,
    })
    assert waiting.state == "waiting"
    assert waiting.label == "input needed"  # what it waits for is the action
    assert waiting.session_id == "S1"
    assert waiting.since == datetime.fromtimestamp(1790963152.570, tz=timezone.utc)

    # a stale waitingFor on a session that has moved on is not its action
    assert claude_status({"status": "busy", "waitingFor": "input needed"}).label == ""


def _transcript(tree: Path, cwd: str, sid: str, lines: list[dict]) -> Path:
    from activity import claude_transcript_path

    path = claude_transcript_path(tree, cwd, sid)
    _write_jsonl(path, lines)
    return path


def _title_line(title: str) -> str:
    return json.dumps({"type": "ai-title", "aiTitle": title}, ensure_ascii=False) + "\n"


def _append(path: Path, text: str | bytes) -> None:
    with path.open("ab") as fh:
        fh.write(text if isinstance(text, bytes) else text.encode())


def _count_bytes_read(monkeypatch) -> list[int]:
    """The size of every read activity.py makes from here on."""
    import activity

    sizes: list[int] = []

    class Counting(io.FileIO):
        def read(self, size=-1):
            data = super().read(size)
            sizes.append(len(data))
            return data

    monkeypatch.setattr(activity, "open", lambda path, mode: Counting(path, mode), raising=False)
    return sizes


def test_claude_transcript_path_matches_claude_code_layout(tmp_path: Path):
    from activity import claude_transcript_path

    path = claude_transcript_path(tmp_path, "/Users/you/.agents/web.app", "S1")
    assert path == tmp_path / "projects" / "-Users-you--agents-web-app" / "S1.jsonl"


def test_claude_title_fallback_order(tmp_path: Path):
    from activity import claude_title

    cwd = "/Users/you/Repos/web-app"
    base = {"sessionId": "S1", "cwd": cwd}
    _transcript(tmp_path, cwd, "S1", [
        {"type": "ai-title", "aiTitle": "Old title", "sessionId": "S1"},
        {"type": "user", "message": {"role": "user", "content": "hello"}},
        {"type": "ai-title", "aiTitle": "Fix the login redirect", "sessionId": "S1"},
        {"type": "last-prompt", "lastPrompt": "now add a test", "sessionId": "S1"},
    ])

    # 1. a name the person gave wins outright
    assert claude_title({**base, "name": "Auth work", "nameSource": "user"}, tmp_path) == "Auth work"
    # the Desktop app names sessions itself and records no source: still a name
    assert claude_title({**base, "name": "Intake handoff"}, tmp_path) == "Intake handoff"
    # 2. a name made up from the directory loses to the newest ai-title
    assert claude_title({**base, "name": "you-5f", "nameSource": "derived"}, tmp_path) == "Fix the login redirect"

    # 3. no ai-title: the newest prompt typed
    _transcript(tmp_path, cwd, "S2", [
        {"type": "last-prompt", "lastPrompt": "first ask", "sessionId": "S2"},
        {"type": "last-prompt", "lastPrompt": "can you check the build", "sessionId": "S2"},
    ])
    assert claude_title({"sessionId": "S2", "cwd": cwd}, tmp_path) == "Check the build"

    # 4. nothing in the transcript (or no transcript at all): the directory
    assert claude_title({"sessionId": "S3", "cwd": cwd}, tmp_path) == "web-app"
    assert claude_title({}, tmp_path) == ""


def test_claude_title_reads_only_the_tail_then_only_what_was_appended(tmp_path: Path, monkeypatch):
    import activity

    cwd = "/tmp/proj"
    path = _transcript(tmp_path, cwd, "S1", [
        {"type": "ai-title", "aiTitle": "Buried far back", "sessionId": "S1"},
        *[{"type": "assistant", "message": {"content": "x" * 1000}} for _ in range(400)],
        {"type": "ai-title", "aiTitle": "Recent title", "sessionId": "S1"},
    ])
    record = {"sessionId": "S1", "cwd": cwd}
    assert activity.claude_title(record, tmp_path) == "Recent title"

    read = _count_bytes_read(monkeypatch)
    assert activity.claude_title(record, tmp_path) == "Recent title"
    assert read == []  # unchanged file, answered from the cache

    _append(path, _title_line("Newest title"))
    assert activity.claude_title(record, tmp_path) == "Newest title"
    assert 0 < sum(read) < 2048  # not the 256 KB tail


def test_claude_title_survives_long_output_after_it(tmp_path: Path):
    from activity import _TITLE_TAIL_BYTES, _transcript_titles

    path = tmp_path / "t.jsonl"
    _append(path, _title_line("Real title"))
    assert _transcript_titles(path)[0] == "Real title"

    # one line longer than the tail, seen half-written and then whole
    _append(path, '{"type": "user", "content": "' + "x" * (_TITLE_TAIL_BYTES + 1000))
    assert _transcript_titles(path)[0] == "Real title"
    _append(path, "x" * 5000 + '"}\n')
    assert _transcript_titles(path)[0] == "Real title"
    _append(path, _title_line("Next title"))
    assert _transcript_titles(path)[0] == "Next title"


def test_claude_title_rereads_a_half_written_line(tmp_path: Path):
    from activity import _transcript_titles

    path = tmp_path / "t.jsonl"
    _append(path, _title_line("Old title"))
    line = _title_line("Café title").encode()
    cut = line.index("é".encode()) + 1  # in the middle of a character
    _append(path, line[:cut])
    assert _transcript_titles(path)[0] == "Old title"
    _append(path, line[cut:])
    assert _transcript_titles(path)[0] == "Café title"


def test_claude_title_starts_over_when_the_transcript_is_not_the_same(tmp_path: Path):
    from activity import _transcript_titles

    path = tmp_path / "t.jsonl"
    prompt = json.dumps({"type": "last-prompt", "lastPrompt": "do it"}) + "\n"
    old = _title_line("Old title") + '{"type": "user"}\n' * 50

    def seen_after(change) -> tuple[str, str]:
        path.write_text(old)
        assert _transcript_titles(path) == ("Old title", "")
        change()
        return _transcript_titles(path)

    # shorter
    assert seen_after(lambda: path.write_text(prompt)) == ("", "do it")

    # edited in place, with the size and the last bytes as they were
    assert seen_after(lambda: (path.write_text(old.replace("Old", "New")),
                               os.utime(path, (1, 1)))) == ("New title", "")

    # another file moved into place, longer and with the same bytes at the offset
    other = tmp_path / "new.jsonl"
    other.write_text(" " * (len(_title_line("Old title")) - 1) + "\n"
                     + '{"type": "user"}\n' * 50 + prompt)
    assert seen_after(lambda: os.replace(other, path)) == ("", "do it")

    # rewritten in place, and longer than before
    assert seen_after(lambda: path.write_text(prompt * 100)) == ("", "do it")


def test_codex_activity_working_then_idle(tmp_path: Path):
    from activity import codex_activity

    day = tmp_path / "codex" / "sessions" / "2026" / "07" / "20"
    day.mkdir(parents=True)
    _write_jsonl(day / "rollout-a.jsonl", [
        {"timestamp": "t", "type": "session_meta", "payload": {"session_id": "c1"}},
        {"timestamp": "t", "type": "event_msg",
         "payload": {"type": "token_count", "info": {"total_token_usage": {"total_tokens": 1234}}}},
        {"timestamp": "t", "type": "response_item", "payload": {"type": "function_call"}},
    ])
    st = codex_activity(tmp_path / "codex" / "sessions")
    assert st.state == "working" and st.tokens == 1234 and "tool" in st.label

    # a newer rollout that has finished its turn
    _write_jsonl(day / "rollout-b.jsonl", [
        {"timestamp": "t", "type": "event_msg",
         "payload": {"type": "token_count", "info": {"total_token_usage": {"total_tokens": 40}}}},
        {"timestamp": "t", "type": "event_msg", "payload": {"type": "task_complete"}},
    ])
    st2 = codex_activity(tmp_path / "codex" / "sessions")
    assert st2.state == "idle" and st2.tokens == 40


def test_codex_activity_none_when_empty(tmp_path: Path):
    from activity import codex_activity
    assert codex_activity(tmp_path / "nope") is None


def _rollout(root: Path, day: str, name: str, tokens: int, mtime: float) -> Path:
    path = root / day / f"rollout-{name}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_jsonl(path, [
        {"type": "event_msg",
         "payload": {"type": "token_count", "info": {"total_token_usage": {"total_tokens": tokens}}}},
    ])
    os.utime(path, (mtime, mtime))
    return path


@pytest.fixture
def codex_poll(tmp_path: Path, monkeypatch):
    """poll(at, pids) -> tokens of the rollout codex_activity picks at that
    second, over 100 rollouts, ten a day, numbered oldest to newest. Pid 1 has
    been running for a while and the last sweep was at second 0."""
    import activity

    root = tmp_path / "sessions"
    for i in range(100):
        _rollout(root, f"2026/07/{1 + i // 10:02d}", f"{i:03d}", i, 1000 + i)
    clock = [0.0]
    monkeypatch.setattr(activity, "_codex_scan", None)
    monkeypatch.setattr(activity.time, "monotonic", lambda: clock[0])

    def poll(at: float, pids=(1,), root=root):
        clock[0] = at
        status = activity.codex_activity(root, pids)
        return status and status.tokens

    poll.root = root
    assert poll(-30) == 99
    assert poll(0) == 99
    return poll


@pytest.mark.parametrize("day", ["2026/07/10", "2026/07/11", "2026/08/01", "2027/01/01"])
def test_codex_activity_finds_a_new_rollout_between_sweeps(codex_poll, day):
    _rollout(codex_poll.root, day, "new", 500, 2000)
    assert codex_poll(2) == 500


def test_codex_activity_finds_a_resumed_old_rollout_at_the_next_sweep(codex_poll):
    _rollout(codex_poll.root, "2026/07/01", "000", 500, 2000)
    assert codex_poll(2) == 99  # the documented gap
    assert codex_poll(29, pids=()) == 99  # a process that ends writes nothing new
    assert codex_poll(30) == 500
    _rollout(codex_poll.root, "2026/07/01", "000", 501, 2001)
    assert codex_poll(32, pids=(1,)) == 501  # followed at once from then on


@pytest.mark.parametrize("written_after", [0, 2, 10, 28])
def test_codex_activity_finds_a_rollout_resumed_after_its_process_started(codex_poll, written_after):
    started = 4
    assert codex_poll(started, pids=(1, 2)) == 99
    for at in range(started + 2, started + written_after, 2):
        assert codex_poll(at, pids=(1, 2)) == 99
    _rollout(codex_poll.root, "2026/07/01", "000", 500, 2000)
    assert codex_poll(started + written_after + 1, pids=(1, 2)) == 500


def test_codex_activity_finds_a_rollout_resumed_inside_a_running_session(codex_poll):
    history = codex_poll.root.parent / "history.jsonl"
    history.write_text("{}\n")
    assert codex_poll(2) == 99  # prompt typed, its turn not written yet
    assert codex_poll(4) == 99
    _rollout(codex_poll.root, "2026/07/01", "000", 500, time.time() + 1)
    assert codex_poll(6) == 500


def test_codex_activity_does_not_keep_sweeping_for_a_prompt(codex_poll, monkeypatch):
    import activity

    sweeps = []
    real_sweep = activity._all_rollouts
    monkeypatch.setattr(activity, "_all_rollouts", lambda root: sweeps.append(root) or real_sweep(root))
    history = codex_poll.root.parent / "history.jsonl"
    history.write_text("{}\n")

    os.utime(history, (time.time() - 60, time.time() - 60))  # an old one with no turn
    codex_poll(2)
    assert not sweeps
    os.utime(history)
    codex_poll(4)
    assert len(sweeps) == 1
    _rollout(codex_poll.root, "2026/07/10", "099", 99, time.time() + 1)  # its turn has begun
    codex_poll(6)
    assert len(sweeps) == 1


def test_enrich_sweeps_when_a_codex_process_starts(codex_poll):
    from activity import enrich
    from agents import RunningAgent

    def tokens(*pids):
        agents = [RunningAgent(tool="codex", pid=p, tty="t", elapsed="1m", cwd="/tmp") for p in pids]
        return enrich(agents, codex_root=codex_poll.root)[0].tokens

    _rollout(codex_poll.root, "2026/07/01", "000", 500, 2000)
    assert tokens(1) == 99
    assert tokens(2) == 500


def test_codex_activity_survives_deletions(codex_poll):
    (codex_poll.root / "2026/07/10/rollout-099.jsonl").unlink()
    assert codex_poll(2) == 98
    for day in range(4, 11):  # every rollout it was following
        shutil.rmtree(codex_poll.root / f"2026/07/{day:02d}")
    assert codex_poll(4) == 29
    shutil.rmtree(codex_poll.root)
    assert codex_poll(6) is None
    _rollout(codex_poll.root, "2026/07/01", "back", 7, 1000)
    assert codex_poll(8) == 7


def test_codex_activity_skips_a_rollout_that_vanishes_during_the_sweep(codex_poll):
    # a dangling link is listed but cannot be statted, like a file deleted in between
    (codex_poll.root / "2026/07/10/rollout-gone.jsonl").symlink_to("nowhere")
    assert codex_poll(2) == 99
    assert codex_poll(30) == 99


def test_codex_activity_keeps_roots_and_other_layouts_right(codex_poll, tmp_path: Path):
    other = tmp_path / "other"
    _rollout(other, ".", "a", 1, 10)
    assert codex_poll(2, root=other) == 1
    assert codex_poll(32, root=other) == 1
    _rollout(other, "by-project/web", "b", 2, 20)
    assert codex_poll(34, root=other) == 2  # no day folders: every poll sweeps
    assert codex_poll(36) == 99


def test_codex_activity_does_not_stat_every_rollout_between_sweeps(codex_poll, monkeypatch):
    import activity

    statted = []
    real_stat = os.stat
    monkeypatch.setattr(activity.os, "stat", lambda p, *a, **k: statted.append(str(p)) or real_stat(p, *a, **k))

    def rollouts_statted():
        return sum("rollout-" in p for p in statted)

    codex_poll(2)
    # the 32 it follows, which include the two newest days, and the one it reads
    assert rollouts_statted() <= 33
    statted.clear()
    codex_poll(30)
    assert rollouts_statted() >= 100


def test_opencode_activity_generating(tmp_path: Path):
    from activity import opencode_activity

    db = tmp_path / "oc.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE session (id TEXT, tokens_input INT, tokens_output INT, "
                "tokens_reasoning INT, time_updated INT, time_archived INT)")
    con.execute("CREATE TABLE message (id TEXT, session_id TEXT, time_created INT, data TEXT)")
    con.execute("INSERT INTO session VALUES ('s1', 100, 50, 10, 2000, NULL)")
    con.execute("INSERT INTO message VALUES ('m1', 's1', 1000, ?)",
                (json.dumps({"role": "assistant", "time": {"created": 1, "completed": None}}),))
    con.commit()
    con.close()

    st = opencode_activity(db)
    assert st.tokens == 160 and st.state == "working"


def test_enrich_leaves_claude_alone_and_fills_codex(tmp_path: Path):
    from activity import enrich
    from agents import RunningAgent

    day = tmp_path / "codex" / "2026" / "07" / "20"
    _write_jsonl(day / "rollout-a.jsonl", [
        {"type": "response_item", "payload": {"type": "function_call"}},
    ])
    agents = [
        RunningAgent(tool="claude", pid=1, tty="t1", elapsed="5m", cwd="/tmp",
                     state="waiting", label="input needed"),
        RunningAgent(tool="codex", pid=2, tty="t2", elapsed="9m", cwd="/tmp"),
    ]
    enrich(agents, codex_root=tmp_path / "codex", opencode_db=tmp_path / "no.db")
    # claude's status came with its session record and is not overwritten
    assert agents[0].state == "waiting" and agents[0].label == "input needed"
    assert agents[1].state == "working"


def test_codex_status_for_file_reports_working_then_idle(tmp_path: Path):
    working = tmp_path / "working.jsonl"
    _write_jsonl(working, [
        {"type": "session_meta", "payload": {"session_id": "w", "cwd": "/tmp/cx", "thread_source": "user"}},
        {"type": "response_item", "payload": {"type": "function_call", "name": "shell"}},
    ])
    assert codex_status_for_file(working).state == "working"

    idle = tmp_path / "idle.jsonl"
    _write_jsonl(idle, [
        {"type": "session_meta", "payload": {"session_id": "i", "cwd": "/tmp/cx", "thread_source": "user"}},
        {"type": "response_item", "payload": {"type": "function_call", "name": "shell"}},
        {"type": "event_msg", "payload": {"type": "task_complete"}},
    ])
    assert codex_status_for_file(idle).state == "idle"


