# Project Guide

New here? Start with the [README](../README.md).

<!-- toc -->
- [Architecture Overview](#architecture-overview)
- [Module Guide](#module-guide)
- [Testing & Project Structure](#testing--project-structure)
<!-- /toc -->

## Architecture Overview

```mermaid
flowchart LR
    Data["Data\nDataDownloader · DataCache"] --> Strategy["Strategy\nFilterPipeline · PairTradingStrategy"]
    Strategy --> Backtest["Backtest\nBacktestRunner · WalkForwardAnalysis"]
    Core["Core Engine\nConfig · Events · Portfolio · Execution"] <--> Data
    Core <--> Strategy
    Core <--> Backtest
    Opt["Optimization\nGrid · DifferentialEvolution"] -.-> Strategy
    Utils["Utils\nnumba_ops · TransactionCosts"] -.-> Core
```

**Event Flow:** `Market` ➔ `Signal` ➔ `Order` ➔ `Fill` ➔ `Position Update`

---

## Module Guide

| Module | Role | Key Classes / Functions |
|---|---|---|
| `quantbox.core` | Config, events, portfolio, order execution | `Config`, `Portfolio`, `SignalEvent`, `BacktestExecutionHandler`, `LiveExecutionHandler` |
| `quantbox.data` | Binance data ingestion & 2-tier cache | `DataDownloader`, `DataCache` |
| `quantbox.strategy` | Pair filtering & Z-Score strategy | `FilterPipeline`, `PairTradingStrategy` |
| `quantbox.backtest` | Backtest runner, performance metrics, WFA | `BacktestRunner`, `calculate_metrics`, `WalkForwardAnalysis` |
| `quantbox.optimization` | Parameter optimization & sensitivity analysis | `GridSearchOptimizer`, `DifferentialEvolutionOptimizer`, `SensitivityAnalyzer` |
| `quantbox.utils` | Numba JIT ops & transaction cost model | `calculate_rolling_zscore`, `ols_hedge_ratio`, `TransactionCosts` |

<details>
<summary>1. Core Module — Config, Events, Portfolio, Execution</summary>

#### 1.1 Config

```python
from quantbox.core.config import BacktestConfig, Config, RiskConfig, StrategyConfig, TradingMode

config = Config(
    mode=TradingMode.BACKTEST,
    backtest=BacktestConfig(initial_capital=100_000.0),
    risk=RiskConfig(trading_fee=0.0005, slippage=0.001, max_position_size=0.1, max_drawdown=0.2),
    strategy=StrategyConfig(entry_zscore=2.0, exit_zscore=0.5, stop_loss_zscore=3.5),
)
```

`Config` groups its settings in sections; everything has a default. `Config.save()` and `Config.from_file()` store all settings except the API credentials, which only come from the environment. `TradingEngine` reads `mode`, `exchange`, `risk`, `backtest.initial_capital` and `data.quote_currency`; it applies no stop of its own, so pass `config.strategy` values on to your strategy.

#### 1.2 Events

```python
from quantbox.core.events import (
    FillEvent, OrderEvent, OrderSide, OrderType, SignalEvent, SignalType
)

signal = SignalEvent(
    symbol1="BTCUSDT",
    symbol2="ETHUSDT",
    signal_type=SignalType.LONG,    # LONG, SHORT, EXIT_LONG, EXIT_SHORT, CLOSE_ALL
    z_score=-2.5,
    hedge_ratio=0.5,
)

order = OrderEvent(symbol="BTCUSDT", side=OrderSide.BUY, order_type=OrderType.MARKET, quantity=0.1)

fill = FillEvent(
    symbol="BTCUSDT", side=OrderSide.BUY,
    fill_quantity=0.1, fill_price=50000.0, commission=2.5
)
```

| Event | Description | Key Fields |
|---|---|---|
| `SignalEvent` | Trading signal | `symbol1`, `symbol2`, `signal_type`, `z_score` |
| `OrderEvent` | Order request | `symbol`, `side`, `quantity`, `order_type` |
| `FillEvent` | Fill result | `fill_price`, `fill_quantity`, `commission` |
| `PositionEvent` | Position change | `symbol`, `quantity`, `avg_price` |

#### 1.3 Portfolio

```python
from quantbox.core.portfolio import Portfolio

portfolio = Portfolio(initial_capital=100_000.0)
portfolio.process_fill(fill)
portfolio.update_prices({"BTCUSDT": 51000.0})

for symbol, pos in portfolio.positions.items():
    print(f"{symbol}: {pos.quantity} @ {pos.avg_entry_price:,.0f} (unrealized {pos.unrealized_pnl:+,.0f})")

print(f"Equity: {portfolio.total_equity:,.0f}, drawdown: {portfolio.current_drawdown:.2%}")
```

- **Key Methods**: `process_fill(fill)`, `update_prices(prices)`, `get_position(symbol)`, `record_snapshot()`, `get_performance_metrics()`
- **Position Attributes**: `quantity`, `avg_entry_price`, `market_value`, `unrealized_pnl`, `realized_pnl`, `is_long` / `is_short`

#### 1.4 Execution

```python
from datetime import datetime, timezone
from quantbox.core.execution import BacktestExecutionHandler

execution = BacktestExecutionHandler(config)
execution.update_market_data(datetime.now(timezone.utc), {"BTCUSDT": 50000.0})
fill = execution.execute_order(order)
```

| Mode | Prices | Orders |
|---|---|---|
| `BACKTEST` | the DataFrames you pass | simulated fills |
| `PAPER` | polled from the exchange | simulated fills, nothing is sent |
| `LIVE` | polled from the exchange | sent to Binance futures |

**Live and paper trading.** `TradingEngine(config, client).run_live(strategy_func, symbols=[...])` polls prices and runs the same event pipeline. In `LIVE` mode it

- refuses to start without `BINANCE_API_KEY` / `BINANCE_API_SECRET`, with a mainnet client while `BINANCE_TESTNET=true`, or when the account already holds positions;
- sizes positions from the account balance (`max_position_size` of it per pair);
- blocks new entries past `max_drawdown`, but never exits;
- unwinds the first leg if the second one is not filled;
- halts if it cannot find out whether an order was executed.

</details>

<details>
<summary>2. Data Module — DataDownloader, DataCache</summary>

```python
from datetime import datetime

from binance.client import Client
from quantbox.core import Config
from quantbox.data import DataCache, DataDownloader

cache = DataCache(cache_dir="data/cache", memory_size=100, default_expiry_hours=24)
downloader = DataDownloader(Client(ping=False), Config(), cache)  # public data, no API key

klines = downloader.download_multiple(
    ["BTCUSDT", "ETHUSDT"], "1h",
    start=datetime(2024, 1, 1), end=datetime(2024, 3, 1)  # naive datetimes are UTC
)
print(f"Cache hit rate: {cache.get_stats()['hit_rate']:.1%}")
```

Bars come from the USDT-M futures API. Only finished bars are returned, with columns `Open`, `High`, `Low`, `Close`, `Volume` and the other Binance kline fields. A symbol whose requests keep failing is left out rather than returned with a gap.

</details>

<details>
<summary>3. Strategy Module — Filters, FilterPipeline, PairTradingStrategy</summary>

| Filter | Purpose | Pass Condition |
|---|---|---|
| `CorrelationFilter` | Correlation check | `min_correlation <= r <= max_correlation` |
| `CointegrationFilter` | Cointegration test | `p-value < max_pvalue` |
| `HalfLifeFilter` | Mean-reversion speed | `min_half_life <= HL <= max_half_life` |
| `HurstFilter` | Time-series regime | `H < max_hurst` (< 0.5: mean-reverting) |
| `StationarityFilter` | ADF stationarity test | `p-value < max_pvalue` |
| `VolumeFilter` | Liquidity | average 24h quote volume `>= min_volume` |

```python
from quantbox.examples.offline_demo import synthetic_market
from quantbox.strategy import PairTradingStrategy
from quantbox.strategy.filters import (
    CointegrationFilter, CorrelationFilter, FilterPipeline, HalfLifeFilter, HurstFilter
)

data = {s: df for s, df in synthetic_market().items() if s in ("AAAUSDT", "BBBUSDT")}
a, b = data["AAAUSDT"], data["BBBUSDT"]

pipeline = FilterPipeline([
    CorrelationFilter(min_correlation=0.5, max_correlation=0.99),
    CointegrationFilter(max_pvalue=0.05),
    HalfLifeFilter(min_half_life=2, max_half_life=100),
    HurstFilter(max_hurst=0.5),
])
passed, score, results = pipeline.apply(a["Close"], b["Close"])

strategy = PairTradingStrategy(config={"entry_zscore": 2.0, "exit_zscore": 0.5})
strategy.initialize_pair("AAAUSDT", "BBBUSDT", a.iloc[:240], b.iloc[:240])
for timestamp in a.index[240:300]:
    bar = {s: {"close": df.loc[timestamp, "Close"]} for s, df in data.items()}
    for signal in strategy.on_bar(timestamp, bar):
        print(timestamp, signal["type"].value, f"z={signal['z_score']:.2f}")
```

The same function drives `TradingEngine` in every mode. It gets each bar and must hand its signals to the engine; returning them does nothing:

```python
from quantbox import Config, TradingEngine

pair = PairTradingStrategy(config={"entry_zscore": 2.0, "exit_zscore": 0.5})
pair.initialize_pair("AAAUSDT", "BBBUSDT", a.iloc[:240], b.iloc[:240])

def strategy_func(engine, timestamp, bars):  # also for run_live
    for s in pair.on_bar(timestamp, bars):
        engine.generate_signal(s["symbol1"], s["symbol2"], s["type"], s["z_score"], s["hedge_ratio"])

engine = TradingEngine(Config())
engine_results = engine.run_backtest({s: df.iloc[240:] for s, df in data.items()}, strategy_func, progress=False)
print(engine_results["metrics"]["total_trades"])
```

| Condition | Signal | Action |
|---|---|---|
| `z >= entry_zscore` | `SHORT` | Short spread (sell A, buy B) |
| `z <= -entry_zscore` | `LONG` | Long spread (buy A, sell B) |
| z back within `exit_zscore` of the mean | `CLOSE_ALL` | Close (`mean_reversion`) |
| z moves `stop_loss_zscore` beyond the entry z | `CLOSE_ALL` | Close (`stop_loss`) |
| held for `max_holding_periods` bars | `CLOSE_ALL` | Close (`max_holding`) |

The stop is measured from the z-score at entry, not from the mean: entering at -2.4 with `stop_loss_zscore=3.5` stops at -5.9. The pair can enter again on the bar after a stop.

</details>

<details>
<summary>4. Backtest Module — BacktestRunner, PerformanceMetrics, WalkForwardAnalysis</summary>

```python
from quantbox.backtest import BacktestConfig, BacktestRunner, WalkForwardAnalysis

config = BacktestConfig(formation_periods=240, trading_periods=48, entry_zscore=2.0, exit_zscore=0.5)
results = BacktestRunner(config).run_backtest(data, progress=False)
print(results["metrics"].summary())
print(results["trades"])

wfa = WalkForwardAnalysis(train_periods=1000, test_periods=240, step_periods=240, min_trades=1)
wfa_results = wfa.run(data, param_ranges={"entry_zscore": (1.0, 2.0)}, progress=False)
if wfa_results:  # empty when no parameters reach min_trades in training
    print(wfa_results["summary"])
```

Data is a dict of symbol to DataFrame. The index holds the bar times (`pd.DatetimeIndex`, naive means UTC) and `Close` is required; absent `Open`, `High` and `Low` equal it.

Each window selects pairs on `formation_periods` bars, then trades them for `trading_periods` bars. Of the pairs that pass the filters, only those whose |z| on the last formation bar is between `entry_zscore` and 5 are traded. Whatever is open on the last bar of the window is closed (`end_of_window`), so `max_holding_periods` only matters when it is shorter than `trading_periods`. Without a `pair_selector`, the default filters are used with `min_correlation` and `max_cointegration_pvalue`. The capital of a pair is split over both legs, and fees and slippage are charged on entry and exit. Orders fill at the close of the bar that produced the signal. Ratios are annualized from the bar spacing.

**Key Performance Metrics**: `total_return_pct`, `annualized_return`, `sharpe_ratio`, `sortino_ratio`, `calmar_ratio`, `max_drawdown`, `win_rate`, `profit_factor`.

</details>

<details>
<summary>5. Optimization Module — GridSearch, DifferentialEvolution, SensitivityAnalyzer</summary>

```python
from quantbox.optimization import DifferentialEvolutionOptimizer, GridSearchOptimizer, SensitivityAnalyzer

grid = GridSearchOptimizer(
    param_bounds={"entry_zscore": (1.0, 2.0), "exit_zscore": (0.25, 0.75)},
    param_steps={"entry_zscore": 2, "exit_zscore": 2},
).optimize(data, progress=False)
print(grid.best_params, grid.best_score)  # None if no set of parameters trades

de = DifferentialEvolutionOptimizer(
    param_bounds={"entry_zscore": (1.0, 2.5)}, population_size=4, max_iterations=1, seed=0
).optimize(data, progress=False)

sensitivity = SensitivityAnalyzer(base_params=grid.best_params)
sensitivity.analyze_all(data, n_points=3, progress=False)
print(sensitivity.summary())
```

</details>

<details>
<summary>6. Utils Module — Numba JIT Ops & Transaction Cost Model</summary>

```python
import numpy as np
from quantbox.utils import (
    calculate_half_life, calculate_hurst_exponent, calculate_rolling_zscore,
    create_binance_futures_costs, ols_hedge_ratio
)

log_a, log_b = np.log(a["Close"].to_numpy()), np.log(b["Close"].to_numpy())
hedge_ratio, r_squared = ols_hedge_ratio(log_a, log_b)
spread = log_a - hedge_ratio * log_b
z_scores = calculate_rolling_zscore(spread, lookback=100)
half_life = calculate_half_life(spread)
hurst = calculate_hurst_exponent(spread)

costs = create_binance_futures_costs()
cost = costs.calculate_total_cost(price=50000.0, quantity=0.1, is_buy=True, volume=100_000_000)
roundtrip = costs.estimate_roundtrip_cost(
    entry_price=50000.0, quantity=0.1, volume=100_000_000, expected_holding_8h=3
)
```

</details>

---

## Testing & Project Structure

```bash
uv run pytest tests/ -v                                      # Run all tests
uv run pytest tests/test_filters.py tests/test_portfolio.py  # Run specific module tests
uv run --with pytest-cov pytest tests/ --cov=quantbox  # Coverage report
```

<details>
<summary>View Directory Structure</summary>

```text
crypto-pair-trading/
├── quantbox/
│   ├── core/             # config, events, portfolio, execution, engine, timeline
│   ├── data/             # downloader, cache, preprocessor
│   ├── strategy/         # filters, pair_strategy, pair_selector
│   ├── backtest/         # runner, metrics, analyzer, walk_forward
│   ├── optimization/     # optimizer, objective, sensitivity
│   ├── utils/            # numba_ops, costs
│   ├── ui/               # dashboard
│   └── examples/         # offline_demo.py, basic_usage.py
├── tests/                # unit tests
├── .env.example          # API key env template (put values in .env, never commit)
└── pyproject.toml
```

</details>
