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

import json
import re
import socket
import urllib.error
import urllib.request

PAGE_URL = "http://127.0.0.1:4820"
QUEUE_URL = f"{PAGE_URL}/api/queue"

# The page answers from a local process. A slow answer means it hangs, and the
# poll must not wait on it.
QUEUE_TIMEOUT_SECONDS = 3.0

OLDEST_LIMIT = 3
TITLE_CHARS = 80
TYPE_CHARS = 40
SESSION_CHARS = 60

# The one place that says how to bring the page back. Replace these when a
# launchd agent keeps the page running. This repo is public, so the page's
# folder is named in words, not as a path.
PAGE_DOWN_FIX = "In a terminal, in the page's folder, run:"
PAGE_DOWN_FIX_COMMAND = "corepack pnpm start"
PAGE_SLOW_FIX = "Stop it with Ctrl-C in its terminal. Then, in its folder, run:"
INBOX_PROBLEM_FIX = "Open the decision page. It shows the fix."

_CODE = re.compile(r"^[a-z][a-z_]{0,39}$")
# Whitespace controls (tab, newline) are left for split() to fold into spaces.
_HIDDEN = re.compile(r"[\x00-\x08\x0e-\x1b\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]")

# No proxy: the page is on loopback, and a proxy from the environment would
# send the read somewhere else.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def collect_decisions(url: str = QUEUE_URL, timeout: float | None = None) -> dict:
    """The decisions block. Always a block: the page's state is the answer."""
    try:
        with _OPENER.open(url, timeout=timeout or QUEUE_TIMEOUT_SECONDS) as response:
            body = response.read()
    except urllib.error.HTTPError as error:
        return _problem_block(_read_error_body(error))
    except (TimeoutError, socket.timeout):
        return _page_down("not_answering", PAGE_SLOW_FIX)
    except urllib.error.URLError as error:
        if isinstance(error.reason, (TimeoutError, socket.timeout)):
            return _page_down("not_answering", PAGE_SLOW_FIX)
        return _page_down("not_running", PAGE_DOWN_FIX)
    except OSError:
        return _page_down("not_running", PAGE_DOWN_FIX)
    return _cards_block(_parse(body))


def _read_error_body(error: urllib.error.HTTPError) -> object:
    try:
        return _parse(error.read())
    except OSError:
        return None


def _parse(body: bytes) -> object:
    try:
        return json.loads(body)
    except ValueError:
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
    if not isinstance(code, str) or not _CODE.match(code):
        return _inbox_problem("bad_answer")
    return _inbox_problem(code)


def _summary(card: dict) -> dict:
    return {
        "title": _plain(card.get("title"), TITLE_CHARS) or "untitled decision",
        "type": _plain(card.get("type"), TYPE_CHARS),
        "session": _plain(card.get("session"), SESSION_CHARS),
    }


def _plain(text: object, limit: int) -> str | None:
    """One short line of plain text, or None when there is no text."""
    if not isinstance(text, str):
        return None
    line = " ".join(_HIDDEN.sub("", text).split())
    if len(line) > limit:
        line = line[: limit - 1].rstrip() + "…"
    return line or None


def _page_down(code: str, fix: str) -> dict:
    return {
        "count": 0,
        "oldest": [],
        "state": "page_down",
        "problem_code": code,
        "fix": fix,
        "fix_command": PAGE_DOWN_FIX_COMMAND,
    }


def _inbox_problem(code: str) -> dict:
    return {
        "count": 0,
        "oldest": [],
        "state": "inbox_problem",
        "problem_code": code,
        "fix": INBOX_PROBLEM_FIX,
    }
