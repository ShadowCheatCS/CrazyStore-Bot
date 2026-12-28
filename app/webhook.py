import hashlib
import hmac
import json
import logging
import re
import httpx

from aiogram import Bot
from decimal import Decimal, InvalidOperation

from fastapi import FastAPI, Request, HTTPException
from app.config import settings
from app.db import db_conn

web = FastAPI(title="CrazyStore")


def signature_ok(raw: bytes, timestamp: str, signature: str) -> bool:
    if not settings.signing_secret or not timestamp or not signature:
        return False
    signed_payload = timestamp.encode("utf-8") + b"." + raw
    expected = hmac.new(
        settings.signing_secret.encode("utf-8"),
        signed_payload,
        hashlib.sha256,
    ).hexdigest()
    supplied = signature.strip().lower()
    if supplied.startswith("sha256="):
        supplied = supplied[7:]
    return hmac.compare_digest(expected, supplied)


def amount_matches(event_amount, expected_amount) -> bool:
    try:
        return Decimal(str(event_amount)) == Decimal(str(expected_amount))
    except (InvalidOperation, TypeError, ValueError):
        return False


async def fulfill_shadowcheat_order(job: dict):
    order_id = job["order_id"]
    if job.get("error"):
        message = f"⚠️ ShadowCheat API: заказ {order_id} не выдан.\n{job['error']}"
        status = "failed"
    else:
        try:
            timeout = httpx.Timeout(25.0, connect=10.0)
            async with httpx.AsyncClient(timeout=timeout) as client:
                response = await client.post(
                    "https://bot-1797591825-5357-kreyzi.bothost.tech/v1/keys",
                    headers={
                        "Authorization": f"Bearer {job['token']}",
                        "Content-Type": "application/json",
                        "Accept": "application/json",
                    },
                    json={"days": job["days"], "qty": job["quantity"]},
                )
            try:
                data = response.json()
            except ValueError:
                data = {}
            keys = data.get("keys") if isinstance(data, dict) else None
            if response.status_code != 200 or not isinstance(keys, list) or len(keys) != job["quantity"] or not data.get("ok"):
                error = f"HTTP {response.status_code}: {str(data)[:700]}"
                with db_conn() as db:
                    db.execute("UPDATE external_orders SET status='failed',error=? WHERE order_id=?", (error, order_id))
                    db.execute("UPDATE orders SET status='external_error' WHERE order_id=?", (order_id,))
                message = f"⚠️ ShadowCheat API отклонил заказ {order_id}.\n{error}"
                status = "failed"
            else:
                clean_keys = [str(key).strip() for key in keys]
                if any(not key for key in clean_keys):
                    raise ValueError("API вернул пустой ключ.")
                combined = "\n".join(clean_keys)
                with db_conn() as db:
                    for key in clean_keys:
                        db.execute(
                            "INSERT OR IGNORE INTO stock(product_id,key_value,status,order_id) VALUES(?,?,'sold',?)",
                            (job["product_id"], key, order_id)
                        )
                    db.execute(
                        "UPDATE external_orders SET status='fulfilled',keys_json=?,error=NULL WHERE order_id=?",
                        (json.dumps(clean_keys, ensure_ascii=False), order_id)
                    )
                    db.execute("UPDATE orders SET status='paid' WHERE order_id=?", (order_id,))
                    promo_use = db.execute(
                        "SELECT code FROM promo_uses WHERE order_id=? AND redeemed=0", (order_id,)
                    ).fetchone()
                    if promo_use:
                        db.execute("UPDATE promo_codes SET used_count=used_count+1 WHERE code=?", (promo_use["code"],))
                        db.execute("UPDATE promo_uses SET redeemed=1 WHERE order_id=?", (order_id,))
                    db.execute(
                        "INSERT OR IGNORE INTO outbox(order_id,telegram_id,key_value) VALUES(?,?,?)",
                        (order_id, job["telegram_id"], combined)
                    )
                logging.info("ShadowCheat keys purchased for order_id=%s qty=%s", order_id, len(clean_keys))
                return
        except (httpx.TimeoutException, httpx.NetworkError) as exc:
            error = f"Сетевой сбой/тайм-аут; проверьте историю заказов ShadowCheat перед повторной закупкой. {type(exc).__name__}"
            with db_conn() as db:
                db.execute("UPDATE external_orders SET status='unknown',error=? WHERE order_id=?", (error, order_id))
                db.execute("UPDATE orders SET status='external_unknown' WHERE order_id=?", (order_id,))
            message = f"🚨 Неизвестный результат закупки ShadowCheat для {order_id}.\n{error}"
            status = "unknown"
        except Exception as exc:
            error = f"{type(exc).__name__}: {str(exc)[:500]}"
            with db_conn() as db:
                db.execute("UPDATE external_orders SET status='failed',error=? WHERE order_id=?", (error, order_id))
                db.execute("UPDATE orders SET status='external_error' WHERE order_id=?", (order_id,))
            message = f"⚠️ Ошибка обработки ShadowCheat для {order_id}: {error}"
            status = "failed"

    client = Bot(settings.bot_token)
    try:
        for admin_id in settings.admin_ids:
            try:
                await client.send_message(admin_id, message)
            except Exception:
                logging.exception("Failed to notify admin about ShadowCheat order %s", order_id)
        if status == "failed":
            await client.send_message(
                job["telegram_id"],
                "Оплата подтверждена, но автоматическая выдача ключа не завершилась. "
                "Администратор уже получил уведомление; не оплачивайте заказ повторно."
            )
        else:
            await client.send_message(
                job["telegram_id"],
                "Оплата подтверждена. Результат получения ключа проверяется администратором. "
                "Не оформляйте повторную покупку."
            )
    finally:
        await client.session.close()


