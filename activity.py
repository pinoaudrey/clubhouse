"""Live activity for running agent sessions.

Reads the cheap on-disk signals each CLI exposes so the dashboard can show what
a session is doing *right now* — working vs idle, the current action, and a live
token count — without parsing whole transcripts.

Sources (all read-only, all degrade to a neutral status rather than raising):
  claude   <tree>/sessions/<pid>.json (per-process status: busy/idle/waiting,
           what a waiting session waits for, and when the status last moved),
           plus a bounded tail of the session's transcript for its title.
  codex    newest ~/.codex/sessions/**/rollout-*.jsonl — bounded tail only, the
           files reach hundreds of MB, so we seek to the end instead of scanning.
  opencode ~/.local/share/opencode/opencode.db (SQLite): newest session's tokens
           plus whether its latest assistant message is still generating.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from itertools import chain, islice
from pathlib import Path

from models import clean_title

# codex payload.type -> (is the session working?, human label)
_CODEX_WORKING = {
    "task_started": "starting…",
    "reasoning": "thinking…",
    "function_call": "running tool…",
    "custom_tool_call": "running tool…",
    "patch_apply_begin": "applying edit…",
}
_CODEX_DONE = {
    "task_complete": "",
    "agent_message": "",
    "patch_apply_end": "",
}


@dataclass
class LiveStatus:
    state: str = "unknown"  # "working" | "idle" | "waiting" | "unknown"
    label: str = ""  # human action, e.g. "running command"
    tokens: int = 0  # live token count for the session (0 if unknown)
    session_id: str = ""  # transcript this process is writing ("" if unknown)
    since: datetime | None = None  # when `state` last changed (None if unknown)


def _tail_text(path: str, n_bytes: int = 65536) -> str:
    """Return the last `n_bytes` of a (possibly huge) file, dropping a partial
    first line so JSON parsing stays clean."""
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as fh:
            if size > n_bytes:
                fh.seek(size - n_bytes)
                fh.readline()  # discard the partial line we landed in
            data = fh.read()
    except OSError:
        return ""
    return data.decode("utf-8", "replace")


# ---------------------------------------------------------------- claude


# Claude Code's per-pid status word -> the snapshot's state. "waiting" is the
# session blocked on the person (a permission prompt, a question).
_CLAUDE_STATES = {"busy": "working", "waiting": "waiting", "idle": "idle"}

# Bytes of transcript read from the end when looking for a title. Claude Code
# appends `ai-title` and `last-prompt` entries as the session goes, so the
# newest of each sits near the end; the files themselves reach megabytes.
_TITLE_TAIL_BYTES = 262144

# Bytes kept from just before the read offset, to tell a transcript that grew
# from one rewritten in place.
_TITLE_CHECK_BYTES = 256

# transcript path -> ((inode, size, mtime), offset after the last complete line,
# the bytes just before that offset, newest ai-title, newest last-prompt). An
# idle session's transcript is not opened again, and a busy one, which grows
# every 2s poll, has only its new bytes read.
_transcript_cache: dict[str, tuple[tuple[int, int, int], int, bytes, str, str]] = {}
_TRANSCRIPT_CACHE_MAX = 256


def _epoch_ms(value) -> datetime | None:
    if not isinstance(value, (int, float)) or isinstance(value, bool) or value <= 0:
        return None
    return datetime.fromtimestamp(value / 1000, tz=timezone.utc)


def claude_status(record: dict) -> LiveStatus:
    """LiveStatus for one Claude Code session, from its per-pid record
    (`<tree>/sessions/<pid>.json`). A waiting session's `waitingFor` (for
    example "input needed") becomes its action, since that is the one thing
    worth reading about a session that is blocked on you."""
    status = str(record.get("status") or "").lower()
    state = _CLAUDE_STATES.get(status, "unknown")
    waiting_for = record.get("waitingFor")
    sid = record.get("sessionId")
    return LiveStatus(
        state=state,
        label=waiting_for if state == "waiting" and isinstance(waiting_for, str) else "",
        session_id=sid if isinstance(sid, str) else "",
        since=_epoch_ms(record.get("statusUpdatedAt")),
    )


def claude_transcript_path(tree: str | Path, cwd: str, session_id: str) -> Path:
    """Where Claude Code keeps a session's transcript: one directory per working
    directory, named by the path with every non-alphanumeric character turned
    into a dash."""
    return Path(tree) / "projects" / re.sub(r"[^A-Za-z0-9]", "-", cwd) / f"{session_id}.jsonl"


def _transcript_titles(path: Path) -> tuple[str, str]:
    """(newest ai-title, newest last-prompt) in the transcript, either empty when
    none was seen. The first read covers the tail, later ones only what was
    appended; a file that was replaced or rewritten starts over."""
    key = str(path)
    cached = _transcript_cache.get(key)
    ai_title = last_prompt = ""
    start = 0
    try:
        st = path.stat()
        stamp = (st.st_ino, st.st_size, st.st_mtime_ns)
        if cached and cached[0] == stamp:
            return cached[3], cached[4]
        with open(key, "rb") as fh:
            if cached and cached[0][0] == st.st_ino and cached[0][1] < st.st_size:
                _, offset, check, *titles = cached
                fh.seek(offset - len(check))
                if check and fh.read(len(check)) == check:
                    start = offset
                    ai_title, last_prompt = titles
            skipped = st.st_size - start > _TITLE_TAIL_BYTES
            if skipped:
                start = st.st_size - _TITLE_TAIL_BYTES
            fh.seek(start)
            data = fh.read()
            # A last line still being written stays past the offset, so the next
            # read sees it whole.
            offset = start + data.rfind(b"\n") + 1
            fh.seek(max(0, offset - _TITLE_CHECK_BYTES))
            check = fh.read(min(offset, _TITLE_CHECK_BYTES))
    except OSError:
        return "", ""
    for line in data.split(b"\n")[skipped:]:  # after a skip, the first is partial
        if b'"ai-title"' not in line and b'"last-prompt"' not in line:
            continue
        try:
            obj = json.loads(line.decode("utf-8", "replace"))
        except ValueError:
            continue
        kind = obj.get("type")
        if kind == "ai-title" and isinstance(obj.get("aiTitle"), str) and obj["aiTitle"].strip():
            ai_title = obj["aiTitle"].strip()
        elif kind == "last-prompt" and isinstance(obj.get("lastPrompt"), str) and obj["lastPrompt"].strip():
            last_prompt = obj["lastPrompt"]
    if key not in _transcript_cache and len(_transcript_cache) >= _TRANSCRIPT_CACHE_MAX:
        _transcript_cache.clear()
    _transcript_cache[key] = (stamp, offset, check, ai_title, last_prompt)
    return ai_title, last_prompt


def claude_title(record: dict, tree: str | Path) -> str:
    """What to call a Claude Code session, best source first:

    1. The name the person gave it. The Desktop app names its sessions itself
       and records no `nameSource`, which is the name its sidebar shows, so that
       counts too. A CLI name Claude Code made up from the directory
       (`nameSource: "derived"`, e.g. "audreypino-5f") does not.
    2. The newest `ai-title` in the transcript.
    3. The newest prompt typed (`last-prompt`).
    4. The working directory's basename.
    """
    name = record.get("name")
    if isinstance(name, str) and name.strip() and record.get("nameSource") in ("user", None):
        return name.strip()
    cwd = record.get("cwd") if isinstance(record.get("cwd"), str) else ""
    sid = record.get("sessionId")
    if cwd and isinstance(sid, str) and sid:
        ai_title, last_prompt = _transcript_titles(claude_transcript_path(tree, cwd, sid))
        if ai_title:
            return ai_title
        if last_prompt:
            return clean_title(last_prompt)
    return Path(cwd).name if cwd else ""


# ---------------------------------------------------------------- codex


def codex_status_for_file(path: str | Path) -> LiveStatus:
    """LiveStatus (working/idle + tokens + last action) for one codex rollout,
    from a bounded tail of its end so it stays cheap on hundred-MB files. Used
    both for the newest-session dashboard signal and, per tab, by the in-tab
    codex title daemon."""
    tokens = 0
    last_activity = ""
    for line in _tail_text(str(path)).splitlines():
        if '"payload"' not in line:
            continue
        try:
            payload = json.loads(line).get("payload") or {}
        except ValueError:
            continue
        ptype = payload.get("type")
        if ptype in _CODEX_WORKING or ptype in _CODEX_DONE:
            last_activity = ptype
        info = payload.get("info") or {}
        usage = info.get("total_token_usage") or {}
        if isinstance(usage.get("total_tokens"), int):
            tokens = usage["total_tokens"]
    if last_activity in _CODEX_WORKING:
        return LiveStatus(state="working", label=_CODEX_WORKING[last_activity], tokens=tokens)
    return LiveStatus(state="idle" if last_activity else "unknown", tokens=tokens)


# Rollouts are never cleaned up, so a long-time user has thousands. The full tree
# is swept this often; polls in between look only where the newest is likely.
_CODEX_SWEEP_SECONDS = 30.0
_CODEX_HOT_FILES = 32
_CODEX_HOT_DAYS = 2


@dataclass
class _CodexScan:
    root: str
    pids: frozenset
    settles: float  # monotonic; every poll sweeps until then
    swept: float  # monotonic
    hot: list[tuple[int, str]]  # (mtime_ns, rollout), newest first


_codex_scan: _CodexScan | None = None


def _rollouts_in(folder: str, names: list[str]) -> list[str]:
    return [os.path.join(folder, name) for name in names
            if name.startswith("rollout-") and name.endswith(".jsonl")]


def _all_rollouts(root: str):
    for folder, subfolders, names in os.walk(root, followlinks=True):
        subfolders[:] = [name for name in subfolders if not name.startswith(".")]
        yield from _rollouts_in(folder, names)


def _listdir(folder: str) -> list[str]:
    try:
        return sorted(os.listdir(folder), reverse=True)
    except OSError:
        return []


def _day_folders(root: str):
    """The YYYY/MM/DD folders under `root`, newest first."""
    def dated(folder):
        return (os.path.join(folder, name) for name in _listdir(folder) if name.isdigit())
    return (day for year in dated(root) for month in dated(year) for day in dated(month))


def _newest_first(paths) -> list[tuple[int, str]]:
    """(mtime_ns, path) of the most recently written of `paths`, without any
    that have vanished."""
    found = []
    for path in set(paths):
        try:
            found.append((os.stat(path).st_mtime_ns, path))
        except OSError:
            continue
    return sorted(found, reverse=True)[:_CODEX_HOT_FILES]


def _codex_prompted_since(root: str, mtime_ns: int) -> bool:
    """Whether the person has just sent a prompt that no rollout up to `mtime_ns`
    holds. Codex appends each prompt typed in its TUI to history.jsonl, next to
    the sessions folder, and then writes the turn to the session's rollout."""
    try:
        prompted = os.stat(os.path.join(os.path.dirname(root), "history.jsonl")).st_mtime_ns
    except OSError:
        return False
    # Not every entry starts a turn, so stop expecting one after a while.
    return prompted > mtime_ns and abs(time.time() - prompted / 1e9) < _CODEX_SWEEP_SECONDS


