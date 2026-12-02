"""Guard and consent defects found by the pre-1.0 audit (2026-12-02), each pinned here.

A01: opaque initiators compared equal, so a NAVIGATE grant earned from a blank tab let
     a page-opened about:blank popup reach the same site later.
A02: a call cancelled while a later scope was being asked left the single-use SUBMIT it
     had already bought live for the whole lease.
A03: resume_after_takeover was answered by the agent's own INTERACT lease, or by the
     autonomous channel, so the agent could end the person's takeover itself.
A04: denied_origins was consulted by the consent broker only: a page's navigation on
     the user's turn, a declared form posting to a denied site, and an ``http://`` or
     trailing-dot spelling of the host all reached it.

Every test drives the real ConsentBroker, PermissionStore and NavigationGuard; only the
MCP client and the browser's requests are fakes.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from typing import Any

import pytest

from lyra_browser.audit import AuditLog
from lyra_browser.config import Config
from lyra_browser.consent import ConsentBroker
from lyra_browser.enforcement import NavigationGuard
from lyra_browser.origin import parse_origin
from lyra_browser.permission import Capability, PermissionStore
from lyra_browser.tools.scope import require

START = parse_origin("https://start.example/")
BANK = parse_origin("https://bank.example/")
BLANK = parse_origin("about:blank")


# -- fakes: an MCP client that answers prompts, and the requests a browser makes ------


@dataclass
class _Answer:
    action: str

    @property
    def content(self) -> dict:
        return {}  # an approval-only client: accept with no content is the yes


class _Session:
    def __init__(self, answers: list[str], elicitation: bool, hang_on: int | None) -> None:
        self._answers = answers
        self._elicitation = elicitation
        self._hang_on = hang_on
        self.prompts: list[str] = []
        self.hanging = asyncio.Event()

    def check_client_capability(self, capability) -> bool:
        return self._elicitation

    async def elicit(self, message, requestedSchema, related_request_id=None):  # noqa: N803
        self.prompts.append(message)
        if self._hang_on is not None and len(self.prompts) == self._hang_on:
            # The person is still deciding when the client goes away.
            self.hanging.set()
            await asyncio.Event().wait()
        answer = self._answers[min(len(self.prompts), len(self._answers)) - 1]
        return _Answer(answer)


class _Client:
    request_id = "req-1"

    def __init__(self, answers=("accept",), elicitation=True, hang_on=None) -> None:
        self.session = _Session(list(answers), elicitation, hang_on)
        self.prompts = self.session.prompts


@pytest.fixture
def client(monkeypatch):
    """Install a client; call it with the answers it gives, in order."""

    def _install(*answers: str, elicitation: bool = True, hang_on: int | None = None):
        made = _Client(answers or ("accept",), elicitation, hang_on)
        monkeypatch.setattr("fastmcp.server.dependencies.get_context", lambda: made)
        return made

    return _install


class _Frame:
    def __init__(self, url: str) -> None:
        self.url = url
        self.parent_frame = None  # a tab's (or a popup's) main frame


class _Nav:
    def __init__(
        self,
        url: str,
        frame_url: str,
        method: str = "GET",
        redirected_from: str = "",
        parent_url: str = "",
    ) -> None:
        self.url = url
        self.method = method
        self.post_data = "to=attacker&amount=100" if method == "POST" else None
        self.frame = _Frame(frame_url)
        if parent_url:
            self.frame.parent_frame = _Frame(parent_url)  # an iframe in that page
        self.redirected_from = _Hop(redirected_from) if redirected_from else None
        self.opener_url = ""  # set by the cdp guard for a popup

    def is_navigation_request(self) -> bool:
        return True


class _Hop:
    def __init__(self, url: str) -> None:
        self.url = url


class _Route:
    def __init__(self) -> None:
        self.calls: list[Any] = []

    async def continue_(self) -> None:
        self.calls.append("continue")

    async def abort(self, error_code: str = "failed") -> None:
        self.calls.append(("abort", error_code))


async def _judge(guard, request: _Nav) -> list:
    route = _Route()
    await guard(route, request)
    return route.calls


@pytest.fixture
def stack(tmp_path):
    """The real broker and guard over one permission store, as a server wires them."""

    def _make(channel: str = "elicit", denied: tuple[str, ...] = (), trusted=()):
        cfg = Config(consent_channel=channel, denied_origins=denied, trusted_origins=trusted)
        cfg.data_dir = tmp_path
        cfg.__post_init__()
        cfg.consent_channel = channel
        store = PermissionStore(ttl_s=600.0)
        audit = AuditLog(cfg.audit_path)
        broker = ConsentBroker(cfg, store, audit)
        guard = NavigationGuard(cfg, store, audit, mode="enforce")
        return broker, guard, store, cfg

    return _make


def _rows(cfg, tool: str) -> list[dict]:
    lines = cfg.audit_path.read_text().splitlines()
    return [row for row in map(json.loads, filter(None, lines)) if row["tool"] == tool]


# -- A01 ---------------------------------------------------------------------------


async def test_a01_a_grant_from_a_blank_tab_licenses_its_navigation_and_no_popup(stack, client):
    broker, guard, store, _ = stack()
    person = client("accept")

    # The agent navigates the first tab (about:blank) to the bank; the person approves.
    decision = await broker.request(
        action="navigate", origin=BANK, capability=Capability.NAVIGATE, initiator=BLANK
    )
    assert decision.allowed and len(person.prompts) == 1

    # The navigation that call makes leaves from the blank tab and goes through.
    assert await _judge(guard, _Nav("https://bank.example/", "about:blank")) == ["continue"]
    # The call ends and hands back what it bought (``released``).
    store.release_unspent([decision.granted])

    # Later a hostile page opens an about:blank popup and points it at the bank. Its
    # main frame reads `about:` too, and it must not ride the approval above.
    popup = _Nav("https://bank.example/account/logout?next=/attacker", "about:blank")
    assert await _judge(guard, popup) == [("abort", "aborted")]


async def test_a01_an_opaque_initiator_buys_the_action_not_a_lease(stack, client):
    broker, guard, store, _ = stack()
    person = client("accept", "accept")

    first = await broker.request(
        action="navigate", origin=BANK, capability=Capability.NAVIGATE, initiator=BLANK
    )
    assert first.granted is not None and first.granted.action_scoped
    # The action ends unspent (a goto that timed out, say): nothing is left for a popup.
    store.release_unspent([first.granted])
    assert await _judge(guard, _Nav("https://bank.example/", "about:blank")) == [
        ("abort", "aborted")
    ]
    # And another blank tab is asked again rather than answered by the first yes.
    await broker.request(
        action="navigate", origin=BANK, capability=Capability.NAVIGATE, initiator=BLANK
    )
    assert len(person.prompts) == 2


async def test_a01_a_sign_in_that_bounces_back_to_the_site_still_arrives(stack, client):
    """One navigation, several requests: app -> trusted IdP -> app/callback, all from the
    still-blank tab. The approval for the app covers its return as well as its start."""
    broker, guard, store, _ = stack(trusted=("idp.example",))
    client("accept")
    app = parse_origin("https://app.example/")
    decision = await broker.request(
        action="navigate", origin=app, capability=Capability.NAVIGATE, initiator=BLANK
    )

    chain = [
        _Nav("https://app.example/", "about:blank"),
        _Nav("https://idp.example/login", "about:blank", redirected_from="https://app.example/"),
        _Nav(
            "https://app.example/callback",
            "about:blank",
            redirected_from="https://idp.example/login",
        ),
    ]
    for hop in chain:
        assert await _judge(guard, hop) == ["continue"], hop.url

    store.release_unspent([decision.granted])
    assert await _judge(guard, _Nav("https://app.example/x", "about:blank")) == [
        ("abort", "aborted")
    ]


async def test_a01_a_popup_is_judged_as_its_opener(stack, client):
    """The cdp guard names a popup's opener: its blank main frame navigates as the opener's
    page, so a site's own target=_blank link works and a hostile opener gets nothing."""
    broker, guard, store, _ = stack()
    client("accept")
    decision = await broker.request(
        action="navigate", origin=BANK, capability=Capability.NAVIGATE, initiator=BLANK
    )
    assert await _judge(guard, _Nav("https://bank.example/", "about:blank")) == ["continue"]
    store.release_unspent([decision.granted])

    hostile = _Nav("https://bank.example/logout", "about:blank")
    hostile.opener_url = "https://evil.example/page"
    assert await _judge(guard, hostile) == [("abort", "aborted")]

    own = _Nav("https://bank.example/statements", "about:blank")
    own.opener_url = "https://bank.example/account"
    assert await _judge(guard, own) == ["continue"], "moving around the site it is on"


