"""
Configuration management for QuantBox trading framework.

Provides centralized configuration handling with validation,
environment-based settings, and type safety.
"""

from dataclasses import asdict, dataclass, field
from typing import Optional, List, Dict, Any
from enum import Enum
import json
import os
from pathlib import Path


class TradingMode(Enum):
    """Trading execution mode."""
    BACKTEST = "backtest"
    PAPER = "paper"  
    LIVE = "live"


class Interval(Enum):
    """Supported trading intervals."""
    M1 = "1m"
    M3 = "3m"
    M5 = "5m"
    M15 = "15m"
    M30 = "30m"
    H1 = "1h"
    H2 = "2h"
    H4 = "4h"
    D1 = "1d"
    
    @property
    def minutes(self) -> int:
        """Convert interval to minutes."""
        mapping = {
            "1m": 1, "3m": 3, "5m": 5, "15m": 15, "30m": 30,
            "1h": 60, "2h": 120, "4h": 240, "1d": 1440
        }
        return mapping[self.value]
    
    @property
    def milliseconds(self) -> int:
        """Convert interval to milliseconds."""
        return self.minutes * 60 * 1000


def _testnet_from_env() -> bool:
    """BINANCE_TESTNET as a flag. A typo must not silently mean real money."""
    value = os.environ.get("BINANCE_TESTNET", "").strip().lower()
    if value in ("1", "true", "yes", "on"):
        return True
    if value in ("", "0", "false", "no", "off"):
        return False
    raise ValueError("BINANCE_TESTNET must be true or false")


@dataclass
class ExchangeConfig:
    """Exchange connection configuration."""
    api_key: str = field(default="", repr=False)  # never in logs
    api_secret: str = field(default="", repr=False)
    testnet: Optional[bool] = None  # None: read BINANCE_TESTNET
    rate_limit: float = 0.5  # seconds between requests
    max_retries: int = 3
    retry_delay: float = 2.0

    def __post_init__(self):
        # Credentials are never stored in code or config files: when not passed
        # explicitly they are read from the environment (see .env.example).
        if not self.api_key:
            self.api_key = os.environ.get("BINANCE_API_KEY", "")
        if not self.api_secret:
            self.api_secret = os.environ.get("BINANCE_API_SECRET", "")
        if self.testnet is None:
            self.testnet = _testnet_from_env()

    @property
    def has_credentials(self) -> bool:
        return bool(self.api_key and self.api_secret)

    def require_credentials(self) -> None:
        """Fail closed: refuse to proceed without API credentials."""
        if not self.has_credentials:
            raise RuntimeError(
                "BINANCE_API_KEY / BINANCE_API_SECRET are not set; "
                "live trading refuses to start (see .env.example)."
            )

    @classmethod
    def from_env(cls, testnet: Optional[bool] = None) -> "ExchangeConfig":
        """Load exchange config from environment variables."""
        return cls(testnet=testnet)

    @classmethod
    def from_file(cls, filepath: str) -> "ExchangeConfig":
        """Load non-secret exchange settings from JSON; credentials come from env."""
        with open(filepath, 'r') as f:
            data = json.load(f)
        return cls(testnet=data.get('testnet'))


@dataclass
class DataConfig:
    """Data handling configuration."""
    cache_dir: str = "data/cache"
    raw_dir: str = "data/raw"
    processed_dir: str = "data/processed"
    quote_currency: str = "USDT"
    n_coins: int = 50
    intervals: List[str] = field(default_factory=lambda: ["15m", "1h", "4h"])
    cache_expiry_hours: int = 24
    enable_cache: bool = True


@dataclass
class StrategyConfig:
    """Strategy-specific configuration."""
    # Pair selection parameters
    correlation_threshold: float = 0.5
    cointegration_pvalue: float = 0.05
    normality_pvalue: float = 0.05
    min_half_life: float = 1.0
    max_half_life: float = 100.0
    hedge_ratio_bounds: tuple = (0.25, 4.0)
    
    # Entry/Exit parameters  
    entry_zscore: float = 2.0
    exit_zscore: float = 0.0
    stop_loss_zscore: float = 3.5
    max_holding_periods: int = 100
    
    # Formation/Trading window
    formation_periods: int = 240  # in bars
    trading_periods: int = 24  # in bars
    
    def __post_init__(self):
        self.hedge_ratio_bounds = tuple(self.hedge_ratio_bounds)  # JSON gives a list


@dataclass
class RiskConfig:
    """Limits and costs applied by TradingEngine. It has no automatic stop: exits come from the strategy."""
    max_position_size: float = 0.1  # 10% of portfolio
    max_drawdown: float = 0.2  # 20% max drawdown
    leverage: int = 1
    trading_fee: float = 0.0005  # 0.05%
    slippage: float = 0.001  # 0.1%


@dataclass
class BacktestConfig:
    """Backtesting-specific configuration."""
    initial_capital: float = 10000.0
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    window_shift_hours: int = 24
    train_test_split: float = 0.8
    walk_forward: bool = True
    monte_carlo_runs: int = 1000


