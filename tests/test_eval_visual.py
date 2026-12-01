"""The visual eval's oracle: what counts as solving each task, without a browser.

The real-browser self-test (``scripts/eval_visual.py --brain scripted``) plays every task
right and wrong through Chrome; these pin the scoring rules and the control endpoints'
token, so a refactor of the site cannot quietly start accepting wrong answers.
"""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from eval_visual_site import GOALS, TASKS, EvalSite, serve  # noqa: E402


def test_there_are_at_least_eight_tasks_each_with_a_goal():
    assert len(TASKS) >= 8
    assert all(GOALS[t].strip() for t in TASKS)


def _right_and_wrong(site: EvalSite, task: str) -> tuple[list, list]:
    d = site.solution(task)
    if task == "canvas_target":
        return [("click", 0)], [("click", 1)]
    if task == "icon_toolbar":
        other = next(i for i in d["icons"] if i != "trash")
        return [("click", "trash")], [("click", other)]
    if task == "toast_code":
        return [("issued", "ABC234"), ("answer", "abc234")], [("issued", "ABC234"), ("answer", "X")]
    if task == "color_state":
        return [("done", "blue")], [("done", "red")]
    if task == "canvas_modal":
        return [("closed", True), ("continue", True)], [("continue", True)]
    if task == "chart_value":
        want = d["values"][d["months"].index("Mar")]
        return [("answer", str(want))], [("answer", str(want + 1))]
    if task == "layout_fault":
        return [("report", d["faulty"])], [("report", (d["faulty"] + 1) % 4)]
    if task == "changed_panel":
        return [("applied", True), ("pick", d["changed"])], [("pick", d["changed"])]
    raise KeyError(task)


@pytest.mark.parametrize("task", TASKS)
def test_the_oracle_accepts_the_right_answer_and_rejects_a_wrong_one(task):
    site = EvalSite(seed=3)
    right, wrong = _right_and_wrong(site, task)
    for kind, value in right:
        site.record(task, kind, value)
    assert site.result(task)["success"] is True
    site.reset(task)
    right, wrong = _right_and_wrong(site, task)
    for kind, value in wrong:
        site.record(task, kind, value)
    assert site.result(task)["success"] is False


@pytest.mark.parametrize("task", TASKS)
def test_the_page_does_not_carry_the_answer_as_text(task):
    site = EvalSite(seed=5)
    html = site.page(task)
    for word in ("trash", "green star", '"faulty"', '"changed"', '"values"', '"order"'):
        assert word not in html, (task, word)


def test_a_new_round_resets_the_score():
    site = EvalSite(seed=1)
    site.record("color_state", "done", "blue")
    assert site.result("color_state")["success"]
    site.reset("color_state")
    assert site.result("color_state") == {"success": False, "events": []}
    assert site.solution("color_state")["order"][0] != "blue"


def test_control_endpoints_need_the_token():
    site = EvalSite(seed=2)
    server = serve(site)
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        with pytest.raises(urllib.error.HTTPError) as err:
            urllib.request.urlopen(f"{base}/api/chart_value/solution?token=guess", timeout=5)
        assert err.value.code == 403
        with urllib.request.urlopen(
            f"{base}/api/chart_value/solution?token={site.token}", timeout=5
        ) as r:
            assert "values" in json.loads(r.read())
        page = urllib.request.urlopen(f"{base}/task/chart_value", timeout=5).read().decode()
        assert "<canvas" in page
    finally:
        server.shutdown()
        server.server_close()


# ---- suite v2 -------------------------------------------------------------------------

from eval_flow_site import GOALS_FLOW, TASKS_FLOW, expected  # noqa: E402
from eval_visual_site import SUITES  # noqa: E402
from eval_visual_site_v2 import GOALS_V2, TASKS_V2  # noqa: E402


def _right_and_wrong_v2(site: EvalSite, task: str) -> tuple[list, list]:
    d = site.solution(task)
    if task in ("tiny_find", "tall_bar", "hover_tip"):
        n = len(d.get("codes") or d.get("heights") or d.get("tips"))
        return [("click", d["target"])], [("click", (d["target"] + 1) % n)]
    if task == "far_target":
        return [("click", 0)], [("click", 1)]
    if task == "regression":
        right = [("deployed", True), ("pick", d["changed"])]
        return right, [("pick", d["changed"])]  # picking without deploying is not seeing
    if task == "overlap":
        return [("report", d["covered"])], [("report", (d["covered"] + 1) % 4)]
    if task == "faint_text":
        return [("report", d["faint"])], [("report", (d["faint"] + 1) % 6)]
    if task == "misaligned":
        return [("click", d["off"])], [("click", (d["off"] + 1) % 36)]
    raise KeyError(task)