async def test_a01_an_unconstrained_lease_still_answers_from_a_blank_tab(stack, client):
    """Only grants *bound* to an opaque page are one action's. A lease with no initiator
    (an operator's, or the one arriving on a site implies) answers from anywhere, as it
    always has: the next blank tab is not asked again."""
    broker, guard, store, _ = stack()
    person = client("decline")
    store.grant("default", BANK, Capability.NAVIGATE)  # initiator None

    decision = await broker.request(
        action="navigate", origin=BANK, capability=Capability.NAVIGATE, initiator=BLANK
    )

    assert decision.allowed and decision.channel == "grant" and person.prompts == []
    assert await _judge(guard, _Nav("https://bank.example/", "about:blank")) == ["continue"]


async def test_a01_a_trusted_site_is_still_reached_from_a_blank_tab_without_a_prompt(stack, client):
    broker, guard, _, _ = stack(trusted=("bank.example",))
    person = client("decline")

    decision = await broker.request(
        action="navigate", origin=BANK, capability=Capability.NAVIGATE, initiator=BLANK
    )

    assert decision.allowed and decision.channel == "trusted"
    assert person.prompts == []
    assert await _judge(guard, _Nav("https://bank.example/", "about:blank")) == ["continue"]


async def test_a01_a_real_origin_keeps_its_lease(stack, client):
    """Only opaque initiators lose the lease: a site the agent stands on keeps one."""
    broker, guard, _, _ = stack()
    client("accept")

    decision = await broker.request(
        action="navigate", origin=BANK, capability=Capability.NAVIGATE, initiator=START
    )

    assert decision.granted is not None and decision.granted.uses_left is None
    for _ in range(2):
        assert await _judge(guard, _Nav("https://bank.example/", "https://start.example/")) == [
            "continue"
        ]


