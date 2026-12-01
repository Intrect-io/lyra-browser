"""Spaces: what one session holds, kept apart from every other's, and dropped together.

With spaces off (the only mode so far) the registry holds one space and the context's
perms, snapshots and collab are that space's own objects, so nothing about the single-
holder behaviour changes. These pin that, and that a space owns its state: two spaces
never share a grant store, a snapshot shelf or a user turn, and releasing one leaves the
other untouched.
"""

from __future__ import annotations

import json

from lyra_browser.approval import CollaborationState
from lyra_browser.compare import Snapshot, Snapshots
from lyra_browser.context import release_ownership
from lyra_browser.origin import parse_origin
from lyra_browser.permission import Capability, PermissionStore
from lyra_browser.spaces import Space, SpaceRegistry

SITE = parse_origin("https://shop.example/")


def _space(key: str | None = None) -> Space:
    return Space(
        perms=PermissionStore(ttl_s=600),
        snapshots=Snapshots(),
        collab=CollaborationState(require_approval=True),
        key=key,
    )


def _snap(space: Space, name: str) -> None:
    space.snapshots.put(
        Snapshot(
            name=name,
            png=b"\x89PNG",
            scale=1.0,
            viewport=(800.0, 600.0),
            scroll=(0.0, 0.0),
            url="https://shop.example/",
            taken_at=0.0,
        )
    )


def test_two_spaces_hold_nothing_in_common():
    a, b = _space("a"), _space("b")
    assert a.perms is not b.perms
    assert a.snapshots is not b.snapshots
    assert a.collab is not b.collab

    a.perms.grant("a", SITE, Capability.NAVIGATE)
    a.collab.hand_to_user()
    _snap(a, "before")

    assert not b.perms.check("b", SITE, Capability.NAVIGATE)
    assert not b.perms.check("a", SITE, Capability.NAVIGATE), "a grant never crosses spaces"
    assert b.collab.user_turn is False
    assert b.snapshots.names() == []


def test_releasing_a_space_drops_only_its_own():
    a, b = _space("a"), _space("b")
    for space in (a, b):
        space.perms.grant(space.key, SITE, Capability.NAVIGATE)
        space.collab.hand_to_user()
        _snap(space, "before")

    a.release()

    assert not a.perms.check("a", SITE, Capability.NAVIGATE)
    assert a.collab.user_turn is False
    assert a.snapshots.names() == []
    assert b.perms.check("b", SITE, Capability.NAVIGATE)
    assert b.collab.user_turn is True
    assert b.snapshots.names() == ["before"]


def test_with_spaces_off_there_is_one_space_and_it_is_the_contexts(make_ctx):
    ctx = make_ctx()
    assert isinstance(ctx.spaces, SpaceRegistry)
    assert len(ctx.spaces) == 1 and ctx.spaces.all() == [ctx.spaces.holder]
    holder = ctx.spaces.holder
    assert holder.perms is ctx.perms
    assert holder.snapshots is ctx.snapshots
    assert holder.collab is ctx.collab


def test_the_owner_and_its_idle_timer_are_the_holders_space(make_ctx):
    ctx = make_ctx()
    ctx.owner_session = "s1"
    ctx.owner_seen_at = 123.0
    assert (ctx.spaces.holder.key, ctx.spaces.holder.seen_at) == ("s1", 123.0)
    ctx.spaces.holder.key = "s2"
    assert ctx.owner_session == "s2"


async def test_release_ownership_releases_the_holders_space(make_ctx):
    ctx = make_ctx()
    ctx.owner_session = "s1"
    holder = ctx.spaces.holder
    holder.collab.hand_to_user()
    _snap(holder, "before")
    assert ctx.perms.check("default", parse_origin("https://start.example/"), Capability.INTERACT)

    await release_ownership(ctx, close=False)

    assert ctx.owner_session is None
    assert holder.collab.user_turn is False
    assert holder.snapshots.names() == []
    assert not ctx.perms.check(
        "default", parse_origin("https://start.example/"), Capability.INTERACT
    )


def test_audit_rows_keep_their_shape_until_a_space_is_tagged(make_ctx):
    ctx = make_ctx()
    ctx.audit.record("click", {"selector": "#a"})
    ctx.spaces.holder.tag = "s-a"
    ctx.audit.record("click", {"selector": "#b"})
    rows = [json.loads(line) for line in ctx.config.audit_path.read_text().splitlines()]
    assert "space" not in rows[0]
    assert rows[1]["space"] == "s-a"


