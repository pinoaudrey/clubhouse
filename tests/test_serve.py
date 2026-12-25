"""Tests for the agenthud serve HUD daemon: snapshot shape, atomic writes, stale
propagation, value fallback, and the HTTP endpoints."""

from __future__ import annotations

import json
import sys
import threading
import urllib.error
import urllib.request
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

import serve as serve_module
from agents import RunningAgent
from helpers import write_claude_tree, write_cswap_store
from serve import (
    HudDaemon,
    build_snapshot,
    make_server,
    write_snapshot_atomic,
)
from subscriptions import ClaudeOrg, ClaudeProfile, claude_profiles
from usage import ToolUsage, UsageWindow

MAX_ORG = "3f3b964d-1111-2222-3333-444444444444"
TEAM_ORG = "780d6270-5555-6666-7777-888888888888"


# ---------------------------------------------------------------- fixtures


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _claude_usage(**kw) -> ToolUsage:
    resets_5h = _now() + timedelta(hours=2)
    resets_7d = _now() + timedelta(days=5)
    defaults = dict(
        tool="claude",
        plan="Team",
        windows=[UsageWindow("5h", 38.0, resets_5h), UsageWindow("7d", 12.0, resets_7d)],
    )
    defaults.update(kw)
    return ToolUsage(**defaults)


def _codex_usage(**kw) -> ToolUsage:
    defaults = dict(
        tool="codex",
        plan="Max",
        windows=[UsageWindow("5h", 20.0, _now() + timedelta(hours=1)),
                 UsageWindow("7d", 55.0, _now() + timedelta(days=3))],
    )
    defaults.update(kw)
    return ToolUsage(**defaults)


def _fake_usages() -> list[ToolUsage]:
    return [_claude_usage(), _codex_usage(),
            ToolUsage(tool="opencode", spend=1.0, spend_sessions=2)]  # BYOK, must be dropped


def _fake_agents() -> list[RunningAgent]:
    return [
        RunningAgent(tool="claude", pid=1, tty="ttys001", elapsed="4h 12m",
                     cwd="/tmp/web-app", state="working", label="editing auth.py",
                     session_id="sess-1", title="Fix the login redirect",
                     state_since=datetime(2026, 10, 2, 16, 17, 44, tzinfo=timezone.utc)),
        RunningAgent(tool="codex", pid=2, tty="ttys002", elapsed="9m",
                     cwd="/tmp/api", state="unknown"),
    ]


# ---------------------------------------------------------------- snapshot shape


def test_snapshot_has_frozen_top_level_shape():
    snap = build_snapshot(_fake_usages(), _now(), _fake_agents())
    assert snap["version"] == 6
    # generated_at is ISO8601 with an offset
    assert datetime.fromisoformat(snap["generated_at"]).tzinfo is not None
    assert set(snap) == {"version", "generated_at", "subscriptions", "agents",
                         "value", "soonest_reset", "setup", "swap", "static",
                         "decisions"}
    # opencode is BYOK, never a subscription
    assert [s["provider"] for s in snap["subscriptions"]] == ["claude", "codex"]


def test_claude_windows_map_to_frozen_kinds():
    resets = _now() + timedelta(days=6)
    usage = _claude_usage(windows=[
        UsageWindow("5h", 40.0, _now() + timedelta(hours=1)),
        UsageWindow("7d", 10.0, resets),
        UsageWindow("fable", 25.0, resets),  # model-scoped weekly limit
    ])
    snap = build_snapshot([usage], _now(), [])
    kinds = [w["kind"] for w in snap["subscriptions"][0]["windows"]]
    assert kinds == ["session_5h", "weekly_7d", "weekly_fable"]


def test_codex_windows_map_to_session_and_weekly():
    snap = build_snapshot([_codex_usage()], _now(), [])
    sub = snap["subscriptions"][0]
    assert sub["id"] == "codex" and sub["label"] == "Codex Max"
    assert [w["kind"] for w in sub["windows"]] == ["session_5h", "weekly"]


def test_pct_left_is_hundred_minus_utilization():
    snap = build_snapshot([_claude_usage()], _now(), [])
    windows = {w["kind"]: w for w in snap["subscriptions"][0]["windows"]}
    assert windows["session_5h"]["pct_left"] == 62  # 100 - 38
    assert windows["weekly_7d"]["pct_left"] == 88


def test_tightest_is_the_least_headroom_window_with_pace():
    snap = build_snapshot([_claude_usage()], _now(), [])
    sub = snap["subscriptions"][0]
    assert sub["tightest"]["kind"] == "session_5h"  # 62% left beats 88%
    assert sub["tightest"]["pct_left"] == 62
    # pace is computed only on the tightest window
    windows = {w["kind"]: w for w in sub["windows"]}
    assert windows["session_5h"]["pace"] is not None
    assert set(windows["session_5h"]["pace"]) == {"projected_dry_at", "margin_seconds"}
    assert windows["weekly_7d"]["pace"] is None


def test_null_percentages_yield_null_tightest():
    usage = _claude_usage(windows=[UsageWindow("5h", None, None), UsageWindow("7d", None, None)])
    snap = build_snapshot([usage], _now(), [])
    sub = snap["subscriptions"][0]
    assert sub["tightest"] is None
    assert all(w["pct_left"] is None and w["pace"] is None for w in sub["windows"])


def test_soonest_reset_picks_the_earliest_window():
    snap = build_snapshot(_fake_usages(), _now(), _fake_agents())
    # codex 5h resets in ~1h, sooner than everything else
    assert snap["soonest_reset"]["subscription_id"] == "codex"
    assert snap["soonest_reset"]["kind"] == "session_5h"


def test_soonest_reset_null_when_no_resets():
    usage = _claude_usage(windows=[UsageWindow("5h", 40.0, None)])
    assert build_snapshot([usage], _now(), [])["soonest_reset"] is None


# ---------------------------------------------------------------- agents


def test_agents_are_mapped_and_state_normalised():
    snap = build_snapshot(_fake_usages(), _now(), _fake_agents())
    agents = {a["pid"]: a for a in snap["agents"]}
    assert agents[1]["state"] == "working" and agents[1]["action"] == "editing auth.py"
    assert agents[1]["project"] == "web-app"
    assert agents[1]["since_seconds"] == 4 * 3600 + 12 * 60  # parsed from "4h 12m"
    assert agents[2]["state"] == "idle"  # "unknown" normalises to idle
    assert agents[2]["action"] is None
    assert agents[2]["subscription_id"] == "codex"  # codex agents are always codex


