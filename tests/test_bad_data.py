"""Bad prices, NaN and undefined scores must not turn into good-looking results."""

import json
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest
from scipy.signal import lfilter

from quantbox.backtest.metrics import PerformanceMetrics
from quantbox.backtest.runner import BacktestRunner
from quantbox.data.cache import DataCache
from quantbox.data.preprocessor import DataPreprocessor
from quantbox.optimization.optimizer import GridSearchOptimizer, optimize_strategy
from quantbox.optimization.sensitivity import SensitivityAnalyzer, SensitivityResult
from quantbox.strategy.filters import (
    CointegrationFilter, CorrelationFilter, FilterPipeline, HalfLifeFilter, HurstFilter, StationarityFilter,
)
from quantbox.strategy.pair_selector import PairCandidate, PairSelector, select_pairs_from_data
from quantbox.utils.numba_ops import (
    calculate_hurst_exponent, calculate_rolling_zscore, correlation_matrix, rolling_correlation,
)
from tests.test_backtest_accounting import CLOSE, OPEN, flat, run, sig
from tests.test_data_integrity import FakeFutures, downloader  # noqa: F401  (fixture)


def cointegrated(n=400, ratio=2.0, seed=0):
    rng = np.random.default_rng(seed)
    base = np.cumsum(rng.normal(0, 0.01, n))
    idx = pd.date_range("2024-01-01", periods=n, freq="h")
    close = lambda log: pd.DataFrame({"Close": np.exp(log)}, index=idx)
    return {"A": close(ratio * base + rng.normal(0, 0.005, n)), "B": close(base)}


@pytest.mark.parametrize("bad", [np.nan, 0.0, -1.0, np.inf])
@pytest.mark.parametrize("bar", [20, 25, 29])  # entry, exit and last bar
def test_bad_close_is_treated_as_a_gap(bad, bar):
    data = flat("AB")
    data["A"].iloc[bar, data["A"].columns.get_loc("Close")] = bad
    results = run(data, {0: sig(OPEN), 5: sig(CLOSE)})
    assert np.isfinite(results["equity_curve"]["equity"]).all()
    assert np.isfinite(results["metrics"].total_return_pct)


@pytest.mark.parametrize("filter_", [
    CointegrationFilter(), StationarityFilter(), HalfLifeFilter(max_half_life=20), HurstFilter(max_hurst=0.35)])
def test_filters_accept_a_cointegrated_pair_and_reject_random_walks(filter_):
    rng = np.random.default_rng(0)
    walks = np.cumsum(rng.normal(0, 0.01, (2000, 2)), axis=0)
    spread = lfilter([1], [1, -0.8], rng.normal(0, 0.005, 2000))  # AR(1), half-life 3 bars
    a, b, c = (pd.Series(np.exp(x)) for x in (2 * walks[:, 0] + spread, walks[:, 0], walks[:, 1]))
    assert filter_.apply(a, b).passed
    assert not filter_.apply(b, c).passed


def test_row_order_does_not_change_the_result():
    data = flat("AB")
    data["A"].iloc[23:, :4] = 110.0
    script = {0: sig(OPEN), 5: sig(CLOSE)}
    expected = run(data, script)["trades"]
    reversed_rows = {s: df.iloc[::-1] for s, df in data.items()}
    pd.testing.assert_frame_equal(run(reversed_rows, script)["trades"], expected)


def test_close_alone_is_enough():
    data = {s: df[["Close"]] for s, df in flat("AB").items()}
    assert len(run(data, {0: sig(OPEN)})["trades"]) == 1


@pytest.mark.parametrize("spoil, message", [
    (lambda df: df.reset_index(drop=True), "B: the index must hold the bar times"),
    (lambda df: df.set_axis(df.index.astype(str)), "B: the index must hold the bar times"),
    (lambda df: df.tz_localize("UTC"), "A has naive bar times but B has a time zone"),
    (lambda df: df.rename(columns=str.lower), "B: no 'Close' column"),
    (lambda df: df.astype(str), "B: 'Close' must be numeric"),
])
def test_unusable_data_is_named(spoil, message):
    data = flat("AB")
    data["B"] = spoil(data["B"])
    with pytest.raises(ValueError, match=message):
        run(data, {})


def test_a_backtest_that_cannot_trade_says_why(caplog):
    run(flat("AB", bars=10), {})
    assert "No trades: 2 symbols, 10 bars, 0 windows" in caplog.text


