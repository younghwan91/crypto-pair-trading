"""
Analysis UI module - Streamlit-based dashboard for backtesting and analysis.
"""

from quantbox.ui.components import (
    plot_equity_curve,
    plot_drawdown,
    plot_trades,
    metrics_card,
)

__all__ = [
    "run_dashboard",
    "plot_equity_curve",
    "plot_drawdown",
    "plot_trades",
    "metrics_card",
]


def __getattr__(name):
    # Imported on use: `python -m quantbox.ui.dashboard` warns if it is already loaded
    if name == "run_dashboard":
        from quantbox.ui.dashboard import run_dashboard
        return run_dashboard
    raise AttributeError(name)