def codex_activity(root: str | Path | None = None, pids=()) -> LiveStatus | None:
    """LiveStatus for the newest codex rollout (tokens + last action), or None.

    `pids` are the running codex processes. An old rollout that is written to
    again can go unnoticed for up to `_CODEX_SWEEP_SECONDS`, unless a process
    just started or a prompt was just typed: then every poll sweeps."""
    global _codex_scan
    base = str(root or Path.home() / ".codex" / "sessions")
    pids = frozenset(pids)
    now = time.monotonic()
    last = _codex_scan if _codex_scan and _codex_scan.root == base else None
    # `codex resume` writes to the old rollout some time after the process starts.
    settles = last.settles if last and pids <= last.pids else now + _CODEX_SWEEP_SECONDS
    hot: list[tuple[int, str]] = []
    if last and now >= settles and now - last.swept < _CODEX_SWEEP_SECONDS:
        days = list(islice(_day_folders(base), _CODEX_HOT_DAYS))
        if days:  # any other layout gives no hint where a new file goes, so sweep it
            # A rollout's name starts with its creation time, so the last names are the newest.
            recent = (_rollouts_in(day, _listdir(day))[:_CODEX_HOT_FILES] for day in days)
            hot = _newest_first(chain((path for _, path in last.hot), *recent))
            if hot and _codex_prompted_since(base, hot[0][0]):
                hot = []
    if hot:
        swept = last.swept
    else:
        swept = now
        hot = _newest_first(_all_rollouts(base))
    _codex_scan = _CodexScan(base, pids, settles, swept, hot)
    return codex_status_for_file(hot[0][1]) if hot else None