def test_suite_v2_has_eight_new_tasks_and_leaves_v1_alone():
    assert len(TASKS_V2) >= 8 and not set(TASKS_V2) & set(TASKS)
    assert SUITES == {"v1": TASKS, "v2": TASKS_V2, "flow": TASKS_FLOW}
    assert all(GOALS_V2[t].strip() for t in TASKS_V2)


@pytest.mark.parametrize("task", TASKS_V2)
def test_v2_oracle_accepts_the_right_answer_and_rejects_a_wrong_one(task):
    site = EvalSite(seed=4)
    right, _ = _right_and_wrong_v2(site, task)
    for kind, value in right:
        site.record(task, kind, value)
    assert site.result(task)["success"] is True
    site.reset(task)
    _, wrong = _right_and_wrong_v2(site, task)
    for kind, value in wrong:
        site.record(task, kind, value)
    assert site.result(task)["success"] is False


@pytest.mark.parametrize("seed", range(20))
def test_v2_rounds_have_one_answer(seed):
    site = EvalSite(seed=seed)
    tiny = site.solution("tiny_find")
    assert len(set(tiny["codes"])) == len(tiny["codes"]) == 48
    bars = site.solution("tall_bar")["heights"]
    assert bars.count(max(bars)) == 1 and sorted(bars)[-1] - sorted(bars)[-2] == 1


@pytest.mark.parametrize("task", TASKS_V2)
def test_v2_page_does_not_carry_the_answer_as_text(task):
    site = EvalSite(seed=6)
    html = site.page(task)
    d = site.solution(task)
    words = ["Archive", "hexagon", "purple", '"covered"', '"faint"', '"off"', '"changed"']
    if task == "tiny_find":
        words.append(d["codes"][d["target"]])
    if task == "far_target":
        # Its drawing code names shapes and colours (as v1's names 'green'); read_page never
        # shows a script, and the scripted self-test checks read_page itself.
        words = [w for w in words if w not in ("hexagon", "purple")]
    for word in words:
        assert word not in html, (task, word)


# ---- tool use per episode ---------------------------------------------------------------


def _eval_visual():
    import importlib

    return importlib.import_module("eval_visual")


def test_tool_use_counts_a_recorded_trace():
    """A Haiku episode of tiny_find (2026-11-18), trimmed to tool and seeing arguments."""
    path = Path(__file__).parent / "fixtures" / "eval_trace_tiny_find.json"
    trace = json.loads(path.read_text())
    tools, seeing = _eval_visual().tool_use(trace)
    assert tools["screenshot"] == 6 and tools["click"] == 2 and tools["navigate"] == 1
    assert seeing == {"region": 3, "name": 0, "compare_to": 0, "annotate": 0}


def test_tool_use_reads_step_objects_and_skips_blank_ones():
    from types import SimpleNamespace as Step

    trace = [
        Step(tool="screenshot", args={"name": "before"}),
        Step(tool="click", args=None),
        Step(tool="screenshot", args={"compare_to": "before", "annotate": False}),
        Step(tool="", args={}),
    ]
    tools, seeing = _eval_visual().tool_use(trace)
    assert tools == {"screenshot": 2, "click": 1}
    assert seeing == {"region": 0, "name": 1, "compare_to": 1, "annotate": 0}


def test_the_summary_counts_episodes_not_calls():
    episodes = [
        {"seeing": {"region": 3, "name": 0, "compare_to": 0, "annotate": 1}},
        {"seeing": {"region": 1, "name": 1, "compare_to": 0, "annotate": 0}},
        {},
    ]
    assert _eval_visual().tool_use_summary(episodes) == {
        "region": 2,
        "name": 1,
        "compare_to": 0,
        "annotate": 1,
    }


# ---- suite flow: multi-step work ----------------------------------------------------------


