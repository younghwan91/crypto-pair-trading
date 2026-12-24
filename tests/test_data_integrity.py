"""Market data must be futures data, complete, and not altered by the cache."""

from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest

from quantbox.core.config import Config, ExchangeConfig
from quantbox.data.cache import CacheEntry, DataCache, DiskCache, MemoryCache
from quantbox.data.downloader import DataDownloader
from quantbox.strategy.filters import VolumeFilter

HOUR = 3_600_000
T0 = datetime(2024, 1, 1)  # naive: UTC
T0_MS = int(T0.replace(tzinfo=timezone.utc).timestamp() * 1000)


class FakeFutures:
    """Hourly klines from `listed_ms` on; only the futures endpoints exist."""

    def __init__(self, listed_ms=T0_MS, failures=0):
        self.listed_ms, self.failures = listed_ms, failures

    def futures_klines(self, symbol, interval, startTime, endTime, limit):
        if self.failures:
            self.failures -= 1
            raise ConnectionError
        first = max(startTime, self.listed_ms)
        first += -first % HOUR
        opens = range(first, endTime + 1, HOUR)[:limit]
        return [[t, '1', '2', '0.5', '1.5', '10', t + HOUR - 1, '15', 3, '5', '7', '0'] for t in opens]


@pytest.fixture
def downloader(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    config = Config(exchange=ExchangeConfig(rate_limit=0, retry_delay=0, max_retries=3))

    def make(client, cache=None):
        d = DataDownloader(client, config, cache)
        d.batch_limit = 10
        return d
    return make


def test_naive_range_is_utc_and_complete(downloader):
    df = downloader(FakeFutures()).download_klines('AAA', '1h', T0, T0 + timedelta(hours=35))
    assert df.index[0] == pd.Timestamp(T0)
    assert (df.index.to_series().diff().dropna() == pd.Timedelta(hours=1)).all()
    assert len(df) >= 35


def test_symbol_listed_inside_the_range_is_downloaded(downloader):
    client = FakeFutures(listed_ms=T0_MS + 25 * HOUR)
    df = downloader(client).download_klines('AAA', '1h', T0, T0 + timedelta(hours=35))
    assert df.index[0] == pd.Timestamp(T0 + timedelta(hours=25))


def test_short_outage_is_retried(downloader):
    df = downloader(FakeFutures(failures=2)).download_klines('AAA', '1h', T0, T0 + timedelta(hours=5))
    assert df.index[0] == pd.Timestamp(T0)


def test_long_outage_raises_and_caches_nothing(downloader, tmp_path):
    cache = DataCache(str(tmp_path / 'c'))
    d = downloader(FakeFutures(failures=3), cache)
    end = T0 + timedelta(hours=5)
    with pytest.raises(ConnectionError):
        d.download_klines('AAA', '1h', T0, end)
    assert cache.get('AAA', '1h', T0, end) is None
    d.client.failures = 3
    assert d.download_multiple(['AAA'], '1h', T0, end, progress=False) == {}


def test_unfinished_bar_is_dropped(downloader):
    now = datetime.now(timezone.utc)
    df = downloader(FakeFutures()).download_klines('AAA', '1h', now - timedelta(hours=5), now)
    assert (df['Close Time'] < now.timestamp() * 1000).all()


def test_unsupported_interval_is_refused(downloader):
    with pytest.raises(ValueError):
        downloader(FakeFutures()).download_klines('AAA', '7h', T0, T0 + timedelta(hours=5))


def test_coins_are_ranked_by_futures_volume(downloader):
    client = FakeFutures()
    client.futures_exchange_info = lambda: {'symbols': [
        {'symbol': s, 'status': 'TRADING'} for s in ('AUSDT', 'BUSDT', 'CUSDT')]}
    client.futures_ticker = lambda: [
        {'symbol': s, 'quoteVolume': v} for s, v in (('AUSDT', '1'), ('BUSDT', '3'), ('CUSDT', '2'), ('XBTC', '9'))]
    assert downloader(client).get_trading_coins(n_coins=2) == ['BUSDT', 'CUSDT']


# --- cache -----------------------------------------------------------------

END = T0 + timedelta(days=1)


@pytest.fixture
def cache(tmp_path):
    return DataCache(str(tmp_path / 'cache'))


@pytest.fixture
def frame():
    return pd.DataFrame({'Close': [1.0, 2.0]})


def test_changing_a_result_does_not_change_the_cache(cache, frame):
    cache.put('AAA', '1h', T0, END, frame)
    frame['Close'] = 0.0
    cache.get('AAA', '1h', T0, END)['Close'] = 0.0
    assert cache.get('AAA', '1h', T0, END)['Close'].tolist() == [1.0, 2.0]


def test_invalidate_one_symbol_removes_it_from_disk_only(cache, frame):
    for symbol, interval in (('AAA', '1h'), ('AAA', '4h'), ('BBB', '1h')):
        cache.put(symbol, interval, T0, END, frame)
    cache.invalidate(symbol='AAA', interval='1h')
    assert cache.get('AAA', '1h', T0, END) is None
    assert cache.get('AAA', '4h', T0, END) is not None
    cache.invalidate(symbol='AAA')
    assert cache.get('AAA', '4h', T0, END) is None
    assert cache.get('BBB', '1h', T0, END) is not None


def test_same_instant_in_another_timezone_hits(cache, frame):
    kst = timezone(timedelta(hours=9))
    cache.put('AAA', '1h', T0, END, frame)
    start, end = (dt.replace(tzinfo=timezone.utc).astimezone(kst) for dt in (T0, END))
    assert cache.get('AAA', '1h', start, end) is not None


def test_zero_expiry_is_not_the_default_expiry(cache, frame):
    cache.put('AAA', '1h', T0, END, frame, expiry_hours=0)
    assert cache.get('AAA', '1h', T0, END) is None


def test_expiry_holds_when_the_index_lost_the_entry(tmp_path):
    disk = DiskCache(str(tmp_path))
    disk.put(CacheEntry('k', 1, expires_at=datetime.now(timezone.utc) - timedelta(hours=1)))
    disk._index.clear()
    assert disk.get('k') is None


def test_updating_an_entry_evicts_nothing():
    memory = MemoryCache(max_size=2)
    for key in ('a', 'b', 'b'):
        memory.put(CacheEntry(key, 1))
    assert memory.get('a') is not None


def test_volume_filter_uses_daily_quote_volume():
    idx = pd.date_range(T0, periods=48, freq='h')
    price, volume = pd.Series(100.0, idx), pd.Series(5.0, idx)  # 12,000 a day
    apply = lambda minimum: VolumeFilter(min_volume=minimum).apply(price, price, volume1=volume, volume2=volume)
    assert apply(12_000).passed and not apply(12_001).passed
