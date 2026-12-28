import asyncio
import logging
import uuid
import re
from datetime import datetime, timedelta, timezone
from html import escape

from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    Message,
    CallbackQuery,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
)

from app.config import settings
from app.db import db_conn
from app.rollypay import new_payment, get_payment

if not settings.bot_token:
    raise RuntimeError("Заполните BOT_TOKEN в переменных окружения")

bot = Bot(settings.bot_token)
dp = Dispatcher()
upload_mode = {}
admin_input = {}
quantity_input = {}
feature_input = {}
active_promos = {}
promo_input = {}


async def safe_callback_answer(call: CallbackQuery, text: str | None = None, **kwargs):
    try:
        await call.answer(text, **kwargs)
    except TelegramBadRequest as exc:
        # Telegram may expire a callback or the handler may already have answered it.
        if "query is too old" not in str(exc).lower() and "query id is invalid" not in str(exc).lower():
            raise


def admin(uid: int) -> bool:
    return uid in settings.admin_ids


def menu(uid: int):
    rows = [
        [InlineKeyboardButton(text="🛍 Открыть каталог", callback_data="catalog")],
        [InlineKeyboardButton(text="📦 Мои заказы", callback_data="orders")],
        [InlineKeyboardButton(text="👤 Профиль", callback_data="profile")],
        [InlineKeyboardButton(text="⭐ Избранное", callback_data="favorites")],
        [InlineKeyboardButton(text="🎟 Ввести промокод", callback_data="promo:enter")],
    ]
    if admin(uid):
        rows.append([InlineKeyboardButton(text="⚙️ Панель управления", callback_data="admin:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_menu():
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📂 Категории", callback_data="admin:categories"),
             InlineKeyboardButton(text="📦 Товары и остатки", callback_data="admin:products")],
            [InlineKeyboardButton(text="➕ Добавить категорию", callback_data="admin:addcat")],
            [InlineKeyboardButton(text="➕ Добавить товар", callback_data="admin:addproduct")],
            [InlineKeyboardButton(text="🔑 Загрузить ключи", callback_data="admin:addkeys")],
            [InlineKeyboardButton(text="🗑 Удалить ключи", callback_data="admin:removekeys")],
            [InlineKeyboardButton(text="✏️ Редактировать товары", callback_data="admin:editproducts")],
            [InlineKeyboardButton(text="🔗 Каналы товаров", callback_data="admin:channels")],
            [InlineKeyboardButton(text="🔌 ShadowCheat API", callback_data="admin:shadowcheat")],
            [InlineKeyboardButton(text="👥 Пользователи", callback_data="admin:users")],
            [InlineKeyboardButton(text="📣 Рассылка", callback_data="admin:broadcast")],
            [InlineKeyboardButton(text="🎟 Промокоды", callback_data="admin:promos")],
            [InlineKeyboardButton(text="⬅️ В главное меню", callback_data="admin:back")],
        ]
    )


def admin_back():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⬅️ В админ-панель", callback_data="admin:home")]
    ])


@dp.message(CommandStart())
async def start(message: Message):
    user = message.from_user
    display_name = " ".join(part for part in (user.first_name, user.last_name) if part).strip()
    if not display_name:
        display_name = user.username or str(user.id)

    is_new_user = False
    with db_conn() as db:
        is_new_user = db.execute(
            "SELECT 1 FROM users WHERE telegram_id=?", (user.id,)
        ).fetchone() is None
        # Older persistent databases may have a required full_name column,
        # while newly initialized databases may not. Match the actual schema.
        columns = {
            row["name"] for row in db.execute("PRAGMA table_info(users)").fetchall()
        }
        fields = ["telegram_id", "username"]
        values = [user.id, user.username or ""]
        if "full_name" in columns:
            fields.append("full_name")
            values.append(display_name)

        updates = ", ".join(
            f"{field}=excluded.{field}" for field in fields if field != "telegram_id"
        )
        placeholders = ", ".join("?" for _ in fields)
        db.execute(
            f"INSERT INTO users({', '.join(fields)}) VALUES({placeholders}) "
            f"ON CONFLICT(telegram_id) DO UPDATE SET {updates}",
            values,
        )
    if is_new_user:
        username_label = f"@{escape(user.username)}" if user.username else "не указан"
        registration_notice = (
            "👤 <b>НОВЫЙ ПОЛЬЗОВАТЕЛЬ</b>\n"
            f"Имя: <b>{escape(display_name)}</b>\n"
            f"Username: {username_label}\n"
            f"Telegram ID: <code>{user.id}</code>"
        )
        for admin_id in settings.admin_ids:
            try:
                await message.bot.send_message(admin_id, registration_notice, parse_mode="HTML")
            except Exception:
                logging.exception("Failed to notify admin %s about new user %s", admin_id, user.id)

    await message.answer(
        "🛒 <b>CRAZYSTORE</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"Здравствуйте, {display_name}!\n\n"
        "Здесь вы можете выбрать товар, оформить заказ и получить ключ автоматически "
        "после подтверждения оплаты.\n\n"
        "👇 <b>Выберите нужный раздел:</b>",
        reply_markup=menu(user.id),
        parse_mode="HTML",
    )


@dp.message(Command("admin"))
async def admin_help(message: Message):
    if not admin(message.from_user.id):
        return
    await message.answer("Панель управления CrazyStore:", reply_markup=admin_menu())


