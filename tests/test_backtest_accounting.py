"""Backtest results must agree with the trades that produced them."""

import numpy as np
import pandas as pd
import pytest

from quantbox.backtest.metrics import (
    calculate_metrics, calculate_monthly_returns, monte_carlo_analysis,
)
from quantbox.backtest.runner import BacktestConfig, BacktestRunner, run_simple_backtest
from quantbox.backtest.walk_forward import WalkForwardAnalysis
from quantbox.core.events import SignalType
from quantbox.core.timeline import build_timeline, infer_periods_per_year
from quantbox.examples.offline_demo import synthetic_market
from quantbox.optimization.optimizer import GridSearchOptimizer
from quantbox.strategy.filters import HurstFilter
from quantbox.strategy.pair_selector import PairCandidate, PairSelector
from quantbox.strategy.pair_strategy import PairTradingStrategy
from quantbox.utils.costs import create_binance_futures_costs

FORMATION, TRADING = 20, 10


class StubSelector:
    """Always trades the given pairs, without statistical tests."""

    def __init__(self, *pairs):
        self.pairs = pairs

    def select_pairs(self, data, progress=False):
        return [PairCandidate(a, b, passed=True) for a, b in self.pairs]

    def select_tradeable_pairs(self, candidates, **kwargs):
        return candidates


class ScriptedStrategy:
    """Emits the given signals at the given trading bar."""

    def __init__(self, script):
        self.script = script

    def reset(self):
        self.bar = -1

    def add_pair(self, *args):
        pass

    def on_bar(self, timestamp, data):
        self.bar += 1
        return self.script.get(self.bar)


def frame(prices, start="2024-01-01"):
    prices = np.asarray(prices, dtype=float)
    idx = pd.date_range(start, periods=len(prices), freq="h")
    return pd.DataFrame({c: prices for c in ("Open", "High", "Low", "Close")} | {"Volume": 1.0}, index=idx)


def flat(symbols="ABCD", bars=FORMATION + TRADING):
    return {s: frame([100.0] * bars) for s in symbols}


def sig(kind, pair="AB", hedge_ratio=1.0):
    return {"type": kind, "symbol1": pair[0], "symbol2": pair[1], "z_score": -2.5, "hedge_ratio": hedge_ratio}


def run(data, script, *pairs, **config):
    config = {"formation_periods": FORMATION, "trading_periods": TRADING, "max_pairs_per_window": 2} | config
    runner = BacktestRunner(BacktestConfig(**config))
    return runner.run_backtest(data, StubSelector(*(pairs or ("AB",))), ScriptedStrategy(script), progress=False)


OPEN, CLOSE = SignalType.LONG, SignalType.CLOSE_ALL


def test_every_signal_of_a_bar_is_traded():
    script = {0: [sig(OPEN, "AB"), sig(OPEN, "CD")], 4: [sig(CLOSE, "AB"), sig(CLOSE, "CD")]}
    trades = run(flat(), script, "AB", "CD")["trades"]
    assert sorted(trades["pair"]) == ["A/B", "C/D"]
    assert set(trades["exit_reason"]) == {"signal"}


@pytest.mark.parametrize("kind", [SignalType.EXIT_LONG, SignalType.EXIT_SHORT, SignalType.CLOSE_ALL])
def test_every_exit_signal_closes(kind):
    trades = run(flat(), {0: sig(OPEN), 4: sig(kind)})["trades"]
    assert trades["exit_reason"].tolist() == ["signal"]


def test_strategy_returns_all_pairs():
    strategy = PairTradingStrategy()
    rng = np.random.default_rng(0)
    base = 100 * np.exp(np.cumsum(rng.normal(0, 0.01, 60)))
    data = {s: frame(base * np.exp(rng.normal(0, 0.002, 60))) for s in "ABCD"}
    for a, b in ("AB", "CD"):
        strategy.initialize_pair(a, b, data[a], data[b])
    last = {s: df["Close"].iloc[-1] for s, df in data.items()}
    bar = {s: {"close": last[s] * (0.9 if s in "AC" else 1.0)} for s in data}
    signals = strategy.on_bar(data["A"].index[-1] + pd.Timedelta(hours=1), bar)
    assert [(s["symbol1"], s["type"]) for s in signals] == [("A", OPEN), ("C", OPEN)]