# ---- spaces on ------------------------------------------------------------------------

from lyra_browser.audit import AuditLog  # noqa: E402
from lyra_browser.config import Config  # noqa: E402
from lyra_browser.enforcement import NavigationGuard  # noqa: E402
from lyra_browser.spaces import CALLER  # noqa: E402

EXAMPLE = parse_origin("https://example.com/")


class _Frame:
    def __init__(self, url: str) -> None:
        self.url = url
        self.parent_frame = None


class _Paused:
    """What the cdp sidecar hands the guard: a request with the target it came from."""

    def __init__(self, target_id: str, url: str = "https://elsewhere.example/") -> None:
        self.target_id = target_id
        self.url = url
        self.method = "GET"
        self.post_data = None
        self.redirected_from = None

    def is_navigation_request(self) -> bool:
        return True

    @property
    def frame(self) -> _Frame:
        return _Frame("https://example.com/")


def _registry() -> SpaceRegistry:
    holder = Space(
        perms=PermissionStore(ttl_s=600),
        snapshots=Snapshots(),
        collab=CollaborationState(require_approval=True),
    )
    return SpaceRegistry(holder, concurrent=True)


def _guarded(tmp_path, consent: str = "auto"):
    cfg = Config(consent_channel=consent)
    cfg.data_dir = tmp_path
    cfg.__post_init__()
    spaces = _registry()
    guard = NavigationGuard(
        cfg,
        spaces.holder.perms,
        AuditLog(cfg.audit_path),
        mode="enforce",
        collab=spaces.holder.collab,
    )
    guard.key_of = lambda request: spaces.owner_of_target(getattr(request, "target_id", ""))
    guard.target_attached = spaces.inherit_target
    guard.collab_of = spaces.collab_of
    return spaces, guard, cfg


def test_spaces_on_share_one_grants_store_and_release_only_their_own():
    spaces = _registry()
    a, b = spaces.get_or_create("a"), spaces.get_or_create("b")
    assert spaces.all() == [a, b] and a is spaces.get_or_create("a")
    assert a.perms is b.perms and a.snapshots is not b.snapshots
    a.perms.grant("a", SITE, Capability.NAVIGATE)
    b.perms.grant("b", SITE, Capability.NAVIGATE)
    a.release()
    assert not a.perms.check("a", SITE, Capability.NAVIGATE)
    assert b.perms.check("b", SITE, Capability.NAVIGATE), "b's grant survives a's release"
    assert a.tag != b.tag and (a.tag or "").startswith("s-"), "a label, never the session id"


def test_a_popup_and_an_iframe_inherit_their_owner_at_attach():
    spaces = _registry()
    a = spaces.get_or_create("a")
    spaces.assign_target("T-a", a)
    assert spaces.inherit_target("T-popup", "T-a") == "a"
    assert spaces.inherit_target("T-frame", "T-popup") == "a"
    assert spaces.inherit_target("T-user", None) is None
    assert spaces.inherit_target("T-orphan", "T-unknown") is None
    assert {"T-a", "T-popup", "T-frame"} <= a.targets
    spaces.remove(a)
    assert spaces.owner_of_target("T-popup") is None


def test_the_guard_judges_a_request_by_the_owner_of_its_tab(tmp_path):
    spaces, guard, cfg = _guarded(tmp_path)
    a, b = spaces.get_or_create("a"), spaces.get_or_create("b")
    spaces.assign_target("T-a", a)
    spaces.assign_target("T-b", b)
    target = parse_origin("https://elsewhere.example/")
    a.perms.grant("a", target, Capability.NAVIGATE)
    guard.session_key = "b"  # "whoever called last" must not matter

    assert guard.decide(_Paused("T-a")) is True
    assert guard.decide(_Paused("T-b")) is False
    rows = [json.loads(line) for line in cfg.audit_path.read_text().splitlines()]
    assert [r["args"]["space"] for r in rows] == [a.tag, b.tag]


def test_a_request_no_space_owns_is_refused_even_on_the_autonomous_channel(tmp_path):
    spaces, guard, cfg = _guarded(tmp_path, consent="autonomous")
    a = spaces.get_or_create("a")
    a.perms.grant("a", parse_origin("https://elsewhere.example/"), Capability.NAVIGATE)

    assert guard.decide(_Paused("T-nobody")) is False
    row = json.loads(cfg.audit_path.read_text().splitlines()[-1])
    assert row["status"] == "unattributed" and row["args"]["space"] == "(none)"
    assert not a.perms.check(
        "\x00nobody", parse_origin("https://elsewhere.example/"), Capability.NAVIGATE
    )