@dp.callback_query(F.data.startswith("admin:"))
async def admin_callbacks(call: CallbackQuery):
    if not admin(call.from_user.id):
        await call.answer("Нет доступа.", show_alert=True)
        return

    action = call.data.split(":", 1)[1]
    if action == "home":
        with db_conn() as db:
            cats = db.execute("SELECT COUNT(*) AS n FROM categories WHERE active=1").fetchone()["n"]
            products = db.execute("SELECT COUNT(*) AS n FROM products WHERE active=1").fetchone()["n"]
            stock = db.execute("SELECT COUNT(*) AS n FROM stock WHERE status='available'").fetchone()["n"]
            pending = db.execute("SELECT COUNT(*) AS n FROM orders WHERE status='pending'").fetchone()["n"]
        await call.message.edit_text(
            "⚙️ <b>ПАНЕЛЬ УПРАВЛЕНИЯ</b>\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "📊 <b>Состояние магазина</b>\n"
            f"📂 Категорий: <b>{cats}</b>\n"
            f"🛍 Товаров: <b>{products}</b>\n"
            f"🔑 Ключей в наличии: <b>{stock}</b>\n"
            f"⏳ Ожидают оплаты: <b>{pending}</b>\n\n"
            "Выберите действие:",
            reply_markup=admin_menu(),
            parse_mode="HTML",
        )
    elif action == "categories":
        with db_conn() as db:
            rows = db.execute("SELECT id,name,active,parent_id FROM categories ORDER BY id DESC").fetchall()
        lines = [f'#{r["id"]} — {"↳ " if r["parent_id"] else ""}{r["name"]} ({"активна" if r["active"] else "удалена"})' for r in rows]
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=f'🗑 {r["name"]}', callback_data=f'admin:delcat:{r["id"]}')]
            for r in rows if r["active"]
        ] + [
            [InlineKeyboardButton(text="➕ Добавить подкатегорию", callback_data="admin:addsubcat")],
            [InlineKeyboardButton(text="⬅️ Назад", callback_data="admin:home")]
        ])
        await call.message.edit_text("📂 Категории и подкатегории\n\n" + ("\n".join(lines) or "Категорий пока нет."), reply_markup=kb)
    elif action == "products":
        with db_conn() as db:
            rows = db.execute(
                "SELECT p.id,p.category_id,p.name,p.price_rub,p.key_term,p.active,p.shadowcheat_api,"
                "SUM(CASE WHEN s.status='available' THEN 1 ELSE 0 END) AS stock "
                "FROM products p LEFT JOIN stock s ON s.product_id=p.id "
                "GROUP BY p.id ORDER BY p.id DESC"
            ).fetchall()
        text = "\n".join(
            f'#{r["id"]} — {r["name"]}; кат. {r["category_id"]}; '
            f'{r["price_rub"]} ₽; срок: {r["key_term"]}; ключей: {"∞ (API)" if r["shadowcheat_api"] else (r["stock"] or 0)}; '
            f'{"активен" if r["active"] else "выключен"}'
            for r in rows
        ) or "Товаров пока нет."
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=f'🗑 {r["name"]}', callback_data=f'admin:delproduct:{r["id"]}')]
            for r in rows if r["active"]
        ] + [[InlineKeyboardButton(text="⬅️ Назад", callback_data="admin:home")]])
        await call.message.edit_text("📦 Товары и остатки\n\n" + text, reply_markup=kb)
    elif action == "shadowcheat":
        with db_conn() as db:
            token_row = db.execute("SELECT setting_value FROM app_settings WHERE setting_key='shadowcheat_token'").fetchone()
            products = db.execute("SELECT id,name,key_term,shadowcheat_api FROM products WHERE active=1 ORDER BY name").fetchall()
        token_state = "подключён" if token_row and token_row["setting_value"] else "не задан"
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🔐 Установить / заменить API-токен", callback_data="admin:shadowtoken")],
            [InlineKeyboardButton(text="🗑 Удалить API-токен", callback_data="admin:shadowtokendel")],
            *[
                [InlineKeyboardButton(
                    text=f'{"🟢" if p["shadowcheat_api"] else "⚪"} {p["name"]} · {p["key_term"]}',
                    callback_data=f'admin:shadowtoggle:{p["id"]}'
                )] for p in products
            ],
            [InlineKeyboardButton(text="⬅️ Назад", callback_data="admin:home")]
        ])
        await call.message.answer(
            "🔌 <b>SHADOWCHEAT API</b>\n"
            f"Токен: <b>{token_state}</b>\n\n"
            "Включи API для нужных товаров. После подтверждения оплаты бот закупит ключи "
            "в ShadowCheat и отправит их покупателю. Закупка списывает баланс аккаунта реселлера.",
            reply_markup=kb, parse_mode="HTML"
        )
    elif action == "shadowtoken":
        feature_input[call.from_user.id] = {"mode": "shadowcheat_token"}
        await call.message.answer(
            "Отправь API-токен из Mini App ShadowCheat → Профиль → API для реселлеров.\n"
            "Токен сохранится на сервере и не будет показываться повторно. Для отмены: /cancel",
            reply_markup=admin_back()
        )
    elif action == "shadowtokendel":
        with db_conn() as db:
            db.execute("DELETE FROM app_settings WHERE setting_key='shadowcheat_token'")
        await call.answer("Токен удалён.")
        await call.message.answer("API-токен ShadowCheat удалён.", reply_markup=admin_back())
    elif action.startswith("shadowtoggle:"):
        try:
            pid = int(action.split(":",1)[1])
        except ValueError:
            await call.answer("Некорректный товар.", show_alert=True)
            return
        with db_conn() as db:
            row = db.execute("SELECT shadowcheat_api,name,key_term FROM products WHERE id=?", (pid,)).fetchone()
            token = db.execute("SELECT setting_value FROM app_settings WHERE setting_key='shadowcheat_token'").fetchone()
            if not row:
                await call.answer("Товар не найден.", show_alert=True)
                return
            if not token or not token["setting_value"]:
                await call.answer("Сначала добавь API-токен.", show_alert=True)
                return
            new_state = 0 if row["shadowcheat_api"] else 1
            days_match = re.search(r"\d+", str(row["key_term"] or ""))
            if new_state and (not days_match or int(days_match.group()) not in (1,7,14,30,60)):
                await call.answer("В сроке товара укажи 1, 7, 14, 30 или 60 дней.", show_alert=True)
                return
            if new_state:
                db.execute("UPDATE products SET shadowcheat_api=1 WHERE id=?", (pid,))
            else:
                db.execute("UPDATE products SET shadowcheat_api=0 WHERE id=?", (pid,))
        await call.answer("Автозакупка включена." if new_state else "Автозакупка выключена.")
        await call.message.answer(
            f'Товар «{escape(row["name"])}»: {"ShadowCheat API включён" if new_state else "ShadowCheat API выключен"}.',
            reply_markup=admin_back()
        )
    elif action == "channels":
        with db_conn() as db:
            rows = db.execute("SELECT id,name,channel_id FROM products ORDER BY id DESC").fetchall()
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(
                text=f'{r["name"]} · {"канал задан" if r["channel_id"] else "канал не задан"}',
                callback_data=f'admin:setchannel:{r["id"]}'
            )] for r in rows
        ] + [[InlineKeyboardButton(text="⬅️ Назад", callback_data="admin:home")]])
        await call.message.answer("Выберите товар, для которого нужно указать канал:", reply_markup=kb)
    elif action.startswith("setchannel:"):
        try:
            pid = int(action.split(":", 1)[1])
        except ValueError:
            await call.answer("Некорректный ID товара.", show_alert=True)
            return
        feature_input[call.from_user.id] = {"mode": "product_channel", "pid": pid}
        await call.message.answer(
            "Отправьте ссылку на публичный канал (например, https://t.me/channel) "
            "или числовой ID приватного канала (например, -1001234567890).\n"
            "Бот проверит права администратора и право приглашать пользователей. "
            "Для удаления привязки отправьте: удалить"
        )
    elif action == "editproducts":
        with db_conn() as db:
            rows = db.execute("SELECT id,name,price_rub,key_term FROM products ORDER BY id DESC").fetchall()
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=f'{r["name"]} · {r["price_rub"]} ₽', callback_data=f'admin:editproduct:{r["id"]}')]
            for r in rows
        ] + [[InlineKeyboardButton(text="⬅️ Назад", callback_data="admin:home")]])
        await call.message.answer("Выберите товар для редактирования:", reply_markup=kb)
    elif action.startswith("editproduct:"):
        try:
            pid = int(action.split(":", 1)[1])
        except ValueError:
            await call.answer("Некорректный ID.", show_alert=True)
            return
        feature_input[call.from_user.id] = {"mode": "editproduct", "pid": pid}
        await call.message.answer("Отправьте: Название | Цена в рублях | Срок действия")
    elif action == "users":
        with db_conn() as db:
            rows = db.execute("SELECT telegram_id,username FROM users ORDER BY telegram_id DESC LIMIT 30").fetchall()
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=f'{r["username"] or "без username"} · {r["telegram_id"]}', callback_data=f'admin:user:{r["telegram_id"]}')]
            for r in rows
        ] + [[InlineKeyboardButton(text="⬅️ Назад", callback_data="admin:home")]])
        await call.message.answer("Пользователи (последние 30):", reply_markup=kb)
    elif action.startswith("user:"):
        try:
            target = int(action.split(":", 1)[1])
        except ValueError:
            await call.answer("Некорректный ID.", show_alert=True)
            return
        feature_input[call.from_user.id] = {"mode": "user", "target": target}
        await call.message.answer("Отправьте «block причина» или «unblock».")
    elif action == "broadcast":
        feature_input[call.from_user.id] = {"mode": "broadcast"}
        await call.message.answer("Отправьте текст рассылки.")
    elif action == "promos":
        with db_conn() as db:
            rows = db.execute("SELECT code,discount_percent,max_uses,used_count FROM promo_codes WHERE active=1 ORDER BY code").fetchall()
        lines = [f'{r["code"]}: -{r["discount_percent"]}%, {r["used_count"]}/{r["max_uses"] or "без лимита"}' for r in rows]
        await call.message.answer(("🎟 Промокоды\n" + "\n".join(lines) if lines else "Промокодов пока нет.") + "\nСоздать: /addpromo КОД ПРОЦЕНТЫ ЛИМИТ")
    elif action == "addcat":
        admin_input[call.from_user.id] = {"step": "category_name", "parent_id": None}
        await call.message.answer("Введите название корневой категории.", reply_markup=admin_back())
    elif action == "addsubcat":
        with db_conn() as db:
            parents = db.execute("SELECT id,name FROM categories WHERE active=1 ORDER BY name").fetchall()
        if not parents:
            await call.message.answer("Сначала создайте корневую категорию.", reply_markup=admin_back())
        else:
            kb = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text=row["name"], callback_data=f'admin:subcatparent:{row["id"]}')]
                for row in parents
            ] + [[InlineKeyboardButton(text="⬅️ Назад", callback_data="admin:categories")]])
            await call.message.answer("Выберите родительскую категорию:", reply_markup=kb)
    elif action.startswith("subcatparent:"):
        try:
            parent_id = int(action.split(":", 1)[1])
        except ValueError:
            await call.answer("Некорректная категория.", show_alert=True)
            return
        with db_conn() as db:
            parent = db.execute("SELECT id FROM categories WHERE id=? AND active=1", (parent_id,)).fetchone()
        if not parent:
            await call.answer("Категория не найдена.", show_alert=True)
            return
        admin_input[call.from_user.id] = {"step": "category_name", "parent_id": parent_id}
        await call.message.answer("Введите название подкатегории:", reply_markup=admin_back())
    elif action.startswith("delcat:"):
        try:
            cid = int(action.split(":", 1)[1])
        except ValueError:
            await call.answer("Некорректная категория.", show_alert=True)
            return
        with db_conn() as db:
            exists = db.execute("SELECT id FROM categories WHERE id=? AND active=1", (cid,)).fetchone()
            if not exists:
                await call.answer("Категория уже удалена.", show_alert=True)
                return
            db.execute("""WITH RECURSIVE tree(id) AS (
                SELECT id FROM categories WHERE id=?
                UNION ALL SELECT c.id FROM categories c JOIN tree t ON c.parent_id=t.id
            ) UPDATE categories SET active=0 WHERE id IN (SELECT id FROM tree)""", (cid,))
            db.execute("""UPDATE products SET active=0 WHERE category_id IN (
                WITH RECURSIVE tree(id) AS (
                    SELECT id FROM categories WHERE id=?
                    UNION ALL SELECT c.id FROM categories c JOIN tree t ON c.parent_id=t.id
                ) SELECT id FROM tree
            )""", (cid,))
        await call.answer("Удалено.")
        await call.message.answer("Категория, её подкатегории и товары скрыты из каталога. История заказов сохранена.", reply_markup=admin_back())
    elif action.startswith("delproduct:"):
        try:
            pid = int(action.split(":", 1)[1])
        except ValueError:
            await call.answer("Некорректный товар.", show_alert=True)
            return
        with db_conn() as db:
            cur = db.execute("UPDATE products SET active=0 WHERE id=? AND active=1", (pid,))
        if not cur.rowcount:
            await call.answer("Товар уже удалён.", show_alert=True)
            return
        await call.answer("Товар удалён.")
        await call.message.answer("Товар скрыт из каталога. Ключи и история заказов сохранены.", reply_markup=admin_back())
    elif action == "addproduct":
        with db_conn() as db:
            categories = db.execute(
                "SELECT id,name FROM categories WHERE active=1 ORDER BY name"
            ).fetchall()
        if not categories:
            await call.message.answer(
                "Сначала создайте категорию.", reply_markup=admin_back()
            )
        else:
            keyboard = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(
                    text=row["name"], callback_data=f"admin:productcat:{row['id']}"
                )]
                for row in categories
            ] + [[InlineKeyboardButton(text="⬅️ Назад", callback_data="admin:home")]])
            await call.message.answer("Выберите категорию для нового товара:", reply_markup=keyboard)
    elif action.startswith("productcat:"):
        try:
            category_id = int(action.split(":", 1)[1])
        except ValueError:
            await call.answer("Некорректная категория.", show_alert=True)
            return
        with db_conn() as db:
            category = db.execute(
                "SELECT id,name FROM categories WHERE id=? AND active=1", (category_id,)
            ).fetchone()
        if not category:
            await call.answer("Категория не найдена.", show_alert=True)
            return
        admin_input[call.from_user.id] = {
            "step": "product_name", "category_id": category_id
        }
        await call.message.answer(
            f"Категория: {category['name']}\nВведите название товара:",
            reply_markup=admin_back(),
        )
    elif action == "addkeys":
        with db_conn() as db:
            products = db.execute(
                "SELECT id,name,key_term FROM products WHERE active=1 ORDER BY name"
            ).fetchall()
        if not products:
            await call.message.answer("Сначала создайте товар.", reply_markup=admin_back())
        else:
            keyboard = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(
                    text=f'{row["name"]} · {row["key_term"] or "Срок не указан"}',
                    callback_data=f'admin:keyproduct:{row["id"]}'
                )]
                for row in products
            ] + [[InlineKeyboardButton(text="⬅️ Назад", callback_data="admin:home")]])
            await call.message.answer(
                "🔑 <b>ПОПОЛНЕНИЕ КЛЮЧЕЙ</b>\n"
                "━━━━━━━━━━━━━━━━━━\n"
                "Выберите товар и срок действия ключей:",
                reply_markup=keyboard,
                parse_mode="HTML",
            )
    elif action == "removekeys":
        with db_conn() as db:
            products = db.execute(
                "SELECT p.id,p.name,p.key_term,COUNT(s.id) AS stock "
                "FROM products p LEFT JOIN stock s "
                "ON s.product_id=p.id AND s.status='available' "
                "WHERE p.active=1 GROUP BY p.id ORDER BY p.name"
            ).fetchall()
        if not products:
            await call.message.answer("Активных товаров пока нет.", reply_markup=admin_back())
        else:
            keyboard = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(
                    text=f'{row["name"]} · {row["key_term"] or "Срок не указан"} · {row["stock"]} шт.',
                    callback_data=f'admin:removekeyproduct:{row["id"]}'
                )]
                for row in products
            ] + [[InlineKeyboardButton(text="⬅️ Назад", callback_data="admin:home")]])
            await call.message.answer(
                "🗑 <b>УДАЛЕНИЕ КЛЮЧЕЙ</b>\nВыберите товар и срок:",
                reply_markup=keyboard, parse_mode="HTML"
            )
    elif action.startswith("removekeyproduct:"):
        try:
            product_id = int(action.split(":", 1)[1])
        except ValueError:
            await call.answer("Некорректный товар.", show_alert=True)
            return
        with db_conn() as db:
            product = db.execute(
                "SELECT id,name,key_term FROM products WHERE id=? AND active=1",
                (product_id,),
            ).fetchone()
            keys = db.execute(
                "SELECT id,key_value FROM stock WHERE product_id=? AND status='available' ORDER BY id LIMIT 40",
                (product_id,),
            ).fetchall()
        if not product:
            await call.answer("Товар не найден.", show_alert=True)
            return
        if not keys:
            await call.message.answer("У этого товара нет доступных ключей.", reply_markup=admin_back())
        else:
            keyboard = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(
                    text=f'🗑 Ключ #{row["id"]} · {str(row["key_value"])[:18]}',
                    callback_data=f'admin:delkey:{row["id"]}'
                )]
                for row in keys
            ] + [[InlineKeyboardButton(text="⬅️ К товарам", callback_data="admin:removekeys")]])
            await call.message.answer(
                f'Выберите ключ для удаления: <b>{escape(product["name"])}</b> · '
                f'<b>{escape(product["key_term"] or "Срок не указан")}</b>\n'
                f'Показаны первые {len(keys)} доступных ключей.',
                reply_markup=keyboard, parse_mode="HTML"
            )
    elif action.startswith("delkey:"):
        try:
            stock_id = int(action.split(":", 1)[1])
        except ValueError:
            await call.answer("Некорректный ключ.", show_alert=True)
            return
        with db_conn() as db:
            row = db.execute(
                "SELECT id FROM stock WHERE id=? AND status='available'", (stock_id,)
            ).fetchone()
            if row:
                db.execute("DELETE FROM stock WHERE id=? AND status='available'", (stock_id,))
        if row:
            await call.answer("Ключ удалён.")
            await call.message.answer(f"🗑 Ключ #{stock_id} удалён из остатков.")
        else:
            await call.answer("Ключ уже удалён или продан.", show_alert=True)
    elif action.startswith("keyproduct:"):
        try:
            product_id = int(action.split(":", 1)[1])
        except ValueError:
            await call.answer("Некорректный товар.", show_alert=True)
            return
        with db_conn() as db:
            product = db.execute(
                "SELECT id,name,key_term FROM products WHERE id=? AND active=1",
                (product_id,),
            ).fetchone()
        if not product:
            await call.answer("Товар не найден.", show_alert=True)
            return
        upload_mode[call.from_user.id] = product_id
        await call.message.answer(
            "🔑 <b>ЗАГРУЗКА КЛЮЧЕЙ</b>\n"
            "━━━━━━━━━━━━━━━━━━\n"
            f'Товар: <b>{escape(product["name"])}</b>\n'
            f'Срок действия: <b>{escape(product["key_term"] or "Не указан")}</b>\n\n'
            "Отправьте ключи одним сообщением, каждый с новой строки.",
            reply_markup=admin_back(),
            parse_mode="HTML",
        )
    elif action == "back":
        admin_input.pop(call.from_user.id, None)
        await call.message.answer("Главное меню:", reply_markup=menu(call.from_user.id))
    await call.answer()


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
    await create_product(message, message.text.partition(" ")[2])