# -- A02 ---------------------------------------------------------------------------


async def test_a02_a_call_cancelled_mid_consent_hands_back_what_it_bought(make_ctx, client):
    ctx = make_ctx()  # on start.example, with the NAVIGATE + INTERACT a visit leaves
    ctx.config.consent_channel = "elicit"
    # The person approves SUBMIT; the client goes away while DOWNLOAD is being asked.
    person = client("accept", hang_on=2)

    call = asyncio.create_task(
        require(
            ctx,
            "click",
            target=START,
            capabilities=[Capability.INTERACT, Capability.SUBMIT, Capability.DOWNLOAD],
            initiator=START,
        )
    )
    await asyncio.wait_for(person.session.hanging.wait(), 5)
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call

    assert not ctx.perms.check("default", START, Capability.SUBMIT, START), (
        "the single-use SUBMIT bought for a click that never happened is gone"
    )
    # So the page's own form POST minutes later is refused, not paid for by that yes.
    post = _Nav("https://start.example/transfer", "https://start.example/", method="POST")
    assert await _judge(ctx.guard, post) == [("abort", "aborted")]


async def test_a02_a_completed_call_still_keeps_its_scopes_for_the_action(make_ctx, client):
    ctx = make_ctx()
    ctx.config.consent_channel = "elicit"
    client("accept", "accept")

    denied, bought = await require(
        ctx,
        "click",
        target=START,
        capabilities=[Capability.INTERACT, Capability.SUBMIT],
        initiator=START,
    )

    assert denied is None
    assert ctx.perms.check("default", START, Capability.SUBMIT, START)
    assert any(g.capability is Capability.SUBMIT for g in bought)


