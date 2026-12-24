"""Checks and timestamps of market data, shared by selection, backtest and engine."""

import logging
from datetime import datetime
from typing import Dict, List

import numpy as np
import pandas as pd


logger = logging.getLogger('MarketData')


def drop_bad_bars(data: Dict[str, pd.DataFrame]) -> Dict[str, pd.DataFrame]:
    """
    Check and sort the data, and remove repeated bars and bars whose close is
    missing, infinite or not positive.
    
    One such bar turns the capital into NaN and fails every statistical test.
    Without it the bar is a gap, which the backtest handles.
    """
    clean = {}
    zones = {}
    for symbol, df in data.items():
        if not isinstance(df.index, pd.DatetimeIndex):
            raise ValueError(
                f"{symbol}: the index must hold the bar times (DatetimeIndex); use "
                "pd.read_csv(..., index_col=0, parse_dates=True) or pd.to_datetime"
            )
        zones[df.index.tz is None] = symbol
        if len(zones) == 2:
            raise ValueError(f"{zones[True]} has naive bar times but {zones[False]} has a time zone")
        if 'Close' not in df.columns:
            raise ValueError(f"{symbol}: no 'Close' column; found {list(df.columns)}")
        if not pd.api.types.is_numeric_dtype(df['Close']):
            raise ValueError(f"{symbol}: 'Close' must be numeric, not {df['Close'].dtype}")
        if not df.index.is_monotonic_increasing:
            df = df.sort_index()
        good = np.isfinite(df['Close']) & (df['Close'] > 0) & ~df.index.duplicated()
        if not good.all():
            logger.warning(f"{symbol}: ignoring {(~good).sum()} of {len(df)} bars without a valid close or repeated")
            df = df[good]
        clean[symbol] = df
    return clean


def bars_by_time(df: pd.DataFrame) -> Dict[datetime, Dict[str, float]]:
    """OHLCV dict of every bar. Much faster in a loop than df.loc[timestamp].
    
    Only the close is needed: absent prices equal it, an absent volume is 0.
    """
    volume = df['Volume'].tolist() if 'Volume' in df.columns else [0] * len(df)
    columns = [df[c if c in df.columns else 'Close'].tolist() for c in ('Open', 'High', 'Low', 'Close')]
    return {
        t: {'open': o, 'high': h, 'low': l, 'close': c, 'volume': v}
        for t, o, h, l, c, v in zip(df.index, *columns, volume)
    }


def build_timeline(data: Dict[str, pd.DataFrame]) -> List[datetime]:
    """All timestamps present in any symbol, so the result does not depend on dict order."""
    timeline = pd.Index([])
    for df in data.values():
        timeline = df.index if len(timeline) == 0 else timeline.union(df.index)
    return timeline.unique().sort_values().tolist()


def infer_periods_per_year(timeline: List[datetime]) -> float:
    """Bars per year from the bar spacing. Crypto trades every day of the year."""
    if len(timeline) < 2 or not isinstance(timeline[0], datetime):
        return 252
    spacing = pd.Series(timeline).diff().median()
    if not spacing > pd.Timedelta(0):
        return 252
    return pd.Timedelta(days=365) / spacing
