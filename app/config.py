"""TKKBOT configuration, loaded from environment variables.

Every field maps to an environment variable of the same name (upper-cased),
e.g. ``BYBIT_API_KEY`` -> ``bybit_api_key``. See ``.env.example``.
"""
import os
from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict

# Written beside TKKBOT_CONFIG_PATH (the same Railway volume) so a replayed
# alert cannot trade twice across a redeploy. See ``Settings.dedupe_path``.
ALERT_IDS_FILENAME = "tkkbot_alert_ids.json"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # --- Bybit credentials ---
    bybit_api_key: str = ""
    bybit_api_secret: str = ""
    bybit_testnet: bool = False

    # --- Webhook auth ---
    webhook_secret: str = ""

    # --- Dashboard ---
    # Optional. If empty, the dashboard login uses WEBHOOK_SECRET.
    dashboard_password: str = ""
    # Optional path to a JSON file holding dashboard-tuned settings (e.g. on a
    # Railway volume: /data/tkkbot_config.json). Empty = settings are in-memory
    # only and reset to env defaults on restart.
    tkkbot_config_path: str = ""
    # The public origin TradingView should POST to, e.g.
    # https://tkkbot-production.up.railway.app. Only used to build the
    # copy-paste alert template. Set it when the app sits behind a proxy that
    # forwards a host uvicorn does not trust, where the request-derived URL
    # would otherwise come out as http://0.0.0.0:8000/.
    public_base_url: str = ""

    # --- Safety guardrails ---
    trading_enabled: bool = True
    allowed_symbols: str = "BTCUSDT"
    # Base-unit cap on one order. ``0`` = disabled, which is the default on
    # purpose: base units are not comparable across assets of different price
    # scales. 100 units is a fortune of BTC and barely one order of a $0.02
    # token — a 100-unit cap made low-priced pairs impossible to trade at all,
    # because Bybit's own minimum notional (often $5) can need thousands of
    # units. MAX_NOTIONAL_USD is the real size guardrail; set this only if you
    # also want a hard per-order unit ceiling.
    max_qty_per_order: float = 0.0
    max_notional_usd: float = 100000.0
    max_leverage: int = 5  # ceiling the dashboard allows for leverage (raise to go above 5x)
    margin_usage_percent: float = 0.90  # auto-size uses 90% of wallet balance as margin

    # --- Defaults applied when an alert omits values ---
    default_leverage: int = 5
    default_tp_percent: float = 0.0   # 0 = do not attach a take-profit
    default_sl_percent: float = 0.04  # 4% price move = 20% of margin at 5x leverage

    # --- Behaviour ---
    cooldown_seconds: int = 5
    # How long an alert's own ``id`` is remembered so a replay cannot trade
    # twice. This is the durable half of duplicate suppression: the per-second
    # cooldown lives in memory and dies with the process, so a Railway redeploy
    # between TradingView's first attempt and its retry used to re-trade. 900s
    # covers the retry window (~5s x3) plus a restart or a slow deploy.
    alert_dedupe_seconds: int = 900
    # Optional explicit location for the remembered alert ids. Empty = derive it
    # from TKKBOT_CONFIG_PATH, so it lands on the same volume as the settings.
    alert_ids_path: str = ""
    # The zone timestamps are *shown* in — dashboard, Telegram, logs. Stored
    # values stay UTC, so this changes presentation only. Defaults to South
    # African Standard Time (UTC+2, no daylight saving); an unknown name falls
    # back to UTC rather than failing the boot.
    tz_name: str = "Africa/Johannesburg"
    # Which assets get a chat thread, comma separated. BTC only to start with;
    # empty = every monitored asset. The scanner reads the same CHAT_SYMBOLS for
    # its Telegram topics, so one variable widens both surfaces.
    chat_symbols: str = "BTC"
    # Where chat notes are kept. Empty = beside TKKBOT_CONFIG_PATH (same volume).
    chat_path: str = ""
    log_level: str = "INFO"
    port: int = 8000

    @property
    def allowed_symbol_set(self) -> set[str]:
        return {s.strip().upper() for s in self.allowed_symbols.split(",") if s.strip()}

    @property
    def chat_symbol_set(self) -> set[str] | None:
        """Symbols that get a chat; ``None`` means every monitored asset."""
        raw = (self.chat_symbols or "").strip()
        if not raw:
            return None
        return {part.strip().upper() for part in raw.split(",") if part.strip()}

    @property
    def chat_file(self) -> str:
        if self.chat_path:
            return self.chat_path
        if self.tkkbot_config_path:
            return os.path.join(
                os.path.dirname(self.tkkbot_config_path) or ".", "tkkbot_chat.json"
            )
        return ""

    @property
    def dedupe_path(self) -> str:
        """Where replayed alert ids are remembered, or "" for memory only."""
        if self.alert_ids_path:
            return self.alert_ids_path
        if self.tkkbot_config_path:
            return os.path.join(
                os.path.dirname(self.tkkbot_config_path) or ".", ALERT_IDS_FILENAME
            )
        # No volume configured: settings are in-memory too, so stay consistent
        # rather than inventing a path that would vanish on the next deploy.
        return ""


@lru_cache
def get_settings() -> Settings:
    return Settings()
