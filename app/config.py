import os
from dataclasses import dataclass
from dotenv import load_dotenv

load_dotenv()


def env_bool(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    bot_token: str = os.getenv("BOT_TOKEN", "")
    admin_ids: tuple = tuple(
        int(value.strip())
        for value in os.getenv("ADMIN_IDS", "6780071717").split(",")
        if value.strip()
    )
    api_key: str = os.getenv("ROLLYPAY_API_KEY", "")
    signing_secret: str = os.getenv("ROLLYPAY_SIGNING_SECRET", "")
    public_url: str = os.getenv("PUBLIC_BASE_URL", "").rstrip("/")
    test_mode: bool = env_bool("ROLLYPAY_TEST_MODE", True)
    deliver_test_orders: bool = env_bool("DELIVER_TEST_ORDERS", False)
    db_path: str = os.getenv("DATABASE_PATH", "data/crazystore.sqlite3")
    host: str = os.getenv("HOST", "0.0.0.0")
    port: int = int(os.getenv("PORT", "8080"))


settings = Settings()
