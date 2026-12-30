"""Tests for reading the waiting decisions from the local decision page.

The block always comes back: a page that does not answer is shown with its
fix, never as "nothing waits". Card text comes from agents, so only short plain
text may pass through.
"""

from __future__ import annotations

import importlib
import json
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

import decisions
from decisions import collect_decisions


def _card(n: int, **over) -> dict:
    card = {
        "id": f"card-{n}",
        "kind": "one",
        "type": "Pick a name",
        "title": f"Which name fits the new widget {n}?",
        "session": "widget naming",
        "inboxHref": "http://127.0.0.1:9999/#thread=t1",
    }
    return {**card, **over}


@pytest.fixture(autouse=True)
def no_local_fix(tmp_path, monkeypatch):
    """No test reads this Mac's own start command."""
    monkeypatch.setattr(decisions, "LOCAL_FIX_PATH", str(tmp_path / "decision-page.json"))
    return tmp_path / "decision-page.json"


def _raw_listener(reply: bytes) -> str:
    """A port that answers every connection with these bytes, then closes."""
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen()

    def serve():
        while True:
            try:
                conn, _ = server.accept()
            except OSError:
                return
            with conn:
                conn.recv(65536)
                conn.sendall(reply)

    threading.Thread(target=serve, daemon=True).start()
    return f"http://127.0.0.1:{server.getsockname()[1]}/api/queue"


@pytest.fixture
def page():
    """A stand-in decision page. Set `page.status`, `page.body`, `page.delay`."""
    state = {"status": 200, "body": b"{}", "delay": 0.0, "headers": []}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            state["headers"].append(dict(self.headers))
            time.sleep(state["delay"])
            body = state["body"]
            self.send_response(state["status"])
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            try:
                self.end_headers()
                self.wfile.write(body)
            except ConnectionError:
                pass  # the reader gave up first, as the slow-page test makes it do

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    host, port = server.server_address

    class Page:
        url = f"http://{host}:{port}/api/queue"

        def answer(self, payload, status: int = 200, delay: float = 0.0):
            state["body"] = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
            state["status"] = status
            state["delay"] = delay

        @property
        def headers(self):
            return state["headers"]

    try:
        yield Page()
    finally:
        server.shutdown()
        server.server_close()


def _closed_port() -> str:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    return f"http://127.0.0.1:{port}/api/queue"


def test_waiting_cards_give_the_count_and_the_first_three(page):
    page.answer({"cards": [_card(n) for n in range(1, 6)]})
    block = collect_decisions(page.url)
    assert block["state"] == "ok"
    assert block["count"] == 5
    assert block["oldest"] == [
        {"title": f"Which name fits the new widget {n}?", "type": "Pick a name"}
        for n in (1, 2, 3)
    ]
    assert "problem_code" not in block and "fix" not in block


def test_an_empty_queue_is_ok_with_nothing_waiting(page):
    page.answer({"cards": []})
    assert collect_decisions(page.url) == {"count": 0, "oldest": [], "state": "ok"}


def test_card_text_is_cut_to_one_short_plain_line(page):
    title = "Ship\nthe\u200b  widget\x07 " + "x" * 200
    page.answer({"cards": [_card(1, title=title, type=None, session=7)]})
    summary = collect_decisions(page.url)["oldest"][0]
    assert summary["title"].startswith("Ship the widget x")
    assert len(summary["title"]) == decisions.TITLE_CHARS
    assert summary["title"].endswith("…")
    assert summary["type"] is None


def test_only_the_summary_fields_pass_through(page):
    """The inbox link and the card id stay on the page: the card opens the
    page itself, never a link that an agent wrote."""
    page.answer({"cards": [_card(1)]})
    assert set(collect_decisions(page.url)["oldest"][0]) == {"title", "type"}


def test_a_card_with_no_title_still_counts(page):
    page.answer({"cards": [_card(1, title="   ")]})
    block = collect_decisions(page.url)
    assert block["count"] == 1
    assert block["oldest"][0]["title"] == "untitled decision"


def test_a_page_problem_gives_its_code_and_the_page_as_the_fix(page):
    page.answer({"problem": {"code": "stopped", "detail": "free text from the Inbox"}}, status=503)
    block = collect_decisions(page.url)
    assert block == {
        "count": 0,
        "oldest": [],
        "state": "inbox_problem",
        "problem_code": "stopped",
        "fix": decisions.INBOX_PROBLEM_FIX,
    }


