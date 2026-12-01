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
