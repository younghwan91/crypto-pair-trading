"""Orders, exits and accounting that would cost real money if they were wrong."""

import dataclasses
import json
from datetime import datetime, timedelta, timezone

import pandas as pd
import pytest

from quantbox.core.config import Config, ExchangeConfig, RiskConfig, TradingMode
from quantbox.core.engine import TradingEngine
from quantbox.core.events import (
    FillEvent, OrderEvent, OrderSide, OrderType, SignalEvent, SignalType, create_pair_orders,
)
from quantbox.core.execution import (
    BacktestExecutionHandler, LiveExecutionHandler, OrderStateUnknown,
)
from quantbox.core.portfolio import Portfolio

NOW = datetime(2024, 1, 1, tzinfo=timezone.utc)


class ApiError(Exception):
    def __init__(self, code):
        super().__init__(f"code={code}")
        self.code = code


class FakeClient:
    """Binance futures stand-in that keeps the orders it accepted."""

    def __init__(self, testnet=False, price=100.0):
        self.testnet, self.price = testnet, price
        self.sent, self.orders = [], {}
        self.on_create = lambda n, params: None  # raise here to fail an attempt
        self.lookup_error = None

    def futures_exchange_info(self):
        return {'symbols': [
            {'symbol': s, 'quantityPrecision': 3, 'pricePrecision': 2, 'filters': [
                {'filterType': 'LOT_SIZE', 'stepSize': '0.1', 'minQty': '0.1'},
                {'filterType': 'PRICE_FILTER', 'tickSize': '0.01'},
                {'filterType': 'MIN_NOTIONAL', 'notional': '50'},
            ]} for s in ('AAA', 'BBB')
        ]}

    def futures_symbol_ticker(self, symbol):
        return {'price': str(self.price)}

    def futures_change_leverage(self, **kwargs):
        pass

    def accept(self, params):
        order = {'orderId': len(self.orders) + 1, 'status': 'FILLED',
                 'executedQty': str(params['quantity']), 'avgPrice': str(self.price)}
        self.orders[params['newClientOrderId']] = order
        return order

    def futures_create_order(self, **params):
        self.sent.append(params)
        self.on_create(len(self.sent), params)
        order = self.accept(params)
        if params.get('newOrderRespType') != 'RESULT':
            return {**order, 'status': 'NEW', 'executedQty': '0', 'avgPrice': '0.00'}
        return order

    def futures_get_order(self, symbol, origClientOrderId):
        if self.lookup_error:
            raise self.lookup_error
        if origClientOrderId not in self.orders:
            raise ApiError(-2013)
        return self.orders[origClientOrderId]


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    for name in ("BINANCE_API_KEY", "BINANCE_API_SECRET", "BINANCE_TESTNET"):
        monkeypatch.delenv(name, raising=False)


def make_config(mode=TradingMode.LIVE, testnet=False, **risk):
    return Config(
        mode=mode,
        exchange=ExchangeConfig(api_key="k", api_secret="s", testnet=testnet, retry_delay=0),
        risk=RiskConfig(**risk),
    )


def live(client):
    handler = LiveExecutionHandler(make_config(), client)
    handler.settle_seconds = 0
    return handler


def buy(quantity, **kwargs):
    return OrderEvent(symbol='AAA', side=OrderSide.BUY, quantity=quantity, **kwargs)


# --- live orders -----------------------------------------------------------

def test_live_fill_has_quantity_price_and_commission():
    fill = live(FakeClient()).execute_order(buy(1.0))
    assert (fill.fill_quantity, fill.fill_price) == (1.0, 100.0)
    assert fill.commission == pytest.approx(100.0 * RiskConfig().trading_fee)


def test_timeout_after_acceptance_does_not_send_twice():
    client = FakeClient()

    def accept_then_time_out(n, params):
        client.accept(params)
        raise TimeoutError
    client.on_create = accept_then_time_out

    fill = live(client).execute_order(buy(1.0))
    assert len(client.sent) == 1
    assert fill.fill_quantity == 1.0


def test_rejected_attempt_is_retried():
    client = FakeClient()

    def fail_first(n, params):
        if n == 1:
            raise ConnectionError
    client.on_create = fail_first

    assert live(client).execute_order(buy(1.0)).fill_quantity == 1.0
    assert len(client.sent) == 2