def test_agents_carry_the_needs_you_fields():
    desktop = RunningAgent(tool="claude", pid=3, tty="", elapsed="1h 2m", cwd="/tmp/docs",
                           state="waiting", label="input needed", session_id="sess-3",
                           title="Intake handoff", surface="desktop", host_session_id="local_e945",
                           state_since=datetime(2026, 10, 2, 18, 0, tzinfo=timezone.utc))
    snap = build_snapshot([], _now(), [*_fake_agents(), desktop])
    agents = {a["pid"]: a for a in snap["agents"]}
    assert set(agents[1]) == {"pid", "tool", "project", "cwd", "state", "action",
                              "since_seconds", "subscription_id", "session_id", "title",
                              "surface", "tty", "host_session_id", "state_since"}
    assert agents[1]["title"] == "Fix the login redirect"
    assert (agents[1]["surface"], agents[1]["tty"]) == ("terminal", "ttys001")
    assert agents[1]["state_since"] == "2026-10-02T16:17:44+00:00"
    assert (agents[3]["surface"], agents[3]["tty"]) == ("desktop", None)
    assert agents[3]["host_session_id"] == "local_e945" and agents[1]["host_session_id"] is None
    assert agents[3]["state"] == "waiting" and agents[3]["action"] == "input needed"
    # the codex agent has no title or transcript id to give: null, never ""
    assert agents[2]["title"] is None and agents[2]["session_id"] is None
    assert agents[2]["state_since"] is None


def test_active_agents_counted_per_subscription(tmp_path: Path):
    # a claude agent whose per-pid session file lives in the default config dir
    write_claude_tree(tmp_path, ".claude", org_uuid=TEAM_ORG,
                      org_name="CarePilot", org_type="claude_team")
    default = tmp_path / ".claude"
    (default / "sessions").mkdir(parents=True)
    (default / "sessions" / "1.json").write_text("{}")
    profiles = claude_profiles(home=tmp_path)

    usages = [_claude_usage(config_dir=str(default)), _codex_usage()]
    snap = build_snapshot(usages, _now(), _fake_agents(), profiles=profiles)
    subs = {s["id"]: s for s in snap["subscriptions"]}
    assert subs["claude-team"]["active_agents"] == 1
    assert subs["codex"]["active_agents"] == 1
    claude_agent = next(a for a in snap["agents"] if a["pid"] == 1)
    assert claude_agent["subscription_id"] == "claude-team"


def test_subscriptions_are_named_by_organization_not_directory(tmp_path: Path):
    """The default tree is whatever account it holds — here a personal Max, not
    a team seat, which the old directory-derived id asserted it was."""
    write_claude_tree(tmp_path, ".claude", org_uuid=MAX_ORG,
                      org_name="joseph@carepilot.com", org_type="claude_max")
    write_claude_tree(tmp_path, ".claude-team", org_uuid=TEAM_ORG,
                      org_name="CarePilot", org_type="claude_team")
    profiles = claude_profiles(home=tmp_path)

    usages = [
        _claude_usage(config_dir=str(profiles[0].config_dir), plan="Max"),
        _claude_usage(config_dir=str(profiles[1].config_dir), plan="Team"),
    ]
    snap = build_snapshot(usages, _now(), [], profiles=profiles)
    subs = {s["id"]: s["label"] for s in snap["subscriptions"]}
    assert subs == {"claude-max": "Claude Max", "claude-team": "Claude Team"}


def test_two_trees_on_one_org_are_one_subscription(tmp_path: Path):
    """Two config trees signed into one organization spend one quota. Reporting
    both would show the headroom twice."""
    write_claude_tree(tmp_path, ".claude", org_uuid=TEAM_ORG,
                      org_name="CarePilot", org_type="claude_team")
    write_claude_tree(tmp_path, ".claude-work", org_uuid=TEAM_ORG,
                      org_name="CarePilot", org_type="claude_team")
    profiles = claude_profiles(home=tmp_path)

    usages = [_claude_usage(config_dir=str(p.config_dir)) for p in profiles]
    snap = build_snapshot(usages, _now(), [], profiles=profiles)
    assert [s["id"] for s in snap["subscriptions"]] == ["claude-team"]
    assert snap["subscriptions"][0]["trees"] == ["~/.claude", "~/.claude-work"]


def test_a_tree_is_believed_over_a_stale_org_claim(tmp_path: Path):
    """The real failure this guards: the default tree's account metadata still
    named the Team org after a Team session, while the token it holds — and the
    reading fetched with it — was the personal Max one. Believing the file
    folded both trees into one subscription and threw the Max reading away as a
    duplicate, so a plan the user was actively over simply vanished from the
    card. The credential decides, and both plans stay on screen."""
    write_claude_tree(tmp_path, ".claude", org_uuid=TEAM_ORG,
                      org_name="CarePilot", org_type="claude_team")
    write_claude_tree(tmp_path, ".claude-team", org_uuid=TEAM_ORG,
                      org_name="CarePilot", org_type="claude_team")
    profiles = claude_profiles(home=tmp_path)

    spent = [UsageWindow("5h", 100.0, _now() + timedelta(hours=3))]
    usages = [
        _claude_usage(config_dir=str(profiles[0].config_dir), plan="Max", windows=spent),
        _claude_usage(config_dir=str(profiles[1].config_dir), plan="Team"),
    ]
    snap = build_snapshot(usages, _now(), [], profiles=profiles)
    subs = {s["id"]: s for s in snap["subscriptions"]}
    assert set(subs) == {"claude-max", "claude-team"}
    assert subs["claude-max"]["label"] == "Claude Max"
    assert subs["claude-max"]["trees"] == ["~/.claude"]
    assert subs["claude-max"]["windows"][0]["pct_left"] == 0  # the spent plan is still shown
    assert subs["claude-team"]["trees"] == ["~/.claude-team"]


def test_a_reading_with_no_plan_leaves_the_org_claim_alone(tmp_path: Path):
    """A reading that could not name its plan (no credential to read it from) is
    no evidence against the config tree, so the trees still collapse. Splitting
    on silence would report one quota twice."""
    write_claude_tree(tmp_path, ".claude", org_uuid=TEAM_ORG,
                      org_name="CarePilot", org_type="claude_team")
    write_claude_tree(tmp_path, ".claude-work", org_uuid=TEAM_ORG,
                      org_name="CarePilot", org_type="claude_team")
    profiles = claude_profiles(home=tmp_path)

    usages = [_claude_usage(config_dir=str(p.config_dir), plan="") for p in profiles]
    snap = build_snapshot(usages, _now(), [], profiles=profiles)
    assert [s["id"] for s in snap["subscriptions"]] == ["claude-team"]


