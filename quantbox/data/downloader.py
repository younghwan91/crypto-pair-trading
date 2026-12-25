"""
Data downloader for Binance exchange.

Provides efficient data download with:
- Rate limiting
- Batch processing
- Error handling and retries
- Integration with caching system
"""

import os
import time
import logging
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple
import pandas as pd
from tqdm import tqdm

from quantbox.core.config import Config, Interval


logger = logging.getLogger('DataDownloader')


class DataDownloader:
    """
    Binance data downloader with intelligent caching integration.
    """
    
    # Column names for OHLCV data
    KLINE_COLUMNS = [
        'Open Time', 'Open', 'High', 'Low', 'Close', 'Volume',
        'Close Time', 'Quote Asset Volume', 'Number of Trades',
        'Taker Buy Base Asset Volume', 'Taker Buy Quote Asset Volume', 'Ignore'
    ]
    
    def __init__(
        self,
        client,
        config: Config,
        cache=None
    ):
        self.client = client
        self.config = config
        self.cache = cache
        
        # Rate limiting
        self.rate_limit = config.exchange.rate_limit
        self.last_request_time = 0
        
        # Batch settings
        self.batch_limit = 1000  # Max klines per request
        
        logger.info("DataDownloader initialized")
    
    def _rate_limit_wait(self):
        """Wait to respect rate limits."""
        elapsed = time.time() - self.last_request_time
        if elapsed < self.rate_limit:
            time.sleep(self.rate_limit - elapsed)
        self.last_request_time = time.time()
    
    def _interval_to_ms(self, interval: str) -> int:
        """Convert interval string to milliseconds."""
        return Interval(interval).milliseconds  # ValueError if unsupported
    
    def _datetime_to_ms(self, dt: datetime) -> int:
        """Convert datetime to milliseconds timestamp. Naive datetimes are UTC."""
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)
    
    def get_trading_coins(
        self,
        quote_currency: str = "USDT",
        n_coins: int = 50,
        sort_by_volume: bool = True
    ) -> List[str]:
        """
        Get list of trading coins.
        
        Args:
            quote_currency: Quote currency to filter by
            n_coins: Number of coins to return
            sort_by_volume: Sort by 24h trading volume
            
        Returns:
            List of trading pair symbols
        """
        try:
            exchange_info = self.client.futures_exchange_info()
            
            # Filter active trading pairs
            trading_coins = [
                info['symbol']
                for info in exchange_info['symbols']
                if info['symbol'].endswith(quote_currency) 
                and info['status'] == 'TRADING'
            ]
            
            logger.info(f"Found {len(trading_coins)} tradable pairs")
            
            if sort_by_volume:
                # 24h futures volumes, all symbols in one request
                self._rate_limit_wait()
                tradable = set(trading_coins)
                volume_dict = {
                    ticker['symbol']: float(ticker['quoteVolume'])
                    for ticker in self.client.futures_ticker()
                    if ticker['symbol'] in tradable
                }
                
                # Sort by volume
                sorted_coins = sorted(
                    volume_dict.items(),
                    key=lambda x: x[1],
                    reverse=True
                )
                trading_coins = [coin for coin, _ in sorted_coins[:n_coins]]
            else:
                trading_coins = trading_coins[:n_coins]
            
            logger.info(f"Selected top {len(trading_coins)} coins")
            return trading_coins
            
        except Exception as e:
            logger.error(f"Failed to get trading coins: {e}")
            return []
    
    def download_klines(
        self,
        symbol: str,
        interval: str,
        start: datetime,
        end: datetime,
        use_cache: bool = True
    ) -> Optional[pd.DataFrame]:
        """
        Download USDT-M futures klines for a symbol.
        
        Only finished bars are returned. A request that keeps failing raises
        instead of leaving a gap in the data.
        
        Args:
            symbol: Trading symbol
            interval: Time interval
            start: Start datetime (naive means UTC)
            end: End datetime (naive means UTC)
            use_cache: Whether to use caching
            
        Returns:
            DataFrame with OHLCV data indexed by naive UTC open time
        """
        # Open times of the first and last finished bar in the range. The cache is
        # keyed by them, so it holds complete ranges only, and asking again for
        # data "until now" is a hit until the next bar closes.
        interval_ms = self._interval_to_ms(interval)
        start_ms = -(-self._datetime_to_ms(start) // interval_ms) * interval_ms
        last_finished = (int(time.time() * 1000) // interval_ms - 1) * interval_ms
        end_ms = min(self._datetime_to_ms(end) // interval_ms * interval_ms, last_finished)
        start, end = (
            datetime.fromtimestamp(ms / 1000, tz=timezone.utc) for ms in (start_ms, end_ms)
        )
        
        # Try cache first
        if use_cache and self.cache:
            cached = self.cache.get(symbol, interval, start, end)
            if cached is not None:
                return cached
        
        # Download in batches
        all_klines = []
        current_ms = start_ms
        
        while current_ms <= end_ms:
            batch_end = min(current_ms + self.batch_limit * interval_ms, end_ms)
            klines = self._request_klines(symbol, interval, current_ms, batch_end)
            
            if klines:
                all_klines.extend(klines)
                current_ms = klines[-1][6] + 1  # Close time + 1ms
            else:
                current_ms = batch_end + interval_ms  # not listed yet: later batches may have data
        
        if not all_klines:
            logger.warning(f"No data downloaded for {symbol}")
            return None
        
        # Convert to DataFrame
        df = pd.DataFrame(all_klines, columns=self.KLINE_COLUMNS)
        df = df.astype(float)
        df['Open Time'] = pd.to_datetime(df['Open Time'], unit='ms')
        df.set_index('Open Time', inplace=True)
        df.sort_index(inplace=True)
        
        # Remove duplicates
        df = df[~df.index.duplicated(keep='first')]
        
        # Cache result, unless the last bar closed only just now: with a clock
        # that is a little ahead it may still be changing
        settled = time.time() * 1000 - (end_ms + interval_ms) >= 60_000
        if use_cache and self.cache and settled:
            self.cache.put(symbol, interval, start, end, df)
        
        logger.info(f"Downloaded {len(df)} bars for {symbol}")
        return df
    
    def _request_klines(self, symbol: str, interval: str, start_ms: int, end_ms: int) -> List:
        """One klines request, retried with backoff; raises when all attempts fail."""
        exchange = self.config.exchange
        for attempt in range(exchange.max_retries):
            self._rate_limit_wait()
            try:
                return self.client.futures_klines(
                    symbol=symbol,
                    interval=interval,
                    startTime=start_ms,
                    endTime=end_ms,
                    limit=self.batch_limit
                )
            except Exception as e:
                logger.warning(f"Klines attempt {attempt + 1} failed for {symbol} at {start_ms}: {e}")
                if attempt == exchange.max_retries - 1:
                    raise
                time.sleep(exchange.retry_delay * (2 ** attempt))
    
    def download_multiple(
        self,
        symbols: List[str],
        interval: str,
        start: datetime,
        end: datetime,
        use_cache: bool = True,
        progress: bool = True
    ) -> Dict[str, pd.DataFrame]:
        """
        Download kline data for multiple symbols.
        
        Args:
            symbols: List of trading symbols
            interval: Time interval
            start: Start datetime
            end: End datetime
            use_cache: Whether to use caching
            progress: Show progress bar
            
        Returns:
            Dict of symbol -> DataFrame
        """
        results = {}
        
        iterator = tqdm(symbols, desc="Downloading") if progress else symbols
        
        for symbol in iterator:
            try:
                df = self.download_klines(symbol, interval, start, end, use_cache)
                if df is not None and len(df) > 0:
                    results[symbol] = df
            except Exception as e:
                logger.error(f"Failed to download {symbol}: {e}")
        
        logger.info(f"Downloaded data for {len(results)}/{len(symbols)} symbols")
        return results
    
    def download_multi_timeframe(
        self,
        symbols: List[str],
        intervals: List[str],
        start: datetime,
        end: datetime,
        use_cache: bool = True
    ) -> Dict[str, Dict[str, pd.DataFrame]]:
        """
        Download data for multiple symbols and timeframes.
        
        Args:
            symbols: List of trading symbols
            intervals: List of time intervals
            start: Start datetime
            end: End datetime
            use_cache: Whether to use caching
            
        Returns:
            Dict of symbol -> interval -> DataFrame
        """
        results = {}
        
        total = len(symbols) * len(intervals)
        with tqdm(total=total, desc="Downloading multi-TF") as pbar:
            for symbol in symbols:
                results[symbol] = {}
                for interval in intervals:
                    try:
                        df = self.download_klines(
                            symbol, interval, start, end, use_cache
                        )
                        if df is not None:
                            results[symbol][interval] = df
                    except Exception as e:
                        logger.error(f"Failed {symbol}/{interval}: {e}")
                    pbar.update(1)
        
        return results
    
    def get_latest_price(self, symbol: str) -> float:
        """Get latest price for a symbol."""
        try:
            self._rate_limit_wait()
            ticker = self.client.futures_symbol_ticker(symbol=symbol)
            return float(ticker['price'])
        except Exception as e:
            logger.error(f"Failed to get price for {symbol}: {e}")
            return 0.0
    
    def get_latest_prices(self, symbols: List[str]) -> Dict[str, float]:
        """Get latest prices for multiple symbols."""
        prices = {}
        for symbol in symbols:
            price = self.get_latest_price(symbol)
            if price > 0:
                prices[symbol] = price
        return prices


def create_downloader(client, config: Config, cache=None) -> DataDownloader:
    """Factory function to create data downloader."""
    return DataDownloader(client, config, cache)