def test_refusals_are_counted_per_space(tmp_path):
    spaces, guard, _cfg = _guarded(tmp_path)
    a, b = spaces.get_or_create("a"), spaces.get_or_create("b")
    spaces.assign_target("T-a", a)
    spaces.assign_target("T-b", b)
    guard.decide(_Paused("T-b"))
    token = CALLER.set("a")
    try:
        assert guard.refusals == 0, "b's refusal is not a's"
    finally:
        CALLER.reset(token)
    token = CALLER.set("b")
    try:
        assert guard.refusals == 1
    finally:
        CALLER.reset(token)


def test_the_users_turn_does_not_wave_through_a_space(tmp_path):
    spaces, guard, _cfg = _guarded(tmp_path)
    b = spaces.get_or_create("b")
    spaces.assign_target("T-b", b)
    spaces.holder.collab.hand_to_user()
    assert guard.decide(_Paused("T-b")) is False


def _spaces_ctx(tmp_path, page):
    from conftest import FakeSession
    from lyra_browser.context import ServerContext

    cfg = Config(spaces=True, headless=False)
    cfg.data_dir = tmp_path
    cfg.__post_init__()
    return ServerContext(
        config=cfg,
        session=FakeSession(page),
        audit=AuditLog(cfg.audit_path),
        collab=CollaborationState(require_approval=True),
    )


async def test_a_call_with_no_space_reads_an_empty_log(tmp_path, page, tools_of):
    """The log is read per space (test_spaces_devtools.py): no space, no entries."""
    ctx = _spaces_ctx(tmp_path, page)
    assert ctx.config.guard_backend == "cdp", "spaces take the cdp guard"
    tools = await tools_of(ctx)
    for name in ("console_messages", "network_requests", "export_har"):
        result = await tools[name]()
        assert result["status"] in ("ok", "console_off"), (name, result)
        assert not result.get("entries"), (name, result)


def test_each_space_has_its_own_takeover_and_user_turn(tmp_path, page):
    ctx = _spaces_ctx(tmp_path, page)
    a, b = ctx.spaces.get_or_create("a"), ctx.spaces.get_or_create("b")
    assert a.collab is not b.collab
    token = CALLER.set("a")
    try:
        ctx.collab.hand_to_user()
        ctx.collab.takeover = True
    finally:
        CALLER.reset(token)
    token = CALLER.set("b")
    try:
        assert ctx.collab.user_turn is False and ctx.collab.takeover is False
        ctx.collab.assert_agent_may_act()  # b is not stood down by a's takeover
    finally:
        CALLER.reset(token)
    assert a.collab.user_turn is True and a.collab.takeover is True
    assert ctx.collab.user_turn is False, "outside a call, no turn is open"


def test_the_users_turn_waves_through_only_its_own_spaces_tabs(tmp_path, page):
    ctx = _spaces_ctx(tmp_path, page)
    a, b = ctx.spaces.get_or_create("a"), ctx.spaces.get_or_create("b")
    ctx.spaces.assign_target("T-a", a)
    ctx.spaces.assign_target("T-b", b)
    ctx.guard._mode = "enforce"
    a.collab.hand_to_user()
    assert ctx.guard.decide(_Paused("T-a")) is True, "the user, in a's window, is let through"
    assert ctx.guard.decide(_Paused("T-b")) is False, "b's tab is still judged by b's grants"
    rows = [json.loads(x) for x in ctx.config.audit_path.read_text().splitlines()]
    assert [r["status"] for r in rows if r["tool"] == "navigation"] == ["user_driven", "denied"]


def test_server_instructions_mention_spaces_only_with_them_and_stay_under_4096():
    from lyra_browser.server import instructions_for

    for spaces in (False, True):
        for client in ("generic", "hermes", "remote", "claude-code"):
            for headless in (True, False):
                text = instructions_for(Config(client=client, spaces=spaces, headless=headless))
                assert ("spaces" in text) is spaces, (client, headless)
                assert ("session_conflict" in text) is not spaces
                assert len(text) < 4096, (spaces, client, headless, len(text))