def test_unknown_order_state_is_not_resent():
    client = FakeClient()

    def fail(n, params):
        raise TimeoutError
    client.on_create = fail
    client.lookup_error = ConnectionError()

    with pytest.raises(OrderStateUnknown):
        live(client).execute_order(buy(1.0))
    assert len(client.sent) == 1


def test_order_that_shows_up_late_is_not_sent_twice(monkeypatch):
    client = FakeClient()

    def time_out(n, params):
        # The request is still travelling and is accepted while we wait
        monkeypatch.setattr("quantbox.core.execution.time.sleep", lambda s: client.accept(params))
        raise TimeoutError
    client.on_create = time_out

    assert live(client).execute_order(buy(1.0)).fill_quantity == 1.0
    assert len(client.sent) == 1


def test_quantity_is_rounded_without_float_loss_and_then_validated():
    handler = live(FakeClient())
    assert handler.round_quantity(0.3, 'AAA') == 0.3
    assert handler.round_quantity(0.39, 'AAA') == 0.3
    assert handler.round_quantity(0.3 - 0.1, 'AAA') == 0.2  # 0.19999999999999998
    client = FakeClient(price=90.0)
    assert live(client).execute_order(buy(0.59)) is None  # 53 before rounding, 45 after
    assert client.sent == []


def test_small_position_can_still_be_closed():
    client = FakeClient()
    fill = live(client).close_position('AAA', 0.1)  # 10 USDT, below the entry minimum
    assert fill.side == OrderSide.SELL
    assert client.sent[0]['reduceOnly'] == 'true'


def test_limit_order_is_refused():
    client = FakeClient()
    assert live(client).execute_order(buy(1.0, order_type=OrderType.LIMIT, price=90.0)) is None
    assert client.sent == []


def test_testnet_config_refuses_mainnet_client():
    config = make_config(testnet=True)
    with pytest.raises(RuntimeError):
        LiveExecutionHandler(config, FakeClient(testnet=False))
    LiveExecutionHandler(config, FakeClient(testnet=True))


# --- engine ----------------------------------------------------------------

def make_engine(mode=TradingMode.BACKTEST, client=None, **risk):
    engine = TradingEngine(make_config(mode, **risk), client)
    engine.execution.settle_seconds = 0
    engine.update_market_data(NOW, {s: {'close': 100.0} for s in ('AAA', 'BBB')})
    engine.process_events()
    return engine


def signal(engine, signal_type, hedge_ratio=1.0):
    engine.generate_signal('AAA', 'BBB', signal_type, z_score=-2.5, hedge_ratio=hedge_ratio)
    engine.process_events()


def test_paper_mode_never_sends_orders():
    client = FakeClient()
    engine = make_engine(TradingMode.PAPER, client)
    assert isinstance(engine.execution, BacktestExecutionHandler)
    signal(engine, SignalType.LONG)
    assert set(engine.portfolio.positions) == {'AAA', 'BBB'}
    assert client.sent == []


@pytest.mark.parametrize('exit_type', [
    SignalType.CLOSE_ALL, SignalType.EXIT_LONG, SignalType.EXIT_SHORT,
])
def test_exit_signal_flattens_the_pair(exit_type):
    engine = make_engine()
    signal(engine, SignalType.LONG, hedge_ratio=0.5)
    assert engine.portfolio.get_position_size('AAA') > 0 > engine.portfolio.get_position_size('BBB')
    signal(engine, exit_type, hedge_ratio=0.5)
    assert engine.portfolio.positions == {}


def test_exit_without_position_opens_nothing():
    engine = make_engine()
    signal(engine, SignalType.CLOSE_ALL)
    assert engine.portfolio.positions == {}


def test_drawdown_limit_blocks_entries_but_not_exits():
    engine = make_engine(max_drawdown=0.1)
    signal(engine, SignalType.LONG)
    engine.portfolio.peak_equity = engine.portfolio.total_equity * 2
    signal(engine, SignalType.CLOSE_ALL)
    assert engine.portfolio.positions == {}
    signal(engine, SignalType.LONG)
    assert engine.portfolio.positions == {}


@pytest.mark.parametrize('failing', ['AAA', 'BBB'])
def test_failed_leg_leaves_no_naked_position(failing):
    client = FakeClient()

    def reject(n, params):
        if params['symbol'] == failing:
            raise ApiError(-2019)
    client.on_create = reject

    engine = make_engine(TradingMode.LIVE, client)
    signal(engine, SignalType.LONG)
    assert engine.portfolio.positions == {}
    bought = sum(float(p['quantity']) for p in client.sent if p['symbol'] != failing and p['side'] == 'BUY')
    sold = sum(float(p['quantity']) for p in client.sent if p['symbol'] != failing and p['side'] == 'SELL')
    assert bought == sold


