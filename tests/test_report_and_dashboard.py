"""The HTML report finds its images; the dashboard shows results and runs backtests."""

import re

import pandas as pd
import pytest

from quantbox.backtest.analyzer import BacktestAnalyzer
from quantbox.backtest.metrics import PerformanceMetrics


def results(with_trades=True):
    index = pd.date_range("2024-01-01", periods=5, freq="h")
    equity = pd.DataFrame({"equity": [100, 101, 99, 102, 103.0], "drawdown": 0.0}, index=index)
    trades = pd.DataFrame({"pnl": [1.0, -2.0], "exit_reason": ["a", "b"], "bars_held": [1, 2]})
    return {"metrics": PerformanceMetrics(total_trades=2), "equity_curve": equity,
            "trades": trades if with_trades else pd.DataFrame()}


@pytest.mark.parametrize("with_trades, images", [(True, 3), (False, 2)])
def test_report_images_exist_next_to_the_report(tmp_path, with_trades, images):
    report = tmp_path / "out" / "r.html"
    BacktestAnalyzer(results(with_trades)).generate_report(str(report.parent), "r")
    sources = re.findall(r'<img src="([^"]+)"', report.read_text(encoding="utf-8"))
    assert len(sources) == images
    assert all((report.parent / src).is_file() for src in sources)


def _app(kind):
    # Runs inside Streamlit's test runner, which copies only this function's source
    import streamlit as st
    from quantbox.ui.dashboard import create_dashboard_app
    from tests.test_report_and_dashboard import results
    from quantbox.examples.offline_demo import synthetic_market

    data = {s: df for s, df in synthetic_market(300).items() if s in ("AAAUSDT", "BBBUSDT")}
    create_dashboard_app(results() if kind == "results" else None, data if kind == "data" else None)


def run_app(kind):
    pytest.importorskip("streamlit")
    pytest.importorskip("plotly")
    from streamlit.testing.v1 import AppTest
    app = AppTest.from_function(_app, args=(kind,), default_timeout=60).run()
    assert not app.exception
    return app


def test_dashboard_without_results_offers_no_upload():
    app = run_app("nothing")
    assert app.info and not app.button
    assert not app.get("file_uploader")


def test_dashboard_shows_results():
    assert len(run_app("results").metric) == 6


def test_dashboard_run_button_runs_a_backtest():
    app = run_app("data")
    app.button[0].click().run()
    assert not app.exception and len(app.metric) == 6


def test_dashboard_command_listens_locally_by_default(monkeypatch, tmp_path):
    from quantbox.ui import dashboard

    monkeypatch.chdir(tmp_path)
    (tmp_path / "r.pkl").touch()

    commands = []
    monkeypatch.setattr("subprocess.run", lambda cmd: commands.append(cmd) or type("R", (), {"returncode": 0}))
    monkeypatch.setattr("sys.argv", ["dashboard", "--results", "r.pkl"])
    with pytest.raises(SystemExit):
        dashboard.main()
    assert commands[0][commands[0].index("--server.address") + 1] == "localhost"
    assert commands[0][-2:] == ["--", "r.pkl"]


def test_dashboard_names_a_missing_results_file(monkeypatch, capsys):
    from quantbox.ui import dashboard

    monkeypatch.setattr("sys.argv", ["dashboard", "--results", "nope.pkl"])
    with pytest.raises(SystemExit):
        dashboard.main()
    assert "no such file: nope.pkl" in capsys.readouterr().err