async def create_product(message: Message, raw: str):
    try:
        cat, name, price = [value.strip() for value in raw.split("|", 2)]
        category_id = int(cat)
        price = int(price)
        if not name or price <= 0:
            raise ValueError
        with db_conn() as db:
            exists = db.execute(
                "SELECT id FROM categories WHERE id=? AND active=1", (category_id,)
            ).fetchone()
            if not exists:
                return await message.answer("Активная категория с таким ID не найдена.")
            cur = db.execute(
                "INSERT INTO products(category_id,name,price_rub) VALUES(?,?,?)",
                (category_id, name, price),
            )
            product_id = cur.lastrowid
        await message.answer(f"Товар добавлен. ID: {product_id}")
    except (ValueError, TypeError):
        await message.answer("Формат: ID_категории | Название | Цена_в_рублях")


@dp.message(Command("addkeys"))
async def add_keys(message: Message):
    if not admin(message.from_user.id):
        return
    try:
        product_id = int(message.text.partition(" ")[2].strip())
    except ValueError:
        return await message.answer("Формат: /addkeys ID_товара")
    await begin_key_upload(message, product_id)


async def begin_key_upload(message: Message, product_id: int):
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
            "SELECT p.id,p.category_id,p.name,p.price_rub,p.shadowcheat_api,COUNT(s.id) AS n "
            "FROM products p LEFT JOIN stock s "
            "ON s.product_id=p.id AND s.status='available' "
            "GROUP BY p.id ORDER BY p.id"
        ).fetchall()
    lines = ["Категории:"] + [f'#{c["id"]} {c["name"]}' for c in cats]
    lines += ["", "Товары:"] + [
        f'#{p["id"]} (кат. {p["category_id"]}) {p["name"]} — '
        f'{p["price_rub"]} ₽; ключей: {"∞ (API)" if p["shadowcheat_api"] else p["n"]}'
        for p in items
    ]
    await message.answer("\n".join(lines) if cats or items else "Каталог пуст.")


