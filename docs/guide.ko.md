# 프로젝트 가이드

처음이라면 [README](../README.ko.md) 부터.

<!-- toc -->
- [아키텍처 개요](#아키텍처-개요)
- [모듈별 상세 가이드](#모듈별-상세-가이드)
- [테스트 및 프로젝트 구조](#테스트-및-프로젝트-구조)
<!-- /toc -->

## 아키텍처 개요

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

**이벤트 흐름:** `Market (가격 수신)` ➔ `Signal (신호 생성)` ➔ `Order (주문 생성)` ➔ `Fill (체결 처리)` ➔ `Position Update (포지션 갱신)`

---

## 모듈별 상세 가이드

| 모듈 | 역할 | 핵심 클래스 / 함수 |
|---|---|---|
| `quantbox.core` | 설정, 이벤트, 포트폴리오, 주문 실행 | `Config`, `Portfolio`, `SignalEvent`, `BacktestExecutionHandler`, `LiveExecutionHandler` |
| `quantbox.data` | 바이낸스 데이터 수집 및 2단계 캐시 | `DataDownloader`, `DataCache` |
| `quantbox.strategy` | 페어 필터링 및 Z-Score 전략 | `FilterPipeline`, `PairTradingStrategy` |
| `quantbox.backtest` | 백테스트 실행, 성과 지표, WFA | `BacktestRunner`, `calculate_metrics`, `WalkForwardAnalysis` |
| `quantbox.optimization` | 파라미터 최적화 및 민감도 분석 | `GridSearchOptimizer`, `DifferentialEvolutionOptimizer`, `SensitivityAnalyzer` |
| `quantbox.utils` | Numba JIT 연산 및 거래 비용 모델 | `calculate_rolling_zscore`, `ols_hedge_ratio`, `TransactionCosts` |

<details>
<summary>1. Core 모듈 — Config, Events, Portfolio, Execution</summary>

#### 1.1 Config (설정 관리)

```python
from quantbox.core.config import BacktestConfig, Config, RiskConfig, StrategyConfig, TradingMode

config = Config(
    mode=TradingMode.BACKTEST,
    backtest=BacktestConfig(initial_capital=100_000.0),
    risk=RiskConfig(trading_fee=0.0005, slippage=0.001, max_position_size=0.1, max_drawdown=0.2),
    strategy=StrategyConfig(entry_zscore=2.0, exit_zscore=0.5, stop_loss_zscore=3.5),
)
```

`Config`는 설정을 영역별로 묶으며 모든 값에 기본값이 있다. `Config.save()`와 `Config.from_file()`은 API 자격증명을 뺀 전체 설정을 저장하고 읽는다. 자격증명은 환경변수로만 받는다. `TradingEngine`이 읽는 값은 `mode`, `exchange`, `risk`, `backtest.initial_capital`, `data.quote_currency`다. 엔진이 스스로 손절하지는 않으므로 `config.strategy` 값은 전략에 직접 넘겨야 한다.

#### 1.2 Events (이벤트 시스템)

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

| 이벤트 | 설명 | 주요 필드 |
|---|---|---|
| `SignalEvent` | 트레이딩 신호 | `symbol1`, `symbol2`, `signal_type`, `z_score` |
| `OrderEvent` | 주문 요청 | `symbol`, `side`, `quantity`, `order_type` |
| `FillEvent` | 체결 결과 | `fill_price`, `fill_quantity`, `commission` |
| `PositionEvent` | 포지션 변경 | `symbol`, `quantity`, `avg_price` |

#### 1.3 Portfolio (포트폴리오 관리)

```python
from quantbox.core.portfolio import Portfolio

portfolio = Portfolio(initial_capital=100_000.0)
portfolio.process_fill(fill)
portfolio.update_prices({"BTCUSDT": 51000.0})

for symbol, pos in portfolio.positions.items():
    print(f"{symbol}: {pos.quantity} @ {pos.avg_entry_price:,.0f} (unrealized {pos.unrealized_pnl:+,.0f})")

print(f"Equity: {portfolio.total_equity:,.0f}, drawdown: {portfolio.current_drawdown:.2%}")
```

- **주요 메서드**: `process_fill(fill)`, `update_prices(prices)`, `get_position(symbol)`, `record_snapshot()`, `get_performance_metrics()`
- **Position 속성**: `quantity`, `avg_entry_price`, `market_value`, `unrealized_pnl`, `realized_pnl`, `is_long` / `is_short`

#### 1.4 Execution (주문 실행)

```python
from datetime import datetime, timezone
from quantbox.core.execution import BacktestExecutionHandler

execution = BacktestExecutionHandler(config)
execution.update_market_data(datetime.now(timezone.utc), {"BTCUSDT": 50000.0})
fill = execution.execute_order(order)
```

| 모드 | 가격 | 주문 |
|---|---|---|
| `BACKTEST` | 넘겨준 DataFrame | 모의 체결 |
| `PAPER` | 거래소에서 조회 | 모의 체결, 전송 없음 |
| `LIVE` | 거래소에서 조회 | 바이낸스 선물로 전송 |

**실거래와 모의거래.** `TradingEngine(config, client).run_live(strategy_func, symbols=[...])`이 가격을 조회하며 같은 이벤트 파이프라인을 돌린다. `LIVE` 모드는 다음과 같이 동작한다.

- `BINANCE_API_KEY` / `BINANCE_API_SECRET`이 없거나, `BINANCE_TESTNET=true`인데 클라이언트가 실서버에 연결됐거나, 계좌에 이미 포지션이 있으면 시작하지 않는다.
- 포지션 크기는 계좌 잔고로 정한다(페어당 잔고의 `max_position_size`).
- `max_drawdown`을 넘으면 신규 진입만 막고 청산은 막지 않는다.
- 두 번째 다리가 체결되지 않으면 첫 번째 다리를 되돌린다.
- 주문이 체결됐는지 확인할 수 없으면 거래를 멈춘다.

</details>

<details>
<summary>2. Data 모듈 — DataDownloader, DataCache</summary>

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

봉은 USDT-M 선물 API에서 받는다. 완성된 봉만 돌려주며 컬럼은 `Open`, `High`, `Low`, `Close`, `Volume`과 바이낸스 kline의 나머지 필드다. 요청이 계속 실패한 심볼은 빈 구간을 남긴 채 돌려주지 않고 결과에서 뺀다.

</details>

<details>
<summary>3. Strategy 모듈 — Filters, FilterPipeline, PairTradingStrategy</summary>

| 필터 | 목적 | 통과 조건 |
|---|---|---|
| `CorrelationFilter` | 상관관계 확인 | `min_correlation <= r <= max_correlation` |
| `CointegrationFilter` | 공적분 검정 | `p-value < max_pvalue` |
| `HalfLifeFilter` | 평균회귀 속도 | `min_half_life <= HL <= max_half_life` |
| `HurstFilter` | 시계열 특성 | `H < max_hurst` (0.5 미만: 평균회귀) |
| `StationarityFilter` | ADF 정상성 검정 | `p-value < max_pvalue` |
| `VolumeFilter` | 유동성 | 24시간 평균 거래대금 `>= min_volume` |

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

`TradingEngine`은 모든 모드에서 같은 함수로 움직인다. 함수는 봉마다 호출되며, 신호를 반환하는 것이 아니라 엔진에 직접 넘겨야 한다.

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

| 조건 | 신호 | 동작 |
|---|---|---|
| `z >= entry_zscore` | `SHORT` | 스프레드 숏 (A 매도, B 매수) |
| `z <= -entry_zscore` | `LONG` | 스프레드 롱 (A 매수, B 매도) |
| z가 평균에서 `exit_zscore` 이내로 복귀 | `CLOSE_ALL` | 청산 (`mean_reversion`) |
| z가 진입 z에서 `stop_loss_zscore`만큼 더 벌어짐 | `CLOSE_ALL` | 청산 (`stop_loss`) |
| `max_holding_periods` 봉 동안 보유 | `CLOSE_ALL` | 청산 (`max_holding`) |

손절 기준은 평균이 아니라 진입 시점의 z다. `stop_loss_zscore=3.5`로 -2.4에서 진입하면 -5.9에서 손절한다. 손절한 다음 봉에 같은 페어로 다시 진입할 수 있다.

</details>

<details>
<summary>4. Backtest 모듈 — BacktestRunner, PerformanceMetrics, WalkForwardAnalysis</summary>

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

데이터는 심볼별 DataFrame의 dict다. 인덱스는 봉 시각(`pd.DatetimeIndex`, 시간대가 없으면 UTC)이고 `Close`는 필수다. `Open`, `High`, `Low`가 없으면 `Close`와 같다고 본다.

창마다 `formation_periods` 봉으로 페어를 고르고 `trading_periods` 봉 동안 거래한다. 필터를 통과한 페어 중 형성 구간 마지막 봉의 |z|가 `entry_zscore` 이상 5 이하인 것만 거래한다. 창의 마지막 봉까지 열려 있는 포지션은 청산하므로(`end_of_window`) `max_holding_periods`는 `trading_periods`보다 짧을 때만 의미가 있다. `pair_selector`를 넘기지 않으면 `min_correlation`과 `max_cointegration_pvalue`를 적용한 기본 필터를 쓴다. 페어의 자본은 두 다리에 나눠 배분하고 수수료와 슬리피지는 진입과 청산에 모두 매긴다. 주문은 신호가 나온 봉의 종가에 체결된다. 비율 지표는 봉 간격에 맞춰 연율화한다.

**주요 성과 지표**: `total_return_pct`, `annualized_return`, `sharpe_ratio`, `sortino_ratio`, `calmar_ratio`, `max_drawdown`, `win_rate`, `profit_factor`.

</details>

<details>
<summary>5. Optimization 모듈 — GridSearch, DifferentialEvolution, SensitivityAnalyzer</summary>

```python
from quantbox.optimization import DifferentialEvolutionOptimizer, GridSearchOptimizer, SensitivityAnalyzer

grid = GridSearchOptimizer(
    param_bounds={"entry_zscore": (1.0, 2.0), "exit_zscore": (0.25, 0.75)},
    param_steps={"entry_zscore": 2, "exit_zscore": 2},
).optimize(data, progress=False)
print(grid.best_params, grid.best_score)  # 거래한 파라미터가 없으면 None

de = DifferentialEvolutionOptimizer(
    param_bounds={"entry_zscore": (1.0, 2.5)}, population_size=4, max_iterations=1, seed=0
).optimize(data, progress=False)

sensitivity = SensitivityAnalyzer(base_params=grid.best_params)
sensitivity.analyze_all(data, n_points=3, progress=False)
print(sensitivity.summary())
```

</details>

<details>
<summary>6. Utils 모듈 — Numba JIT 연산 & 거래 비용 모델</summary>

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

## 테스트 및 프로젝트 구조

```bash
uv run pytest tests/ -v                                      # 전체 테스트 실행
uv run pytest tests/test_filters.py tests/test_portfolio.py  # 특정 모듈 테스트
uv run --with pytest-cov pytest tests/ --cov=quantbox  # 커버리지 리포트
```

<details>
<summary>디렉토리 구조 보기</summary>

```text
crypto-pair-trading/
├── quantbox/
│   ├── core/             # config, events, portfolio, execution, engine, timeline
│   ├── data/             # downloader, cache, preprocessor
│   ├── strategy/         # filters, pair_strategy, pair_selector
│   ├── backtest/         # runner, metrics, analyzer, walk_forward
│   ├── optimization/     # optimizer, objective, sensitivity
│   ├── utils/            # numba_ops, costs
│   ├── ui/               # 대시보드
│   └── examples/         # offline_demo.py, basic_usage.py
├── tests/                # 유닛 테스트
├── .env.example          # API 키 환경변수 틀 (값은 .env에, 커밋 금지)
└── pyproject.toml
```

</details>