@pytest.mark.parametrize('hedge_ratio', [0.0, float('nan')])
def test_unusable_hedge_ratio_opens_nothing(hedge_ratio):
    engine = make_engine()
    signal(engine, SignalType.LONG, hedge_ratio)
    assert engine.portfolio.positions == {}


def test_negative_hedge_ratio_trades_both_legs_on_one_side():
    orders = create_pair_orders(
        SignalEvent(symbol1='AAA', symbol2='BBB', signal_type=SignalType.LONG, hedge_ratio=-0.5),
        capital=1500.0, price1=100.0, price2=10.0, fee_rate=0.0,
    )
    assert [o.side for o in orders] == [OrderSide.BUY, OrderSide.BUY]
    assert [o.quantity for o in orders] == pytest.approx([10.0, 50.0])


def test_exit_signal_cannot_be_sized_as_an_entry():
    with pytest.raises(ValueError):
        create_pair_orders(SignalEvent(signal_type=SignalType.CLOSE_ALL), 1000.0, 1.0, 1.0)


def test_run_live_needs_symbols_and_polls_them():
    engine = TradingEngine(make_config(TradingMode.PAPER), FakeClient())
    with pytest.raises(ValueError):
        engine.run_live(lambda *a: None)

    seen = {}

    def strategy(engine, timestamp, bars):
        seen.update(bars)
        engine.stop()
    engine.run_live(strategy, interval_seconds=0, symbols=['AAA'])
    assert seen['AAA']['close'] == 100.0


def next_bar(engine, hours=1, prices=None):
    engine.update_market_data(NOW + timedelta(hours=hours), {
        s: {'close': p} for s, p in (prices or {'AAA': 100.0, 'BBB': 100.0}).items()})
    engine.process_events()


def sizes(engine):
    return {s: p.quantity for s, p in engine.portfolio.positions.items()}


@pytest.mark.parametrize('unknown', ['AAA', 'BBB'])
def test_unknown_order_state_halts_trading(unknown):
    client = FakeClient()

    def time_out(n, params):
        if params['symbol'] == unknown:
            raise TimeoutError
    client.on_create = time_out
    client.lookup_error = ConnectionError()

    engine = make_engine(TradingMode.LIVE, client)
    signal(engine, SignalType.LONG)
    sent = len(client.sent)
    next_bar(engine)
    signal(engine, SignalType.LONG)
    assert engine.halted and len(client.sent) == sent


def test_failed_exit_leg_is_retried_on_the_next_bar():
    client = FakeClient()
    engine = make_engine(TradingMode.LIVE, client)
    signal(engine, SignalType.LONG)

    def reject_bbb(n, params):
        if params['symbol'] == 'BBB':
            raise ApiError(-1003)
    client.on_create = reject_bbb
    signal(engine, SignalType.CLOSE_ALL)
    assert set(sizes(engine)) == {'BBB'}

    client.on_create = lambda n, params: None
    next_bar(engine)
    assert sizes(engine) == {}


@pytest.mark.parametrize('partial', ['AAA', 'BBB'])
def test_partial_fill_keeps_the_legs_in_proportion(partial):
    client = FakeClient()
    accept = client.accept

    def accept_partially(params):
        order = accept(params)
        if params['symbol'] == partial and 'reduceOnly' not in params:
            order.update(status='EXPIRED', executedQty='1.0')
        return order
    client.accept = accept_partially

    engine = make_engine(TradingMode.LIVE, client)
    signal(engine, SignalType.LONG)
    assert sizes(engine)['AAA'] == pytest.approx(1.0, abs=0.11)
    assert sizes(engine)['BBB'] == pytest.approx(-1.0, abs=0.11)


def test_two_entry_signals_in_one_batch_open_one_position():
    engine = make_engine()
    for _ in range(2):
        engine.generate_signal('AAA', 'BBB', SignalType.LONG, z_score=-2.5, hedge_ratio=1.0)
    engine.process_events()
    assert len(engine.execution.fill_history) == 2