@dp.message(F.forward_origin)
async def product_channel_forward(message: Message):
    uid = message.from_user.id
    state = feature_input.get(uid)
    if not admin(uid) or not state or state.get("mode") != "product_channel_forward":
        return
    origin = message.forward_origin
    chat = getattr(origin, "chat", None) if getattr(origin, "type", None) == "channel" else None
    if not chat or chat.type != "channel":
        return await message.answer("Нужно переслать именно сообщение из канала.")
    try:
        me = await bot.get_me()
        member = await bot.get_chat_member(chat.id, me.id)
        if member.status not in ("administrator", "creator"):
            raise ValueError("Бот не является администратором этого канала.")
        if member.status != "creator" and not getattr(member, "can_invite_users", False):
            raise ValueError("У бота нет права приглашать пользователей.")
        with db_conn() as db:
            db.execute("UPDATE products SET channel_id=? WHERE id=?", (str(chat.id), state["pid"]))
        feature_input.pop(uid, None)
        return await message.answer(
            f"✅ Канал привязан: <b>{escape(chat.title or str(chat.id))}</b>\n"
            "Проверка пройдена: бот может создавать пригласительные ссылки.",
            parse_mode="HTML", reply_markup=admin_back()
        )
    except Exception as exc:
        logging.warning("Private channel validation failed for product %s: %s", state["pid"], exc)
        return await message.answer(
            f"❌ Не удалось подтвердить права: {escape(str(exc))}\n"
            "Проверьте, что бот добавлен администратором с правом приглашать пользователей.",
            parse_mode="HTML"
        )