@pytest.mark.parametrize("kind, direction", [(SignalType.LONG, 1), (SignalType.SHORT, -1)])
@pytest.mark.parametrize("hedge_ratio", [0.5, 1.0, 3.0])
def test_costs_and_pnl_cover_both_legs(hedge_ratio, kind, direction):
    data = flat("AB")
    data["A"].iloc[FORMATION + 2:, :4] = 110.0
    script = {0: sig(kind, hedge_ratio=hedge_ratio), 5: sig(CLOSE, hedge_ratio=hedge_ratio)}
    results = run(data, script, trading_fee=0.001, slippage=0.0, initial_capital=2000.0)
    # 1000 USDT per pair, split 1 : h; 0.1% of 1000 on entry and on exit
    expected = direction * np.log(1.1) * 1000 / (1 + hedge_ratio) - 2.0
    assert results["trades"]["pnl"].item() == pytest.approx(expected)


@pytest.mark.parametrize("close_bar", [3, None])
def test_final_capital_equals_capital_plus_trades(close_bar):
    data = flat("AB")
    data["A"].iloc[FORMATION + 2:, :4] = 105.0
    script = {0: sig(OPEN)} | ({close_bar: sig(CLOSE)} if close_bar else {})
    results = run(data, script)
    assert len(results["trades"]) == 1
    assert results["metrics"].final_capital == pytest.approx(10000 + results["trades"]["pnl"].sum())
    assert results["equity_curve"].index.is_unique


def test_entry_cost_is_visible_while_the_position_is_open():
    equity = run(flat("AB"), {0: sig(OPEN), 5: sig(CLOSE)})["equity_curve"]["equity"]
    assert equity.iloc[0] < 10000


def test_bars_held_and_no_entry_on_the_last_bar():
    trades = run(flat("AB"), {1: sig(OPEN), 5: sig(CLOSE), 9: sig(OPEN)})["trades"]
    assert trades["bars_held"].tolist() == [4]


def test_pairs_are_chosen_without_seeing_the_trading_window():
    seen = []

    class Recorder(StubSelector):
        def select_pairs(self, data, progress=False):
            seen.append([df.index for df in data.values()])
            return super().select_pairs(data)

    class Strategy(ScriptedStrategy):
        def add_pair(self, candidate, data1, data2):
            seen.append([data1.index, data2.index])

        def on_bar(self, timestamp, data):
            assert max(index[-1] for call in seen for index in call) < timestamp
            traded.append(timestamp)

    traded = []
    data = flat("AB", bars=FORMATION + 2 * TRADING)
    config = BacktestConfig(formation_periods=FORMATION, trading_periods=TRADING)
    BacktestRunner(config).run_backtest(data, Recorder("AB"), Strategy({}), progress=False)
    assert traded == list(data["A"].index[FORMATION:])
    assert len(seen) == 4 and all(len(index) == FORMATION for call in seen for index in call)


@pytest.mark.parametrize("signal, z, bars, reason", [
    (1, -0.6, 1, ""), (1, -0.5, 1, "mean_reversion"), (1, -5.9, 1, ""), (1, -6.0, 1, "stop_loss"),
    (-1, 0.6, 1, ""), (-1, 0.5, 1, "mean_reversion"), (-1, 5.9, 1, ""), (-1, 6.0, 1, "stop_loss"),
    (1, -2.5, 9, ""), (1, -2.5, 10, "max_holding"),
])
def test_exit_rules(signal, z, bars, reason):
    strategy = PairTradingStrategy(
        config={"exit_zscore": 0.5, "stop_loss_zscore": 3.5, "max_holding_periods": 10})
    state = {"signal": signal, "entry_z_score": -2.5 * signal, "bars_held": bars}
    assert strategy.should_exit(z, state) == (bool(reason), reason)


def test_position_survives_a_gap_at_the_end_of_the_window():
    data = flat("AB")
    data["B"] = data["B"].iloc[:-1]
    trades = run(data, {0: sig(OPEN)})["trades"]
    assert trades["exit_reason"].tolist() == ["end_of_window"]


def test_idle_windows_are_part_of_the_equity_curve():
    data = synthetic_market(300)
    runner = BacktestRunner(BacktestConfig(formation_periods=100, trading_periods=50))
    selector = StubSelector()  # no pairs at all
    results = runner.run_backtest(data, selector, progress=False)
    assert len(results["equity_curve"]) == 200
    assert results["metrics"].final_capital == 10000