def test_repeated_exit_does_not_flip_the_position():
    engine = make_engine()
    signal(engine, SignalType.LONG)
    for _ in range(2):
        engine.generate_signal('AAA', 'BBB', SignalType.CLOSE_ALL, z_score=0.0, hedge_ratio=1.0)
    engine.process_events()
    assert sizes(engine) == {}


def test_pair_with_an_untradable_leg_sends_nothing():
    client = FakeClient()
    engine = make_engine(TradingMode.LIVE, client)
    signal(engine, SignalType.LONG, hedge_ratio=0.04)  # BBB below 50 USDT
    assert client.sent == [] and sizes(engine) == {}


def test_entry_needs_a_current_price():
    engine = make_engine()
    next_bar(engine, prices={'AAA': 100.0})
    signal(engine, SignalType.LONG)
    assert sizes(engine) == {}


def test_broken_callback_does_not_swallow_an_exit():
    engine = make_engine(TradingMode.PAPER, FakeClient())
    signal(engine, SignalType.LONG)

    def broken(event):
        raise ValueError
    engine.on_signal(broken)
    signal(engine, SignalType.CLOSE_ALL)
    assert sizes(engine) == {}


def test_live_starts_flat_and_from_the_real_balance():
    client = FakeClient()
    client.futures_account_balance = lambda: [{'asset': 'USDT', 'availableBalance': '2000'}]
    client.futures_account = lambda: {'positions': [
        {'symbol': 'AAA', 'positionAmt': '1', 'entryPrice': '100', 'unrealizedProfit': '0', 'leverage': '1'}]}
    engine = TradingEngine(make_config(), client)
    with pytest.raises(RuntimeError, match='AAA'):
        engine.run_live(lambda *a: None, symbols=['AAA'])

    client.futures_account = lambda: {'positions': []}
    engine.run_live(lambda engine, *a: engine.stop(), interval_seconds=0, symbols=['AAA'])
    assert engine.portfolio.cash == 2000

    def fail():
        raise ConnectionError
    client.futures_account = fail
    with pytest.raises(ConnectionError):
        engine.run_live(lambda *a: None, symbols=['AAA'])


# --- portfolio accounting --------------------------------------------------

def fill(side, quantity, price, commission=0.0):
    return FillEvent(symbol='AAA', side=side, fill_quantity=quantity, fill_price=price, commission=commission)


def test_reversal_starts_a_new_position():
    p = Portfolio(initial_capital=1000.0)
    p.process_fill(fill(OrderSide.BUY, 1, 100, commission=1))
    p.process_fill(fill(OrderSide.SELL, 3, 110, commission=3))  # +10, now short 2 @ 110
    assert p.positions['AAA'].avg_entry_price == 110
    p.process_fill(fill(OrderSide.BUY, 2, 105, commission=2))  # +10
    assert [t['realized_pnl'] for t in p.trades] == [10, 10]
    assert [t['entry_price'] for t in p.trades] == [100, 110]
    assert [t['commission'] for t in p.trades] == pytest.approx([2, 4])
    assert p.total_realized_pnl == 20
    assert p.total_equity == pytest.approx(1000 + 20 - 6)


def test_realized_pnl_and_commission_survive_the_close():
    p = Portfolio(initial_capital=1000.0)
    p.process_fill(fill(OrderSide.BUY, 1, 100, commission=1))
    p.process_fill(fill(OrderSide.SELL, 1, 110, commission=1))
    p.record_snapshot()
    assert p.positions == {}
    assert p.total_realized_pnl == 10
    assert p.get_performance_metrics()['total_commission'] == 2


# --- config ----------------------------------------------------------------

def test_credentials_are_not_in_repr_or_saved_file(tmp_path):
    config = Config(exchange=ExchangeConfig(api_key="my-key", api_secret="my-secret"))
    path = tmp_path / "config.json"
    config.save(path)
    for text in (repr(config), path.read_text()):
        assert "my-key" not in text and "my-secret" not in text


def test_config_file_round_trip_keeps_every_setting(tmp_path):
    config = make_config(TradingMode.PAPER, max_drawdown=0.07, leverage=2)
    config.strategy.max_holding_periods = 7
    path = tmp_path / "config.json"
    config.save(path)
    loaded = Config.from_file(path)
    for section in ('strategy', 'risk', 'data', 'backtest', 'optimization'):
        assert dataclasses.asdict(getattr(loaded, section)) == dataclasses.asdict(getattr(config, section))
    assert loaded.mode == TradingMode.PAPER