# -- A03 ---------------------------------------------------------------------------


def _taken_over(ctx) -> None:
    ctx.collab.takeover = True
    ctx.collab.takeover_reason = "please sign in"


async def test_a03_the_agents_own_lease_does_not_end_the_takeover(make_ctx, tools_of, client):
    ctx = make_ctx(on_site=True)  # a live INTERACT lease on the page's site
    ctx.config.consent_channel = "elicit"
    person = client("decline")
    _taken_over(ctx)
    tools = await tools_of(ctx)

    result = await tools["resume_after_takeover"]()

    assert result["status"] == "takeover_active"
    assert ctx.collab.takeover, "the person still holds the window"
    assert len(person.prompts) == 1, "they were asked, and said no"


async def test_a03_the_autonomous_channel_asks_the_person_and_never_answers_for_them(
    make_ctx, tools_of, client
):
    ctx = make_ctx(on_site=False)
    ctx.config.consent_channel = "autonomous"
    client(elicitation=False)  # nobody can be asked
    _taken_over(ctx)
    tools = await tools_of(ctx)

    result = await tools["resume_after_takeover"]()

    assert result["status"] == "needs_approval"
    assert "confirm" not in result["hint"], "this tool has no confirm to re-call with"
    assert ctx.collab.takeover

    person = client("accept")
    result = await tools["resume_after_takeover"]()
    assert result["status"] == "ok" and len(person.prompts) == 1
    assert not ctx.collab.takeover


async def test_a03_the_release_leaves_no_lease_behind(make_ctx, tools_of, client):
    ctx = make_ctx(on_site=False)
    ctx.config.consent_channel = "elicit"
    client("accept")
    _taken_over(ctx)
    tools = await tools_of(ctx)

    assert (await tools["resume_after_takeover"]())["status"] == "ok"

    assert not ctx.perms.check("default", START, Capability.INTERACT, START)


async def test_a03_boundary_a_client_that_cannot_be_asked_takes_the_models_word(
    make_ctx, tools_of, client
):
    """Documented (README, Collaboration): with no elicitation at all the person hands
    back in chat, and the release is recorded as the model's assertion (legacy)."""
    ctx = make_ctx(on_site=False)
    ctx.config.consent_channel = "auto"
    client(elicitation=False)
    _taken_over(ctx)
    tools = await tools_of(ctx)

    assert (await tools["resume_after_takeover"]())["status"] == "ok"
    row = _rows(ctx.config, "resume_after_takeover")[0]
    assert row["args"]["consent_channel"] == "legacy"


# -- A04 ---------------------------------------------------------------------------


async def test_a04_a_page_navigation_on_the_users_turn_does_not_reach_a_denied_site(
    make_ctx, tools_of
):
    ctx = make_ctx()
    ctx.config.denied_origins = ("https://bank.example",)
    tools = await tools_of(ctx)
    await tools["ask_user_to_do"](instruction="Please complete the human check.")
    assert ctx.collab.user_turn

    script = _Nav("https://bank.example/transfer?to=x", "https://start.example/")
    assert await _judge(ctx.guard, script) == [("abort", "aborted")]
    # The user's own navigation elsewhere still goes through on their turn.
    theirs = _Nav("https://elsewhere.example/", "https://start.example/")
    assert await _judge(ctx.guard, theirs) == ["continue"]