@dp.message(F.text)
async def admin_text_input(message: Message):
    uid = message.from_user.id
    if uid in promo_input:
        code = message.text.strip().upper()
        promo_input.pop(uid, None)
        if code in ("/CANCEL", "ОТМЕНА"):
            return await message.answer("Ввод промокода отменён.")
        with db_conn() as db:
            promo = db.execute(
                "SELECT code,discount_percent,max_uses,used_count FROM promo_codes WHERE code=? COLLATE NOCASE AND active=1",
                (code,),
            ).fetchone()
            if not promo:
                return await message.answer("Промокод не найден или отключён.")
            already_used = db.execute(
                "SELECT 1 FROM promo_uses WHERE code=? AND telegram_id=? AND redeemed=1 LIMIT 1",
                (promo["code"], uid),
            ).fetchone()
            reserved = db.execute(
                "SELECT COUNT(*) AS n FROM promo_uses WHERE code=? AND redeemed=0",
                (promo["code"],),
            ).fetchone()["n"]
            if already_used:
                return await message.answer("Вы уже использовали этот промокод.")
            if promo["max_uses"] and promo["used_count"] + reserved >= promo["max_uses"]:
                return await message.answer("Лимит использований этого промокода исчерпан.")
            active_promos[uid] = promo["code"]
        return await message.answer(
            f"Промокод {promo['code']} применён: скидка {promo['discount_percent']}%. "
            "Она будет учтена при следующем заказе."
        )
    if uid in quantity_input:
        if message.text.strip().lower() == "/cancel":
            quantity_input.pop(uid, None)
            return await message.answer("Ввод количества отменён.")
        product_id = quantity_input.pop(uid)
        try:
            quantity = int(message.text.strip())
            if quantity < 1 or quantity > 1000:
                raise ValueError
        except ValueError:
            quantity_input[uid] = product_id
            return await message.answer("Введите целое число от 1 до 1000 или /cancel.")
        with db_conn() as db:
            product = db.execute("SELECT shadowcheat_api FROM products WHERE id=?", (product_id,)).fetchone()
            stock = db.execute(
                "SELECT COUNT(*) AS n FROM stock WHERE product_id=? AND status='available'",
                (product_id,),
            ).fetchone()["n"]
        limit = 100 if product and product["shadowcheat_api"] else stock
        if quantity > limit:
            quantity_input[uid] = product_id
            return await message.answer(
                f"Максимум для этого товара: {limit}. Введите меньшее количество или /cancel."
            )
        return await create_purchase(message, uid, product_id, quantity)
    if uid in feature_input and feature_input[uid].get("mode") == "shadowcheat_token":
        raw_token = message.text.strip()
        if raw_token.lower() in ("/cancel", "отмена"):
            feature_input.pop(uid, None)
            return await message.answer("Ввод токена отменён.", reply_markup=admin_back())
        if len(raw_token) < 20 or len(raw_token) > 512 or any(ch.isspace() for ch in raw_token):
            return await message.answer("Токен выглядит некорректно. Отправь токен одной строкой или /cancel.")
        with db_conn() as db:
            db.execute(
                "INSERT INTO app_settings(setting_key,setting_value) VALUES('shadowcheat_token',?) "
                "ON CONFLICT(setting_key) DO UPDATE SET setting_value=excluded.setting_value",
                (raw_token,)
            )
        feature_input.pop(uid, None)
        try:
            await message.delete()
        except Exception:
            logging.warning("Could not delete the admin message containing the ShadowCheat token.")
        return await message.answer(
            "✅ API-токен сохранён. Теперь в разделе ShadowCheat API включи автозакупку для нужных товаров.",
            reply_markup=admin_back()
        )
    if uid in feature_input:
        state = feature_input.pop(uid)
        raw = message.text.strip()
        if state["mode"] == "product_channel":
            if raw.lower() in ("удалить", "remove", "нет"):
                with db_conn() as db:
                    db.execute("UPDATE products SET channel_id=NULL WHERE id=?", (state["pid"],))
                return await message.answer("Привязка канала удалена.", reply_markup=admin_back())
            channel_ref = raw.strip()
            private_link = re.fullmatch(
                r"(?:https?://)?t\.me/(?:\+([A-Za-z0-9_-]+)|joinchat/([A-Za-z0-9_-]+))/?",
                channel_ref
            )
            if private_link:
                state["mode"] = "product_channel_forward"
                state["invite_link"] = channel_ref
                feature_input[uid] = state
                return await message.answer(
                    "Приватная ссылка принята. Теперь перешлите сюда любое сообщение из этого канала. "
                    "Используйте функцию «Переслать», а не копирование текста."
                )
            match = re.fullmatch(r"(?:https?://)?(?:www\.)?t\.me/([A-Za-z0-9_]{5,})/?", channel_ref)
            if match:
                channel_ref = "@" + match.group(1)
            if not (channel_ref.startswith("@") or re.fullmatch(r"-100\d{5,}", channel_ref)):
                feature_input[uid] = state
                return await message.answer(
                    "Отправьте публичную ссылку t.me/имя, приватную ссылку t.me/+..., "
                    "или числовой ID приватного канала."
                )
            try:
                chat = await bot.get_chat(channel_ref)
                me = await bot.get_me()
                member = await bot.get_chat_member(chat.id, me.id)
                if member.status not in ("administrator", "creator"):
                    raise ValueError("Бот не является администратором канала.")
                if member.status != "creator" and not getattr(member, "can_invite_users", False):
                    raise ValueError("У бота нет права приглашать пользователей.")
                with db_conn() as db:
                    db.execute("UPDATE products SET channel_id=? WHERE id=?", (str(chat.id), state["pid"]))
                return await message.answer(
                    f"✅ Канал привязан: <b>{escape(chat.title or str(chat.id))}</b>\n"
                    "Проверка пройдена: бот может создавать пригласительные ссылки.",
                    parse_mode="HTML", reply_markup=admin_back()
                )
            except Exception as exc:
                feature_input[uid] = state
                logging.warning("Channel validation failed for product %s: %s", state["pid"], exc)
                return await message.answer(
                    f"❌ Не удалось подтвердить права бота: {escape(str(exc))}\n"
                    "Добавьте бота администратором канала с правом приглашать пользователей и отправьте ссылку ещё раз.",
                    parse_mode="HTML"
                )
        if state["mode"] == "editproduct":
            try:
                name, price, term = [part.strip() for part in raw.split("|", 2)]
                price = int(price)
                if not name or price <= 0 or not term:
                    raise ValueError
                with db_conn() as db:
                    db.execute("UPDATE products SET name=?,price_rub=?,key_term=? WHERE id=?", (name, price, term, state["pid"]))
                return await message.answer("Товар обновлён.", reply_markup=admin_back())
            except Exception:
                feature_input[uid] = state
                return await message.answer("Формат: Название | Цена | Срок")
        if state["mode"] == "user":
            with db_conn() as db:
                if raw.lower().startswith("block"):
                    db.execute("INSERT OR REPLACE INTO blocked_users(telegram_id,reason) VALUES(?,?)", (state["target"], raw[5:].strip()))
                elif raw.lower() == "unblock":
                    db.execute("DELETE FROM blocked_users WHERE telegram_id=?", (state["target"],))
                else:
                    feature_input[uid] = state
                    return await message.answer("Отправьте «block причина» или «unblock».")
            return await message.answer("Статус пользователя обновлён.")
        if state["mode"] == "broadcast":
            with db_conn() as db:
                targets = [r["telegram_id"] for r in db.execute("SELECT telegram_id FROM users").fetchall()]
            sent = 0
            for target in targets:
                try:
                    await bot.send_message(target, raw)
                    sent += 1
                except Exception:
                    pass
            return await message.answer(f"Рассылка завершена: {sent}/{len(targets)} доставлено.")
    if not admin(uid):
        return
    if uid in upload_mode:
        product_id = upload_mode.pop(uid)
        values = [value.strip() for value in message.text.splitlines() if value.strip()]
        if not values:
            return await message.answer("Не найдено ни одного ключа.")
        with db_conn() as db:
            db.executemany(
                "INSERT OR IGNORE INTO stock(product_id,key_value) VALUES(?,?)",
                [(product_id, value) for value in values],
            )
        return await message.answer(f"Загрузка завершена. Строк обработано: {len(values)}")
    action = admin_input.get(uid)
    if isinstance(action, dict) and action.get("step") == "product_name":
        name = message.text.strip()
        if not name:
            return await message.answer("Название не может быть пустым. Введите название товара:")
        action["name"] = name
        action["step"] = "product_price"
        admin_input[uid] = action
        return await message.answer(f"Товар: {name}\nТеперь введите цену в рублях (только число):")
    if isinstance(action, dict) and action.get("step") == "product_price":
        try:
            price = int(message.text.strip())
            if price <= 0:
                raise ValueError
        except ValueError:
            return await message.answer("Цена должна быть положительным целым числом. Введите цену ещё раз:")
        action["price"] = price
        action["step"] = "product_term"
        admin_input[uid] = action
        return await message.answer(
            "Укажите срок действия ключа (например: 1 день, 7 дней, 30 дней, 1 год или Бессрочно):"
        )
    if isinstance(action, dict) and action.get("step") == "product_term":
        term = message.text.strip()
        if not term or len(term) > 40:
            return await message.answer("Введите срок до 40 символов, например: 30 дней или Бессрочно.")
        with db_conn() as db:
            cur = db.execute(
                "INSERT INTO products(category_id,name,price_rub,key_term) VALUES(?,?,?,?)",
                (action["category_id"], action["name"], action["price"], term),
            )
            product_id = cur.lastrowid
        admin_input.pop(uid, None)
        return await message.answer(
            f"✅ Товар «{action['name']}» создан.\nID: {product_id}\n"
            f"Цена: {action['price']} ₽\nСрок ключа: {term}",
            reply_markup=admin_back(),
        )
    action = admin_input.pop(uid, None)
    if isinstance(action, dict) and action.get("step") == "category_name":
        name = message.text.strip()
        if not name or len(name) > 60:
            admin_input[uid] = action
            return await message.answer("Название должно содержать от 1 до 60 символов.")
        with db_conn() as db:
            cur = db.execute("INSERT INTO categories(name,parent_id) VALUES(?,?)", (name, action.get("parent_id")))
        return await message.answer(f"Категория создана. ID: {cur.lastrowid}", reply_markup=admin_back())
    if action == "addcat":
        name = message.text.strip()
        if not name:
            return await message.answer("Название не может быть пустым.")
        with db_conn() as db:
            cur = db.execute("INSERT INTO categories(name) VALUES(?)", (name,))
        return await message.answer(f"Категория создана. ID: {cur.lastrowid}")
    if action == "addproduct":
        return await create_product(message, message.text.strip())
    if action == "addkeys":
        try:
            product_id = int(message.text.strip())
        except ValueError:
            admin_input[uid] = "addkeys"
            return await message.answer("Нужен числовой ID товара. Попробуйте ещё раз.")
        return await begin_key_upload(message, product_id)