def test_one_bad_bar_does_not_remove_a_symbol():
    data = cointegrated()
    data["A"].iloc[100, 0] = 0.0
    selected = PairSelector(FilterPipeline([CorrelationFilter(0.1, 1.0)])).select_pairs(data, progress=False)
    assert [c.pair_key for c in selected] == [("A", "B")]


@pytest.mark.parametrize("n_jobs", [1, 2, -1])
def test_hedge_ratio_does_not_need_the_half_life_filter(n_jobs):
    selector = PairSelector(FilterPipeline([CorrelationFilter(0.1, 1.0)]), n_jobs=n_jobs)
    [candidate] = selector.select_pairs(cointegrated(ratio=2.0), progress=False)
    assert candidate.hedge_ratio == pytest.approx(2.0, abs=0.05)


def test_half_life_formulas_agree():
    rng = np.random.default_rng(0)
    spread = np.zeros(20000)
    for i in range(1, len(spread)):
        spread[i] = 0.4 * spread[i - 1] + rng.normal()
    spread = pd.Series(spread)
    expected = -np.log(2) / np.log(0.4)
    assert HalfLifeFilter()._calculate_half_life(spread) == pytest.approx(expected, rel=0.05)
    assert DataPreprocessor().calculate_half_life(spread) == pytest.approx(expected, rel=0.05)


def test_nan_is_not_reported_as_at_the_mean():
    x = np.arange(30.0) ** 2
    x[20] = np.nan
    assert np.isnan(calculate_rolling_zscore(x, 5)[20:25]).all()
    assert np.isfinite(calculate_rolling_zscore(x, 5)[25:]).all()
    assert np.isnan(rolling_correlation(x, np.arange(30.0), 5)[22])


def test_correlation_with_missing_data_is_unknown():
    returns = np.random.default_rng(0).normal(size=(3, 50))
    returns[0, 5] = np.nan
    matrix = correlation_matrix(returns)
    assert np.isnan(matrix[0, 1]) and np.isfinite(matrix[1, 2])


def test_hurst_implementations_agree():
    spread = lfilter([1], [1, -0.9], np.random.default_rng(0).normal(size=240))
    expected = HurstFilter()._calculate_hurst(spread)
    assert DataPreprocessor().calculate_hurst_exponent(pd.Series(spread)) == pytest.approx(expected)
    assert calculate_hurst_exponent(spread) == pytest.approx(expected)


def test_ranking_twice_gives_the_same_scores():
    pairs = [PairCandidate("A", "B", combined_score=0.5), PairCandidate("A", "C", combined_score=0.9)]
    for _ in range(2):
        ranked = PairSelector().rank_pairs(pairs)
        assert [(c.symbol2, c.combined_score) for c in ranked] == [("C", 0.9), ("B", 0.5)]


def test_unknown_selection_setting_is_refused():
    with pytest.raises(ValueError, match="cointegration_pvalue"):
        select_pairs_from_data(cointegrated(), {"cointegration_pvalue": 0.01}, progress=False)


def test_numba_hurst_separates_walk_from_mean_reversion():
    noise = np.random.default_rng(0).normal(size=5000)
    assert calculate_hurst_exponent(np.cumsum(noise)) == pytest.approx(0.5, abs=0.05)
    assert calculate_hurst_exponent(noise) < 0.1


# --- scores ----------------------------------------------------------------

def scored(values, maximize, monkeypatch):
    optimizer = GridSearchOptimizer({"entry_zscore": (0, len(values) - 1)}, {"entry_zscore": len(values)},
                                    objective_func=lambda m: m.sharpe_ratio, maximize=maximize)
    scores = iter(values)
    monkeypatch.setattr(BacktestRunner, "run_backtest", lambda self, data, progress: {
        "metrics": PerformanceMetrics(sharpe_ratio=next(scores), total_trades=1)})
    return optimizer.optimize({}, progress=False)


@pytest.mark.parametrize("maximize, best", [(True, 3.0), (False, 1.0)])
def test_undefined_scores_never_win_and_best_comes_first(maximize, best, monkeypatch):
    result = scored([np.inf, 1.0, np.nan, 3.0, -np.inf], maximize, monkeypatch)
    assert result.best_score == best
    assert result.to_dataframe()["score"].iloc[0] == best


