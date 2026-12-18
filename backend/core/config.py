from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application configuration loaded from environment variables and .env."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Hyperliquid Environment
    hl_network: Literal["mainnet", "testnet"] = "mainnet"
    hl_api_url: str = "https://api.hyperliquid.xyz"
    hl_ws_url: str = "wss://api.hyperliquid.xyz/ws"
    hl_node_info_url: str | None = None

    # Agent Wallet (API Wallet only - NEVER store main wallet private key!)
    hl_agent_private_key: SecretStr = SecretStr("")
    hl_subaccount_address: str = ""
    hl_vault_address: str = "0xdfc24b077bc1425ad1dea75bcb6f8158e10df303"

    # Database
    database_url: str = "sqlite+aiosqlite:///./hl_quant.db"

    # Rate Limiting
    hl_rate_limit_max_weight: int = 1200
    hl_rate_limit_degrade_ratio: float = 0.80

    # Prediction Markets
    polymarket_gamma_url: str = "https://gamma-api.polymarket.com"
    polymarket_data_url: str = "https://data-api.polymarket.com"
    kalshi_api_url: str = "https://api.elections.kalshi.com/trade-api/v2"

    # Telegram Bot
    tg_bot_token: SecretStr = SecretStr("")
    tg_chat_id: str = ""

    # Risk Guardian Thresholds
    risk_max_single_loss_pct: float = 0.015
    risk_daily_drawdown_pct: float = 0.05
    risk_max_consecutive_stops: int = 5
    risk_max_leverage: float = 3.0
    risk_max_coin_exposure_pct: float = 0.30
    risk_max_spread_pct: float = 0.003
    risk_max_basis_pct: float = 0.02
    risk_ws_timeout_sec: int = 30


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached Settings instance."""
    return Settings()
