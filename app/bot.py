import asyncio
import uuid

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    Message,
    CallbackQuery,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
)

from app.config import settings
from app.db import db_conn
from app.rollypay import new_payment

if not settings.bot_token:
    raise RuntimeError("Заполните BOT_TOKEN в переменных окружения")

bot = Bot(settings.bot_token)
dp = Dispatcher()
upload_mode = {}


def admin(uid: int) -> bool:
    return uid in settings.admin_ids


def menu():
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="Каталог", callback_data="catalog")],
            [InlineKeyboardButton(text="Мои заказы", callback_data="orders")],
        ]
    )


@dp.message(CommandStart())
async def start(message: Message):
    with db_conn() as db:
        db.execute(
            "INSERT INTO users(telegram_id,username) VALUES(?,?) "
            "ON CONFLICT(telegram_id) DO UPDATE SET username=excluded.username",
            (message.from_user.id, message.from_user.username or ""),
        )
    await message.answer("Добро пожаловать в CrazyStore.", reply_markup=menu())


@dp.message(Command("admin"))
async def admin_help(message: Message):
    if not admin(message.from_user.id):
        return
    await message.answer(
        "/addcat Название\n"
        "/addproduct ID_категории | Название | Цена_руб\n"
        "/addkeys ID_товара — затем пришлите ключи по одному на строку\n"
        "/catalog_admin"
    )


@dp.message(Command("addcat"))
async def add_category(message: Message):
    if not admin(message.from_user.id):
        return
    name = message.text.partition(" ")[2].strip()
    if not name:
        return await message.answer("Формат: /addcat Название")
    with db_conn() as db:
        cur = db.execute("INSERT INTO categories(name) VALUES(?)", (name,))
        category_id = cur.lastrowid
    await message.answer(f"Категория создана. ID: {category_id}")


@dp.message(Command("addproduct"))
async def add_product(message: Message):
    if not admin(message.from_user.id):
        return
    try:
        cat, name, price = [value.strip() for value in message.text.partition(" ")[2].split("|")]
        price = int(price)
        if not name or price <= 0:
            raise ValueError
        with db_conn() as db:
            exists = db.execute(
                "SELECT id FROM categories WHERE id=? AND active=1",
                (int(cat),),
            ).fetchone()
            if not exists:
                return await message.answer("Активная категория с таким ID не найдена.")
            cur = db.execute(
                "INSERT INTO products(category_id,name,price_rub) VALUES(?,?,?)",
                (int(cat), name, price),
            )
            product_id = cur.lastrowid
        await message.answer(f"Товар добавлен. ID: {product_id}")
    except (ValueError, TypeError):
        await message.answer("Формат: /addproduct ID_категории | Название | Цена_руб")


@dp.message(Command("addkeys"))
async def add_keys(message: Message):
    if not admin(message.from_user.id):
        return
    try:
        product_id = int(message.text.partition(" ")[2].strip())
    except ValueError:
        return await message.answer("Формат: /addkeys ID_товара")
    with db_conn() as db:
        exists = db.execute("SELECT id FROM products WHERE id=?", (product_id,)).fetchone()
    if not exists:
        return await message.answer("Товар с таким ID не найден.")
    upload_mode[message.from_user.id] = product_id
    await message.answer("Пришлите ключи одним сообщением, каждый с новой строки.")


@dp.message(Command("catalog_admin"))
async def admin_catalog(message: Message):
    if not admin(message.from_user.id):
        return
    with db_conn() as db:
        cats = db.execute("SELECT id,name FROM categories ORDER BY id").fetchall()
        items = db.execute(
            "SELECT p.id,p.category_id,p.name,p.price_rub,COUNT(s.id) AS n "
            "FROM products p LEFT JOIN stock s "
            "ON s.product_id=p.id AND s.status='available' "
            "GROUP BY p.id ORDER BY p.id"
        ).fetchall()
    lines = ["Категории:"] + [f'#{c["id"]} {c["name"]}' for c in cats]
    lines += ["", "Товары:"] + [
        f'#{p["id"]} (кат. {p["category_id"]}) {p["name"]} — '
        f'{p["price_rub"]} ₽; ключей: {p["n"]}'
        for p in items
    ]
    await message.answer("\n".join(lines) if cats or items else "Каталог пуст.")


@dp.message(F.text)
async def keys_text(message: Message):
    uid = message.from_user.id
    if not admin(uid) or uid not in upload_mode:
        return
    product_id = upload_mode.pop(uid)
    values = [value.strip() for value in message.text.splitlines() if value.strip()]
    with db_conn() as db:
        db.executemany(
            "INSERT OR IGNORE INTO stock(product_id,key_value) VALUES(?,?)",
            [(product_id, value) for value in values],
        )
    await message.answer(f"Обработано строк: {len(values)}")