def test_no_window_keeps_the_initial_capital():
    assert run(flat("AB", bars=5), {})["metrics"].final_capital == 10000


def test_result_does_not_depend_on_symbol_order():
    data = flat("AB")
    late = {"Z": data["A"].iloc[-3:], **data}
    script = {0: sig(OPEN), 5: sig(CLOSE)}
    assert len(run(late, script)["trades"]) == len(run(data, script)["trades"]) == 1


def test_second_run_starts_clean():
    runner = BacktestRunner(BacktestConfig(formation_periods=FORMATION, trading_periods=TRADING))
    for _ in range(2):
        results = runner.run_backtest(
            flat("AB"), StubSelector("AB"), ScriptedStrategy({0: sig(OPEN), 5: sig(CLOSE)}), progress=False)
    assert results["pair_performance"]["num_trades"].tolist() == [1]


def test_default_selector_uses_the_config_limits():
    config = BacktestConfig(min_correlation=0.8, max_cointegration_pvalue=0.01)
    filters = {f.name: f for f in BacktestRunner(config)._default_selector().pipeline.filters}
    assert filters["correlation"].min_correlation == 0.8
    assert filters["cointegration"].max_pvalue == 0.01


def test_backtest_without_selector_trades():
    # Bars 480-768 of the demo market hold the window that opens a trade
    data = {s: df.iloc[:900] for s, df in synthetic_market().items() if s in ("AAAUSDT", "BBBUSDT")}
    results = run_simple_backtest(data, {"formation_periods": 240, "trading_periods": 48, "entry_zscore": 1.0})
    assert len(results["trades"]) > 0


# --- configuration ---------------------------------------------------------

def test_overlapping_trading_windows_are_refused():
    assert BacktestConfig(trading_periods=48).window_shift == 48
    with pytest.raises(ValueError):
        BacktestConfig(trading_periods=48, window_shift=24)


def test_sampled_bar_counts_become_integers():
    assert BacktestConfig(max_holding_periods=57.6).max_holding_periods == 58


# --- walk-forward and optimizer --------------------------------------------

def test_walk_forward_trades_out_of_sample_and_reruns_clean(monkeypatch):
    # The statistical filters are not the subject here and may reject every window
    monkeypatch.setattr(BacktestRunner, "_default_selector",
                        lambda self: StubSelector(("AAAUSDT", "BBBUSDT")))
    data = {s: df for s, df in synthetic_market(620).items() if s in ("AAAUSDT", "BBBUSDT")}
    bounds = {"entry_zscore": (1.0, 1.0), "formation_periods": (120, 120), "trading_periods": (24, 24)}
    wfa = WalkForwardAnalysis(train_periods=500, test_periods=120, step_periods=120, min_trades=1)
    seen = []

    def fixed_params(train_data, param_ranges):
        seen.append(len(next(iter(train_data.values()))))
        params = {k: low for k, (low, _) in param_ranges.items()}
        return params, wfa._test_params(train_data, params)

    for _ in range(2):
        results = wfa.run(data, bounds, optimization_func=fixed_params, progress=False)
    assert seen == [500, 500]
    assert results["summary"]["num_windows"] == 1
    window = results["raw_windows"][0]
    assert window.test_metrics.total_trades > 0


def test_walk_forward_ignores_parameters_with_too_few_trades(monkeypatch):
    wfa = WalkForwardAnalysis(min_trades=5)
    monkeypatch.setattr(BacktestRunner, "run_backtest", lambda self, data, progress: {
        "metrics": type("M", (), {"total_trades": 4, "sharpe_ratio": 9.0})()})
    assert wfa._default_optimize({}, {"entry_zscore": (1, 2)}) == (None, None)


def test_optimizer_can_be_reused(monkeypatch):
    optimizer = GridSearchOptimizer({"entry_zscore": (1.0, 2.0)}, param_steps={"entry_zscore": 2})
    monkeypatch.setattr(optimizer, "_evaluate", lambda params, data: (params["entry_zscore"], None))
    for _ in range(2):
        result = optimizer.optimize({}, progress=False)
    assert result.all_scores == [1.0, 2.0]


# --- metrics ---------------------------------------------------------------

def test_annualization_follows_the_bar_spacing():
    hourly = frame([1.0] * 5).index.tolist()
    assert infer_periods_per_year(hourly) == pytest.approx(8760)
    assert build_timeline({"A": frame([1, 2, 3]), "B": frame([1, 2, 3, 4])}) == hourly[:4]


