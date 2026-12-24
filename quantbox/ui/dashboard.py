"""
Streamlit dashboard for backtesting and analysis.

    python -m quantbox.ui.dashboard --results results.pkl

shows results saved with pickle.dump(results, file). To run backtests from the
dashboard, call run_dashboard(data=...) in a script started by `streamlit run`.
"""

import logging
from typing import Dict, Optional
import pandas as pd

logger = logging.getLogger('Dashboard')


def run_dashboard(
    results: Dict = None,
    data: Dict[str, pd.DataFrame] = None
):
    """
    Show the dashboard. Call it from a script started by `streamlit run`.
    
    Args:
        results: Pre-loaded backtest results
        data: Pre-loaded market data
    """
    try:
        import streamlit as st
    except ImportError:
        logger.error("Streamlit not installed. Install with: pip install streamlit")
        return
    
    # Create dashboard app
    create_dashboard_app(results, data)


def create_dashboard_app(
    results: Dict = None,
    data: Dict[str, pd.DataFrame] = None
):
    """Create Streamlit dashboard application."""
    
    try:
        import streamlit as st
        import plotly  # noqa: F401  (needed by the charts)
        from quantbox.backtest.runner import BacktestRunner, BacktestConfig
    except ImportError as e:
        print(f"Required dependencies not installed: {e}")
        return
    
    # Page config
    st.set_page_config(
        page_title="QuantBox Dashboard",
        page_icon="📈",
        layout="wide"
    )
    
    # Header
    st.title("📈 QuantBox Trading Dashboard")
    
    # Sidebar
    with st.sidebar:
        st.header("⚙️ Configuration")
        
        mode = st.selectbox(
            "Mode",
            ["Backtest", "Analysis"]
        )
        
        st.divider()
        
        if mode == "Backtest" and data is not None:
            st.subheader("Backtest Parameters")
            
            initial_capital = st.number_input(
                "Initial Capital ($)",
                min_value=1000,
                max_value=1000000,
                value=10000
            )
            
            trading_fee = st.slider(
                "Trading Fee (%)",
                min_value=0.0,
                max_value=1.0,
                value=0.05,
                step=0.01
            ) / 100
            
            entry_zscore = st.slider(
                "Entry Z-Score",
                min_value=1.0,
                max_value=4.0,
                value=2.0,
                step=0.1
            )
            
            exit_zscore = st.slider(
                "Exit Z-Score",
                min_value=0.0,
                max_value=2.0,
                value=0.5,
                step=0.1
            )
            
            st.divider()
            
            if st.button("🚀 Run Backtest", type="primary"):
                config = BacktestConfig(
                    initial_capital=float(initial_capital),
                    trading_fee=trading_fee,
                    entry_zscore=entry_zscore,
                    exit_zscore=exit_zscore
                )
                with st.spinner("Running backtest..."):
                    st.session_state['results'] = BacktestRunner(config).run_backtest(
                        data, progress=False
                    )
    
    results = st.session_state.get('results', results)
    
    # Main content
    if mode == "Backtest":
        _render_backtest_tab(results)
    elif mode == "Analysis":
        _render_analysis_tab(results, data)


