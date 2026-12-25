"""
Backtest runner with comprehensive simulation capabilities.
"""

import logging
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Callable, Any, Tuple
import pandas as pd
import numpy as np
from dataclasses import dataclass
from tqdm import tqdm

from quantbox.core.config import Config
from quantbox.core.timeline import bars_by_time, build_timeline, drop_bad_bars, infer_periods_per_year
from quantbox.core.events import SignalType, SignalEvent, EXIT_SIGNALS
from quantbox.strategy.pair_strategy import PairTradingStrategy
from quantbox.strategy.filters import create_default_pipeline
from quantbox.strategy.pair_selector import PairSelector, PairCandidate


logger = logging.getLogger('BacktestRunner')


@dataclass
class BacktestConfig:
    """Configuration for backtest run."""
    initial_capital: float = 10000.0
    trading_fee: float = 0.0005
    slippage: float = 0.001
    
    # Window settings
    formation_periods: int = 240
    trading_periods: int = 24
    window_shift: Optional[int] = None  # Bars between windows (default: trading_periods)
    
    # Strategy parameters
    entry_zscore: float = 2.0
    exit_zscore: float = 0.5
    stop_loss_zscore: float = 3.5
    max_holding_periods: int = 100
    
    # Pair selection
    max_pairs_per_window: int = 10
    min_correlation: float = 0.5
    max_cointegration_pvalue: float = 0.05
    
    def __post_init__(self):
        if self.window_shift is None:
            self.window_shift = self.trading_periods
        # Optimizers sample floats; bar and pair counts must be integers
        for name in ('formation_periods', 'trading_periods', 'window_shift',
                     'max_holding_periods', 'max_pairs_per_window'):
            value = int(round(getattr(self, name)))
            if value < 1:
                raise ValueError(f"{name} must be at least 1, got {value}")
            setattr(self, name, value)
        if self.window_shift < self.trading_periods:
            raise ValueError(
                "window_shift must not be smaller than trading_periods: overlapping "
                "trading windows would hold and count the same bars twice"
            )


@dataclass
class TradeRecord:
    """Record of a completed trade."""
    pair: Tuple[str, str]
    entry_time: datetime
    exit_time: datetime
    entry_z_score: float
    exit_z_score: float
    entry_spread: float
    exit_spread: float
    signal: int  # 1 for long, -1 for short
    pnl: float
    pnl_pct: float
    bars_held: int
    exit_reason: str
    hedge_ratio: float


