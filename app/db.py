import os
import sqlite3
from contextlib import contextmanager
from app.config import settings


@contextmanager
def db_conn():
    os.makedirs(os.path.dirname(settings.db_path) or ".", exist_ok=True)
    conn = sqlite3.connect(settings.db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA journal_mode=WAL")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db():
    with db_conn() as db:
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS users(
                telegram_id INTEGER PRIMARY KEY,
                username TEXT
            );
            CREATE TABLE IF NOT EXISTS categories(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                active INTEGER DEFAULT 1
            );
            CREATE TABLE IF NOT EXISTS products(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                category_id INTEGER NOT NULL,
                name TEXT NOT NULL,
                price_rub INTEGER NOT NULL,
                active INTEGER DEFAULT 1,
                FOREIGN KEY(category_id) REFERENCES categories(id)
            );
            CREATE TABLE IF NOT EXISTS stock(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                product_id INTEGER NOT NULL,
                key_value TEXT NOT NULL,
                status TEXT DEFAULT 'available',
                order_id TEXT,
                UNIQUE(product_id, key_value),
                FOREIGN KEY(product_id) REFERENCES products(id)
            );
            CREATE TABLE IF NOT EXISTS orders(
                order_id TEXT PRIMARY KEY,
                telegram_id INTEGER NOT NULL,
                product_id INTEGER NOT NULL,
                amount_rub INTEGER NOT NULL,
                payment_id TEXT UNIQUE,
                status TEXT DEFAULT 'pending',
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY(product_id) REFERENCES products(id)
            );
            CREATE TABLE IF NOT EXISTS outbox(
                order_id TEXT PRIMARY KEY,
                telegram_id INTEGER NOT NULL,
                key_value TEXT NOT NULL,
                sent INTEGER DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS stock_lookup ON stock(product_id, status);
            CREATE INDEX IF NOT EXISTS orders_user ON orders(telegram_id, created_at);
            """
        )
        # Additive migrations for existing persistent SQLite databases.
        category_columns = {row["name"] for row in db.execute("PRAGMA table_info(categories)").fetchall()}
        if "parent_id" not in category_columns:
            db.execute("ALTER TABLE categories ADD COLUMN parent_id INTEGER REFERENCES categories(id)")
        product_columns = {row["name"] for row in db.execute("PRAGMA table_info(products)").fetchall()}
        if "key_term" not in product_columns:
            db.execute("ALTER TABLE products ADD COLUMN key_term TEXT NOT NULL DEFAULT 'Не указан'")
        if "channel_id" not in product_columns:
            db.execute("ALTER TABLE products ADD COLUMN channel_id TEXT")
        order_columns = {row["name"] for row in db.execute("PRAGMA table_info(orders)").fetchall()}
        # Older deployed databases may use a legacy orders layout. Add every
        # column required by the current bot in-place, preserving old records.
        if "product_id" not in order_columns:
            db.execute("ALTER TABLE orders ADD COLUMN product_id INTEGER")
        if "telegram_id" not in order_columns:
            db.execute("ALTER TABLE orders ADD COLUMN telegram_id INTEGER NOT NULL DEFAULT 0")
        if "amount_rub" not in order_columns:
            db.execute("ALTER TABLE orders ADD COLUMN amount_rub INTEGER NOT NULL DEFAULT 0")
        if "payment_id" not in order_columns:
            db.execute("ALTER TABLE orders ADD COLUMN payment_id TEXT")
        if "status" not in order_columns:
            db.execute("ALTER TABLE orders ADD COLUMN status TEXT NOT NULL DEFAULT 'pending'")
        if "created_at" not in order_columns:
            db.execute("ALTER TABLE orders ADD COLUMN created_at TEXT")
            db.execute("UPDATE orders SET created_at=CURRENT_TIMESTAMP WHERE created_at IS NULL")
        if "order_id" not in order_columns:
            db.execute("ALTER TABLE orders ADD COLUMN order_id TEXT")
        if "key_term" not in order_columns:
            db.execute("ALTER TABLE orders ADD COLUMN key_term TEXT NOT NULL DEFAULT 'Не указан'")
        if "quantity" not in order_columns:
            db.execute("ALTER TABLE orders ADD COLUMN quantity INTEGER NOT NULL DEFAULT 1")
        if "order_id" not in order_columns:
            db.execute("ALTER TABLE orders ADD COLUMN order_id TEXT")
        if "key_term" not in order_columns:
            db.execute("ALTER TABLE orders ADD COLUMN key_term TEXT NOT NULL DEFAULT 'Не указан'")
        db.executescript("""
            CREATE TABLE IF NOT EXISTS favorites(
                telegram_id INTEGER NOT NULL,
                product_id INTEGER NOT NULL,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY(telegram_id, product_id)
            );
            CREATE TABLE IF NOT EXISTS promo_codes(
                code TEXT PRIMARY KEY COLLATE NOCASE,
                discount_percent INTEGER NOT NULL,
                max_uses INTEGER NOT NULL DEFAULT 0,
                used_count INTEGER NOT NULL DEFAULT 0,
                active INTEGER NOT NULL DEFAULT 1
            );
            CREATE TABLE IF NOT EXISTS promo_uses(
                code TEXT NOT NULL,
                telegram_id INTEGER NOT NULL,
                order_id TEXT NOT NULL UNIQUE,
                PRIMARY KEY(code, telegram_id, order_id)
            );
            CREATE TABLE IF NOT EXISTS blocked_users(
                telegram_id INTEGER PRIMARY KEY,
                reason TEXT DEFAULT ''
            );
        """)
        outbox_columns = {row["name"] for row in db.execute("PRAGMA table_info(outbox)").fetchall()}
        if "invite_url" not in outbox_columns:
            db.execute("ALTER TABLE outbox ADD COLUMN invite_url TEXT")
        promo_use_columns = {row["name"] for row in db.execute("PRAGMA table_info(promo_uses)").fetchall()}
        if "redeemed" not in promo_use_columns:
            db.execute("ALTER TABLE promo_uses ADD COLUMN redeemed INTEGER NOT NULL DEFAULT 0")

        # ShadowCheat reseller API integration.
        product_columns = {row["name"] for row in db.execute("PRAGMA table_info(products)").fetchall()}
        if "shadowcheat_api" not in product_columns:
            db.execute("ALTER TABLE products ADD COLUMN shadowcheat_api INTEGER NOT NULL DEFAULT 0")
        db.execute("""
            CREATE TABLE IF NOT EXISTS app_settings(
                setting_key TEXT PRIMARY KEY,
                setting_value TEXT NOT NULL
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS external_orders(
                order_id TEXT PRIMARY KEY,
                status TEXT NOT NULL,
                keys_json TEXT,
                error TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        db.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS orders_order_id_unique "
            "ON orders(order_id) WHERE order_id IS NOT NULL"
        )