@dp.callback_query(F.data == "catalog")
async def catalog(call: CallbackQuery):
    with db_conn() as db:
        cats = db.execute(
            "SELECT id,name FROM categories WHERE active=1 AND parent_id IS NULL ORDER BY id"
        ).fetchall()
    rows = [
        [InlineKeyboardButton(text=c["name"], callback_data=f'cat:{c["id"]}')]
        for c in cats
    ]
    await call.message.answer(
        "🛍 <b>КАТАЛОГ</b>\n━━━━━━━━━━━━━━━━━━\nВыберите категорию:"
        if rows else "🛍 <b>КАТАЛОГ</b>\n━━━━━━━━━━━━━━━━━━\nПока здесь нет категорий.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows) if rows else None,
        parse_mode="HTML",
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
        cat = db.execute("SELECT id,name FROM categories WHERE id=? AND active=1", (category_id,)).fetchone()
        if not cat:
            await call.answer("Категория недоступна.", show_alert=True)
            return
        children = db.execute("SELECT id,name FROM categories WHERE parent_id=? AND active=1 ORDER BY name", (category_id,)).fetchall()
        items = db.execute(
            "SELECT p.id,p.name,p.price_rub,p.key_term,p.shadowcheat_api,COUNT(s.id) AS n "
            "FROM products p LEFT JOIN stock s ON s.product_id=p.id AND s.status='available' "
            "WHERE p.category_id=? AND p.active=1 GROUP BY p.id ORDER BY p.id", (category_id,)
        ).fetchall()
    rows = [[InlineKeyboardButton(text=f'📁 {c["name"]}', callback_data=f'cat:{c["id"]}')] for c in children]
    rows += [[InlineKeyboardButton(
        text=f'{p["name"]} · {p["price_rub"]} ₽ · {p["key_term"] or "Срок не указан"} · ' + ("В наличии: ∞" if p["shadowcheat_api"] else (f'Осталось: {p["n"]}' if p["n"] > 0 else "Нет в наличии")),
        callback_data=f'item:{p["id"]}'
    )] for p in items]
    await call.message.answer(
        f'📂 <b>{escape(cat["name"])}</b>\n━━━━━━━━━━━━━━━━━━\nВыберите вложенную категорию или товар:'
        if rows else f'📂 <b>{escape(cat["name"])}</b>\nВ этой категории пока пусто.',
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows) if rows else None, parse_mode="HTML"
    )
    await call.answer()


@dp.callback_query(F.data.startswith("item:"))
async def choose_quantity(call: CallbackQuery):
    try:
        product_id = int(call.data.split(":", 1)[1])
    except (ValueError, IndexError):
        await call.answer("Не удалось определить товар.", show_alert=True)
        return
    with db_conn() as db:
        product = db.execute(
            "SELECT p.id,p.name,p.price_rub,p.key_term,p.shadowcheat_api,"
            "(SELECT COUNT(*) FROM stock s WHERE s.product_id=p.id AND s.status='available') AS stock "
            "FROM products p WHERE p.id=? AND p.active=1",
            (product_id,),
        ).fetchone()
    if not product:
        await call.answer("Товар больше недоступен.", show_alert=True)
        return
    stock = product["stock"]
    if product["shadowcheat_api"]:
        quantities = [1, 2, 3, 5, 10]
    else:
        if stock <= 0:
            await call.answer("Ключи закончились. Ожидайте пополнения.", show_alert=True)
            await call.message.answer("😕 Ключи этого товара закончились. Дождитесь пополнения.")
            return
        quantities = [n for n in (1, 2, 3, 5, 10) if n <= stock]
    rows = [
        [InlineKeyboardButton(
            text=f"{n} ключ{'а' if n in (2,3,4) else 'ей' if n >= 5 else ''} · {product['price_rub'] * n} ₽",
            callback_data=f"qty:{product_id}:{n}"
        )]
        for n in quantities
    ]
    rows.append([InlineKeyboardButton(text="⭐ В избранное", callback_data=f"favadd:{product_id}")])
    rows.append([InlineKeyboardButton(text="✍️ Другое количество", callback_data=f"qtycustom:{product_id}")])
    await call.message.answer(
        "🔢 <b>ВЫБОР КОЛИЧЕСТВА</b>\n━━━━━━━━━━━━━━━━━━\n"
        f"Товар: <b>{escape(product['name'])}</b>\n"
        f"Срок ключа: <b>{escape(product['key_term'] or 'Не указан')}</b>\n"
        f"Цена за 1 ключ: <b>{product['price_rub']} ₽</b>\n"
        f"В наличии: <b>{'∞ (ShadowCheat API)' if product['shadowcheat_api'] else stock}</b>\n\nВыберите количество:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        parse_mode="HTML",
    )
    await call.answer()


async def create_purchase(message: Message, user_id: int, product_id: int, quantity: int):
    if quantity < 1 or quantity > 1000:
        await message.answer("Укажите количество от 1 до 1000.")
        return
    order_id = "cs_" + uuid.uuid4().hex
    try:
        with db_conn() as db:
            product = db.execute(
                "SELECT * FROM products WHERE id=? AND active=1", (product_id,)
            ).fetchone()
            if not product:
                await message.answer("Этот товар больше недоступен. Обновите каталог.")
                return
            if product["shadowcheat_api"]:
                if quantity > 100:
                    await message.answer("Через ShadowCheat API можно заказать не более 100 ключей за раз.")
                    return
            else:
                stock_count = db.execute(
                    "SELECT COUNT(*) AS n FROM stock WHERE product_id=? AND status='available'",
                    (product_id,),
                ).fetchone()["n"]
                if stock_count < quantity:
                    await message.answer(
                        f"😕 Недостаточно ключей. Сейчас в наличии: {stock_count}. "
                        "Выберите меньшее количество или дождитесь пополнения."
                    )
                    return
            key_term = product["key_term"] if "key_term" in product.keys() else "Не указан"
            base_total = product["price_rub"] * quantity
            promo_code = active_promos.get(user_id)
            discount_percent = 0
            if promo_code:
                promo = db.execute(
                    "SELECT code,discount_percent,max_uses,used_count FROM promo_codes WHERE code=? COLLATE NOCASE AND active=1",
                    (promo_code,),
                ).fetchone()
                if promo:
                    already_used = db.execute(
                        "SELECT 1 FROM promo_uses WHERE code=? AND telegram_id=? AND redeemed=1 LIMIT 1",
                        (promo["code"], user_id),
                    ).fetchone()
                    reserved = db.execute(
                        "SELECT COUNT(*) AS n FROM promo_uses WHERE code=? AND redeemed=0",
                        (promo["code"],),
                    ).fetchone()["n"]
                    if not already_used and (not promo["max_uses"] or promo["used_count"] + reserved < promo["max_uses"]):
                        discount_percent = promo["discount_percent"]
                        db.execute(
                            "INSERT INTO promo_uses(code,telegram_id,order_id,redeemed) VALUES(?,?,?,0)",
                            (promo["code"], user_id, order_id),
                        )
                    else:
                        active_promos.pop(user_id, None)
                        promo_code = None
                else:
                    active_promos.pop(user_id, None)
                    promo_code = None
            total = max(1, base_total * (100 - discount_percent) // 100)
            db.execute(
                "INSERT INTO orders(order_id,telegram_id,product_id,amount_rub,key_term,quantity) "
                "VALUES(?,?,?,?,?,?)",
                (order_id, user_id, product_id, total, key_term, quantity),
            )

        payment = await new_payment(order_id, total, f"{product['name']} · {quantity} ключ(ей)")
        with db_conn() as db:
            db.execute(
                "UPDATE orders SET payment_id=? WHERE order_id=?",
                (payment["payment_id"], order_id),
            )
        active_promos.pop(user_id, None)
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="💳 Перейти к оплате", url=payment["pay_url"])],
            [InlineKeyboardButton(text="❌ Отменить заказ", callback_data=f"cancelorder:{order_id}")]
        ])
        await message.answer(
            "🧾 <b>ЗАКАЗ СОЗДАН</b>\n━━━━━━━━━━━━━━━━━━\n"
            f"Номер: <code>{order_id}</code>\n"
            f"Товар: <b>{escape(product['name'])}</b>\n"
            f"Количество: <b>{quantity} шт.</b>\n"
            f"Цена за ключ: <b>{product['price_rub']} ₽</b>\n"
            + (f"Промокод: <b>{escape(str(promo_code))}</b> (-{discount_percent}%)\n" if discount_percent else "")
            + f"Итого: <b>{total} ₽</b>\n"
            f"Срок ключа: <b>{escape(str(key_term))}</b>\n\n"
            "Нажмите кнопку ниже для оплаты. Все ключи будут отправлены "
            "одним сообщением после подтверждения платежа.",
            reply_markup=keyboard,
            parse_mode="HTML",
        )
    except Exception:
        logging.exception("Failed to create purchase for product_id=%s quantity=%s", product_id, quantity)
        with db_conn() as db:
            db.execute("DELETE FROM promo_uses WHERE order_id=? AND redeemed=0", (order_id,))
            db.execute(
                "UPDATE orders SET status='payment_error' WHERE order_id=? AND status='pending'",
                (order_id,),
            )
        active_promos.pop(user_id, None)
        await message.answer(
            "Не удалось создать заказ или платёж. Попробуйте позже. "
            "Если ошибка повторится, напишите администратору @kmcvc."
        )