class BacktestRunner:
    """
    Comprehensive backtest runner for pair trading.
    
    Features:
    - Rolling window backtesting
    - Transaction cost modeling
    
    This is a simulation of its own, without the orders, position limits and
    drawdown limit of TradingEngine. See also WalkForwardAnalysis and
    monte_carlo_analysis.
    """
    
    def __init__(
        self,
        config: BacktestConfig = None,
        selection_cache: Dict = None
    ):
        """
        Args:
            config: Backtest settings
            selection_cache: Dict that keeps the pairs found by the default
                selector. Share one between runs on the SAME data, as the
                optimizers do: most parameters do not change the selection,
                which takes nearly all the time.
        """
        self.config = config or BacktestConfig()
        if not isinstance(self.config, BacktestConfig):
            raise TypeError("BacktestRunner needs quantbox.backtest.BacktestConfig, "
                            f"not {type(config).__module__}.{type(config).__name__}")
        self.selection_cache = selection_cache
        
        # Results storage
        self.trades: List[TradeRecord] = []
        self.equity_curve: List[Dict] = []
        self.pair_performance: Dict[Tuple, List[TradeRecord]] = {}
        
        # State
        self.current_capital = self.config.initial_capital
        self.peak_capital = self.config.initial_capital
    
    def run_backtest(
        self,
        data: Dict[str, pd.DataFrame],
        pair_selector: PairSelector = None,
        strategy: PairTradingStrategy = None,
        progress: bool = True
    ) -> Dict:
        """
        Run backtest on historical data.
        
        Args:
            data: Dict of symbol -> OHLCV DataFrame
            pair_selector: Pair selection logic (default: the default filters
                with the correlation and cointegration limits of the config)
            strategy: Trading strategy
            progress: Show progress bar
            
        Returns:
            Dict with results and metrics
        """
        # Initialize
        self._pairs_passed = self._pairs_traded = 0
        self.trades = []
        self.equity_curve = []
        self.pair_performance = {}
        self.current_capital = self.config.initial_capital
        self.peak_capital = self.config.initial_capital
        
        # Create default components if not provided
        if strategy is None:
            strategy = PairTradingStrategy(config={
                'entry_zscore': self.config.entry_zscore,
                'exit_zscore': self.config.exit_zscore,
                'stop_loss_zscore': self.config.stop_loss_zscore,
                'max_holding_periods': self.config.max_holding_periods,
            })
        
        cacheable = pair_selector is None and self.selection_cache is not None
        if pair_selector is None:
            pair_selector = self._default_selector()
        
        data = drop_bad_bars(data)
        timestamps = build_timeline(data)
        self._periods_per_year = infer_periods_per_year(timestamps)
        
        # Generate windows
        windows = self._generate_windows(timestamps)
        logger.info(f"Generated {len(windows)} trading windows")
        
        # Run backtest
        iterator = tqdm(windows, desc="Backtesting") if progress else windows
        
        for window_start, window_end, trade_start, trade_end in iterator:
            self._process_window(
                data, window_start, window_end, trade_start, trade_end,
                pair_selector, strategy, cacheable
            )
        
        if not self.trades:
            # In a parameter search this is normal and the optimizer reports it
            level = logging.INFO if self.selection_cache is not None else logging.WARNING
            logger.log(level, (
                f"No trades: {len(data)} symbols, {len(timestamps)} bars, {len(windows)} windows of "
                f"{self.config.formation_periods} + {self.config.trading_periods} bars. "
                f"Pairs that passed the filters: {self._pairs_passed}; beyond the entry z-score: "
                f"{self._pairs_traded}. A pair needs 100 common bars in the formation period."
            ))
        
        # Calculate final metrics
        results = self._compile_results()
        
        return results
    
    def _default_selector(self) -> PairSelector:
        """Default filters with the limits of this config."""
        pipeline = create_default_pipeline()
        for f in pipeline.filters:
            if f.name == 'correlation':
                f.min_correlation = self.config.min_correlation
            elif f.name == 'cointegration':
                f.max_pvalue = self.config.max_cointegration_pvalue
        return PairSelector(filter_pipeline=pipeline)
    
    def _generate_windows(
        self,
        timestamps: List[datetime]
    ) -> List[Tuple[datetime, datetime, datetime, datetime]]:
        """
        Generate rolling windows for backtest.
        
        Returns list of (formation_start, formation_end, trade_start, trade_end)
        """
        windows = []
        total_bars = self.config.formation_periods + self.config.trading_periods
        
        i = 0
        while i + total_bars <= len(timestamps):
            formation_start = timestamps[i]
            formation_end = timestamps[i + self.config.formation_periods - 1]
            trade_start = timestamps[i + self.config.formation_periods]
            trade_end = timestamps[min(i + total_bars - 1, len(timestamps) - 1)]
            
            windows.append((formation_start, formation_end, trade_start, trade_end))
            i += self.config.window_shift
        
        return windows
    
    def _process_window(
        self,
        data: Dict[str, pd.DataFrame],
        formation_start: datetime,
        formation_end: datetime,
        trade_start: datetime,
        trade_end: datetime,
        pair_selector: PairSelector,
        strategy: PairTradingStrategy,
        cacheable: bool = False
    ):
        """Process a single trading window."""
        
        # Get formation period data
        formation_data = {
            symbol: df.loc[formation_start:formation_end]
            for symbol, df in data.items()
            if formation_start in df.index
        }
        
        # Select pairs for this window
        key = (formation_start, formation_end,
               self.config.min_correlation, self.config.max_cointegration_pvalue)
        candidates = self.selection_cache.get(key) if cacheable else None
        if candidates is None:
            candidates = pair_selector.select_pairs(formation_data, progress=False)
            if cacheable:
                if len(self.selection_cache) >= 10_000:  # searching the window length itself
                    self.selection_cache.clear()
                self.selection_cache[key] = candidates
        tradeable = pair_selector.select_tradeable_pairs(
            candidates,
            min_z_score=self.config.entry_zscore,
            max_z_score=5.0
        )
        
        self._pairs_passed += len(candidates)
        self._pairs_traded += len(tradeable)
        
        # Limit pairs
        pairs_to_trade = tradeable[:self.config.max_pairs_per_window]
        
        trading_data = {
            symbol: df.loc[trade_start:trade_end]
            for symbol, df in data.items()
        }
        
        if not pairs_to_trade:
            # Idle time is part of the track record: record flat equity
            for timestamp in build_timeline(trading_data):
                self._update_equity(timestamp, {}, {})
            return
        
        # Initialize strategy with pairs
        strategy.reset()
        for candidate in pairs_to_trade:
            s1, s2 = candidate.symbol1, candidate.symbol2
            if s1 in formation_data and s2 in formation_data:
                strategy.add_pair(candidate, formation_data[s1], formation_data[s2])
        
        # Simulate trading period
        self._simulate_trading(
            trading_data, strategy, pairs_to_trade
        )
    
    def _simulate_trading(
        self,
        data: Dict[str, pd.DataFrame],
        strategy: PairTradingStrategy,
        pairs: List[PairCandidate]
    ):
        """Simulate trading for a period."""
        
        timestamps = build_timeline(data)
        bars = {symbol: bars_by_time(df) for symbol, df in data.items()}
        
        # Track positions
        positions: Dict[Tuple, Dict] = {}  # pair -> position info
        
        # Last bar seen per symbol: positions stay valued through data gaps
        last_bars: Dict[str, Dict] = {}
        
        for timestamp in timestamps:
            is_last_bar = timestamp == timestamps[-1]
            
            # Prepare bar data
            bar_data = {s: b[timestamp] for s, b in bars.items() if timestamp in b}
            last_bars.update(bar_data)
            
            for pos in positions.values():
                if pos['is_open']:
                    pos['bars_held'] += 1
            
            # Get strategy signals: a list, or a single dict / None
            signals = strategy.on_bar(timestamp, bar_data) or []
            if isinstance(signals, dict):
                signals = [signals]
            
            for signal in signals:
                if signal['type'] not in EXIT_SIGNALS and (
                    is_last_bar  # would be closed on this same bar, for a sure loss
                    or signal['symbol1'] not in bar_data
                    or signal['symbol2'] not in bar_data
                ):
                    continue
                self._process_signal(signal, timestamp, last_bars, positions)
            
            if is_last_bar:
                # Close before the last equity point, so it includes the result
                for pair, pos in positions.items():
                    if pos['is_open']:
                        self._close_position(pair, pos, timestamp, last_bars, "end_of_window")
                        pos['is_open'] = False
            
            # Update equity
            self._update_equity(timestamp, last_bars, positions)
    
    def _process_signal(
        self,
        signal: Dict,
        timestamp: datetime,
        bar_data: Dict[str, Dict],
        positions: Dict
    ):
        """Process a trading signal."""
        
        pair = (signal['symbol1'], signal['symbol2'])
        signal_type = signal['type']
        
        if signal_type in [SignalType.LONG, SignalType.SHORT]:
            # Entry signal
            if pair not in positions or not positions[pair].get('is_open', False):
                price1 = bar_data[signal['symbol1']]['close']
                price2 = bar_data[signal['symbol2']]['close']
                
                # Calculate position size
                capital_per_pair = self.current_capital / self.config.max_pairs_per_window
                entry_cost = self._transaction_cost(capital_per_pair)
                self.current_capital -= entry_cost
                
                positions[pair] = {
                    'is_open': True,
                    'signal': 1 if signal_type == SignalType.LONG else -1,
                    'entry_time': timestamp,
                    'entry_z_score': signal['z_score'],
                    'entry_price1': price1,
                    'entry_price2': price2,
                    'hedge_ratio': signal['hedge_ratio'],
                    'capital': capital_per_pair,
                    'entry_cost': entry_cost,
                    'bars_held': 0
                }
                
        elif signal_type in EXIT_SIGNALS:
            # Exit signal
            if pair in positions and positions[pair].get('is_open', False):
                self._close_position(
                    pair, positions[pair], timestamp, bar_data,
                    signal.get('reason', 'signal')
                )
                positions[pair]['is_open'] = False
    
    def _transaction_cost(self, capital: float) -> float:
        """Fee and slippage for trading both legs once (their notionals sum to capital)."""
        return (self.config.trading_fee + self.config.slippage) * capital
    
    @staticmethod
    def _gross_pnl(position: Dict, price1: float, price2: float) -> float:
        """
        PnL before costs. As in create_pair_orders, the capital is split over
        both legs: 1 / (1 + |h|) in symbol1 and the rest in symbol2.
        """
        hedge_ratio = position['hedge_ratio']
        spread_change = (
            np.log(price1 / position['entry_price1'])
            - hedge_ratio * np.log(price2 / position['entry_price2'])
        )
        leg1_notional = position['capital'] / (1 + abs(hedge_ratio))
        return position['signal'] * spread_change * leg1_notional
    
    def _close_position(
        self,
        pair: Tuple[str, str],
        position: Dict,
        timestamp: datetime,
        bar_data: Dict,
        reason: str
    ):
        """Close a position and record the trade."""
        
        s1, s2 = pair
        exit_price1 = bar_data[s1]['close']
        exit_price2 = bar_data[s2]['close']
        
        # Calculate spread change
        entry_spread = np.log(position['entry_price1']) - position['hedge_ratio'] * np.log(position['entry_price2'])
        exit_spread = np.log(exit_price1) - position['hedge_ratio'] * np.log(exit_price2)
        
        signal = position['signal']
        exit_cost = self._transaction_cost(position['capital'])
        exit_pnl = self._gross_pnl(position, exit_price1, exit_price2) - exit_cost
        net_pnl = exit_pnl - position['entry_cost']
        
        pnl_pct = net_pnl / position['capital'] if position['capital'] > 0 else 0
        
        # Record trade
        trade = TradeRecord(
            pair=pair,
            entry_time=position['entry_time'],
            exit_time=timestamp,
            entry_z_score=position['entry_z_score'],
            exit_z_score=0,  # Would need to recalculate
            entry_spread=entry_spread,
            exit_spread=exit_spread,
            signal=signal,
            pnl=net_pnl,
            pnl_pct=pnl_pct,
            bars_held=position['bars_held'],
            exit_reason=reason,
            hedge_ratio=position['hedge_ratio']
        )
        
        self.trades.append(trade)
        
        # Update capital (the entry cost was paid on entry)
        self.current_capital += exit_pnl
        
        # Track pair performance
        if pair not in self.pair_performance:
            self.pair_performance[pair] = []
        self.pair_performance[pair].append(trade)
    
    def _update_equity(
        self,
        timestamp: datetime,
        bar_data: Dict,
        positions: Dict
    ):
        """Update equity curve."""
        
        # Calculate unrealized PnL
        unrealized_pnl = 0
        for pair, pos in positions.items():
            if pos.get('is_open', False):
                s1, s2 = pair
                if s1 in bar_data and s2 in bar_data:
                    unrealized_pnl += self._gross_pnl(
                        pos, bar_data[s1]['close'], bar_data[s2]['close']
                    )
        
        total_equity = self.current_capital + unrealized_pnl
        self.peak_capital = max(self.peak_capital, total_equity)
        
        self.equity_curve.append({
            'timestamp': timestamp,
            'equity': total_equity,
            'cash': self.current_capital,
            'unrealized_pnl': unrealized_pnl,
            'drawdown': (self.peak_capital - total_equity) / self.peak_capital if self.peak_capital > 0 else 0
        })
    
    def _compile_results(self) -> Dict:
        """Compile backtest results."""
        
        from quantbox.backtest.metrics import calculate_metrics
        
        # Convert equity curve to DataFrame
        equity_df = pd.DataFrame(self.equity_curve)
        if not equity_df.empty:
            equity_df.set_index('timestamp', inplace=True)
        
        # Convert trades to DataFrame
        trades_data = [
            {
                'pair': f"{t.pair[0]}/{t.pair[1]}",
                'entry_time': t.entry_time,
                'exit_time': t.exit_time,
                'signal': 'LONG' if t.signal == 1 else 'SHORT',
                'entry_z_score': t.entry_z_score,
                'pnl': t.pnl,
                'pnl_pct': t.pnl_pct * 100,
                'bars_held': t.bars_held,
                'exit_reason': t.exit_reason,
            }
            for t in self.trades
        ]
        trades_df = pd.DataFrame(trades_data)
        
        # Calculate metrics
        metrics = calculate_metrics(
            equity_curve=equity_df,
            trades=self.trades,
            initial_capital=self.config.initial_capital,
            periods_per_year=self._periods_per_year
        )
        
        return {
            'metrics': metrics,
            'equity_curve': equity_df,
            'trades': trades_df,
            'pair_performance': self._summarize_pair_performance(),
            'config': self.config
        }
    
    def _summarize_pair_performance(self) -> pd.DataFrame:
        """Summarize performance by pair."""
        
        summaries = []
        for pair, trades in self.pair_performance.items():
            pnls = [t.pnl for t in trades]
            pnl_pcts = [t.pnl_pct for t in trades]
            
            summaries.append({
                'pair': f"{pair[0]}/{pair[1]}",
                'num_trades': len(trades),
                'total_pnl': sum(pnls),
                'avg_pnl': np.mean(pnls) if pnls else 0,
                'win_rate': len([p for p in pnls if p > 0]) / len(pnls) if pnls else 0,
                'avg_bars_held': np.mean([t.bars_held for t in trades]) if trades else 0,
            })
        
        return pd.DataFrame(summaries)


def run_simple_backtest(
    data: Dict[str, pd.DataFrame],
    config: Dict = None
) -> Dict:
    """
    Convenience function for running a simple backtest.
    """
    bt_config = BacktestConfig(**config) if config else BacktestConfig()
    runner = BacktestRunner(bt_config)
    return runner.run_backtest(data)