def test_a_fresh_tree_beats_a_stale_one_for_the_same_subscription(tmp_path: Path):
    """One tree sitting in a rate-limit cooldown must not make the subscription
    look old when the other tree read it cleanly a second ago."""
    write_claude_tree(tmp_path, ".claude", org_uuid=TEAM_ORG,
                      org_name="CarePilot", org_type="claude_team")
    write_claude_tree(tmp_path, ".claude-work", org_uuid=TEAM_ORG,
                      org_name="CarePilot", org_type="claude_team")
    profiles = claude_profiles(home=tmp_path)

    usages = [
        _claude_usage(config_dir=str(profiles[0].config_dir), stale="rate limited · retry 4m"),
        _claude_usage(config_dir=str(profiles[1].config_dir)),
    ]
    snap = build_snapshot(usages, _now(), [], profiles=profiles)
    assert len(snap["subscriptions"]) == 1
    assert snap["subscriptions"][0]["stale"] is None


def test_an_unattributable_reading_is_still_reported():
    """No profiles to match against (a machine we could not read, or a tree that
    vanished mid-poll). The reading is shown unattributed rather than dropped or
    guessed onto somebody else's subscription."""
    snap = build_snapshot([_claude_usage()], _now(), [], profiles=[])
    sub = snap["subscriptions"][0]
    assert sub["id"] == "claude" and sub["label"] == "Claude Team"  # plan from the reading
    assert sub["trees"] == []


# ---------------------------------------------------------------- stale


def test_stale_reason_propagates_and_keeps_last_good_bars():
    usage = _claude_usage(stale="rate limited · retry 4m")
    sub = build_snapshot([usage], _now(), [])["subscriptions"][0]
    assert sub["stale"] == "rate limited, retry 4m"  # normalised to a plain human string
    # the bars are still there: staleness never blanks the last-good numbers
    assert sub["windows"][0]["pct_left"] == 62


def test_hard_error_surfaces_as_stale_with_empty_windows():
    usage = ToolUsage(tool="claude", error="unlock Keychain or sign in to Claude Code")
    sub = build_snapshot([usage], _now(), [])["subscriptions"][0]
    assert sub["stale"] == "unlock Keychain or sign in to Claude Code"
    assert sub["windows"] == [] and sub["tightest"] is None


def test_fresh_reading_is_not_flagged_stale():
    assert build_snapshot([_claude_usage()], _now(), [])["subscriptions"][0]["stale"] is None


# ---------------------------------------------------------------- cswap fallback


def _cswap_reading(pct_5h: float = 19.0) -> ToolUsage:
    return ToolUsage(
        tool="claude",
        windows=[UsageWindow("5h", pct_5h, _now() + timedelta(hours=2)),
                 UsageWindow("7d", 21.0, _now() + timedelta(days=5)),
                 UsageWindow("Fable", 35.0, _now() + timedelta(days=5))],
        read_at=_now() - timedelta(minutes=1),
    )


def _swap_with(org: str, reading: ToolUsage | None, *, slot: int = 3, alias=None,
               active: bool = False) -> dict:
    return {
        "active_slot": 1,
        "accounts": [{"slot": slot, "alias": alias, "email": "a@home.com",
                      "organization_uuid": org, "subscription_id": None, "active": active}],
        "auto": None,
        "readings": {org: reading} if reading else {},
    }


def test_a_tree_the_daemon_could_not_read_takes_cswaps_reading(tmp_path: Path):
    """cswap invalidated the profile's token, so the tree's own reading is a
    Keychain error. cswap still holds a clean reading for the slot, and the
    card shows that instead of a blank row."""
    write_cswap_store(tmp_path, [{"num": 3, "org_uuid": MAX_ORG, "org_type": "claude_max",
                                  "email": "a@home.com"}])
    profiles = claude_profiles(tmp_path)
    dead = ToolUsage(tool="claude", error="unlock Keychain or sign in to Claude Code",
                     config_dir=str(profiles[0].config_dir))
    snap = build_snapshot([dead], _now(), [], profiles=profiles,
                          swap=_swap_with(MAX_ORG, _cswap_reading()))
    sub = snap["subscriptions"][0]
    assert sub["id"] == "claude-max"  # the tree still names the plan
    assert [w["kind"] for w in sub["windows"]] == ["session_5h", "weekly_7d", "weekly_fable"]
    assert sub["windows"][0]["pct_left"] == 81
    assert sub["tightest"]["kind"] == "weekly_fable"
    assert sub["stale"] is None
    assert sub["read_at"] is not None
    assert snap["swap"]["accounts"][0]["subscription_id"] == "claude-max"
    assert "readings" not in snap["swap"]


def test_a_reading_from_the_tree_beats_cswaps(tmp_path: Path):
    """The tree's reading is the fresher of the two and names the plan, so a
    cswap reading never replaces one."""
    write_cswap_store(tmp_path, [{"num": 3, "org_uuid": MAX_ORG, "org_type": "claude_max",
                                  "email": "a@home.com"}])
    profiles = claude_profiles(tmp_path)
    live = _claude_usage(plan="Max", config_dir=str(profiles[0].config_dir))
    snap = build_snapshot([live], _now(), [], profiles=profiles,
                          swap=_swap_with(MAX_ORG, _cswap_reading(pct_5h=90.0)))
    assert snap["subscriptions"][0]["windows"][0]["pct_left"] == 62


def test_a_rate_limited_tree_keeps_its_cached_bars_over_cswaps(tmp_path: Path):
    write_cswap_store(tmp_path, [{"num": 3, "org_uuid": MAX_ORG, "org_type": "claude_max",
                                  "email": "a@home.com"}])
    profiles = claude_profiles(tmp_path)
    cached = _claude_usage(plan="Max", stale="rate limited · retry 4m",
                           config_dir=str(profiles[0].config_dir))
    sub = build_snapshot([cached], _now(), [], profiles=profiles,
                         swap=_swap_with(MAX_ORG, _cswap_reading(pct_5h=90.0)))["subscriptions"][0]
    assert sub["windows"][0]["pct_left"] == 62
    assert sub["stale"] == "rate limited, retry 4m"