@dp.callback_query(F.data.startswith("qty:"))
async def confirm_quantity(call: CallbackQuery):
    try:
        _, product_id, quantity = call.data.split(":")
        product_id, quantity = int(product_id), int(quantity)
    except (ValueError, IndexError):
        await call.answer("Некорректное количество.", show_alert=True)
        return
    await call.answer("Создаём заказ…")
    await create_purchase(call.message, call.from_user.id, product_id, quantity)


@dp.callback_query(F.data.startswith("qtycustom:"))
async def custom_quantity(call: CallbackQuery):
    try:
        product_id = int(call.data.split(":", 1)[1])
    except ValueError:
        await call.answer("Некорректный товар.", show_alert=True)
        return
    with db_conn() as db:
        product = db.execute("SELECT shadowcheat_api FROM products WHERE id=? AND active=1", (product_id,)).fetchone()
        row = db.execute(
            "SELECT COUNT(*) AS n FROM stock WHERE product_id=? AND status='available'",
            (product_id,),
        ).fetchone()
    if not product:
        await call.answer("Товар не найден.", show_alert=True)
        return
    limit = 100 if product["shadowcheat_api"] else min(row["n"], 1000)
    if limit <= 0:
        await call.answer("Ключи закончились.", show_alert=True)
        return
    quantity_input[call.from_user.id] = product_id
    await call.message.answer(
        f"Введите количество ключей числом от 1 до {limit}. "
        "Отправьте /cancel для отмены."
    )
    await call.answer()


@dp.message(Command("cancel"))
async def cancel_quantity(message: Message):
    if quantity_input.pop(message.from_user.id, None) is not None:
        await message.answer("Ввод количества отменён.")
    else:
        await message.answer("Нет активного действия для отмены.")


@dp.callback_query(F.data == "promo:enter")
async def enter_promo(call: CallbackQuery):
    promo_input[call.from_user.id] = True
    await call.answer()
    await call.message.answer("Введите промокод или /cancel для отмены:")


@dp.callback_query(F.data.startswith("cancelorder:"))
async def cancel_order(call: CallbackQuery):
    order_id = call.data.split(":", 1)[1].strip()
    if not order_id or len(order_id) > 100:
        await call.answer("Некорректный номер заказа.", show_alert=True)
        return

    # Verify ownership and current state before contacting the payment provider.
    with db_conn() as db:
        row = db.execute(
            "SELECT payment_id,status FROM orders WHERE order_id=? AND telegram_id=?",
            (order_id, call.from_user.id),
        ).fetchone()

    if not row:
        await call.answer("Заказ не найден.", show_alert=True)
        return
    if row["status"] != "pending":
        await call.answer("Этот заказ уже нельзя отменить.", show_alert=True)
        return
    if not row["payment_id"]:
        await call.answer("У заказа не найден платёж.", show_alert=True)
        return

    # Do not cancel locally if the provider reports a completed payment.
    try:
        payment = await get_payment(row["payment_id"])
        provider_status = str(payment.get("status", "")).strip().lower()
    except Exception:
        logging.exception("Cannot verify payment before cancelling order %s", order_id)
        await call.answer("Не удалось проверить оплату. Попробуйте позже.", show_alert=True)
        return

    if provider_status in {"paid", "completed", "success", "succeeded"}:
        await call.answer("Платёж уже прошёл. Отмена недоступна.", show_alert=True)
        return
    if provider_status not in {"pending", "created", "waiting", "unpaid", "new", "expired", "canceled", "cancelled", "failed", "declined"}:
        await call.answer("Статус платежа неясен. Попробуйте позже.", show_alert=True)
        return

    with db_conn() as db:
        changed = db.execute(
            "UPDATE orders SET status='cancelled_by_user' "
            "WHERE order_id=? AND telegram_id=? AND status='pending'",
            (order_id, call.from_user.id),
        ).rowcount
        if changed:
            db.execute(
                "DELETE FROM promo_uses WHERE order_id=? AND telegram_id=? AND redeemed=0",
                (order_id, call.from_user.id),
            )

    if not changed:
        await call.answer("Заказ уже изменён или обработан.", show_alert=True)
        return

    await call.answer("Заказ отменён.")
    try:
        await call.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    await call.message.answer(
        f"❌ Заказ <code>{escape(order_id)}</code> отменён. Не оплачивайте старую ссылку.",
        parse_mode="HTML",
    )


@dp.callback_query(F.data == "orders")
async def orders(call: CallbackQuery):
    with db_conn() as db:
        rows = db.execute(
            "SELECT order_id,amount_rub,status,quantity FROM orders "
            "WHERE telegram_id=? ORDER BY rowid DESC LIMIT 10",
            (call.from_user.id,),
        ).fetchall()
    status_names = {
        "pending": "Ожидает подтверждения оплаты",
        "paid": "Оплачен",
        "paid_no_stock": "Оплачен — нет ключей, свяжитесь с поддержкой",
        "payment_error": "Ошибка создания платежа",
        "expired": "Срок оплаты истёк",
        "canceled": "Платёж отменён",
        "cancelled_by_user": "Отменён пользователем",
        "paid_after_cancel": "Оплата после отмены — поддержка",
        "refunded": "Возвращён",
        "chargeback": "Платёж оспорен",
    }
    result_text = "\n".join(
        f'🧾 <code>{row["order_id"]}</code>\n'
        f'🔑 {row["quantity"] or 1} шт. · 💰 {row["amount_rub"]} ₽ · {status_names.get(row["status"], "Обрабатывается")}'
        for row in rows
    ) or "У вас пока нет заказов."
    buttons = []
    for row in rows:
        actions = []
        if row["status"] == "pending":
            actions.append(InlineKeyboardButton(text="🔎 Проверить оплату", callback_data=f'checkpay:{row["order_id"]}'))
            actions.append(InlineKeyboardButton(text="❌ Отменить", callback_data=f'cancelorder:{row["order_id"]}'))
        if row["status"] == "paid":
            actions.append(InlineKeyboardButton(text="🔁 Получить ключ", callback_data=f'resend:{row["order_id"]}'))
        if actions:
            buttons.append(actions)
    await call.message.answer(
        "📦 <b>МОИ ЗАКАЗЫ</b>\n━━━━━━━━━━━━━━━━━━\n" + result_text,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons) if buttons else None,
        parse_mode="HTML",
    )
    await call.answer()


