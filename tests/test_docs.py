"""The examples in the guides and basic_usage.py must run against the real API."""

import re
from pathlib import Path

import pytest

import quantbox
from quantbox.backtest import BacktestRunner
from quantbox.examples import basic_usage
from quantbox.examples.offline_demo import synthetic_market
from tests.test_backtest_accounting import StubSelector
from tests.test_data_integrity import FakeFutures

ROOT = Path(__file__).parent.parent
GUIDES = ["docs/guide.md", "docs/guide.ko.md"]


def python_blocks(path):
    return re.findall(r"```python\n(.*?)```", (ROOT / path).read_text(encoding="utf-8"), re.S)


def test_guides_have_the_same_code():
    strip = lambda block: re.sub(r"\s*#.*", "", block)
    en, ko = (list(map(strip, python_blocks(g))) for g in GUIDES)
    assert en == ko and len(en) >= 6


def test_guide_examples_run(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)  # caches and config folders go here
    monkeypatch.setattr("binance.client.Client", lambda **kwargs: FakeFutures())
    namespace = {}
    for block in python_blocks(GUIDES[0]):
        exec(compile(block, GUIDES[0], "exec"), namespace)
    assert namespace["klines"].keys() == {"BTCUSDT", "ETHUSDT"}
    assert namespace["engine_results"]["metrics"]["total_trades"] > 0
    assert namespace["grid"].best_metrics.total_trades > 0


@pytest.mark.parametrize("path", ["README.md", "README.ko.md", *GUIDES])
def test_named_classes_exist(path):
    names = set(re.findall(r"`([A-Z][a-z]+[A-Z]\w+)`", (ROOT / path).read_text(encoding="utf-8")))
    known = vars(quantbox).keys() | {
        n for m in ("core.config", "core.events", "core.execution", "strategy.filters", "utils.costs")
        for n in vars(__import__(f"quantbox.{m}", fromlist=["*"]))
    }
    assert names - known == set()


@pytest.mark.parametrize("example", [
    "example_basic_backtest", "example_with_filters", "example_optimization",
    "example_walk_forward", "example_analysis",
])
def test_basic_usage_examples_run(example, monkeypatch, tmp_path):
    from quantbox.optimization import optimizer

    monkeypatch.chdir(tmp_path)
    market = {s: df for s, df in synthetic_market(700).items() if s in ("AAAUSDT", "BBBUSDT")}
    monkeypatch.setattr(basic_usage, "load_market_data", lambda symbols, days: market)
    monkeypatch.setattr(BacktestRunner, "_default_selector",  # skips the slow statistics
                        lambda self: StubSelector(("AAAUSDT", "BBBUSDT")))
    # One generation is enough to show that the calls are right
    monkeypatch.setattr(optimizer, "range", lambda n: range(min(n, 1)) if n == 15 else range(n), raising=False)
    getattr(basic_usage, example)()
