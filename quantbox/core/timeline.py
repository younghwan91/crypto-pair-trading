"""Bar timestamps shared by the backtest runner, the engine and the metrics."""

from datetime import datetime
from typing import Dict, List

import pandas as pd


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
