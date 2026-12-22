"""The decisions that wait for an answer on the local decision page.

The page (http://127.0.0.1:4820) shows the open decision cards that agent
sessions send. `GET /api/queue` answers `{"cards": [...]}`, or
`{"problem": {"code": ...}}` with an error status when the Inbox behind the
page cannot give them. This module reads that queue and passes on the count and
the first few titles, so the card can say that decisions wait.

It never returns None. A page that does not answer is a fact the card shows,
with its fix, because a missing row would read as "nothing waits".

Card text comes from agents. Only plain, short text leaves this module: no
links, no ids, no markup.
"""

from __future__ import annotations

import http.client
import json
import os
import re
import socket
import urllib.error
import urllib.request

PAGE_URL = "http://127.0.0.1:4820"
QUEUE_URL = f"{PAGE_URL}/api/queue"

# The page itself waits up to about 40 s for the Inbox behind it (two reads of
# 10 s, each after a status call of up to 10 s), and then answers with the
# Inbox's own problem. Wait longer than that, so a slow Inbox reads as an Inbox
# problem and not as a page that hangs. This poll has its own thread.
QUEUE_TIMEOUT_SECONDS = 45.0
# A queue of open cards is small. A larger answer is not one.
MAX_ANSWER_BYTES = 1_000_000

OLDEST_LIMIT = 3
TITLE_CHARS = 80
TYPE_CHARS = 40

# This repo is public, so the command that starts the page on this Mac lives in
# a local file, never in the code: {"fix": "<words>", "fix_command": "<command>"}.
LOCAL_FIX_PATH = os.path.expanduser("~/.config/clubhouse/decision-page.json")
PAGE_DOWN_FIX = (
    "Start the decision page. To show its exact start command here, put it in "
    "~/.config/clubhouse/decision-page.json as fix_command."
)
INBOX_PROBLEM_FIX = "Open the decision page. It shows the fix."
BAD_ANSWER_FIX = (
    "The page and this card read different versions of the queue. Update the "
    "older one to the version of the other, then restart it."
)

_CODE = re.compile(r"[a-z][a-z_]{0,39}")
# Whitespace controls (tab, newline) are left for split() to fold into spaces.
_HIDDEN = re.compile(r"[\x00-\x08\x0e-\x1b\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]")

# No proxy: the page is on loopback, and a proxy from the environment would
# send the read somewhere else.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def collect_decisions(url: str = QUEUE_URL, timeout: float | None = None) -> dict:
    """The decisions block. Always a block: the page's state is the answer."""
    try:
        with _OPENER.open(url, timeout=timeout or QUEUE_TIMEOUT_SECONDS) as response:
            body = response.read(MAX_ANSWER_BYTES + 1)
    except urllib.error.HTTPError as error:
        return _problem_block(_read_error_body(error))
    except (TimeoutError, socket.timeout):
        return _page_down("not_answering")
    except urllib.error.URLError as error:
        if isinstance(error.reason, (TimeoutError, socket.timeout)):
            return _page_down("not_answering")
        return _page_down("not_running")
    except http.client.HTTPException:
        return _inbox_problem("bad_answer")
    except OSError:
        return _page_down("not_running")
    except Exception:  # the block must say what this poll saw, never keep an old count
        return _inbox_problem("bad_answer")
    if len(body) > MAX_ANSWER_BYTES:
        return _inbox_problem("bad_answer")
    return _cards_block(_parse(body))


def _read_error_body(error: urllib.error.HTTPError) -> object:
    try:
        return _parse(error.read(MAX_ANSWER_BYTES))
    except (OSError, http.client.HTTPException):
        return None


def _parse(body: bytes) -> object:
    try:
        return json.loads(body)
    except (ValueError, RecursionError):
        return None


def _cards_block(answer: object) -> dict:
    cards = answer.get("cards") if isinstance(answer, dict) else None
    if not isinstance(cards, list) or not all(isinstance(card, dict) for card in cards):
        return _inbox_problem("bad_answer")
    return {
        "count": len(cards),
        "oldest": [_summary(card) for card in cards[:OLDEST_LIMIT]],
        "state": "ok",
    }


def _problem_block(answer: object) -> dict:
    problem = answer.get("problem") if isinstance(answer, dict) else None
    code = problem.get("code") if isinstance(problem, dict) else None
    if not isinstance(code, str) or not _CODE.fullmatch(code):
        return _inbox_problem("bad_answer")
    return _inbox_problem(code)


def _summary(card: dict) -> dict:
    return {
        "title": _plain(card.get("title"), TITLE_CHARS) or "untitled decision",
        "type": _plain(card.get("type"), TYPE_CHARS),
    }


def _plain(text: object, limit: int) -> str | None:
    """One short line of plain text, or None when there is no text."""
    if not isinstance(text, str):
        return None
    line = " ".join(_HIDDEN.sub("", text).split())
    if len(line) > limit:
        line = line[: limit - 1].rstrip() + "…"
    return line or None


def _local_fix() -> dict:
    """This Mac's own start command for the page, from LOCAL_FIX_PATH, or the words alone."""
    try:
        with open(LOCAL_FIX_PATH, encoding="utf-8") as handle:
            saved = json.load(handle)
    except (OSError, ValueError):
        saved = None
    command = saved.get("fix_command") if isinstance(saved, dict) else None
    words = saved.get("fix") if isinstance(saved, dict) else None
    if not isinstance(command, str) or not command.strip():
        return {"fix": PAGE_DOWN_FIX}
    fix = words if isinstance(words, str) and words.strip() else "In a terminal, run:"
    return {"fix": fix, "fix_command": command.strip()}


def _page_down(code: str) -> dict:
    return {"count": 0, "oldest": [], "state": "page_down", "problem_code": code, **_local_fix()}


def _inbox_problem(code: str) -> dict:
    return {
        "count": 0,
        "oldest": [],
        "state": "inbox_problem",
        "problem_code": code,
        "fix": BAD_ANSWER_FIX if code == "bad_answer" else INBOX_PROBLEM_FIX,
    }
