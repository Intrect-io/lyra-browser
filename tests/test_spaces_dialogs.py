"""With spaces on, native dialogs are answered and reported per space.

A dialog takes the space that owns the tab it was raised on: that space's armed answer
(while that space's call acts), else the default, and only that space hears of it. The
calls that arm, act and drain are the caller's. The real-browser half is in
scripts/verify_spaces_e2e.py.
"""

from __future__ import annotations

from conftest import FakeDialog
from lyra_browser.dialogs import DialogHandler

PAGE_A, PAGE_B, PAGE_USER = object(), object(), object()
OWNERS = {id(PAGE_A): "a", id(PAGE_B): "b"}


class _Caller:
    """Stands in for spaces.CALLER: whose call is running."""

    key: str | None = None

    def __call__(self) -> str | None:
        return self.key


def _handler() -> tuple[DialogHandler, _Caller]:
    handler = DialogHandler()
    caller = _Caller()
    handler.owner_of = lambda page: OWNERS.get(id(page))
    handler.caller = caller
    return handler, caller


def _confirm(page: object, message: str = "Delete this?") -> FakeDialog:
    return FakeDialog(message, type="confirm", page=page)


def test_a_spaces_armed_answer_answers_its_own_tabs_dialog():
    handler, caller = _handler()
    caller.key = "a"
    handler.arm(accept=True)
    handler.begin_call()
    with handler.acting():
        dialog = _confirm(PAGE_A)
        handler.handle(dialog)
    assert dialog.answers == [("accept", None)]
    assert [d["armed"] for d in handler.drain()] == [True]


def test_another_spaces_driving_call_neither_spends_nor_expires_it():
    """The interleaving: A arms, B drives (and raises a dialog), A's call still gets its yes."""
    handler, caller = _handler()
    caller.key = "a"
    handler.arm(accept=True)

    caller.key = "b"
    handler.begin_call()
    with handler.acting():
        theirs = _confirm(PAGE_B, "B's own")
        handler.handle(theirs)
    assert theirs.answers == [("dismiss",)], "B's dialog gets the default, not A's yes"

    caller.key = "a"
    handler.begin_call()
    with handler.acting():
        mine = _confirm(PAGE_A)
        handler.handle(mine)
    assert mine.answers == [("accept", None)], "A's armed answer survived B's call"


def test_a_dialog_on_a_spaces_tab_is_not_answered_by_whoever_is_acting():
    """B is acting with an armed yes when A's page raises a confirm: A's gets the default."""
    handler, caller = _handler()
    caller.key = "b"
    handler.arm(accept=True)
    handler.begin_call()
    with handler.acting():
        on_a = _confirm(PAGE_A)
        handler.handle(on_a)
        assert on_a.answers == [("dismiss",)]
        on_b = _confirm(PAGE_B)
        handler.handle(on_b)
        assert on_b.answers == [("accept", None)]


def test_each_space_hears_only_of_its_own_tabs_dialogs():
    handler, caller = _handler()
    handler.handle(FakeDialog("for A", page=PAGE_A))
    handler.handle(FakeDialog("for B", page=PAGE_B))
    handler.handle(FakeDialog("the user's", page=PAGE_USER))

    caller.key = "a"
    assert [d["message"] for d in handler.drain()] == ["for A"]
    caller.key = "b"
    assert [d["message"] for d in handler.drain()] == ["for B"]
    caller.key = "c"
    assert handler.drain() == [], "a tab no space owns is reported to nobody"


def test_a_tab_no_space_owns_gets_the_default_even_while_someone_acts_armed():
    handler, caller = _handler()
    caller.key = "a"
    handler.arm(accept=True)
    handler.begin_call()
    with handler.acting():
        users = _confirm(PAGE_USER)
        handler.handle(users)
    assert users.answers == [("dismiss",)]


def test_forgetting_a_space_drops_its_armed_answer_and_reports():
    handler, caller = _handler()
    caller.key = "a"
    handler.arm(accept=True)
    handler.handle(FakeDialog("left behind", page=PAGE_A))
    handler.forget("a")
    assert handler.drain() == []
    handler.begin_call()
    with handler.acting():
        dialog = _confirm(PAGE_A)
        handler.handle(dialog)
    assert dialog.answers == [("dismiss",)]


def test_spaces_off_is_one_lane_as_before():
    handler = DialogHandler()
    handler.arm(accept=True)
    handler.begin_call()
    with handler.acting():
        dialog = _confirm(PAGE_B)
        handler.handle(dialog)
    assert dialog.answers == [("accept", None)]
    assert [d["message"] for d in handler.drain()] == ["Delete this?"]