def _right_and_wrong_flow(site: EvalSite, task: str) -> tuple[list, list]:
    d = site.solution(task)
    if task == "flow_search":
        garden = next(
            p["id"] for p in d["products"] if p["name"] == "Blue Kettle" and p["cat"] == "Garden"
        )
        return [("add", d["target"])], [("add", garden), ("add", d["target"])]
    right = expected(task, d)
    if task == "flow_wizard":
        return [("final", {**right, "name": " Ada  Lovelace "})], [
            ("final", {**right, "plan": "Team"})
        ]
    if task == "flow_table":
        wrong = dict(right, Ken=d["roles"]["Ken"])
        return [("final", right)], [("final", wrong), ("final", right)]
    if task == "flow_settings":
        return [("final", right)], [("final", {**right, "online": True})]
    if task == "flow_iframe":
        return [("final", {**right, "street": "12 Harbour Road"})], [
            ("final", {**right, "country": "Iceland"})
        ]
    if task == "flow_cookie":
        off = {"analytics": False, "marketing": False}
        sub = {"email": "news@example.com", "topics": ["Releases"]}
        return [("consent", off), ("final", sub)], [("accept_all", True), ("final", sub)]
    if task == "flow_cart":
        return [("final", {"cart": {"desk-lamp": 3, "mug": 0}})], [
            ("final", {"cart": {"desk-lamp": 3, "floor-lamp": 1}})
        ]
    if task == "flow_validation":
        return [("rejected", "phone"), ("final", right)], [
            ("final", {**right, "slot": "Saturday 13:00-17:00"})
        ]
    raise KeyError(task)


def test_suite_flow_has_eight_tasks_of_its_own():
    assert len(TASKS_FLOW) >= 8
    assert not set(TASKS_FLOW) & (set(TASKS) | set(TASKS_V2))
    assert all(GOALS_FLOW[t].strip() for t in TASKS_FLOW)


@pytest.mark.parametrize("task", TASKS_FLOW)
def test_flow_oracle_accepts_the_right_answer_and_rejects_a_wrong_one(task):
    """A wrong first report is not undone by a right one after it."""
    site = EvalSite(seed=4)
    right, _ = _right_and_wrong_flow(site, task)
    for kind, value in right:
        site.record(task, kind, value)
    assert site.result(task)["success"] is True
    site.reset(task)
    _, wrong = _right_and_wrong_flow(site, task)
    for kind, value in wrong:
        site.record(task, kind, value)
    assert site.result(task)["success"] is False


def test_a_cookie_refusal_must_come_before_the_subscription():
    site = EvalSite(seed=4)
    sub = {"email": "news@example.com", "topics": ["Releases"]}
    site.record("flow_cookie", "consent", {"analytics": False, "marketing": True})
    site.record("flow_cookie", "final", sub)
    assert site.result("flow_cookie")["success"] is False


@pytest.mark.parametrize("seed", range(20))
def test_flow_search_has_one_answer_and_it_is_off_the_first_page(seed):
    d = EvalSite(seed=seed).solution("flow_search")
    exact = [p for p in d["products"] if p["name"] == "Blue Kettle" and p["cat"] == "Kitchen"]
    assert [p["id"] for p in exact] == [d["target"]]
    assert d["products"].index(exact[0]) >= 8, "page 1 of the unfiltered list has 8 rows"


# ---- calls per episode ------------------------------------------------------------------


def test_tool_calls_count_the_models_calls_not_the_steps_a_batch_ran():
    from types import SimpleNamespace as Step

    trace = [
        {"tool": "navigate", "system": True},
        {"tool": "read_page"},
        Step(tool="run_steps", batch=None, system=False),
        {"tool": "click", "batch": {"id": "b1", "index": 0}},
        {"tool": "type_text", "batch": {"id": "b1", "index": 1}},
        {"tool": "click", "batch": {"id": "b2", "index": 0}},
        {"tool": ""},
        Step(tool="screenshot", batch=None, system=False),
    ]
    # read_page, run_steps and screenshot: the batched steps ran inside the run_steps call.
    assert _eval_visual().tool_calls(trace) == 3


def test_server_env_reaches_each_episode_as_a_spec_field():
    """--server-env KEY=VAL: a uat run never reads the operator's env, so it rides the spec."""
    from eval_visual import spec_fields

    from lyra_browser.uat.spec import RunSpec

    assert spec_fields([]) == {}
    fields = spec_fields(["LYRA_BROWSER_STEPS_REPLY=full"])
    assert fields == {"steps_reply": "full"}
    assert "steps_reply" in RunSpec.model_fields
    for bad in ("LYRA_BROWSER_STEPS_REPLY=terse", "LYRA_BROWSER_SPACES=1", "nonsense"):
        with pytest.raises(SystemExit):
            spec_fields([bad])