def test_an_account_with_no_tree_still_gets_a_card_from_cswap():
    """A slot cswap manages but no profile was ever bootstrapped for. Before,
    it was on the card only while it was the active login; now cswap's
    reading carries it, named after the account since no tree names the plan."""
    snap = build_snapshot([], _now(), [], profiles=[],
                          swap=_swap_with(MAX_ORG, _cswap_reading(), alias="personal"))
    sub = snap["subscriptions"][0]
    assert sub["id"] == f"claude-{MAX_ORG[:8]}"
    assert sub["label"] == "Claude Personal"
    assert sub["provider"] == "claude" and sub["trees"] == [] and sub["active"] is False
    assert sub["windows"][0]["pct_left"] == 81
    assert snap["swap"]["accounts"][0]["subscription_id"] == sub["id"]
    assert snap["soonest_reset"]["subscription_id"] == sub["id"]


def test_an_account_with_no_alias_is_named_by_its_email():
    snap = build_snapshot([], _now(), [], profiles=[], swap=_swap_with(MAX_ORG, _cswap_reading()))
    assert snap["subscriptions"][0]["label"] == "Claude a"


def test_no_reading_from_cswap_leaves_the_card_alone():
    snap = build_snapshot([], _now(), [], profiles=[], swap=_swap_with(MAX_ORG, None))
    assert snap["subscriptions"] == []
    assert snap["swap"]["accounts"][0]["subscription_id"] is None


# ---------------------------------------------------------------- value


def _fake_pricing(**attrs) -> SimpleNamespace:
    """A stand-in for the pricing module exposing whatever entry points a test
    wants (hud_value / collect_value)."""
    return SimpleNamespace(**attrs)