# ---------------------------------------------------------------- opencode


def opencode_activity(db_path: str | Path | None = None) -> LiveStatus | None:
    """LiveStatus for the newest active opencode session, or None."""
    path = str(db_path or Path.home() / ".local/share/opencode/opencode.db")
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=1.0)
    except sqlite3.Error:
        return None
    try:
        row = con.execute(
            "SELECT id, tokens_input, tokens_output, tokens_reasoning FROM session "
            "WHERE time_archived IS NULL ORDER BY time_updated DESC LIMIT 1"
        ).fetchone()
        if not row:
            return None
        sid, ti, to, tr = row
        tokens = (ti or 0) + (to or 0) + (tr or 0)
        state = "idle"
        msg = con.execute(
            "SELECT data FROM message WHERE session_id = ? ORDER BY time_created DESC LIMIT 1",
            (sid,),
        ).fetchone()
        if msg:
            try:
                data = json.loads(msg[0])
                if data.get("role") == "assistant" and not (data.get("time") or {}).get("completed"):
                    state = "working"
            except (ValueError, TypeError):
                pass
        return LiveStatus(state=state, tokens=tokens)
    except sqlite3.Error:
        return None
    finally:
        con.close()


# ---------------------------------------------------------------- join


def enrich(agents, codex_root=None, opencode_db=None):
    """Attach live status to running agents in place, and return them.

    Claude agents arrive with their status already attached, because the
    per-pid record they were discovered from is also their status source.
    codex/opencode expose a single global activity signal, applied to that
    tool's agents (typically just one).
    """
    codex = ...  # lazily fetched only if a codex agent is present
    opencode = ...
    for agent in agents:
        if agent.tool == "codex":
            if codex is ...:
                codex = codex_activity(
                    codex_root, pids=[a.pid for a in agents if a.tool == "codex"])
            status = codex
        elif agent.tool == "opencode":
            if opencode is ...:
                opencode = opencode_activity(opencode_db)
            status = opencode
        else:
            status = None
        if status:
            agent.state = status.state
            agent.label = status.label
            agent.tokens = status.tokens
            agent.session_id = status.session_id
    return agents