def test_config_file_with_credentials_is_refused(tmp_path):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({'exchange': {'api_key': 'x'}}))
    with pytest.raises(ValueError):
        Config.from_file(path)


@pytest.mark.parametrize("value, expected", [("on", True), (" TRUE ", True), ("0", False), ("", False)])
def test_testnet_flag_spellings(monkeypatch, value, expected):
    monkeypatch.setenv("BINANCE_TESTNET", value)
    assert ExchangeConfig().testnet is expected


def test_mistyped_testnet_flag_is_not_mainnet(monkeypatch):
    monkeypatch.setenv("BINANCE_TESTNET", "ture")
    with pytest.raises(ValueError, match="BINANCE_TESTNET"):
        ExchangeConfig()


def test_saved_config_does_not_turn_the_testnet_off(monkeypatch, tmp_path):
    Config().save(str(tmp_path / "c.json"))
    assert Config.from_file(str(tmp_path / "c.json")).exchange.testnet is False
    monkeypatch.setenv("BINANCE_TESTNET", "true")
    assert Config.from_file(str(tmp_path / "c.json")).exchange.testnet is True


def test_testnet_flag_comes_from_env(monkeypatch):
    monkeypatch.setenv("BINANCE_TESTNET", "true")
    assert ExchangeConfig().testnet is True
    assert ExchangeConfig(testnet=False).testnet is False


@pytest.mark.parametrize('filled', ['0', '1.0'])
def test_unsettled_order_halts_instead_of_counting_as_rejected(filled):
    client = FakeClient()
    accept = client.accept

    def leave_open(params):
        order = accept(params)
        if params['symbol'] == 'BBB':
            order.update(status='NEW' if filled == '0' else 'PARTIALLY_FILLED', executedQty=filled)
        return order
    client.accept = leave_open

    engine = make_engine(TradingMode.LIVE, client)
    signal(engine, SignalType.LONG)
    assert engine.halted
    assert [p['symbol'] for p in client.sent] == ['AAA', 'BBB']  # nothing unwound blindly


def test_order_that_settles_after_a_moment_is_booked():
    client = FakeClient()
    accept = client.accept

    def settle_on_lookup(params):
        order = accept(params)
        return {**order, 'status': 'NEW', 'executedQty': '0', 'avgPrice': '0'}
    client.accept = settle_on_lookup
    assert live(client).execute_order(buy(1.0)).fill_quantity == 1.0


def test_partly_filled_exit_is_finished_on_the_next_bar():
    client = FakeClient()
    engine = make_engine(TradingMode.LIVE, client)
    signal(engine, SignalType.LONG)
    accept = client.accept

    def expire(params):
        order = accept(params)
        if params['symbol'] == 'BBB':
            order.update(status='EXPIRED', executedQty='1.0')
        return order
    client.accept = expire
    signal(engine, SignalType.CLOSE_ALL)
    assert set(sizes(engine)) == {'BBB'}

    client.accept = accept
    next_bar(engine)
    assert sizes(engine) == {}


def test_rejected_unwind_is_retried_without_closing_the_hedged_part():
    client = FakeClient()
    accept = client.accept

    def fill_bbb_partly(params):
        order = accept(params)
        if params['symbol'] == 'BBB':
            order.update(status='EXPIRED', executedQty='1.0')
        return order

    def reject_unwind(n, params):
        if 'reduceOnly' in params:
            raise ApiError(-1003)
    client.accept, client.on_create = fill_bbb_partly, reject_unwind
    engine = make_engine(TradingMode.LIVE, client)
    signal(engine, SignalType.LONG)
    assert sizes(engine)['AAA'] > 4

    client.accept, client.on_create = accept, lambda n, params: None
    next_bar(engine)
    assert sizes(engine)['AAA'] == pytest.approx(1.0, abs=0.11)
    assert sizes(engine)['BBB'] == -1.0


@pytest.mark.parametrize('side, expected', [(OrderSide.BUY, 101.0), (OrderSide.SELL, 99.0)])
def test_simulated_fills_pay_slippage_on_a_flat_bar(side, expected):
    # Paper bars have open == high == low == close
    engine = TradingEngine(make_config(TradingMode.PAPER, slippage=0.01), FakeClient())
    engine.update_market_data(NOW, engine._fetch_current_data(['AAA']))
    fill = engine.execution.execute_order(OrderEvent(symbol='AAA', side=side, quantity=1.0))
    assert fill.fill_price == pytest.approx(expected)


