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
        product_columns = {row["name"] for row in db.execute("PRAGMA table_info(products)").fetchall()}
        if "key_term" not in product_columns:
            db.execute("ALTER TABLE products ADD COLUMN key_term TEXT NOT NULL DEFAULT 'Не указан'")
        order_columns = {row["name"] for row in db.execute("PRAGMA table_info(orders)").fetchall()}
        # Older deployed databases may predate order_id/key_term. Add columns
        # in-place; never drop or recreate persistent customer/order data.
        if "order_id" not in order_columns:
            db.execute("ALTER TABLE orders ADD COLUMN order_id TEXT")
        if "key_term" not in order_columns:
            db.execute("ALTER TABLE orders ADD COLUMN key_term TEXT NOT NULL DEFAULT 'Не указан'")
        db.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS orders_order_id_unique "
            "ON orders(order_id) WHERE order_id IS NOT NULL"
        )
