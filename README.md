<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/brand/wordmark-dark.svg">
  <img alt="crypto-pair-trading" src="docs/images/brand/wordmark-light.svg" width="320" height="52">
</picture>

# crypto-pair-trading

**Event-driven crypto pair trading (statistical arbitrage) framework unifying backtesting and live execution.**

Built for Binance futures research and live trading; package name `quantbox` is separate from [younghwan91/quantbox](https://github.com/younghwan91/quantbox).

[![Tests](https://github.com/younghwan91/crypto-pair-trading/actions/workflows/tests.yml/badge.svg)](https://github.com/younghwan91/crypto-pair-trading/actions/workflows/tests.yml)
[![Python](https://img.shields.io/badge/python-3.13%2B-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

[Quick start](#quick-start) · [Guide](docs/guide.md) · [Testing](docs/guide.md#testing--project-structure) · [한국어](README.ko.md)

</div>

## Quick start

```bash
git clone https://github.com/younghwan91/crypto-pair-trading.git && cd crypto-pair-trading
uv sync
uv run python -m quantbox.examples.offline_demo
```

The demo runs the full pair filter and backtest pipeline offline on **synthetic** data (one cointegrated pair plus two unrelated random walks), with no API keys or network. You will see:

```text
Pair filter (synthetic data):
  AAAUSDT/BBBUSDT: passed=True score=0.84
  AAAUSDT/CCCUSDT: passed=False score=0.00
  CCCUSDT/DDDUSDT: passed=False score=0.26

Backtest (synthetic data, fees + slippage included):
Return: 0.08% | Sharpe: 3.35 | Max DD: 0.02% | Win Rate: 100.0% | Trades: 1
```

These numbers come from synthetic data in [offline_demo.py](quantbox/examples/offline_demo.py) and only show that the engine runs, not that a strategy works. Swap `synthetic_market()` for Binance data via `DataDownloader` (see [basic_usage.py](quantbox/examples/basic_usage.py)). For live trading (`TradingMode.LIVE`), copy `.env.example` to `.env` and export `BINANCE_API_KEY`, `BINANCE_API_SECRET` and `BINANCE_TESTNET` (unset means the real exchange; `.env` is not loaded automatically). This repo is not on PyPI; clone it as above and run your scripts from the repo root.

## What it does

- **Event-Driven Engine**: `TradingEngine` runs the same `Market → Signal → Order → Fill → Position` pipeline in backtest, paper, and live (`TradingMode`) execution.
- **Research Backtester**: `BacktestRunner`, used by the demo and the optimizers, is a faster separate simulation of rolling pair selection. It does not exercise the order path or the risk limits of `TradingEngine`.
- **Multi-Stage Pair Filtering**: Combines correlation, cointegration, half-life, Hurst exponent, ADF stationarity, and volume filters via `FilterPipeline`.
- **Numba Utilities & Cost Modeling**: Numba-compiled rolling Z-Score, half-life, Hurst, and OLS hedge ratio functions, plus a cost model for Binance futures fees, slippage and funding.
- **Walk-Forward & Optimization**: Includes Grid Search, Differential Evolution, sensitivity analysis, and out-of-sample validation.

## Modules

| Module | Role | Key Classes / Functions |
|---|---|---|
| `quantbox.core` | Config, events, portfolio, order execution | `Config`, `Portfolio`, `SignalEvent`, `BacktestExecutionHandler`, `LiveExecutionHandler` |
| `quantbox.data` | Binance data ingestion & 2-tier cache | `DataDownloader`, `DataCache` |
| `quantbox.strategy` | Pair filtering & Z-Score strategy | `FilterPipeline`, `PairTradingStrategy` |
| `quantbox.backtest` | Backtest runner, performance metrics, WFA | `BacktestRunner`, `calculate_metrics`, `WalkForwardAnalysis` |
| `quantbox.optimization` | Parameter optimization & sensitivity analysis | `GridSearchOptimizer`, `DifferentialEvolutionOptimizer`, `SensitivityAnalyzer` |
| `quantbox.utils` | Numba JIT ops & transaction cost model | `calculate_rolling_zscore`, `ols_hedge_ratio`, `TransactionCosts` |

See the [Module Guide](docs/guide.md#module-guide) for configuration options and usage examples for each module.

## Caveats

- **Educational and research use only**: This framework is not financial advice.
- **Risk of loss**: Cryptocurrency trading carries risk of principal loss, and backtest results do not guarantee future returns.
- **Live trading guard**: `LiveExecutionHandler` refuses to start unless `BINANCE_API_KEY` and `BINANCE_API_SECRET` are set in environment variables; test thoroughly before live execution.

## Docs

| Doc | What's inside |
|---|---|
| [Architecture Overview](docs/guide.md#architecture-overview) | Component diagram and event flow |
| [Module Guide](docs/guide.md#module-guide) | Detailed API examples for all 6 `quantbox` modules |
| [Testing & Project Structure](docs/guide.md#testing--project-structure) | `pytest` commands, coverage, and directory layout |
| [한국어 README](README.ko.md) | Korean overview and quick start |

## Contributing

Issues and pull requests are welcome. Run the test suite with `uv run pytest tests -q` before opening a PR.

## More from the same author

- [quantbox](https://github.com/younghwan91/quantbox): a sibling quant framework.
- [crypto-quant-insights](https://github.com/younghwan91/crypto-quant-insights): crypto quant research notes.
- [kiwoom-client](https://github.com/younghwan91/kiwoom-client): Python client for the Kiwoom (Korean stock) API.
- [fin-checkup](https://github.com/younghwan91/fin-checkup): financial health check-up for Korean listed companies from DART filings.

## License

[MIT](LICENSE) © 2026 Younghwan Chae