def _render_backtest_tab(results: Dict = None):
    """Render backtest results tab."""
    try:
        import streamlit as st
        from quantbox.ui.components import (
            plot_equity_curve, plot_drawdown, plot_trades, metrics_card
        )
    except ImportError:
        return
    
    if results is None:
        # No upload: unpickling a visitor's file would run their code here
        st.info("📊 No results yet. Start with --results FILE, or pass data to run a backtest.")
        return
    
    metrics = results.get('metrics')
    equity_curve = results.get('equity_curve', pd.DataFrame())
    trades = results.get('trades', pd.DataFrame())
    
    # Metrics cards
    st.subheader("📊 Performance Metrics")
    
    if metrics:
        cards = metrics_card(metrics)
        
        col1, col2, col3, col4, col5, col6 = st.columns(6)
        
        with col1:
            st.metric(
                cards['return']['label'],
                cards['return']['value'],
                delta=f"{cards['return']['delta']:.1f}%"
            )
        
        with col2:
            st.metric(
                cards['sharpe']['label'],
                cards['sharpe']['value']
            )
        
        with col3:
            st.metric(
                cards['max_dd']['label'],
                cards['max_dd']['value'],
                delta=f"{cards['max_dd']['delta']:.1f}%",
                delta_color="normal"  # the delta is negative: red
            )
        
        with col4:
            st.metric(
                cards['win_rate']['label'],
                cards['win_rate']['value']
            )
        
        with col5:
            st.metric(
                cards['trades']['label'],
                cards['trades']['value']
            )
        
        with col6:
            st.metric(
                cards['profit_factor']['label'],
                cards['profit_factor']['value']
            )
    
    st.divider()
    
    # Charts
    col1, col2 = st.columns([2, 1])
    
    with col1:
        st.subheader("💰 Equity Curve")
        if not equity_curve.empty:
            fig = plot_equity_curve(equity_curve)
            st.plotly_chart(fig, width="stretch")
        else:
            st.warning("No equity curve data available")
    
    with col2:
        st.subheader("📉 Drawdown")
        if not equity_curve.empty:
            fig = plot_drawdown(equity_curve)
            st.plotly_chart(fig, width="stretch")
    
    # Trade analysis
    st.subheader("🔄 Trade Analysis")
    if not trades.empty:
        fig = plot_trades(trades)
        st.plotly_chart(fig, width="stretch")
        
        # Trade table
        with st.expander("📋 Trade Details"):
            st.dataframe(trades, width="stretch")
    else:
        st.warning("No trade data available")


def _render_analysis_tab(results: Dict = None, data: Dict = None):
    """Render analysis tab."""
    try:
        import streamlit as st
        from quantbox.ui.components import plot_pair_correlation_matrix
    except ImportError:
        return
    
    st.subheader("📈 Market Analysis")
    
    if data is None:
        st.info("Load market data to perform analysis")
        return
    
    # Correlation analysis
    st.subheader("🔗 Correlation Analysis")
    
    # Build correlation matrix
    closes = pd.DataFrame({
        symbol: df['Close'] 
        for symbol, df in data.items()
        if 'Close' in df.columns
    })
    
    if not closes.empty:
        corr_matrix = closes.pct_change().corr()
        fig = plot_pair_correlation_matrix(corr_matrix)
        st.plotly_chart(fig, width="stretch")
    
    # Pair performance
    if results and 'pair_performance' in results:
        st.subheader("👥 Pair Performance")
        pair_perf = results['pair_performance']
        st.dataframe(pair_perf, width="stretch")


# CLI entry point
def main():
    """Start a Streamlit server that shows this dashboard."""
    import argparse
    import os
    import subprocess
    import sys
    
    parser = argparse.ArgumentParser(description="QuantBox Dashboard")
    parser.add_argument("--port", type=int, default=8501, help="Port to run on")
    parser.add_argument("--host", default="localhost",
                        help="Address to listen on; there is no login, so keep it local")
    parser.add_argument("--results", type=str, help="Pickled results; only open files you trust")
    args = parser.parse_args()
    
    command = [
        sys.executable, "-m", "streamlit", "run", __file__,
        "--server.port", str(args.port), "--server.address", args.host
    ]
    if args.results:
        if not os.path.isfile(args.results):
            parser.error(f"no such file: {args.results}")
        command += ["--", args.results]
    raise SystemExit(subprocess.run(command).returncode)


def _streamlit_page(argv):
    """Body of the page when Streamlit runs this file."""
    results = None
    if len(argv) > 1:
        import pickle
        with open(argv[1], 'rb') as f:
            results = pickle.load(f)
    create_dashboard_app(results)


if __name__ == "__main__":
    import sys
    
    try:
        from streamlit.runtime import exists as in_streamlit
    except ImportError:
        raise SystemExit("Streamlit is not installed: uv run --group dashboard "
                         "python -m quantbox.ui.dashboard")
    if in_streamlit():
        _streamlit_page(sys.argv)
    else:
        main()