@pytest.mark.parametrize('kind, direction', [(SignalType.LONG, 1), (SignalType.SHORT, -1)])
def test_engine_backtest_books_the_pair_pnl(kind, direction):
    index = pd.date_range('2024-01-01', periods=4, freq='h')
    data = {s: pd.DataFrame({c: p for c in ('Open', 'High', 'Low', 'Close')}, index=index, dtype=float)
            for s, p in (('AAA', [100, 100, 110, 110]), ('BBB', [100] * 4))}
    seen = []

    def strategy(engine, timestamp, bars):
        seen.append(timestamp)
        if timestamp in (index[0], index[2]):
            engine.generate_signal('AAA', 'BBB', kind if timestamp == index[0] else SignalType.CLOSE_ALL,
                                   z_score=0.0, hedge_ratio=1.0)
    engine = TradingEngine(make_config(TradingMode.BACKTEST, trading_fee=0.0, slippage=0.0))
    results = engine.run_backtest(data, strategy, progress=False)

    bought = engine.execution.fill_history[0].fill_quantity
    assert seen == list(index) and engine.portfolio.positions == {}
    assert engine.portfolio.total_equity == pytest.approx(
        engine.portfolio.initial_capital + direction * bought * 10.0)
    assert len(results['equity_curve']) == 4


def test_engine_trade_figures_are_net_of_commission():
    # AAA gains 0.5 per unit before a 1% fee each way: a loss
    engine = make_engine(trading_fee=0.01, slippage=0.0)
    signal(engine, SignalType.LONG)
    next_bar(engine, prices={'AAA': 100.5, 'BBB': 100.0})
    signal(engine, SignalType.CLOSE_ALL)
    engine.portfolio.record_snapshot()
    metrics = engine.portfolio.get_performance_metrics()
    assert metrics['total_trades'] == 2 and metrics['winning_trades'] == 0
    assert metrics['avg_trade_pnl'] * 2 == pytest.approx(metrics['final_equity'] - 10000.0)


def test_paper_run_records_equity_and_shows_strategy_errors(caplog, monkeypatch):
    monkeypatch.setattr('time.sleep', lambda s: None)
    engine = TradingEngine(make_config(TradingMode.PAPER), FakeClient())
    calls = []

    def strategy(engine, timestamp, bars):
        calls.append(timestamp)
        if len(calls) == 1:
            raise KeyError('BTCUSDT')
        engine.stop()
    engine.run_live(strategy, interval_seconds=0, symbols=['AAA'])
    assert "KeyError('BTCUSDT')" in caplog.text and 'Traceback' in caplog.text
    assert len(engine.get_results()['equity_curve']) == 2


def test_config_names_unknown_settings_and_accepts_mode_text(tmp_path):
    path = tmp_path / "c.json"
    path.write_text(json.dumps({'riskk': {}}))
    with pytest.raises(ValueError, match='riskk'):
        Config.from_file(path)
    assert Config(mode='paper').mode is TradingMode.PAPER


def test_exit_of_a_skipped_pair_leaves_the_other_pair_hedged():
    engine = TradingEngine(make_config(TradingMode.BACKTEST))
    engine.update_market_data(NOW, {s: {'close': 100.0} for s in 'ABC'})
    for kind in (SignalType.LONG, SignalType.CLOSE_ALL):
        for second in 'BC' if kind == SignalType.LONG else 'C':
            engine.generate_signal('A', second, kind, z_score=-2.5, hedge_ratio=1.0)
        engine.process_events()
        assert set(sizes(engine)) == {'A', 'B'}
    engine.generate_signal('A', 'B', SignalType.CLOSE_ALL, z_score=0.0, hedge_ratio=1.0)
    engine.process_events()
    assert sizes(engine) == {}


def test_exit_goes_out_when_the_strategy_fails_after_it(monkeypatch):
    monkeypatch.setattr('time.sleep', lambda s: None)
    engine = make_engine(TradingMode.PAPER, FakeClient())
    signal(engine, SignalType.LONG)

    def strategy(engine, timestamp, bars):
        engine.generate_signal('AAA', 'BBB', SignalType.CLOSE_ALL, z_score=0.0, hedge_ratio=1.0)
        engine.stop()
        raise KeyError('x')
    engine.run_live(strategy, interval_seconds=0, symbols=['AAA', 'BBB'])
    assert sizes(engine) == {}