def test_config_name_of_grid_search_is_accepted(monkeypatch):
    monkeypatch.setattr(BacktestRunner, "run_backtest", lambda self, data, progress: {
        "metrics": PerformanceMetrics(sharpe_ratio=1.0, total_trades=1)})
    assert optimize_strategy({}, {"entry_zscore": (1, 2)}, method="grid_search").best_score == 1.0


def test_parameters_that_never_trade_are_not_best(monkeypatch, caplog):
    results = iter([PerformanceMetrics(sharpe_ratio=-2.0, total_trades=3), PerformanceMetrics()])
    monkeypatch.setattr(BacktestRunner, "run_backtest", lambda self, data, progress: {"metrics": next(results)})
    grid = GridSearchOptimizer({"entry_zscore": (1, 2)}, {"entry_zscore": 2})
    assert grid.optimize({}, progress=False).best_params == {"entry_zscore": 1}

    results = iter([PerformanceMetrics(), PerformanceMetrics()])
    assert grid.optimize({}, progress=False).best_params is None
    assert "best_params is None" in caplog.text


def test_sensitivity_does_not_score_runs_without_trades(monkeypatch):
    results = iter([PerformanceMetrics(sharpe_ratio=-1.0, total_trades=2), PerformanceMetrics()])
    monkeypatch.setattr(BacktestRunner, "run_backtest", lambda self, data, progress: {"metrics": next(results)})
    result = SensitivityAnalyzer({"entry_zscore": 1.0}).analyze_parameter({}, "entry_zscore", [1.0, 2.0], progress=False)
    assert result.scores[0] == -1.0 and np.isnan(result.scores[1])


def test_robust_parameter_is_not_the_nan_one():
    analyzer = SensitivityAnalyzer({"a": 1.0})
    analyzer.results["a"] = SensitivityResult("a", [1, 2, 3], [1.0, np.nan, 1.1], [], 1.05, 0.05, 0.1, 0.05)
    assert analyzer.get_robust_parameters() == {"a": 3}


# --- cache -----------------------------------------------------------------

def test_range_until_now_is_cached_until_the_next_bar_closes(downloader, tmp_path, monkeypatch):  # noqa: F811
    class Counting(FakeFutures):
        calls = 0

        def futures_klines(self, **kwargs):
            self.calls += 1
            return super().futures_klines(**kwargs)

    client, clock = Counting(), [datetime(2024, 3, 1, 10, 5, tzinfo=timezone.utc).timestamp()]
    monkeypatch.setattr("quantbox.data.downloader.time.time", lambda: clock[0])
    d = downloader(client, DataCache(str(tmp_path / "c")))

    def last_bar(ahead_hours):
        now = datetime.fromtimestamp(clock[0], tz=timezone.utc)
        df = d.download_klines("AAA", "1h", datetime(2024, 3, 1, 3, 30), now + timedelta(hours=ahead_hours))
        assert df.index[0] == pd.Timestamp("2024-03-01 04:00")
        return df.index[-1].hour, client.calls

    assert last_bar(0) == (9, 1)  # the 10:00 bar is not finished
    clock[0] += 60
    assert last_bar(0) == last_bar(9) == (9, 1)
    clock[0] += 3600
    assert last_bar(9) == (10, 2)


def test_bar_that_closed_just_now_is_not_cached(downloader, tmp_path, monkeypatch):  # noqa: F811
    now = datetime(2024, 3, 1, 10, 0, 1, tzinfo=timezone.utc)
    monkeypatch.setattr("quantbox.data.downloader.time.time", now.timestamp)
    cache = DataCache(str(tmp_path / "c"))
    df = downloader(FakeFutures(), cache).download_klines("AAA", "1h", now - timedelta(hours=5), now)
    assert df.index[-1].hour == 9
    assert not list((tmp_path / "c").glob("*.pkl*"))


def test_two_caches_on_one_folder_keep_each_others_index(tmp_path):
    start, end = datetime(2024, 1, 1), datetime(2024, 1, 2)
    first, second = DataCache(str(tmp_path)), DataCache(str(tmp_path))
    frame = pd.DataFrame({"Close": [1.0]})
    first.put("AAA", "1h", start, end, frame)
    second.put("BBB", "1h", start, end, frame)
    assert len(json.loads((tmp_path / "cache_index.json").read_text())) == 2
    fresh = DataCache(str(tmp_path))
    fresh.invalidate("AAA")
    assert fresh.get("AAA", "1h", start, end) is None
    assert fresh.get("BBB", "1h", start, end) is not None
