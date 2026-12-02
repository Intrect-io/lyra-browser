"""scripts/measure_tree_latency.py: its pages and its record, checked without a browser."""

from __future__ import annotations

import hashlib
import json
import sys
import urllib.error
import urllib.request
from html.parser import HTMLParser
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts"))
import measure_tree_latency as mtl  # noqa: E402


class _Count(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.tags: dict[str, int] = {}

    def handle_starttag(self, tag: str, attrs: list) -> None:
        self.tags[tag] = self.tags.get(tag, 0) + 1


@pytest.mark.parametrize("cards", [0, 1, 100])
def test_a_page_holds_four_actionable_things_per_card_under_the_nav_bar(cards):
    parsed = _Count()
    parsed.feed(mtl.card_page(cards))
    tags = parsed.tags
    assert tags.get("a", 0) == mtl.NAV_LINKS + cards
    assert tags.get("button", 0) == cards
    assert tags.get("input", 0) == cards
    assert tags.get("h3", 0) == cards
    assert mtl.expected_elements(cards) == mtl.NAV_LINKS + 4 * cards


def test_the_default_sizes_reach_the_sizes_the_record_needs():
    sizes = [mtl.expected_elements(c) for c in mtl.DEFAULT_CARDS]
    assert len(set(mtl.DEFAULT_CARDS)) == len(mtl.DEFAULT_CARDS) >= 3
    assert sum(size >= 2000 for size in sizes) >= 2
    assert max(sizes) >= 5000


def test_the_loopback_server_serves_a_page_per_size_and_nothing_else():
    server, base = mtl.serve()
    try:
        with urllib.request.urlopen(f"{base}3", timeout=5) as reply:
            assert reply.status == 200
            assert reply.read().decode("utf-8") == mtl.card_page(3)
        with pytest.raises(urllib.error.HTTPError) as missing:
            urllib.request.urlopen(f"{base}favicon.ico", timeout=5)
        assert missing.value.code == 404
    finally:
        server.shutdown()


def test_summarize_reports_median_min_size_and_hash():
    text = 'aria-ref=e1 link "A" -> /a\naria-ref=e2 button "B"\n'
    out = mtl.summarize([0.3, 0.1, 0.2], [text] * 3)
    assert out == {
        "elements": 2,
        "chars": len(text),
        "median_s": 0.2,
        "min_s": 0.1,
        "text_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
    }


def test_summarize_refuses_reads_that_disagree():
    with pytest.raises(AssertionError, match="changed between reads"):
        mtl.summarize([0.1, 0.1], ["a\n", "b\n"])
    with pytest.raises(ValueError):
        mtl.summarize([0.1], [])


def test_the_record_has_the_format_and_no_home_path():
    page = {"cards": 1, "drivers": {d: mtl.summarize([0.1], ["x\n"]) for d in mtl.DRIVERS}}
    data = mtl.record(
        [page],
        reads=7,
        commit="abc123",
        chrome_version="Google Chrome 1.2.3",
        browsers={"native": "chrome", "playwright": str(Path.home() / "chrome")},
        date="2026-12-02",
    )
    text = mtl.to_json(data)
    assert str(Path.home()) not in text
    back = json.loads(text)
    assert back["date"] == "2026-12-02" and back["lyra_commit"] == "abc123"
    assert back["reads"] == 7 and back["chrome_version"] == "Google Chrome 1.2.3"
    assert set(back["pages"][0]["drivers"]) == {"native", "playwright"}
    assert set(back["pages"][0]["drivers"]["native"]) == {
        "elements",
        "chars",
        "median_s",
        "min_s",
        "text_sha256",
    }


def test_the_gate_runner_flag_is_accepted(monkeypatch):
    seen = {}

    async def fake_measure(cards, reads):
        seen["cards"], seen["reads"] = cards, reads
        return [], {}

    monkeypatch.setattr(mtl, "measure", fake_measure)
    assert mtl.main(["--headless-only", "--reads", "5", "--cards", "10,20,30"]) == 0
    assert seen == {"cards": (10, 20, 30), "reads": 5}