@dataclass 
class OptimizationConfig:
    """Optimization parameters configuration."""
    method: str = "differential_evolution"  # or "grid_search", "bayesian"
    max_iterations: int = 100
    population_size: int = 50
    tolerance: float = 0.001
    n_jobs: int = -1  # Use all CPUs
    
    # Parameter bounds for optimization
    param_bounds: Dict[str, tuple] = field(default_factory=lambda: {
        "entry_zscore": (1.5, 3.5),
        "stop_loss_zscore": (2.0, 5.0),
        "exit_zscore": (-0.5, 0.5),
        "max_holding_periods": (10, 200),
    })
    
    def __post_init__(self):
        self.param_bounds = {k: tuple(v) for k, v in self.param_bounds.items()}  # JSON gives lists


@dataclass
class Config:
    """
    Master configuration class that aggregates all config components.
    
    TradingEngine reads mode, exchange, risk, backtest.initial_capital and
    data.quote_currency. The other fields are storage for your own scripts:
    pass them on yourself, e.g. to PairTradingStrategy or DataCache.
    BacktestRunner has its own quantbox.backtest.BacktestConfig.
    
    Usage:
        config = Config.from_file("config.json")
        # or
        config = Config(
            mode=TradingMode.BACKTEST,
            exchange=ExchangeConfig(...),
            ...
        )
    """
    mode: TradingMode = TradingMode.BACKTEST
    interval: str = "15m"
    exchange: ExchangeConfig = field(default_factory=ExchangeConfig)
    data: DataConfig = field(default_factory=DataConfig)
    strategy: StrategyConfig = field(default_factory=StrategyConfig)
    risk: RiskConfig = field(default_factory=RiskConfig)
    backtest: BacktestConfig = field(default_factory=BacktestConfig)
    optimization: OptimizationConfig = field(default_factory=OptimizationConfig)
    
    # Logging
    log_level: str = "INFO"
    log_file: str = "quantbox.log"
    
    def __post_init__(self):
        """Validate configuration after initialization."""
        self._validate()
        self._create_directories()
    
    def _validate(self):
        """Validate configuration values."""
        self.mode = TradingMode(self.mode)  # accepts "paper" too
        if not isinstance(self.backtest, BacktestConfig):
            raise TypeError("Config.backtest needs quantbox.core.config.BacktestConfig; "
                            "quantbox.backtest.BacktestConfig goes to BacktestRunner")
        
        if self.strategy.entry_zscore <= self.strategy.exit_zscore:
            raise ValueError("entry_zscore must be greater than exit_zscore")
        
        if self.strategy.stop_loss_zscore <= self.strategy.entry_zscore:
            raise ValueError("stop_loss_zscore must be greater than entry_zscore")
        
        if not 0 < self.backtest.train_test_split < 1:
            raise ValueError("train_test_split must be between 0 and 1")
        
        if self.risk.max_position_size <= 0 or self.risk.max_position_size > 1:
            raise ValueError("max_position_size must be between 0 and 1")

        # Live trading is fail-closed: no credentials in the environment, no start.
        if self.mode == TradingMode.LIVE:
            self.exchange.require_credentials()
    
    def _create_directories(self):
        """Create necessary directories if they don't exist."""
        for dir_path in [self.data.cache_dir, self.data.raw_dir, self.data.processed_dir]:
            Path(dir_path).mkdir(parents=True, exist_ok=True)
    
    @classmethod
    def from_file(cls, filepath: str) -> "Config":
        """Load configuration from JSON file."""
        with open(filepath, 'r') as f:
            data = json.load(f)
        
        unknown = data.keys() - cls.__dataclass_fields__.keys()
        if unknown:
            raise ValueError(f"Unknown settings in {filepath}: {sorted(unknown)}")
        
        exchange = data.get('exchange', {})
        if exchange.get('api_key') or exchange.get('api_secret'):
            raise ValueError(
                "API credentials do not belong in a config file; "
                "set BINANCE_API_KEY / BINANCE_API_SECRET (see .env.example)."
            )
        
        # A file saved without BINANCE_TESTNET must not turn the testnet off
        if exchange.get('testnet') is False and _testnet_from_env():
            exchange = {**exchange, 'testnet': True}
        
        return cls(
            mode=TradingMode(data.get('mode', 'backtest')),
            interval=data.get('interval', '15m'),
            exchange=ExchangeConfig(**exchange),
            data=DataConfig(**data.get('data', {})),
            strategy=StrategyConfig(**data.get('strategy', {})),
            risk=RiskConfig(**data.get('risk', {})),
            backtest=BacktestConfig(**data.get('backtest', {})),
            optimization=OptimizationConfig(**data.get('optimization', {})),
            log_level=data.get('log_level', 'INFO'),
            log_file=data.get('log_file', 'quantbox.log'),
        )
    
    def to_dict(self) -> Dict[str, Any]:
        """Every setting except the API credentials, which stay in the environment."""
        data = asdict(self)
        data['mode'] = self.mode.value
        for secret in ('api_key', 'api_secret'):
            del data['exchange'][secret]
        return data
    
    def save(self, filepath: str):
        """Save configuration to JSON file."""
        with open(filepath, 'w') as f:
            json.dump(self.to_dict(), f, indent=2)


def get_default_config() -> Config:
    """Get default configuration for quick start."""
    return Config()
