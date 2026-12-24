"""Checks and timestamps of market data, shared by selection, backtest and engine."""

import logging
from datetime import datetime
from typing import Dict, List

import numpy as np
import pandas as pd


logger = logging.getLogger('MarketData')


def drop_bad_bars(data: Dict[str, pd.DataFrame]) -> Dict[str, pd.DataFrame]:
    """
    Remove bars whose close is missing, infinite or not positive.
    
    One such bar turns the capital into NaN and fails every statistical test.
    Without it the bar is a gap, which the backtest handles.
    """
    clean = {}
    for symbol, df in data.items():
        good = np.isfinite(df['Close']) & (df['Close'] > 0)
        if not good.all():
            logger.warning(f"{symbol}: ignoring {(~good).sum()} of {len(df)} bars without a valid close")
            df = df[good]
        clean[symbol] = df
    return clean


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