async def deliver_outbox():
    while True:
        await asyncio.sleep(3)
        with db_conn() as db:
            rows = db.execute(
                "SELECT outbox.*,orders.key_term,orders.quantity,products.channel_id FROM outbox "
                "LEFT JOIN orders ON orders.order_id=outbox.order_id "
                "LEFT JOIN products ON products.id=orders.product_id "
                "WHERE outbox.sent=0 ORDER BY outbox.rowid LIMIT 20"
            ).fetchall()
        for row in rows:
            try:
                invite_url = row["invite_url"]
                if row["channel_id"] and not invite_url:
                    expires_at = datetime.now(timezone.utc) + timedelta(hours=24)
                    invite = await bot.create_chat_invite_link(
                        chat_id=row["channel_id"],
                        member_limit=1,
                        expire_date=expires_at,
                        name=f"Order {row['order_id']}"
                    )
                    invite_url = invite.invite_link
                    with db_conn() as db:
                        db.execute("UPDATE outbox SET invite_url=? WHERE order_id=? AND invite_url IS NULL",
                                   (invite_url, row["order_id"]))
                        saved = db.execute("SELECT invite_url FROM outbox WHERE order_id=?",
                                            (row["order_id"],)).fetchone()
                        invite_url = saved["invite_url"] if saved else invite_url
                delivery_text = (
                    "✅ <b>ОПЛАТА ПОДТВЕРЖДЕНА</b>\n"
                    "━━━━━━━━━━━━━━━━━━\n"
                    "Ваши ключи:\n"
                    f"<code>{escape(str(row['key_value']))}</code>\n\n"
                    f"🔢 Количество: <b>{row['quantity'] or 1}</b>\n"
                    f"⏳ Срок действия: <b>{row['key_term'] or 'Не указан'}</b>\n"
                    "Ключ выдан автоматически."
                )
                if invite_url:
                    delivery_text += (
                        "\n\n🔗 <b>Ссылка на канал с файлами:</b>\n"
                        f"{escape(invite_url)}\n"
                        "Ссылка одноразовая и действует 24 часа."
                    )
                else:
                    delivery_text += "\n\n📎 Чтобы получить файл, напишите: @kmcvc"
                await bot.send_message(row["telegram_id"], delivery_text, parse_mode="HTML")
                with db_conn() as db:
                    db.execute("UPDATE outbox SET sent=1 WHERE order_id=?", (row["order_id"],))
            except Exception:
                logging.exception("Outbox delivery failed for order_id=%s", row["order_id"])
                continue



@dp.callback_query(F.data == "profile")
async def profile(call: CallbackQuery):
    with db_conn() as db:
        stats = db.execute("SELECT COUNT(*) AS n,COALESCE(SUM(amount_rub),0) AS total FROM orders WHERE telegram_id=? AND status='paid'", (call.from_user.id,)).fetchone()
    await call.message.answer("👤 <b>ПРОФИЛЬ</b>\n"
        f"ID: <code>{call.from_user.id}</code>\n"
        f"Оплаченных заказов: <b>{stats['n']}</b>\n"
        f"Потрачено: <b>{stats['total']} ₽</b>", parse_mode="HTML")
    await call.answer()


@dp.callback_query(F.data == "favorites")
async def favorites(call: CallbackQuery):
    with db_conn() as db:
        rows = db.execute("SELECT p.id,p.name,p.price_rub FROM favorites f JOIN products p ON p.id=f.product_id WHERE f.telegram_id=? AND p.active=1", (call.from_user.id,)).fetchall()
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f'{r["name"]} · {r["price_rub"]} ₽', callback_data=f'item:{r["id"]}'),
         InlineKeyboardButton(text="✖", callback_data=f'favdel:{r["id"]}')] for r in rows])
    await call.message.answer("⭐ Избранное:" if rows else "Избранное пока пусто.", reply_markup=kb if rows else None)
    await call.answer()


@dp.callback_query(F.data.startswith("favadd:"))
async def favorite_add(call: CallbackQuery):
    try:
        pid = int(call.data.split(":", 1)[1])
        with db_conn() as db:
            db.execute("INSERT OR IGNORE INTO favorites(telegram_id,product_id) VALUES(?,?)", (call.from_user.id, pid))
        await call.answer("Добавлено.")
    except ValueError:
        await call.answer("Некорректный товар.", show_alert=True)


@dp.callback_query(F.data.startswith("favdel:"))
async def favorite_delete(call: CallbackQuery):
    try:
        pid = int(call.data.split(":", 1)[1])
        with db_conn() as db:
            db.execute("DELETE FROM favorites WHERE telegram_id=? AND product_id=?", (call.from_user.id, pid))
        await call.answer("Удалено.")
        await favorites(call)
    except ValueError:
        await call.answer("Некорректный товар.", show_alert=True)


@dp.callback_query(F.data.startswith("checkpay:"))
async def check_payment_status(call: CallbackQuery):
    oid = call.data.split(":", 1)[1]
    with db_conn() as db:
        row = db.execute("SELECT payment_id FROM orders WHERE order_id=? AND telegram_id=?", (oid, call.from_user.id)).fetchone()
    if not row or not row["payment_id"]:
        await call.answer("Платёж не найден.", show_alert=True)
        return
    try:
        result = await get_payment(row["payment_id"])
        status = str(result.get("status", "unknown"))
        await call.message.answer(f"Статус платежа в RollyPay: <b>{escape(status)}</b>", parse_mode="HTML")
        if status == "paid":
            await call.message.answer("Если ключ не пришёл, обратитесь в поддержку: @kmcvc")
        await call.answer()
    except Exception:
        logging.exception("Payment check failed for %s", oid)
        await call.answer("Не удалось проверить платёж.", show_alert=True)


@dp.callback_query(F.data.startswith("resend:"))
async def resend_key(call: CallbackQuery):
    oid = call.data.split(":", 1)[1]
    with db_conn() as db:
        row = db.execute("SELECT key_value FROM outbox WHERE order_id=? AND telegram_id=? AND sent=1", (oid, call.from_user.id)).fetchone()
    if not row:
        await call.answer("Ключ для заказа не найден.", show_alert=True)
        return
    await call.message.answer("🔁 Повторная отправка:\n<code>" + escape(str(row["key_value"])) + "</code>\nФайл: @kmcvc", parse_mode="HTML")
    await call.answer()


@dp.message(Command("addpromo"))
async def add_promo(message: Message):
    if not admin(message.from_user.id):
        return
    try:
        _, code, percent, limit = message.text.split(maxsplit=3)
        percent, limit = int(percent), int(limit)
        if not code or not 1 <= percent <= 90 or limit < 0:
            raise ValueError
        with db_conn() as db:
            db.execute(
                "INSERT INTO promo_codes(code,discount_percent,max_uses,used_count,active) VALUES(?,?,?,0,1) "
                "ON CONFLICT(code) DO UPDATE SET discount_percent=excluded.discount_percent, "
                "max_uses=excluded.max_uses, active=1",
                (code.upper(), percent, limit),
            )
        await message.answer("Промокод создан.")
    except Exception:
        await message.answer("Формат: /addpromo КОД ПРОЦЕНТЫ ЛИМИТ (0 — без лимита)")


async def run_bot():
    await asyncio.gather(dp.start_polling(bot), deliver_outbox())