@dp.callback_query(F.data == "catalog")
async def catalog(call: CallbackQuery):
    with db_conn() as db:
        cats = db.execute(
            "SELECT id,name FROM categories WHERE active=1 ORDER BY id"
        ).fetchall()
    rows = [
        [InlineKeyboardButton(text=c["name"], callback_data=f'cat:{c["id"]}')]
        for c in cats
    ]
    await call.message.answer(
        "Выберите категорию:" if rows else "Каталог пока пуст.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows) if rows else None,
    )
    await call.answer()


@dp.callback_query(F.data.startswith("cat:"))
async def category(call: CallbackQuery):
    try:
        category_id = int(call.data.split(":", 1)[1])
    except ValueError:
        await call.answer("Некорректная категория.", show_alert=True)
        return
    with db_conn() as db:
        items = db.execute(
            "SELECT p.id,p.name,p.price_rub,COUNT(s.id) AS n "
            "FROM products p LEFT JOIN stock s "
            "ON s.product_id=p.id AND s.status='available' "
            "WHERE p.category_id=? AND p.active=1 "
            "GROUP BY p.id ORDER BY p.id",
            (category_id,),
        ).fetchall()
    rows = [
        [
            InlineKeyboardButton(
                text=f'{p["name"]} — {p["price_rub"]} ₽',
                callback_data=f'item:{p["id"]}',
            )
        ]
        for p in items
        if p["n"] > 0
    ]
    await call.message.answer(
        "Выберите товар:" if rows else "Нет товаров в наличии.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows) if rows else None,
    )
    await call.answer()


@dp.callback_query(F.data.startswith("item:"))
async def purchase(call: CallbackQuery):
    try:
        product_id = int(call.data.split(":", 1)[1])
    except ValueError:
        await call.answer("Некорректный товар.", show_alert=True)
        return

    order_id = "cs_" + uuid.uuid4().hex
    with db_conn() as db:
        product = db.execute(
            "SELECT * FROM products WHERE id=? AND active=1",
            (product_id,),
        ).fetchone()
        stock_count = db.execute(
            "SELECT COUNT(*) AS n FROM stock WHERE product_id=? AND status='available'",
            (product_id,),
        ).fetchone()["n"]
        if not product or not stock_count:
            await call.answer("Товар закончился.", show_alert=True)
            return
        db.execute(
            "INSERT INTO orders(order_id,telegram_id,product_id,amount_rub) VALUES(?,?,?,?)",
            (order_id, call.from_user.id, product_id, product["price_rub"]),
        )

    try:
        payment = await new_payment(order_id, product["price_rub"], product["name"])
        with db_conn() as db:
            db.execute(
                "UPDATE orders SET payment_id=? WHERE order_id=?",
                (payment["payment_id"], order_id),
            )
        keyboard = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="Оплатить через RollyPay", url=payment["pay_url"])]
            ]
        )
        await call.message.answer(
            f'Заказ {order_id}\nСумма: {product["price_rub"]} ₽\n'
            "После подтверждения оплаты ключ придёт сюда.",
            reply_markup=keyboard,
        )
    except Exception:
        with db_conn() as db:
            db.execute(
                "UPDATE orders SET status='payment_error' WHERE order_id=?",
                (order_id,),
            )
        await call.message.answer(
            "Не удалось создать платёж. Проверьте настройки RollyPay или попробуйте позже."
        )
    await call.answer()


@dp.callback_query(F.data == "orders")
async def orders(call: CallbackQuery):
    with db_conn() as db:
        rows = db.execute(
            "SELECT order_id,amount_rub,status FROM orders "
            "WHERE telegram_id=? ORDER BY rowid DESC LIMIT 10",
            (call.from_user.id,),
        ).fetchall()
    result_text = "\n".join(
        f'{row["order_id"]} — {row["amount_rub"]} ₽ — {row["status"]}'
        for row in rows
    ) or "Заказов пока нет."
    await call.message.answer(result_text)
    await call.answer()


async def deliver_outbox():
    while True:
        await asyncio.sleep(3)
        with db_conn() as db:
            rows = db.execute(
                "SELECT * FROM outbox WHERE sent=0 ORDER BY rowid LIMIT 20"
            ).fetchall()
        for row in rows:
            try:
                await bot.send_message(
                    row["telegram_id"],
                    f'Оплата подтверждена. Ваш ключ:\n{row["key_value"]}',
                )
                with db_conn() as db:
                    db.execute(
                        "UPDATE outbox SET sent=1 WHERE order_id=?",
                        (row["order_id"],),
                    )
            except Exception:
                # Leave the item pending; it will be retried on the next pass.
                continue


async def run_bot():
    await asyncio.gather(dp.start_polling(bot), deliver_outbox())