def test_value_is_null_when_module_absent(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(serve_module, "_pricing", None)
    assert serve_module._collect_value() is None


def test_value_prefers_hud_value_adapter(monkeypatch: pytest.MonkeyPatch):
    payload = {"today_usd": 42.1, "month_usd": 830.5, "subs_cost_usd": 400.0,
               "multiple": 2.08, "by_sub": {"claude-team": {"today_usd": 30.0, "month_usd": 600.0}}}
    # collect_value would raise: hud_value must win when both exist
    monkeypatch.setattr(serve_module, "_pricing",
                        _fake_pricing(hud_value=lambda: payload,
                                      collect_value=lambda: (_ for _ in ()).throw(AssertionError)))
    snap = build_snapshot(_fake_usages(), _now(), [], value=serve_module._collect_value())
    assert snap["value"] == payload


def test_value_falls_back_to_collect_value(monkeypatch: pytest.MonkeyPatch):
    payload = {"today_usd": 1.0, "month_usd": 2.0, "subs_cost_usd": None,
               "multiple": None, "by_sub": {}}
    monkeypatch.setattr(serve_module, "_pricing", _fake_pricing(collect_value=lambda: payload))
    assert serve_module._collect_value() == payload


def test_value_collector_error_is_swallowed(monkeypatch: pytest.MonkeyPatch):
    def boom():
        raise RuntimeError("pricing exploded")

    monkeypatch.setattr(serve_module, "_pricing", _fake_pricing(hud_value=boom))
    assert serve_module._collect_value() is None


def test_value_with_non_json_type_degrades_to_none(monkeypatch: pytest.MonkeyPatch):
    """A value block carrying a set (or any non-JSON type) must never crash the
    snapshot write: it degrades to None instead of raising."""
    bad = {"today_usd": 1.0, "by_sub": {"claude-team"}}  # a set is not JSON-serializable
    monkeypatch.setattr(serve_module, "_pricing", _fake_pricing(hud_value=lambda: bad))
    assert serve_module._collect_value() is None
    # and the snapshot around it still serializes cleanly
    snap = build_snapshot(_fake_usages(), _now(), [], value=serve_module._collect_value())
    assert snap["value"] is None
    json.dumps(snap)  # must not raise


def test_pricing_hud_value_contract_is_serializable(monkeypatch: pytest.MonkeyPatch):
    """Cross-contract seam: once the pricing branch lands, run a real ValueReport
    through the value path and assert the snapshot serializes and the value keys
    match docs/hud-schema.md. Skips while pricing is absent on this branch."""
    pricing = pytest.importorskip("pricing")
    if not hasattr(pricing, "hud_value"):
        pytest.skip("pricing.hud_value adapter not present yet")

    value = serve_module._collect_value()
    snap = build_snapshot(_fake_usages(), _now(), _fake_agents(), value=value)
    json.dumps(snap)  # the whole snapshot must serialize with the real value block
    if snap["value"] is not None:
        assert set(snap["value"]) == {"today_usd", "month_usd", "subs_cost_usd", "multiple", "by_sub"}


def test_snapshot_carries_no_credentials():
    """A token accidentally left on a ToolUsage-like object must not reach the
    snapshot; only known fields are ever read."""
    blob = json.dumps(build_snapshot(_fake_usages(), _now(), _fake_agents()))
    assert "accessToken" not in blob and "Bearer" not in blob


# ---------------------------------------------------------------- atomic write


def test_write_snapshot_atomic_roundtrips(tmp_path: Path):
    path = tmp_path / "sub" / "hud.json"
    snap = build_snapshot(_fake_usages(), _now(), _fake_agents())
    write_snapshot_atomic(path, snap)
    assert json.loads(path.read_text()) == snap
    # no temp files left behind
    assert list(path.parent.glob(".*.tmp")) == []


def test_write_snapshot_atomic_replaces_existing(tmp_path: Path):
    path = tmp_path / "hud.json"
    write_snapshot_atomic(path, {"version": 1, "n": 1})
    write_snapshot_atomic(path, {"version": 1, "n": 2})
    assert json.loads(path.read_text())["n"] == 2


def test_write_snapshot_atomic_leaves_no_temp_on_serialization_error(tmp_path: Path):
    """A non-serializable snapshot must not orphan a .tmp file."""
    path = tmp_path / "hud.json"
    with pytest.raises(TypeError):
        write_snapshot_atomic(path, {"bad": {1, 2, 3}})  # a set can't be dumped
    assert list(tmp_path.glob(".*.tmp")) == []
    assert not path.exists()  # nothing half-written landed at the target


def test_daemon_writes_file_only_on_content_change(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    path = tmp_path / "hud.json"
    daemon = HudDaemon(cache_path=path)
    # stable reading: same objects and same fetched_at each poll, so only
    # generated_at would differ between rebuilds
    usages, fetched_at, agents = _fake_usages(), _now(), _fake_agents()
    monkeypatch.setattr(serve_module, "collect_usage", lambda profiles=None, on_reading=None: (usages, fetched_at))
    monkeypatch.setattr(serve_module, "claude_profiles", lambda: [])
    monkeypatch.setattr(serve_module, "running_agents", lambda: agents)
    monkeypatch.setattr(serve_module, "enrich", lambda a, **kw: a)
    # the value block reads live session spend, which ticks up while any agent
    # is running; pin it too or "identical inputs" isn't what the test measures
    monkeypatch.setattr(serve_module, "_collect_value", lambda: {"today_usd": 1.0, "month_usd": 2.0})

    daemon.poll_usage_once()
    daemon.poll_activity_once()
    first = path.stat().st_mtime_ns

    # a re-poll with identical content differs only in generated_at, so no rewrite
    daemon.poll_usage_once()
    assert path.stat().st_mtime_ns == first
    snap = daemon.snapshot()
    assert snap["subscriptions"] and snap["agents"]


# ---------------------------------------------------------------- slow sources


class _Sources:
    """Fake Claude, Codex, and opencode sources. A test holds one with hold()."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *orgs: str):
        import usage as usage_module

        self.pct = 40.0
        self.gates: dict[str, threading.Event] = {}
        self.profiles = [
            ClaudeProfile(label=f"t{i}", config_dir=Path(f"/x/t{i}"), default=i == 0,
                          org=ClaudeOrg(uuid=org, name=org))
            for i, org in enumerate(orgs)
        ]
        monkeypatch.setattr(serve_module, "claude_profiles", lambda: list(self.profiles))
        monkeypatch.setattr(usage_module, "fetch_claude_usage_for", lambda p, force=False: self.read(p.label))
        monkeypatch.setattr(usage_module, "fetch_codex_usage", lambda: self.read("codex", "codex"))
        monkeypatch.setattr(usage_module, "fetch_opencode_usage", lambda: ToolUsage(tool="opencode"))

    def hold(self, name: str) -> threading.Event:
        self.gates[name] = threading.Event()
        return self.gates[name]

    def read(self, name: str, tool: str = "claude") -> ToolUsage:
        pct = self.pct
        if name in self.gates:
            assert self.gates[name].wait(10)
        return ToolUsage(tool=tool, windows=[UsageWindow("5h", pct)])


class _Watched(HudDaemon):
    """Records the cards of each rebuild, and lets a test wait for a state."""

    def __init__(self, path: Path):
        self.seen: list[list[tuple]] = []
        self.rebuilt = threading.Condition()
        super().__init__(cache_path=path)

    def _rebuild(self) -> None:
        super()._rebuild()
        with self.rebuilt:
            self.seen.append(self.cards())
            self.rebuilt.notify_all()

    def cards(self) -> list[tuple]:
        return [(s["label"], s["windows"][0]["pct_left"]) for s in self.snapshot()["subscriptions"]]

    def wait_for(self, cards: list[tuple]) -> None:
        with self.rebuilt:
            assert self.rebuilt.wait_for(lambda: self.cards() == cards, 10), self.cards()


def _in_thread(fn) -> threading.Thread:
    thread = threading.Thread(target=fn, daemon=True)
    thread.start()
    return thread


def test_a_hung_account_holds_back_only_itself(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    sources = _Sources(monkeypatch, "A", "B", "C")
    gate = sources.hold("t0")
    daemon = _Watched(tmp_path / "hud.json")
    poll = _in_thread(daemon.poll_usage_once)

    others = [("Claude B", 60.0), ("Claude C", 60.0), ("Codex", 60.0)]
    daemon.wait_for(others)
    assert poll.is_alive()
    gate.set()
    poll.join(10)
    assert daemon.cards() == [("Claude A", 60.0), *others]  # default tree first
    on_disk = json.loads((tmp_path / "hud.json").read_text())
    assert on_disk["subscriptions"] == daemon.snapshot()["subscriptions"]


def test_a_pending_account_keeps_its_last_reading(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    sources = _Sources(monkeypatch, "A", "B")
    daemon = _Watched(tmp_path / "hud.json")
    daemon.poll_usage_once()
    daemon.seen.clear()

    gate = sources.hold("t0")
    sources.pct = 70.0
    poll = _in_thread(daemon.poll_usage_once)
    daemon.wait_for([("Claude A", 60.0), ("Claude B", 30.0), ("Codex", 30.0)])
    gate.set()
    poll.join(10)
    assert daemon.cards() == [("Claude A", 30.0), ("Claude B", 30.0), ("Codex", 30.0)]
    # no card left, came back, or moved at any point
    assert {tuple(label for label, _ in cards) for cards in daemon.seen} == {("Claude A", "Claude B", "Codex")}


def test_a_tree_that_changed_accounts_never_shows_the_old_numbers_under_the_new_name(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    sources = _Sources(monkeypatch, "A")
    daemon = _Watched(tmp_path / "hud.json")
    daemon.poll_usage_once()

    gate = sources.hold("t0")
    sources.pct = 70.0
    sources.profiles[0] = replace(sources.profiles[0], org=ClaudeOrg(uuid="B", name="B"))
    poll = _in_thread(daemon.poll_usage_once)
    daemon.wait_for([("Claude A", 60.0), ("Codex", 30.0)])
    gate.set()
    poll.join(10)
    assert daemon.cards() == [("Claude B", 30.0), ("Codex", 30.0)]


def test_a_switch_during_a_poll_is_read_again_at_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    sources = _Sources(monkeypatch, "A", "C")
    gate = sources.hold("t1")
    slot = {"active_slot": 1, "accounts": []}
    monkeypatch.setattr(serve_module, "collect_swap", lambda: dict(slot))
    daemon = _Watched(tmp_path / "hud.json")
    daemon.poll_swap_once()
    loop = _in_thread(lambda: daemon._loop(daemon.poll_usage_once, 60, daemon._usage_due))
    try:
        daemon.wait_for([("Claude A", 60.0), ("Codex", 60.0)])
        slot["active_slot"] = 2
        sources.profiles[0] = replace(sources.profiles[0], org=ClaudeOrg(uuid="B", name="B"))
        sources.pct = 70.0
        daemon.poll_swap_once()
        gate.set()  # t1 took its number before the switch
        daemon.wait_for([("Claude B", 30.0), ("Claude C", 30.0), ("Codex", 30.0)])
    finally:
        gate.set()
        daemon.stop()
        loop.join(10)
    assert not loop.is_alive()


def test_stop_during_a_poll_ends_the_loop_after_that_poll(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    sources = _Sources(monkeypatch, "A")
    gate = sources.hold("t0")
    daemon = _Watched(tmp_path / "hud.json")
    loop = _in_thread(lambda: daemon._loop(daemon.poll_usage_once, 60, daemon._usage_due))
    daemon.wait_for([("Codex", 60.0)])
    daemon.stop()
    gate.set()
    loop.join(10)
    assert not loop.is_alive()
    assert daemon.cards() == [("Claude A", 60.0), ("Codex", 60.0)]


def test_a_tree_that_disappears_takes_only_its_own_card(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    sources = _Sources(monkeypatch, "A", "B")
    daemon = _Watched(tmp_path / "hud.json")
    daemon.poll_usage_once()
    del sources.profiles[1]
    daemon.poll_usage_once()
    assert daemon.cards() == [("Claude A", 60.0), ("Codex", 60.0)]


def test_a_new_tree_keeps_the_card_cswap_gave_its_account_until_it_answers(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    sources = _Sources(monkeypatch, "A", "B")
    tree_b = sources.profiles.pop()
    daemon = _Watched(tmp_path / "hud.json")
    daemon._swap = {
        "accounts": [{"slot": 2, "organization_uuid": "B", "alias": "b", "active": False}],
        "readings": {"B": ToolUsage(tool="claude", windows=[UsageWindow("5h", 10.0)])}}
    daemon.poll_usage_once()
    assert ("Claude B", 90.0) in daemon.cards()
    daemon.seen.clear()

    sources.profiles.append(tree_b)
    gate = sources.hold("t1")
    poll = _in_thread(daemon.poll_usage_once)
    daemon.wait_for([("Claude A", 60.0), ("Codex", 60.0), ("Claude B", 90.0)])
    gate.set()
    poll.join(10)
    assert all("Claude B" in [label for label, _ in cards] for cards in daemon.seen)
    assert ("Claude B", 60.0) in daemon.cards()


def test_a_label_does_not_change_when_the_next_account_answers(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Two organizations on one plan are told apart by name, from the first answer on."""
    sources = _Sources(monkeypatch, "A", "B")
    sources.profiles = [replace(p, org=replace(p.org, type="claude_team")) for p in sources.profiles]
    daemon = _Watched(tmp_path / "hud.json")
    daemon.poll_usage_once()
    labels = {label for cards in daemon.seen for label, _ in cards}
    assert labels == {label for label, _ in daemon.cards()}


def test_a_hung_price_list_does_not_hold_back_quota(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _Sources(monkeypatch, "A")
    pricing_started, prices = threading.Event(), threading.Event()

    def slow_value():
        pricing_started.set()
        assert prices.wait(10)
        return {"today_usd": 1.0}

    monkeypatch.setattr(serve_module, "_collect_value", slow_value)
    for name in ("collect_setup", "collect_swap", "collect_static", "collect_decisions"):
        monkeypatch.setattr(serve_module, name, lambda: None)
    monkeypatch.setattr(serve_module, "running_agents", lambda: [])
    daemon = _Watched(tmp_path / "hud.json")
    daemon.start_polling()
    try:
        assert pricing_started.wait(10)
        daemon.wait_for([("Claude A", 60.0), ("Codex", 60.0)])
        assert daemon.snapshot()["value"] is None
        prices.set()
        with daemon.rebuilt:
            assert daemon.rebuilt.wait_for(lambda: daemon.snapshot()["value"], 10)
    finally:
        prices.set()
        daemon.stop()


def test_a_failed_write_does_not_hide_later_readings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _Sources(monkeypatch, "A", "B")

    def full_disk(path, snapshot):
        raise OSError("no space left")

    monkeypatch.setattr(serve_module, "write_snapshot_atomic", full_disk)
    daemon = HudDaemon(cache_path=tmp_path / "hud.json")
    with pytest.raises(OSError):
        daemon.poll_usage_once()
    assert len(daemon.snapshot()["subscriptions"]) == 3  # HTTP still serves them all


def test_polls_that_publish_together_write_one_at_a_time(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Two writes at once can leave the older snapshot in hud.json."""
    path = tmp_path / "hud.json"
    daemon = HudDaemon(cache_path=path)
    writing, release, second = threading.Event(), threading.Event(), threading.Event()
    active, most = 0, 0
    real_write = serve_module.write_snapshot_atomic

    def slow_write(target, snapshot):
        nonlocal active, most
        active += 1
        most = max(most, active)
        writing.set()
        assert release.wait(10)
        real_write(target, snapshot)
        active -= 1

    def publish_second():
        daemon._setup = {"n": 2}
        second.set()
        daemon._rebuild()

    monkeypatch.setattr(serve_module, "write_snapshot_atomic", slow_write)
    daemon._setup = {"n": 1}
    first = _in_thread(daemon._rebuild)
    assert writing.wait(10)
    other = _in_thread(publish_second)
    assert second.wait(10)
    other.join(0.05)  # room for a second write to start, if nothing stops it
    release.set()
    first.join(10)
    other.join(10)
    assert most == 1
    assert json.loads(path.read_text())["setup"] == {"n": 2}


# ---------------------------------------------------------------- http


@pytest.fixture
def running_server(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setattr(serve_module, "collect_usage", lambda profiles=None, on_reading=None: (_fake_usages(), _now()))
    monkeypatch.setattr(serve_module, "claude_profiles", lambda: [])
    monkeypatch.setattr(serve_module, "running_agents", lambda: _fake_agents())
    monkeypatch.setattr(serve_module, "enrich", lambda agents, **kw: agents)

    daemon = HudDaemon(cache_path=tmp_path / "hud.json")
    daemon.poll_usage_once()
    daemon.poll_activity_once()
    server = make_server("127.0.0.1", 0, daemon)  # port 0 -> an ephemeral free port
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    try:
        yield f"http://{host}:{port}"
    finally:
        server.shutdown()
        server.server_close()


def test_hud_endpoint_serves_the_snapshot(running_server: str):
    with urllib.request.urlopen(f"{running_server}/v1/hud", timeout=5) as resp:
        assert resp.status == 200
        assert resp.headers["Content-Type"] == "application/json"
        assert resp.headers["Access-Control-Allow-Origin"] == "*"
        snap = json.loads(resp.read().decode())
    assert snap["version"] == 6
    assert [s["provider"] for s in snap["subscriptions"]] == ["claude", "codex"]
    assert len(snap["agents"]) == 2


def test_health_endpoint(running_server: str):
    with urllib.request.urlopen(f"{running_server}/v1/health", timeout=5) as resp:
        assert resp.status == 200
        assert json.loads(resp.read().decode()) == {"ok": True, "version": 6}


def test_unknown_path_404s(running_server: str):
    with pytest.raises(urllib.error.HTTPError) as exc:
        urllib.request.urlopen(f"{running_server}/v1/nope", timeout=5)
    assert exc.value.code == 404


# ---------------------------------------------------------------- loopback guard


def test_loopback_hosts_are_allowed(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv(serve_module._ALLOW_REMOTE_ENV, raising=False)
    for host in ("127.0.0.1", "::1", "localhost"):
        serve_module._ensure_loopback(host)  # must not raise


def test_non_loopback_bind_is_refused(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv(serve_module._ALLOW_REMOTE_ENV, raising=False)
    with pytest.raises(SystemExit) as exc:
        serve_module._ensure_loopback("0.0.0.0")
    assert serve_module._ALLOW_REMOTE_ENV in str(exc.value)  # the message names the escape hatch


def test_non_loopback_bind_allowed_with_env_override(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv(serve_module._ALLOW_REMOTE_ENV, "1")
    serve_module._ensure_loopback("0.0.0.0")  # must not raise


# ---------------------------------------------------------------- setup block


def test_snapshot_carries_the_setup_block():
    setup = {"version": 1, "generated_at": "x", "problems": 2, "sections": []}
    snap = build_snapshot(_fake_usages(), _now(), [], setup=setup)
    assert snap["version"] == 6
    assert snap["setup"] == setup


def test_setup_is_null_when_the_question_could_not_be_asked():
    """None is not "healthy". It has to reach the app as null so the card can say
    it does not know, instead of showing an all-clear nobody established."""
    snap = build_snapshot(_fake_usages(), _now(), [], setup=None)
    assert "setup" in snap and snap["setup"] is None


def test_a_non_serializable_setup_block_degrades_to_null():
    """The block comes from another repo's script. Whatever it hands back must
    not be able to take the snapshot write down with it."""
    snap = build_snapshot(_fake_usages(), _now(), [], setup={"sections": {1, 2}})
    assert snap["setup"] is None
    json.dumps(snap)  # must not raise


def test_daemon_polls_setup_and_folds_it_in(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    setup = {"version": 1, "generated_at": "x", "problems": 0, "sections": []}
    monkeypatch.setattr(serve_module, "collect_setup", lambda: setup)
    daemon = HudDaemon(cache_path=tmp_path / "hud.json")
    daemon.poll_setup_once()
    assert daemon.snapshot()["setup"] == setup


def test_a_failed_setup_poll_clears_the_block_rather_than_keeping_the_last_good_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Setup health is a claim about right now. Holding yesterday's all-clear
    while the check is unavailable is exactly the false green this must avoid."""
    good = {"version": 1, "generated_at": "x", "problems": 0, "sections": []}
    answers = [good, None]
    monkeypatch.setattr(serve_module, "collect_setup", lambda: answers.pop(0))
    daemon = HudDaemon(cache_path=tmp_path / "hud.json")
    daemon.poll_setup_once()
    assert daemon.snapshot()["setup"] == good
    daemon.poll_setup_once()
    assert daemon.snapshot()["setup"] is None


# ---------------------------------------------------------------- decisions block


def test_decisions_are_null_before_the_first_poll():
    snap = build_snapshot(_fake_usages(), _now(), [])
    assert "decisions" in snap and snap["decisions"] is None


def test_daemon_polls_decisions_and_folds_each_answer_in(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Each poll replaces the block, so a page that went down a minute ago
    never shows the count it had before."""
    waiting = {"count": 2, "oldest": [{"title": "Pick a name", "type": None, "session": "s"}], "state": "ok"}
    down = {"count": 0, "oldest": [], "state": "page_down", "problem_code": "not_running",
            "fix": "start it", "fix_command": "corepack pnpm start"}
    answers = [waiting, down]
    monkeypatch.setattr(serve_module, "collect_decisions", lambda: answers.pop(0))
    daemon = HudDaemon(cache_path=tmp_path / "hud.json")
    daemon.poll_decisions_once()
    assert daemon.snapshot()["decisions"] == waiting
    daemon.poll_decisions_once()
    assert daemon.snapshot()["decisions"] == down


# ---------------------------------------------------------------- freshness


def test_a_reading_carries_when_it_was_true():
    """Not when the snapshot was built. Claude is re-read every few minutes, but
    Codex is only as fresh as your last Codex turn."""
    read_at = _now() - timedelta(days=3)
    usage = _codex_usage(read_at=read_at)
    sub = build_snapshot([usage], _now(), [])["subscriptions"][0]
    assert sub["read_at"] == read_at.isoformat()


def test_a_reading_with_no_timestamp_says_so_rather_than_guessing():
    sub = build_snapshot([_claude_usage()], _now(), [])["subscriptions"][0]
    assert sub["read_at"] is None


def test_the_fresher_of_two_trees_on_one_org_wins(tmp_path: Path):
    """Both readings are equally trustworthy, so the tiebreak is recency: the
    other tree may have been polled minutes ago."""
    write_claude_tree(tmp_path, ".claude", org_uuid=TEAM_ORG,
                      org_name="CarePilot", org_type="claude_team")
    write_claude_tree(tmp_path, ".claude-work", org_uuid=TEAM_ORG,
                      org_name="CarePilot", org_type="claude_team")
    profiles = claude_profiles(home=tmp_path)
    older, newer = _now() - timedelta(minutes=30), _now()

    usages = [
        _claude_usage(config_dir=str(profiles[0].config_dir), read_at=older),
        _claude_usage(config_dir=str(profiles[1].config_dir), read_at=newer),
    ]
    snap = build_snapshot(usages, _now(), [], profiles=profiles)
    assert len(snap["subscriptions"]) == 1
    assert snap["subscriptions"][0]["read_at"] == newer.isoformat()


# ---------------------------------------------------------------- swap block


def _swap_block(**accounts_by_org) -> dict:
    """A collector-shaped swap block: subscription_id still unresolved."""
    return {
        "active_slot": 1,
        "accounts": [
            {"slot": i + 1, "alias": alias, "email": f"{alias}@x.com",
             "organization_uuid": org, "subscription_id": None, "active": i == 0}
            for i, (alias, org) in enumerate(accounts_by_org.items())
        ],
        "auto": {"running": True, "threshold": 90},
    }


def test_swap_accounts_resolve_to_subscriptions_by_organization(tmp_path: Path):
    write_claude_tree(tmp_path, ".claude", org_uuid=TEAM_ORG,
                      org_name="CarePilot", org_type="claude_team")
    write_claude_tree(tmp_path, ".claude-personal", org_uuid=MAX_ORG,
                      org_name="a@home.com", org_type="claude_max")
    profiles = claude_profiles(home=tmp_path)

    swap = _swap_block(work=TEAM_ORG, personal=MAX_ORG)
    snap = build_snapshot(_fake_usages(), _now(), [], profiles=profiles, swap=swap)
    by_alias = {a["alias"]: a for a in snap["swap"]["accounts"]}
    assert by_alias["work"]["subscription_id"] == "claude-team"
    assert by_alias["personal"]["subscription_id"] == "claude-max"
    assert snap["swap"]["active_slot"] == 1
    assert snap["swap"]["auto"] == {"running": True, "threshold": 90}


def test_a_swap_account_with_no_matching_org_stays_unattributed(tmp_path: Path):
    """An account whose organization is not signed in on this machine must keep
    a null subscription_id rather than being guessed onto someone else's pod."""
    write_claude_tree(tmp_path, ".claude", org_uuid=TEAM_ORG,
                      org_name="CarePilot", org_type="claude_team")
    profiles = claude_profiles(home=tmp_path)

    swap = _swap_block(work=TEAM_ORG, stranger="org-nobody-here")
    snap = build_snapshot(_fake_usages(), _now(), [], profiles=profiles, swap=swap)
    by_alias = {a["alias"]: a for a in snap["swap"]["accounts"]}
    assert by_alias["work"]["subscription_id"] == "claude-team"
    assert by_alias["stranger"]["subscription_id"] is None


def test_swap_is_null_when_the_question_could_not_be_asked():
    snap = build_snapshot(_fake_usages(), _now(), [], swap=None)
    assert "swap" in snap and snap["swap"] is None


def test_daemon_polls_swap_and_clears_it_on_a_failed_ask(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """The block's whole claim is which account is billing right now, so a
    failed poll writes null through rather than holding the last good answer."""
    good = _swap_block(work=TEAM_ORG)
    answers = [good, None]
    monkeypatch.setattr(serve_module, "collect_swap", lambda: answers.pop(0))
    daemon = HudDaemon(cache_path=tmp_path / "hud.json")
    daemon.poll_swap_once()
    assert daemon.snapshot()["swap"]["active_slot"] == 1
    daemon.poll_swap_once()
    assert daemon.snapshot()["swap"] is None


def test_a_cswap_switch_wakes_the_usage_poll(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Which tree belongs to which account is re-read on the usage poll. A
    switch must not leave the old account marked active until that poll."""
    before = _swap_block(work=TEAM_ORG, personal=MAX_ORG)
    after = {**before, "active_slot": 2}
    answers = [before, before, after]
    monkeypatch.setattr(serve_module, "collect_swap", lambda: answers.pop(0))
    daemon = HudDaemon(cache_path=tmp_path / "hud.json")

    daemon.poll_swap_once()
    daemon.poll_swap_once()
    assert not daemon._usage_due.is_set()
    daemon.poll_swap_once()
    assert daemon._usage_due.is_set()


def test_a_woken_usage_loop_polls_before_its_interval(tmp_path: Path):
    daemon = HudDaemon(cache_path=tmp_path / "hud.json")
    polled = threading.Semaphore(0)
    thread = threading.Thread(
        target=daemon._loop, args=(polled.release, 3600.0, daemon._usage_due), daemon=True)
    thread.start()
    assert polled.acquire(timeout=5)

    daemon._usage_due.set()
    assert polled.acquire(timeout=5)

    daemon.stop()
    thread.join(timeout=5)
    assert not thread.is_alive()


# ----------------------------------------------- which account is paying now


def _swapped(tmp_path: Path, active_org: str):
    """A cswap machine: `~/.claude` holds whichever account is signed in, and
    every account keeps a session profile so none of them drop off the card."""
    is_max = active_org == MAX_ORG
    write_claude_tree(tmp_path, ".claude", org_uuid=active_org,
                      org_name="joseph@carepilot.com" if is_max else "CarePilot",
                      org_type="claude_max" if is_max else "claude_team")
    write_cswap_store(tmp_path, [
        {"num": 1, "org_uuid": MAX_ORG, "org_name": "joseph@carepilot.com",
         "org_type": "claude_max", "alias": "personal"},
        {"num": 2, "org_uuid": TEAM_ORG, "org_name": "CarePilot",
         "org_type": "claude_team", "alias": "team"},
    ], active=1 if is_max else 2)
    profiles = claude_profiles(home=tmp_path)
    # Each reading has to report the plan its own profile holds. A reading whose
    # credential contradicts the tree is treated as the tree being out of date
    # (see _reconciled), so a fixture that gets this wrong tests that path
    # instead of this one.
    usages = [
        _claude_usage(config_dir=str(p.config_dir), plan=p.org.plan)
        for p in profiles
    ]
    return build_snapshot(usages, _now(), [], profiles=profiles)


def test_snapshot_marks_the_account_that_is_currently_paying(tmp_path: Path):
    snap = _swapped(tmp_path, MAX_ORG)
    assert {s["id"]: s["active"] for s in snap["subscriptions"]} == {
        "claude-max": True, "claude-team": False}


def test_the_active_mark_moves_with_the_swap(tmp_path: Path):
    """The whole point of putting it on the card: after cswap switches, the HUD
    has to say so, or it is reporting last hour's billing."""
    snap = _swapped(tmp_path, TEAM_ORG)
    assert {s["id"]: s["active"] for s in snap["subscriptions"]} == {
        "claude-max": False, "claude-team": True}


def test_both_claude_plans_stay_on_the_card_after_a_swap(tmp_path: Path):
    """Swapping must not make the other plan's quota disappear."""
    snap = _swapped(tmp_path, TEAM_ORG)
    assert sorted(s["id"] for s in snap["subscriptions"]) == ["claude-max", "claude-team"]


def test_codex_is_always_its_own_active_account(tmp_path: Path):
    """Codex has one login and no switcher, so whatever it holds is what a
    session spends."""
    snap = build_snapshot([_codex_usage()], _now(), [])
    assert snap["subscriptions"][0]["active"] is True


def test_an_unattributed_reading_is_never_marked_active(tmp_path: Path):
    """A reading we cannot tie to a tree cannot be shown to be the live account,
    and guessing would put the mark on the wrong plan."""
    snap = build_snapshot([_claude_usage()], _now(), [])
    assert snap["subscriptions"][0]["active"] is False
