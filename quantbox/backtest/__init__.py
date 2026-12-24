"""
Backtesting module - Simulation and performance analysis
"""

from quantbox.backtest.runner import BacktestConfig, BacktestRunner
from quantbox.backtest.metrics import PerformanceMetrics, calculate_metrics
from quantbox.backtest.analyzer import BacktestAnalyzer
from quantbox.backtest.walk_forward import WalkForwardAnalysis

__all__ = [
    "BacktestConfig",
    "BacktestRunner",
    "PerformanceMetrics",
    "calculate_metrics",
    "BacktestAnalyzer",
    "WalkForwardAnalysis",
]