def test_a_problem_code_that_is_not_a_plain_word_is_not_passed_on(page):
    page.answer({"problem": {"code": "<b>stopped</b>"}}, status=503)
    assert collect_decisions(page.url)["problem_code"] == "bad_answer"


@pytest.mark.parametrize("body,status", [
    (b"<html>not json</html>", 200),
    ({"cards": "three"}, 200),
    ({"cards": [1, 2]}, 200),
    ({"items": []}, 200),
    (b"", 500),
    ({"error": "x"}, 404),
])
def test_a_bad_body_is_an_inbox_problem_not_an_empty_queue(page, body, status):
    page.answer(body, status=status)
    block = collect_decisions(page.url)
    assert block["state"] == "inbox_problem"
    assert block["problem_code"] == "bad_answer"
    assert block["count"] == 0


def test_a_refused_connection_means_the_page_is_down_with_its_start_fix():
    block = collect_decisions(_closed_port())
    assert block == {
        "count": 0,
        "oldest": [],
        "state": "page_down",
        "problem_code": "not_running",
        "fix": decisions.PAGE_DOWN_FIX,
    }


def test_the_start_command_comes_from_this_macs_own_file(no_local_fix):
    no_local_fix.write_text(json.dumps({"fix": "Restart it:", "fix_command": "  start-the-page  "}))
    block = collect_decisions(_closed_port())
    assert (block["fix"], block["fix_command"]) == ("Restart it:", "start-the-page")


@pytest.mark.parametrize("saved", ["not json", "[]", '{"fix_command": 7}', '{"fix_command": "  "}'])
def test_a_bad_local_file_gives_the_words_alone(no_local_fix, saved):
    no_local_fix.write_text(saved)
    block = collect_decisions(_closed_port())
    assert block["fix"] == decisions.PAGE_DOWN_FIX
    assert "fix_command" not in block


@pytest.mark.parametrize(
    "reply",
    [
        b"SSH-2.0-not-http\r\n",
        b"HTTP/1.1 200 OK\r\nContent-Length: 500\r\n\r\n{\"cards\": [",
        b"HTTP/1.1 200 OK\r\nContent-Length: 20000\r\n\r\n" + b"[" * 10000 + b"]" * 10000,
    ],
    ids=["not http", "cut body", "deep nesting"],
)
def test_an_answer_that_breaks_the_read_says_so_and_keeps_no_count(reply):
    block = collect_decisions(_raw_listener(reply), timeout=2)
    assert block["count"] == 0
    assert block["state"] in {"inbox_problem", "page_down"}
    assert block["fix"]


def test_an_answer_too_large_for_a_queue_is_not_read_as_one(page):
    page.body = b'{"cards": [' + b'{"title": "x"},' * 80_000 + b'{"title": "x"}]}'
    block = collect_decisions(page.url)
    assert (block["state"], block["problem_code"]) == ("inbox_problem", "bad_answer")


def test_a_problem_code_with_more_than_a_word_is_a_bad_answer(page):
    page.answer({"problem": {"code": "stopped\n"}}, status=503)
    block = collect_decisions(page.url)
    assert block["problem_code"] == "bad_answer"
    assert block["fix"] == decisions.BAD_ANSWER_FIX


def test_a_slow_page_gives_up_and_says_it_does_not_answer(page):
    page.answer({"cards": []}, delay=1.0)
    started = time.monotonic()
    block = collect_decisions(page.url, timeout=0.2)
    assert time.monotonic() - started < 0.9
    assert block["state"] == "page_down"
    assert block["problem_code"] == "not_answering"
    assert block["fix"] == decisions.PAGE_DOWN_FIX


def test_the_read_passes_the_page_request_guard(page):
    """The page accepts only its own host, and refuses a cross-site read."""
    page.answer({"cards": []})
    collect_decisions(page.url)
    sent = page.headers[-1]
    assert sent["Host"] == page.url.split("/")[2]
    assert "Sec-Fetch-Site" not in sent


def test_the_read_ignores_a_proxy_from_the_environment(page, monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", _closed_port().rsplit("/api", 1)[0])
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    # The opener reads the environment once, at import.
    importlib.reload(decisions)
    page.answer({"cards": [_card(1)]})
    assert decisions.collect_decisions(page.url)["count"] == 1


def test_the_page_address_is_the_loopback_page():
    assert decisions.QUEUE_URL == "http://127.0.0.1:4820/api/queue"