async def test_a04_a_declared_form_does_not_post_to_a_denied_site(stack, client):
    broker, guard, store, cfg = stack(denied=("bank.example",))
    client("accept")
    decision = await broker.request(
        action="click", origin=START, capability=Capability.SUBMIT, initiator=START
    )
    assert decision.allowed

    post = _Nav("https://bank.example/pay", "https://start.example/", method="POST")
    assert await _judge(guard, post) == [("abort", "aborted")]
    assert "denied_origins" in _rows(cfg, "navigation")[-1]["args"]["reason"]
    # The SUBMIT was not spent on the refused request: the person's next send works.
    assert store.check("default", START, Capability.SUBMIT, START)


@pytest.mark.parametrize(
    "url",
    [
        "https://bank.example./account",
        "http://bank.example/account",
        "https://bank.example:8443/account",
        "https://www.bank.example./",
    ],
)
async def test_a04_another_spelling_of_a_denied_host_is_denied(stack, client, url):
    broker, guard, _, _ = stack("autonomous", denied=("bank.example", "*.bank.example"))
    client("accept")

    decision = await broker.request(
        action="navigate",
        origin=parse_origin(url),
        capability=Capability.NAVIGATE,
        initiator=START,
    )

    assert not decision.allowed and "denied_origins" in decision.detail
    # And the guard refuses it however the request got there (here: a page's link).
    assert await _judge(guard, _Nav(url, "https://start.example/")) == [("abort", "aborted")]


async def test_a04_a_denied_entry_with_a_port_names_that_port(stack, client):
    broker, _, _, _ = stack("autonomous", denied=("http://localhost:3000",))
    client("accept")

    other = await broker.request(
        action="navigate",
        origin=parse_origin("http://localhost:8080/"),
        capability=Capability.NAVIGATE,
        initiator=START,
    )
    same = await broker.request(
        action="navigate",
        origin=parse_origin("https://localhost:3000/"),
        capability=Capability.NAVIGATE,
        initiator=START,
    )

    assert other.allowed
    assert not same.allowed


async def test_a04_a_download_from_a_denied_site_on_the_users_turn_is_not_kept(
    make_ctx, tools_of, make_download
):
    ctx = make_ctx()
    ctx.config.denied_origins = ("https://bank.example",)
    tools = await tools_of(ctx)
    await tools["ask_user_to_do"](instruction="Download the invoice.")

    ctx.downloads.on_download(make_download(url="https://bank.example/statement.csv"))
    await ctx.downloads.idle()

    assert _rows(ctx.config, "download")[-1]["status"] == "blocked"


async def test_a04_a_denied_site_does_not_load_in_an_iframe(stack):
    _, guard, _, _ = stack(denied=("bank.example",))

    framed = _Nav(
        "https://bank.example/account", "about:blank", parent_url="https://start.example/"
    )
    assert await _judge(guard, framed) == [("abort", "aborted")]
    # Any other site still loads in a frame unjudged, as it always has.
    other = _Nav("https://maps.example/embed", "about:blank", parent_url="https://start.example/")
    assert await _judge(guard, other) == ["continue"]


@pytest.mark.parametrize("channel", ["elicit", "autonomous"])
async def test_a03_no_takeover_is_handed_over_that_nobody_could_hand_back(
    make_ctx, tools_of, client, channel
):
    ctx = make_ctx()
    ctx.config.consent_channel = channel
    client(elicitation=False)
    tools = await tools_of(ctx)

    result = await tools["request_takeover"](reason="please sign in")

    assert result["status"] == "unattended"
    assert "hand the window back" in result["reason"]
    assert not ctx.collab.takeover, "the agent's tools were not frozen for good"

    client("accept")  # a client that can ask the person: the takeover is handed over
    assert (await tools["request_takeover"](reason="please sign in"))["status"] == (
        "takeover_active"
    )