def test_sortino_with_equal_losses():
    equity = pd.DataFrame({"equity": [100, 99, 101, 99.99, 102]})
    returns = equity["equity"].pct_change().dropna()
    expected = returns.mean() / np.sqrt((returns.clip(upper=0) ** 2).mean())
    assert calculate_metrics(equity, [], 100.0, periods_per_year=1).sortino_ratio == pytest.approx(expected)


def test_monthly_table_uses_real_months_and_compounds():
    idx = pd.to_datetime(["2024-06-01", "2024-06-30", "2024-07-31"])
    table = calculate_monthly_returns(pd.DataFrame({"equity": [100.0, 110.0, 121.0]}, index=idx))
    assert list(table.columns) == ["Jun", "Jul", "Year"]
    assert table.loc[2024].tolist() == pytest.approx([10.0, 10.0, 21.0])


def test_monte_carlo_final_capital_varies():
    trades = [type("T", (), {"pnl": p})() for p in (100, -50, -30, 10)]
    result = monte_carlo_analysis(trades, 1000.0, num_simulations=200, seed=1)
    assert result["final_capital"]["std"] > 0
    assert 0 < result["probability_of_loss"] < 1


def test_hurst_of_a_random_walk_is_one_half():
    walk = np.cumsum(np.random.default_rng(0).normal(size=20000))
    assert HurstFilter()._calculate_hurst(walk) == pytest.approx(0.5, abs=0.05)


def test_roundtrip_cost_includes_funding():
    costs = create_binance_futures_costs()
    held = costs.estimate_roundtrip_cost(100.0, 1.0, expected_holding_8h=3)
    not_held = costs.estimate_roundtrip_cost(100.0, 1.0, expected_holding_8h=0)
    assert held - not_held == pytest.approx(100.0 * costs.funding_rate_8h * 3)


def test_shared_selection_gives_the_same_results(monkeypatch):
    data = {s: df for s, df in synthetic_market(600).items() if s in ("AAAUSDT", "BBBUSDT")}
    calls = []
    select = PairSelector.select_pairs
    monkeypatch.setattr(PairSelector, "select_pairs", lambda self, *a, **k: calls.append(1) or select(self, *a, **k))
    cache = {}
    for entry in (0.5, 1.0):
        config = dict(formation_periods=240, trading_periods=48, entry_zscore=entry, exit_zscore=0.1)
        plain = BacktestRunner(BacktestConfig(**config)).run_backtest(data, progress=False)
        before = len(calls)
        shared = BacktestRunner(BacktestConfig(**config), cache).run_backtest(data, progress=False)
        assert len(calls) - before == (len(cache) if entry == 0.5 else 0)
        pd.testing.assert_frame_equal(plain["equity_curve"], shared["equity_curve"])
        pd.testing.assert_frame_equal(plain["trades"], shared["trades"])
    # Another limit is another selection
    BacktestRunner(BacktestConfig(formation_periods=240, trading_periods=48, min_correlation=0.6),
                   cache).run_backtest(data, progress=False)
    assert len({key[2] for key in cache}) == 2


def test_repeated_bars_are_used_once():
    data = flat("AB")
    data["A"] = pd.concat([data["A"], data["A"].iloc[[22]]]).sort_index()
    assert len(run(data, {0: sig(OPEN), 5: sig(CLOSE)})["trades"]) == 1


def test_walk_forward_refuses_test_windows_too_short_to_trade():
    with pytest.raises(ValueError, match="test_periods"):
        WalkForwardAnalysis(train_periods=20, test_periods=20).run(flat("AB"), {}, progress=False)


def test_walk_forward_accepts_shorter_trading_periods_from_a_custom_optimizer(monkeypatch):
    monkeypatch.setattr(BacktestRunner, "_default_selector", lambda self: StubSelector("AB"))
    wfa = WalkForwardAnalysis(train_periods=30, test_periods=10)
    for trading, windows in ((10, 1), (11, 0)):
        params = {"formation_periods": 20, "trading_periods": trading}
        results = wfa.run(flat("AB", bars=40), {}, optimization_func=lambda *a: (params, None), progress=False)
        assert len(results.get("raw_windows", [])) == windows


def test_runner_refuses_the_other_backtest_config():
    from quantbox.core.config import BacktestConfig as CoreConfig
    with pytest.raises(TypeError):
        BacktestRunner(CoreConfig())