@web.post("/webhooks/rollypay")
async def rollypay_callback(request: Request):
    raw = await request.body()
    timestamp = request.headers.get("X-Timestamp", "")
    signature = request.headers.get("X-Signature", "")
    if not signature_ok(raw, timestamp, signature):
        raise HTTPException(status_code=403, detail="Invalid signature")

    try:
        event = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise HTTPException(status_code=400, detail="Invalid JSON")

    logging.info("RollyPay webhook received: event_type=%s status=%s order_id=%s payment_id=%s test=%s", event.get("event_type"), event.get("status"), event.get("order_id"), event.get("payment_id"), event.get("test"))

    order_id = str(event.get("order_id") or "")
    payment_id = str(event.get("payment_id") or "")
    status = str(event.get("status") or "")
    event_type = str(event.get("event_type") or "")

    if not order_id or not payment_id:
        raise HTTPException(status_code=400, detail="Missing order_id/payment_id")

    notification = None
    admin_purchase_notice = None
    external_job = None
    with db_conn() as db:
        order = db.execute(
            "SELECT * FROM orders WHERE order_id=?",
            (order_id,),
        ).fetchone()

        # Ignore unknown or mismatched payments; never deliver based on order_id alone.
        if not order or order["payment_id"] != payment_id:
            logging.warning("RollyPay webhook ignored: order not found or payment_id mismatch (order_id=%s)", order_id)
            return {"ok": True, "ignored": True}

        # Test callbacks cannot trigger real inventory delivery unless explicitly enabled.
        is_test = bool(event.get("test")) or request.headers.get("X-Test-Mode", "").lower() == "true"
        if is_test and not settings.deliver_test_orders:
            logging.warning("RollyPay test payment not fulfilled: order_id=%s", order_id)
            return {"ok": True, "test": True}

        if event.get("currency") != "RUB" or not amount_matches(event.get("amount"), order["amount_rub"]):
            logging.error("RollyPay payment mismatch: order_id=%s event_amount=%s expected=%s currency=%s", order_id, event.get("amount"), order["amount_rub"], event.get("currency"))
            raise HTTPException(status_code=400, detail="Payment amount/currency mismatch")

        if status == "paid" and event_type == "payment.paid":
            # A user-cancelled order must never trigger key delivery or external procurement.
            if order["status"] == "cancelled_by_user":
                db.execute("UPDATE orders SET status='paid_after_cancel' WHERE order_id=? AND status='cancelled_by_user'", (order_id,))
                notification = {
                    "telegram_id": order["telegram_id"],
                    "order_id": order_id,
                    "amount": order["amount_rub"],
                    "status": "paid_after_cancel",
                }
                logging.error("Payment arrived after user cancelled order_id=%s", order_id)
            # External procurement is reserved once before making the remote call.
            elif order["status"] not in ("paid", "paid_no_stock", "external_processing", "external_error", "external_unknown", "paid_after_cancel"):
                product = db.execute(
                    "SELECT name,shadowcheat_api FROM products WHERE id=?", (order["product_id"],)
                ).fetchone()
                if product:
                    buyer = db.execute(
                        "SELECT username FROM users WHERE telegram_id=?", (order["telegram_id"],)
                    ).fetchone()
                    admin_purchase_notice = {
                        "order_id": order_id,
                        "product_name": product["name"],
                        "quantity": max(1, int(order["quantity"] or 1)),
                        "amount": order["amount_rub"],
                        "telegram_id": order["telegram_id"],
                        "username": buyer["username"] if buyer else None,
                        "key_term": order["key_term"],
                        "source": "ShadowCheat API" if product["shadowcheat_api"] else "Склад",
                    }
                if product and product["shadowcheat_api"]:
                    token_row = db.execute(
                        "SELECT setting_value FROM app_settings WHERE setting_key='shadowcheat_token'"
                    ).fetchone()
                    days_match = re.search(r"\d+", str(order["key_term"] or ""))
                    days = int(days_match.group()) if days_match else 0
                    quantity = max(1, int(order["quantity"] or 1))
                    if not token_row or not token_row["setting_value"] or days not in (1, 7, 14, 30, 60) or quantity > 100:
                        db.execute("UPDATE orders SET status='external_error' WHERE order_id=?", (order_id,))
                        db.execute(
                            "INSERT OR REPLACE INTO external_orders(order_id,status,error) VALUES(?,?,?)",
                            (order_id, "failed", "Missing token or unsupported duration/quantity")
                        )
                        external_job = {"error": "Проверьте API-токен, срок товара (1/7/14/30/60 дней) и количество (до 100).",
                                        "telegram_id": order["telegram_id"], "order_id": order_id}
                    else:
                        inserted = db.execute(
                            "INSERT OR IGNORE INTO external_orders(order_id,status) VALUES(?, 'processing')",
                            (order_id,)
                        ).rowcount
                        if inserted == 1:
                            db.execute("UPDATE orders SET status='external_processing' WHERE order_id=?", (order_id,))
                            external_job = {
                                "order_id": order_id, "product_id": order["product_id"],
                                "telegram_id": order["telegram_id"], "quantity": quantity,
                                "days": days, "token": token_row["setting_value"],
                                "key_term": order["key_term"]
                            }
                else:
                    quantity = max(1, int(order["quantity"] or 1))
                    items = db.execute(
                        "SELECT id,key_value FROM stock "
                        "WHERE product_id=? AND status='available' ORDER BY id LIMIT ?",
                        (order["product_id"], quantity),
                    ).fetchall()
                    if len(items) == quantity:
                        ids = [item["id"] for item in items]
                        placeholders = ",".join("?" for _ in ids)
                        updated = db.execute(
                            f"UPDATE stock SET status='sold',order_id=? "
                            f"WHERE status='available' AND id IN ({placeholders})",
                            [order_id, *ids],
                        ).rowcount
                        if updated == quantity:
                            db.execute(
                                "UPDATE orders SET status='paid' WHERE order_id=?",
                                (order_id,),
                            )
                            promo_use = db.execute(
                                "SELECT code FROM promo_uses WHERE order_id=? AND redeemed=0",
                                (order_id,),
                            ).fetchone()
                            if promo_use:
                                db.execute(
                                    "UPDATE promo_codes SET used_count=used_count+1 WHERE code=?",
                                    (promo_use["code"],),
                                )
                                db.execute(
                                    "UPDATE promo_uses SET redeemed=1 WHERE order_id=? AND redeemed=0",
                                    (order_id,),
                                )
                            combined_keys = "\n".join(item["key_value"] for item in items)
                            db.execute(
                                "INSERT OR IGNORE INTO outbox(order_id,telegram_id,key_value) VALUES(?,?,?)",
                                (order_id, order["telegram_id"], combined_keys),
                            )
                    else:
                        logging.error(
                            "Payment confirmed but insufficient stock: order_id=%s product_id=%s requested=%s available=%s",
                            order_id, order["product_id"], quantity, len(items)
                        )
                        db.execute(
                            "UPDATE orders SET status='paid_no_stock' WHERE order_id=?",
                            (order_id,),
                        )
                        promo_use = db.execute(
                            "SELECT code FROM promo_uses WHERE order_id=? AND redeemed=0",
                            (order_id,),
                        ).fetchone()
                        if promo_use:
                            db.execute(
                                "UPDATE promo_codes SET used_count=used_count+1 WHERE code=?",
                                (promo_use["code"],),
                            )
                            db.execute(
                                "UPDATE promo_uses SET redeemed=1 WHERE order_id=? AND redeemed=0",
                                (order_id,),
                            )

        elif status in ("refunded", "chargeback"):
            db.execute(
                "UPDATE orders SET status=? WHERE order_id=?",
                (status, order_id),
            )
        elif status in ("expired", "canceled", "failed", "declined", "underpaid"):
            if order["status"] not in ("paid", "paid_no_stock", "refunded", "chargeback"):
                changed = db.execute(
                    "UPDATE orders SET status=? WHERE order_id=? AND status<>?",
                    (status, order_id, status),
                ).rowcount
                if changed:
                    db.execute("DELETE FROM promo_uses WHERE order_id=? AND redeemed=0", (order_id,))
                    notification = {
                        "telegram_id": order["telegram_id"],
                        "order_id": order_id,
                        "amount": order["amount_rub"],
                        "status": status,
                    }

    if external_job:
        await fulfill_shadowcheat_order(external_job)

    if admin_purchase_notice:
        username = admin_purchase_notice["username"]
        buyer_label = f"@{escape(str(username))}" if username else f"ID <code>{admin_purchase_notice['telegram_id']}</code>"
        admin_message = (
            "🛒 <b>НОВАЯ ПОКУПКА</b>\\n"
            f"Товар: <b>{escape(str(admin_purchase_notice['product_name']))}</b>\\n"
            f"Количество: <b>{admin_purchase_notice['quantity']} шт.</b>\\n"
            f"Сумма: <b>{admin_purchase_notice['amount']} ₽</b>\\n"
            f"Покупатель: {buyer_label}\\n"
            f"Срок: <b>{escape(str(admin_purchase_notice['key_term'] or 'не указан'))}</b>\\n"
            f"Выдача: <b>{admin_purchase_notice['source']}</b>\\n"
            f"Заказ: <code>{admin_purchase_notice['order_id']}</code>"
        )
        client = Bot(settings.bot_token)
        try:
            for admin_id in settings.admin_ids:
                try:
                    await client.send_message(admin_id, admin_message, parse_mode="HTML")
                except Exception:
                    logging.exception("Failed to notify admin %s about purchase %s", admin_id, order_id)
        finally:
            await client.session.close()

    if notification:
        messages = {
            "paid_after_cancel": "⚠️ Платёж поступил после отмены заказа. Автоматическая выдача остановлена. Срочно обратитесь в поддержку @kmcvc для проверки и возврата средств.",
            "expired": "⌛ Время на оплату заказа истекло. Заказ закрыт. Вы можете оформить новый заказ в каталоге.",
            "canceled": "❌ Платёж отменён. Деньги не были подтверждены, ключ не выдан. Если вы уже оплатили, обратитесь в поддержку @kmcvc.",
            "failed": "❌ Платёж не прошёл. Ключ не выдан. Попробуйте оформить заказ ещё раз. Если деньги списались, напишите @kmcvc.",
            "declined": "❌ Банк или платёжная система отклонили платёж. Попробуйте другой способ оплаты. Если деньги списались, напишите @kmcvc.",
            "underpaid": "⚠️ Поступила не вся сумма оплаты. Ключ пока не выдан. Обратитесь в поддержку @kmcvc.",
        }
        message = (
            "🧾 <b>ИЗМЕНЕНИЕ СТАТУСА ЗАКАЗА</b>\n"
            f"Номер: <code>{notification['order_id']}</code>\n"
            f"Сумма: <b>{notification['amount']} ₽</b>\n\n"
            + messages.get(status, "Платёж не завершён. Ключ не выдан. По вопросам оплаты напишите @kmcvc.")
        )
        client = Bot(settings.bot_token)
        try:
            await client.send_message(notification["telegram_id"], message, parse_mode="HTML")
        except Exception:
            logging.exception("Failed to notify user about unsuccessful payment: order_id=%s", order_id)
        finally:
            await client.session.close()

    logging.info("RollyPay webhook processed: order_id=%s status=%s", order_id, status)
    return {"ok": True}


@web.get("/payment/success")
async def success():
    return {"message": "Платёж обрабатывается. Вернитесь в Telegram-бот."}


@web.get("/payment/fail")
async def fail():
    return {"message": "Платёж не завершён. Вернитесь в Telegram-бот."}
