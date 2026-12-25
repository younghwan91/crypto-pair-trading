"""
Main trading engine that orchestrates all components.

Provides unified interface for both backtesting and live trading.
"""

import logging
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Callable, Any
import pandas as pd
import numpy as np
from tqdm import tqdm

from quantbox.core.config import Config, TradingMode
from quantbox.core.events import (
    EventQueue, EventType, Event, MarketEvent, SignalEvent, 
    OrderEvent, FillEvent, OrderSide, SignalType, EXIT_SIGNALS, create_pair_orders
)
from quantbox.core.portfolio import Portfolio
from quantbox.core.timeline import bars_by_time, build_timeline, drop_bad_bars
from quantbox.core.execution import (
    ExecutionHandler, BacktestExecutionHandler, LiveExecutionHandler,
    OrderStateUnknown, create_execution_handler
)


logger = logging.getLogger('TradingEngine')


class TradingEngine:
    """
    Main trading engine that coordinates all components.
    
    Provides unified interface for backtest and live trading,
    ensuring identical logic execution in both modes.
    """
    
    def __init__(
        self,
        config: Config,
        client=None
    ):
        self.config = config
        self.client = client
        
        # Initialize components
        self.portfolio = Portfolio(
            initial_capital=config.backtest.initial_capital,
            trading_fee=config.risk.trading_fee,
            slippage=config.risk.slippage
        )
        
        self.execution = create_execution_handler(config, client)
        self.event_queue = EventQueue()
        
        # Strategy registry
        self.strategies: Dict[str, Any] = {}
        self.active_strategy: Optional[str] = None
        
        # Market data
        self.current_prices: Dict[str, float] = {}
        self.current_time: datetime = datetime.now(timezone.utc)
        
        # Callbacks for custom event handling
        self._on_signal_callbacks: List[Callable] = []
        self._on_fill_callbacks: List[Callable] = []
        self._on_bar_callbacks: List[Callable] = []
        
        # State
        self.is_running = False
        
        self.halted = False
        
        # Pair entries in flight, keyed by the signal that created them
        self._entries: Dict[str, Dict] = {}
        self._entering: set = set()  # their symbols
        self._owner: Dict[str, frozenset] = {}  # symbol -> pair that opened it
        self._unclosed: Dict[str, float] = {}  # quantity a closing order left open
        self._price_time: Dict[str, datetime] = {}
        
        # Register event handlers
        self._setup_event_handlers()
        
        logger.info(f"TradingEngine initialized in {config.mode.value} mode")
    
    def _setup_event_handlers(self):
        """Setup event handlers for the event queue."""
        self.event_queue.register_handler(EventType.SIGNAL, self._handle_signal)
        self.event_queue.register_handler(EventType.ORDER, self._handle_order)
        self.event_queue.register_handler(EventType.FILL, self._handle_fill)
        self.event_queue.register_handler(EventType.MARKET, self._handle_market)
    
    def register_strategy(self, name: str, strategy):
        """Name a strategy for the strategy_id of signals. It is run by your strategy_func."""
        self.strategies[name] = strategy
        if not self.active_strategy:
            self.active_strategy = name
        logger.info(f"Registered strategy: {name}")
    
    def set_active_strategy(self, name: str):
        """Choose whose name goes into the strategy_id of signals."""
        if name not in self.strategies:
            raise ValueError(f"Strategy '{name}' not registered")
        self.active_strategy = name
    
    def on_signal(self, callback: Callable):
        """Register callback for signal events."""
        self._on_signal_callbacks.append(callback)
    
    def on_fill(self, callback: Callable):
        """Register callback for fill events."""
        self._on_fill_callbacks.append(callback)
    
    def on_bar(self, callback: Callable):
        """Register callback for new bar events."""
        self._on_bar_callbacks.append(callback)
    
    def _handle_market(self, event: MarketEvent):
        """Handle new market data."""
        self.current_prices[event.symbol] = event.close
        self.portfolio.update_prices(self.current_prices)
    
    def _handle_signal(self, event: SignalEvent):
        """Handle trading signal."""
        logger.info(
            f"Signal: {event.signal_type.value} {event.symbol1}/{event.symbol2} "
            f"z-score: {event.z_score:.3f}"
        )
        
        self._run_callbacks(self._on_signal_callbacks, event)
        
        # Check if we should act on signal
        if not self._validate_signal(event):
            return
        
        # Exits close what is held; they are never sized as new orders
        if event.signal_type in EXIT_SIGNALS:
            # The strategy may believe it holds a pair whose entry was skipped;
            # a leg opened for another pair must keep its hedge
            pair = frozenset((event.symbol1, event.symbol2))
            for symbol in (event.symbol1, event.symbol2):
                if self._owner.get(symbol, pair) == pair:
                    self._queue_close(symbol)
                else:
                    logger.warning(f"Not closing {symbol}: it belongs to another pair")
            return
        
        # Generate orders from signal
        orders = self._generate_orders_from_signal(event)
        
        # Check both legs first: opening one that cannot be hedged only costs fees
        for order in orders:
            valid, message = self.execution.check_order(order)
            if not valid:
                logger.error(f"Skipping {event.symbol1}/{event.symbol2}: {order.symbol}: {message}")
                return
        
        if orders:
            self._entries[event.event_id] = {'first': None, 'failed': False, 'ratio': 1.0}
            self._entering.update((event.symbol1, event.symbol2))
            pair = frozenset((event.symbol1, event.symbol2))
            self._owner.update({event.symbol1: pair, event.symbol2: pair})
        for order in orders:
            self.event_queue.put(order)
    
    def _validate_signal(self, signal: SignalEvent) -> bool:
        """Validate if signal should be acted upon."""
        # Exits reduce risk: no entry limit may block them, least of all the
        # drawdown limit, which would trap a losing position.
        if signal.signal_type in EXIT_SIGNALS:
            return True
        
        if self.halted or self._entering & {signal.symbol1, signal.symbol2}:
            logger.debug("Halted or already entering, skipping signal")
            return False
        
        # Check position limits
        if self.portfolio.has_position(signal.symbol1) or \
           self.portfolio.has_position(signal.symbol2):
            logger.debug("Already have position for pair, skipping signal")
            return False
        
        # Check drawdown limit
        if self.portfolio.current_drawdown > self.config.risk.max_drawdown:
            logger.warning(f"Max drawdown exceeded, skipping signal")
            return False
        
        return True
    
    def _generate_orders_from_signal(self, signal: SignalEvent) -> List[OrderEvent]:
        """Generate orders from a trading signal."""
        # Get prices
        price1 = self.current_prices.get(signal.symbol1, 0)
        price2 = self.current_prices.get(signal.symbol2, 0)
        
        if price1 <= 0 or price2 <= 0:
            logger.error("Invalid prices for order generation")
            return []
        
        for symbol in (signal.symbol1, signal.symbol2):
            if self._price_time.get(symbol) != self.current_time:
                logger.error(f"No current price for {symbol}, skipping entry")
                return []
        
        if not np.isfinite(signal.hedge_ratio) or signal.hedge_ratio == 0:
            logger.error(f"Invalid hedge ratio for order generation: {signal.hedge_ratio}")
            return []
        
        # Calculate position size
        available_capital = self.portfolio.cash * self.config.risk.max_position_size
        
        # Create pair orders
        orders = create_pair_orders(
            signal=signal,
            capital=available_capital,
            price1=price1,
            price2=price2,
            fee_rate=self.config.risk.trading_fee
        )
        
        return orders
    
    def _handle_order(self, event: OrderEvent):
        """Handle order event."""
        if self.halted:
            logger.error(f"Halted, not sending {event.side.value} {event.quantity:.6f} {event.symbol}")
            return
        
        if event.reduce_only:
            # Never more than what is held: a repeated exit must not flip it
            held = self.portfolio.get_position_size(event.symbol)
            if held == 0 or (held > 0) == (event.side == OrderSide.BUY):
                return
            event = replace(event, quantity=min(event.quantity, abs(held)))
        
        entry = self._entries.get(event.parent_order_id) if event.is_pair_order else None
        if entry is not None:
            if entry['failed']:
                logger.error(f"Skipping {event.symbol}: the other leg was not filled")
                return
            # Hedge what the first leg really filled
            event = replace(event, quantity=event.quantity * entry['ratio'])
        
        logger.debug(f"Order: {event.side.value} {event.quantity:.6f} {event.symbol}")
        try:
            fill = self.execution.execute_order(event)
        except OrderStateUnknown as e:
            self.halt(str(e))
            return
        
        if fill:
            # Book it now: later orders in the queue depend on the position
            self.event_queue.process(fill)
        
        if entry is not None:
            self._settle_leg(event, fill, entry)
        elif event.reduce_only:
            requested = self.execution.round_quantity(event.quantity, event.symbol)
            missing = requested - (fill.fill_quantity if fill else 0.0)
            if missing > requested * 1e-6:
                logger.error(f"{missing:g} {event.symbol} not closed; retried on the next bar")
                self._unclosed[event.symbol] = missing
    
    def _settle_leg(self, order: OrderEvent, fill: Optional[FillEvent], entry: Dict):
        """Keep both legs of an entry in proportion, also after partial fills."""
        requested = self.execution.round_quantity(order.quantity, order.symbol)
        filled = min(1.0, fill.fill_quantity / requested) if fill else 0.0
        
        if entry['first'] is None:
            entry['first'] = fill
            entry['failed'] = fill is None
            entry['ratio'] = fill.fill_quantity / order.quantity if fill else 0.0
        elif filled < 1.0:
            first = entry['first']
            logger.error(
                f"{order.symbol} leg filled {filled:.0%}; unwinding the unhedged part of {first.symbol}"
            )
            self.event_queue.put(OrderEvent(
                symbol=first.symbol,
                side=OrderSide.SELL if first.side == OrderSide.BUY else OrderSide.BUY,
                quantity=first.fill_quantity * (1 - filled),
                reduce_only=True
            ))
    
    def halt(self, reason: str):
        """Stop trading because the real position is no longer known."""
        self.halted = True
        self.is_running = False
        logger.critical(f"Trading halted: {reason}. Book: {self._describe_positions()}")
    
    def _describe_positions(self) -> str:
        return ", ".join(
            f"{symbol} {pos.quantity:g}" for symbol, pos in self.portfolio.positions.items()
        ) or "no positions"
    
    def _handle_fill(self, event: FillEvent):
        """Handle fill event."""
        logger.info(
            f"Fill: {event.side.value} {event.fill_quantity:.6f} {event.symbol} "
            f"@ {event.fill_price:.4f}"
        )
        
        # Update portfolio
        self.portfolio.process_fill(event)
        
        self._run_callbacks(self._on_fill_callbacks, event)
    
    def _run_callbacks(self, callbacks: List[Callable], *args):
        """While trading, a broken callback must not swallow an exit."""
        for callback in callbacks:
            try:
                callback(*args)
            except Exception:
                if self.config.mode == TradingMode.BACKTEST:
                    raise
                logger.exception("Callback failed")
    
    def update_market_data(
        self,
        timestamp: datetime,
        data: Dict[str, Dict[str, float]]
    ):
        """
        Update market data.
        
        Args:
            timestamp: Current timestamp
            data: Dict of symbol -> {open, high, low, close, volume}
        """
        self.current_time = timestamp
        self.portfolio.update_time(timestamp)
        
        # Update prices
        for symbol, ohlcv in data.items():
            self.current_prices[symbol] = ohlcv['close']
            self._price_time[symbol] = timestamp
            
            # Create market event
            market_event = MarketEvent(
                timestamp=timestamp,
                symbol=symbol,
                open=ohlcv.get('open', 0),
                high=ohlcv.get('high', 0),
                low=ohlcv.get('low', 0),
                close=ohlcv['close'],
                volume=ohlcv.get('volume', 0)
            )
            self.event_queue.put(market_event)
        
        # Update execution handler for backtest
        if isinstance(self.execution, BacktestExecutionHandler):
            self.execution.update_market_data(timestamp, self.current_prices)
        
        self._run_callbacks(self._on_bar_callbacks, timestamp, data)
    
    def process_events(self):
        """Process all events in the queue."""
        # Retry closes that failed on an earlier bar
        retry, self._unclosed = self._unclosed, {}
        for symbol, quantity in retry.items():
            self._queue_close(symbol, quantity)
        
        self.event_queue.process_all()
        self._entries.clear()
        self._entering.clear()
    
    def generate_signal(
        self,
        symbol1: str,
        symbol2: str,
        signal_type: SignalType,
        z_score: float,
        hedge_ratio: float,
        **kwargs
    ):
        """Generate a trading signal."""
        signal = SignalEvent(
            signal_type=signal_type,
            symbol1=symbol1,
            symbol2=symbol2,
            z_score=z_score,
            hedge_ratio=hedge_ratio,
            strategy_id=self.active_strategy or "",
            metadata=kwargs
        )
        self.event_queue.put(signal)
    
    def close_pair_position(self, symbol1: str, symbol2: str):
        """Close a pair position."""
        for symbol in (symbol1, symbol2):
            self._queue_close(symbol)
    
    def _queue_close(self, symbol: str, quantity: Optional[float] = None):
        """Queue the order that closes a position, or only the given quantity of it."""
        held = self.portfolio.get_position_size(symbol)
        if abs(held) > 1e-10:
            self.event_queue.put(OrderEvent(
                symbol=symbol,
                side=OrderSide.SELL if held > 0 else OrderSide.BUY,
                quantity=abs(held) if quantity is None else quantity,
                reduce_only=True
            ))
    
    def run_backtest(
        self,
        data: Dict[str, pd.DataFrame],
        strategy_func: Callable,
        progress: bool = True
    ) -> Dict:
        """
        Run backtest on historical data.
        
        Args:
            data: Dict of symbol -> OHLCV DataFrame
            strategy_func: Function that generates signals
            progress: Show progress bar
            
        Returns:
            Dict with 'metrics' (a dict, see Portfolio.get_performance_metrics),
            'equity_curve' and 'trades'. BacktestAnalyzer and the dashboard
            expect the results of BacktestRunner, not these.
        """
        if self.config.mode != TradingMode.BACKTEST:
            raise ValueError("Engine must be in BACKTEST mode")
        
        self.is_running = True
        self.portfolio.reset()
        self._owner.clear()
        
        data = drop_bad_bars(data)
        timestamps = build_timeline(data)
        bars = {symbol: bars_by_time(df) for symbol, df in data.items()}
        
        logger.info(f"Starting backtest with {len(timestamps)} bars")
        
        iterator = tqdm(timestamps, desc="Backtesting") if progress else timestamps
        
        for timestamp in iterator:
            if not self.is_running:
                break
            
            # Gather data for all symbols at this timestamp
            bar_data = {s: b[timestamp] for s, b in bars.items() if timestamp in b}
            
            # Update market data
            self.update_market_data(timestamp, bar_data)
            
            # Run strategy logic
            strategy_func(self, timestamp, bar_data)
            
            # Process all events
            self.process_events()
            
            # Record portfolio snapshot
            self.portfolio.record_snapshot()
        
        self.is_running = False
        
        # Return results
        return {
            'metrics': self.portfolio.get_performance_metrics(),
            'equity_curve': self.portfolio.get_equity_dataframe(),
            'trades': self.portfolio.get_trades_dataframe()
        }
    
    def run_live(
        self,
        strategy_func: Callable,
        interval_seconds: int = 60,
        symbols: Optional[List[str]] = None
    ):
        """
        Run live trading loop. In PAPER mode prices come from the exchange
        client but fills are simulated; no order is sent.
        
        Args:
            strategy_func: Function that generates signals
            interval_seconds: Seconds between strategy updates
            symbols: Symbols to poll (default: those already in current_prices)
        """
        import time
        
        if self.config.mode == TradingMode.BACKTEST:
            raise ValueError("Cannot run live trading in BACKTEST mode")
        
        if not self.client:
            raise ValueError("Exchange client required for live trading")
        
        tracked = list(symbols) if symbols else list(self.current_prices)
        if not tracked:
            raise ValueError("No symbols to trade: pass symbols=[...]")
        
        if isinstance(self.execution, LiveExecutionHandler):
            self._start_from_account()
        
        self.is_running = True
        logger.info("Starting live trading loop")
        
        try:
            while self.is_running:
                try:
                    # Get current market data
                    bar_data = self._fetch_current_data(tracked)
                    
                    # Update market data
                    self.update_market_data(datetime.now(timezone.utc), bar_data)
                    
                    # Run strategy
                    try:
                        strategy_func(self, datetime.now(timezone.utc), bar_data)
                    except Exception as e:
                        logger.exception(f"Strategy failed: {e!r}")
                    
                    # Process events, also after a failure: exits must go out
                    self.process_events()
                    self.portfolio.record_snapshot()
                    
                    # Wait for next interval
                    time.sleep(interval_seconds)
                    
                except Exception as e:
                    logger.exception(f"Error in live trading loop: {e!r}")
                    time.sleep(10)
                    
        except KeyboardInterrupt:
            logger.warning(
                f"Live trading stopped by user. Book: {self._describe_positions()}. "
                "An order interrupted in flight is not in it: check the exchange."
            )
            self.stop()
    
    def _start_from_account(self):
        """Size positions from the real balance, and only start from a flat account."""
        positions = self.execution.get_open_positions()
        if positions:
            held = ", ".join(f"{p['symbol']} {p['quantity']:g}" for p in positions)
            raise RuntimeError(
                f"The account already holds {held}. The engine cannot manage positions "
                "it did not open; close them before starting."
            )
        balance = self.execution.get_account_balance(self.config.data.quote_currency)
        if balance <= 0:
            raise RuntimeError(f"No {self.config.data.quote_currency} balance to trade with")
        self.portfolio.initial_capital = balance
        self.portfolio.reset()
    
    def _fetch_current_data(self, symbols: List[str]) -> Dict[str, Dict]:
        """Fetch current market data from exchange."""
        data = {}
        
        for symbol in symbols:
            try:
                ticker = self.client.futures_symbol_ticker(symbol=symbol)
                data[symbol] = {
                    'open': float(ticker['price']),
                    'high': float(ticker['price']),
                    'low': float(ticker['price']),
                    'close': float(ticker['price']),
                    'volume': 0
                }
            except Exception as e:
                logger.warning(f"Failed to fetch data for {symbol}: {e}")
        
        return data
    
    def stop(self):
        """Stop the trading engine."""
        self.is_running = False
        logger.info("Trading engine stopped")
    
    def get_results(self) -> Dict:
        """Get current results/metrics."""
        return {
            'metrics': self.portfolio.get_performance_metrics(),
            'equity_curve': self.portfolio.get_equity_dataframe(),
            'trades': self.portfolio.get_trades_dataframe(),
            'current_positions': {
                symbol: {
                    'quantity': pos.quantity,
                    'avg_price': pos.avg_entry_price,
                    'current_price': pos.current_price,
                    'unrealized_pnl': pos.unrealized_pnl
                }
                for symbol, pos in self.portfolio.positions.items()
            }
        }
